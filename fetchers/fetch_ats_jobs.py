"""Read public ATS job boards for a fixed seed of companies.

Every board is a public JSON endpoint. The fetcher never opens an application
page: it reads the listing API, stores the returned description, and links the
card to the ATS-hosted posting. ATS jobs stay ``source='global'`` so they share
the Global scoring profile; ``origin`` records the company board separately.

Requests are sequential and paced at one per second, with their own board cap.
The Global API plan's 44-request budget is not touched.
"""

import html
import re
import threading
import time
from datetime import datetime, timezone

import requests

from .fetch_config import USER_AGENT
from .fetch_report import SourceReport


REQUEST_TIMEOUT = 25
REQUEST_INTERVAL_SECONDS = 1.0
MAX_BOARDS_PER_RUN = 20

# Providers are limited to their documented public job-board endpoints.
_PROVIDER_URLS = {
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{token}",
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{token}?mode=json",
}

# Verified against each public API on 2026-11-10. Deferred boards (Cal.com,
# Deel, Automattic, Hasura, Remote, Neon) are intentionally absent. ClickHouse
# is large, so only its Langfuse-titled roles are kept.
ATS_BOARDS = [
    {"company": "Supabase", "provider": "ashby", "token": "supabase"},
    {"company": "PostHog", "provider": "ashby", "token": "posthog"},
    {"company": "n8n", "provider": "ashby", "token": "n8n"},
    {"company": "Linear", "provider": "ashby", "token": "linear"},
    {"company": "Vercel", "provider": "greenhouse", "token": "vercel"},
    {"company": "Sentry", "provider": "ashby", "token": "sentry"},
    {"company": "GitLab", "provider": "greenhouse", "token": "gitlab"},
    {"company": "Zapier", "provider": "ashby", "token": "zapier"},
    {"company": "Oyster", "provider": "ashby", "token": "oyster"},
    {"company": "Andela", "provider": "ashby", "token": "andela"},
    {"company": "Toptal", "provider": "lever", "token": "toptal"},
    {"company": "Mintlify", "provider": "ashby", "token": "mintlify"},
    {"company": "Temporal", "provider": "ashby", "token": "temporal"},
    {
        "company": "ClickHouse",
        "provider": "ashby",
        "token": "clickhouse",
        "title_filter": "Langfuse",
    },
]

ATS_ORIGIN_LABELS = {
    origin: board["company"]
    for board, origin in (
        (board, "ats:" + re.sub(r"[^a-z0-9]+", "-", board["company"].lower()).strip("-"))
        for board in ATS_BOARDS
    )
}

HEADERS = {"User-Agent": USER_AGENT}
_TAGS = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")
_pace_lock = threading.Lock()
_last_request = [0.0]


def board_origin(board):
    slug = re.sub(r"[^a-z0-9]+", "-", str(board.get("company") or "").lower())
    return "ats:" + slug.strip("-")


def origin_label(origin):
    """Display name for an ATS origin, or an empty string for other sources."""
    return ATS_ORIGIN_LABELS.get(str(origin or ""), "")


def _pace():
    """Keep ATS requests at least one second apart across threads."""
    with _pace_lock:
        now = time.monotonic()
        wait = REQUEST_INTERVAL_SECONDS - (now - _last_request[0])
        if wait > 0:
            time.sleep(wait)
        _last_request[0] = time.monotonic()


def _strip_html(value):
    """Decode one or two layers of escaped HTML, then remove tags."""
    text = str(value or "")
    for _ in range(2):
        decoded = html.unescape(text)
        if decoded == text:
            break
        text = decoded
    text = _TAGS.sub(" ", text)
    return _SPACE.sub(" ", html.unescape(text)).strip()


def _as_iso(value):
    """Parse an ATS timestamp (ISO string or epoch ms/seconds) into UTC ISO."""
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 1_000_000_000_000:
            seconds /= 1000.0
        parsed = datetime.fromtimestamp(seconds, tz=timezone.utc)
    else:
        text = str(value).strip()
        if not text:
            return ""
        if text.isdigit():
            return _as_iso(int(text))
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _location(value):
    text = str(value or "").strip()
    if not text:
        return "Remote (Worldwide)"
    if text.lower().startswith("remote"):
        return text
    return "Remote (" + text + ")"


def _job(company, origin, title, location, url, description,
         posted_at='', expires_at=''):
    return {
        "title": str(title or "Untitled Role").strip() or "Untitled Role",
        "company": company,
        "location": _location(location),
        "url": url or "#",
        "desc": _strip_html(description),
        "origin": origin,
        "posted_at": _as_iso(posted_at),
        "expires_at": _as_iso(expires_at),
    }


def _ashby_jobs(payload, company, origin):
    jobs = []
    for item in (payload.get("jobs") if isinstance(payload, dict) else []) or []:
        if not isinstance(item, dict) or item.get("isListed") is False:
            continue
        jobs.append(_job(
            company,
            origin,
            item.get("title"),
            item.get("location"),
            item.get("jobUrl") or item.get("applyUrl"),
            item.get("descriptionHtml") or item.get("descriptionPlain"),
            item.get("publishedAt"),
            item.get("expiresAt") or item.get("expireAt"),
        ))
    return jobs


def _greenhouse_jobs(payload, company, origin):
    jobs = []
    for item in (payload.get("jobs") if isinstance(payload, dict) else []) or []:
        if not isinstance(item, dict):
            continue
        location = item.get("location")
        if isinstance(location, dict):
            location = location.get("name")
        jobs.append(_job(
            company,
            origin,
            item.get("title"),
            location,
            item.get("absolute_url"),
            item.get("content"),
            item.get("first_published") or item.get("updated_at"),
            item.get("application_deadline"),
        ))
    return jobs


def _lever_jobs(payload, company, origin):
    if isinstance(payload, dict):
        items = payload.get("postings") or payload.get("jobs") or []
    else:
        items = payload or []
    jobs = []
    for item in items:
        if not isinstance(item, dict):
            continue
        categories = item.get("categories") or {}
        location = categories.get("location")
        if not location:
            location = ", ".join(
                str(place) for place in categories.get("allLocations") or []
                if place
            )
        description = item.get("descriptionPlain") or _strip_html(
            item.get("descriptionHtml") or item.get("description")
        )
        additional = item.get("additionalPlain") or ""
        if additional:
            description = (description + " " + additional).strip()
        jobs.append(_job(
            company,
            origin,
            item.get("text") or item.get("title"),
            location,
            item.get("hostedUrl") or item.get("applyUrl"),
            description,
            item.get("createdAt"),
        ))
    return jobs


_PARSERS = {
    "ashby": _ashby_jobs,
    "greenhouse": _greenhouse_jobs,
    "lever": _lever_jobs,
}


def _fetch_board(board, requester=None, report=None, pace=True):
    """Fetch and map one ATS board. Unknown providers fail loudly."""
    requester = requester or requests
    company = board.get("company") or board.get("token") or "Unknown"
    origin = board_origin(board)
    report = report or SourceReport(origin)
    provider = str(board.get("provider") or "").lower()
    template = _PROVIDER_URLS.get(provider)
    parser = _PARSERS.get(provider)
    if not template or not parser:
        report.fail("unsupported provider: " + provider)
        return []

    if pace:
        _pace()
    url = template.format(token=board.get("token"))
    try:
        response = requester.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        if response is None:
            report.fail("no response")
            return []
        if response.status_code != 200:
            report.fail("HTTP " + str(response.status_code))
            return []
        try:
            payload = response.json()
        except ValueError as exc:
            report.fail(exc)
            return []
        jobs = parser(payload, company, origin)
        report.add(len(jobs))
        title_filter = str(board.get("title_filter") or "").strip().lower()
        if title_filter:
            jobs = [
                job for job in jobs
                if title_filter in str(job.get("title") or "").lower()
            ]
        return jobs
    except Exception as exc:
        report.fail(exc)
        print(f"  [ATS][{company}] Failed: {exc}")
        return []


def get_ats_jobs(return_stats=False):
    """Fetch every configured board sequentially, one request per second."""
    boards = ATS_BOARDS[:MAX_BOARDS_PER_RUN]
    print(
        "  [ATS] Fetching company ATS boards: "
        + str(len(boards)) + " / cap " + str(MAX_BOARDS_PER_RUN)
        + f"; {REQUEST_INTERVAL_SECONDS:.1f}s between requests."
    )
    reports = {}
    all_jobs = []
    for board in boards:
        origin = board_origin(board)
        report = SourceReport(origin)
        try:
            jobs = _fetch_board(board, report=report)
        except Exception as exc:
            report.fail(exc)
            jobs = []
        reports[origin] = report.as_dict()
        if jobs:
            print(
                "  [ATS][" + board.get("company", origin) + "] Retrieved "
                + str(len(jobs)) + " postings."
            )
        all_jobs.extend(jobs)

    print("  [ATS] Unique postings: " + str(len(all_jobs)) + ".")
    if return_stats:
        return all_jobs, reports
    return all_jobs
