"""Project ideas: link open funding calls with the tracked scientists' publications and draft grant ideas.

Every step is done by Claude (one background job):
  1. Selection: from the titles of all open calls, pick those that suit the team's publication profile.
  2. Screening: rate the selected calls (in batches) for how competitive the team would be, considering type of action
     and eligibility, not just topic. Results are cached in idea_screens.
  3. Publications: for the best-rated calls, pick the team's most relevant papers from the full list of titles.
  4. Drafting: write a project idea grounded in those publications.
  5. Review: a separate, strict pass scores call fit, team expertise and readiness (gaps) and lists the gaps;
     the overall fit score is their weighted average.
No Firecrawl credits are used (EU topic details come from the free portal JSON).
"""

import json
import logging
from collections import Counter
from datetime import date, timedelta

from . import ai, db
from .clients import ApiError, claude_json
from .sources import eu_portal
from .partners import match_partner, partners_text
from .store import notify

log = logging.getLogger(__name__)

MIN_DAYS_LEFT = 21          # skip calls closing too soon to prepare a proposal
SELECTED_CALLS = 60         # calls selected by title and sent to screening per run
SCREEN_BATCH = 20
SCREEN_MIN = 60             # minimum screening score to draft an idea
MAX_NEW_IDEAS = 12          # drafted per run
RESCREEN_DAYS = 30
TOP_PUBS = 10               # publications given to the model per idea
WEB_EXTRA = 80              # national-website calls screened in addition to the selected ones


# ------------------------------------------------------------------ helpers

def _authors_of(conn) -> dict[int, list[tuple[int, str]]]:
    out: dict[int, list] = {}
    for r in conn.execute(
        """SELECT DISTINCT l.publication_id, s.id, s.name FROM publication_links l
           JOIN scientists s ON s.id = l.scientist_id ORDER BY s.name"""):
        out.setdefault(r["publication_id"], []).append((r["id"], r["name"]))
    return out


def team_portfolio(conn) -> str:
    """Short text profile of every tracked scientist: fields, frequent topics, recent papers."""
    parts = []
    for s in conn.execute("SELECT * FROM scientists WHERE enabled = 1 ORDER BY name").fetchall():
        pubs = conn.execute(
            """SELECT p.* FROM publications p WHERE p.id IN (SELECT publication_id FROM publication_links WHERE scientist_id = ?)
               ORDER BY p.pub_date DESC""", (s["id"],)).fetchall()
        if not pubs:
            continue
        fields = Counter(p["field"] for p in pubs if p["field"])
        topics = Counter(t for p in pubs if p["topics"] for t in json.loads(p["topics"]))
        recent = "; ".join(p["title"][:110] for p in pubs[:8])
        parts.append(
            f"- {s['name']} ({s['affiliation'] or 'affiliation unknown'}), {len(pubs)} recent publications.\n"
            f"  Fields: {', '.join(f'{k} ({v})' for k, v in fields.most_common(6))}\n"
            f"  Frequent topics: {', '.join(k for k, _ in topics.most_common(18))}\n"
            f"  Latest papers: {recent}")
    return "\n".join(parts) or "(no publications collected yet)"


def _call_text(c, limit: int) -> str:
    bits = [c["summary"] or "", c["description"] or ""]
    return " ".join(b for b in bits if b).strip()[:limit]


def _meta_set(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, value))


def meta_get(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


# --------------------------------------------------------------- matching

def open_calls(conn, call_id: int | None = None) -> list:
    """Open calls with enough time left to prepare a proposal, or the one call asked for."""
    sql = "SELECT c.*, s.name AS source_name, s.kind AS source_kind FROM calls c JOIN sources s ON s.id = c.source_id WHERE "
    if call_id:
        return conn.execute(sql + "c.id = ?", (call_id,)).fetchall()
    cutoff = (date.today() + timedelta(days=MIN_DAYS_LEFT)).isoformat()
    return conn.execute(sql + """c.dismissed = 0 AND COALESCE(c.status, '') != 'closed'
                                 AND (c.deadline IS NULL OR c.deadline >= ?) ORDER BY c.id""", (cutoff,)).fetchall()


PUBS_SCHEMA = {
    "type": "object",
    "properties": {"ids": {"type": "array", "items": {"type": "integer"}, "description": "Most relevant first"}},
    "required": ["ids"],
}

PUBS_LIST = """PUBLICATIONS of a research team (id | year | title | topics | team authors):
{pubs}
"""

PUBS_PROMPT = """From the publications above, pick the {limit} that best show the team can deliver a project for the funding call
below: same subject first, then methods that carry over. Prefer recent papers and, where equally relevant, different team
authors. Return their ids, most relevant first.

CALL: {title}
Programme: {programme}
{text}
"""


def publication_list(conn, authors: dict) -> str:
    """Titles of all publications, in a fixed order so that the list is cached between requests."""
    lines = []
    for p in conn.execute("SELECT id, title, pub_date, topics FROM publications ORDER BY id"):
        who = ", ".join(n for _, n in authors.get(p["id"], []))
        lines.append(f"{p['id']} | {(p['pub_date'] or '?')[:4]} | {p['title'][:200]} | "
                     f"{', '.join(db.loads(p['topics'], []))} | {who or '-'}")
    return PUBS_LIST.format(pubs="\n".join(lines))


def related_publications(call, pub_list: str) -> list[int]:
    prompt = PUBS_PROMPT.format(limit=TOP_PUBS, title=call["title"], programme=call["programme"] or "-",
                                text=_call_text(call, 2500))
    ids = claude_json(prompt, PUBS_SCHEMA, effort="low", context=pub_list).get("ids", [])
    return list(dict.fromkeys(ids))[:TOP_PUBS]


SCREEN_SCHEMA = {
    "type": "object",
    "properties": {
        "scores": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "integer"}, "score": {"type": "integer"}, "reason": {"type": "string"}},
                "required": ["id", "score", "reason"],
            },
        }
    },
    "required": ["scores"],
}

SCREEN_PROMPT = """You are an experienced grant strategist for a university research team in Lithuania (EU).

RESEARCH TEAM (based on their recent publications):
{portfolio}

For each open funding call below, rate 0-100 how good an opportunity it is for THIS team to lead or join a competitive
proposal built on their demonstrated expertise. Consider: thematic fit with their publications; whether the call funds
research/innovation projects such a team can apply for (vs. infrastructure, procurement, training-only, events,
policy support); eligibility hints (e.g. only for municipalities, companies, specific countries, individuals);
and funding size relative to effort. 80-100 = excellent fit, 60-79 = good, 40-59 = possible with partners,
below 40 = poor. Give a one-sentence reason in English.

CALLS:
{calls}
"""


def screen(conn, calls: list, portfolio: str) -> dict[int, tuple[int, str]]:
    out = {}
    for i in range(0, len(calls), SCREEN_BATCH):
        batch = calls[i:i + SCREEN_BATCH]
        blocks = [
            f"[id={c['id']}] {c['title']}\n"
            f"Programme: {c['programme'] or '-'} | Source: {c['source_name']} | Deadline: {c['deadline'] or 'open'} | "
            f"Budget: {c['budget_text'] or '-'} | Per project: {c['funding_per_project'] or '-'}\n"
            f"{_call_text(c, 600)}" for c in batch]
        try:
            result = claude_json(SCREEN_PROMPT.format(portfolio=portfolio, calls="\n\n".join(blocks)), SCREEN_SCHEMA)
        except ApiError as e:
            log.warning("Idea screening failed: %s", e)
            continue
        ids = {c["id"] for c in batch}
        for s in result.get("scores", []):
            cid = s.get("id")
            if cid not in ids:
                continue
            score = max(0, min(100, int(s.get("score") or 0)))
            out[cid] = (score, s.get("reason", ""))
            conn.execute(
                """INSERT INTO idea_screens (call_id, screen_score, screen_reason, screened_at)
                   VALUES (?,?,?,?) ON CONFLICT(call_id) DO UPDATE SET screen_score = excluded.screen_score, screen_reason = excluded.screen_reason,
                   screened_at = excluded.screened_at""",
                (cid, score, s.get("reason", ""), db.now()))
        conn.commit()
    return out


# ---------------------------------------------------------------- drafting

IDEA_SCHEMA = {
    "type": "object",
    "properties": {
        "fit_score": {"type": "integer", "description": "0-100: how competitive this team would be for this call"},
        "fit_reason": {"type": "string", "description": "2-3 sentences: why this call fits the team (or not)"},
        "title": {"type": "string", "description": "Working title of the proposed project"},
        "acronym": {"type": ["string", "null"]},
        "summary": {"type": "string", "description": "4-6 sentences: problem, idea, what will be built/studied, result"},
        "objectives": {"type": "array", "items": {"type": "string"}, "description": "3-5 specific objectives"},
        "work_packages": {"type": "array", "items": {"type": "string"},
                          "description": "3-6 work packages, each 'WP name: one-sentence content'"},
        "impact": {"type": "string", "description": "Expected results and impact (2-4 sentences)"},
        "call_alignment": {"type": "string", "description": "How the idea answers the call's scope / expected outcomes"},
        "team": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "role": {"type": "string"}},
                "required": ["name", "role"],
            },
            "description": "Tracked scientists to involve, with their role in the project",
        },
        "supporting_publication_ids": {"type": "array", "items": {"type": "integer"},
                                       "description": "ids of the publications that best prove the needed expertise"},
        "consortium": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": "Exactly as in the KNOWN PARTNERS list"},
                               "role": {"type": "string"}},
                "required": ["name", "role"],
            },
            "description": "Known partners to bring in (only from the KNOWN PARTNERS list), with their role",
        },
        "gaps": {"type": "string", "description": "Expertise, partners or eligibility checks still missing AFTER "
                                                  "using the known partners"},
    },
    "required": ["fit_score", "fit_reason", "title", "summary", "objectives", "work_packages", "impact",
                 "call_alignment", "team", "supporting_publication_ids", "consortium", "gaps"],
}

IDEA_PROMPT = """You are an experienced grant writer helping a university research team in Lithuania (EU) prepare an
application. Draft ONE concrete, realistic project idea for the funding call below that builds directly on the team's
own published work (cite it through supporting_publication_ids). The idea must fit the call's scope, type of action
and expected outcomes, and should combine the strengths of the team members where it makes sense. Be specific about
what will be developed, validated or demonstrated. Do not invent results the team has not published.
Propose a consortium from the KNOWN PARTNERS where they genuinely add what the call or the idea needs (e.g. clinical
validation, industrial uptake, international partners required by the call) - do not add partners without a clear
role. Name expertise, partner types or countries that are still missing in "gaps". Write in English even if the call
is in another language.

RESEARCH TEAM:
{portfolio}

KNOWN PARTNERS (organisations and people the team can invite):
{partners}

FUNDING CALL [{call_id}]
Title: {title}
Programme: {programme} | Source: {source} | Status: {status}
Opening: {opening} | Deadline: {deadline} {deadline_note}
Total budget: {budget} | Funding per project: {fpp}
Description: {description}
Eligibility: {eligibility}

TEAM PUBLICATIONS MOST RELATED TO THIS CALL:
{pubs}
"""


def draft_idea(conn, call, portfolio: str, authors: dict, pub_list: str) -> int | None:
    c = conn.execute("SELECT c.*, s.name AS source_name FROM calls c JOIN sources s ON s.id = c.source_id WHERE c.id = ?",
                     (call["id"],)).fetchone()
    conn.commit()  # no write lock while waiting for Claude
    try:
        pub_ids = related_publications(c, pub_list)
    except ApiError as e:
        log.warning("Choosing publications for call %s failed: %s", c["id"], e)
        return None
    pub_rows = {r["id"]: r for r in conn.execute(
        f"SELECT * FROM publications WHERE id IN ({','.join('?' * len(pub_ids))})", pub_ids)}
    blocks = []
    for pid in pub_ids:
        p = pub_rows.get(pid)
        if not p:
            continue
        who = ", ".join(n for _, n in authors.get(pid, []))
        topics = ", ".join(json.loads(p["topics"])) if p["topics"] else ""
        blocks.append(f"[pub id={pid}] {p['title']} ({p['pub_date'] or '?'}; {p['venue'] or '-'})\n"
                      f"Team authors: {who or '-'} | Field: {p['field'] or '-'} | Topics: {topics}\n"
                      f"{(p['abstract'] or '')[:600]}")
    prompt = IDEA_PROMPT.format(
        portfolio=portfolio, call_id=c["id"], title=c["title"], programme=c["programme"] or "-", source=c["source_name"],
        status=c["status"] or "-", opening=c["opening_date"] or "-", deadline=c["deadline"] or "open",
        deadline_note=f"({c['deadline_note']})" if c["deadline_note"] else "", budget=c["budget_text"] or "-",
        fpp=c["funding_per_project"] or "-", description=_call_text(c, 5000) or "(only the title is known)",
        eligibility=(c["eligibility"] or "-")[:2000], pubs="\n\n".join(blocks), partners=partners_text(conn))
    try:
        idea = claude_json(prompt, IDEA_SCHEMA)
    except ApiError as e:
        log.warning("Drafting idea for call %s failed: %s", c["id"], e)
        return None

    names = {s["name"].lower(): s["id"] for s in conn.execute("SELECT id, name FROM scientists")}
    team = []
    for t in idea.get("team", []):
        sid = names.get((t.get("name") or "").lower()) or next(
            (i for n, i in names.items() if n.split()[-1][:6] in (t.get("name") or "").lower()), None)
        team.append({"scientist_id": sid, "name": t.get("name"), "role": t.get("role")})
    valid_pubs = [p for p in idea.get("supporting_publication_ids", []) if p in pub_rows]
    consortium = [{"partner_id": match_partner(conn, m.get("name")), "name": m.get("name"), "role": m.get("role")}
                  for m in idea.get("consortium", []) if m.get("name")]
    values = (
        max(0, min(100, int(idea.get("fit_score") or 0))), idea.get("fit_reason"), idea.get("title"), idea.get("acronym"),
        idea.get("summary"), db.dumps(idea.get("objectives", [])), db.dumps(idea.get("work_packages", [])),
        idea.get("impact"), idea.get("call_alignment"), db.dumps(team), db.dumps(valid_pubs), idea.get("gaps"),
        db.now(), db.dumps(consortium),
    )
    conn.execute(
        """INSERT INTO project_ideas (fit_score, fit_reason, title, acronym, summary, objectives, work_packages, impact,
             call_alignment, team, publication_ids, gaps, created_at, consortium, call_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(call_id) DO UPDATE SET fit_score = excluded.fit_score, fit_reason = excluded.fit_reason,
             title = excluded.title, acronym = excluded.acronym, summary = excluded.summary,
             objectives = excluded.objectives, work_packages = excluded.work_packages, impact = excluded.impact,
             call_alignment = excluded.call_alignment, team = excluded.team, publication_ids = excluded.publication_ids,
             gaps = excluded.gaps, updated_at = excluded.created_at, seen = 0,
             consortium = excluded.consortium, evaluated_at = NULL""",
        (*values, c["id"]))
    conn.commit()
    return conn.execute("SELECT id FROM project_ideas WHERE call_id = ?", (c["id"],)).fetchone()["id"]


# --------------------------------------------------------------- reviewing

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "call_fit": {"type": "integer", "description": "0-100"},
        "call_fit_note": {"type": "string"},
        "team_expertise": {"type": "integer", "description": "0-100"},
        "team_expertise_note": {"type": "string"},
        "readiness": {"type": "integer", "description": "0-100, 100 = nothing missing"},
        "readiness_note": {"type": "string"},
        "verdict": {"type": "string", "description": "One plain-language sentence: should the team pursue this and why"},
        "gaps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "What is missing, concretely (max ~15 words)"},
                    "kind": {"type": "string", "enum": ["partner", "expertise", "eligibility", "resources", "data", "other"]},
                    "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                    "covered_by": {"type": ["string", "null"],
                                   "description": "Name of a KNOWN PARTNER that could close this gap, if any"},
                },
                "required": ["text", "kind", "severity"],
            },
        },
    },
    "required": ["call_fit", "call_fit_note", "team_expertise", "team_expertise_note", "readiness", "readiness_note",
                 "verdict", "gaps"],
}

REVIEW_PROMPT = """You are a strict, experienced evaluator on a grant panel. Assess the project idea below for the
funding call, as if deciding whether the research team should invest weeks in writing the proposal.

Score three dimensions from 0 to 100 and be critical - most ideas are NOT excellent:
- call_fit: how precisely the idea answers the call's scope, expected outcomes and type of action
  (90+ = could be the call's textbook example; 70-89 = clearly in scope; 50-69 = partly in scope / needs reframing;
  below 50 = mismatch or wrong type of action).
- team_expertise: how strongly the team's OWN publications prove they can deliver the core work
  (90+ = several directly relevant papers on the exact topic; 70-89 = solid related work; 50-69 = adjacent work only;
  below 50 = little evidence).
- readiness: how little is missing to submit a competitive, eligible proposal - consortium/partners required by the
  call, missing expertise, eligibility conditions, data or infrastructure access, time to deadline
  (90+ = could start writing now; 70-89 = a few partners or checks; 50-69 = significant gaps;
  below 50 = major blockers).
Give each a one-sentence note. List the concrete gaps (partners, expertise, eligibility checks, resources, data) with
severity. Write in English.

TEAM: {team}

KNOWN PARTNERS the team can invite (count a gap as largely solved when a known partner clearly covers it, and set
covered_by; readiness should reflect what is still missing after the proposed consortium):
{partners}

PROPOSED CONSORTIUM: {consortium}

CALL: {call_title}
Programme: {programme} | Deadline: {deadline} | Per project: {fpp}
{call_text}
Eligibility: {eligibility}

PROJECT IDEA: {title}
{summary}
Objectives: {objectives}
Work packages: {wps}
Team roles: {roles}
Drafter's notes on gaps: {gaps}
Supporting team publications: {pubs}
"""

WEIGHTS = {"call": 0.4, "team": 0.35, "ready": 0.25}


def review_idea(conn, idea_id: int) -> bool:
    conn.commit()
    i = conn.execute(
        """SELECT i.*, c.title AS call_title, c.programme, c.deadline, c.funding_per_project, c.summary AS call_summary,
             c.description AS call_description, c.eligibility FROM project_ideas i JOIN calls c ON c.id = i.call_id
           WHERE i.id = ?""", (idea_id,)).fetchone()
    if not i:
        return False
    pub_ids = db.loads(i["publication_ids"], [])
    pubs = [r["title"] for r in conn.execute(
        f"SELECT title FROM publications WHERE id IN ({','.join('?' * len(pub_ids))})", pub_ids)] if pub_ids else []
    team = "; ".join(s["name"] + (f" ({s['affiliation']})" if s["affiliation"] else "")
                     for s in conn.execute("SELECT name, affiliation FROM scientists WHERE enabled = 1"))
    prompt = REVIEW_PROMPT.format(
        team=team, call_title=i["call_title"], programme=i["programme"] or "-", deadline=i["deadline"] or "open",
        fpp=i["funding_per_project"] or "-",
        call_text=" ".join(x for x in (i["call_summary"], i["call_description"]) if x)[:3500] or "(only the title is known)",
        eligibility=(i["eligibility"] or "-")[:1500], title=i["title"], summary=i["summary"],
        objectives="; ".join(db.loads(i["objectives"], [])), wps="; ".join(db.loads(i["work_packages"], [])),
        roles="; ".join(f"{t['name']}: {t['role']}" for t in db.loads(i["team"], [])), gaps=i["gaps"] or "-",
        pubs="; ".join(pubs) or "-", partners=partners_text(conn),
        consortium="; ".join(f"{m['name']}: {m['role']}" for m in db.loads(i["consortium"], [])) or "(none proposed)")
    try:
        r = claude_json(prompt, REVIEW_SCHEMA)
    except ApiError as e:
        log.warning("Reviewing idea %s failed: %s", idea_id, e)
        return False
    clamp = lambda v: max(0, min(100, int(v or 0)))  # noqa: E731
    sc, st, sr = clamp(r.get("call_fit")), clamp(r.get("team_expertise")), clamp(r.get("readiness"))
    overall = round(WEIGHTS["call"] * sc + WEIGHTS["team"] * st + WEIGHTS["ready"] * sr)
    order = {"high": 0, "medium": 1, "low": 2}
    gaps = sorted(r.get("gaps", []), key=lambda g: order.get(g.get("severity"), 3))
    for g in gaps:
        g["covered_by_id"] = match_partner(conn, g.get("covered_by"))
    review = {"verdict": r.get("verdict"), "notes": {"call": r.get("call_fit_note"), "team": r.get("team_expertise_note"),
                                                     "ready": r.get("readiness_note")}, "gaps": gaps}
    conn.execute(
        """UPDATE project_ideas SET score_call = ?, score_team = ?, score_ready = ?, fit_score = ?, review = ?,
             evaluated_at = ? WHERE id = ?""", (sc, st, sr, overall, db.dumps(review), db.now(), idea_id))
    conn.commit()
    return True


def review_missing(conn) -> int:
    ids = [r["id"] for r in conn.execute("SELECT id FROM project_ideas WHERE evaluated_at IS NULL")]
    return sum(review_idea(conn, i) for i in ids)


def _prepare(conn, call_rows) -> None:
    """Make sure EU grant topics have their (free) full description before drafting."""
    eu = [c for c in call_rows if c["source_kind"] == "eu_portal" and not c["detail_fetched_at"]]
    if eu:
        try:
            eu_portal.refresh_details(conn, eu)
        except Exception:  # noqa: BLE001 - drafting still works from the title/summary
            log.exception("Fetching EU topic details failed")


# --------------------------------------------------------------------- run

def refresh_all(trigger: str = "manual") -> dict:
    """Redraft and re-review every active idea (e.g. after the partner list changed)."""
    conn = db.connect()
    try:
        ids = [r["call_id"] for r in conn.execute(
            """SELECT i.call_id FROM project_ideas i JOIN calls c ON c.id = i.call_id
               WHERE i.dismissed = 0 AND (c.deadline IS NULL OR c.deadline >= date('now')) ORDER BY i.fit_score DESC""")]
    finally:
        conn.close()
    done = sum(generate(cid, trigger).get("drafted", 0) for cid in ids)
    log.info("Refreshed %s of %s ideas", done, len(ids))
    return {"refreshed": done}


def generate(call_id: int | None = None, trigger: str = "manual") -> dict:
    """Find new ideas (or regenerate the idea for one call). Returns stats."""
    stats = {"screened": 0, "drafted": 0}
    conn = db.connect()
    try:
        portfolio = team_portfolio(conn)
        authors = _authors_of(conn)
        if not authors:
            return stats
        pub_list = publication_list(conn, authors)

        calls = open_calls(conn, call_id)
        if call_id:
            if calls:
                _prepare(conn, calls)
                iid = draft_idea(conn, calls[0], portfolio, authors, pub_list)
                if iid:
                    review_idea(conn, iid)
                    stats["drafted"] = 1
            return stats

        have = {r["call_id"] for r in conn.execute("SELECT call_id FROM project_ideas")}
        recent = (date.today() - timedelta(days=RESCREEN_DAYS)).isoformat()
        screened = {r["call_id"]: r for r in conn.execute("SELECT * FROM idea_screens WHERE screened_at >= ?", (recent,))}
        by_id = {c["id"]: c for c in calls}
        fresh = [c for c in calls if c["id"] not in have and c["id"] not in screened]
        # National websites have few calls, so all of them are screened; the many others are selected by title first.
        national = [c for c in fresh if c["source_kind"] == "web"][:WEB_EXTRA]
        others = [c for c in fresh if c["source_kind"] != "web"]
        conn.commit()
        to_screen = [by_id[i] for i in ai.pick_calls(portfolio, others, SELECTED_CALLS)] + national
        results = screen(conn, to_screen, portfolio)
        stats["screened"] = len(results)

        # best screened calls (this run or earlier) that have no idea yet
        pool = [(cid, sc) for cid, (sc, _) in results.items()]
        pool += [(cid, r["screen_score"]) for cid, r in screened.items() if cid not in results]
        pool = sorted(((cid, sc) for cid, sc in pool if sc >= SCREEN_MIN and cid in by_id and cid not in have),
                      key=lambda x: -x[1])[:MAX_NEW_IDEAS]
        _prepare(conn, [by_id[cid] for cid, _ in pool])
        new_ids = []
        for cid, _ in pool:
            iid = draft_idea(conn, by_id[cid], portfolio, authors, pub_list)
            if iid:
                review_idea(conn, iid)
                new_ids.append(iid)
        review_missing(conn)
        stats["drafted"] = len(new_ids)
        _meta_set(conn, "ideas_last_run", db.now())
        if new_ids:
            notify(conn, "new_idea", f"{len(new_ids)} new project idea{'s' if len(new_ids) > 1 else ''} "
                                     f"matching open calls with the team's publications")
        conn.commit()
        log.info("Project ideas: %s", stats)
        return stats
    finally:
        conn.close()
