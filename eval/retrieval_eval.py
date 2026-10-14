"""Retrieval quality + threshold calibration against the live knowledge base.

  uv run python -m eval.retrieval_eval

Reports hit@k for answerable questions, and the cosine distances of answerable vs unanswerable questions,
so RAG_MAX_DISTANCE can be set between the two groups. Needs DB + embedding credentials.
"""
import asyncio
import json
import statistics
from pathlib import Path

from sqlalchemy import select

from app.agent.graph import AUTHORITATIVE
from app.config import get_settings
from app.db import KnowledgeBase, SessionLocal
from app.llm import get_embeddings

K = 5


async def main() -> None:
    rows = [json.loads(line) for line in (Path(__file__).parent / "dataset.jsonl").read_text().splitlines() if line.strip()]
    emb = get_embeddings()
    vecs = [await emb.aembed_query(r["q"]) for r in rows]  # same path as the live bot (query side)
    hits, ans_best, unans_best, misses = 0, [], [], []
    n_ans = sum(r["answerable"] for r in rows)
    async with SessionLocal() as s:
        for r, v in zip(rows, vecs):
            d = KnowledgeBase.embedding.cosine_distance(v).label("d")
            res = (await s.execute(select(KnowledgeBase.content, KnowledgeBase.source, d)
                                   .where(KnowledgeBase.source.in_(AUTHORITATIVE)).order_by(d).limit(K))).all()
            best = float(res[0].d)
            if r["answerable"]:
                ans_best.append(best)
                if any(e.lower() in x.content.lower() for x in res for e in r["expect_any"]):
                    hits += 1
                else:
                    misses.append((r["q"], round(best, 3)))
            else:
                unans_best.append(best)
    print(f"answerable: {n_ans}  hit@{K}: {hits}/{n_ans} = {hits / n_ans:.0%}")
    print(f"best-distance answerable   min/median/max: {min(ans_best):.3f} / {statistics.median(ans_best):.3f} / {max(ans_best):.3f}")
    print(f"best-distance unanswerable min/median/max: {min(unans_best):.3f} / {statistics.median(unans_best):.3f} / {max(unans_best):.3f}")
    print(f"current RAG_MAX_DISTANCE = {get_settings().rag_max_distance}")
    t = get_settings().rag_max_distance
    print(f"at this threshold: answerable kept {sum(d <= t for d in ans_best)}/{len(ans_best)}, unanswerable wrongly kept {sum(d <= t for d in unans_best)}/{len(unans_best)}")
    for q, d in misses:
        print("  MISS:", q, d)
    gap = min(unans_best) - max(ans_best)
    print("clean separation possible" if gap > 0 else "overlap between answerable and unanswerable distances; use the threshold as a compromise")


if __name__ == "__main__":
    asyncio.run(main())
