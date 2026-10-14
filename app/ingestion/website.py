"""Crawl the company website into knowledge_base.

  uv run python -m app.ingestion.website https://www.mytronlabs.com --dry-run   # preview, no API/DB
  uv run python -m app.ingestion.website https://www.mytronlabs.com             # crawl + embed + store
  uv run python -m app.ingestion.website https://www.mytronlabs.com --also https://mytronlabs.com/welcome
      # --also: pages that nothing links to (e.g. ad landing pages); repeatable. Needed on EVERY re-crawl, because a crawl replaces all website chunks.

Re-running refreshes pages: old chunks for each URL are replaced, pages that vanished are removed.
"""
import argparse
import asyncio
import hashlib
import re
from urllib.parse import urldefrag, urljoin, urlparse
from xml.etree import ElementTree

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from app.db import KnowledgeBase, SessionLocal, init_db
from app.llm import get_embeddings

UA = "MytronAgentCrawler/1.0 (+own-site indexing)"
MAX_PAGES = 300
MAX_CHARS = 1200
SKIP_EXT = re.compile(r"\.(png|jpe?g|gif|svg|webp|ico|pdf|zip|mp4|css|js|woff2?|xml|json)$", re.I)
NOISE = ["script", "style", "noscript", "nav", "footer", "header", "svg", "form", "iframe"]


def parse_disallows(robots_txt: str) -> list[str]:
    """Disallow paths under `User-agent: *` (longest-match semantics: a blanket 'Allow: /' doesn't cancel them)."""
    rules, applies = [], False
    for line in robots_txt.splitlines():
        k, _, v = line.split("#")[0].partition(":")
        k, v = k.strip().lower(), v.strip()
        if k == "user-agent":
            applies = v == "*"
        elif k == "disallow" and applies and v:
            rules.append(v)
    return rules


def norm(url: str) -> str:
    return urldefrag(url)[0].rstrip("/")


async def sitemap_urls(client: httpx.AsyncClient, base: str) -> list[str]:
    try:
        r = await client.get(urljoin(base, "/sitemap.xml"))
        r.raise_for_status()
        return [e.text.strip() for e in ElementTree.fromstring(r.content).iter() if e.tag.endswith("loc") and e.text]
    except (httpx.HTTPError, ElementTree.ParseError):
        return []


async def crawl(base: str, extra: list[str] | None = None) -> dict[str, str]:
    """-> {url: html}. Sitemap first, then internal links; honours robots.txt."""
    host = urlparse(base).netloc.removeprefix("www.")
    same = lambda u: urlparse(u).netloc.removeprefix("www.") == host  # "mytronlabs.com" and "www." count as the same site
    pages: dict[str, str] = {}
    async with httpx.AsyncClient(headers={"User-Agent": UA}, follow_redirects=True, timeout=20) as client:
        try:
            disallowed = parse_disallows((await client.get(urljoin(base, "/robots.txt"))).text)
        except httpx.HTTPError:
            disallowed = []
        allowed = lambda u: not any(urlparse(u).path.startswith(d.rstrip("*")) for d in disallowed)
        queue = [norm(base)] + [norm(u) for u in (extra or [])] + [norm(u) for u in await sitemap_urls(client, base)]
        seen: set[str] = set()
        while queue and len(pages) < MAX_PAGES:
            url = queue.pop(0)
            if url in seen or not same(url) or SKIP_EXT.search(url) or not allowed(url):
                continue
            seen.add(url)
            try:
                r = await client.get(url)
            except httpx.HTTPError:
                continue
            if r.status_code != 200 or "text/html" not in r.headers.get("content-type", ""):
                continue
            pages[norm(str(r.url))] = r.text
            for a in BeautifulSoup(r.text, "lxml").find_all("a", href=True):
                queue.append(norm(urljoin(str(r.url), a["href"])))
            await asyncio.sleep(0.3)  # be polite
        try:  # llms.txt is a ready-made company summary
            t = await client.get(urljoin(base, "/llms.txt"))
            if t.status_code == 200:
                pages[urljoin(base, "/llms.txt")] = t.text
        except httpx.HTTPError:
            pass
    return pages


def _split(text: str, limit: int = MAX_CHARS) -> list[str]:
    out, cur = [], ""
    for para in re.split(r"\n{2,}", text):
        if cur and len(cur) + len(para) > limit:
            out.append(cur.strip())
            cur = ""
        cur += para + "\n\n"
    return out + ([cur.strip()] if cur.strip() else [])


def extract_chunks(url: str, html: str) -> list[dict]:
    if url.endswith("llms.txt"):
        return [{"content": c, "heading": "Company summary", "title": "llms.txt"} for c in _split(html)]
    soup = BeautifulSoup(html, "lxml")
    title = (soup.title.string or "").strip() if soup.title else url
    for t in soup(NOISE):
        t.decompose()
    root = soup.find("main")
    # Next.js streams Suspense content into hidden siblings of <main>; fall back to <body> when main is empty.
    if root is None or len(root.get_text(" ", strip=True).split()) < 50:
        root = soup.body or soup
    sections: list[tuple[str, list[str]]] = [(title, [])]
    for el in root.find_all(["h1", "h2", "h3", "p", "li", "td", "blockquote"]):
        text = el.get_text(" ", strip=True)
        if not text:
            continue
        if el.name in ("h1", "h2", "h3"):
            sections.append((text, []))
        elif not any(text in x for x in sections[-1][1][-1:]):  # skip nested duplicates
            sections[-1][1].append(text)
    chunks = []
    for heading, parts in sections:
        body = "\n\n".join(parts)
        if len(body) < 40:
            continue
        for piece in _split(body):
            chunks.append({"content": f"{title} — {heading}\n{piece}", "heading": heading, "title": title})
    return chunks


async def run(base: str, dry_run: bool, extra: list[str] | None = None) -> None:
    pages = await crawl(base, extra)
    items = [(u, c) for u, h in pages.items() for c in extract_chunks(u, h)]
    print(f"crawled {len(pages)} pages -> {len(items)} chunks")
    for u in pages:
        print("  ", u, sum(1 for x, _ in items if x == u), "chunks")
    if dry_run or not items:
        if items:
            print("\nSample chunk:\n", items[0][1]["content"][:500])
        return
    await init_db()
    emb = get_embeddings()
    vectors: list[list[float]] = []
    for i in range(0, len(items), 32):
        vectors += await emb.aembed_documents([c["content"] for _, c in items[i : i + 32]])
    rows = [
        {"source": "website", "content": c["content"], "content_hash": hashlib.sha256(c["content"].encode()).hexdigest(),
         "meta": {"url": u, "title": c["title"], "heading": c["heading"]}, "embedding": v}
        for (u, c), v in zip(items, vectors)
    ]
    async with SessionLocal() as s:  # replace old website chunks atomically
        await s.execute(delete(KnowledgeBase).where(KnowledgeBase.source == "website"))
        for i in range(0, len(rows), 100):
            await s.execute(insert(KnowledgeBase).values(rows[i : i + 100]).on_conflict_do_nothing(index_elements=["content_hash"]))
        await s.commit()
    print(f"stored {len(rows)} chunks (source=website)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--also", action="append", default=[], help="extra page URL that is not linked from the site (repeatable)")
    a = ap.parse_args()
    asyncio.run(run(a.url, a.dry_run, a.also))
