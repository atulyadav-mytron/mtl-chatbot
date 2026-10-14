import pytest

from app.channels import telegram as tg


def test_split_long_text():
    parts = tg._split(("word " * 2000))
    assert len(parts) > 1 and all(len(p) <= tg.MAX_LEN for p in parts)


async def test_handle_update_flow(monkeypatch):
    sent = []

    async def fake_send(chat_id, text): sent.append((chat_id, text))
    async def fake_call(client, method, **kw): return {"ok": True}
    async def fake_inbound(cid, text, external_id=None):
        from app.service import Result
        return Result(f"echo:{text}", 1, "ai")

    monkeypatch.setattr(tg, "send_text", fake_send)
    monkeypatch.setattr(tg, "tg_call", fake_call)
    monkeypatch.setattr(tg, "handle_inbound", fake_inbound)
    mk = lambda uid, text, typ="private": {"update_id": uid, "message": {"chat": {"id": 7, "type": typ}, "text": text}}

    await tg.handle_update(mk(9001, "/start"))
    await tg.handle_update(mk(9002, "hello"))
    await tg.handle_update(mk(9002, "hello"))          # duplicate delivery ignored
    await tg.handle_update(mk(9003, "hi", "group"))     # groups ignored
    await tg.handle_update(mk(9004, "/help@mytronlabs_bot"))
    await tg.handle_update(mk(9005, "/human"))
    assert sent[2:] == [(7, tg.HELP), (7, "echo:I want to talk to a human")]
    del sent[2:]
    assert sent == [(7, tg.WELCOME), (7, "echo:hello")]
