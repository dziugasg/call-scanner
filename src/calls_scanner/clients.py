"""Thin HTTP clients for Firecrawl (web scraping) and Gemini (LLM + embeddings)."""

import json
import logging
import math
import time

import httpx

from . import config

log = logging.getLogger(__name__)


class ApiError(RuntimeError):
    pass


def _retrying(fn, *, attempts: int = 4, what: str = "request"):
    delay = 3.0
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except (httpx.TransportError, _Retryable) as e:
            if attempt == attempts:
                raise ApiError(f"{what} failed after {attempts} attempts: {e}") from e
            log.warning("%s failed (%s), retrying in %.0fs", what, e, delay)
            time.sleep(delay)
            delay *= 2


class _Retryable(Exception):
    pass


# ---------------------------------------------------------------- Firecrawl

FIRECRAWL_URL = "https://api.firecrawl.dev/v2"


def firecrawl_scrape(url: str, *, formats=("markdown", "links"), only_main_content: bool = True) -> dict:
    """Scrape one page. Returns Firecrawl's `data` object (markdown, links, metadata)."""
    if not config.FIRECRAWL_API_KEY:
        raise ApiError("FIRECRAWL_API_KEY is not set")

    def call():
        r = httpx.post(
            f"{FIRECRAWL_URL}/scrape",
            headers={"Authorization": f"Bearer {config.FIRECRAWL_API_KEY}"},
            json={
                "url": url,
                "formats": list(formats),
                "onlyMainContent": only_main_content,
                "maxAge": 0,  # always fetch live: this is a monitor
                "timeout": 90000,
                "blockAds": True,
                "removeBase64Images": True,
            },
            timeout=150,
        )
        if r.status_code in (429, 500, 502, 503, 504):
            raise _Retryable(f"HTTP {r.status_code}")
        try:
            data = r.json()
        except ValueError:
            raise ApiError(f"Firecrawl returned non-JSON (HTTP {r.status_code})")
        if not data.get("success"):
            raise ApiError(f"Firecrawl error for {url}: {data.get('error') or r.status_code}")
        return data["data"]

    return _retrying(call, what=f"Firecrawl scrape {url}")


def firecrawl_credits() -> dict | None:
    if not config.FIRECRAWL_API_KEY:
        return None
    try:
        r = httpx.get(
            f"{FIRECRAWL_URL}/team/credit-usage",
            headers={"Authorization": f"Bearer {config.FIRECRAWL_API_KEY}"},
            timeout=15,
        )
        return r.json().get("data")
    except Exception:  # noqa: BLE001 - informational only
        return None


# ------------------------------------------------------------------- Gemini

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"


def gemini_json(prompt: str, schema: dict, *, system: str | None = None, temperature: float = 0.1):
    """Call Gemini with a response schema and return the parsed JSON."""
    if not config.GEMINI_API_KEY:
        raise ApiError("GEMINI_API_KEY is not set")
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json",
            "responseSchema": schema,
        },
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}

    def call():
        r = httpx.post(
            f"{GEMINI_URL}/models/{config.GEMINI_MODEL}:generateContent",
            headers={"x-goog-api-key": config.GEMINI_API_KEY},
            json=body,
            timeout=300,
        )
        if r.status_code in (429, 500, 502, 503, 504):
            raise _Retryable(f"HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()
        if "error" in data:
            raise ApiError(f"Gemini error: {data['error'].get('message', data['error'])}")
        candidates = data.get("candidates") or []
        if not candidates:
            raise ApiError(f"Gemini returned no candidates: {str(data)[:300]}")
        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        try:
            return json.loads(text)
        except ValueError:
            # Truncated / malformed output: retry once more via the retry loop
            raise _Retryable(f"invalid JSON from Gemini (finish={candidates[0].get('finishReason')})")

    return _retrying(call, what="Gemini generateContent")


def gemini_embed(texts: list[str], *, task_type: str = "RETRIEVAL_DOCUMENT", dims: int = 768) -> list[list[float]]:
    """Embed texts (batched). Returned vectors are L2-normalised."""
    if not config.GEMINI_API_KEY:
        raise ApiError("GEMINI_API_KEY is not set")
    model = f"models/{config.GEMINI_EMBED_MODEL}"
    out: list[list[float]] = []
    for i in range(0, len(texts), 100):
        chunk = texts[i : i + 100]

        def call(chunk=chunk):
            r = httpx.post(
                f"{GEMINI_URL}/{model}:batchEmbedContents",
                headers={"x-goog-api-key": config.GEMINI_API_KEY},
                json={
                    "requests": [
                        {
                            "model": model,
                            "content": {"parts": [{"text": (t or " ")[:8000]}]},
                            "taskType": task_type,
                            "outputDimensionality": dims,
                        }
                        for t in chunk
                    ]
                },
                timeout=120,
            )
            if r.status_code in (429, 500, 502, 503, 504):
                raise _Retryable(f"HTTP {r.status_code}")
            data = r.json()
            if "error" in data:
                raise ApiError(f"Gemini embed error: {data['error'].get('message')}")
            return [e["values"] for e in data["embeddings"]]

        for v in _retrying(call, what="Gemini embed"):
            norm = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / norm for x in v])
    return out
