"""Generic website source: Firecrawl scrapes the listing page, Claude extracts the calls."""

import logging
from urllib.parse import urljoin, urlsplit

from .. import ai, store
from ..clients import ApiError, firecrawl_scrape, require_claude
from ..db import now

log = logging.getLogger(__name__)


def scan_listing(conn, source, stats) -> None:
    require_claude()
    url = source["url"]
    pages = 0
    seen_ids: set[int] = set()
    visited: set[str] = set()
    listing_canons = set()

    while url and pages < max(1, source["max_pages"]):
        visited.add(store.canonical_url(url))
        page = firecrawl_scrape(url)
        pages += 1
        stats.credits += int((page.get("metadata") or {}).get("creditsUsed") or 1)
        markdown = page.get("markdown") or ""
        if not markdown.strip():
            raise ApiError(f"Empty page returned for {url}")
        listing_canons.add(store.canonical_url(url))

        result = ai.extract_listing(markdown, page.get("links") or [], url)
        items = result.get("items") or []
        batch_canons: dict[str, int] = {}
        for raw in items:
            if not (raw.get("title") or "").strip():
                continue
            item = dict(raw)
            item["url"] = urljoin(url, (raw.get("url") or "").strip()) or url
            canon = store.canonical_url(item["url"])
            batch_canons[canon] = batch_canons.get(canon, 0) + 1
            if canon in listing_canons or batch_canons[canon] > 1:
                # No dedicated page for this call: make the key unique per title.
                canon = f"{canon}#{store.title_key(item['title'])[:80]}"
            call_id, is_new = store.upsert_listing_item(conn, source, item, canon)
            seen_ids.add(call_id)
            if is_new:
                stats.new_ids.append(call_id)
        conn.commit()

        nxt = result.get("next_page_url")
        if not nxt:
            break
        nxt = urljoin(url, nxt)
        if urlsplit(nxt).netloc != urlsplit(url).netloc or store.canonical_url(nxt) in visited:
            break
        url = nxt

    if not seen_ids:
        raise ApiError("No funding calls could be extracted from the page (layout change or blocked page?)")
    stats.found = len(seen_ids)
    stats.pages = pages
    _mark_removed(conn, source["id"], seen_ids)


def _mark_removed(conn, source_id: int, seen_ids: set[int]) -> None:
    rows = conn.execute(
        "SELECT id FROM calls WHERE source_id = ? AND removed_from_source = 0", (source_id,)
    ).fetchall()
    gone = [r["id"] for r in rows if r["id"] not in seen_ids]
    for cid in gone:
        conn.execute("UPDATE calls SET removed_from_source = 1 WHERE id = ?", (cid,))
    conn.commit()


def detail_candidates(conn, source, prefs, limit: int, refresh_days: int, saved_refresh_days: int) -> list:
    """Calls whose own page should be (re)scraped: saved or relevant, and never/long-ago fetched or flagged."""
    threshold = prefs["min_relevance"]
    rows = conn.execute(
        """SELECT * FROM calls
           WHERE source_id = ? AND dismissed = 0 AND removed_from_source = 0
             AND COALESCE(status, '') != 'closed' AND (deadline IS NULL OR deadline >= date('now'))
             AND (saved = 1 OR relevance_score >= ?)
           ORDER BY saved DESC, relevance_score DESC""",
        (source["id"], threshold),
    ).fetchall()
    out = []
    for r in rows:
        if store.canonical_url(r["url"]) == store.canonical_url(source["url"]):
            continue  # no dedicated page
        if "/funding-tenders/opportunities/" in r["url"]:
            continue  # EU portal pages are JavaScript apps; the EU portal source covers these calls
        if r["detail_fetched_at"] is None or r["needs_detail"]:
            out.append(r)
            continue
        age_days = _age_days(r["detail_fetched_at"])
        if age_days >= (saved_refresh_days if r["saved"] else refresh_days):
            out.append(r)
    return out[:limit]


def _age_days(ts: str) -> float:
    from datetime import datetime

    try:
        return (datetime.fromisoformat(now()) - datetime.fromisoformat(ts)).total_seconds() / 86400
    except ValueError:
        return 999


def fetch_detail(conn, call, stats) -> tuple[bool, list]:
    """Scrape a call's own page and merge it. Returns (first_time, changes)."""
    try:
        require_claude()
        page = firecrawl_scrape(call["url"])
    except Exception as e:  # noqa: BLE001
        conn.execute("UPDATE calls SET detail_error = ?, needs_detail = 0 WHERE id = ?", (str(e)[:500], call["id"]))
        conn.commit()
        return False, []
    stats.credits += int((page.get("metadata") or {}).get("creditsUsed") or 1)
    markdown = page.get("markdown") or ""
    content_hash = store.text_hash(markdown)
    first = call["detail_fetched_at"] is None
    if not first and content_hash == call["detail_hash"]:
        conn.execute("UPDATE calls SET detail_fetched_at = ?, needs_detail = 0 WHERE id = ?", (now(), call["id"]))
        conn.commit()
        return False, []
    previous = None
    if not first:
        previous = {k: call[k] for k in ("title", "programme", "description", "opening_date", "deadline", "deadline_note",
                                         "status", "budget_text", "funding_per_project", "eligibility")}
        previous["documents"] = [d.get("title") for d in (store.loads(call["documents"], []) or [])]
    try:
        detail = ai.extract_detail(markdown, page.get("links") or [], call["url"], previous)
    except Exception as e:  # noqa: BLE001
        conn.execute("UPDATE calls SET detail_error = ? WHERE id = ?", (f"AI extraction failed: {e}"[:500], call["id"]))
        conn.commit()
        return False, []
    detail["identifier"] = detail.get("identifier") or store.call_number(markdown)
    changes = store.apply_detail(conn, call, detail, content_hash)
    conn.commit()
    return first, changes
