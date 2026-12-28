"""Thin HTTP clients for Firecrawl (web scraping) and Gemini (LLM + embeddings)."""

import base64
import json
import logging
import math
import socket
import threading
import time

import httpx

from . import config

log = logging.getLogger(__name__)


class ApiError(RuntimeError):
    pass


def wait_online(max_checks: int = 60, pause: float = 10.0) -> bool:
    """Wait (up to ~10 minutes) for a working internet connection. A laptop that just woke from sleep, or wakes
    briefly in the background, often has none yet, and scans started then would fail for no real reason."""
    for check in range(max_checks):
        for host in ("ec.europa.eu", "api.firecrawl.dev"):
            try:
                socket.getaddrinfo(host, 443)
                if check:
                    log.info("Back online")
                return True
            except OSError:
                pass
        if check == 0:
            log.warning("No internet connection - waiting")
        time.sleep(pause)
    return False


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
            if isinstance(e, httpx.ConnectError):
                wait_online()


class _Retryable(Exception):
    pass


# ---------------------------------------------------------------- Firecrawl

FIRECRAWL_URL = "https://api.firecrawl.dev/v2"


_key_state: dict = {"order": None, "checked": 0.0, "exhausted": {}}
_key_lock = threading.Lock()


def _mask(key: str) -> str:
    return f"…{key[-4:]}"


def firecrawl_credits_for(key: str) -> dict | None:
    try:
        r = httpx.get(f"{FIRECRAWL_URL}/team/credit-usage", headers={"Authorization": f"Bearer {key}"}, timeout=15)
        return r.json().get("data")
    except Exception:  # noqa: BLE001 - informational only
        return None


def _key_order() -> list[str]:
    """Keys with credits left first, the one whose billing period ends soonest first (use expiring credits first)."""
    keys = config.FIRECRAWL_API_KEYS
    if len(keys) <= 1:
        return keys
    with _key_lock:
        now = time.time()
        if _key_state["order"] is None or now - _key_state["checked"] > 600:
            info = {k: firecrawl_credits_for(k) or {} for k in keys}

            def rank(k):
                d = info[k]
                left = d.get("remainingCredits")
                empty = left is not None and left <= 0
                return (empty, d.get("billingPeriodEnd") or "9999", keys.index(k))

            _key_state["order"] = sorted(keys, key=rank)
            _key_state["checked"] = now
        exhausted = {k for k, t in _key_state["exhausted"].items() if now - t < 3600}
        order = _key_state["order"]
        return [k for k in order if k not in exhausted] + [k for k in order if k in exhausted]


def _out_of_credits(status: int, data: dict) -> bool:
    err = str(data.get("error") or "").lower()
    return status == 402 or "insufficient credits" in err or "credits" in err and ("exceed" in err or "limit" in err)


def firecrawl_scrape(url: str, *, formats=("markdown", "links"), only_main_content: bool = True) -> dict:
    """Scrape one page. Returns Firecrawl's `data` object (markdown, links, metadata).
    Tries the configured keys in order and moves to the next key when one is out of credits."""
    keys = _key_order()
    if not keys:
        raise ApiError("FIRECRAWL_API_KEY is not set")
    last_error = None
    for key in keys:
        def call(key=key):
            r = httpx.post(
                f"{FIRECRAWL_URL}/scrape",
                headers={"Authorization": f"Bearer {key}"},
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
            if _out_of_credits(r.status_code, data):
                return {"__no_credits__": data.get("error") or f"HTTP {r.status_code}"}
            if not data.get("success"):
                raise ApiError(f"Firecrawl error for {url}: {data.get('error') or r.status_code}")
            return data["data"]

        result = _retrying(call, what=f"Firecrawl scrape {url}")
        if "__no_credits__" in result:
            last_error = result["__no_credits__"]
            log.warning("Firecrawl key %s is out of credits (%s) - trying the next key", _mask(key), last_error)
            with _key_lock:
                _key_state["exhausted"][key] = time.time()
            continue
        return result
    raise ApiError(f"All Firecrawl keys are out of credits: {last_error}")


def firecrawl_credits_all() -> list[dict]:
    """Credit usage per configured key, in the order the keys are used."""
    out = []
    for k in _key_order():
        d = firecrawl_credits_for(k)
        if d:
            out.append({**d, "key": _mask(k)})
    return out


def firecrawl_credits() -> dict | None:
    keys = _key_order()
    return firecrawl_credits_for(keys[0]) if keys else None


# ------------------------------------------------------------------- Gemini

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"


def gemini_json(prompt: str, schema: dict, *, system: str | None = None, temperature: float = 0.1, pdfs: list[bytes] = ()):
    """Call Gemini with a response schema and return the parsed JSON."""
    if not config.GEMINI_API_KEY:
        raise ApiError("GEMINI_API_KEY is not set")
    body = {
        "contents": [{"role": "user", "parts": [
            *({"inlineData": {"mimeType": "application/pdf", "data": base64.b64encode(p).decode()}} for p in pdfs),
            {"text": prompt}]}],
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
