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
  kind TEXT NOT NULL,                          -- new_relevant | change | scan_error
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
