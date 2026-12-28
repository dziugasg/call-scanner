"""Persisting calls: matching/de-duplication, change tracking and notifications."""

import hashlib
import json
import re
import sqlite3
import unicodedata
from datetime import date
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .db import dumps, loads, now, today

# Fields compared between consecutive listing snapshots / detail extractions.
LISTING_FIELDS = ["title", "opening_date", "deadline", "status", "budget_eur"]
FIELD_LABELS = {
    "title": "Title",
    "programme": "Programme",
    "opening_date": "Opening date",
    "deadline": "Deadline",
    "status": "Status",
    "budget_eur": "Budget",
    "budget_text": "Budget",
    "funding_per_project": "Funding per project",
    "eligibility": "Eligibility",
    "documents": "Documents",
    "description": "Description",
}


# ----------------------------------------------------------------- helpers

def canonical_url(url: str) -> str:
    p = urlsplit(url.strip())
    host = p.netloc.lower().removeprefix("www.")
    path = re.sub(r"/+$", "", p.path) or "/"
    query = urlencode(sorted((k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith("utm_")))
    return urlunsplit(("https", host, path, query, ""))


def title_key(title: str) -> str:
    t = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


CALL_NUMBER = re.compile(r"(?<![\w-])\d{2}-\d{3}-[A-Z](?![\w-])")


def call_number(text: str | None) -> str | None:
    """The official number of a Lithuanian EU-funds call (e.g. 02-131-K), if the text names exactly one."""
    found = set(CALL_NUMBER.findall(text or ""))
    return found.pop() if len(found) == 1 else None


def text_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode()).hexdigest()[:16]


def effective_status(status: str | None, deadline: str | None, opening_date: str | None = None) -> str:
    t = today()
    if deadline and deadline < t:
        return "closed"
    if status in (None, "", "unknown"):
        if opening_date and opening_date > t:
            return "forthcoming"
        return "open" if deadline else "unknown"
    if status == "forthcoming" and opening_date and opening_date <= t and deadline:
        return "open"
    return status


def _valid_date(value) -> str | None:
    if not value:
        return None
    m = re.match(r"(\d{4}-\d{2}-\d{2})", str(value))
    if not m:
        return None
    try:
        date.fromisoformat(m.group(1))
        return m.group(1)
    except ValueError:
        return None


def _num(value) -> float | None:
    try:
        v = float(value)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def fmt_value(field: str, value) -> str | None:
    if value is None or value == "":
        return None
    if field == "budget_eur":
        return f"€{float(value):,.0f}".replace(",", " ")
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def normalize_item(item: dict) -> dict:
    """Clean an extracted call dict in place-ish and return it."""
    out = dict(item)
    out["title"] = re.sub(r"\s+", " ", (item.get("title") or "").strip())
    for f in ("opening_date", "deadline"):
        out[f] = _valid_date(item.get(f))
    out["budget_eur"] = _num(item.get("budget_eur"))
    out["deadline_is_estimate"] = bool(item.get("deadline_is_estimate"))
    out["status"] = effective_status(item.get("status"), out["deadline"], out["opening_date"])
    return out


# ------------------------------------------------------------ notifications

def notify(conn: sqlite3.Connection, kind: str, message: str, *, call_id=None, source_id=None) -> None:
    conn.execute(
        "INSERT INTO notifications (created_at, kind, call_id, source_id, message) VALUES (?,?,?,?,?)",
        (now(), kind, call_id, source_id, message),
    )


def record_changes(conn, call: sqlite3.Row, changes: list[tuple[str, object, object]]) -> None:
    """changes: [(field, old, new)] -> history rows, updated_at, and a notification if the call is saved."""
    if not changes:
        return
    ts = now()
    for field, old, new in changes:
        conn.execute(
            "INSERT INTO call_changes (call_id, changed_at, field, old_value, new_value) VALUES (?,?,?,?,?)",
            (call["id"], ts, field, fmt_value(field, old), fmt_value(field, new)),
        )
    conn.execute("UPDATE calls SET updated_at = ? WHERE id = ?", (ts, call["id"]))
    if call["saved"]:
        parts = []
        for field, old, new in changes[:4]:
            label = FIELD_LABELS.get(field, field)
            if field in ("eligibility", "description", "documents"):
                parts.append(f"{label} updated")
            else:
                parts.append(f"{label}: {fmt_value(field, old) or '—'} → {fmt_value(field, new) or '—'}")
        notify(conn, "change", f"{call['title'][:120]} — " + "; ".join(parts), call_id=call["id"])


# ---------------------------------------------------------------- matching

def find_existing(conn, source_id: int, canon: str, item: dict):
    row = conn.execute(
        "SELECT c.* FROM call_sources cs JOIN calls c ON c.id = cs.call_id WHERE cs.canonical_url = ?", (canon,)
    ).fetchone()
    if row:
        return row, "url"
    if item.get("external_id"):
        row = conn.execute(
            "SELECT * FROM calls WHERE source_id = ? AND external_id = ?", (source_id, item["external_id"])
        ).fetchone()
        if row:
            return row, "external_id"
    tk = title_key(item["title"])
    if len(tk) >= 15:
        # Same title already listed by a *different* website -> same call.
        row = conn.execute(
            """SELECT * FROM calls WHERE title_key = ? AND source_id != ?
               AND id NOT IN (SELECT call_id FROM call_sources WHERE source_id = ?) LIMIT 1""",
            (tk, source_id, source_id),
        ).fetchone()
        if row:
            return row, "title"
    return None, None


def upsert_listing_item(conn, source: sqlite3.Row, item: dict, canon: str) -> tuple[int, bool]:
    """Insert or update a call seen on a listing (or API result). Returns (call_id, is_new)."""
    item = normalize_item(item)
    ts = now()
    snapshot = {f: item.get(f) for f in LISTING_FIELDS}
    snapshot["deadline_is_estimate"] = item["deadline_is_estimate"]
    existing, reason = find_existing(conn, source["id"], canon, item)

    if existing is None:
        cur = conn.execute(
            """INSERT INTO calls (source_id, url, canonical_url, title_key, external_id, title, programme, summary,
                 description, opening_date, deadline, deadline_note, deadline_is_estimate, status, budget_text,
                 budget_eur, funding_per_project, eligibility, documents, keywords, listing_hash, extra,
                 first_seen_at, last_seen_at, needs_detail)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)""",
            (
                source["id"], item["url"], canon, title_key(item["title"]), item.get("external_id"), item["title"],
                item.get("programme"), item.get("summary"), item.get("description"), item["opening_date"],
                item["deadline"], item.get("deadline_note"), int(item["deadline_is_estimate"]), item["status"],
                item.get("budget_text"), item["budget_eur"], item.get("funding_per_project"),
                item.get("eligibility"), dumps(item.get("documents") or []), item.get("keywords"),
                text_hash(dumps(snapshot)), dumps({**(item.get("extra") or {}), "listing": snapshot}), ts, ts,
            ),
        )
        call_id = cur.lastrowid
        conn.execute(
            "INSERT INTO call_sources (call_id, source_id, url, canonical_url, first_seen_at, match_reason) VALUES (?,?,?,?,?,?)",
            (call_id, source["id"], item["url"], canon, ts, "primary"),
        )
        return call_id, True

    call_id = existing["id"]
    linked = conn.execute(
        "SELECT 1 FROM call_sources WHERE call_id = ? AND source_id = ?", (call_id, source["id"])
    ).fetchone()
    if not linked:
        conn.execute(
            "INSERT OR IGNORE INTO call_sources (call_id, source_id, url, canonical_url, first_seen_at, match_reason) VALUES (?,?,?,?,?,?)",
            (call_id, source["id"], item["url"], canon, ts, reason),
        )
    if existing["source_id"] != source["id"]:
        return call_id, False  # listed elsewhere too; the primary source owns the data

    conn.execute("UPDATE calls SET last_seen_at = ?, removed_from_source = 0 WHERE id = ?", (ts, call_id))
    # Fill gaps (e.g. a field the source did not provide last time) without recording them as changes.
    _update(conn, call_id, {f: item[f] for f in ("programme", "summary", "keywords", "external_id", "description",
                                                 "eligibility", "deadline_note")
                            if item.get(f) and not existing[f]})
    new_hash = text_hash(dumps(snapshot))
    if existing["listing_hash"] == new_hash:
        return call_id, False

    # The listing entry changed. Compare against the *previous listing snapshot* (not the detail-enriched values)
    # so that a listing that shows less detail than the call page never causes flip-flopping.
    extra = loads(existing["extra"], {})
    prev = extra.get("listing") or {}
    changes, updates = [], {}
    for f in LISTING_FIELDS:
        new, old_listing = snapshot.get(f), prev.get(f)
        if new is None or new == old_listing:
            continue
        if f == "title" and title_key(new) == title_key(old_listing or ""):
            continue
        if f == "deadline" and (snapshot["deadline_is_estimate"] or prev.get("deadline_is_estimate")) and old_listing:
            if abs((date.fromisoformat(new) - date.fromisoformat(old_listing)).days) <= 3:
                continue  # countdown-derived dates drift; ignore small differences
        current = existing[f]
        if new != current:
            updates[f] = new
            changes.append((f, current, new))
    if (existing["status"] == "closed" and "deadline" in updates and updates["deadline"] >= today()
            and snapshot["status"] in ("open", "forthcoming")):
        updates["status"] = snapshot["status"]  # closed when a cut-off passed, but there is a next one
    if "budget_eur" in updates and item.get("budget_text"):
        updates["budget_text"] = item["budget_text"]
    if "title" in updates:
        updates["title_key"] = title_key(updates["title"])
    if "deadline" in updates:
        updates["deadline_is_estimate"] = int(snapshot["deadline_is_estimate"])
        updates["deadline_note"] = item.get("deadline_note")  # the old note describes the old dates
    extra["listing"] = snapshot
    updates.update(listing_hash=new_hash, extra=dumps(extra))
    if existing["detail_fetched_at"]:
        updates["needs_detail"] = 1  # re-check the call page on the next enrichment pass
    _update(conn, call_id, updates)
    record_changes(conn, existing, [c for c in changes if c[0] != "status" or c[2] != "closed" or existing["saved"]])
    return call_id, False


def _update(conn, call_id: int, values: dict) -> None:
    if not values:
        return
    cols = ", ".join(f"{k} = ?" for k in values)
    conn.execute(f"UPDATE calls SET {cols} WHERE id = ?", (*values.values(), call_id))


DETAIL_TEXT_FIELDS = {"eligibility", "funding_per_project", "description", "programme", "deadline_note", "budget_text"}


def apply_detail(conn, call: sqlite3.Row, detail: dict, content_hash: str) -> list:
    """Merge a detail-page extraction into a call. Returns the list of recorded changes."""
    d = normalize_item(detail)
    first = call["detail_fetched_at"] is None
    docs = [x for x in (detail.get("documents") or []) if x.get("url")]
    updates = {
        "detail_hash": content_hash,
        "detail_fetched_at": now(),
        "detail_error": None,
        "needs_detail": 0,
    }
    changes = []

    if first:
        for f in ("programme", "description", "opening_date", "deadline", "deadline_note", "budget_text",
                  "budget_eur", "funding_per_project", "eligibility"):
            if d.get(f) not in (None, ""):
                updates[f] = d[f]
        if d.get("deadline"):
            updates["deadline_is_estimate"] = 0
        if d.get("status") and d["status"] != "unknown":
            updates["status"] = d["status"]
        if detail.get("identifier") and not call["external_id"]:
            updates["external_id"] = detail["identifier"]
        updates["documents"] = dumps(docs)
        _update(conn, call["id"], updates)
        return changes

    # Deterministic comparison for structured fields
    for f in ("opening_date", "deadline", "budget_eur"):
        new = d.get(f)
        if new is not None and new != call[f]:
            changes.append((f, call[f], new))
            updates[f] = new
    if d.get("status") not in (None, "unknown") and d["status"] != call["status"]:
        changes.append(("status", call["status"], d["status"]))
        updates["status"] = d["status"]
    if "deadline" in updates:
        updates["deadline_is_estimate"] = 0
        updates["deadline_note"] = d.get("deadline_note")  # the old note describes the old dates
    if d.get("title") and title_key(d["title"]) != call["title_key"]:
        changes.append(("title", call["title"], d["title"]))
        updates.update(title=d["title"], title_key=title_key(d["title"]))

    old_docs = loads(call["documents"], [])
    old_urls = {canonical_url(x["url"]) for x in old_docs if x.get("url")}
    new_urls = {canonical_url(x["url"]) for x in docs}
    if docs and new_urls != old_urls:
        added = [x["title"] for x in docs if canonical_url(x["url"]) not in old_urls]
        removed = [x["title"] for x in old_docs if x.get("url") and canonical_url(x["url"]) not in new_urls]
        if added or removed:
            summary = "; ".join([*(f"+ {t}" for t in added[:5]), *(f"− {t}" for t in removed[:5])])
            changes.append(("documents", None, summary))
        updates["documents"] = dumps(docs)

    # Free-text fields only change when the model flags a material change (avoids rewording noise).
    flagged = {c.get("field", "").lower() for c in detail.get("material_changes") or []}
    for f in DETAIL_TEXT_FIELDS:
        new = d.get(f)
        if not new or new == call[f]:
            continue
        if call[f] in (None, ""):
            updates[f] = new  # fill gaps silently
        elif any(f in x or x in f for x in flagged):
            updates[f] = new
            if f in ("eligibility", "funding_per_project", "description"):
                changes.append((f, call[f], new))
    if "budget_eur" in updates and d.get("budget_text"):
        updates["budget_text"] = d["budget_text"]
    _update(conn, call["id"], updates)
    record_changes(conn, call, changes)
    return changes


# All websites a call `c` is listed on, for queries that show the source: "ES investicijos + Inovacijų agentūra"
SOURCE_NAMES = """COALESCE((SELECT group_concat(name, ' + ') FROM (SELECT DISTINCT src.name FROM call_sources cs
    JOIN sources src ON src.id = cs.source_id WHERE cs.call_id = c.id ORDER BY src.id != c.source_id, cs.id)), s.name)"""

MERGE_FILL = ("external_id", "programme", "summary", "description", "opening_date", "deadline_note", "budget_text",
              "budget_eur", "funding_per_project", "eligibility", "keywords")


def merge_into(conn, duplicate_id: int, keep_id: int, reason: str) -> None:
    """Fold a duplicate call into another one: all its websites, details, marks and project idea move along."""
    dup = conn.execute("SELECT * FROM calls WHERE id = ?", (duplicate_id,)).fetchone()
    keep = conn.execute("SELECT * FROM calls WHERE id = ?", (keep_id,)).fetchone()
    updates = {f: dup[f] for f in MERGE_FILL if dup[f] not in (None, "") and keep[f] in (None, "")}
    if dup["deadline"] and (not keep["deadline"] or (keep["deadline_is_estimate"] and not dup["deadline_is_estimate"])):
        updates.update(deadline=dup["deadline"], deadline_is_estimate=dup["deadline_is_estimate"])
    if dup["manual_rank"] is not None and (keep["manual_rank"] is None or dup["manual_rank"] < keep["manual_rank"]):
        updates["manual_rank"] = dup["manual_rank"]
    if dup["color"] and not keep["color"]:
        updates["color"] = dup["color"]
    if not loads(keep["documents"], []) and loads(dup["documents"], []):
        updates["documents"] = dup["documents"]
    saved = int(keep["saved"] or dup["saved"])
    updates.update(
        saved=saved,
        dismissed=int(not saved and (keep["dismissed"] or dup["dismissed"])),
        seen=max(keep["seen"], dup["seen"]),
        removed_from_source=min(keep["removed_from_source"], dup["removed_from_source"]),
        first_seen_at=min(keep["first_seen_at"], dup["first_seen_at"]),
    )
    _update(conn, keep_id, updates)
    conn.execute("UPDATE call_sources SET call_id = ?, match_reason = ? WHERE call_id = ?", (keep_id, reason, duplicate_id))
    conn.execute("UPDATE call_changes SET call_id = ? WHERE call_id = ?", (keep_id, duplicate_id))
    conn.execute("UPDATE notifications SET call_id = ? WHERE call_id = ?", (keep_id, duplicate_id))
    if conn.execute("SELECT 1 FROM project_ideas WHERE call_id = ? AND saved = 1", (duplicate_id,)).fetchone():
        conn.execute("DELETE FROM project_ideas WHERE call_id = ? AND saved = 0", (keep_id,))
    for table in ("project_ideas", "idea_screens"):  # one per call: only moves if the kept call has none
        conn.execute(f"UPDATE OR IGNORE {table} SET call_id = ? WHERE call_id = ?", (keep_id, duplicate_id))
    conn.execute("UPDATE call_redirects SET call_id = ? WHERE call_id = ?", (keep_id, duplicate_id))
    conn.execute("INSERT OR REPLACE INTO call_redirects (old_id, call_id) VALUES (?, ?)", (duplicate_id, keep_id))
    conn.execute("DELETE FROM calls WHERE id = ?", (duplicate_id,))
