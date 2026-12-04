# J-Search — Smart Job Triage Pipeline

A local-first job hunting tool: it scrapes global remote feeds and East African job boards, scores every posting against a configurable keyword model, stores results in SQLite, and serves a dashboard where you filter and sort the results live — no re-scraping required.

You can tune keywords and the five shared weights in one workspace, with separate Global and Local sets, or select a read-only tier profile from `jsearch-tier-profiles.v2.json` per scope. You can also import a CV (PDF, DOCX or pasted text) and let an optional local or hosted model propose the skills, highlight keywords, hide keywords and weights for you to review.

Instead of deploying blind "spray-and-pray" auto-apply bots that trigger platform bans and flood applicant tracking systems with noise, this system acts as a data gatekeeper. It pulls a deliberately oversized bundle of listings, then lets you narrow it down at your own discretion.

## Project Overview & Philosophy

As an independent developer who builds complete systems (and actively uses governed AI-assisted workflows), I built this to fix the inefficiencies of the modern tech job hunt.

The pipeline is split into five decoupled layers:

1. **Ingestion** — Parallel fetchers for global APIs/RSS and local Kenyan job boards. Each source fails independently, so one dead endpoint never empties the dashboard.
2. **Normalisation & Deduplication** — Every source is mapped to one shape (`title`, `company`, `location`, `url`, `desc`), then deduplicated on a stable job key (host + path, query and `www.` stripped).
3. **Calibration Engine** — ASCII-boundary keyword scoring with weighted groups, optional title/body scopes, and a configurable dealbreaker penalty.
4. **Decision Filter** — Jobs marked as applied for or dismissed are excluded from the triage list. Raw postings stay in SQLite, so restoring a decision does not require a re-scrape.
5. **Presentation** — A React single-page dashboard served over a local HTTP server. Scoring runs server-side; filtering, strictness and sorting run in the browser, so toggling a control changes the result count instantly.

## Architecture & Core Stack

```text
[Global sources]  ─┐
                   ├─> [Normalise + Deduplicate] ─> [Scoring Engine] ─> [SQLite] ─> [Decision Filter] ─> [dashboard.html]
[Local sources]   ─┘                                                                                                    │
                                                          [Browser] <── HTTP ───────────────────────────────────────────┘
```

* **Language:** Python 3
* **Server:** `http.server` (no Python web framework)
* **Storage:** SQLite via the stdlib `sqlite3` module (`data/jsearch.db`)
* **HTTP client:** `requests`
* **HTML parsing:** `BeautifulSoup` (`bs4`) with the stdlib `html.parser`
* **Feed parsing:** `feedparser`
* **CV file parsing:** `pypdf` for text-based PDFs; stdlib `zipfile` + `ElementTree` for DOCX
* **Frontend:** React 18 + Vite 5 + Tailwind CSS 3 + Lucide icons, built to `app/dashboard_static/` and served by the Python server
* **Optional CV import:** any OpenAI-compatible model endpoint, local or hosted (Ollama by default; configure a hosted provider in `.env`), called with `requests`

## Data Sources

| Scope | Source | Method | Notes |
| :-- | :-- | :-- | :-- |
| Global | Working Nomads | Public JSON API | Most reliable source in practice. Credit "Working Nomads" and link back |
| Global | Jobicy | Public JSON API | Base feed plus documented `tag=` filters for the profile union. Credit "Jobicy" and link every card to the original posting; liveness uses Jobicy's status endpoint |
| Global | Himalayas | Public JSON API | Every configured query; the original software/ML searches stay two pages deep, broadened searches use one. Apply links use the API's supplied `applicationLink`; expired roles are dropped. Credit "Himalayas" |
| Global | Remote OK | Public JSON API | Verified `dev`, `ai`, `full-stack`, `typescript`, `react`, `support`, `devops`, `instructor` and `education` tags, full descriptions. US, UK, and LATAM-only roles are dropped. Mention "Remote OK" and link back when sharing |
| Global | We Work Remotely | RSS feeds | Four verified category feeds: full-stack, back-end, front-end and DevOps/sysadmin. Cross-feed duplicates are removed and the entry cap is 200. No region filter. Short summaries are teasers and scored from the title. Credit "We Work Remotely" |
| Global | Company ATS boards | Public JSON APIs (Ashby, Greenhouse, Lever) | 14 seeded company boards, including Supabase, PostHog, n8n, Linear, Vercel, Sentry, GitLab, Zapier, Oyster, Andela, Toptal, Mintlify, Temporal and ClickHouse/Langfuse. Jobs keep `source='global'` and carry an `ats:<company>` origin label. ATS requests use a separate 1/second budget and a 20-board cap; no application page is opened |
| Global | Hacker News | Public Algolia HN API | The current monthly “Who is hiring?” thread is parsed once and cached for 30 days. Requests respect HN's `Crawl-delay: 30`. Refresh is manual (or automatic when the snapshot is stale on a Global run); there is no daily polling. Credit "Hacker News" and link each card to the original comment or posting |
| Local | BrighterMonday | HTML scraping | Front-page listing links; title-only teasers. Its terms prohibit detail-page scraping without written consent |
| Local | JobsInKenya | HTML scraping | Front-page `/job/` links, then missing detail pages are fetched once and cached by URL (max 60 per run, override with `JSEARCH_DETAIL_FETCH_LIMIT`; 2 workers, 1s gap, 10s timeout) |
| Local | MyJobMag | HTML scraping | Static public `/jobs` listing; its terms do not prohibit use. No login or JavaScript rendering needed |
| Local | DuckDuckGo HTML | Search scraping | Optional user-defined discovery searches; frequently returns bot-challenge pages |
| Local | Company career pages | HTML scraping | User-managed watchlist; short links resolved first; role-word link heuristics, capped at 25 detail pages |

Global queries, categories and tags live in `fetchers/fetch_config.py` as
`(source, parameter, value)` rows. The current plan is 44 HTTP requests per
Global run against a hard cap of 60, with a 0.5s per-source gap, one retry and
exponential backoff for 429/5xx responses. Unsupported combinations (for
example Remote OK `supabase` or `sysadmin` tags and Working Nomads queries) are
recorded in the same module with a reason instead of being guessed. Arbeitnow
stays off. Fuzu is not fetched because its terms prohibit scraping or
harvesting platform data without authorisation.

Remotive (API and RSS), Jobspresso, JobServe and EU Remote were removed under
the Stage 2 retention policy; their terms, robots rules or broken endpoints made
them unsafe to keep. They are recorded in `RETIRED_SOURCES`, and tests ensure no
fetch path reintroduces them. The full policy, attribution requirements and
removal reasons live in [`docs/SOURCES.md`](docs/SOURCES.md). The dashboard
footer also names and links every retained source.

The local board scrapers collect what the board front pages expose. They do **not** pre-filter by category or tech title, so non-tech board listings can appear; your hide keywords, weights, strictness and dealbreakers are what narrow the Local view. The optional DuckDuckGo searches come from the discovery-query list, and career-page scans use role-word heuristics rather than a tech-title allow-list.

### What controls coverage

Coverage is decided by the fetchers, not by the scoring controls:

* **Global breadth** comes from each source's own query, tag and region rules. The editable union lives in `fetchers/fetch_config.py`: Himalayas uses 17 queries, Remote OK nine verified tags and Jobicy its base feed plus 14 documented tag filters. Every original query is retained. A separate seed of company ATS boards lives in `fetchers/fetch_ats_jobs.py`: one public API request per board, paced at one per second, with a 20-board cap. Hacker News adds the top-level comments of the current monthly “Who is hiring?” thread from one cached snapshot in `fetchers/fetch_hn_jobs.py`; it is refreshed only when the 30-day cache is stale or when `/api/hn/refresh` is called, and each API request waits 30 seconds to match HN's `Crawl-delay`. Source outages and rate limits also change coverage.
* **Local breadth** comes from the front page of each configured board, the optional discovery searches, JobsInKenya detail enrichment, MyJobMag's static listing, and the enabled watched career pages (first page of role links, up to 25 detail pages per site). On startup, 20 bundled Local discovery searches are added to the settings table idempotently; existing searches keep their order and wording, and the career-page watchlist is never touched.
* **Not coverage controls:** keywords, weights, strictness and the tier-profile selector. They change scores, highlights, hide rules and what the dashboard displays, but they never change what is fetched. A profile switch is a read-time re-score; it does not trigger a scrape and does not rewrite the keyword table.
* **Batch scope:** a Local run adds or refreshes the roles it returns. Rows from earlier Local runs that are still in SQLite remain visible with their original `batch_id`; a row returned again is re-stamped with the latest run.
* **Run table:** every Global run records one row per source in `batch_stats` with raw items fetched, roles dropped by source expiry, roles dropped by the age cap, roles kept after filtering and dedupe, Strict-visible roles, roles with red flags, roles scoring below 10, and the first fetch error. The same table prints in the terminal even when storing the batch fails, so a silent source or storage failure is visible without opening the database.

## Scoring Engine

The `keywords` table is the source of truth for the Custom workspace: which terms score and which terms highlight or hide. There is one row per keyword per scope (`global` or `local`). Global jobs are scored with Global rows; Local jobs with Local rows. The five weights are shared and stored on the scoring profile in `settings`. `DEFAULT_SCORING_CONFIG` in `app/job_dashboard.py` is the fallback when a weight is missing or a fresh database is seeded. Workspace profiles are normalised on read: values are lowercased, de-duplicated, length-capped at 60 characters and count-capped at 300 terms per list, matching v2, and unknown keys are dropped. The smaller 60-core/40-other caps are intake review gates for CV/LLM proposals and applies, not scoring limits. Saved workspace profiles keep only the five weights; keyword lists are not stored there.

Two optional tier files compile onto the same scoring engine:

* `jsearch-tier-profiles.json` — the v1 flat format. It maps the file's group names onto the five workspace weight slots, so it cannot represent every named group (for example, `Teaching & training`).
* `jsearch-tier-profiles.v2.json` — the v2 format. Each profile owns exact group names, weights, scopes (`title`, `body`, `both`) and keywords; the loader validates the file independently and keeps those values rather than coercing them into slot labels. It supports title-, body- and both-scoped positive and dealbreaker groups, hard `-40` dealbreakers, soft `Degree (soft)` (`-10`) and `Experience (soft)` (`-15`) groups with no red flag, a title-scoped `Listing & vendor pages` group (`-40`, no red flag) in the local profiles, and an `entry` tier (`global-entry`, `local-entry`).

Both files are personal and gitignored. The dashboard selector offers `Custom (workspace)` plus every v2 profile for the current scope. Selecting a profile changes scoring only: it never edits the keyword table. Saving the keyword workspace, saving weights, resetting the profile, or applying a CV import switches the affected scopes back to `Custom (workspace)` so the edit is visible. Scores are recomputed on read under the active profile and are never written back by a re-score.

Each row has a `weight_group` (`core_skills`, `ai_skills`, `good_matches`, `pos_skills`, `dealbreakers`, or empty) and a `type`:

* `focus` — highlight matching cards and, when the row has a weight group, add that group's points.
* `exclude` — hide matching cards and, when the row has a weight group, add that group's points.
* `score` — add points only. POS is seeded this way so `pos` scores without highlighting.
* An empty `weight_group` is visibility only: highlight or hide, with no score change.

Hide rows also have a `match_scope`: `text` (the default) checks the title and description, while `title` checks only the posting title. The keyword editor exposes this per row; the one-time database migration sets the ten legacy role-signal hides (`senior`, `director`, `staff`, `head of`, `vp of`, `recruiter`, `inbound`, `customer support`, `machine learning engineer`, `security engineer`) to `title` and leaves every other row on `text`. A follow-up migration seeds three visibility-only title hides (`tech lead`, `support specialist`, `engineering lead`) with an empty weight group, so they hide matching titles without changing any job's score. `python -m app.db --status` lists both migrations; bare `--revert` disables only the three seeded rows, `--revert match-scopes` reverts the ten legacy scopes, and `--revert all` does both.

Pausing a row stops both its score and its highlight/hide effect. New keywords in a positive group highlight; new dealbreakers hide.

Matching uses explicit ASCII lookarounds at both ends: `(?<![A-Za-z0-9_])term(?![A-Za-z0-9_])`. Plain terms therefore do not match suffixes or prefixes (`postgres` not *postgresql*, `intern` not *internal*, `u.s. citizen` not *u.s. citizenship*), and punctuation terms use the same rule (`c++` not *c++17*, `node.js` not *node.jsx*, `.net` not *.net8*). The Python scorer and the dashboard's highlight/hide filter share this rule. A teaser is scored and filtered from its title only; its short summary is never treated as a description. V2 groups can be scoped to `title`, `body` or `both`. Hard `-40` dealbreaker groups still raise red flags; the soft `Degree (soft)` (`-10`), `Experience (soft)` (`-15`) and `Listing & vendor pages` (`-40`) groups only subtract points. `pos` is an ordinary `pos_skills` term, not a separate hard-coded rule, so it still will not match *position* or *repository*.

| Group | Default weight | Default keywords |
| :-- | :-- | :-- |
| Core skills (`core_skills`) | +8 each | `postgresql`, `supabase`, `react native`, `electron`, `typescript`, `react`, `postgres`, `expo`, `fullstack`, `full-stack`, `backend` |
| AI & infrastructure (`ai_skills`) | +5 each | `mcp`, `model context protocol`, `llm`, `ai agent`, `claude`, `sqlite`, `data science`, `python` |
| Good matches (`good_matches`) | +5 each | `nairobi`, `remote`, `hybrid`, `mid-level`, `mid level`, `contract`, `point of sale` |
| POS systems (`pos_skills`) | +5 each | `pos` |
| Dealbreakers (`dealbreakers`) | −30 each | `senior`, `lead`, `staff`, `architect`, `manager`, `10+ years`, `8+ years`, `phd`, `clearance required` |

Those are the Custom workspace defaults. The personal v2 file keeps its own groups and does not inherit them: `Seniority` is title-scoped and includes `sr`, `lead`, `architect`, `vp`, `cto`, `president` and `co-founder` rather than bare `manager`; `3+ years`, `3-5 years`, `3–5 years` and `3 to 5 years` are a soft `Experience (soft)` group while `5+ years` and the longer thresholds remain hard; the local profiles add a title-scoped `Listing & vendor pages` group; `Off-target roles` includes `hris`, `gtm`, `account manager`, `customer success`, `webinar`, `audio` and language-speaking terms; and the entry tier uses a soft `Internship (soft)` group plus a hard `Scam signals` group.

Older databases are migrated once, flagged by `keyword_workspace_version = 2`. Existing highlight and hide rows are copied into both scopes. A keyword that sat in more than one scoring list keeps the group with the largest absolute weight; ties follow Core → AI → Good → POS → Dealbreakers. That removes double-counting, so a few stored scores can shift. The migration is idempotent.

### Strictness presets

| Preset | Remote dealbreakers | Remote minimum | Local dealbreakers | Local minimum |
| :-- | :-- | :-- | :-- | :-- |
| Strict | Hard drop | 10 | Hard drop | 3 |
| Balanced | Hard drop | 5 | Penalty only | 0 |
| Lenient | Penalty only | 0 | Penalty only | −10 |

Presets are applied in the browser by the strictness toggle. The server re-scores on read under the active profile, so a profile switch, workspace save or CV apply immediately changes the scores the browser filters. Presets own the thresholds and whether dealbreakers are enforced, not the keyword lists or weights. Custom lists come from the keyword rows for that job's source; Custom weights come from the shared profile. A selected v2 profile supplies its own groups and weights.

### Engineering notes

* **Bounded matching** — explicit ASCII lookarounds prevent false positives such as `pos` matching *position*, *composition* or *repository*, and stop suffix leaks such as `5+ years` matching *15+ years*.
* **Hard drop vs penalty** — Remote listings with any dealbreaker are removed under Strict/Balanced. Local listings are only penalised, because board titles are terse and often miss obvious keywords.
* **Location rank, not a filter** — a structured location that names a known country or region and contains none of `Worldwide`, `Anywhere`, `Global`, `Africa`, `EMEA` or `Kenya` gets a read-time rank penalty of 20. The match score, score ring, export score and visibility stay unchanged; `rankScore` is still exposed by the API. The dashboard keeps open-location roles first and puts region-restricted roles last in every sort mode, ordering each group by the displayed match score and adding a labelled divider/count at the boundary. The card and detail drawer show a **Region-restricted** chip. Override the penalty with `JSEARCH_REGION_PENALTY` and the open-token list with a comma-separated `JSEARCH_REGION_OPEN_TOKENS`. The detector reads only the location string, matches a curated country/region/state list, and leaves city-only values such as `Greater Montreal Metropolitan Area` and time zones unflagged rather than guessing.
* **Freshness** - a listing whose source-supplied `expires_at` has passed is always dropped, even when the age cap is off. The age cap also drops dated roles older than 45 days and undated roles whose first fetch is more than 30 days old. Set `JSEARCH_FRESHNESS_AGE_CAP=0` (or `false`, `no`, `off`) to keep old roles for inspection; expiry dropping stays active. `fetched_at` is preserved when a URL is fetched again, so it is the first-seen timestamp used by the undated rule.
* **Failed batches** - if storing a batch fails, the fetched jobs and fetch stats are written to `data/failed_batches/<timestamp>-<scope>.json`, the path is printed, and the process exits non-zero. The directory sits under the gitignored `/data/` tree.
* **Blocklist** — Paywalled or gated hosts (`linkedin.com`, `glassdoor.com`, and similar listing sites) are dropped before rendering, regardless of score. Retired sources are not fetched. Arbeitnow is not fetched; it is a Europe-local board.

## Dashboard

The dashboard is a dark, responsive React interface built around the J-Search cyan/blue brand mark. It keeps the original scoring and API behaviour while adding score rings, glass panels, keyword chips, and a role-detail drawer.

* **Two tabs:** Global and Local — each with its own result count, its own active profile, and each filtered with that scope's highlight and hide keywords.
* **Profile selector:** `Custom (workspace)` plus every v2 tier profile for the current scope. Selecting one re-scores the feed on read and shows that profile's name beside every score. Tier profiles are read-only; editing keywords or weights returns the affected scopes to Custom.
* **Keywords & weights:** One modal with Global and Local tabs. All five weight cards stay visible. Each chip can change behaviour (highlight, hide, or score only), pause, move to another weight, or be deleted. Keywords with no weight sit in a visibility-only section. One Save writes both scopes and the shared weights, returns both selectors to Custom, then rescores and rebuilds the dashboard. Persisted in SQLite.
* **Broad fetch:** Scrapers always fetch a wide set of postings. Keywords change scoring and what the dashboard shows; they do not change what is fetched.
* **Strictness toggle:** Strict / Balanced / Lenient.
* **Sort:** most recommended first (match score, open-location roles first), newest first, or lowest match first. Region-restricted roles are always last, with a labelled divider/count at the boundary.
* **Search:** the sticky filter bar searches company and job title. Every whitespace-separated word must match, case-insensitively, within the current tab and the current strictness/hide filters. Search resets pagination and does not change visibility rules.
* **Export:** **Export JSON** and **Export Word** download every role in the current tab, filters and search, not just the page on screen. Each file includes the description, matched signals, red flags, the highlight keywords that fit that posting, and per-result `profile_id`, `batch_id`, `scored_at` and `fetched_under_profile` metadata when present. Pre-existing rows without metadata omit those fields rather than exporting nulls.
* **Score rings:** emerald for 80+, cyan for 50–79, muted slate below 50. The active profile's name sits under each ring, including the detail drawer.
* **Run controls:** Run All, Run Global Only, and Run Local Only, with live Applied/Hidden tallies in the header.
* **Job detail drawer:** Review Entry opens a slide-over with the full description, matched signals, red flags, score, and quick apply link.
* **Local Sources:** paste a company careers page or a whole WhatsApp message. Short links are resolved and the real destination is shown before anything is imported. Scans are review-gated: pick the tech roles to import and optionally watch the page on future Local runs. Watched pages can be paused or removed.
* **Full-page loading screen:** clicking a run button navigates to a dedicated loading page that polls `/status` and redirects to the dashboard only once the scrape has actually finished.
* **Per-job decisions:** each card has `Applied` and `Not for me` buttons. Applied removes the posting from triage and logs it on the applied page; Not for me opens a reason picker (preset + optional note) and logs it on the hidden page. Both actions show an Undo toast.

## CV Import

The **Import from CV** button opens a review-gated profile builder:

1. Upload a PDF or DOCX (or paste text) and, optionally, a free-text list of things to avoid.
2. The file is parsed locally and in memory — the upload is never written to disk or logged. The extracted text lands in the textarea so it can be reviewed or edited before analysis.
3. Contact details (email, phone, URLs, handles) are masked before the text is sent to the configured model. If the model is remote, the dashboard says so before analysis.
4. The model returns only allow-listed skills with evidence snippets. Unknown, unevidenced or generic terms are dropped.
5. The dashboard shows the proposed scoring profile, highlight keywords, hide keywords and an impact preview (`N visible now → M after applying`).
6. No scoring or keyword changes are written until **Apply selected**. The review step has an **Apply to** selector: Global, Local, or Both. It defaults to the dashboard tab you opened the import from. Applying saves the shared weights and writes the proposed lists plus the selected highlight and hide keywords into the chosen set or sets, then rescores. **Add** merges into those sets. **Replace** clears only the sets you selected.

The CV is treated as untrusted data: it is delimited in the prompt, the model has no tools, and the output is validated against `app/skills_taxonomy.json`. The structured candidate profile is stored in `settings`; the raw CV and uploaded file are not persisted. Text-based PDFs are limited to the first 40 pages and 20,000 characters; scanned PDFs and legacy `.doc` files are rejected with a clear message.

### Model setup

The client speaks the OpenAI-compatible `/v1/chat/completions` protocol. Ollama is the default, but **you do not need a local model**; any hosted provider that implements the same API works.

#### Option A: hosted (no local model)

[Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/) is the recommended hosted option for CV import:

- Free allocation of 10,000 Neurons per day, which is enough for personal use.
- Zero data retention for standard inference requests.
- Cloudflare does not train on customer content.

1. Copy `.env.example` to `.env` in the project root.
2. Fill in your Cloudflare **Account ID** and an API token with **Account → Workers AI → Read** permission:
   ```dotenv
   JSEARCH_LLM_BASE_URL=https://api.cloudflare.com/client/v4/accounts/<ACCOUNT_ID>/ai/v1
   JSEARCH_LLM_MODEL=@cf/openai/gpt-oss-20b
   JSEARCH_LLM_API_KEY=<CLOUDFLARE_API_TOKEN>
   JSEARCH_LLM_TIMEOUT=120
   JSEARCH_LLM_MAX_TOKENS=8192
   ```
3. Restart `python run.py`.

If `JSEARCH_LLM_API_KEY` is empty and the endpoint is remote, `python run.py` asks for the key at startup with hidden input. The key is kept in memory for that run only and is never written to `.env`, the database, or logs. To skip the prompt, set the key in `.env` or the environment. Local endpoints such as Ollama never prompt.

`gpt-oss` is a reasoning model. J-Search deliberately skips forced JSON mode for it because some OpenAI-compatible servers return HTTP 200 with empty content when JSON mode is enabled; the prompt still asks for JSON and the parser extracts it. It sends the output budget as `max_completion_tokens` (the OpenAI reasoning-model field) and defaults `JSEARCH_LLM_REASONING_EFFORT` to `low` to leave more of the budget for the JSON answer. If an analysis is cut off, raise `JSEARCH_LLM_MAX_TOKENS`. For other providers with a broken JSON mode, set `JSEARCH_LLM_JSON_MODE=0`; if a provider rejects `reasoning_effort` or the budget field, J-Search retries with a compatible payload.

`.env` is gitignored, and real environment variables override its values. It is plaintext, so use a scoped token and rotate it if it is ever exposed. The dashboard shows a **Remote** badge and can test the connection before you analyse a CV; the test sends only a short "Reply with OK" prompt, never CV content.

**Groq** is a fast, low-cost alternative:

```dotenv
JSEARCH_LLM_BASE_URL=https://api.groq.com/openai/v1
JSEARCH_LLM_MODEL=openai/gpt-oss-20b
JSEARCH_LLM_API_KEY=<GROQ_API_KEY>
```

**Privacy:** the CV text leaves your machine when you use a hosted provider. J-Search masks email, phone, URLs and handles, but **not** your name, employers, education or dates. Cloudflare's zero-retention/no-training policy is why it is the recommendation. Review the extracted text before clicking **Analyse CV**.

#### Option B: local Ollama

```bash
ollama pull qwen2.5:7b-instruct
ollama serve
```

No `.env` is needed for the local default.

| Variable | Default | Purpose |
| :-- | :-- | :-- |
| `JSEARCH_LLM_BASE_URL` | `http://127.0.0.1:11434/v1` | Any OpenAI-compatible base URL |
| `JSEARCH_LLM_MODEL` | `qwen2.5:7b-instruct` | Model name understood by that endpoint |
| `JSEARCH_LLM_API_KEY` | empty | Bearer token for remote providers; prompted at startup if missing |
| `JSEARCH_LLM_TIMEOUT` | `90` | Request timeout in seconds |
| `JSEARCH_LLM_MAX_TOKENS` | `8192` | Output budget per CV analysis |
| `JSEARCH_LLM_REASONING_EFFORT` | `low` for gpt-oss | `low`, `medium` or `high`; unset for other models |
| `JSEARCH_LLM_MAX_TOKENS_FIELD` | auto | `max_tokens` or `max_completion_tokens`; gpt-oss uses the latter automatically |
| `JSEARCH_LLM_JSON_MODE` | auto | `0` forces prompt-only JSON; gpt-oss models skip JSON mode automatically |

If the endpoint is unreachable, the import fails with a provider-aware message. It never silently falls back to a different provider.

## Application Tracker

* **`/applied`** — every job marked as applied for, newest first, with the score it had when you decided. Restore returns it to the dashboard.
* **`/hidden`** — every dismissed job with its reason and note. Restore returns it to the dashboard.
* Both pages are rendered from the `decisions` table, not from the in-memory scrape, so they survive restarts and source removals.
* Decisions are applied when the dashboard and `/api/jobs` are built, not when jobs are saved. Raw postings remain archived, so Undo is instant.

## HTTP Routes

| Route | Method | Purpose |
| :-- | :-- | :-- |
| `/` | GET | Rebuild the React shell in `output/dashboard.html` with bootstrap data (falls back to SQLite if nothing is in memory) |
| `/static/*` | GET | Built JS/CSS and favicon assets from `app/dashboard_static/` |
| `/favicon-32.png`, `/apple-touch-icon.png` | GET | Brand icons for browser tabs and mobile home screens |
| `/run?mode=all\|global\|local` | GET | Start a scrape and serve the loading page |
| `/status` | GET | `{"running": true\|false}` for the loading page |
| `/refresh` | POST | Re-run all scrapers |
| `/applied` | GET | Applied-jobs tracker page |
| `/hidden` | GET | Dismissed-jobs tracker page |
| `/api/jobs` | GET | Scored jobs as JSON, excluding applied/hidden postings. Optional `?strictness=strict\|balanced\|lenient` selects the loss-reason gate. Scores are recomputed on read under each scope's active profile and include `profile_id`, `profileName`, `batch_id`, `fetched_under_profile`, `scored_at`, plus `rankScore` and `regionRestricted` from the location ranker. Each job carries `lossReason` (`exclude:<keyword>`, `redflag:<keyword>`, `score:below-<n>`, or `null` when visible) |
| `/api/jobs/dropped` | GET | Per-job metadata for freshness-dropped roles, with `lossReason: "age:too_old"` |
| `/api/hn` | GET | Cached Hacker News snapshot metadata: thread id/title/link, fetch time, role count, freshness, cache age limit and crawl-delay. The roles themselves are Global rows |
| `/api/hn/refresh` | POST | Start a manual HN snapshot refresh in the background. New roles appear on the next Global run; there is no scheduled polling |
| `/api/export` | POST | `{"format": "json"\|"docx", "scope": "global"\|"local", "strictness": "...", "sort": "...", "highlight_keywords": [...], "jobs": [...]}` — download the roles currently shown, with descriptions, matches, red flags, fitting highlight keywords and per-result profile/batch metadata |
| `/api/keywords` | GET | Highlight and hide keywords for both scopes, each with enabled state, weight group and `match_scope`. Top-level `focus` and `exclude` mirror Global |
| `/api/keywords/add` | POST | `{"type": "focus"\|"exclude"\|"score", "value": "...", "scope": "global"\|"local", "weight_group": "core_skills"\|..., "match_scope": "text"\|"title"}` |
| `/api/keywords/state` | POST | `{"type": "...", "scope": "global"\|"local", "states": {"keyword": true\|false}}` — pause/enable without deleting |
| `/api/keywords/delete` | POST | `{"type": "...", "scope": "global"\|"local", "values": ["..."]}` |
| `/api/keyword-workspace` | GET | Shared weights, defaults, the five group definitions, and every keyword row for both scopes |
| `/api/keyword-workspace` | POST | `{"weights": {...}, "scopes": {"global": [...], "local": [...]}}` — replace both keyword sets and merge weights in one write, switch both selectors to Custom, then rescore and rebuild the dashboard. Requires at least one valid weight and both scope lists |
| `/api/weights` | GET | Custom weights plus the enabled lists for one scope (`?scope=global` or `?scope=local`) |
| `/api/weights` | POST | `{"weights": {...}}` — save shared Custom weights only, switch both selectors to Custom, then rescore. Keyword rows are left as they are |
| `/api/profile` | GET | Saved weights, the effective config for each scope, active profile entries, candidate profile, dismissal counts and model configuration |
| `/api/profiles` | GET | Profile selector catalog for both scopes, active entries, latest batch ids, and v2 load status |
| `/api/profile/active` | POST | `{"scope": "global"\|"local", "profile_id": "custom"\|"<v2 id>"}` — select the read-only profile for one scope and rescore on read |
| `/api/profiles/reload` | POST | Re-read `jsearch-tier-profiles.v2.json` without restarting. A missing file clears the catalog so selectors fall back to Custom; an invalid file leaves the previous catalog in place; either failure returns an error |
| `/api/llm/test` | POST | Send a tiny, CV-free prompt to verify the configured endpoint, key and model |
| `/api/profile/extract` | POST | Raw PDF/DOCX/TXT body (max 10 MB) — extracted text for review; nothing is stored |
| `/api/profile/analyze` | POST | `{"cv_text": "...", "preferences": "...", "scope": "global"\|"local"\|"both"}` — validated proposal plus impact preview; saves only the structured candidate profile |
| `/api/profile/preview` | POST | `{"profile": {...}, "focus": [...], "exclude": [...], "scope": "...", "mode": "add"\|"replace"}` — impact preview without saving |
| `/api/profile/apply` | POST | Same payload as preview. Persists the shared weights and writes keywords into the selected scope or both, switches those scopes to Custom. `"mode": "replace"` clears only those scopes |
| `/api/profile/reset` | POST | Delete the saved scoring weights, restore default weights, and switch both scopes to Custom |
| `/api/local-sites` | GET | Watched company career pages with enabled state |
| `/api/local-sites/scan` | POST | `{"text": "..."}` — extract up to 3 URLs, resolve short links, preview tech roles; nothing is saved |
| `/api/local-sites/apply` | POST | `{"token": "...", "watch": true, "jobs": ["url"]}` — import selected roles and optionally watch the resolved page |
| `/api/local-sites/state` | POST | `{"url": "...", "enabled": true\|false}` — pause or re-enable a watched page |
| `/api/local-sites/delete` | POST | `{"url": "..."}` — remove a watched page |
| `/api/decisions` | GET | Decisions as JSON; optional `?status=applied\|dismissed` |
| `/api/decisions` | POST | `{"key": "...", "status": "applied"\|"dismissed", "reason": "...", "note": "...", "job": {...}}` |
| `/api/decisions/delete` | POST | `{"key": "..."}` — restore a job to the dashboard |

## Database

`data/jsearch.db`, created automatically on first run.

| Table | Columns |
| :-- | :-- |
| `keywords` | `id`, `scope` (`global`/`local`), `value`, `weight_group` (one of the five groups, or empty), `type` (`focus`/`exclude`/`score`), `enabled` (1 = active, 0 = paused), `match_scope` (`text` or `title`, default `text`) — unique on `(scope, value)` |
| `settings` | `key` (primary key), `value` (JSON), `updated_at` — shared scoring weights, `keyword_workspace_version`, `active_profile`, `latest_batch`, candidate profile and watched local sources |
| `jobs` | `id`, `title`, `company`, `location`, `url` (unique), `description`, `source`, `score`, `matches`, `redflags`, `teaser`, `fetched_at` (first seen; preserved on re-fetch), `batch_id`, `fetched_under_profile`, `origin`, `posted_at`, `expires_at` |
| `batch_stats` | `batch_id`, `source` (primary key together), `fetched`, `dropped_expired`, `dropped_age`, `kept`, `strict`, `redflag`, `below10`, `error`, `created_at` - per-source run table; re-running a batch id replaces its rows |
| `hn_snapshots` | `thread_id` (primary key), `title`, `thread_url`, `fetched_at`, `job_count`, `jobs_json` — one cached parse per monthly Hacker News thread; older snapshots remain for inspection |
| `local_detail_cache` | `url` (primary key), `description`, `status` (`ok`/`failed`), `fetched_at` - attempted JobsInKenya detail URLs are never refetched |
| `decisions` | `job_key` (primary key), `status` (`applied`/`dismissed`), `reason`, `note`, `title`, `company`, `location`, `url`, `source`, `score`, `profile_name`, `applied_at`, `created_at`, `updated_at` |

Default keywords are seeded the first time the database is created, once into each scope. Older databases are migrated automatically to the workspace schema: highlight and hide rows are copied into both scopes, scoring-list membership is collapsed to one weight per keyword, and the profile is reduced to the five weights. Paused states are preserved. The `keyword_workspace_version` setting is `2` after that migration.

`batch_id` and `fetched_under_profile` are additive job-migration columns; `origin` records the board or company ATS that supplied a Global row. `dropped_expired` and `dropped_age` are additive `batch_stats` columns. `decisions.profile_name` is an additive decision-snapshot column. When an existing table is missing any of these columns, `init_db` first writes a consistent SQLite backup beside the database (`jsearch.db.bak-<UTC timestamp>`) and prints its path, then adds the columns. Existing rows keep null/empty metadata; exports omit those fields. The jobs UPSERT keeps one row per URL and re-stamps a job returned by the latest run, while older Local rows keep their original batch id and first-seen timestamp. Active profile ids and latest batch ids live in `settings`; there is one active profile per scope.

Decision snapshots (title, company, score, profile name, etc.) are stored alongside the key, so the tracker pages do not depend on the `jobs` row still existing.

## Local Data and Privacy

`data/jsearch.db` and `output/dashboard.html` are runtime artifacts, not source files. Both are ignored by git and must never be committed or force-added.

* `data/jsearch.db` stores fetched jobs, decisions, keywords, and the scoring/candidate profile. It may contain personal job-search data. Back it up separately; deleting it loses your decisions and saved profile.
* `jsearch-tier-profiles.json` and `jsearch-tier-profiles.v2.json` are personal tier files and are gitignored. The v2 file holds your exact group names, weights, scopes and keywords. Keep both out of commits and consider keeping backups outside the repository.
* `output/dashboard.html` is regenerated from the database on startup and whenever the dashboard is rebuilt. It is safe to delete.
* Android signing material (`*.keystore`, `keystore.properties`) and `android/app/build/` are gitignored. Never commit or force-add them.

**Third-party listings:** Global roles come from public Jobicy, Himalayas, Remote OK, Working Nomads and We Work Remotely endpoints, seeded company ATS boards (Ashby, Greenhouse and Lever), and the public Hacker News “Who is hiring?” threads via Algolia. J-Search stores and displays them only on your machine, keeps the source name and home-page link visible in the dashboard footer, and links every card to the original posting. It does not republish or redistribute listings, and it never fetches an application page. Source terms, robots rules, attribution requirements and removal reasons are recorded in [`docs/SOURCES.md`](docs/SOURCES.md).

The `data/` and `output/` directories are created automatically on first run, so a fresh clone works without them. Keep any database backups outside the repository.

**Test fixtures:** committed fixtures are synthetic or minimal. They keep the parser keys, selectors, companies, titles and source links the tests need, but not full posting text or contact details. Job descriptions in `tests/fixtures/visibility/jobs.json` are synthetic and capped at 500 characters; `tests/test_fixture_policy.py` enforces the cap and rejects email addresses and phone numbers. `tests/fixtures/visibility/build_from_db.py` regenerates the synthetic fixtures locally; `--full-local` writes stored descriptions only under the gitignored `tests/fixtures/visibility/.local/` directory. Earlier public commits may still contain older fixture copies with longer text; removing those from published history would require a rewrite and force-push.

## Getting Started

### 1. Prerequisites

```bash
pip install -r requirements.txt
```

### 2. Build the frontend (one-time)

The compiled dashboard is served from `app/dashboard_static/`. Prebuilt assets are kept in the repository, so you only need Node.js when you change the UI:

```bash
cd frontend
npm install
npm run build
```

Node.js 18 or newer is required. The build writes fixed-name assets (`app.js`, `app.css`) plus favicons into `app/dashboard_static/`; Vite does not need to run while the Python server is running. Run the frontend helper tests with `npm test`; the Python suite also invokes them through `tests/test_frontend_utils.py` when Node is available.

### 3. File Structure

```text
├── run.py                           # HTTP server, pipeline orchestration, API routes
├── requirements.txt                 # Runtime dependencies
├── jsearch-tier-profiles.json       # Optional v1 flat tier profiles (gitignored, personal)
├── jsearch-tier-profiles.v2.json    # Optional v2 scoped tier profiles (gitignored, personal)
├── .env.example                     # Hosted/local model configuration template
├── docs/
│   └── SOURCES.md                   # Source policy, retention reasons and attribution requirements
├── app/
│   ├── paths.py                     # Project paths (database, generated output, static assets)
│   ├── env.py                       # Dependency-free .env loader
│   ├── db.py                        # SQLite layer (keywords, jobs, decisions, settings)
│   ├── dates.py                     # Timestamp normalisation for source and stored values
│   ├── freshness.py                 # Source expiry and the optional 45/30-day age cap
│   ├── job_dashboard.py             # Scoring engine, presets, React shell + bootstrap
│   ├── location_rank.py             # Read-time region penalty and open-token detection
│   ├── tier_profiles.py             # V1 flat and v2 named-group profile loaders/validation
│   ├── export_results.py            # JSON and Word downloads of the visible results
│   ├── cv_profile.py                # CV scrubbing, validation, profile proposal
│   ├── cv_import.py                 # Local PDF/DOCX/TXT text extraction for uploads
│   ├── llm_client.py                # OpenAI-compatible chat client
│   ├── skills_taxonomy.json         # Allow-listed skills, aliases, generic blocklist
│   ├── applied_page.py              # Applied and hidden tracker page templates
│   └── dashboard_static/            # Built React bundle served at /static
├── frontend/
│   ├── index.html                   # Vite entry document
│   ├── package.json                 # React, Tailwind and build scripts
│   ├── vite.config.js               # Fixed app.js/app.css output
│   ├── tailwind.config.js           # Brand palette, fonts, shadows, animations
│   ├── public/                      # Favicon crops generated from assets/
│   └── src/
│       ├── App.jsx                  # Dashboard state, filters, decisions, modal wiring
│       ├── components/              # Header, keyword panel, cards, drawer, modals
│       └── lib/                     # API helper and client-side scoring/filter utilities
├── assets/
│   ├── Logo-J Search.png            # Brand source
│   └── Favicon-J Search.png         # Favicon source
├── fetchers/
│   ├── fetch_live_jobs.py           # Global API sources
│   ├── fetch_rss_jobs.py            # Global RSS feeds
│   ├── fetch_ats_jobs.py            # Seeded company ATS boards (Ashby/Greenhouse/Lever)
│   ├── fetch_hn_jobs.py             # Cached Hacker News “Who is hiring?” snapshots
│   ├── fetch_report.py              # Per-source fetch counters for the run table
│   ├── fetch_local_merchants.py     # Local Kenyan board scrapers
│   ├── fetch_career_sites.py        # Watched career pages and short-link resolution
│   └── local_common.py              # Shared local-source headers and text helpers
├── tests/
│   ├── fixtures/                     # Sanitised v1/v2 tier fixtures (no personal data)
│   ├── test_profile.py              # Stdlib unittest suite for the profile pipeline
│   ├── test_scoring_groups.py        # Scopes, boundaries, v2 exact scoring and regression checks
│   ├── test_profile_metadata.py      # Migration backup, batch/profile metadata and read-time re-score
│   ├── test_observability.py         # Run-table counts, WWR dates/dedupe and failure isolation
│   ├── test_ats_jobs.py              # ATS board mapping, title filters, pacing and origin persistence
│   ├── test_hn_jobs.py               # HN comment parsing, snapshot cache, fallback and crawl delay
│   ├── test_location_rank.py         # Country/region detection, open tokens and rank-only payload fields
│   ├── test_freshness.py             # Expiry, 45/30-day age cap, date mapping and first-seen persistence
│   ├── test_cv_import.py            # PDF/DOCX/TXT extraction and limit tests
│   ├── test_env.py                  # .env parsing and precedence tests
│   ├── test_llm_client.py           # Config redaction and model error tests
│   ├── test_local_sites.py          # Career-page scanning, safety and watchlist tests
│   └── test_dashboard_shell.py      # React shell and bootstrap injection test
├── legacy/
│   └── local_directory_scraper.py   # Legacy Playwright scraper (not used by the pipeline)
├── data/
│   └── jsearch.db                   # SQLite database (created on first run)
└── output/
    └── dashboard.html               # Generated React shell (rebuilt on every GET /)
```

### 4. Run

```bash
python run.py
```

The server starts on `http://localhost:8765` and opens your default browser. It binds to `127.0.0.1` by default because the CV importer handles personal data; set `JSEARCH_HOST=0.0.0.0` if you deliberately want LAN access. Pick your keywords, then use a run button to scrape. Results and your applied/hidden decisions are stored in SQLite, so restarting the server does not lose them.

To use a hosted model instead of Ollama, copy `.env.example` to `.env`, fill in the provider block and restart the server.

```bash
python -m unittest discover -s tests -v
```

## Known Limitations

* Several public job APIs are intermittently blocked or rate-limited depending on network; the fetchers degrade gracefully but the Global count will vary between runs.
* DuckDuckGo search scraping now often returns a bot-challenge page (HTTP 202). It is treated as an optional source, never a required one.
* HTML scrapers depend on BrighterMonday/JobsInKenya markup and will need selector updates if those sites redesign.
* Local Sources reads static HTML. JavaScript-only career pages, logins and infinite-scroll listings are not supported; the scanner follows the first page of role links and caps each site at 25 detail pages. A redesign can require selector or link-heuristic changes.
* WhatsApp messages are pasted into the dashboard, not read automatically. WhatsApp Desktop/Web has no supported local API, and its local message store is encrypted; scraping it is fragile and against its terms.
* Short links are resolved and the final destination is shown before import. Local/private addresses, credentials in URLs and non-standard ports are rejected; only `http`/`https` pages are fetched.
* Job identity is the normalised URL (host + path). A reposted job with a new slug/URL will reappear, the same role listed on two sources with different URLs is treated as two jobs, and boards that put the job ID only in query parameters can collide. `jobs.url` is currently `UNIQUE` without `source`; decisions are keyed by the source-less normalised key, so cross-source URL collisions remain a known limitation. Adding `UNIQUE(source, url)` is deliberately deferred because it would require rebuilding the jobs table.
* The v1 tier loader maps display names onto the five workspace weight slots. It cannot represent a group such as `Teaching & training`; use the v2 file for named, scoped groups. The v1 fixture's Focused regression check is still **STALE**: it asks for 35 while the profile reaches 19, and it is kept visible rather than silently lowered. The v2 file's Focused check now uses its measured global-core score of 19 and passes.
* Custom scoring keeps up to 300 terms per group and 60 characters per keyword, matching v2 groups. The live database has 72 Global and 77 Local enabled dealbreakers, and all of them are scored, including `senior`, `staff` and `phd`. The legacy 60-core/40-other caps remain only on CV/LLM proposal and apply intake, where a human reviews the proposed lists before they replace the workspace.
* The local board scrapers read only the front pages they are configured for, and career-page scans read the first page of role links (up to 25 detail pages per site). Coverage is a fetcher concern; keywords and profiles do not widen it. JobsInKenya detail pages are fetched only for title-only rows, at most 60 per run, and every attempted URL is cached so a failure is never retried automatically. BrighterMonday stays title-only because its terms prohibit scraping detail pages without written consent.
* Local minimum score remains the existing per-scope key: 0 in Balanced, 3 in Strict and -10 in Lenient. Because that key already exists, no separate Local default of 5 was added; Global thresholds are unchanged.
* Decisions live in `data/jsearch.db`; deleting the database deletes the application history.
* Saving the keyword workspace or applying a CV import rescores jobs and rebuilds the dashboard. Scrapers still ignore keywords; only the view and the score change.
* CV import accepts text-based PDFs, DOCX, TXT and Markdown. Scanned/image-only PDFs and legacy `.doc` files are not supported; scanned CVs would need OCR. Two-column PDF layouts can scramble reading order, so review the extracted text before analysing. The candidate's name is not masked — only email, phone, URLs and handles are — so use a zero-retention, no-training provider (Cloudflare Workers AI) or a local model when the CV contains sensitive details.
* CV extraction quality depends on the model. Small local models handle obvious stacks well but are weaker on nuance; hosted models vary. Every proposal is validated against the taxonomy and must be reviewed before it is applied.
* `gpt-oss` models can return empty content when a provider enforces JSON mode. J-Search skips JSON mode for them and retries without it if another model returns an empty answer. Reasoning tokens count toward the output budget, so J-Search defaults `JSEARCH_LLM_REASONING_EFFORT` to `low` for `gpt-oss`. If the model still runs out of output tokens, increase `JSEARCH_LLM_MAX_TOKENS` or use a shorter CV.
* Everything is single-user and local. There is no authentication. The server binds to `127.0.0.1` by default; `JSEARCH_HOST=0.0.0.0` exposes the CV import endpoint to the LAN.

## Roadmap

- [ ] **Keyword-driven queries:** feed highlight keywords into DuckDuckGo/BrighterMonday search URLs so filters shape the scrape, not just the view.
- [x] **Company career pages:** a user-managed Local watchlist with short-link resolution and review-gated imports.
- [x] **Editable scoring profile:** all five weights, including Good matches and POS, are edited in the keyword workspace or during CV import. Weights are shared; keyword lists are per scope.
- [x] **PDF/DOCX CV parsing:** extract text from uploaded files instead of requiring paste.
- [ ] **OCR for scanned CVs:** read image-only PDFs; keep this last because it adds a heavy dependency.
- [ ] **Candidate profile editor:** show and edit the stored candidate profile without re-running the model.
- [ ] **Saved searches / history:** keep past result sets to compare listings across runs.
- [ ] **AI-assisted summaries:** optional local LLM pass, behind a review gate, to condense long descriptions into three bullet points on each card.
- [ ] **Export to CSV/Markdown:** write top-tier matches to a tracking document.
- [x] **Application tracker:** applied and dismissed states with reasons, plus `/applied` and `/hidden` pages.
- [ ] **Interview pipeline:** rejected / interviewing / offer states and follow-up dates.
- [ ] **Reason analytics:** rejection-reason counts on the hidden page.

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 tenonwork.
