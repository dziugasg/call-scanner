"""Scientists: collect the latest publications of tracked scientists from their profile links.

Each profile link is fetched with the cheapest method that works:
  pubmed        NCBI E-utilities API (free)
  openalex      OpenAlex API (free) - also used for ORCID links
  scholar       Google Scholar profile page fetched directly (free); Firecrawl only if Scholar blocks us
  researchgate  Firecrawl (1 credit) - ResearchGate blocks direct requests
  web           any other publication list page: Firecrawl + Claude extraction

Publications are de-duplicated across profiles and scientists by DOI or normalised title, and the free OpenAlex API
fills in DOI, abstract, exact date and citations for entries found on Scholar / ResearchGate.
"""

import html as htmllib
import logging
import re
import xml.etree.ElementTree as ET
from datetime import date
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from . import db
from .clients import ApiError, claude_json, firecrawl_scrape, require_claude
from .store import notify
from .store import title_key as _title_key

log = logging.getLogger(__name__)

PER_PROFILE = 50  # newest publications read per profile and scan
ENRICH_PER_SCAN = 40  # OpenAlex look-ups per scientist scan (free, but polite)
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0 Safari/537.36")
NCBI = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
OPENALEX = "https://api.openalex.org"
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                      "dec"], start=1)}

KIND_LABELS = {
    "pubmed": ("PubMed", "PubMed API · free"),
    "openalex": ("OpenAlex", "OpenAlex API · free"),
    "orcid": ("ORCID", "OpenAlex API by ORCID · free"),
    "scholar": ("Scholar", "Google Scholar · free (Firecrawl only if blocked)"),
    "researchgate": ("RG", "ResearchGate · Firecrawl, 1 credit per scan"),
    "web": ("Web", "Web page · Firecrawl + Claude, 1 credit per scan"),
}


def profile_kind(url: str) -> str:
    host = urlsplit(url).netloc.lower()
    if "pubmed.ncbi.nlm.nih.gov" in host:
        return "pubmed"
    if "scholar.google." in host:
        return "scholar"
    if "researchgate.net" in host:
        return "researchgate"
    if "openalex.org" in host:
        return "openalex"
    if "orcid.org" in host:
        return "orcid"
    return "web"


def normalize_profile_url(url: str) -> str:
    """ResearchGate profile links often carry a page or tab (".../profile/Name/4", ".../profile/Name/research").
    Those pages show no publication list to logged-out visitors, so always use the profile's main page."""
    m = re.match(r"https?://(?:www\.)?researchgate\.net/profile/([^/?#]+)", url.strip(), re.I)
    if m:
        return f"https://www.researchgate.net/profile/{m.group(1)}"
    return url.strip()


# ------------------------------------------------------------------ helpers

def title_key(title: str) -> str:
    """Normalised title for matching ("Alzheimer’s" = "Alzheimer's", "Mixture‐of‐Experts" = "Mixture-of-Experts")."""
    t = re.sub(r"[’‘'`´]", "", title or "")
    return _title_key(re.sub(r"[\u2010-\u2015\u2212]", " ", t))  # unicode hyphens/dashes count as separators


def _clean(text) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(str(text or ""))).strip()


def norm_doi(doi) -> str | None:
    if not doi:
        return None
    d = str(doi).strip().lower()
    d = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", d)
    return d if d.startswith("10.") else None


def _date_from_parts(year, month=None, day=None) -> str | None:
    try:
        y = int(str(year)[:4])
    except (TypeError, ValueError):
        return None
    m = None
    if month:
        ms = str(month).strip().lower()[:3]
        m = MONTHS.get(ms) or (int(ms) if ms.isdigit() and 1 <= int(ms) <= 12 else None)
    if not m:
        return f"{y:04d}"
    try:
        d = int(day) if day else None
    except ValueError:
        d = None
    return f"{y:04d}-{m:02d}-{d:02d}" if d and 1 <= d <= 31 else f"{y:04d}-{m:02d}"


def _parse_loose_date(text) -> str | None:
    """'Dec 2026', '2026-12-03', '2026' -> ISO-ish string."""
    if not text:
        return None
    t = str(text).strip()
    if re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", t):
        return t
    m = re.match(r"([A-Za-z]{3})[a-z]*\.? (\d{4})", t)
    if m:
        return _date_from_parts(m.group(2), m.group(1))
    m = re.search(r"(19|20)\d{2}", t)
    return m.group(0) if m else None


def _get(url: str, **kw) -> httpx.Response:
    kw.setdefault("timeout", 40)
    for attempt in range(3):
        try:
            r = httpx.get(url, follow_redirects=True, **kw)
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                import time

                time.sleep(3 * (attempt + 1))
                continue
            return r
        except httpx.TransportError:
            if attempt == 2:
                raise
    return r


# ------------------------------------------------------------------- PubMed

def fetch_pubmed(url: str) -> tuple[list[dict], int]:
    q = parse_qs(urlsplit(url).query)
    term = (q.get("term") or [""])[0].strip()
    if not term:
        raise ApiError("PubMed link must be a search URL with ?term=… (e.g. pubmed.ncbi.nlm.nih.gov/?term=Smith+J)")
    r = _get(f"{NCBI}/esearch.fcgi", params={"db": "pubmed", "term": term, "retmode": "json", "retmax": PER_PROFILE,
                                             "sort": "pub_date", "tool": "calls-scanner"})
    r.raise_for_status()
    ids = r.json()["esearchresult"].get("idlist", [])
    if not ids:
        return [], 0
    r = _get(f"{NCBI}/efetch.fcgi", params={"db": "pubmed", "id": ",".join(ids), "retmode": "xml",
                                            "tool": "calls-scanner"})
    r.raise_for_status()
    root = ET.fromstring(r.content)
    items = []
    for art in root.iter("PubmedArticle"):
        pmid = art.findtext(".//PMID")
        a = art.find(".//Article")
        if a is None:
            continue
        title = _clean("".join(a.find("ArticleTitle").itertext()) if a.find("ArticleTitle") is not None else "")
        abstract = "\n".join(
            ((t.get("Label") + ": ") if t.get("Label") else "") + _clean("".join(t.itertext()))
            for t in a.findall(".//Abstract/AbstractText")
        )
        ad = a.find("ArticleDate")
        pd = a.find(".//JournalIssue/PubDate")
        pub_date = None
        if ad is not None:
            pub_date = _date_from_parts(ad.findtext("Year"), ad.findtext("Month"), ad.findtext("Day"))
        if pd is not None:
            alt = _date_from_parts(pd.findtext("Year") or (pd.findtext("MedlineDate") or "")[:4],
                                   pd.findtext("Month"), pd.findtext("Day"))
            if alt and (not pub_date or len(alt) > len(pub_date)):
                pub_date = alt
        authors = []
        for au in a.findall(".//AuthorList/Author"):
            name = " ".join(x for x in (au.findtext("ForeName"), au.findtext("LastName")) if x) or au.findtext("CollectiveName")
            if name:
                authors.append(name)
        # only the article's own IDs - PubmedData/ReferenceList also contains DOIs of cited papers
        doi = next((el.text for el in a.findall("ELocationID") if el.get("EIdType") == "doi" and el.text), None)
        if not doi:
            doi = next((el.text for el in art.findall("PubmedData/ArticleIdList/ArticleId")
                        if el.get("IdType") == "doi" and el.text), None)
        types = [t.text for t in a.findall(".//PublicationTypeList/PublicationType") if t.text]
        items.append({
            "title": title.rstrip("."),
            "doi": doi,
            "pub_date": pub_date,
            "venue": _clean(a.findtext(".//Journal/Title")),
            "authors": ", ".join(authors),
            "abstract": abstract or None,
            "pub_type": next((t for t in types if t != "Journal Article"), types[0] if types else None),
            "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
            "external_id": pmid,
        })
    return items, 0


# ----------------------------------------------------------------- OpenAlex

def _abstract_from_index(inv) -> str | None:
    if not inv:
        return None
    pos = []
    for word, idxs in inv.items():
        for i in idxs:
            pos.append((i, word))
    return " ".join(w for _, w in sorted(pos)) or None


def _openalex_item(w: dict) -> dict:
    loc = w.get("primary_location") or {}
    src = loc.get("source") or {}
    return {
        "title": _clean(w.get("display_name") or w.get("title")),
        "doi": w.get("doi"),
        "pub_date": w.get("publication_date") or (str(w["publication_year"]) if w.get("publication_year") else None),
        "venue": src.get("display_name"),
        "authors": ", ".join(a["author"]["display_name"] for a in w.get("authorships", [])[:40] if a.get("author")),
        "abstract": _abstract_from_index(w.get("abstract_inverted_index")),
        "pub_type": w.get("type"),
        "url": w.get("doi") or loc.get("landing_page_url") or w.get("id"),
        "citations": w.get("cited_by_count"),
        "openalex_id": w.get("id"),
        "external_id": (w.get("id") or "").rsplit("/", 1)[-1],
    }


def fetch_openalex(url: str, kind: str) -> tuple[list[dict], int]:
    if kind == "orcid":
        m = re.search(r"(\d{4}-\d{4}-\d{4}-\d{3}[\dX])", url)
        if not m:
            raise ApiError("Could not find an ORCID iD in the link")
        flt = f"author.orcid:https://orcid.org/{m.group(1)}"
    else:
        m = re.search(r"(A\d{6,})", url, re.I)
        if not m:
            raise ApiError("OpenAlex link must point to an author (…openalex.org/A123…)")
        flt = f"author.id:{m.group(1).upper()}"
    r = _get(f"{OPENALEX}/works", params={"filter": flt, "sort": "publication_date:desc", "per-page": PER_PROFILE})
    r.raise_for_status()
    return [_openalex_item(w) for w in r.json().get("results", [])], 0


# ----------------------------------------------------------- Google Scholar

def _scholar_url(url: str) -> str:
    q = parse_qs(urlsplit(url).query)
    user = (q.get("user") or [""])[0]
    if not user:
        raise ApiError("Google Scholar link must be a profile URL with ?user=…")
    return "https://scholar.google.com/citations?" + urlencode(
        {"user": user, "hl": "en", "view_op": "list_works", "sortby": "pubdate", "cstart": 0, "pagesize": PER_PROFILE})


def _parse_scholar(page: str) -> list[dict]:
    items = []
    for row in re.findall(r'<tr class="gsc_a_tr">(.*?)</tr>', page, re.S):
        t = re.search(r'<a href="([^"]*)" class="gsc_a_at">(.*?)</a>', row, re.S)
        if not t:
            continue
        grays = [_clean(re.sub(r"<[^>]+>", "", g)) for g in re.findall(r'<div class="gs_gray">(.*?)</div>', row, re.S)]
        year = re.search(r'class="gsc_a_h gsc_a_hc gs_ibl">(\d{4})<', row)
        cites = re.search(r'class="gsc_a_ac gs_ibl">(\d+)<', row)
        venue = grays[1] if len(grays) > 1 else ""
        venue = re.sub(r",\s*(19|20)\d{2}\s*$", "", venue).strip() or None
        href = htmllib.unescape(t.group(1))
        cid = re.search(r"citation_for_view=([^&]+)", href)
        items.append({
            "title": _clean(re.sub(r"<[^>]+>", "", t.group(2))),
            "pub_date": year.group(1) if year else None,
            "venue": venue,
            "authors": grays[0] if grays else None,
            "citations": int(cites.group(1)) if cites else None,
            "url": "https://scholar.google.com" + href if href.startswith("/") else href,
            "external_id": cid.group(1) if cid else None,
        })
    return items


def fetch_scholar(url: str) -> tuple[list[dict], int]:
    target = _scholar_url(url)
    blocked = None
    try:
        r = _get(target, headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"})
        if r.status_code == 200 and 'class="gsc_a_tr"' in r.text:
            return _parse_scholar(r.text), 0
        if r.status_code == 200 and "gsc_a_b" in r.text:  # valid profile without publications
            return [], 0
        blocked = f"HTTP {r.status_code}"
    except httpx.HTTPError as e:
        blocked = str(e)
    log.info("Google Scholar blocked direct fetch (%s) - falling back to Firecrawl", blocked)
    data = firecrawl_scrape(target, formats=("rawHtml",), only_main_content=False)
    items = _parse_scholar(data.get("rawHtml") or "")
    if not items:
        raise ApiError(f"Google Scholar page could not be read (direct fetch: {blocked})")
    return items, int((data.get("metadata") or {}).get("creditsUsed") or 1)


# ------------------------------------------------------------- ResearchGate

RG_PUB = re.compile(r"^\[(?P<title>[^\n]+?)\]\((?P<url>https://www\.researchgate\.net/publication/(?P<id>\d+)_[^)\s]*)\)\s*$",
                    re.M)
RG_TYPES = ("Article", "Conference Paper", "Chapter", "Preprint", "Book", "Thesis", "Presentation", "Data",
            "Research Proposal", "Technical Report", "Poster", "Patent", "Working Paper", "Experiment Findings",
            "Method", "Code", "Dataset", "Cover Page", "Book Review", "Literature Review", "Other")


def _parse_researchgate(md: str) -> list[dict]:
    items, seen = [], set()
    matches = list(RG_PUB.finditer(md))
    for i, m in enumerate(matches):
        block = md[m.end(): matches[i + 1].start() if i + 1 < len(matches) else len(md)]
        lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
        if not lines or not lines[0].startswith(RG_TYPES) or m.group("id") in seen:
            continue  # a link to the same publication (e.g. "View"), not a list entry
        seen.add(m.group("id"))
        date_m = re.search(r"^- ([A-Z][a-z]{2} \d{4})\s*$", block, re.M)
        authors = re.findall(r"\\\n([^\]\n]+)\]\(https://www\.researchgate\.net/(?:profile|scientific-contributions)/", block)
        venue = None
        if date_m:
            after = block[date_m.end():].split("\n")
            for ln in after:
                ln = ln.strip()
                if not ln:
                    continue
                if not ln.startswith(("-", "[", "!")) and len(ln) < 160:
                    venue = ln
                break
        abstract = None
        for para in re.split(r"\n\s*\n", block):
            p = para.strip()
            if len(p) > 120 and not p.startswith(("-", "[", "!")):
                abstract = _clean(p)
                break
        items.append({
            "title": _clean(m.group("title").replace("\\[", "[").replace("\\]", "]")),
            "pub_date": _parse_loose_date(date_m.group(1)) if date_m else None,
            "venue": venue,
            "authors": ", ".join(_clean(a) for a in authors) or None,
            "abstract": abstract,  # RG shows the first ~400 characters only
            "pub_type": lines[0],
            "url": m.group("url"),
            "external_id": m.group("id"),
        })
    return items


# ------------------------------------------------------- generic web (Claude)

PUBLIST_SCHEMA = {
    "type": "object",
    "properties": {
        "publications": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "url": {"type": ["string", "null"]},
                    "date": {"type": ["string", "null"], "description": "YYYY-MM-DD, YYYY-MM or YYYY"},
                    "venue": {"type": ["string", "null"]},
                    "authors": {"type": ["string", "null"]},
                    "doi": {"type": ["string", "null"]},
                    "type": {"type": ["string", "null"]},
                },
                "required": ["title"],
            },
        }
    },
    "required": ["publications"],
}

PUBLIST_PROMPT = """Below is a web page (as markdown) listing scientific publications of one researcher.
Extract every publication listed on the page (newest first if the page is ordered by date). Use the publication's own
link when one is shown (DOI or publisher page preferred). Keep titles and author names exactly as written.

PAGE URL: {url}

{markdown}
"""


def fetch_web(url: str) -> tuple[list[dict], int]:
    url = normalize_profile_url(url)
    if profile_kind(url) != "researchgate":
        require_claude()
    data = firecrawl_scrape(url, formats=("markdown",))
    md = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", data.get("markdown") or "")
    credits = int((data.get("metadata") or {}).get("creditsUsed") or 1)
    if profile_kind(url) == "researchgate":
        items = _parse_researchgate(data.get("markdown") or "")
        if items:
            return items, credits
        log.warning("ResearchGate layout not recognised - falling back to Claude extraction")
    result = claude_json(PUBLIST_PROMPT.format(url=url, markdown=md[:120000]), PUBLIST_SCHEMA)
    items = [{
        "title": _clean(p.get("title")),
        "url": p.get("url"),
        "pub_date": _parse_loose_date(p.get("date")),
        "venue": p.get("venue"),
        "authors": p.get("authors"),
        "doi": p.get("doi"),
        "pub_type": p.get("type"),
    } for p in result.get("publications", []) if p.get("title")]
    if not items:
        raise ApiError("No publications could be extracted from the page")
    return items, credits


def fetch_profile(url: str, kind: str) -> tuple[list[dict], int]:
    """Returns (items newest first, Firecrawl credits used)."""
    if kind == "pubmed":
        return fetch_pubmed(url)
    if kind in ("openalex", "orcid"):
        return fetch_openalex(url, kind)
    if kind == "scholar":
        return fetch_scholar(url)
    return fetch_web(url)  # researchgate + any other page


# -------------------------------------------------------------------- store

def _better_date(old, new) -> bool:
    """Prefer the more precise date; between equally precise ones keep the old value."""
    return bool(new) and (not old or (len(str(new)) > len(str(old)) and str(new)[:4] == str(old)[:4]))


def find_publication(conn, item: dict):
    doi = norm_doi(item.get("doi"))
    if doi:
        row = conn.execute("SELECT * FROM publications WHERE doi = ?", (doi,)).fetchone()
        if row:
            return row
    key = title_key(item["title"])
    if len(key) < 12:
        return None
    rows = conn.execute("SELECT * FROM publications WHERE title_key = ?", (key,)).fetchall()
    for row in rows:
        # same title but two different DOIs = two different works (e.g. conference paper and journal version)
        if not (doi and row["doi"] and row["doi"] != doi):
            return row
    return None


def upsert_fields(conn, row, item: dict) -> None:
    """Merge what `item` knows into the stored publication `row` (never overwrites better data)."""
    upd = {}
    doi = norm_doi(item.get("doi"))
    if doi and not row["doi"]:
        upd["doi"] = doi
        upd["url"] = f"https://doi.org/{doi}"
    if _better_date(row["pub_date"], item.get("pub_date")):
        upd["pub_date"] = item["pub_date"]
    for f in ("venue", "pub_type", "openalex_id"):
        if item.get(f) and not row[f]:
            upd[f] = item[f]
    # full author lists and abstracts beat truncated ones (Scholar abbreviates, RG cuts abstracts short)
    for f in ("authors", "abstract"):
        if item.get(f) and len(item[f]) > len(row[f] or "") + 5:
            upd[f] = item[f]
    if item.get("citations") is not None and (row["citations"] or 0) < item["citations"]:
        upd["citations"] = item["citations"]
    if not row["url"] and item.get("url"):
        upd["url"] = item["url"]
    if upd:
        conn.execute(f"UPDATE publications SET {', '.join(f'{k} = ?' for k in upd)} WHERE id = ?", [*upd.values(), row["id"]])


def _move_links(conn, from_id: int, to_id: int) -> None:
    """Hand a duplicate's links to the paper it is merged into, remembering its ids: the site will list it again."""
    conn.execute("UPDATE publication_aliases SET publication_id = ? WHERE publication_id = ?", (to_id, from_id))
    conn.execute(
        """INSERT OR REPLACE INTO publication_aliases (kind, external_id, publication_id)
           SELECT kind, external_id, ? FROM publication_links WHERE publication_id = ? AND external_id IS NOT NULL""",
        (to_id, from_id))
    conn.execute("UPDATE OR IGNORE publication_links SET publication_id = ? WHERE publication_id = ?", (to_id, from_id))


def upsert_publication(conn, scientist_id: int, profile_id: int | None, kind: str, item: dict, *, seen: int):
    """Returns (publication_id, created)."""
    ts = db.now()
    doi = norm_doi(item.get("doi"))
    row = find_publication(conn, item)
    if row is None and item.get("external_id"):
        # Known entry whose paper was merged into another record with a different title (e.g. listed twice).
        row = conn.execute(
            """SELECT p.* FROM publications p WHERE p.id IN (
                 SELECT publication_id FROM publication_links WHERE kind = ? AND external_id = ?
                 UNION SELECT publication_id FROM publication_aliases WHERE kind = ? AND external_id = ?) LIMIT 1""",
            (kind, item["external_id"]) * 2).fetchone()
    created = False
    if row is None:
        url = f"https://doi.org/{doi}" if doi else item.get("url")
        pid = conn.execute(
            """INSERT INTO publications (title, title_key, doi, pub_date, venue, authors, abstract, pub_type, url,
                 citations, openalex_id, first_seen_at, seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (item["title"], title_key(item["title"]), doi, item.get("pub_date"), item.get("venue"), item.get("authors"),
             item.get("abstract"), item.get("pub_type"), url, item.get("citations"), item.get("openalex_id"), ts, seen),
        ).lastrowid
        created = True
    else:
        pid = row["id"]
        upsert_fields(conn, row, item)
    conn.execute(
        """INSERT OR IGNORE INTO publication_links (publication_id, scientist_id, profile_id, kind, url, external_id,
             first_seen_at) VALUES (?,?,?,?,?,?,?)""",
        (pid, scientist_id, profile_id, kind, item.get("url"), item.get("external_id"), ts),
    )
    return pid, created


def enrich_openalex(conn, pub_ids: list[int]) -> int:
    """Fill DOI / abstract / exact date / venue / citations from OpenAlex (free) by exact title match."""
    conn.commit()
    done = 0
    for pid in pub_ids[:ENRICH_PER_SCAN]:
        p = conn.execute("SELECT * FROM publications WHERE id = ?", (pid,)).fetchone()
        if not p or p["enriched_at"]:
            continue
        try:
            if p["doi"]:
                r = _get(f"{OPENALEX}/works/doi:{p['doi']}")
                works = [r.json()] if r.status_code == 200 else []
            else:
                title = re.sub(r"[,:;|()\[\]]", " ", p["title"])[:250]
                r = _get(f"{OPENALEX}/works", params={"filter": f"title.search:{title}", "per-page": 5})
                works = r.json().get("results", []) if r.status_code == 200 else []
        except (httpx.HTTPError, ValueError) as e:
            log.warning("OpenAlex lookup failed for publication %s: %s", pid, e)
            continue
        match = next((w for w in works if title_key(w.get("display_name") or "") == p["title_key"]), None)
        upd = {"enriched_at": db.now()}
        if match:
            it = _openalex_item(match)
            doi = norm_doi(it["doi"])
            if doi and not p["doi"]:
                other = conn.execute("SELECT id FROM publications WHERE doi = ? AND id != ?", (doi, pid)).fetchone()
                if other:  # the same work already exists under its DOI -> merge into it
                    _move_links(conn, pid, other["id"])
                    conn.execute("DELETE FROM publications WHERE id = ?", (pid,))
                    conn.commit()
                    done += 1
                    continue
                upd["doi"] = doi
                if not p["url"] or "scholar.google" in p["url"] or "researchgate" in p["url"]:
                    upd["url"] = f"https://doi.org/{doi}"
            if _better_date(p["pub_date"], it["pub_date"]):
                upd["pub_date"] = it["pub_date"]
            if it["abstract"] and len(it["abstract"]) > len(p["abstract"] or "") + 20:
                upd["abstract"] = it["abstract"]
            if it["authors"] and len(it["authors"]) > len(p["authors"] or ""):
                upd["authors"] = it["authors"]
            for f in ("venue", "openalex_id"):
                if it[f] and not p[f]:
                    upd[f] = it[f]
            if it["citations"] is not None and (p["citations"] or 0) < it["citations"]:
                upd["citations"] = it["citations"]
            done += 1
        conn.execute(f"UPDATE publications SET {', '.join(f'{k} = ?' for k in upd)} WHERE id = ?", [*upd.values(), pid])
        conn.commit()  # never keep the write lock across the next network request
    return done


# ------------------------------------------------------------- AI tagging

FIELDS = [
    "AI & Machine Learning",
    "Computer Vision & Imaging",
    "Medical & Health Informatics",
    "Neuroscience & Brain–Computer Interfaces",
    "Speech, Audio & Language",
    "IoT, Sensors & Embedded Systems",
    "Robotics & Autonomous Systems",
    "Cybersecurity & Privacy",
    "Energy & Power Systems",
    "Environment, Forestry & Agriculture",
    "Software & Data Engineering",
    "Education & Human–Computer Interaction",
    "Supply Chains, Operations & Economics",
    "Networks & Telecommunications",
    "Other",
]

TAG_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "field": {"type": "string", "enum": FIELDS},
                    "topics": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "field", "topics"],
            },
        }
    },
    "required": ["items"],
}

TAG_PROMPT = """Classify each scientific publication below.

- field: the ONE broad research field it mainly contributes to, chosen from the allowed list. Judge by the application
  domain when the paper applies a method to a domain (e.g. deep learning for Alzheimer's detection -> Medical & Health
  Informatics; a new generic optimisation algorithm -> AI & Machine Learning).
- topics: 2-3 short, specific topic tags in English (1-3 words each, Title Case, acronyms as usual: "EEG", "LiDAR"),
  naming the application and/or the key method, e.g. "Alzheimer's Disease", "Federated Learning", "Wildfire Detection".
  Reuse tags from this list of tags already in use when they fit, so that the same topic gets the same tag:
  {existing}

PUBLICATIONS:
{items}
"""

TAG_BATCH = 25


def tag_publications(conn, limit: int | None = None) -> int:
    """Assign field + topic tags to publications that have none yet. Returns how many were tagged."""
    import json

    conn.commit()
    rows = conn.execute(
        "SELECT id, title, venue, abstract FROM publications WHERE tagged_at IS NULL ORDER BY pub_date DESC"
        + (f" LIMIT {int(limit)}" if limit else "")).fetchall()
    done = 0
    for i in range(0, len(rows), TAG_BATCH):
        batch = rows[i:i + TAG_BATCH]
        counts: dict[str, int] = {}
        for (t,) in conn.execute("SELECT topics FROM publications WHERE topics IS NOT NULL"):
            for tag in json.loads(t):
                counts[tag] = counts.get(tag, 0) + 1
        existing = ", ".join(sorted(counts, key=lambda k: -counts[k])[:150]) or "(none yet)"
        text = "\n\n".join(
            f"[id={r['id']}] {r['title']}\nVenue: {r['venue'] or '-'}\n{(r['abstract'] or '')[:700]}" for r in batch)
        try:
            result = claude_json(TAG_PROMPT.format(existing=existing, items=text), TAG_SCHEMA, effort="low")
        except ApiError as e:
            log.warning("Tagging failed: %s", e)
            break
        ids = {r["id"] for r in batch}
        for it in result.get("items", []):
            if it.get("id") not in ids:
                continue
            topics = [re.sub(r"\s+", " ", t).strip()[:40] for t in it.get("topics", []) if t and t.strip()][:3]
            conn.execute("UPDATE publications SET field = ?, topics = ?, tagged_at = ? WHERE id = ?",
                         (it.get("field") if it.get("field") in FIELDS else "Other", json.dumps(topics, ensure_ascii=False),
                          db.now(), it["id"]))
            done += 1
        conn.commit()
    return done


def _recent(pub_date) -> bool:
    try:
        return int(str(pub_date)[:4]) >= date.today().year - 1
    except (TypeError, ValueError):
        return True


def _just_published(pub_date, days: int = 45) -> bool:
    """Exact (month or day) date within the last `days` days - used to flag NEW items on a link's first scan."""
    v = str(pub_date or "")
    if len(v) < 7:
        return False
    try:
        d = date.fromisoformat(v[:10] if len(v) >= 10 else v + "-28")
    except ValueError:
        return False
    return (date.today() - d).days <= days


def _ascii(text: str) -> str:
    import unicodedata

    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()


def link_coauthors(conn) -> int:
    """Credit tracked scientists who appear in a publication's author list even if it was found on someone else's
    profile (e.g. an unclaimed ResearchGate authorship). Matches surname + first initial."""
    added = 0
    for sci in conn.execute("SELECT id, name FROM scientists").fetchall():
        parts = _ascii(sci["name"]).split()
        if len(parts) < 2:
            continue
        first, last = parts[0], parts[-1]
        pattern = re.compile(rf"\b{re.escape(first[0])}[a-z]*\.?\s+(?:[a-z]\.?\s+)?{re.escape(last)}\b"
                             rf"|\b{re.escape(last)},?\s+{re.escape(first[0])}\b")
        rows = conn.execute(
            """SELECT p.id, p.authors FROM publications p WHERE p.authors LIKE ? AND NOT EXISTS
                 (SELECT 1 FROM publication_links l WHERE l.publication_id = p.id AND l.scientist_id = ?)""",
            (f"%{last[:3]}%", sci["id"])).fetchall()
        for r in rows:
            if pattern.search(_ascii(r["authors"])):
                conn.execute(
                    """INSERT INTO publication_links (publication_id, scientist_id, profile_id, kind, first_seen_at)
                       VALUES (?, ?, NULL, 'coauthor', ?)""", (r["id"], sci["id"], db.now()))
                added += 1
    return added


def dedupe(conn) -> int:
    """Merge publications that share a normalised title (and have no conflicting DOIs)."""
    merged = 0
    for (key,) in conn.execute(
            "SELECT title_key FROM publications WHERE length(title_key) >= 12 GROUP BY title_key HAVING COUNT(*) > 1").fetchall():
        rows = conn.execute("SELECT * FROM publications WHERE title_key = ? ORDER BY doi IS NULL, id", (key,)).fetchall()
        keep = rows[0]
        for other in rows[1:]:
            if keep["doi"] and other["doi"] and keep["doi"] != other["doi"]:
                continue
            item = {k: other[k] for k in other.keys()}
            upsert_fields(conn, keep, item)
            _move_links(conn, other["id"], keep["id"])
            conn.execute("UPDATE publications SET saved = MAX(saved, ?), seen = MIN(seen, ?) WHERE id = ?",
                         (other["saved"], other["seen"], keep["id"]))
            conn.execute("UPDATE notifications SET publication_id = ? WHERE publication_id = ?", (keep["id"], other["id"]))
            conn.execute("DELETE FROM publications WHERE id = ?", (other["id"],))
            keep = conn.execute("SELECT * FROM publications WHERE id = ?", (keep["id"],)).fetchone()
            merged += 1
    return merged


def scan_scientist(scientist_id: int, trigger: str = "manual") -> dict:
    """Fetch all enabled profiles of one scientist. Returns stats."""
    stats = {"found": 0, "new": 0, "credits": 0, "errors": 0}
    conn = db.connect()
    try:
        sci = conn.execute("SELECT * FROM scientists WHERE id = ?", (scientist_id,)).fetchone()
        if not sci:
            return stats
        conn.execute("UPDATE scientists SET status = 'running', last_scan_at = ? WHERE id = ?", (db.now(), scientist_id))
        conn.commit()
        profiles = conn.execute("SELECT * FROM scientist_profiles WHERE scientist_id = ? AND enabled = 1 ORDER BY id",
                                (scientist_id,)).fetchall()
        new_ids, touched = [], []
        errors = []
        for prof in profiles:
            started = db.now()
            first_scan = prof["last_success_at"] is None
            run_id = conn.execute(
                "INSERT INTO scan_runs (profile_id, trigger, started_at, status) VALUES (?,?,?,'running')",
                (prof["id"], trigger, started),
            ).lastrowid
            conn.execute("UPDATE scientist_profiles SET status = 'running', last_scan_at = ? WHERE id = ?",
                         (started, prof["id"]))
            conn.commit()
            try:
                items, credits = fetch_profile(prof["url"], prof["kind"])
                n_new = 0
                for it in items:
                    if not it.get("title"):
                        continue
                    # the first scan of a link sets the baseline: only items published in the last weeks count as new
                    seen = 1 if first_scan and not _just_published(it.get("pub_date")) else 0
                    pid, created = upsert_publication(conn, scientist_id, prof["id"], prof["kind"], it, seen=seen)
                    touched.append(pid)
                    if created:
                        n_new += 1
                        if not first_scan and _recent(it.get("pub_date")):
                            new_ids.append(pid)
                conn.execute(
                    """UPDATE scientist_profiles SET status = 'ok', last_success_at = ?, last_error = NULL, last_found = ?
                       WHERE id = ?""", (db.now(), len(items), prof["id"]))
                conn.execute(
                    """UPDATE scan_runs SET status = 'ok', finished_at = ?, found = ?, new_count = ?, credits = ?
                       WHERE id = ?""", (db.now(), len(items), n_new, credits, run_id))
                conn.commit()
                stats["found"] += len(items)
                stats["new"] += n_new
                stats["credits"] += credits
            except Exception as e:  # noqa: BLE001 - one broken link must not stop the others
                conn.rollback()
                log.exception("Profile %s (%s) failed", prof["id"], prof["url"])
                msg = str(e)[:500]
                errors.append(msg)
                conn.execute("UPDATE scientist_profiles SET status = 'error', last_error = ? WHERE id = ?",
                             (msg, prof["id"]))
                conn.execute("UPDATE scan_runs SET status = 'error', finished_at = ?, error = ? WHERE id = ?",
                             (db.now(), msg, run_id))
                if prof["status"] != "error":
                    notify(conn, "scan_error", f"{sci['name']}: could not read {prof['url'][:80]} - {msg[:150]}")
                    conn.execute("UPDATE notifications SET scientist_id = ? WHERE id = last_insert_rowid()",
                                 (scientist_id,))
                conn.commit()
                stats["errors"] += 1

        # fill DOI / abstract / exact dates for entries that came without them (Scholar, ResearchGate)
        todo = [r["id"] for r in conn.execute(
            f"""SELECT id FROM publications WHERE enriched_at IS NULL AND id IN ({','.join('?' * len(set(touched)))})
                AND (doi IS NULL OR abstract IS NULL OR length(COALESCE(pub_date, '')) < 10)
                ORDER BY pub_date DESC""", list(set(touched)))] if touched else []
        enrich_openalex(conn, todo)
        dedupe(conn)
        link_coauthors(conn)
        conn.commit()  # tagging waits for Claude: release the write lock first
        tag_publications(conn)

        # Some "new" entries turned out to be known papers above and were merged into them: those are not news.
        # Papers that still have no date are usually old ones that a site listed without details.
        new = [r for r in conn.execute(
            f"SELECT id, title, pub_date FROM publications WHERE id IN ({','.join('?' * len(new_ids))})", new_ids)
            if r["pub_date"] and _recent(r["pub_date"])] if new_ids else []
        if new:
            text = (f"New publication by {sci['name']}: {new[0]['title'][:140]}" if len(new) == 1
                    else f"{len(new)} new publications by {sci['name']}")
            conn.execute(
                """INSERT INTO notifications (created_at, kind, scientist_id, publication_id, message)
                   VALUES (?, 'new_publication', ?, ?, ?)""",
                (db.now(), scientist_id, new[0]["id"] if len(new) == 1 else None, text))
        ok = len(errors) < len(profiles) or not profiles
        conn.execute(
            "UPDATE scientists SET status = ?, last_success_at = COALESCE(?, last_success_at), last_error = ? WHERE id = ?",
            ("ok" if ok and not errors else "error", db.now() if ok else None,
             "; ".join(errors)[:500] if errors else None, scientist_id))
        conn.commit()
        log.info("Scientist %s: %s", sci["name"], stats)
        return stats
    finally:
        conn.close()
