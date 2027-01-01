# Calls Scanner

Monitors funding websites, extracts calls for proposals with AI, ranks them against your research and business
interests, tracks changes, and shows everything in one dashboard. A **Scientists** section collects the latest
publications of chosen researchers from their profile links.

## How it works

| Step | What happens | Tool |
|---|---|---|
| Monitor | Every source is scanned automatically (default every 4 days) by a background scheduler inside the server process, whether or not the dashboard is open. | built-in scheduler |
| Fetch | Website listing pages are fetched live (JavaScript rendered, cookie banners removed). The EU Funding & Tenders portal is read through its official public search API instead (free, structured). | Firecrawl, EU SEDIA API |
| Extract | The AI reads each listing page and returns every call: title, programme, URL, opening date, deadline, status, budget. For relevant or saved calls it also opens the call's own page and extracts description, eligibility, funding per project and documents. Text stays in the original language. | Claude (`claude-opus-5-6`) |
| Funding terms | Reads budget per project, the funding rate for a Lithuanian SME and whether a research or higher-education institution (MSI) must take part. Shown as columns in the list; hover for the reason, "—" means not stated. EU calls use the standard rate of their action type. | Claude |
| De-duplicate | One call listed on several websites becomes one entry ("Listed on: LMT, Eureka"): same URL, same title or same official call number. Pairs that link to each other, share a deadline or read alike are checked by AI, which also matches Lithuanian and English versions of a call. | Claude |
| Rank | For the EU portal's hundreds of calls, the AI first picks by title the ones that could match your interests (each new call is looked at once). Those, and all calls of other websites, are scored from 0 to 100 with a one-line reason. Changing your interests reassesses every call. | Claude |
| Own order | Sort "Manual drag and drop": drag calls by the ⠿ handle (or ↑ ↓ keys). One saved order for all tabs; calls not placed yet follow by relevance. | |
| Separators | In the manual order, "＋ Add separator" (or the ＋ next to a call) adds a line with your own text that you drag like a call. | |
| Line colours | The ○ under a call's star gives its line a colour, in any sorting or tab. | |
| Saved = relevant | Starred calls always show under "Relevant", whatever their score. Starring a call that has no score yet has the AI score it. | Claude |
| How to apply | For calls in "Relevant" only: who can apply, partners and consortium rules, duration and evaluation criteria, read from the call text and the official documents it links to (downloaded directly, no credits). Answers without a supporting quote are left empty. | Claude |
| Track changes | Deadlines, dates, status, budget, eligibility and documents are compared between scans. Changes are stored as history, marked UPDATED, and saved calls raise a notification. Free-text fields only count as changed when the AI flags a material change, so rewording is ignored. | |
| Notify | In-dashboard notifications for new relevant calls, changes to saved calls and scan errors. | |

### Cost controls (Firecrawl credits)
- Each scan of a website costs 1 credit per listing page (the six default sources use about 6–8 credits per full round).
- A call's own page is only scraped (1 credit) when the call is **saved** or **relevant**, at most `MAX_DETAIL_SCRAPES_PER_SCAN`
  per source scan. Relevant calls are re-checked every 7 days and saved calls every 2 days, or immediately when their listing entry changes.
- The EU portal uses no Firecrawl credits. When its search API is down, grant topics are read from the portal's data export instead.
- Expect roughly 100–200 credits/month with the defaults. Credits left and credits used are shown on the Sources page.
- Several Firecrawl keys can be set (`FIRECRAWL_API_KEY` plus comma-separated `FIRECRAWL_API_KEYS`). The key whose
  credits reset soonest is used first, and when a key runs out of credits the next one takes over automatically.

## Scientists (latest publications)

Each scientist has one or more profile links. Every link is read with the cheapest method that works:

| Link | How it is read | Cost |
|---|---|---|
| PubMed search (`pubmed.ncbi.nlm.nih.gov/?term=…`) | NCBI E-utilities API: title, journal, exact date, authors, DOI, abstract | free |
| ORCID / OpenAlex author page | OpenAlex API | free |
| Google Scholar profile | Profile page sorted by date, fetched directly; Firecrawl only if Google blocks the request | free (1 credit if blocked) |
| ResearchGate profile | Firecrawl (ResearchGate blocks direct requests), parsed without AI | 1 credit per scan |
| Any other publication list | Firecrawl + Claude extraction | 1 credit per scan |

The newest 50 items per link are read (ResearchGate: the ~100 on the profile page). Publications are merged across links
and scientists by DOI or normalised title, entries without DOI/abstract are completed from OpenAlex for free, and tracked
scientists named in an author list are credited even if the paper was found on a colleague's profile. Claude tags every
publication with one broad research field (fixed list) and 2–3 topic tags, reusing existing tags so they stay
consistent; both are clickable filters. The first scan of
a link marks only papers from the last ~6 weeks as NEW; later scans mark everything newly found as NEW and raise one
notification per scientist. All scientists share one scan frequency, every 120 hours by default (each ResearchGate link ≈ 6 credits/month); change it on the Manage page.

## Project ideas

Links open calls with the tracked scientists' publications and drafts grant ideas (weekly, or on demand with
**Find new ideas**; uses Claude only, no Firecrawl credits):

1. From the titles of all open calls with at least 3 weeks left, Claude picks up to 60 new ones that suit a short
   profile of each scientist (fields, frequent topics, latest papers). Calls of national websites are all included.
2. It screens the picked calls in more detail, also judging type of action and eligibility. Screening results are cached for 30 days.
3. For the best-rated calls (score ≥ 60, up to 12 per run) Claude picks the team's most relevant papers and drafts an idea: fit score and reason, title,
   summary, objectives, work packages, impact, fit with the call, team roles, supporting publications and gaps
   (partners or expertise to find). EU topics get their full description from the portal first (free).

4. A separate, strict AI reviewer scores each idea 0–100 on **call fit**, **team expertise** (evidence in the team's
   publications) and **readiness** (100 = no partners, skills or eligibility checks missing) and lists the gaps with
   severity. The overall fit is 40% call fit + 35% team expertise + 25% readiness.

Ideas can be saved, dismissed, regenerated or downloaded as a **PDF** (one page per idea section, with scores and
gaps); a call's page also offers **Draft project idea** for any single call. PDF export needs a Unicode TrueType font:
DejaVu Sans (installed in the Docker image) or Arial on macOS, or set `PDF_FONT` / `PDF_FONT_BOLD`.

## Partners

Known universities, hospitals/clinics, companies and individual scientists to build consortia with (full name, short
name, type, country, link, institution, your notes). When a partner is added, its website is read (free; ResearchGate
profiles cost 1 Firecrawl credit) and Claude writes a short, editable expertise profile with capability tags.

The partner list feeds **Project ideas**: drafting proposes a consortium from known partners with a role for each,
and the reviewer marks which gaps a known partner could cover, so readiness reflects what is still missing.
Use **Re-evaluate ideas** after changing the list to redraft and re-score all active ideas.

## Run locally

Requires [uv](https://docs.astral.sh/uv/).

```bash
cp .env.example .env      # add FIRECRAWL_API_KEY and ANTHROPIC_API_KEY
uv run calls-scanner serve  # http://127.0.0.1:8000
```

Other commands:

```bash
uv run calls-scanner scan --all        # scan every enabled source once
uv run calls-scanner scan --source 3   # scan one source
uv run calls-scanner reassess          # recompute relevance for all calls
uv run calls-scanner scan-scientists   # collect publications of all scientists once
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
  -e FIRECRAWL_API_KEY=... -e ANTHROPIC_API_KEY=... -e DASHBOARD_PASSWORD=choose-one \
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
  application.py    who can apply, partners, duration, evaluation criteria (relevant calls)
  richtext.py       call texts as clean, safe HTML: headings, nested lists, tables, links
  terms.py          budget per project, SME funding rate, MSI required
  ai.py             prompts and schemas: listing / detail extraction, relevance, duplicates
  relevance.py      interests profile, first selection, scoring, de-duplication
  store.py          matching, change tracking, notifications
  ideas.py          Project ideas: call-publication matching, screening, drafting and review
  pdf.py            PDF export of a project idea
  partners.py       Partners: website-based expertise profiles, partner list for idea prompts
  publications.py   Scientists: profile fetchers (PubMed, OpenAlex, Scholar, ResearchGate, web), merging, enrichment
  db.py             SQLite schema, default sources and scientists
```

To support a new kind of source (an RSS feed, another API), add a module in `sources/` with a `scan_listing(conn, source, stats)`
function that calls `store.upsert_listing_item` for each call, and dispatch on `sources.kind` in `scanner.scan_source`.
