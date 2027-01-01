"""Clients for Firecrawl (web scraping) and Claude (all AI steps)."""

import base64
import json
import logging
import socket
import threading
import time

import anthropic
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


# ------------------------------------------------------------------- Claude

_claude_ok: dict = {"key": None, "at": 0.0}


def _claude() -> anthropic.Anthropic:
    key = config.anthropic_api_key()
    if not key:
        raise ApiError("No Claude API key - add ANTHROPIC_API_KEY to the .env file")
    return anthropic.Anthropic(api_key=key, max_retries=5, timeout=900)


def _api_error(e: anthropic.APIError) -> ApiError:
    if isinstance(e, anthropic.AuthenticationError):
        return ApiError("Claude API key is not valid - check ANTHROPIC_API_KEY in the .env file")
    if isinstance(e, anthropic.RateLimitError):
        return ApiError("Claude API rate limit reached, try again later")
    if isinstance(e, anthropic.APIConnectionError):
        return ApiError(f"Claude API could not be reached: {e}")
    return ApiError(f"Claude API error: {e.message}")


def require_claude() -> None:
    """Check the key before spending Firecrawl credits on a page Claude could not read. The check itself is free."""
    client = _claude()
    if _claude_ok["key"] == client.api_key and time.monotonic() - _claude_ok["at"] < 900:
        return
    try:
        client.models.retrieve(config.CLAUDE_MODEL)
    except anthropic.APIError as e:
        raise _api_error(e) from e
    _claude_ok.update(key=client.api_key, at=time.monotonic())


def json_schema(node):
    """Complete a schema for structured outputs: closed objects, and nullable fields always present."""
    if isinstance(node, list):
        return [json_schema(n) for n in node]
    if not isinstance(node, dict):
        return node
    out = {k: json_schema(v) for k, v in node.items()}
    if node.get("type") == "object":
        nullable = [k for k, v in node["properties"].items() if isinstance(v.get("type"), list)]
        out["required"] = list(dict.fromkeys([*node.get("required", []), *nullable]))
        out["additionalProperties"] = False
    return out


def claude_json(prompt: str, schema: dict, *, effort: str = "medium", context: str = "", pdfs: list[bytes] = ()):
    """Ask Claude for an answer that follows `schema` and return the parsed JSON.

    `context` is put before the prompt and cached: use it for long text shared by several requests in a row.
    """
    client = _claude()
    content = [{"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                               "data": base64.standard_b64encode(p).decode()}} for p in pdfs]
    if context:
        content.append({"type": "text", "text": context, "cache_control": {"type": "ephemeral"}})
    content.append({"type": "text", "text": prompt})
    request = {
        "model": config.CLAUDE_MODEL,
        "max_tokens": 64000,
        "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": json_schema(schema)}},
        "messages": [{"role": "user", "content": content}],
    }
    if "haiku" not in config.CLAUDE_MODEL:  # a wrongly declined request is answered by another Claude model
        request.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")

    problem = ""
    for _ in range(2):
        try:
            with client.beta.messages.stream(**request) as stream:
                message = stream.get_final_message()
        except anthropic.APIError as e:
            raise _api_error(e) from e
        u = message.usage
        log.info("Claude (%s): %s tokens in, %s from cache, %s out", effort,
                 u.input_tokens + (u.cache_creation_input_tokens or 0), u.cache_read_input_tokens or 0, u.output_tokens)
        if message.stop_reason == "refusal":
            raise ApiError("Claude declined the request")
        if message.stop_reason == "max_tokens":
            raise ApiError("Claude's answer was too long and got cut off")
        text = next((b.text for b in reversed(message.content) if b.type == "text"), "")
        if message.stop_reason == "end_turn":
            try:
                return json.loads(text)
            except ValueError:
                problem = "invalid JSON"
                continue
        problem = message.stop_reason or "no answer"  # e.g. schema_enforcement_failed: asking again can work
    raise ApiError(f"Claude gave no usable answer ({problem})")
