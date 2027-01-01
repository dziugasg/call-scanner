"""Relevance: interests profile, first selection by title, scoring and de-duplication (all judged by Claude)."""

import logging
from datetime import date

from . import ai, store
from .clients import ApiError
from .db import now, today

log = logging.getLogger(__name__)
SCORE_BATCH = 20
# What the "Relevant" tab shows, for queries on calls c
RELEVANT = """c.dismissed = 0 AND (c.saved = 1 OR c.relevance_score >= (SELECT min_relevance FROM preferences WHERE id = 1))"""


def get_prefs(conn):
    return conn.execute("SELECT * FROM preferences WHERE id = 1").fetchone()


def profile_text(prefs) -> str:
    parts = []
    if prefs["keywords"].strip():
        parts.append(f"Keywords: {prefs['keywords'].strip()}")
    if prefs["research_areas"].strip():
        parts.append(f"Research areas: {prefs['research_areas'].strip()}")
    if prefs["description"].strip():
        parts.append(f"Description of activities, capabilities and interests:\n{prefs['description'].strip()}")
    return "\n".join(parts)


def has_profile(prefs) -> bool:
    return bool(profile_text(prefs))


def save_prefs(conn, keywords: str, research_areas: str, description: str, min_relevance: int) -> bool:
    """Save preferences. Returns True if the profile text changed (scores must be reassessed)."""
    old = get_prefs(conn)
    changed = (keywords.strip(), research_areas.strip(), description.strip()) != (
        old["keywords"].strip(), old["research_areas"].strip(), old["description"].strip()
    )
    conn.execute(
        """UPDATE preferences SET keywords = ?, research_areas = ?, description = ?, min_relevance = ?,
           updated_at = ?, version = version + ? WHERE id = 1""",
        (keywords.strip(), research_areas.strip(), description.strip(), min_relevance, now(), int(changed)),
    )
    return changed


def shortlist(conn, source_id: int, limit: int) -> list[int]:
    """For a source with hundreds of calls: pick by title those worth scoring, among the calls not looked at since the
    interests last changed. Every call looked at is remembered, so each scan only asks about the new ones."""
    prefs = get_prefs(conn)
    rows = conn.execute(
        """SELECT * FROM calls WHERE source_id = ? AND dismissed = 0 AND removed_from_source = 0
           AND (deadline IS NULL OR deadline >= ?) AND COALESCE(status, '') != 'closed'
           AND COALESCE(relevance_version, -1) != ? AND COALESCE(shortlist_version, -1) != ? ORDER BY id""",
        (source_id, today(), prefs["version"], prefs["version"])).fetchall()
    if not rows:
        return []
    conn.commit()  # no write lock while waiting for Claude
    picked = ai.pick_calls(profile_text(prefs), rows, limit)
    conn.executemany("UPDATE calls SET shortlist_version = ? WHERE id = ?", [(prefs["version"], r["id"]) for r in rows])
    conn.executemany("UPDATE calls SET shortlist_version = NULL WHERE id = ?", [(i,) for i in picked])  # until scored
    conn.commit()
    return picked


DUP_NEIGHBOURS = 3


def duplicate_pairs(conn, call_ids: list[int]) -> tuple[list[tuple], list[tuple]]:
    """Find calls that may be the same as one of `call_ids`: (certain pairs with a reason, pairs for the AI to check)."""
    calls = {r["id"]: r for r in conn.execute("SELECT * FROM calls")}
    listed, urls = {}, {}
    for r in conn.execute("SELECT call_id, source_id, canonical_url FROM call_sources"):
        listed.setdefault(r["call_id"], set()).add(r["source_id"])
        urls[r["canonical_url"]] = r["call_id"]
    kinds = {r["id"]: r["kind"] for r in conn.execute("SELECT id, kind FROM sources")}
    numbers = {i: store.call_number(c["external_id"]) for i, c in calls.items()}
    links = {i: {urls.get(store.canonical_url(d["url"])) for d in store.loads(c["documents"], []) or [] if d.get("url")}
             for i, c in calls.items()}
    active = {i for i, c in calls.items()
              if store.effective_status(c["status"], c["deadline"], c["opening_date"]) != "closed"}
    alike = _alike(conn, [calls[i] for i in call_ids if i in active], [calls[i] for i in active], listed)

    certain, unsure, done = [], [], set()
    for cid in call_ids:
        if cid not in calls:
            continue
        a = calls[cid]
        near = alike.get(cid, set())
        for oid, b in calls.items():
            pair = (min(cid, oid), max(cid, oid))
            if oid == cid or pair in done:
                continue
            if numbers[cid] and numbers[cid] == numbers[oid]:
                certain.append((a, b, f"same call number {numbers[cid]}"))
            elif not (cid in active and oid in active) or (numbers[cid] and numbers[oid]):
                continue  # finished, or two different call numbers
            elif listed.get(cid, set()) & listed.get(oid, set()):
                # Same website: only an entry without a page of its own that later got one.
                old = a if "#" in a["canonical_url"] else b
                if not (a["title_key"] == b["title_key"] and kinds[old["source_id"]] != "eu_portal"
                        and "#" in old["canonical_url"] and old["removed_from_source"]):
                    continue
                certain.append((a, b, "same website and title"))
            elif oid in links[cid] or cid in links[oid] or oid in near or _same_deadline(a, b):
                unsure.append((a, b))
            else:
                continue
            done.add(pair)
    return certain, unsure


def _alike(conn, new: list, active: list, listed: dict) -> dict[int, set[int]]:
    """Calls of other websites that may be the same under another title or language, judging by titles."""
    groups: dict[frozenset, list] = {}
    for c in new:
        groups.setdefault(frozenset(listed.get(c["id"], ())), []).append(c)
    out: dict[int, set[int]] = {}
    conn.commit()  # no write lock while waiting for Claude
    for websites, calls in groups.items():
        others = [c for c in active if not listed.get(c["id"], set()) & websites]
        ids, other_ids = {c["id"] for c in calls}, {c["id"] for c in others}
        try:
            pairs = ai.possible_duplicates(calls, others)
        except ApiError as e:
            log.warning("Looking for similar calls failed: %s", e)
            continue
        for a, b in pairs:
            if a in ids and b in other_ids and len(out.setdefault(a, set())) < DUP_NEIGHBOURS:
                out[a].add(b)
    return out


def _same_deadline(a, b) -> bool:
    if not a["deadline"] or not b["deadline"]:
        return False
    slack = 3 if a["deadline_is_estimate"] or b["deadline_is_estimate"] else 0  # countdowns are off by a day or so
    return abs((date.fromisoformat(a["deadline"]) - date.fromisoformat(b["deadline"])).days) <= slack


def current_id(conn, call_id: int) -> int:
    """The id a call has now, following merges."""
    if conn.execute("SELECT 1 FROM calls WHERE id = ?", (call_id,)).fetchone():
        return call_id
    row = conn.execute("SELECT call_id FROM call_redirects WHERE old_id = ?", (call_id,)).fetchone()
    return row["call_id"] if row else call_id


def merge_duplicates(conn, call_ids: list[int]) -> int:
    """Merge calls that several websites list under different titles or languages.

    The same official call number is proof enough. Pairs that link to each other, share a deadline or read alike
    are confirmed by Claude in a second, detailed look (titles alone cannot tell two calls of one programme apart).
    """
    certain, unsure = duplicate_pairs(conn, call_ids)
    if unsure:
        try:
            verdicts = ai.same_call_pairs([(dict(a), dict(b)) for a, b in unsure])
            certain += [(a, b, "same call (AI-confirmed)") for (a, b), same in zip(unsure, verdicts) if same]
        except Exception as e:  # noqa: BLE001 - de-duplication is best-effort
            log.warning("Duplicate check failed: %s", e)
    merged = 0
    for a, b, reason in certain:
        ids = {current_id(conn, a["id"]), current_id(conn, b["id"])}  # an earlier merge may have replaced either
        if len(ids) < 2:
            continue
        keep, dup = sorted((conn.execute("SELECT * FROM calls WHERE id = ?", (i,)).fetchone() for i in ids),
                           key=lambda c: _keep_order(conn, c))
        log.info("Merging duplicate %r into %r (%s)", dup["title"], keep["title"], reason)
        store.merge_into(conn, dup["id"], keep["id"], reason)
        merged += 1
    conn.commit()
    return merged


def _keep_order(conn, c) -> tuple:
    """Sort key: the call to keep is listed now, saved, has a project idea, knows the most, and is the oldest."""
    has_idea = conn.execute("SELECT 1 FROM project_ideas WHERE call_id = ?", (c["id"],)).fetchone()
    known = sum(c[f] not in (None, "") for f in (*store.MERGE_FILL, "deadline")) - c["deadline_is_estimate"]
    return c["removed_from_source"], -c["saved"], -bool(has_idea), -known, c["id"]


def score_calls(conn, call_ids: list[int]) -> int:
    """LLM-score the given calls against the current preferences."""
    prefs = get_prefs(conn)
    if not has_profile(prefs) or not call_ids:
        return 0
    profile = profile_text(prefs)
    scored = 0
    for i in range(0, len(call_ids), SCORE_BATCH):
        ids = call_ids[i : i + SCORE_BATCH]
        rows = conn.execute(
            f"""SELECT c.*, s.name AS source_name FROM calls c JOIN sources s ON s.id = c.source_id
                WHERE c.id IN ({','.join('?' * len(ids))})""",
            ids,
        ).fetchall()
        payload = []
        for r in rows:
            text = "\n".join(
                x for x in [
                    r["summary"] or "",
                    (r["description"] or "")[:1200],
                    f"Eligibility: {r['eligibility'][:400]}" if r["eligibility"] else "",
                    f"Keywords: {r['keywords']}" if r["keywords"] else "",
                    f"Deadline: {r['deadline']}" if r["deadline"] else "",
                ] if x
            )
            payload.append({"id": r["id"], "title": r["title"], "programme": r["programme"],
                            "source": r["source_name"], "text": text})
        try:
            results = ai.score_relevance(profile, payload)
        except Exception as e:  # noqa: BLE001 - keep going with other batches
            log.warning("Relevance scoring batch failed: %s", e)
            continue
        for cid, (score, reason) in results.items():
            conn.execute(
                "UPDATE calls SET relevance_score = ?, relevance_reason = ?, relevance_version = ? WHERE id = ?",
                (score, reason, prefs["version"], cid),
            )
            scored += 1
        conn.commit()
    return scored


def stale_ids(conn, source_id: int) -> list[int]:
    """Open/forthcoming, non-dismissed calls of a source whose score is missing or outdated."""
    prefs = get_prefs(conn)
    rows = conn.execute(
        """SELECT id, relevance_version FROM calls
            WHERE source_id = ? AND dismissed = 0 AND removed_from_source = 0
              AND (deadline IS NULL OR deadline >= ?) AND COALESCE(status, '') != 'closed'
            ORDER BY id""",
        (source_id, today()),
    ).fetchall()
    return [r["id"] for r in rows if r["relevance_version"] != prefs["version"]]
