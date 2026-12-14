"""Semantic relevance: preference profile, embeddings, similarity pre-filter and LLM scoring."""

import logging

from . import ai
from .clients import gemini_embed
from .db import blob_to_vec, dot, now, today, vec_to_blob

log = logging.getLogger(__name__)
SCORE_BATCH = 20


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


def merge_duplicates(conn, call_ids: list[int]) -> int:
    """Merge calls listed on several websites under different titles/languages.

    Candidates must share the exact deadline and come from different websites; Gemini confirms each pair
    (embeddings alone cannot tell e.g. a Lithuanian national page from the English international call page).
    """
    from .store import merge_into

    pairs = []
    for cid in call_ids:
        row = conn.execute("SELECT * FROM calls WHERE id = ?", (cid,)).fetchone()
        if not row or not row["deadline"] or row["deadline_is_estimate"]:
            continue
        for cand in conn.execute(
            """SELECT * FROM calls WHERE deadline = ? AND deadline_is_estimate = 0 AND source_id != ? AND id < ?
               AND id NOT IN (SELECT call_id FROM call_sources WHERE source_id = ?)""",
            (row["deadline"], row["source_id"], cid, row["source_id"]),
        ).fetchall():
            pairs.append((dict(row), dict(cand)))
    if not pairs:
        return 0
    try:
        verdicts = ai.same_call_pairs(pairs)
    except Exception as e:  # noqa: BLE001 - de-duplication is best-effort
        log.warning("Duplicate check failed: %s", e)
        return 0
    merged: set[int] = set()
    for (new, existing), same in zip(pairs, verdicts):
        if same and new["id"] not in merged and existing["id"] not in merged:
            log.info("Merging duplicate %r into %r", new["title"], existing["title"])
            merge_into(conn, new["id"], existing["id"], "same call (AI-confirmed)")
            merged.add(new["id"])
    conn.commit()
    return len(merged)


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
