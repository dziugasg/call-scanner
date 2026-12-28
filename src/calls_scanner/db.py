"""SQLite storage: schema, connection helper and small utilities."""

import json
import sqlite3
from array import array
from contextlib import contextmanager
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  url TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL DEFAULT 'web',            -- web | eu_portal
  enabled INTEGER NOT NULL DEFAULT 1,
  scan_interval_hours INTEGER NOT NULL DEFAULT 96,
  max_pages INTEGER NOT NULL DEFAULT 1,        -- listing pages to follow (web sources)
  created_at TEXT NOT NULL,
  last_scan_at TEXT,
  last_success_at TEXT,
  status TEXT NOT NULL DEFAULT 'never',        -- never | queued | running | ok | error
  last_error TEXT,
  last_found INTEGER
);

CREATE TABLE IF NOT EXISTS calls (
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  url TEXT NOT NULL,
  canonical_url TEXT NOT NULL,
  title_key TEXT NOT NULL,
  external_id TEXT,
  title TEXT NOT NULL,
  programme TEXT,
  summary TEXT,
  description TEXT,
  opening_date TEXT,
  deadline TEXT,
  deadline_note TEXT,
  deadline_is_estimate INTEGER NOT NULL DEFAULT 0,
  status TEXT,                                 -- open | forthcoming | closed | unknown
  budget_text TEXT,
  budget_eur REAL,
  funding_per_project TEXT,
  eligibility TEXT,
  documents TEXT,                              -- JSON [{title, url}]
  keywords TEXT,
  embedding BLOB,
  similarity REAL,
  relevance_score INTEGER,
  relevance_reason TEXT,
  relevance_version INTEGER,
  listing_hash TEXT,
  detail_hash TEXT,
  detail_fetched_at TEXT,
  detail_error TEXT,
  needs_detail INTEGER NOT NULL DEFAULT 0,
  extra TEXT,                                  -- JSON, source-specific data
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  updated_at TEXT,                             -- last material change
  saved INTEGER NOT NULL DEFAULT 0,
  dismissed INTEGER NOT NULL DEFAULT 0,
  seen INTEGER NOT NULL DEFAULT 0,
  removed_from_source INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_calls_source ON calls(source_id);
CREATE INDEX IF NOT EXISTS ix_calls_deadline ON calls(deadline);
CREATE INDEX IF NOT EXISTS ix_calls_ext ON calls(source_id, external_id);
CREATE INDEX IF NOT EXISTS ix_calls_title_key ON calls(title_key);

-- Every place a call is listed. One call can be listed on several sources (de-duplication).
CREATE TABLE IF NOT EXISTS call_sources (
  id INTEGER PRIMARY KEY,
  call_id INTEGER NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
  source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  url TEXT NOT NULL,
  canonical_url TEXT NOT NULL UNIQUE,
  first_seen_at TEXT NOT NULL,
  match_reason TEXT                            -- primary | url | title | semantic
);
CREATE INDEX IF NOT EXISTS ix_cs_call ON call_sources(call_id);
CREATE INDEX IF NOT EXISTS ix_cs_source ON call_sources(source_id);

CREATE TABLE IF NOT EXISTS list_breaks (       -- the user's separators in the manual order of the calls list
  id INTEGER PRIMARY KEY,
  label TEXT NOT NULL DEFAULT '',
  manual_rank INTEGER NOT NULL                 -- same number line as calls.manual_rank
);

CREATE TABLE IF NOT EXISTS call_redirects (    -- old ids of calls that were merged into another one
  old_id INTEGER PRIMARY KEY,
  call_id INTEGER NOT NULL REFERENCES calls(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS call_changes (
  id INTEGER PRIMARY KEY,
  call_id INTEGER NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
  changed_at TEXT NOT NULL,
  field TEXT NOT NULL,
  old_value TEXT,
  new_value TEXT
);
CREATE INDEX IF NOT EXISTS ix_changes_call ON call_changes(call_id);

CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  kind TEXT NOT NULL,                          -- new_relevant | change | scan_error | new_publication
  call_id INTEGER REFERENCES calls(id) ON DELETE CASCADE,
  source_id INTEGER REFERENCES sources(id) ON DELETE CASCADE,
  message TEXT NOT NULL,
  read INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS scan_runs (
  id INTEGER PRIMARY KEY,
  source_id INTEGER REFERENCES sources(id) ON DELETE CASCADE,
  trigger TEXT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT,
  found INTEGER,
  new_count INTEGER,
  changed_count INTEGER,
  credits INTEGER,
  error TEXT
);

CREATE TABLE IF NOT EXISTS preferences (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  keywords TEXT NOT NULL DEFAULT '',
  research_areas TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  min_relevance INTEGER NOT NULL DEFAULT 50,
  version INTEGER NOT NULL DEFAULT 0,
  embedding BLOB,
  updated_at TEXT
);

-- Scientists: people whose latest publications are tracked from one or more profile links.
CREATE TABLE IF NOT EXISTS scientists (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  affiliation TEXT,
  enabled INTEGER NOT NULL DEFAULT 1,
  scan_interval_hours INTEGER NOT NULL DEFAULT 96,
  created_at TEXT NOT NULL,
  last_scan_at TEXT,
  last_success_at TEXT,
  status TEXT NOT NULL DEFAULT 'never',        -- never | queued | running | ok | error
  last_error TEXT
);

CREATE TABLE IF NOT EXISTS scientist_profiles (
  id INTEGER PRIMARY KEY,
  scientist_id INTEGER NOT NULL REFERENCES scientists(id) ON DELETE CASCADE,
  url TEXT NOT NULL,
  kind TEXT NOT NULL,                          -- pubmed | scholar | researchgate | openalex | orcid | web
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  last_scan_at TEXT,
  last_success_at TEXT,
  status TEXT NOT NULL DEFAULT 'never',
  last_error TEXT,
  last_found INTEGER,
  UNIQUE (scientist_id, url)
);

CREATE TABLE IF NOT EXISTS publications (
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  title_key TEXT NOT NULL,
  doi TEXT,
  pub_date TEXT,                               -- YYYY, YYYY-MM or YYYY-MM-DD (as precise as known)
  venue TEXT,
  authors TEXT,
  abstract TEXT,
  pub_type TEXT,
  url TEXT,                                    -- best link (DOI > PubMed > other)
  citations INTEGER,
  openalex_id TEXT,
  enriched_at TEXT,
  first_seen_at TEXT NOT NULL,
  updated_at TEXT,
  seen INTEGER NOT NULL DEFAULT 0,
  saved INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_pub_title ON publications(title_key);
CREATE INDEX IF NOT EXISTS ix_pub_doi ON publications(doi);
CREATE INDEX IF NOT EXISTS ix_pub_date ON publications(pub_date);

-- Where each publication was found (one row per profile), which also says which tracked scientists authored it.
CREATE TABLE IF NOT EXISTS publication_links (
  id INTEGER PRIMARY KEY,
  publication_id INTEGER NOT NULL REFERENCES publications(id) ON DELETE CASCADE,
  scientist_id INTEGER NOT NULL REFERENCES scientists(id) ON DELETE CASCADE,
  profile_id INTEGER REFERENCES scientist_profiles(id) ON DELETE CASCADE,
  kind TEXT,
  url TEXT,
  external_id TEXT,
  first_seen_at TEXT NOT NULL,
  UNIQUE (publication_id, profile_id)
);
CREATE INDEX IF NOT EXISTS ix_publinks_sci ON publication_links(scientist_id);

CREATE TABLE IF NOT EXISTS publication_aliases (  -- ids of duplicate entries that were merged into another paper
  kind TEXT NOT NULL,
  external_id TEXT NOT NULL,
  publication_id INTEGER NOT NULL REFERENCES publications(id) ON DELETE CASCADE,
  PRIMARY KEY (kind, external_id)
);

-- Project ideas: AI-drafted grant ideas linking an open call to the tracked scientists' publications.
CREATE TABLE IF NOT EXISTS project_ideas (
  id INTEGER PRIMARY KEY,
  call_id INTEGER NOT NULL UNIQUE REFERENCES calls(id) ON DELETE CASCADE,
  fit_score INTEGER,
  fit_reason TEXT,
  title TEXT,
  acronym TEXT,
  summary TEXT,
  objectives TEXT,                             -- JSON list
  work_packages TEXT,                          -- JSON list
  impact TEXT,
  call_alignment TEXT,
  team TEXT,                                   -- JSON [{scientist_id, name, role}]
  publication_ids TEXT,                        -- JSON list of supporting publications
  gaps TEXT,                                   -- missing expertise / partners / eligibility notes
  match_score REAL,                            -- semantic match between call and publications
  created_at TEXT NOT NULL,
  updated_at TEXT,
  seen INTEGER NOT NULL DEFAULT 0,
  saved INTEGER NOT NULL DEFAULT 0,
  dismissed INTEGER NOT NULL DEFAULT 0
);

-- Calls already screened for ideas (so the same weak matches are not re-assessed every run).
CREATE TABLE IF NOT EXISTS idea_screens (
  call_id INTEGER PRIMARY KEY REFERENCES calls(id) ON DELETE CASCADE,
  match_score REAL,
  screen_score INTEGER,
  screen_reason TEXT,
  screened_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- Known partners for building consortia; their AI-made expertise profiles inform project ideas.
CREATE TABLE IF NOT EXISTS partners (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,                          -- full name
  short_name TEXT,
  partner_type TEXT NOT NULL,                  -- university | hospital | company | scientist
  country TEXT,
  url TEXT,
  organisation TEXT,                           -- for individual scientists: their institution
  expertise TEXT,                              -- AI summary from the website (editable)
  capabilities TEXT,                           -- JSON list of short capability tags
  notes TEXT,                                  -- your own notes (used in evaluation too)
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  profiled_at TEXT,
  profile_error TEXT
);
"""

DEFAULT_SOURCES = [
    ("Lietuvos mokslo taryba (LMT)", "https://lmt.lrv.lt/lt/kvietimai/", "web", 1),
    ("Inovacijų agentūra", "https://www.inovacijuagentura.lt/finansavimas/", "web", 1),
    ("ERDERA", "https://erdera.org/funding", "web", 1),
    ("Eureka Network", "https://www.eurekanetwork.org/programmes-and-calls/", "web", 2),
    (
        "EU Funding & Tenders Portal",
        "https://ec.europa.eu/info/funding-tenders/opportunities/portal/screen/opportunities/calls-for-proposals",
        "eu_portal",
        1,
    ),
    # Filtered to published + planned, competitive / continuous selection (the unfiltered list has ~2,300 calls,
    # mostly closed or pre-assigned to municipalities).
    (
        "ES investicijos",
        "https://esinvesticijos.lt/kvietimai?status%5B%5D=45&status%5B%5D=44"
        "&project_selection_methods%5B%5D=36&project_selection_methods%5B%5D=194",
        "web",
        3,
    ),
]


DEFAULT_SCIENTISTS = [
    ("Rytis Maskeliūnas", "Kaunas University of Technology", [
        "https://www.researchgate.net/profile/Rytis-Maskeliunas",
        "https://scholar.google.com/citations?user=mW0KGGQAAAAJ&hl=en",
        "https://pubmed.ncbi.nlm.nih.gov/?term=Maskeli%C5%ABnas+R&cauthor_id=40977343",
    ]),
    ("Robertas Damaševičius", "Kaunas University of Technology", [
        "https://www.researchgate.net/profile/Robertas-Damasevicius-3",
        "https://scholar.google.com/citations?user=N9ZrcVIAAAAJ&hl=en",
        "https://pubmed.ncbi.nlm.nih.gov/?term=Dama%C5%A1evi%C4%8Dius+R",
    ]),
    ("Egidijus Kazanavičius", "Kaunas University of Technology", [
        "https://www.researchgate.net/profile/Egidijus-Kazanavicius",
    ]),
]

# Columns added after the first release (CREATE TABLE IF NOT EXISTS does not add them to existing databases).
MIGRATIONS = [
    ("calls", "description_html", "TEXT"),  # the source's own formatting, only for display (richtext.py)
    ("calls", "eligibility_html", "TEXT"),
    ("calls", "application", "TEXT"),       # JSON: who can apply, partners, duration, criteria (application.py)
    ("calls", "application_at", "TEXT"),
    ("calls", "application_hash", "TEXT"),  # fingerprint of the text it was read from; NULL = read (again)
    ("calls", "color", "TEXT"),  # line colour the user picked in the calls list; NULL = none
    ("calls", "manual_rank", "INTEGER"),  # position in the user's own drag-and-drop order; NULL = not placed yet
    ("calls", "terms", "TEXT"),        # JSON: budget per project, SME funding rate, MSI required (terms.py)
    ("calls", "terms_hash", "TEXT"),   # fingerprint of the text the terms were read from
    ("notifications", "scientist_id", "INTEGER REFERENCES scientists(id) ON DELETE CASCADE"),
    ("notifications", "publication_id", "INTEGER REFERENCES publications(id) ON DELETE CASCADE"),
    ("scan_runs", "profile_id", "INTEGER REFERENCES scientist_profiles(id) ON DELETE CASCADE"),
    ("publications", "field", "TEXT"),       # broad research field (AI-assigned, fixed list)
    ("publications", "topics", "TEXT"),      # JSON list of 2-3 specific topic tags
    ("publications", "tagged_at", "TEXT"),
    ("publications", "embedding", "BLOB"),
    ("project_ideas", "score_call", "INTEGER"),     # reviewer: fit with the call's scope 0-100
    ("project_ideas", "score_team", "INTEGER"),     # reviewer: evidence of the team's expertise 0-100
    ("project_ideas", "score_ready", "INTEGER"),    # reviewer: readiness - 100 = no gaps to close
    ("project_ideas", "review", "TEXT"),            # JSON {verdict, notes{call,team,ready}, gaps[{text,kind,severity}]}
    ("project_ideas", "evaluated_at", "TEXT"),
    ("project_ideas", "consortium", "TEXT"),        # JSON [{partner_id, name, role}] from known partners
]

DEFAULT_PARTNERS = [
    # (full name, short name, type, country, url, organisation)
    ("Kaunas University of Technology", "KTU", "university", "Lithuania", "https://ktu.edu/en/", None),
    ("Lithuanian University of Health Sciences", "LSMU", "university", "Lithuania", "https://lsmu.lt/en/", None),
    ("Vytautas Magnus University", "VDU", "university", "Lithuania", "https://www.vdu.lt/en/", None),
    ("Hospital of Lithuanian University of Health Sciences Kauno klinikos", "Kauno klinikos", "hospital", "Lithuania",
     "https://www.kaunoklinikos.lt/", None),
    ("Unwind Minds", None, "company", None, "https://unwindminds.com", None),
    ("Graymatics", None, "company", None, "https://graymatics.com", None),
    ("Modigence", None, "company", None, "https://modigence.com", None),
    ("Neubreze", None, "company", None, "https://neubreze.com", None),
    ("Closed Loop", None, "company", None, "https://closed-loop.biz", None),
    ("Softeta", None, "company", None, "https://softeta.com/", None),
    ("IoTTech Bilişim Danışmanlık (VoctoR Health)", "VoctoR Health", "company", "Türkiye", None, None),
    ("Mara Gkioka", None, "scientist", "Greece", "https://www.researchgate.net/profile/Mara-Gkioka", "CERTH"),
]


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def connect() -> sqlite3.Connection:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


@contextmanager
def session():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with session() as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO preferences (id) VALUES (1)")
        if conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 0:
            for name, url, kind, max_pages in DEFAULT_SOURCES:
                conn.execute(
                    "INSERT INTO sources (name, url, kind, max_pages, scan_interval_hours, created_at) VALUES (?,?,?,?,?,?)",
                    (name, url, kind, max_pages, config.DEFAULT_SCAN_INTERVAL_HOURS, now()),
                )
        for table, column, decl in MIGRATIONS:
            if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        if conn.execute("SELECT COUNT(*) FROM partners").fetchone()[0] == 0:
            for name, short, ptype, country, url, org in DEFAULT_PARTNERS:
                conn.execute(
                    """INSERT INTO partners (name, short_name, partner_type, country, url, organisation, created_at)
                       VALUES (?,?,?,?,?,?,?)""", (name, short, ptype, country, url, org, now()))
        if conn.execute("SELECT COUNT(*) FROM scientists").fetchone()[0] == 0:
            from .publications import profile_kind

            for name, affiliation, urls in DEFAULT_SCIENTISTS:
                sid = conn.execute(
                    "INSERT INTO scientists (name, affiliation, scan_interval_hours, created_at) VALUES (?,?,?,?)",
                    (name, affiliation, config.DEFAULT_SCAN_INTERVAL_HOURS, now()),
                ).lastrowid
                for url in urls:
                    conn.execute(
                        "INSERT INTO scientist_profiles (scientist_id, url, kind, created_at) VALUES (?,?,?,?)",
                        (sid, url, profile_kind(url), now()),
                    )


# --- embeddings are stored as float32 blobs (vectors are L2-normalised) ---

def vec_to_blob(vec) -> bytes:
    return array("f", vec).tobytes()


def blob_to_vec(blob) -> list[float] | None:
    if not blob:
        return None
    a = array("f")
    a.frombytes(blob)
    return a.tolist()


def dot(a, b) -> float:
    return sum(x * y for x, y in zip(a, b))


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def loads(text, default=None):
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default
