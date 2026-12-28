"""Semantic relevance: preference profile, embeddings, similarity pre-filter and LLM scoring."""

import logging
from datetime import date

import numpy as np

from . import ai, store
from .clients import gemini_embed
from .db import blob_to_vec, dot, now, today, vec_to_blob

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
           updated_at = ?, version = version + ?, embedding = CASE WHEN ? THEN NULL ELSE embedding END WHERE id = 1""",
        (keywords.strip(), research_areas.strip(), description.strip(), min_relevance, now(), int(changed), int(changed)),
    )
    return changed


def pref_vector(conn):
    prefs = get_prefs(conn)
    if not has_profile(prefs):
        return None
    vec = blob_to_vec(prefs["embedding"])
    if vec is None:
        vec = gemini_embed([profile_text(prefs)], task_type="RETRIEVAL_QUERY")[0]
        conn.execute("UPDATE preferences SET embedding = ? WHERE id = 1", (vec_to_blob(vec),))
        conn.commit()
    return vec


def call_embed_text(row) -> str:
    parts = [row["title"], row["programme"] or "", row["summary"] or "", (row["description"] or "")[:1500],
             row["keywords"] or ""]
    return "\n".join(p for p in parts if p)


def embed_missing(conn, source_id: int | None = None) -> int:
    sql = "SELECT * FROM calls WHERE embedding IS NULL"
    args = ()
    if source_id is not None:
        sql += " AND source_id = ?"
        args = (source_id,)
    conn.commit()  # no write lock while waiting for Gemini
    rows = conn.execute(sql, args).fetchall()
    if not rows:
        return 0
    vecs = gemini_embed([call_embed_text(r) for r in rows], task_type="RETRIEVAL_DOCUMENT")
    for r, v in zip(rows, vecs):
        conn.execute("UPDATE calls SET embedding = ? WHERE id = ?", (vec_to_blob(v), r["id"]))
    conn.commit()
    return len(rows)


def update_similarity(conn, source_id: int | None = None) -> None:
    pv = pref_vector(conn)
    if pv is None:
        return
    sql = "SELECT id, embedding FROM calls WHERE embedding IS NOT NULL"
    args = ()
    if source_id is not None:
        sql += " AND source_id = ?"
        args = (source_id,)
    for r in conn.execute(sql, args).fetchall():
        conn.execute("UPDATE calls SET similarity = ? WHERE id = ?", (round(dot(pv, blob_to_vec(r["embedding"])), 4), r["id"]))
    conn.commit()


DUP_SIMILARITY = 0.80  # embedding similarity from which two calls of different websites are compared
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
    vec_ids = [i for i in active if calls[i]["embedding"]]
    matrix = np.stack([np.frombuffer(calls[i]["embedding"], dtype=np.float32) for i in vec_ids]) if vec_ids else None

    certain, unsure, done = [], [], set()
    for cid in call_ids:
        if cid not in calls:
            continue
        a = calls[cid]
        near = set()
        if matrix is not None and cid in active and a["embedding"]:
            sims = matrix @ np.frombuffer(a["embedding"], dtype=np.float32)
            ranked = [vec_ids[k] for k in np.argsort(-sims) if sims[k] >= DUP_SIMILARITY]
            near = set([i for i in ranked if not listed.get(i, set()) & listed.get(cid, set())][:DUP_NEIGHBOURS])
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
    are confirmed by Gemini (similarity alone cannot tell two calls of one programme apart).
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


def stale_ids(conn, source_id: int, limit: int | None = None, by_similarity: bool = False) -> list[int]:
    """Open/forthcoming, non-dismissed calls of a source whose score is missing or outdated."""
    prefs = get_prefs(conn)
    order = "similarity DESC" if by_similarity else "id"
    rows = conn.execute(
        f"""SELECT id, relevance_version FROM calls
            WHERE source_id = ? AND dismissed = 0 AND removed_from_source = 0
              AND (deadline IS NULL OR deadline >= ?) AND COALESCE(status, '') != 'closed'
            ORDER BY {order} {'LIMIT ' + str(int(limit)) if limit else ''}""",
        (source_id, today()),
    ).fetchall()
    return [r["id"] for r in rows if r["relevance_version"] != prefs["version"]]
