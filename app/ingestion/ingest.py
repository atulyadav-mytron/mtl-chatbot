"""CLI:  uv run python -m app.ingestion.ingest data/raw/            (or a single .txt file)"""
import argparse
import asyncio
import hashlib
from pathlib import Path

from sqlalchemy.dialects.postgresql import insert

from app.config import get_settings
from app.db import KnowledgeBase, SessionLocal, init_db
from app.ingestion.whatsapp_parser import parse_file
from app.llm import get_embeddings

BATCH = 32


async def ingest(path: Path) -> None:
    settings = get_settings()
    files = sorted(path.glob("*.txt")) if path.is_dir() else [path]
    await init_db()
    emb = get_embeddings()
    total = 0
    for f in files:
        items = parse_file(f.read_text(encoding="utf-8-sig"), settings.staff_name_set)
        for i in range(0, len(items), BATCH):
            batch = items[i : i + BATCH]
            vectors = await emb.aembed_documents([b["content"] for b in batch])
            rows = [
                {
                    "source": "whatsapp_history",
                    "content": b["content"],
                    "content_hash": hashlib.sha256(b["content"].encode()).hexdigest(),
                    "meta": {**b["metadata"], "file": f.name},
                    "embedding": v,
                }
                for b, v in zip(batch, vectors)
            ]
            async with SessionLocal() as s:
                await s.execute(insert(KnowledgeBase).values(rows).on_conflict_do_nothing(index_elements=["content_hash"]))
                await s.commit()
        print(f"{f.name}: {len(items)} chunks")
        total += len(items)
    print(f"done: {total} chunks from {len(files)} file(s)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("path", type=Path)
    asyncio.run(ingest(ap.parse_args().path))
