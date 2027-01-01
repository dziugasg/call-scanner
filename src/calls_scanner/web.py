"""Dashboard web app (FastAPI + server-rendered Jinja templates)."""

import base64
import json
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from . import application, config, db, publications, relevance, richtext, scanner, store, terms
from .clients import firecrawl_credits_all

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
NEW_DAYS = 14

@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    scanner.start_background(scheduler=config.SCHEDULER_ENABLED)
    yield


app = FastAPI(title="Calls Scanner", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if config.DASHBOARD_PASSWORD and request.url.path != "/healthz":
        header = request.headers.get("authorization", "")
        ok = False
        if header.lower().startswith("basic "):
            try:
                user, _, pwd = base64.b64decode(header[6:]).decode().partition(":")
                ok = secrets.compare_digest(user, config.DASHBOARD_USER) and secrets.compare_digest(pwd, config.DASHBOARD_PASSWORD)
            except ValueError:
                ok = False
        if not ok:
            return Response("Authentication required", 401, {"WWW-Authenticate": 'Basic realm="Calls Scanner"'})
    return await call_next(request)


# ------------------------------------------------------------ template filters

def _d(value) -> str:
    if not value:
        return ""
    try:
        return date.fromisoformat(str(value)[:10]).strftime("%d %b %Y")
    except ValueError:
        return str(value)


def _dt(value) -> str:
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%d %b %Y %H:%M")
    except ValueError:
        return str(value)


def _ago(value) -> str:
    if not value:
        return "never"
    try:
        delta = datetime.now(timezone.utc) - datetime.fromisoformat(value)
    except ValueError:
        return str(value)
    s = int(delta.total_seconds())
    if s < 0:
        return "just now"
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400 * 2:
        return f"{s // 3600} h ago"
    return f"{s // 86400} days ago"


def _days(deadline) -> int | None:
    try:
        return (date.fromisoformat(str(deadline)[:10]) - date.today()).days
    except (TypeError, ValueError):
        return None


def _days_left(deadline) -> str:
    n = _days(deadline)
    if n is None:
        return ""
    if n < 0:
        return f"{-n} d ago"
    if n == 0:
        return "today"
    if n == 1:
        return "tomorrow"
    return f"in {n} d"


def _urgency(deadline) -> str:
    n = _days(deadline)
    if n is None or n < 0:
        return ""
    return "urgent" if n <= 7 else ("soon" if n <= 30 else "")


def _money(value) -> str:
    if value is None:
        return ""
    v = float(value)
    if v >= 1e9:
        return f"€{v / 1e9:.1f}B"
    if v >= 1e6:
        return f"€{v / 1e6:.1f}M".replace(".0M", "M")
    if v >= 1e3:
        return f"€{v / 1e3:.0f}k"
    return f"€{v:.0f}"


def _per_project(t: dict) -> str:
    lo, hi = _money(t.get("project_min")), _money(t.get("project_max"))
    if lo and hi:
        return lo if lo == hi else f"{lo}–{hi.removeprefix('€')}"
    return f"up to {hi}" if hi else f"from {lo}" if lo else ""


def _sme_rate(t: dict) -> str:
    if t.get("sme") != "rate":
        return ""
    return f"{t['sme_min']:g}%" if t["sme_min"] == t["sme_max"] else f"{t['sme_min']:g}–{t['sme_max']:g}%"


def _score_pill(score, reason=None, large=False) -> Markup:
    if score is None:
        return Markup('<span class="score score-none" title="Not scored">–</span>')
    cls = "hi" if score >= 75 else ("mid" if score >= 50 else "lo")
    title = f' title="{escape(reason)}"' if reason else ""
    return Markup(f'<span class="score score-{cls}{" score-lg" if large else ""}"{title}>{int(score)}</span>')


def _status(call) -> str:
    return store.effective_status(call["status"], call["deadline"], call["opening_date"])


def _pubdate(value) -> str:
    v = str(value or "")
    try:
        if len(v) >= 10:
            return date.fromisoformat(v[:10]).strftime("%-d %b %Y")
        if len(v) == 7:
            return date.fromisoformat(v + "-01").strftime("%b %Y")
    except ValueError:
        pass
    return v


def _initials(name: str) -> str:
    return "".join(w[0] for w in (name or "").split()[:3]).upper()


templates.env.filters.update(
    pubdate=_pubdate, initials=_initials, fromjson=lambda v: json.loads(v) if v else [],
    d=_d, dt=_dt, ago=_ago, days_left=_days_left, urgency=_urgency, money=_money, terms=terms.load, per_project=_per_project, sme_rate=_sme_rate,
    score_pill=_score_pill, status=_status, prose=richtext.render,
)


def render(request: Request, name: str, nav: str, **ctx) -> HTMLResponse:
    with db.session() as conn:
        unread = conn.execute("SELECT COUNT(*) FROM notifications WHERE read = 0").fetchone()[0]
    flash = request.query_params.get("msg")
    return templates.TemplateResponse(request, name, {"nav": nav, "unread": unread, "flash": flash, "no_ai_key": not config.anthropic_api_key(), **ctx})


# Skips a website's list entry ("…#title") when the same website also has a page for the call.
OWN_PAGE = """NOT (instr(cs.canonical_url, '#') AND EXISTS (SELECT 1 FROM call_sources o WHERE o.call_id = cs.call_id
    AND o.source_id = cs.source_id AND NOT instr(o.canonical_url, '#')))"""


def short_name(name: str) -> str:
    m = re.search(r"\(([^)]+)\)", name)
    if m and len(m.group(1)) <= 8:
        return m.group(1)
    return name if len(name) <= 18 else name.split()[0]


# ------------------------------------------------------------------- calls

VIEWS = [("relevant", "Relevant"), ("new", "New"), ("updated", "Updated"), ("saved", "Saved"), ("all", "All"),
         ("dismissed", "Dismissed")]
SORTS = {
    "relevance": "c.relevance_score IS NULL, c.relevance_score DESC, c.deadline IS NULL, c.deadline",
    "deadline": "c.deadline IS NULL, c.deadline, c.relevance_score DESC",
    "budget": "c.budget_eur IS NULL, c.budget_eur DESC",
    "updated": "COALESCE(c.updated_at, c.first_seen_at) DESC",
    "newest": "c.first_seen_at DESC, c.id DESC",
    "source": "s.name, c.deadline IS NULL, c.deadline",
}
# The user's own order first; calls they have not placed follow by relevance.
SORTS["manual"] = f"c.manual_rank IS NULL, c.manual_rank, {SORTS['relevance']}, c.id"
PAGE_SIZE = 100
COLORS = ["green", "yellow", "orange", "red", "purple", "blue", "gray"]  # styled in style.css


def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()


def _view_clause(view: str, threshold: int) -> tuple[str, list]:
    since = _since(NEW_DAYS)
    return {
        "relevant": (relevance.RELEVANT, []),
        "new": ("c.dismissed = 0 AND c.seen = 0 AND c.first_seen_at >= ?", [since]),
        "updated": ("c.dismissed = 0 AND c.updated_at >= ?", [since]),
        "saved": ("c.saved = 1", []),
        "dismissed": ("c.dismissed = 1", []),
    }.get(view, ("c.dismissed = 0", []))


def _status_clause(status: str) -> tuple[str, list]:
    t = date.today().isoformat()
    return {
        "active": ("(c.deadline IS NULL OR c.deadline >= ?) AND COALESCE(c.status,'') != 'closed'", [t]),
        "open": ("(c.deadline IS NULL OR c.deadline >= ?) AND c.status = 'open'", [t]),
        "forthcoming": ("(c.deadline IS NULL OR c.deadline >= ?) AND c.status = 'forthcoming'", [t]),
        "closed": ("(c.deadline < ? OR c.status = 'closed')", [t]),
    }.get(status, ("1=1", []))


@app.get("/", response_class=HTMLResponse)
def calls_page(request: Request, view: str = "", q: str = "", source: str = "", status: str = "active",
               sort: str = "", min_budget: str = "", page: int = 1):
    with db.session() as conn:
        prefs = relevance.get_prefs(conn)
        has_profile = relevance.has_profile(prefs)
        threshold = prefs["min_relevance"]
        view = view if view in dict(VIEWS) else ("relevant" if has_profile else "all")
        chosen = sort in SORTS
        if not chosen and request.cookies.get("calls_sort") == "manual":
            sort = "manual"  # keep the user's own order until they pick another sorting
        sort = sort if sort in SORTS else ("updated" if view == "updated" else "relevance" if has_profile else "deadline")
        page = max(1, page)

        base_where, base_args = [], []
        sc, sa = _status_clause(status)
        base_where.append(sc)
        base_args += sa
        if source.isdigit():
            base_where.append("c.id IN (SELECT call_id FROM call_sources WHERE source_id = ?)")
            base_args.append(int(source))
        if q.strip():
            like = f"%{q.strip()}%"
            base_where.append("(c.title LIKE ? OR c.programme LIKE ? OR c.summary LIKE ? OR c.description LIKE ? "
                              "OR c.external_id LIKE ? OR c.keywords LIKE ? OR c.extra LIKE ?)")
            base_args += [like] * 7
        if min_budget.isdigit():
            base_where.append("c.budget_eur >= ?")
            base_args.append(float(min_budget))

        counts = {}
        for key, _ in VIEWS:
            vc, va = _view_clause(key, threshold)
            counts[key] = conn.execute(
                f"SELECT COUNT(*) FROM calls c WHERE {' AND '.join([vc, *base_where])}", [*va, *base_args]
            ).fetchone()[0]

        vc, va = _view_clause(view, threshold)
        where = " AND ".join([vc, *base_where])
        args = [*va, *base_args]
        total = counts[view]
        offset = (page - 1) * PAGE_SIZE
        rows = conn.execute(
            f"""SELECT c.*, s.name AS source_name FROM calls c JOIN sources s ON s.id = c.source_id
                WHERE {where} ORDER BY {SORTS[sort]} LIMIT ? OFFSET ?""",
            [*args, PAGE_SIZE, offset],
        ).fetchall()

        breaks_above, breaks_below = {}, []
        if sort == "manual" and rows:
            previous = conn.execute(
                f"""SELECT c.manual_rank FROM calls c JOIN sources s ON s.id = c.source_id
                    WHERE {where} ORDER BY {SORTS[sort]} LIMIT 1 OFFSET ?""", [*args, offset - 1]).fetchone() if offset else None
            breaks_above, breaks_below = _breaks_for_page(conn, rows, offset, offset + len(rows) >= total, previous)

        call_sources: dict[int, list] = {}
        if rows:
            ids = [r["id"] for r in rows]
            for r in conn.execute(
                f"""SELECT cs.call_id, cs.url, s.name FROM call_sources cs JOIN sources s ON s.id = cs.source_id
                    WHERE cs.call_id IN ({','.join('?' * len(ids))}) AND {OWN_PAGE} ORDER BY cs.id""",
                ids,
            ):
                call_sources.setdefault(r["call_id"], []).append({"url": r["url"], "name": r["name"], "short": short_name(r["name"])})
        sources = conn.execute("SELECT id, name FROM sources ORDER BY name").fetchall()
        last_scan = conn.execute("SELECT MAX(last_success_at) FROM sources").fetchone()[0]

    f = {"view": view, "q": q, "source": source, "status": status, "sort": sort, "min_budget": min_budget}

    def link(**overrides):
        params = {**f, "page": page, **overrides}
        return "/?" + urlencode({k: v for k, v in params.items() if v not in (None, "", 1) or k == "view"})

    page_html = render(
        request, "calls.html", "calls", rows=rows, total=total, counts=counts, views=VIEWS, f=f, link=link,
        page=page, offset=offset, sources=sources, call_sources=call_sources, has_profile=has_profile,
        colors=COLORS, threshold=threshold, new_since=_since(NEW_DAYS), last_scan=last_scan,
        breaks_above=breaks_above, breaks_below=breaks_below,
    )
    if chosen:
        if sort == "manual":
            page_html.set_cookie("calls_sort", "manual", max_age=365 * 86400, samesite="lax")
        else:
            page_html.delete_cookie("calls_sort")
    return page_html


@app.post("/calls/mark-seen")
def mark_seen(request: Request):
    with db.session() as conn:
        conn.execute("UPDATE calls SET seen = 1 WHERE seen = 0")
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


@app.get("/calls/{call_id}", response_class=HTMLResponse)
def call_page(request: Request, call_id: int):
    with db.session() as conn:
        c = conn.execute(
            "SELECT c.*, s.kind AS source_kind, s.name AS source_name FROM calls c JOIN sources s ON s.id = c.source_id WHERE c.id = ?",
            (call_id,),
        ).fetchone()
        if not c:
            merged = conn.execute("SELECT call_id FROM call_redirects WHERE old_id = ?", (call_id,)).fetchone()
            if merged:
                return RedirectResponse(f"/calls/{merged['call_id']}", 302)
            return HTMLResponse("Call not found", 404)
        conn.execute("UPDATE calls SET seen = 1 WHERE id = ?", (call_id,))
        conn.execute("UPDATE notifications SET read = 1 WHERE call_id = ? AND read = 0", (call_id,))
        sources = conn.execute(
            f"""SELECT cs.url, s.name FROM call_sources cs JOIN sources s ON s.id = cs.source_id WHERE cs.call_id = ? AND {OWN_PAGE}
               ORDER BY cs.url != ?, cs.id""",
            (call_id, c["url"]),
        ).fetchall()
        changes = conn.execute(
            "SELECT * FROM call_changes WHERE call_id = ? ORDER BY changed_at DESC, id DESC", (call_id,)
        ).fetchall()
        has_profile = relevance.has_profile(relevance.get_prefs(conn))
        idea = conn.execute("SELECT id, title, fit_score FROM project_ideas WHERE call_id = ?", (call_id,)).fetchone()
        has_pubs = bool(conn.execute("SELECT 1 FROM publications LIMIT 1").fetchone())
        relevant = application.wanted(conn, call_id)
    how = application.load(c)
    if how is None and relevant:
        scanner.enqueue("saved_call", call_id)
    return render(
        request, "call.html", "calls", c=c, app=how, relevant=relevant, sources=sources, changes=changes, docs=db.loads(c["documents"], []),
        extra=db.loads(c["extra"], {}), labels=store.FIELD_LABELS, has_profile=has_profile, idea=idea, has_pubs=has_pubs,
    )


def _place(conn, item: str, after: str | None, before: str | None) -> bool:
    """Put a call ("c12") or separator ("b3") right after or before another one in the manual order."""
    placed = [r["k"] for r in conn.execute(
        """SELECT 'c' || id AS k, manual_rank FROM calls WHERE manual_rank IS NOT NULL
           UNION ALL SELECT 'b' || id, manual_rank FROM list_breaks ORDER BY manual_rank""")]
    order = placed + [f"c{r['id']}" for r in conn.execute(
        f"""SELECT c.id FROM calls c JOIN sources s ON s.id = c.source_id WHERE c.manual_rank IS NULL
            ORDER BY {SORTS['manual']}""")]
    anchor = after or before
    if item not in order or anchor not in order or anchor == item:
        return False
    order.remove(item)
    pos = order.index(anchor) + bool(after)
    order.insert(pos, item)
    # Fix the order down to the moved item; everything below keeps following relevance.
    ranked = list(enumerate(order[:max(len(placed), pos + 1)], 1))
    for kind, table in (("c", "calls"), ("b", "list_breaks")):
        conn.executemany(f"UPDATE {table} SET manual_rank = ? WHERE id = ?",
                         [(n, int(k[1:])) for n, k in ranked if k[0] == kind])
    return True


@app.post("/api/order/move")
def move_item(item: str, after: str | None = None, before: str | None = None):
    with db.session() as conn:
        if not _place(conn, item, after, before):
            return JSONResponse({"ok": False, "error": "unknown item"}, 404)
    return {"ok": True}


@app.post("/api/breaks")
def add_break(after: str | None = None, before: str | None = None):
    with db.session() as conn:
        bottom = conn.execute("""SELECT MAX(COALESCE((SELECT MAX(manual_rank) FROM calls), 0),
                                            COALESCE((SELECT MAX(manual_rank) FROM list_breaks), 0))""").fetchone()[0]
        break_id = conn.execute("INSERT INTO list_breaks (manual_rank) VALUES (?)", (bottom + 1,)).lastrowid
        if not _place(conn, f"b{break_id}", after, before):
            conn.rollback()
            return JSONResponse({"ok": False, "error": "unknown item"}, 404)
    return {"ok": True, "id": break_id}


@app.post("/api/breaks/{break_id}/label")
def label_break(break_id: int, text: str = Form("")):
    with db.session() as conn:
        n = conn.execute("UPDATE list_breaks SET label = ? WHERE id = ?", (" ".join(text.split())[:200], break_id)).rowcount
    return {"ok": True} if n else JSONResponse({"ok": False, "error": "unknown separator"}, 404)


@app.post("/api/breaks/{break_id}/delete")
def delete_break(break_id: int):
    with db.session() as conn:
        conn.execute("DELETE FROM list_breaks WHERE id = ?", (break_id,))
    return {"ok": True}


@app.post("/api/calls/{call_id}/color")
def color_call(call_id: int, value: str = ""):
    if value and value not in COLORS:
        return JSONResponse({"ok": False, "error": "unknown color"}, 400)
    with db.session() as conn:
        n = conn.execute("UPDATE calls SET color = ? WHERE id = ?", (value or None, call_id)).rowcount
    return {"ok": True} if n else JSONResponse({"ok": False, "error": "unknown call"}, 404)


def _breaks_for_page(conn, rows: list, offset: int, last_page: bool, previous) -> tuple[dict, list]:
    """Separators to show on this page: {call id: those right above it}, and those below the last call."""
    if offset and (previous is None or previous["manual_rank"] is None):
        return {}, []
    todo = conn.execute("SELECT * FROM list_breaks WHERE manual_rank > ? ORDER BY manual_rank",
                        (previous["manual_rank"] if offset else 0,)).fetchall()
    above: dict[int, list] = {}
    for c in rows:
        while todo and (c["manual_rank"] is None or todo[0]["manual_rank"] < c["manual_rank"]):
            above.setdefault(c["id"], []).append(todo.pop(0))
    return above, (todo if last_page else [])


@app.post("/api/calls/{call_id}/{action}")
def call_action(call_id: int, action: str):
    sql = {
        "save": "UPDATE calls SET saved = 1, dismissed = 0 WHERE id = ?",
        "unsave": "UPDATE calls SET saved = 0 WHERE id = ?",
        "dismiss": "UPDATE calls SET dismissed = 1, saved = 0 WHERE id = ?",
        "restore": "UPDATE calls SET dismissed = 0 WHERE id = ?",
    }
    if action == "refresh":
        queued = scanner.enqueue("refresh_call", call_id)
        return {"ok": True, "queued": queued}
    if action not in sql:
        return JSONResponse({"ok": False, "error": "unknown action"}, 400)
    with db.session() as conn:
        conn.execute(sql[action], (call_id,))
        if action == "save":
            conn.execute("UPDATE calls SET needs_detail = 1 WHERE id = ? AND detail_fetched_at IS NULL", (call_id,))
            todo = conn.execute("SELECT 1 FROM calls WHERE id = ? AND (relevance_score IS NULL OR application_hash IS NULL)",
                                (call_id,)).fetchone()
    if action == "save" and todo:
        scanner.enqueue("saved_call", call_id)
    return {"ok": True}


# ----------------------------------------------------------------- deadlines

@app.get("/deadlines", response_class=HTMLResponse)
def deadlines_page(request: Request, scope: str = "relevant"):
    with db.session() as conn:
        prefs = relevance.get_prefs(conn)
        where = "c.saved = 1" if scope == "saved" else "(c.saved = 1 OR c.relevance_score >= ?)"
        args = [] if scope == "saved" else [prefs["min_relevance"]]
        rows = conn.execute(
            f"""SELECT c.*, {store.SOURCE_NAMES} AS source_name FROM calls c JOIN sources s ON s.id = c.source_id
                WHERE c.dismissed = 0 AND c.deadline >= ? AND {where} ORDER BY c.deadline, c.relevance_score DESC""",
            [date.today().isoformat(), *args],
        ).fetchall()
    groups = [("Next 7 days", []), ("8–30 days", []), ("1–3 months", []), ("Later", [])]
    for r in rows:
        n = _days(r["deadline"])
        idx = 0 if n <= 7 else 1 if n <= 30 else 2 if n <= 92 else 3
        groups[idx][1].append(r)
    return render(request, "deadlines.html", "deadlines", groups=groups, scope=scope, total=len(rows))


# ------------------------------------------------------------------- sources

@app.get("/sources", response_class=HTMLResponse)
def sources_page(request: Request):
    with db.session() as conn:
        sources = conn.execute(
            """SELECT s.*, (SELECT COUNT(*) FROM call_sources cs WHERE cs.source_id = s.id) AS n_calls,
                 (SELECT COUNT(*) FROM call_sources cs JOIN calls c ON c.id = cs.call_id WHERE cs.source_id = s.id
                    AND c.dismissed = 0 AND (c.saved = 1 OR c.relevance_score >= (SELECT min_relevance FROM preferences WHERE id = 1))) AS n_relevant
               FROM sources s ORDER BY s.id"""
        ).fetchall()
        runs = conn.execute(
            "SELECT r.*, s.name FROM scan_runs r JOIN sources s ON s.id = r.source_id ORDER BY r.id DESC LIMIT 25"
        ).fetchall()
        month_credits = conn.execute(
            "SELECT COALESCE(SUM(credits), 0) FROM scan_runs WHERE started_at >= ?", (_since(30),)
        ).fetchone()[0]
    return render(
        request, "sources.html", "sources", sources=sources, runs=runs, credits=firecrawl_credits_all(),
        month_credits=month_credits, job=scanner.status(), default_interval=config.DEFAULT_SCAN_INTERVAL_HOURS,
    )


def _valid_url(url: str) -> bool:
    p = urlsplit(url.strip())
    return p.scheme in ("http", "https") and bool(p.netloc)


@app.post("/sources")
def add_source(name: str = Form(""), url: str = Form(...), interval: int = Form(36), max_pages: int = Form(1)):
    url = url.strip()
    if not _valid_url(url):
        return RedirectResponse("/sources?msg=Please+enter+a+valid+http(s)+URL", 303)
    kind = "eu_portal" if "ec.europa.eu/info/funding-tenders" in url else "web"
    name = name.strip() or urlsplit(url).netloc.removeprefix("www.")
    with db.session() as conn:
        if conn.execute("SELECT 1 FROM sources WHERE url = ?", (url,)).fetchone():
            return RedirectResponse("/sources?msg=This+URL+is+already+monitored", 303)
        sid = conn.execute(
            "INSERT INTO sources (name, url, kind, scan_interval_hours, max_pages, created_at) VALUES (?,?,?,?,?,?)",
            (name, url, kind, max(1, interval), max(1, min(10, max_pages)), db.now()),
        ).lastrowid
    scanner.enqueue("scan", sid)
    return RedirectResponse("/sources?msg=Source+added+-+first+scan+queued", 303)


@app.post("/sources/{source_id}/edit")
def edit_source(source_id: int, name: str = Form(...), url: str = Form(...), interval: int = Form(36),
                max_pages: int = Form(1)):
    if not _valid_url(url):
        return RedirectResponse("/sources?msg=Please+enter+a+valid+http(s)+URL", 303)
    with db.session() as conn:
        conn.execute(
            "UPDATE sources SET name = ?, url = ?, scan_interval_hours = ?, max_pages = ? WHERE id = ?",
            (name.strip(), url.strip(), max(1, interval), max(1, min(10, max_pages)), source_id),
        )
    return RedirectResponse("/sources?msg=Source+updated", 303)


@app.post("/sources/{source_id}/toggle")
def toggle_source(source_id: int):
    with db.session() as conn:
        conn.execute("UPDATE sources SET enabled = 1 - enabled WHERE id = ?", (source_id,))
    return RedirectResponse("/sources", 303)


@app.post("/sources/{source_id}/delete")
def delete_source(source_id: int):
    with db.session() as conn:
        conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
    return RedirectResponse("/sources?msg=Source+and+its+calls+deleted", 303)


@app.post("/sources/{source_id}/scan")
def scan_now(source_id: int):
    scanner.enqueue("scan", source_id)
    return RedirectResponse("/sources?msg=Scan+queued", 303)


@app.post("/sources/scan-all")
def scan_all():
    with db.session() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM sources WHERE enabled = 1 ORDER BY id")]
    for sid in ids:
        scanner.enqueue("scan", sid)
    return RedirectResponse("/sources?msg=Scans+queued", 303)


# ------------------------------------------------------------------ settings

@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    with db.session() as conn:
        prefs = relevance.get_prefs(conn)
        scored = conn.execute("SELECT COUNT(*) FROM calls WHERE relevance_version = ?", (prefs["version"],)).fetchone()[0]
    return render(request, "settings.html", "settings", prefs=prefs, scored=scored, job=scanner.status())


@app.post("/settings")
def save_settings(keywords: str = Form(""), research_areas: str = Form(""), description: str = Form(""),
                  min_relevance: int = Form(50), reassess: str = Form("")):
    with db.session() as conn:
        changed = relevance.save_prefs(conn, keywords, research_areas, description, max(0, min(100, min_relevance)))
    if changed or reassess:
        scanner.enqueue("reassess")
        return RedirectResponse("/settings?msg=Saved+-+reassessing+all+calls+in+the+background", 303)
    return RedirectResponse("/settings?msg=Saved", 303)


# ----------------------------------------------------------------- scientists

PUB_VIEWS = [("latest", "Latest"), ("new", "New"), ("saved", "Saved")]
PUB_SORTS = {
    "date": "p.pub_date IS NULL, p.pub_date DESC, p.first_seen_at DESC, p.id DESC",
    "found": "p.first_seen_at DESC, p.pub_date DESC, p.id DESC",
    "cited": "COALESCE(p.citations, 0) DESC, p.pub_date DESC",
}


@app.get("/scientists", response_class=HTMLResponse)
def scientists_page(request: Request, scientist: str = "", view: str = "latest", q: str = "", year: str = "",
                    field: str = "", tag: str = "", sort: str = "date", page: int = 1):
    view = view if view in dict(PUB_VIEWS) else "latest"
    sort = sort if sort in PUB_SORTS else "date"
    page = max(1, page)
    with db.session() as conn:
        scientists = conn.execute(
            """SELECT s.*, (SELECT COUNT(DISTINCT l.publication_id) FROM publication_links l WHERE l.scientist_id = s.id) AS n_pubs,
                 (SELECT COUNT(DISTINCT l.publication_id) FROM publication_links l JOIN publications p ON p.id = l.publication_id
                  WHERE l.scientist_id = s.id AND p.seen = 0) AS n_new
               FROM scientists s ORDER BY s.name"""
        ).fetchall()
        base, args = [], []
        if scientist.isdigit():
            base.append("p.id IN (SELECT publication_id FROM publication_links WHERE scientist_id = ?)")
            args.append(int(scientist))
        if q.strip():
            like = f"%{q.strip()}%"
            base.append("(p.title LIKE ? OR p.authors LIKE ? OR p.venue LIKE ? OR p.abstract LIKE ? OR p.doi LIKE ?)")
            args += [like] * 5
        if year.isdigit():
            base.append("substr(p.pub_date, 1, 4) = ?")
            args.append(year)
        if field:
            base.append("p.field = ?")
            args.append(field)
        if tag:
            base.append("EXISTS (SELECT 1 FROM json_each(p.topics) WHERE json_each.value = ?)")
            args.append(tag)
        view_where = {"latest": "1=1", "new": "p.seen = 0", "saved": "p.saved = 1"}
        counts = {k: conn.execute(f"SELECT COUNT(*) FROM publications p WHERE {' AND '.join([view_where[k], *base])}",
                                  args).fetchone()[0] for k, _ in PUB_VIEWS}
        where = " AND ".join([view_where[view], *base])
        offset = (page - 1) * PAGE_SIZE
        rows = conn.execute(f"SELECT p.* FROM publications p WHERE {where} ORDER BY {PUB_SORTS[sort]} LIMIT ? OFFSET ?",
                            [*args, PAGE_SIZE, offset]).fetchall()
        authors_of: dict[int, list] = {}
        links_of: dict[int, list] = {}
        if rows:
            ids = [r["id"] for r in rows]
            marks = ",".join("?" * len(ids))
            for r in conn.execute(
                f"""SELECT DISTINCT l.publication_id, s.id, s.name FROM publication_links l JOIN scientists s ON s.id = l.scientist_id
                    WHERE l.publication_id IN ({marks}) ORDER BY s.name""", ids):
                authors_of.setdefault(r["publication_id"], []).append({"id": r["id"], "name": r["name"]})
            for r in conn.execute(
                f"""SELECT publication_id, kind, MIN(url) AS url FROM publication_links
                    WHERE publication_id IN ({marks}) AND url IS NOT NULL GROUP BY publication_id, kind ORDER BY kind""", ids):
                links_of.setdefault(r["publication_id"], []).append(
                    {"url": r["url"], "label": publications.KIND_LABELS.get(r["kind"], (r["kind"],))[0]})
        years = [r[0] for r in conn.execute(
            "SELECT DISTINCT substr(pub_date, 1, 4) FROM publications WHERE pub_date IS NOT NULL ORDER BY 1 DESC LIMIT 15")]
        last_scan = conn.execute("SELECT MAX(last_success_at) FROM scientists").fetchone()[0]
        fields = conn.execute(
            "SELECT field, COUNT(*) AS n FROM publications WHERE field IS NOT NULL GROUP BY field ORDER BY n DESC").fetchall()
    total = counts[view]
    f = {"scientist": scientist, "view": view, "q": q, "year": year, "field": field, "tag": tag, "sort": sort}

    def link(**overrides):
        params = {**f, "page": page, **overrides}
        return "/scientists?" + urlencode({k: v for k, v in params.items()
                                           if v not in (None, "") and (k, v) not in (("page", 1), ("view", "latest"),
                                                                                    ("sort", "date"))})

    return render(request, "scientists.html", "scientists", rows=rows, scientists=scientists, counts=counts,
                  views=PUB_VIEWS, f=f, link=link, total=total, offset=offset, page=page, authors_of=authors_of,
                  links_of=links_of, years=years, last_scan=last_scan, fields=fields, field_class=_field_class)


def _field_class(field: str | None) -> str:
    """Stable colour slot (0-7) per research field."""
    if not field or field not in publications.FIELDS:
        return "f-other"
    return f"f{publications.FIELDS.index(field)}"


@app.post("/scientists/mark-seen")
def publications_mark_seen(request: Request):
    with db.session() as conn:
        conn.execute("UPDATE publications SET seen = 1 WHERE seen = 0")
    return RedirectResponse(request.headers.get("referer") or "/scientists", status_code=303)


@app.post("/api/publications/{pub_id}/{action}")
def publication_action(pub_id: int, action: str):
    sql = {"save": "saved = 1, seen = 1", "unsave": "saved = 0", "seen": "seen = 1"}.get(action)
    if not sql:
        return JSONResponse({"error": "unknown action"}, 400)
    with db.session() as conn:
        conn.execute(f"UPDATE publications SET {sql} WHERE id = ?", (pub_id,))
    return {"ok": True}


@app.get("/scientists/manage", response_class=HTMLResponse)
def scientists_manage(request: Request):
    with db.session() as conn:
        scientists = conn.execute(
            """SELECT s.*, (SELECT COUNT(DISTINCT publication_id) FROM publication_links WHERE scientist_id = s.id) AS n_pubs
               FROM scientists s ORDER BY s.name""").fetchall()
        profiles: dict[int, list] = {}
        for p in conn.execute(
            """SELECT sp.*, (SELECT COUNT(*) FROM publication_links l WHERE l.profile_id = sp.id) AS n_pubs
               FROM scientist_profiles sp ORDER BY sp.id"""):
            profiles.setdefault(p["scientist_id"], []).append(p)
        runs = conn.execute(
            """SELECT r.*, s.name, sp.kind FROM scan_runs r JOIN scientist_profiles sp ON sp.id = r.profile_id
               JOIN scientists s ON s.id = sp.scientist_id ORDER BY r.id DESC LIMIT 30""").fetchall()
        month_credits = conn.execute(
            "SELECT COALESCE(SUM(credits), 0) FROM scan_runs WHERE profile_id IS NOT NULL AND started_at >= ?",
            (_since(30),)).fetchone()[0]
        interval = conn.execute("SELECT publication_interval_hours FROM preferences WHERE id = 1").fetchone()[0]
    return render(request, "scientists_manage.html", "scientists", scientists=scientists, profiles=profiles, runs=runs,
                  month_credits=month_credits, kinds=publications.KIND_LABELS, interval=interval)


@app.post("/scientists/interval")
def set_scientists_interval(interval: int = Form(...)):
    hours = min(max(1, interval), 8760)
    with db.session() as conn:
        conn.execute("UPDATE preferences SET publication_interval_hours = ? WHERE id = 1", (hours,))
    return RedirectResponse(f"/scientists/manage?msg=All+scientists+are+now+scanned+every+{hours}+hours", 303)


def _add_links(conn, scientist_id: int, text: str) -> int:
    added = 0
    for url in re.split(r"[\s,]+", text or ""):
        url = publications.normalize_profile_url(url)
        if _valid_url(url):
            cur = conn.execute(
                "INSERT OR IGNORE INTO scientist_profiles (scientist_id, url, kind, created_at) VALUES (?,?,?,?)",
                (scientist_id, url, publications.profile_kind(url), db.now()))
            added += cur.rowcount
    return added


@app.post("/scientists")
def add_scientist(name: str = Form(...), affiliation: str = Form(""), links: str = Form("")):
    if not name.strip():
        return RedirectResponse("/scientists/manage?msg=Please+enter+a+name", 303)
    with db.session() as conn:
        sid = conn.execute(
            "INSERT INTO scientists (name, affiliation, created_at) VALUES (?,?,?)",
            (name.strip(), affiliation.strip() or None, db.now())).lastrowid
        n = _add_links(conn, sid, links)
    if n:
        scanner.enqueue("scan_scientist", sid)
    return RedirectResponse(f"/scientists/manage?msg=Scientist+added+with+{n}+link(s)" + ("+-+first+scan+queued" if n else ""), 303)


@app.post("/scientists/{scientist_id}/edit")
def edit_scientist(scientist_id: int, name: str = Form(...), affiliation: str = Form("")):
    with db.session() as conn:
        conn.execute("UPDATE scientists SET name = ?, affiliation = ? WHERE id = ?",
                     (name.strip(), affiliation.strip() or None, scientist_id))
    return RedirectResponse("/scientists/manage?msg=Saved", 303)


@app.post("/scientists/{scientist_id}/links")
def add_scientist_link(scientist_id: int, url: str = Form(...)):
    with db.session() as conn:
        n = _add_links(conn, scientist_id, url)
    if not n:
        return RedirectResponse("/scientists/manage?msg=Not+a+valid+new+link", 303)
    scanner.enqueue("scan_scientist", scientist_id)
    return RedirectResponse("/scientists/manage?msg=Link+added+-+scan+queued", 303)


@app.post("/scientists/links/{profile_id}/delete")
def delete_scientist_link(profile_id: int):
    with db.session() as conn:
        conn.execute("DELETE FROM scientist_profiles WHERE id = ?", (profile_id,))
        conn.execute("DELETE FROM publications WHERE id NOT IN (SELECT publication_id FROM publication_links)")
    return RedirectResponse("/scientists/manage?msg=Link+removed", 303)


@app.post("/scientists/links/{profile_id}/toggle")
def toggle_scientist_link(profile_id: int):
    with db.session() as conn:
        conn.execute("UPDATE scientist_profiles SET enabled = 1 - enabled WHERE id = ?", (profile_id,))
    return RedirectResponse("/scientists/manage", 303)


@app.post("/scientists/{scientist_id}/toggle")
def toggle_scientist(scientist_id: int):
    with db.session() as conn:
        conn.execute("UPDATE scientists SET enabled = 1 - enabled WHERE id = ?", (scientist_id,))
    return RedirectResponse("/scientists/manage", 303)


@app.post("/scientists/{scientist_id}/delete")
def delete_scientist(scientist_id: int):
    with db.session() as conn:
        conn.execute("DELETE FROM scientists WHERE id = ?", (scientist_id,))
        conn.execute("DELETE FROM publications WHERE id NOT IN (SELECT publication_id FROM publication_links)")
    return RedirectResponse("/scientists/manage?msg=Scientist+deleted", 303)


@app.post("/scientists/{scientist_id}/scan")
def scan_scientist_now(scientist_id: int):
    scanner.enqueue("scan_scientist", scientist_id)
    return RedirectResponse("/scientists/manage?msg=Scan+queued", 303)


@app.post("/scientists/scan-all")
def scan_all_scientists(request: Request):
    with db.session() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM scientists WHERE enabled = 1 ORDER BY id")]
    for sid in ids:
        scanner.enqueue("scan_scientist", sid)
    back = request.headers.get("referer") or "/scientists/manage"
    return RedirectResponse(back.split("?")[0] + "?msg=Scans+queued", 303)


# --------------------------------------------------------------- project ideas

IDEA_VIEWS = [("all", "All"), ("new", "New"), ("saved", "Saved"), ("dismissed", "Dismissed")]
IDEA_SORTS = {
    "fit": "i.fit_score DESC, i.id",
    "deadline": "c.deadline IS NULL, c.deadline, i.fit_score DESC",
    "ready": "i.score_ready IS NULL, i.score_ready DESC, i.fit_score DESC",
    "newest": "COALESCE(i.updated_at, i.created_at) DESC",
}


@app.get("/ideas", response_class=HTMLResponse)
def ideas_page(request: Request, view: str = "all", scientist: str = "", sort: str = "fit", min_fit: str = ""):
    from . import ideas as ideas_mod

    view = view if view in dict(IDEA_VIEWS) else "all"
    sort = sort if sort in IDEA_SORTS else "fit"
    today_s = date.today().isoformat()
    with db.session() as conn:
        base = ["(c.deadline IS NULL OR c.deadline >= ?)"]
        args: list = [today_s]
        if scientist.isdigit():
            base.append("EXISTS (SELECT 1 FROM json_each(i.team) WHERE json_extract(json_each.value, '$.scientist_id') = ?)")
            args.append(int(scientist))
        if min_fit.isdigit():
            base.append("i.fit_score >= ?")
            args.append(int(min_fit))
        view_where = {"all": "i.dismissed = 0", "new": "i.dismissed = 0 AND i.seen = 0", "saved": "i.saved = 1",
                      "dismissed": "i.dismissed = 1"}
        frm = "FROM project_ideas i JOIN calls c ON c.id = i.call_id JOIN sources s ON s.id = c.source_id"
        counts = {k: conn.execute(f"SELECT COUNT(*) {frm} WHERE {' AND '.join([w, *base])}", args).fetchone()[0]
                  for k, w in view_where.items()}
        band_sql = {"good": "i.fit_score >= 75", "ok": "i.fit_score >= 55 AND i.fit_score < 75", "weak": "i.fit_score < 55"}
        bands = {k: conn.execute(f"SELECT COUNT(*) {frm} WHERE {' AND '.join([view_where['all'], w, *base])}",
                                 args).fetchone()[0] for k, w in band_sql.items()}
        rows = conn.execute(
            f"""SELECT i.*, c.title AS call_title, c.programme, c.deadline, c.status AS call_status, c.budget_text,
                  c.funding_per_project, c.url AS call_url, {store.SOURCE_NAMES} AS source_name {frm}
                WHERE {' AND '.join([view_where[view], *base])} ORDER BY {IDEA_SORTS[sort]}""", args).fetchall()
        pub_ids = sorted({pid for r in rows for pid in db.loads(r["publication_ids"], [])})
        pubs = {}
        if pub_ids:
            for p in conn.execute(f"SELECT id, title, url, pub_date, venue FROM publications WHERE id IN ({','.join('?' * len(pub_ids))})",
                                  pub_ids):
                pubs[p["id"]] = p
        scientists = conn.execute("SELECT id, name FROM scientists ORDER BY name").fetchall()
        partners = {r["id"]: r for r in conn.execute("SELECT id, name, short_name, partner_type, country FROM partners")}
        last_run = ideas_mod.meta_get(conn, "ideas_last_run")
        n_pubs = conn.execute("SELECT COUNT(*) FROM publications").fetchone()[0]
    f = {"view": view, "scientist": scientist, "sort": sort, "min_fit": min_fit}

    def link(**overrides):
        params = {**f, **overrides}
        return "/ideas?" + urlencode({k: v for k, v in params.items()
                                      if v not in (None, "") and (k, v) not in (("view", "all"), ("sort", "fit"))})

    busy = scanner.status()
    running = any(k in ("ideas", "ideas_refresh") for k, _ in ([busy["current"]] if busy["current"] else []) + busy["pending"])
    return render(request, "ideas.html", "ideas", rows=rows, counts=counts, bands=bands, views=IDEA_VIEWS, f=f, link=link,
                  pubs=pubs, scientists=scientists, partners=partners, last_run=last_run, n_pubs=n_pubs, running=running,
                  loads=db.loads)


@app.get("/ideas/{idea_id}/pdf")
def idea_pdf(idea_id: int):
    from . import pdf

    with db.session() as conn:
        data = pdf.idea_pdf(conn, idea_id)
        title = conn.execute("SELECT COALESCE(acronym, title) FROM project_ideas WHERE id = ?", (idea_id,)).fetchone()
    if data is None:
        return HTMLResponse("Idea not found", 404)
    name = re.sub(r"[^A-Za-z0-9]+", "-", (title[0] if title else "idea") or "idea").strip("-")[:60] or "idea"
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="project-idea-{idea_id}-{name}.pdf"'})


@app.post("/ideas/generate")
def ideas_generate():
    queued = scanner.enqueue("ideas", None)
    return RedirectResponse("/ideas?msg=" + ("Looking+for+new+project+ideas+in+the+background+-+this+takes+a+few+minutes"
                                            if queued else "Already+running"), 303)


@app.post("/ideas/mark-seen")
def ideas_mark_seen(request: Request):
    with db.session() as conn:
        conn.execute("UPDATE project_ideas SET seen = 1 WHERE seen = 0")
    return RedirectResponse(request.headers.get("referer") or "/ideas", 303)


@app.post("/api/ideas/{idea_id}/{action}")
def idea_action(idea_id: int, action: str):
    if action == "refresh":
        with db.session() as conn:
            row = conn.execute("SELECT call_id FROM project_ideas WHERE id = ?", (idea_id,)).fetchone()
        if not row:
            return JSONResponse({"error": "not found"}, 404)
        return {"queued": scanner.enqueue("ideas", row["call_id"])}
    sql = {"save": "saved = 1, seen = 1", "unsave": "saved = 0", "dismiss": "dismissed = 1, seen = 1",
           "restore": "dismissed = 0", "seen": "seen = 1"}.get(action)
    if not sql:
        return JSONResponse({"error": "unknown action"}, 400)
    with db.session() as conn:
        conn.execute(f"UPDATE project_ideas SET {sql} WHERE id = ?", (idea_id,))
    return {"ok": True}


@app.post("/calls/{call_id}/idea")
def call_idea(call_id: int):
    scanner.enqueue("ideas", call_id)
    return RedirectResponse(f"/calls/{call_id}?msg=Drafting+a+project+idea+in+the+background+-+see+Project+ideas+in+a+minute", 303)


# ------------------------------------------------------------------- partners

@app.get("/partners", response_class=HTMLResponse)
def partners_page(request: Request, type: str = ""):
    from . import partners as pmod

    with db.session() as conn:
        rows = conn.execute(
            "SELECT * FROM partners ORDER BY CASE partner_type WHEN 'university' THEN 1 WHEN 'hospital' THEN 2 "
            "WHEN 'company' THEN 3 ELSE 4 END, name").fetchall()
        used = {}
        for r in conn.execute("SELECT consortium FROM project_ideas WHERE dismissed = 0 AND consortium IS NOT NULL"):
            for m in db.loads(r["consortium"], []):
                if m.get("partner_id"):
                    used[m["partner_id"]] = used.get(m["partner_id"], 0) + 1
    counts = {}
    for r in rows:
        counts[r["partner_type"]] = counts.get(r["partner_type"], 0) + 1
    shown = [r for r in rows if not type or r["partner_type"] == type]
    busy = scanner.status()
    jobs = ([busy["current"]] if busy["current"] else []) + busy["pending"]
    profiling = {a for k, a in jobs if k == "profile_partner"}
    refreshing = any(k == "ideas_refresh" for k, _ in jobs)
    return render(request, "partners.html", "partners", rows=shown, counts=counts, total=len(rows), types=pmod.TYPES,
                  f={"type": type}, used=used, loads=db.loads, profiling=profiling, refreshing=refreshing)


def _partner_form(name, short_name, partner_type, country, url, organisation, notes):
    from . import partners as pmod

    ptype = partner_type if partner_type in pmod.TYPES else "company"
    url = url.strip()
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    return (name.strip(), short_name.strip() or None, ptype, country.strip() or None, url or None,
            organisation.strip() or None, notes.strip() or None)


@app.post("/partners")
def add_partner(name: str = Form(...), short_name: str = Form(""), partner_type: str = Form("company"),
                country: str = Form(""), url: str = Form(""), organisation: str = Form(""), notes: str = Form("")):
    vals = _partner_form(name, short_name, partner_type, country, url, organisation, notes)
    if not vals[0]:
        return RedirectResponse("/partners?msg=Please+enter+a+name", 303)
    with db.session() as conn:
        pid = conn.execute(
            """INSERT INTO partners (name, short_name, partner_type, country, url, organisation, notes, created_at)
               VALUES (?,?,?,?,?,?,?,?)""", (*vals, db.now())).lastrowid
    if vals[4]:
        scanner.enqueue("profile_partner", pid)
    return RedirectResponse("/partners?msg=Partner+added" + ("+-+building+its+expertise+profile+in+the+background" if vals[4] else ""), 303)


@app.post("/partners/{partner_id}/edit")
def edit_partner(partner_id: int, name: str = Form(...), short_name: str = Form(""), partner_type: str = Form("company"),
                 country: str = Form(""), url: str = Form(""), organisation: str = Form(""), notes: str = Form(""),
                 expertise: str = Form("")):
    vals = _partner_form(name, short_name, partner_type, country, url, organisation, notes)
    with db.session() as conn:
        old = conn.execute("SELECT url FROM partners WHERE id = ?", (partner_id,)).fetchone()
        conn.execute(
            """UPDATE partners SET name = ?, short_name = ?, partner_type = ?, country = ?, url = ?, organisation = ?,
                 notes = ?, expertise = ? WHERE id = ?""", (*vals, expertise.strip() or None, partner_id))
    if vals[4] and old and old["url"] != vals[4]:
        scanner.enqueue("profile_partner", partner_id)
    return RedirectResponse("/partners?msg=Partner+saved", 303)


@app.post("/partners/{partner_id}/profile")
def reprofile_partner(partner_id: int):
    scanner.enqueue("profile_partner", partner_id)
    return RedirectResponse("/partners?msg=Rebuilding+the+expertise+profile+in+the+background", 303)


@app.post("/partners/{partner_id}/toggle")
def toggle_partner(partner_id: int):
    with db.session() as conn:
        conn.execute("UPDATE partners SET enabled = 1 - enabled WHERE id = ?", (partner_id,))
    return RedirectResponse("/partners", 303)


@app.post("/partners/{partner_id}/delete")
def delete_partner(partner_id: int):
    with db.session() as conn:
        conn.execute("DELETE FROM partners WHERE id = ?", (partner_id,))
    return RedirectResponse("/partners?msg=Partner+deleted", 303)


@app.post("/ideas/refresh-all")
def ideas_refresh_all():
    queued = scanner.enqueue("ideas_refresh", None)
    return RedirectResponse("/ideas?msg=" + ("Re-evaluating+all+ideas+with+the+current+partners+in+the+background"
                                            if queued else "Already+running"), 303)


# ------------------------------------------------------------- notifications

@app.get("/notifications", response_class=HTMLResponse)
def notifications_page(request: Request):
    with db.session() as conn:
        items = conn.execute(
            """SELECT n.*, c.title AS call_title, s.name AS source_name FROM notifications n
               LEFT JOIN calls c ON c.id = n.call_id LEFT JOIN sources s ON s.id = n.source_id
               ORDER BY n.id DESC LIMIT 300"""
        ).fetchall()
    return render(request, "notifications.html", "notifications", items=items)


@app.post("/notifications/read-all")
def read_all():
    with db.session() as conn:
        conn.execute("UPDATE notifications SET read = 1 WHERE read = 0")
    return RedirectResponse("/notifications", 303)


# ----------------------------------------------------------------------- api

@app.get("/api/status")
def api_status():
    st = scanner.status()
    label = None
    if st["current"]:
        kind, arg = st["current"]
        if kind == "scan":
            with db.session() as conn:
                row = conn.execute("SELECT name FROM sources WHERE id = ?", (arg,)).fetchone()
            label = f"Scanning {row['name'] if row else arg}…"
        elif kind == "scan_scientist":
            with db.session() as conn:
                row = conn.execute("SELECT name FROM scientists WHERE id = ?", (arg,)).fetchone()
            label = f"Collecting publications of {row['name'] if row else arg}…"
        elif kind == "ideas":
            label = "Drafting project idea…" if arg else "Finding project ideas…"
        elif kind == "ideas_refresh":
            label = "Re-evaluating project ideas…"
        elif kind == "profile_partner":
            label = "Profiling partner…"
        elif kind == "reassess":
            label = "Reassessing relevance…"
        elif kind == "saved_call":
            label = "Analysing saved call…"
        else:
            label = "Analysing call page…"
    with db.session() as conn:
        unread = conn.execute("SELECT COUNT(*) FROM notifications WHERE read = 0").fetchone()[0]
    return {"busy": bool(st["current"]), "label": label, "pending": len(st["pending"]), "unread": unread}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    from fastapi.responses import FileResponse

    return FileResponse(HERE / "static" / "icons" / "favicon.ico", media_type="image/x-icon")


@app.get("/healthz")
def healthz():
    return {"ok": True}
