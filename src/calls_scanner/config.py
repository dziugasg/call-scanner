"""Runtime configuration, read from environment variables (and an optional .env file)."""

import os
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data"))
DB_PATH = DATA_DIR / "calls.db"

FIRECRAWL_API_KEY = os.getenv("FIRECRAWL_API_KEY", "")
# Several Firecrawl keys can be used: FIRECRAWL_API_KEY plus a comma-separated FIRECRAWL_API_KEYS. The key whose
# credits reset soonest is used first; when a key runs out of credits the next one takes over.
FIRECRAWL_API_KEYS = list(dict.fromkeys(
    k.strip() for k in [*os.getenv("FIRECRAWL_API_KEYS", "").split(","), FIRECRAWL_API_KEY] if k.strip()))
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5-6")


def anthropic_api_key() -> str:
    """Read when needed, so a key added to .env works without restarting the app."""
    return (os.getenv("ANTHROPIC_API_KEY") or dotenv_values(ROOT / ".env").get("ANTHROPIC_API_KEY") or "").strip()


# Background monitoring
SCHEDULER_ENABLED = os.getenv("SCHEDULER_ENABLED", "1") not in ("0", "false", "no")
SCHEDULER_TICK_MINUTES = _int("SCHEDULER_TICK_MINUTES", 15)
DEFAULT_SCAN_INTERVAL_HOURS = _int("DEFAULT_SCAN_INTERVAL_HOURS", 96)  # every 4 days

# Cost controls
MAX_DETAIL_SCRAPES_PER_SCAN = _int("MAX_DETAIL_SCRAPES_PER_SCAN", 15)  # Firecrawl credits per source scan
DETAIL_REFRESH_DAYS = _int("DETAIL_REFRESH_DAYS", 7)  # re-check detail pages of relevant calls
SAVED_DETAIL_REFRESH_DAYS = _int("SAVED_DETAIL_REFRESH_DAYS", 2)  # re-check detail pages of saved calls
EU_LLM_CANDIDATES = _int("EU_LLM_CANDIDATES", 60)  # EU calls picked by title that are scored in detail

# Optional HTTP basic auth for the dashboard (set when hosting publicly)
DASHBOARD_USER = os.getenv("DASHBOARD_USER", "admin")
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
