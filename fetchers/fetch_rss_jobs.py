import re
import feedparser
import requests
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from .fetch_config import USER_AGENT
from .fetch_report import SourceReport

# RSS summaries shorter than this are teasers, not full descriptions.
TEASER_DESCRIPTION_LIMIT = 400

# The old 30-entry cap hid most of the 102-item full-stack feed. Keep a high
# ceiling so a category can return its full current page without truncation.
MAX_ENTRIES_PER_FEED = 200

_TITLE_NOISE = re.compile(
    r"\b(?:nurse|therapist|internship|werkstudent|sales|account executive)\b",
    re.IGNORECASE,
)
_HOW_TO = re.compile(r"\bhow to\b", re.IGNORECASE)

HEADERS = {
    "User-Agent": USER_AGENT,
}


# Verified against weworkremotely.com on 2026-11-10. Each URL is the official
# category feed advertised by the matching category page.
RSS_FEEDS = [
    ("WeWorkRemotely", "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss"),
    ("WeWorkRemotely", "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss"),
    ("WeWorkRemotely", "https://weworkremotely.com/categories/remote-front-end-programming-jobs.rss"),
    ("WeWorkRemotely", "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss"),
]


def _clean_html(text):
    if not text:
        return ""
    # Basic cleanup
    import re
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def parse_feed_date(value):
    """Parse an RSS date into a UTC ISO string, or return an empty string."""
    if not value:
        return ""
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return ""
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except (TypeError, ValueError):
                return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _entry_location(entry):
    """Use the feed's structured region, falling back to country/state."""
    region = str(entry.get("region") or "").strip()
    country = str(entry.get("country") or "").strip()
    state = str(entry.get("state") or "").strip()
    if region:
        label = region
    elif country:
        label = country + (", " + state if state else "")
    else:
        label = state or "Remote"
    return "Remote (" + label + ")"


def _entry_company_title(entry, source_name):
    title = str(entry.get("title") or "Untitled Role").strip()
    company = str(entry.get("author") or entry.get("dc_creator") or "").strip()
    if ":" in title:
        possible_company, possible_title = title.split(":", 1)
        possible_company = possible_company.strip()
        possible_title = possible_title.strip()
        if possible_company and possible_title:
            company, title = possible_company, possible_title
    return title, company or source_name


def _entry_description(entry):
    summary = entry.get("summary") or entry.get("description") or ""
    if not summary and entry.get("content"):
        content = entry.get("content")
        if isinstance(content, list) and content:
            summary = content[0].get("value", "")
    return _clean_html(summary)


def _fetch_feed(source_name, feed_url, report=None):
    report = report or SourceReport(source_name.lower().replace(" ", ""))
    try:
        response = requests.get(feed_url, headers=HEADERS, timeout=15)
        if response.status_code != 200:
            report.fail("HTTP " + str(response.status_code))
            return []
        feed = feedparser.parse(response.content)
        report.add(len(feed.entries))
        if not feed.entries and getattr(feed, "bozo", False):
            report.fail(getattr(feed, "bozo_exception", "unparseable feed"))
        jobs = []
        for entry in feed.entries[:MAX_ENTRIES_PER_FEED]:
            title, company = _entry_company_title(entry, source_name)
            link = entry.get("link") or entry.get("guid") or "#"
            desc = _entry_description(entry)
            posted_at = parse_feed_date(
                entry.get("published") or entry.get("updated")
            )
            expires_at = parse_feed_date(entry.get("expires_at"))
            jobs.append({
                "title": title,
                "company": company,
                "location": _entry_location(entry),
                "url": link,
                "desc": desc,
                "teaser": len(desc) < TEASER_DESCRIPTION_LIMIT,
                "origin": source_name.lower().replace(" ", ""),
                "posted_at": posted_at,
                "expires_at": expires_at,
            })
        return jobs
    except Exception as e:
        report.fail(e)
        print(f"  [RSS][{source_name}] Failed: {e}")
        return []


def get_rss_remote_jobs(return_stats=False):
    """Fetch the retained RSS category feeds and deduplicate across them."""
    print("  [RSS Jobs] Fetching from RSS feeds...")

    report = SourceReport("weworkremotely")
    all_jobs = []
    seen = set()
    for name, url in RSS_FEEDS:
        try:
            jobs = _fetch_feed(name, url, report)
        except Exception as e:
            report.fail(e)
            print(f"  [RSS Jobs][{name}] Error: {e}")
            continue
        if jobs:
            print(f"  [RSS Jobs][{name}] Retrieved {len(jobs)} postings.")
        for job in jobs:
            if job["url"] in seen:
                continue
            seen.add(job["url"])
            all_jobs.append(job)

    print(f"  [RSS Jobs] Unique postings: {len(all_jobs)}.")
    if return_stats:
        return all_jobs, {report.source: report.as_dict()}
    return all_jobs


def is_global_noise(job):
    """Drop blog posts and titles that are not software roles.

    Nurse, sales and internship titles show up on the retained boards, so those
    are checked everywhere. How-to articles are not job postings.
    """
    title = job.get('title') or ''
    return _HOW_TO.search(title) is not None or _TITLE_NOISE.search(title) is not None


def without_global_noise(jobs):
    return [job for job in jobs if not is_global_noise(job)]
