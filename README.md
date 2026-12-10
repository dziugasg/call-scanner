# Calls Scanner

Monitors funding websites, extracts calls for proposals with AI, ranks them against your research and business
interests, tracks changes, and shows everything in one dashboard.

## How it works

| Step | What happens | Tool |
|---|---|---|
| Monitor | Every source is scanned automatically (default every 4 days) by a background scheduler inside the server process, whether or not the dashboard is open. | built-in scheduler |
| Fetch | Website listing pages are fetched live (JavaScript rendered, cookie banners removed). The EU Funding & Tenders portal is read through its official public search API instead (free, structured). | Firecrawl, EU SEDIA API |
| Extract | The AI reads each listing page and returns every call: title, programme, URL, opening date, deadline, status, budget. For relevant or saved calls it also opens the call's own page and extracts description, eligibility, funding per project and documents. Text stays in the original language. | Gemini (`gemini-3.5-flash`) |
| De-duplicate | One call listed on several websites becomes one entry ("Listed on: LMT, Eureka"): same URL, same title, or the same deadline plus AI confirmation, which also matches Lithuanian and English versions of a call. | Gemini |
| Rank | Calls are embedded and compared with your interests (semantic pre-filter), then the AI scores fit from 0 to 100 with a one-line reason. Changing your interests reassesses every call. | Gemini embeddings + LLM |
| Track changes | Deadlines, dates, status, budget, eligibility and documents are compared between scans. Changes are stored as history, marked UPDATED, and saved calls raise a notification. Free-text fields only count as changed when the AI flags a material change, so rewording is ignored. | |
| Notify | In-dashboard notifications for new relevant calls, changes to saved calls and scan errors. | |

### Cost controls (Firecrawl credits)
- Each scan of a website costs 1 credit per listing page (the six default sources use about 6–8 credits per full round).
- A call's own page is only scraped (1 credit) when the call is **saved** or **relevant**, at most `MAX_DETAIL_SCRAPES_PER_SCAN`
  per source scan. Relevant calls are re-checked every 7 days and saved calls every 2 days, or immediately when their listing entry changes.
- The EU portal uses no Firecrawl credits.
- Expect roughly 100–200 credits/month with the defaults. Credits left and credits used are shown on the Sources page.

## Run locally

Requires [uv](https://docs.astral.sh/uv/).

```bash
cp .env.example .env      # add FIRECRAWL_API_KEY and GEMINI_API_KEY
uv run calls-scanner serve  # http://127.0.0.1:8000
```

Other commands:

```bash
uv run calls-scanner scan --all        # scan every enabled source once
uv run calls-scanner scan --source 3   # scan one source
uv run calls-scanner reassess          # recompute relevance for all calls
```

Keep it running in the background on a Mac (starts at login):

```bash
scripts/install-macos-service.sh          # install
scripts/install-macos-service.sh --uninstall
```

## Deploy

The app is one process (web + scheduler) with a SQLite database in `DATA_DIR`. Any host that runs a container with
a persistent volume works (Railway, Render, Fly.io, a VPS):

```bash
docker build -t calls-scanner .
docker run -d -p 8000:8000 -v calls-data:/data \
  -e FIRECRAWL_API_KEY=... -e GEMINI_API_KEY=... -e DASHBOARD_PASSWORD=choose-one \
  calls-scanner
```

Set `DASHBOARD_PASSWORD` on any public host (HTTP basic auth, user `admin`). Run a single instance only,
because the scheduler lives in the process.

## Project layout

```
src/calls_scanner/
  web.py            dashboard routes (FastAPI + Jinja templates in templates/, static/)
  scanner.py        scan orchestration, job queue, scheduler
  sources/web.py    generic website source (Firecrawl + AI extraction)
  sources/eu_portal.py  EU Funding & Tenders portal source (public API)
  ai.py             prompts and schemas: listing / detail extraction, relevance, duplicates
  relevance.py      interests profile, embeddings, scoring, de-duplication
  store.py          matching, change tracking, notifications
  db.py             SQLite schema and default sources
```

To support a new kind of source (an RSS feed, another API), add a module in `sources/` with a `scan_listing(conn, source, stats)`
function that calls `store.upsert_listing_item` for each call, and dispatch on `sources.kind` in `scanner.scan_source`.
