"""Re-embed every knowledge_base row with the CURRENT embedding settings, keeping the text.

  uv run python -m app.ingestion.reembed            # dry run: counts only
  uv run python -m app.ingestion.reembed --apply

Use after changing EMBEDDING_MODEL / EMBEDDING_ASYMMETRIC (queries and documents must live in the same
space). All vectors are computed first and written in ONE transaction, so a provider failure part-way
leaves the table untouched.
"""
import argparse
import asyncio

from sqlalchemy import select, update

from app.db import KnowledgeBase, SessionLocal
from app.llm import get_embeddings

BATCH = 32


async def run(apply: bool) -> None:
    async with SessionLocal() as s:
        rows = (await s.execute(select(KnowledgeBase.id, KnowledgeBase.content).order_by(KnowledgeBase.id))).all()
    print(f"{len(rows)} rows to re-embed")
    if not apply:
        print("dry run: nothing changed (use --apply)")
        return
    emb = get_embeddings()
    vectors: list[list[float]] = []
    for i in range(0, len(rows), BATCH):
        vectors += await emb.aembed_documents([r.content for r in rows[i : i + BATCH]])
        print(f"  embedded {len(vectors)}/{len(rows)}")
    async with SessionLocal() as s:
        for r, v in zip(rows, vectors):
            await s.execute(update(KnowledgeBase).where(KnowledgeBase.id == r.id).values(embedding=v))
        await s.commit()
    print("done: all vectors replaced in one transaction")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    asyncio.run(run(ap.parse_args().apply))
