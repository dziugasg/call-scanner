"""AI tasks: extracting calls from pages and scoring their relevance."""

from datetime import date

from .clients import gemini_json

S = lambda desc=None, nullable=False, **kw: {"type": "STRING", **({"description": desc} if desc else {}), **({"nullable": True} if nullable else {}), **kw}  # noqa: E731
N = lambda desc=None: {"type": "NUMBER", "nullable": True, **({"description": desc} if desc else {})}  # noqa: E731

STATUS = S("open | forthcoming | closed | unknown", enum=["open", "forthcoming", "closed", "unknown"])

LISTING_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "title": S("Call title exactly as shown, original language"),
                    "url": S("Absolute URL of this call's own page, copied from LINKS"),
                    "programme": S("Programme / scheme / partnership the call belongs to", nullable=True),
                    "opening_date": S("YYYY-MM-DD", nullable=True),
                    "deadline": S("Submission deadline, YYYY-MM-DD", nullable=True),
                    "deadline_note": S("Time, timezone, 'continuous', multiple stages etc.", nullable=True),
                    "deadline_is_estimate": {"type": "BOOLEAN"},
                    "status": STATUS,
                    "budget_text": S("Budget as written on the page", nullable=True),
                    "budget_eur": N("Total budget in EUR as a number"),
                    "summary": S("One short sentence from the listing, original language", nullable=True),
                },
                "required": ["title", "url", "status", "deadline_is_estimate"],
            },
        },
        "next_page_url": S("Absolute URL of the next listing page, if pagination exists", nullable=True),
    },
    "required": ["items"],
}

LISTING_PROMPT = """You extract funding opportunities from a listing page of a funding website.
Today is {today}. Page URL: {url}

Rules:
- Return only individual funding calls / grant opportunities / calls for proposals that someone can apply to.
  Exclude navigation, filters, news, events, results announcements, cookie notices and funded-project pages.
- Include calls in every status shown (open, forthcoming/planned, closed).
- url: the link to that call's own page, chosen from LINKS (absolute URL). If the call has no own page, use the page URL.
- Keep all text in the original language of the page. Do not translate.
- Dates as YYYY-MM-DD. If only a countdown is shown (e.g. "79d. 13:50"), compute the deadline from today and set
  deadline_is_estimate=true. Otherwise deadline_is_estimate=false.
- Lithuanian status words: "Paskelbtas" = open, "Planuojamas" = forthcoming, "Pasibaigęs" = closed, "Sustabdytas" = closed.
  If the deadline has passed, status is closed.
- budget_eur: total call budget in EUR if stated ("10 mln. Eur" = 10000000, "522 tūkst. Eur" = 522000), else null.
- next_page_url: link to the next page of this same listing (from LINKS), or null.

PAGE CONTENT (markdown):
{markdown}

LINKS:
{links}
"""

DETAIL_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "title": S("Call title, original language"),
        "programme": S("Programme / scheme / partnership", nullable=True),
        "identifier": S("Official call code/number if any", nullable=True),
        "description": S("What the call funds and its aims: 3-6 sentences, original language"),
        "opening_date": S("YYYY-MM-DD", nullable=True),
        "deadline": S("Next submission deadline, YYYY-MM-DD", nullable=True),
        "deadline_note": S("Time, timezone, stages, other deadlines", nullable=True),
        "status": STATUS,
        "budget_text": S("Total call budget as written", nullable=True),
        "budget_eur": N("Total call budget in EUR as a number"),
        "funding_per_project": S("Funding per project / rate, as written", nullable=True),
        "eligibility": S("Who can apply and key conditions, concise, original language", nullable=True),
        "documents": {
            "type": "ARRAY",
            "items": {"type": "OBJECT", "properties": {"title": S(), "url": S()}, "required": ["title", "url"]},
        },
        "material_changes": {
            "type": "ARRAY",
            "description": "Only when PREVIOUS is given: substantive differences vs PREVIOUS",
            "items": {
                "type": "OBJECT",
                "properties": {"field": S(), "old": S(nullable=True), "new": S(nullable=True)},
                "required": ["field"],
            },
        },
    },
    "required": ["title", "description", "status", "documents", "material_changes"],
}

DETAIL_PROMPT = """You extract structured information about one funding call from its web page.
Today is {today}. Page URL: {url}

Rules:
- Keep all text in the original language of the page. Do not translate.
- Dates as YYYY-MM-DD. "deadline" is the next upcoming submission deadline (or the last one if all passed).
- status: open | forthcoming | closed | unknown (closed if the deadline has passed).
- budget_eur: total call budget in EUR as a number, if stated.
- documents: call documents / guides / templates / regulations linked from the page (absolute URLs from LINKS).
- eligibility: who can apply (organisation types, countries, consortium rules) and key conditions; concise.
{previous_block}
PAGE CONTENT (markdown):
{markdown}

LINKS:
{links}
"""

PREVIOUS_BLOCK = """
PREVIOUS (what we extracted from this page last time):
{previous}

Change tracking:
- For every text field whose meaning has NOT materially changed, return the PREVIOUS value verbatim.
- In material_changes list only substantive changes to: title, deadline, opening_date, status, budget,
  funding_per_project, eligibility, documents (added/removed). Ignore rewording and formatting. Use short old/new values.
"""

RELEVANCE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "scores": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "id": {"type": "INTEGER"},
                    "score": {"type": "INTEGER", "description": "0-100"},
                    "reason": S("One concise sentence in English"),
                },
                "required": ["id", "score", "reason"],
            },
        }
    },
    "required": ["scores"],
}

RELEVANCE_PROMPT = """You assess how relevant funding calls are for a specific applicant.

APPLICANT PROFILE
{profile}

Scoring (0-100):
- 80-100: strong fit - topic clearly matches the applicant's research/business and the applicant is plausibly eligible.
- 50-79: partial fit - related topic, or good topic but uncertain eligibility/scope.
- 20-49: weak or tangential.
- 0-19: unrelated, or clearly not eligible (e.g. only municipalities/schools when the applicant is a company or researcher).
Judge semantic meaning, not just keyword overlap. Calls may be in Lithuanian or other languages.
Reason: one concise sentence in English explaining the fit or mismatch.

CALLS
{calls}
"""


def _links(links: list[str], limit: int = 400) -> str:
    seen, out = set(), []
    for link in links or []:
        if link not in seen and link.startswith("http"):
            seen.add(link)
            out.append(link)
    return "\n".join(out[:limit])


def extract_listing(markdown: str, links: list[str], url: str) -> dict:
    prompt = LISTING_PROMPT.format(
        today=date.today().isoformat(), url=url, markdown=markdown[:180_000], links=_links(links)
    )
    return gemini_json(prompt, LISTING_SCHEMA)


def extract_detail(markdown: str, links: list[str], url: str, previous: dict | None = None) -> dict:
    import json

    previous_block = PREVIOUS_BLOCK.format(previous=json.dumps(previous, ensure_ascii=False, indent=1)) if previous else ""
    prompt = DETAIL_PROMPT.format(
        today=date.today().isoformat(),
        url=url,
        markdown=markdown[:120_000],
        links=_links(links, 250),
        previous_block=previous_block,
    )
    return gemini_json(prompt, DETAIL_SCHEMA)


def score_relevance(profile: str, calls: list[dict]) -> dict[int, tuple[int, str]]:
    """calls: [{id, title, programme, source, text}] -> {id: (score, reason)}"""
    blocks = []
    for c in calls:
        blocks.append(
            f"[id={c['id']}] {c['title']}\n"
            f"Programme: {c.get('programme') or '-'} | Source: {c.get('source') or '-'}\n"
            f"{(c.get('text') or '').strip()[:1500]}"
        )
    prompt = RELEVANCE_PROMPT.format(profile=profile, calls="\n\n".join(blocks))
    result = gemini_json(prompt, RELEVANCE_SCHEMA)
    out = {}
    for s in result.get("scores", []):
        try:
            out[int(s["id"])] = (max(0, min(100, int(s["score"]))), s.get("reason", ""))
        except (KeyError, TypeError, ValueError):
            continue
    return out


DUPLICATE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "results": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {"pair": {"type": "INTEGER"}, "same_call": {"type": "BOOLEAN"}},
                "required": ["pair", "same_call"],
            },
        }
    },
    "required": ["results"],
}

DUPLICATE_PROMPT = """For each pair, decide whether both entries describe the SAME funding call - the same call for
proposals published by different websites, possibly in different languages (e.g. an international call and a national
funding agency's page about taking part in that call, or two national agencies announcing one call).

NOT the same call: different calls of the same programme, different topics, rounds, stages or years; a programme or an
always-open scheme versus one specific call of it; calls with different partner countries.
A shared deadline or a similar subject alone is not proof. When unsure, answer false.
Strong evidence FOR the same call: matching titles together with the same deadline and the same total budget, or a page
that links to the other one for more information. One website may leave out "second call" or the round from the title.

{pairs}
"""


def same_call_pairs(pairs: list[tuple[dict, dict]]) -> list[bool]:
    def fmt(c):
        text = " ".join((c.get("description") or c.get("summary") or "").split())[:350]
        deadline = f"{c.get('deadline') or '-'}{' (approx.)' if c.get('deadline_is_estimate') else ''}"
        return (f"{c['title']} | number: {c.get('external_id') or '-'} | programme: {c.get('programme') or '-'} | "
                f"opens: {c.get('opening_date') or '-'} | deadline: {deadline} | budget: {c.get('budget_text') or '-'} | "
                f"{c.get('url')} | {text}")

    def facts(a, b):
        found = []
        if a.get("budget_eur") and a.get("budget_eur") == b.get("budget_eur"):
            found.append("same total budget")
        for x, y, names in ((a, b, "A's page links to B's page"), (b, a, "B's page links to A's page")):
            if y.get("url") and y["url"].rstrip("/") in (x.get("documents") or ""):
                found.append(names)
        return f"\nFacts: {'; '.join(found)}" if found else ""

    verdicts = [False] * len(pairs)
    for start in range(0, len(pairs), 25):
        chunk = pairs[start : start + 25]
        text = "\n\n".join(f"[pair={start + i}]\nA: {fmt(a)}\nB: {fmt(b)}{facts(a, b)}" for i, (a, b) in enumerate(chunk))
        result = gemini_json(DUPLICATE_PROMPT.format(pairs=text), DUPLICATE_SCHEMA)
        for r in result.get("results", []):
            idx = r.get("pair")
            if isinstance(idx, int) and 0 <= idx < len(pairs):
                verdicts[idx] = bool(r.get("same_call"))
    return verdicts
