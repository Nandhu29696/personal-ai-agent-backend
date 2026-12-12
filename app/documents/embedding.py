"""Generate vectors through the configured OpenAI-compatible embeddings API."""

from typing import Any

import httpx

from app.core.config import get_settings
from app.core.logging import log

transport: httpx.AsyncBaseTransport | None = None  # tests swap in a MockTransport


class EmbeddingError(Exception):
    pass


def is_configured() -> bool:
    settings = get_settings()
    return bool(settings.llm_base_url and settings.llm_embedding_model)


async def embed(texts: list[str]) -> list[list[float]]:
    """Return one vector per input, validating the configured dimensions."""
    settings = get_settings()
    if not is_configured():
        raise EmbeddingError("Embedding model is not configured")
    if not texts:
        return []

    headers = {"Content-Type": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = f"Bearer {settings.llm_api_key}"
    body: dict[str, Any] = {
        "model": settings.llm_embedding_model,
        "input": texts,
        "dimensions": settings.llm_embedding_dimensions,
    }
    try:
        async with httpx.AsyncClient(
            timeout=settings.llm_timeout_seconds,
            transport=transport,
        ) as client:
            response = await client.post(
                f"{settings.llm_base_url.rstrip('/')}/embeddings",
                headers=headers,
                json=body,
            )
        response.raise_for_status()
        payload = response.json()
        rows = sorted(payload["data"], key=lambda row: row["index"])
        vectors = [row["embedding"] for row in rows]
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise EmbeddingError(f"Embedding request failed: {type(exc).__name__}") from exc

    if len(vectors) != len(texts):
        raise EmbeddingError("Embedding response count did not match input count")
    if any(len(vector) != settings.llm_embedding_dimensions for vector in vectors):
        raise EmbeddingError("Embedding response had unexpected dimensions")
    if any(not isinstance(value, (int, float)) for vector in vectors for value in vector):
        raise EmbeddingError("Embedding response contained a non-numeric value")
    log.info(
        "document_embeddings",
        model=settings.llm_embedding_model,
        count=len(vectors),
        dimensions=settings.llm_embedding_dimensions,
    )
    return vectors
