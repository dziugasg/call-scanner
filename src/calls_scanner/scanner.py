"""Scan orchestration, a single background worker queue, and the periodic scheduler."""

import logging
import queue
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import application, config, relevance, store, terms
from .clients import wait_online
from .db import connect, now, today
from .sources import eu_portal, web

log = logging.getLogger(__name__)


@dataclass
class Stats:
    found: int = 0
    pages: int = 0
    credits: int = 0
    new_ids: list = field(default_factory=list)
    changed: int = 0
    details: int = 0
    scored: int = 0
    merged: int = 0


# ------------------------------------------------------------------ scanning

def scan_source(source_id: int, trigger: str = "manual") -> Stats:
    conn = connect()
    stats = Stats()
    try:
        source = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        if source is None:
            return stats
        started = now()
        run_id = conn.execute(
            "INSERT INTO scan_runs (source_id, trigger, started_at, status) VALUES (?,?,?, 'running')",
            (source_id, trigger, started),
        ).lastrowid
        conn.execute("UPDATE sources SET status = 'running' WHERE id = ?", (source_id,))
        conn.commit()
        changes_before = _change_count(conn, source_id)
        error = None
        try:
            if source["kind"] == "eu_portal":
                eu_portal.scan_listing(conn, source, stats)
            else:
                web.scan_listing(conn, source, stats)
            enrich(conn, source, stats)
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
            log.error("Scan of %s failed: %s\n%s", source["name"], error, traceback.format_exc())
            conn.rollback()

        stats.changed = _change_count(conn, source_id) - changes_before
        ts = now()
        if error:
            # One failure is usually a hiccup and is retried after 6 h; tell the user once when the retry fails too.
            if _failures_in_a_row(conn, source_id, run_id) == 1:
                store.notify(conn, "scan_error", f"Scanning {source['name']} failed twice in a row: {error.splitlines()[0][:300]}", source_id=source_id)
            conn.execute(
                "UPDATE sources SET status = 'error', last_error = ?, last_scan_at = ? WHERE id = ?",
                (error[:1000], ts, source_id),
            )
        else:
            conn.execute(
                """UPDATE sources SET status = 'ok', last_error = NULL, last_scan_at = ?, last_success_at = ?,
                   last_found = ? WHERE id = ?""",
                (ts, ts, stats.found, source_id),
            )
            conn.execute("UPDATE notifications SET read = 1 WHERE kind = 'scan_error' AND source_id = ? AND read = 0",
                         (source_id,))  # it works again
        conn.execute(
            """UPDATE scan_runs SET finished_at = ?, status = ?, found = ?, new_count = ?, changed_count = ?,
               credits = ?, error = ? WHERE id = ?""",
            (ts, "error" if error else "ok", stats.found, len(stats.new_ids), stats.changed, stats.credits, error, run_id),
        )
        conn.commit()
        log.info("Scanned %s: %s", source["name"], stats)
        return stats
    finally:
        conn.close()


def _failures_in_a_row(conn, source_id: int, before_run: int) -> int:
    """How many of the latest finished scans before this one failed."""
    n = 0
    for r in conn.execute("SELECT status FROM scan_runs WHERE source_id = ? AND id < ? AND status IN ('ok', 'error') "
                          "ORDER BY id DESC LIMIT 20", (source_id, before_run)):
        if r["status"] != "error":
            break
        n += 1
    return n


def _change_count(conn, source_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM call_changes ch JOIN calls c ON c.id = ch.call_id WHERE c.source_id = ?", (source_id,)
    ).fetchone()[0]


def enrich(conn, source, stats: Stats, notify_new: bool = True) -> None:
    """Embeddings, de-duplication, relevance scoring, detail-page enrichment and notifications."""
    relevance.embed_missing(conn, source["id"])
    if stats.new_ids:
        stats.merged = relevance.merge_duplicates(conn, stats.new_ids)
    prefs = relevance.get_prefs(conn)
    profile = relevance.has_profile(prefs)
    if profile:
        relevance.update_similarity(conn, source["id"])

    if source["kind"] == "eu_portal":
        candidates = relevance.stale_ids(conn, source["id"], limit=config.EU_LLM_CANDIDATES, by_similarity=True) if profile else []
        if profile:  # calls the user saved are always scored, however low their similarity
            saved = {r["id"] for r in conn.execute("SELECT id FROM calls WHERE source_id = ? AND saved = 1", (source["id"],))}
            candidates += [i for i in relevance.stale_ids(conn, source["id"]) if i in saved and i not in candidates]
        # Fetch full topic details (free) for the best semantic matches and all saved/relevant calls, then score.
        rows = conn.execute(
            f"""SELECT * FROM calls WHERE source_id = ? AND removed_from_source = 0 AND dismissed = 0 AND (
                  id IN ({','.join('?' * len(candidates)) or 'NULL'}) OR saved = 1 OR relevance_score >= ?)""",
            (source["id"], *candidates, prefs["min_relevance"]),
        ).fetchall()
        stats.details = eu_portal.refresh_details(conn, rows)
        stats.scored = relevance.score_calls(conn, candidates)
        if profile:
            top = set(relevance_top_ids(conn, source["id"], config.EU_LLM_CANDIDATES))
            conn.execute(
                f"""UPDATE calls SET relevance_score = NULL, relevance_reason = NULL
                    WHERE source_id = ? AND saved = 0 AND relevance_version != ?
                    AND id NOT IN ({','.join('?' * len(top)) or 'NULL'})""",
                (source["id"], prefs["version"], *top),
            )
            conn.commit()
    else:
        if profile:
            stats.scored = relevance.score_calls(conn, relevance.stale_ids(conn, source["id"]))
        candidates = web.detail_candidates(
            conn, source, prefs, config.MAX_DETAIL_SCRAPES_PER_SCAN, config.DETAIL_REFRESH_DAYS,
            config.SAVED_DETAIL_REFRESH_DAYS,
        )
        rescore = []
        for call in candidates:
            first, _ = web.fetch_detail(conn, call, stats)
            stats.details += 1
            if first:
                rescore.append(call["id"])
        if rescore:
            # Deadlines often only appear on the call's own page: check those calls for duplicates again.
            stats.merged += relevance.merge_duplicates(conn, rescore)
            rescore = [i for i in rescore if conn.execute("SELECT 1 FROM calls WHERE id = ?", (i,)).fetchone()]
        if rescore and profile:
            # Re-embed and re-score with the richer description from the call's own page.
            conn.execute(
                f"UPDATE calls SET embedding = NULL WHERE id IN ({','.join('?' * len(rescore))})", rescore
            )
            conn.commit()
            relevance.embed_missing(conn, source["id"])
            relevance.update_similarity(conn, source["id"])
            relevance.score_calls(conn, rescore)

    if source["kind"] == "eu_portal":
        # The portal's details are free: read them for every topic once (funding per project, action type).
        eu_portal.refresh_details(conn, conn.execute(
            """SELECT * FROM calls WHERE source_id = ? AND removed_from_source = 0 AND COALESCE(status, '') != 'closed'
               AND (detail_fetched_at IS NULL OR json_extract(extra, '$.action_type') IS NULL)""", (source["id"],)).fetchall())
    terms.update(conn, source["id"])
    if profile:
        application.update(conn, source["id"])

    if notify_new and profile and stats.new_ids:
        threshold = relevance.get_prefs(conn)["min_relevance"]
        ids = ",".join(str(int(i)) for i in stats.new_ids)
        for r in conn.execute(
            f"SELECT id, title, relevance_score FROM calls WHERE id IN ({ids}) AND relevance_score >= ? AND dismissed = 0",
            (threshold,),
        ).fetchall():
            store.notify(conn, "new_relevant", f"New relevant call ({r['relevance_score']}): {r['title'][:160]}",
                         call_id=r["id"], source_id=source["id"])
    conn.commit()


def relevance_top_ids(conn, source_id: int, k: int) -> list[int]:
    rows = conn.execute(
        """SELECT id FROM calls WHERE source_id = ? AND dismissed = 0 AND removed_from_source = 0
           AND (deadline IS NULL OR deadline >= ?) AND COALESCE(status,'') != 'closed'
           ORDER BY similarity DESC LIMIT ?""",
        (source_id, today(), k),
    ).fetchall()
    return [r["id"] for r in rows]


def reassess_all() -> None:
    """Preferences changed: recompute similarity and LLM scores everywhere, then enrich newly relevant calls."""
    conn = connect()
    try:
        for source in conn.execute("SELECT * FROM sources ORDER BY id").fetchall():
            try:
                enrich(conn, source, Stats(), notify_new=False)
            except Exception as e:  # noqa: BLE001
                log.error("Reassessing %s failed: %s", source["name"], e)
    finally:
        conn.close()


def refresh_call(call_id: int) -> None:
    conn = connect()
    try:
        call = conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
        if not call:
            return
        source = conn.execute("SELECT * FROM sources WHERE id = ?", (call["source_id"],)).fetchone()
        if source["kind"] == "eu_portal":
            eu_portal.refresh_details(conn, [call])
        else:
            first, _ = web.fetch_detail(conn, call, Stats())
            if first and relevance.merge_duplicates(conn, [call_id]):
                call_id = relevance.current_id(conn, call_id)
            if first and relevance.has_profile(relevance.get_prefs(conn)):
                conn.execute("UPDATE calls SET embedding = NULL WHERE id = ?", (call_id,))
                relevance.embed_missing(conn, source["id"])
                relevance.update_similarity(conn, source["id"])
        relevance.score_calls(conn, [call_id])
        terms.update(conn, source["id"])
        application.update(conn, call_id=call_id, force=True)
    finally:
        conn.close()


def saved_call(call_id: int) -> None:
    """The user starred a call: score it if it was outside the best matches, and read how to apply."""
    conn = connect()
    try:
        if conn.execute("SELECT 1 FROM calls WHERE id = ? AND relevance_score IS NULL", (call_id,)).fetchone():
            relevance.score_calls(conn, [call_id])
        application.update(conn, call_id=call_id)
    finally:
        conn.close()


def housekeeping() -> None:
    """Close calls whose deadline passed (no change record: it is expected)."""
    conn = connect()
    try:
        conn.execute(
            "UPDATE calls SET status = 'closed' WHERE deadline IS NOT NULL AND deadline < ? AND COALESCE(status,'') != 'closed'",
            (today(),),
        )
        conn.commit()
    finally:
        conn.close()


# ------------------------------------------------------------- worker queue

_jobs: "queue.Queue[tuple]" = queue.Queue()
_pending: list[tuple] = []
_current: dict = {"job": None, "since": None}
_lock = threading.Lock()
_started = False


def enqueue(kind: str, arg=None, trigger: str = "manual") -> bool:
    key = (kind, arg)
    with _lock:
        if key in [(k, a) for k, a, _ in _pending] or _current["job"] == key:
            return False
        _pending.append((kind, arg, trigger))
    if kind in ("scan", "scan_scientist"):
        table = "sources" if kind == "scan" else "scientists"
        conn = connect()
        conn.execute(f"UPDATE {table} SET status = 'queued' WHERE id = ? AND status != 'running'", (arg,))
        conn.commit()
        conn.close()
    _jobs.put((kind, arg, trigger))
    return True


def status() -> dict:
    with _lock:
        return {"current": _current["job"], "since": _current["since"], "pending": [(k, a) for k, a, _ in _pending]}


def _mark_crashed(table: str, row_id: int, error: Exception) -> None:
    """Without this a crashed scan would stay "running" and never be scheduled again."""
    try:
        conn = connect()
        try:
            conn.execute(f"UPDATE {table} SET status = 'error', last_error = ? WHERE id = ?",
                         (f"{type(error).__name__}: {error}"[:500], row_id))
            conn.commit()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - the worker thread must survive
        log.exception("Could not record the failed scan")


def _worker() -> None:
    while True:
        kind, arg, trigger = _jobs.get()
        with _lock:
            if (kind, arg, trigger) in _pending:
                _pending.remove((kind, arg, trigger))
            _current.update(job=(kind, arg), since=now())
        try:
            wait_online()
            if kind == "scan":
                scan_source(arg, trigger)
            elif kind == "reassess":
                reassess_all()
            elif kind == "refresh_call":
                refresh_call(arg)
            elif kind == "saved_call":
                saved_call(arg)
            elif kind == "scan_scientist":
                from .publications import scan_scientist

                scan_scientist(arg, trigger)
            elif kind == "ideas":
                from . import ideas

                ideas.generate(arg, trigger)
            elif kind == "ideas_refresh":
                from . import ideas

                ideas.refresh_all(trigger)
            elif kind == "profile_partner":
                from .partners import profile_partner

                profile_partner(arg)
        except Exception as e:  # noqa: BLE001
            log.exception("Job %s(%s) crashed", kind, arg)
            if kind in ("scan", "scan_scientist"):
                _mark_crashed("sources" if kind == "scan" else "scientists", arg, e)
        finally:
            with _lock:
                _current.update(job=None, since=None)


def due_sources(table: str = "sources") -> list[int]:
    """Ids of enabled sources (or scientists) whose scan interval has passed."""
    conn = connect()
    try:
        out = []
        t = datetime.now(timezone.utc)
        shared = None  # scientists have one scan frequency, funding sources each have their own
        if table == "scientists":
            shared = conn.execute("SELECT publication_interval_hours FROM preferences WHERE id = 1").fetchone()[0]
        for s in conn.execute(f"SELECT * FROM {table} WHERE enabled = 1").fetchall():
            if s["status"] in ("running", "queued"):
                continue
            if not s["last_scan_at"]:
                out.append(s["id"])
                continue
            last = datetime.fromisoformat(s["last_scan_at"])
            wait = timedelta(hours=6) if s["status"] == "error" else timedelta(hours=shared or s["scan_interval_hours"])
            if t - last >= wait:
                out.append(s["id"])
        return out
    finally:
        conn.close()


IDEAS_INTERVAL = timedelta(days=7)


def ideas_due() -> bool:
    """Weekly search for new project ideas, once publications exist."""
    conn = connect()
    try:
        if not conn.execute("SELECT 1 FROM publications LIMIT 1").fetchone():
            return False
        row = conn.execute("SELECT value FROM meta WHERE key = 'ideas_last_run'").fetchone()
        return not row or datetime.now(timezone.utc) - datetime.fromisoformat(row["value"]) >= IDEAS_INTERVAL
    finally:
        conn.close()


def _scheduler() -> None:
    last_housekeeping = None
    while True:
        try:
            if last_housekeeping != today():
                housekeeping()
                last_housekeeping = today()
            for sid in due_sources():
                enqueue("scan", sid, trigger="schedule")
            for sid in due_sources("scientists"):
                enqueue("scan_scientist", sid, trigger="schedule")
            if ideas_due():
                enqueue("ideas", None, trigger="schedule")
        except Exception:  # noqa: BLE001
            log.exception("Scheduler tick failed")
        time.sleep(config.SCHEDULER_TICK_MINUTES * 60)


def start_background(scheduler: bool = True) -> None:
    global _started
    if _started:
        return
    _started = True
    conn = connect()
    conn.execute(
        """UPDATE sources SET status = CASE WHEN last_scan_at IS NULL THEN 'never'
             WHEN last_error IS NOT NULL THEN 'error' ELSE 'ok' END WHERE status IN ('running', 'queued')"""
    )
    for table in ("scientists", "scientist_profiles"):
        conn.execute(
            f"""UPDATE {table} SET status = CASE WHEN last_scan_at IS NULL THEN 'never'
                 WHEN last_error IS NOT NULL THEN 'error' ELSE 'ok' END WHERE status IN ('running', 'queued')"""
        )
    conn.execute("UPDATE scan_runs SET status = 'interrupted', finished_at = ? WHERE status = 'running'", (now(),))
    conn.commit()
    conn.close()
    threading.Thread(target=_worker, name="worker", daemon=True).start()
    if scheduler:
        threading.Thread(target=_scheduler, name="scheduler", daemon=True).start()
