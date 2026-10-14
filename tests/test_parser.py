from pathlib import Path

from app.ingestion.whatsapp_parser import parse_file, parse_messages

RAW = (Path(__file__).parent / "sample_chat.txt").read_text()
STAFF = {"mytron labs"}


def test_header_and_multiline():
    header, msgs = parse_messages(RAW, STAFF)
    assert header[0] == "Instagram ad"
    assert len(msgs) == 8
    assert "We pay people" in msgs[1].text and "\n" in msgs[1].text
    assert msgs[1].is_staff and not msgs[0].is_staff


def test_pii_masked_and_chunks():
    chunks = parse_file(RAW, STAFF)
    assert len(chunks) == 1
    c = chunks[0]
    assert "84311" not in c["content"] and "Customer:" in c["content"]
    assert c["metadata"]["started_at"] == "2026-10-08T15:57:00"
    assert c["metadata"]["ad_context"].startswith("Instagram ad")


def test_chunk_splitting():
    from app.ingestion.whatsapp_parser import chunk_conversation, parse_messages

    _, msgs = parse_messages(RAW, STAFF)
    assert len(chunk_conversation(msgs, max_chars=120)) > 1
