"""Provider-agnostic model factories. Switching providers is an .env-only change."""
from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel

from app.config import get_settings


def get_chat_model() -> BaseChatModel:
    s = get_settings()
    if s.llm_provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(model=s.llm_model, api_key=s.llm_api_key, temperature=s.llm_temperature,
                             timeout=s.llm_timeout, max_retries=s.llm_max_retries)
    if s.llm_provider in ("openai", "openai_compatible"):
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(
            model=s.llm_model,
            api_key=s.llm_api_key,
            base_url=s.llm_base_url or None,
            temperature=s.llm_temperature,
            timeout=s.llm_timeout,
            max_retries=s.llm_max_retries,
        )
    raise ValueError(f"Unknown LLM_PROVIDER: {s.llm_provider}")


class AsymmetricEmbeddings(Embeddings):
    """OpenAI-compatible /embeddings client that sets `input_type` (query vs passage), required by NVIDIA's
    retrieval models for good results. Bounded retries on rate limits / 5xx / timeouts."""

    def __init__(self) -> None:
        self.s = get_settings()
        self.url = (self.s.embedding_base_url or "https://api.openai.com/v1").rstrip("/") + "/embeddings"
        self.headers = {"Authorization": f"Bearer {self.s.embedding_api_key or self.s.llm_api_key}"}

    def _payload(self, texts: list[str], kind: str) -> dict:
        return {"model": self.s.embedding_model, "input": texts, "input_type": kind, "truncate": "END"}

    @staticmethod
    def _vectors(resp) -> list[list[float]]:
        return [d["embedding"] for d in sorted(resp.json()["data"], key=lambda d: d["index"])]

    def _retryable(self, r) -> bool:
        return r.status_code == 429 or r.status_code >= 500

    def _post(self, texts: list[str], kind: str) -> list[list[float]]:
        import time

        import httpx
        last: Exception | None = None
        for attempt in range(self.s.llm_max_retries + 1):
            try:
                r = httpx.post(self.url, headers=self.headers, json=self._payload(texts, kind), timeout=self.s.llm_timeout)
                if not self._retryable(r):
                    r.raise_for_status()
                    return self._vectors(r)
                last = RuntimeError(f"embeddings HTTP {r.status_code}")
            except httpx.TransportError as e:
                last = e
            time.sleep(min(2 ** attempt, 8))
        raise RuntimeError("embedding provider unavailable") from last

    async def _apost(self, texts: list[str], kind: str) -> list[list[float]]:
        import asyncio

        import httpx
        last: Exception | None = None
        for attempt in range(self.s.llm_max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self.s.llm_timeout) as c:
                    r = await c.post(self.url, headers=self.headers, json=self._payload(texts, kind))
                if not self._retryable(r):
                    r.raise_for_status()
                    return self._vectors(r)
                last = RuntimeError(f"embeddings HTTP {r.status_code}")
            except httpx.TransportError as e:
                last = e
            await asyncio.sleep(min(2 ** attempt, 8))
        raise RuntimeError("embedding provider unavailable") from last

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._post(texts, self.s.embedding_doc_type)

    def embed_query(self, text: str) -> list[float]:
        return self._post([text], self.s.embedding_query_type)[0]

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return await self._apost(texts, self.s.embedding_doc_type)

    async def aembed_query(self, text: str) -> list[float]:
        return (await self._apost([text], self.s.embedding_query_type))[0]


def get_embeddings() -> Embeddings:
    s = get_settings()
    if s.embedding_asymmetric:
        return AsymmetricEmbeddings()
    from langchain_openai import OpenAIEmbeddings

    return OpenAIEmbeddings(
        model=s.embedding_model,
        api_key=s.embedding_api_key or s.llm_api_key,
        base_url=s.embedding_base_url or None,
        check_embedding_ctx_length=False,  # needed for non-OpenAI endpoints
        timeout=s.llm_timeout,
        max_retries=s.llm_max_retries,
    )
