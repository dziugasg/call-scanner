"""EU Funding & Tenders Portal source, via the portal's public search API (no scraping credits needed).

The portal page (…/opportunities/calls-for-proposals) is a JavaScript app backed by this API, so we query the
API directly for open and forthcoming grants, cascade-funding calls and calls for proposals.
"""

import html
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import httpx

from .. import store
from ..db import dumps, loads, now, today

log = logging.getLogger(__name__)

API = "https://api.tech.ec.europa.eu/search-api/prod/rest"
PORTAL = "https://ec.europa.eu/info/funding-tenders/opportunities/portal/screen/opportunities"
DATA = "https://ec.europa.eu/info/funding-tenders/opportunities/data"
TYPES = {"1": "Grant topic", "2": "Call for proposals", "8": "Cascade funding"}
STATUS = {"31094501": "forthcoming", "31094502": "open", "31094503": "closed"}
QUERY = {"bool": {"must": [{"terms": {"type": list(TYPES)}}, {"terms": {"status": ["31094501", "31094502"]}}]}}


def _post(endpoint: str, *, page: int | None = None, page_size: int = 100) -> dict:
    files = {
        "query": (None, json.dumps(QUERY), "application/json"),
        "languages": (None, '["en"]', "application/json"),
    }
    params = {"apiKey": "SEDIA", "text": "***"}
    if page is not None:  # search endpoint only (the facet endpoint rejects paging/sorting)
        params.update(pageSize=page_size, pageNumber=page)
        files["sort"] = (None, json.dumps({"field": "sortStatus", "order": "ASC"}), "application/json")
    for attempt in range(3):
        try:
            r = httpx.post(f"{API}/{endpoint}", params=params, files=files, timeout=60)
            r.raise_for_status()
            return r.json()
        except (httpx.HTTPError, ValueError):
            if attempt == 2:
                raise
    return {}


def _first(meta: dict, key: str):
    v = meta.get(key)
    if isinstance(v, list):
        return v[0] if v else None
    return v


def _date(value) -> str | None:
    if not value:
        return None
    if isinstance(value, (int, float)) or str(value).isdigit():
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).date().isoformat()
    return str(value)[:10]


def html_to_text(raw: str | None, limit: int | None = None) -> str | None:
    if not raw:
        return None
    t = re.sub(r"(?i)<\s*(br|/p|/li|/h\d|/div|/tr)\s*/?>", "\n", raw)
    t = re.sub(r"(?i)<li[^>]*>", "• ", t)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t))
    t = re.sub(r"[ \t\xa0]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n", t).strip()
    if limit and len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0] + " …"
    return t


def programme_names() -> dict[str, str]:
    try:
        data = _post("facet")
    except (httpx.HTTPError, ValueError) as e:
        log.warning("Could not load EU programme names: %s", e)
        return {}
    for facet in data.get("facets", []):
        if facet.get("name") == "frameworkProgramme":
            return {v["rawValue"]: v["value"] for v in facet.get("values", [])}
    return {}


def fetch_all() -> list[dict]:
    first = _post("search", page=1)
    results = list(first.get("results", []))
    total = int(first.get("totalResults") or 0)
    pages = min(30, (total + 99) // 100)
    for p in range(2, pages + 1):
        results.extend(_post("search", page=p).get("results", []))
    return results


def to_item(result: dict, programmes: dict[str, str]) -> dict | None:
    m = result.get("metadata", {})
    ctype = _first(m, "type")
    # `reference` is unique per result; ccm2Id/URL are shared by several cascade-funding calls of one project.
    ext_id = result.get("reference") or _first(m, "ccm2Id") or _first(m, "identifier")
    if not ext_id:
        return None
    identifier = _first(m, "identifier") or ""
    deadlines = sorted({_date(d) for d in (m.get("deadlineDate") or []) if d})
    t = today()
    upcoming = [d for d in deadlines if d >= t]
    if deadlines and not upcoming:
        return None  # the search index still lists some long-closed topics as "open"
    deadline = upcoming[0] if upcoming else None
    note = None
    if len(deadlines) > 1:
        note = f"{_first(m, 'deadlineModel') or 'multiple deadlines'}: " + ", ".join(deadlines)
    opening = _date(_first(m, "startDate"))
    status = STATUS.get(_first(m, "status") or "", "unknown")
    if status == "forthcoming" and opening and opening <= t:
        status = "open"
    prog = programmes.get(_first(m, "frameworkProgramme") or "", None)
    title = _first(m, "title") or _first(m, "callTitle") or identifier
    call_title = _first(m, "callTitle")

    item = {
        "external_id": str(ext_id),
        "status": status,
        "opening_date": opening,
        "deadline": deadline,
        "deadline_note": note,
        "programme": prog,
        "extra": {"type": TYPES.get(ctype, ctype), "identifier": identifier},
    }
    kw = []
    try:
        kw = json.loads(_first(m, "keywords") or "[]")
    except (TypeError, ValueError):
        kw = m.get("keywords") or []
    kw += m.get("typesOfAction") or []
    item["keywords"] = ", ".join(dict.fromkeys(str(k) for k in kw if k))[:800] or None

    if ctype == "1":
        # Some topic titles are generic ("Short proposal"); prefix them with the call name.
        item["title"] = f"{call_title} – {title}" if call_title and len(title) < 35 and call_title not in title else title
        item["url"] = f"{PORTAL}/topic-details/{identifier.lower()}"
        item["summary"] = f"{identifier} · {call_title}" if call_title else identifier
        item["extra"]["details_json"] = f"{DATA}/topicDetails/{identifier.lower()}.json"
    else:
        item["title"] = call_title or title
        item["url"] = _first(m, "url") or result.get("url")
        item["summary"] = f"{TYPES.get(ctype, '')}: {_first(m, 'projectAcronym') or title}"
        item["description"] = html_to_text(_first(m, "description"), 4000)
        item["budget_eur"] = _first(m, "budget")
        if item["budget_eur"]:
            item["budget_text"] = f"€{float(item['budget_eur']):,.0f}".replace(",", " ")
        info = html_to_text(_first(m, "furtherInformation"), 1500)
        if info:
            item["eligibility"] = info
    return item


def scan_listing(conn, source, stats) -> None:
    programmes = programme_names()
    results = fetch_all()
    seen: set[int] = set()
    for r in results:
        item = to_item(r, programmes)
        if not item or not item.get("url"):
            continue
        canon = store.canonical_url(item["url"])
        if item["extra"]["type"] != TYPES["1"]:
            canon += f"#{item['external_id']}"  # several cascade calls can share one portal page
        call_id, is_new = store.upsert_listing_item(conn, source, item, canon)
        seen.add(call_id)
        if is_new:
            stats.new_ids.append(call_id)
    conn.commit()
    if not seen:
        raise RuntimeError("The EU portal API returned no open or forthcoming calls")
    stats.found = len(seen)
    rows = conn.execute("SELECT id FROM calls WHERE source_id = ? AND removed_from_source = 0", (source["id"],)).fetchall()
    for row in rows:
        if row["id"] not in seen:
            conn.execute("UPDATE calls SET removed_from_source = 1 WHERE id = ?", (row["id"],))
    conn.commit()


# ------------------------------------------------------------- topic details

def _topic_details(url: str) -> dict | None:
    try:
        r = httpx.get(url, timeout=30)
        r.raise_for_status()
        data = r.json()
        return data.get("TopicDetails", data)
    except (httpx.HTTPError, ValueError) as e:
        log.info("Topic details unavailable (%s): %s", url, e)
        return None


def _parse_details(t: dict, identifier: str) -> dict:
    out = {"description": html_to_text(t.get("description"), 5000), "eligibility": html_to_text(t.get("conditions"), 2500)}
    budget_total, mins, maxs, grants = 0.0, [], [], 0
    bmap = (t.get("budgetOverviewJSONItem") or {}).get("budgetTopicActionMap") or {}
    for entries in bmap.values():
        for e in entries if isinstance(entries, list) else [entries]:
            if identifier and identifier not in (e.get("action") or ""):
                continue
            budget_total += sum(float(v) for v in (e.get("budgetYearMap") or {}).values() if v)
            if e.get("minContribution"):
                mins.append(float(e["minContribution"]))
            if e.get("maxContribution"):
                maxs.append(float(e["maxContribution"]))
            grants += int(e.get("expectedGrants") or 0)
    if budget_total:
        out["budget_eur"] = budget_total
        out["budget_text"] = f"€{budget_total:,.0f}".replace(",", " ")
    if mins or maxs:
        lo, hi = (min(mins) if mins else None), (max(maxs) if maxs else None)
        rng = f"€{lo:,.0f}–€{hi:,.0f}" if lo and hi and lo != hi else f"€{(hi or lo):,.0f}"
        out["funding_per_project"] = rng.replace(",", " ") + " per project" + (f", ~{grants} grants" if grants else "")
    actions = t.get("actions") or []
    if actions:
        a = actions[0]
        st = ((a.get("status") or {}).get("abbreviation") or "").lower()
        if st in ("open", "forthcoming", "closed"):
            out["status"] = st
        deadlines = sorted(_date(d) for d in a.get("deadlineDates") or [] if d)
        upcoming = [d for d in deadlines if d >= today()]
        if deadlines:
            out["deadline"] = upcoming[0] if upcoming else deadlines[-1]
        if a.get("plannedOpeningDate"):
            out["opening_date"] = _date(a["plannedOpeningDate"])
    docs = []
    for key in ("links", "additionalDossiers", "infoPackDossiers"):
        for d in t.get(key) or []:
            if isinstance(d, dict) and d.get("url"):
                docs.append({"title": d.get("title") or d.get("fileName") or d["url"], "url": d["url"]})
    out["documents"] = docs
    return out


def refresh_details(conn, calls: list) -> int:
    """Fetch topic details (free JSON) for grant topics and merge them, tracking changes."""
    todo = []
    for c in calls:
        extra = loads(c["extra"], {})
        if extra.get("details_json"):
            todo.append((c, extra))
    if not todo:
        return 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        fetched = list(pool.map(lambda ce: _topic_details(ce[1]["details_json"]), todo))
    n = 0
    for (call, extra), t in zip(todo, fetched):
        if not t:
            continue
        detail = _parse_details(t, extra.get("identifier", ""))
        content_hash = store.text_hash(dumps(detail))
        if call["detail_hash"] == content_hash:
            conn.execute("UPDATE calls SET detail_fetched_at = ?, needs_detail = 0 WHERE id = ?", (now(), call["id"]))
            continue
        # Structured source data: every difference is a real change, so flag text fields as changed.
        detail["material_changes"] = [{"field": f} for f in ("eligibility", "description", "funding_per_project")]
        store.apply_detail(conn, call, {**detail, "title": call["title"]}, content_hash)
        n += 1
    conn.commit()
    return n
