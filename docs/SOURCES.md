# Source Policy and Attribution

J-Search is a local-first triage tool. It reads public job feeds, scores the
results against a personal profile, and shows them in a dashboard on the same
machine. It does not republish listings, run an open job board, submit
applications, or fetch application pages.

This document records which sources are allowed, why the others were removed,
and what attribution each retained source requires.

## Rules

1. **Public endpoints only.** A source is fetched only when its public API,
   RSS feed, or HTML listing is reachable without login, payment, or a
   permission bypass.
2. **No apply-page fetching.** Liveness and expiry checks may call Jobicy's
   `/api/jobs/status?ids=` endpoint or an ATS's public API. J-Search never opens
   an application form or follows an apply link.
3. **Terms and robots first.** A source is removed when its terms prohibit
   automated access or public display, when robots blocks the configured feed,
   or when the terms cannot be read. A broken endpoint is also removed rather
   than guessed around.
4. **Polite pacing.** Requests are paced per source, retries are bounded, and
   each run has a request budget. Rate-limit responses are respected.
5. **Local display only.** Fetched listings stay in the local SQLite database.
   They are not published, syndicated, or redistributed. The database and the
   generated dashboard are gitignored.
6. **Attribution stays visible.** The dashboard footer names every retained
   source and links to its home page. Every card also links to the original
   posting, which is the source's own link-back.
7. **Expiry wins.** A listing past a source-provided expiry is dropped before
   it can be shown, even when it would otherwise score well.
8. **Age cap.** Dated roles older than 45 days and undated roles first seen
   more than 30 days ago are dropped by default. `JSEARCH_FRESHNESS_AGE_CAP=0`
   disables the age cap, but rule 7 still applies.

## Retained sources

| Source | Method | Attribution and link-back | Retention notes |
| :-- | :-- | :-- | :-- |
| Working Nomads | Public JSON API `exposed_jobs` | Credit "Working Nomads" and keep its home-page link | Public feed; no documented query or tag parameters |
| Jobicy | Public JSON API `/api/jobs` | Credit "Jobicy" and link every card to the original posting | Base feed plus documented `tag=` filters; use Jobicy's status endpoint for liveness |
| Himalayas | Public JSON API `/jobs/api/search` | Credit "Himalayas"; use the supplied `applicationLink` | Apply links must stay on the API-provided URL; drop expired roles |
| Remote OK | Public JSON API `/api` | Mention "Remote OK" and link back to Remote OK when sharing | Verified tags only; the first JSON item is a legal banner, not a job |
| We Work Remotely | Public RSS category feeds | Credit "We Work Remotely" and link to the original posting | Four verified feeds: full-stack, back-end, front-end and DevOps/sysadmin; short summaries are teasers |
| Hacker News | Public Algolia HN API | Credit "Hacker News" and link to the original comment or posting | One cached snapshot per monthly “Who is hiring?” thread, 30-day cache, 30-second request gate matching `Crawl-delay: 30`, manual refresh only |

## Company ATS boards

J-Search also reads a fixed seed of company-run applicant tracking system
boards through their public JSON listing APIs:

| ATS | Seeded companies |
| :-- | :-- |
| Ashby | Supabase, PostHog, n8n, Linear, Sentry, Zapier, Oyster, Andela, Mintlify, Temporal, ClickHouse (Langfuse titles only) |
| Greenhouse | Vercel, GitLab |
| Lever | Toptal |

Each board is one request per run, paced at one request per second, under a
separate 20-board cap. The seed is in `fetchers/fetch_ats_jobs.py`. ATS roles
keep `source='global'` because they use the Global scoring profile; the
`origin` column records `ats:<company>` and the dashboard shows an ATS chip.

These APIs are read-only listing endpoints. J-Search never requests the
`applyUrl`, never opens an application form, and never submits an application.
Every card links to the ATS-hosted posting. Deferred boards (Cal.com, Deel,
Automattic, Hasura, Remote, Neon) are deliberately absent from the seed.

## Hacker News

Hacker News is read through Algolia's public API (`hn.algolia.com`). J-Search
discovers the current monthly “Ask HN: Who is hiring?” thread, fetches its
top-level comments, and stores one parsed snapshot per thread in
`hn_snapshots`. The snapshot is reused for 30 days; a refresh happens only when
that cache is stale on a manual Global run, or when the user calls
`POST /api/hn/refresh`. There is no scheduled or daily polling.

`news.ycombinator.com/robots.txt` asks for `Crawl-delay: 30`. Every HN API
request is gated by the same 30-second interval, and the timestamp is persisted
so a restart does not reset it. Replies, “who wants to be hired” posts and
comments that do not look like job listings are skipped. Each card links to the
first ATS or employer link in the comment, falling back to the HN comment
itself. HN roles keep `source='global'` and use the `hn` origin in the API
payload.


The dashboard footer implements the visible credit. `SOURCE_ATTRIBUTION` in
`fetchers/fetch_config.py` is the machine-readable copy used by tests.

## Retired sources

| Source | Reason for removal |
| :-- | :-- |
| Remotive (API and RSS) | Terms prohibit automated access without written permission; robots disallows `/api/*` |
| Jobspresso | robots disallows query-string feeds (`Disallow: /*?`) and the terms prohibit public display |
| JobServe | The configured RSS endpoint is broken |
| EU Remote | The terms endpoint was unreachable (HTTP 520) and the feed is unreliable |

Removed sources are recorded in `RETIRED_SOURCES` in
`fetchers/fetch_config.py`. Tests assert that none of them appears in a fetch
URL, a parameter row, an RSS feed, or a fetcher module, so a future edit cannot
silently reintroduce one. Existing rows from an older database are not deleted,
but they are not refreshed or fetched again.

## Data handling

- Fetched descriptions are stored locally for scoring and review.
- The SQLite database, generated dashboard, tier profiles, Android keystore,
  and signing properties are gitignored.
- Personal data from CV import is handled separately; see the privacy notes in
  the README.
- Removing a source does not remove its historical rows from an existing local
  database. Delete `data/jsearch.db` if you want a clean rebuild.

## Test fixtures

Committed fixtures are synthetic or minimal. They keep the parser keys and
selectors needed by the tests, plus factual attribution fields such as the
company, title and original URL, but they do not contain full posting text or
contact details. The visibility fixture descriptions are deliberately synthetic
and each is capped at 500 characters.

`tests/test_fixture_policy.py` enforces the cap and rejects email addresses and
phone numbers. `tests/fixtures/visibility/build_from_db.py` writes the same
synthetic output by default; `--full-local` writes the stored descriptions only
under the gitignored `tests/fixtures/visibility/.local/` directory.

Some earlier public commits still contain older fixture copies with longer job
text. This policy applies to the current tree and future fixtures. Removing the
older copies from already-published history would require a history rewrite and
force-push; that is outside this project's normal update flow.
