"""Ingest curated .md/.txt knowledge files (templates, policies, FAQs) from a folder.

  uv run python -m app.ingestion.documents data/knowledge/

Each file is split on '## ' sections; re-running replaces that file's chunks.
Keep personal data out of these files (use placeholders like {first name}).
"""
import argparse
import asyncio
import hashlib
import re
from pathlib import Path

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert

from app.db import KnowledgeBase, SessionLocal, init_db
from app.ingestion.website import _split
from app.llm import get_embeddings


def chunk_document(text: str) -> list[tuple[str, str]]:
    title = re.match(r"#\s+(.+)", text)
    title = title.group(1).strip() if title else "Document"
    # preamble before first '## ' stays attached to the title as its own section
    parts = re.split(r"(?m)^##\s+", text)
    out = []
    for i, part in enumerate(parts):
        heading, _, body = part.partition("\n") if i else (title, "", part)
        body = re.sub(r"(?m)^#\s+.+\n", "", body).strip() if i == 0 else body.strip()
        for piece in _split(body):
            out.append((heading.strip(), f"{title} — {heading.strip()}\n{piece}"))
    return out


async def run(folder: Path) -> None:
    files = sorted(folder.glob("*.md")) + sorted(folder.glob("*.txt"))
    await init_db()
    emb = get_embeddings()
    for f in files:
        chunks = chunk_document(f.read_text(encoding="utf-8"))
        vectors = await emb.aembed_documents([c for _, c in chunks])
        rows = [
            {"source": "document", "content": c, "content_hash": hashlib.sha256(c.encode()).hexdigest(),
             "meta": {"file": f.name, "heading": h}, "embedding": v}
            for (h, c), v in zip(chunks, vectors)
        ]
        async with SessionLocal() as s:
            await s.execute(delete(KnowledgeBase).where(KnowledgeBase.source == "document", KnowledgeBase.meta["file"].astext == f.name))
            await s.execute(insert(KnowledgeBase).values(rows).on_conflict_do_nothing(index_elements=["content_hash"]))
            await s.commit()
        print(f"{f.name}: {len(rows)} chunks")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("folder", type=Path)
    asyncio.run(run(ap.parse_args().folder))
