"""Partners: known organisations and people to build consortia with.

Each partner gets a short AI expertise profile made from its website (fetched directly for free; Firecrawl is used
only when a site blocks direct requests or for ResearchGate profiles). The profiles - plus your own notes - are given
to the project-idea drafting and review steps so ideas propose realistic consortia and gaps are checked against
partners you already have.
"""

import json
import logging
import re

import httpx

from . import db
from .clients import ApiError, claude_json, firecrawl_scrape, require_claude

log = logging.getLogger(__name__)

TYPES = {
    "university": "University",
    "hospital": "Hospital / Clinic",
    "company": "Company",
    "scientist": "Scientist",
}

BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0 Safari/537.36")

PROFILE_SCHEMA = {
    "type": "object",
    "properties": {
        "full_name": {"type": ["string", "null"], "description": "Official full name, if shown"},
        "country": {"type": ["string", "null"], "description": "Country of the headquarters / institution"},
        "expertise": {"type": "string", "description": "2-4 sentences: what they do, core expertise, products, "
                                                       "facilities or research areas relevant to R&D projects"},
        "capabilities": {"type": "array", "items": {"type": "string"},
                         "description": "4-8 short capability tags (1-3 words), e.g. 'Clinical trials', 'Edge AI'"},
        "project_roles": {"type": "string", "description": "Typical roles in a funded consortium, one sentence"},
    },
    "required": ["expertise", "capabilities", "project_roles"],
}

PROFILE_PROMPT = """Below is the website text of a potential partner for EU / national research and innovation projects.
Summarise who they are and what expertise, products, data, facilities or networks they could bring to a consortium.
Only state what the text supports; if the text says little, keep it short. Write in English.

Partner: {name} ({ptype}{org})
Website: {url}

{text}
"""


def _html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|noscript|svg).*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    import html as h

    return re.sub(r"\s+", " ", h.unescape(text)).strip()


def fetch_site_text(url: str) -> tuple[str, int]:
    """Returns (page text, Firecrawl credits used)."""
    if "researchgate.net" not in url:
        try:
            r = httpx.get(url, headers={"User-Agent": BROWSER_UA, "Accept-Language": "en,lt;q=0.8"},
                          follow_redirects=True, timeout=30)
            if r.status_code == 200 and "html" in r.headers.get("content-type", ""):
                text = _html_to_text(r.text)
                if len(text) > 400:
                    return text[:20000], 0
        except httpx.HTTPError as e:
            log.info("Direct fetch of %s failed (%s) - trying Firecrawl", url, e)
    data = firecrawl_scrape(url, formats=("markdown",))
    md = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", data.get("markdown") or "")
    return md[:20000], int((data.get("metadata") or {}).get("creditsUsed") or 1)


def profile_partner(partner_id: int) -> dict:
    conn = db.connect()
    try:
        p = conn.execute("SELECT * FROM partners WHERE id = ?", (partner_id,)).fetchone()
        if not p:
            return {}
        if not p["url"]:
            conn.execute("UPDATE partners SET profile_error = ? WHERE id = ?",
                         ("No link - add a website to build the expertise profile", partner_id))
            conn.commit()
            return {}
        try:
            require_claude()
            text, credits = fetch_site_text(p["url"])
            prompt = PROFILE_PROMPT.format(name=p["name"], ptype=TYPES.get(p["partner_type"], p["partner_type"]),
                                           org=f", {p['organisation']}" if p["organisation"] else "", url=p["url"],
                                           text=text)
            r = claude_json(prompt, PROFILE_SCHEMA)
        except (ApiError, httpx.HTTPError) as e:
            conn.execute("UPDATE partners SET profile_error = ?, profiled_at = ? WHERE id = ?",
                         (str(e)[:300], db.now(), partner_id))
            conn.commit()
            return {"error": str(e)}
        expertise = (r.get("expertise") or "").strip()
        if r.get("project_roles"):
            expertise += f" Typical project roles: {r['project_roles'].strip()}"
        conn.execute(
            """UPDATE partners SET expertise = ?, capabilities = ?, country = COALESCE(country, ?),
                 profiled_at = ?, profile_error = NULL WHERE id = ?""",
            (expertise, json.dumps([c.strip() for c in r.get("capabilities", []) if c.strip()][:8], ensure_ascii=False),
             r.get("country"), db.now(), partner_id))
        conn.commit()
        return {"credits": credits}
    finally:
        conn.close()


def partners_text(conn) -> str:
    """Known partners, one per line, for the idea prompts."""
    lines = []
    for p in conn.execute("SELECT * FROM partners WHERE enabled = 1 ORDER BY partner_type, name"):
        caps = ", ".join(json.loads(p["capabilities"])) if p["capabilities"] else ""
        label = p["name"] + (f" ({p['short_name']})" if p["short_name"] else "")
        bits = [TYPES.get(p["partner_type"], p["partner_type"]), p["country"] or "country unknown"]
        if p["organisation"]:
            bits.insert(1, p["organisation"])
        line = f"- {label} [{', '.join(bits)}]"
        if p["expertise"]:
            line += f": {p['expertise']}"
        if caps:
            line += f" Capabilities: {caps}."
        if p["notes"]:
            line += f" Notes: {p['notes']}"
        lines.append(line)
    return "\n".join(lines) or "(no known partners yet)"


def match_partner(conn, name: str | None) -> int | None:
    """Find a partner id from a name the model wrote: exact full/short name, "Full name (Short)", or else the partner
    whose name is the longest one contained in the text (so "Hospital of LSMU Kauno klinikos" is not taken for LSMU)."""
    if not name:
        return None
    n = name.lower().strip()
    rows = conn.execute("SELECT id, name, short_name FROM partners").fetchall()
    keys = []
    for r in rows:
        keys.append((r["name"].lower(), r["id"]))
        if r["short_name"]:
            keys.append((r["short_name"].lower(), r["id"]))
    exact = {k: i for k, i in keys}
    if n in exact:
        return exact[n]
    m = re.match(r"^(.*?)\s*\(([^()]+)\)\s*$", n)
    if m:
        for part in (m.group(2).strip(), m.group(1).strip()):
            if part in exact:
                return exact[part]
    contained = [(len(k), i) for k, i in keys if len(k) >= 3 and k in n]
    if contained:
        return max(contained)[1]
    inside = [(len(k), i) for k, i in keys if len(n) >= 3 and n in k]
    return min(inside)[1] if inside else None
