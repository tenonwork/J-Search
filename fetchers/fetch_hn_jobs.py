"""Hacker News "Who is hiring?" monthly snapshot cache.

The monthly thread is read through Algolia's public HN API. A parsed snapshot
is stored once per thread and reused by later runs. A new thread is fetched
only when the cache is older than 30 days, or when a manual refresh is asked
for. HN's robots.txt asks for a 30-second crawl delay, so every API request is
gated by the same interval.

Top-level comments only are treated as listings. Replies, "who wants to be
hired" posts, and comments that do not look like a job post are skipped. The
original HN comment is the fallback link because this module never opens an
application page.
"""

import argparse
import html
import re
import threading
import time
from datetime import datetime, timezone
from math import ceil

import requests
from bs4 import BeautifulSoup

from app import db
from .fetch_config import USER_AGENT


HN_ORIGIN = "hn"
HN_LABEL = "Hacker News"
HN_CRAWL_DELAY_SECONDS = 30
HN_CACHE_MAX_AGE_DAYS = 30
HN_DESCRIPTION_LIMIT = 12000
HN_MAX_PAGES = 5
HN_PAGE_SIZE = 1000

ALGOLIA_SEARCH_URL = "https://hn.algolia.com/api/v1/search"
ALGOLIA_BY_DATE_URL = "https://hn.algolia.com/api/v1/search_by_date"
THREAD_QUERY = "Who is hiring"
LAST_REQUEST_SETTING = "hn_last_request_at"

HEADERS = {"User-Agent": USER_AGENT}
_SPACE_RE = re.compile(r"\s+")
_URL_RE = re.compile(r"^https?://", re.I)
_crawl_lock = threading.Lock()
_ROLE_RE = re.compile(
    r"\b(engineer|developer|dev|programmer|designer|scientist|manager|"
    r"architect|analyst|devops|sre|researcher|product|marketing|sales|"
    r"recruiter|director|lead|support|writer|editor|operations|finance|"
    r"accountant|consultant|full[- ]stack|frontend|backend|data)\b",
    re.I,
)
_GENERIC_RE = re.compile(
    r"^(?:full[- ]?time|part[- ]?time|contract|paid|remote|onsite|hybrid|"
    r"worldwide|anywhere|salary|equity|apply|location)\b",
    re.I,
)
_CANDIDATE_RE = re.compile(
    r"^(?:i['’]m\b|i am\b|location\s*:|who wants to be hired)", re.I,
)
_JOB_LINK_HINTS = (
    "ashbyhq.com", "greenhouse.io", "lever.co", "workable.com",
    "jobs.", "careers", "apply",
)


def origin_label(origin):
    return HN_LABEL if str(origin or "") == HN_ORIGIN else ""


def _now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _wait_for_crawl_delay():
    """Persist the last request time and sleep until the 30s window passes."""
    with _crawl_lock:
        try:
            last = float(db.get_setting(LAST_REQUEST_SETTING) or 0)
        except (TypeError, ValueError):
            last = 0.0
        wait = HN_CRAWL_DELAY_SECONDS - (time.time() - last)
        if wait > 0:
            print(f"  [HN] Crawl-delay: waiting {ceil(wait)}s before the next request.")
            time.sleep(wait)
        db.set_setting(LAST_REQUEST_SETTING, time.time())


def _get_json(url, params, requester=None):
    requester = requester or requests
    _wait_for_crawl_delay()
    response = requester.get(
        url, params=params, headers=HEADERS, timeout=30,
    )
    if response is None:
        raise RuntimeError("no response")
    if response.status_code != 200:
        raise RuntimeError("HTTP " + str(response.status_code))
    try:
        return response.json()
    except ValueError as exc:
        raise RuntimeError("invalid JSON: " + str(exc))


def _latest_thread(requester=None):
    payload = _get_json(
        ALGOLIA_BY_DATE_URL,
        {
            "tags": "story,author_whoishiring",
            "query": THREAD_QUERY,
            "hitsPerPage": 30,
        },
        requester,
    )
    for hit in payload.get("hits") or []:
        title = str(hit.get("title") or "").strip()
        if "who is hiring" not in title.lower():
            continue
        if "wants to be hired" in title.lower():
            continue
        thread_id = str(hit.get("objectID") or "").strip()
        if thread_id:
            return {
                "id": thread_id,
                "title": title,
                "created_at": hit.get("created_at") or "",
            }
    raise RuntimeError("No Who is hiring thread found")


def _fetch_comments(thread_id, requester=None):
    hits = []
    pages = 1
    for page in range(HN_MAX_PAGES):
        payload = _get_json(
            ALGOLIA_SEARCH_URL,
            {
                "tags": f"comment,story_{thread_id}",
                "hitsPerPage": HN_PAGE_SIZE,
                "page": page,
            },
            requester,
        )
        batch = payload.get("hits") or []
        hits.extend(batch)
        if page == 0:
            pages = min(HN_MAX_PAGES, int(payload.get("nbPages") or 1))
        if page + 1 >= pages or not batch:
            break
    return hits


def _comment_text(raw_html):
    """Turn HN comment HTML into readable text with paragraph breaks."""
    soup = BeautifulSoup(raw_html or "", "html.parser")
    for tag in soup.find_all(["p", "br"]):
        tag.insert_before("\n")
    text = soup.get_text(" ")
    lines = []
    for line in text.splitlines():
        line = _SPACE_RE.sub(" ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _comment_links(raw_html):
    soup = BeautifulSoup(raw_html or "", "html.parser")
    links = []
    for anchor in soup.find_all("a", href=True):
        href = html.unescape(anchor["href"]).strip()
        if href.startswith("item?id="):
            href = "https://news.ycombinator.com/" + href
        if not href.startswith("http"):
            continue
        if "news.ycombinator.com" in href or "hn.algolia.com" in href:
            continue
        if href not in links:
            links.append(href)
    return links


def _pick_url(raw_html, comment_id):
    links = _comment_links(raw_html)
    for href in links:
        if any(hint in href.lower() for hint in _JOB_LINK_HINTS):
            return href
    for href in links:
        if "linkedin.com" in href.lower():
            continue
        return href
    return f"https://news.ycombinator.com/item?id={comment_id}"


def _looks_like_job(first_line, text):
    first = (first_line or "").strip()
    lowered = first.lower()
    if not first or first in (".", "-", "|"):
        return False
    if _CANDIDATE_RE.search(first):
        return False
    if "|" in first:
        return True
    if _ROLE_RE.search(first):
        return True
    head = (text or "")[:600]
    return "hiring" in head.lower() and _ROLE_RE.search(head) is not None


def _clean_part(value):
    return _SPACE_RE.sub(" ", str(value or "")).strip(" \t-|:,")


def _looks_like_place(value):
    value = _clean_part(value)
    if not value or len(value) > 90:
        return False
    if _GENERIC_RE.search(value) or "$" in value or _URL_RE.match(value):
        return False
    return re.search(r"[A-Za-z]", value) is not None


def _body_role(text):
    """Find an explicit role line when the pipe header only names the company."""
    for raw_line in (text or "").splitlines()[1:40]:
        line = raw_line.strip()
        if not line:
            continue
        labelled = bool(re.match(
            r"^(?:>>|>|[-*]\s|roles?\s*:|hiring\s*:|open roles?\s*:|"
            r"positions?\s*:|jobs?\s*:)",
            line,
            re.I,
        ))
        has_pipe = "|" in line
        if not (labelled or has_pipe):
            if len(line) > 60 or line.endswith("."):
                continue
        candidate = re.sub(
            r"^(?:>>|>|[-*]\s*|roles?\s*:|hiring\s*:|open roles?\s*:|"
            r"positions?\s*:|jobs?\s*:)\s*",
            "",
            line,
            flags=re.I,
        )
        candidate = re.split(r"\s*\|\s*", candidate)[0]
        candidate = _clean_part(candidate)
        if not candidate or len(candidate) > 100:
            continue
        if _GENERIC_RE.search(candidate) or _CANDIDATE_RE.search(candidate):
            continue
        if _ROLE_RE.search(candidate):
            return candidate
    return ""


def _parse_header(first_line):
    parts = [
        _clean_part(part) for part in re.split(r"\s*\|\s*", first_line or "")
    ]
    parts = [part for part in parts if part and not _URL_RE.match(part)]
    if not parts:
        return "HN comment", "HN job post", "", ""

    company = parts[0] if len(parts) > 1 else "HN comment"
    role = ""
    for part in parts[1:]:
        if _ROLE_RE.search(part) and not _GENERIC_RE.search(part):
            role = part
            break
    if not role:
        role = next(
            (part for part in parts[1:] if not _GENERIC_RE.search(part)),
            parts[0] if len(parts) == 1 else "HN job post",
        )

    location = next(
        (
            part for part in parts[1:]
            if part != role
            and re.search(r"\b(remote|onsite|hybrid|worldwide|anywhere)\b", part, re.I)
        ),
        "",
    )
    onsite = next(
        (part for part in parts if re.search(r"\bonsite\b|\bhybrid\b", part, re.I)),
        "",
    )
    if not location:
        location = next(
            (
                part for part in parts[1:]
                if part != role and _looks_like_place(part)
            ),
            "",
        )
    if onsite and onsite.lower() not in location.lower():
        location = (location + " · " + onsite).strip(" ·")

    company = _SPACE_RE.sub(" ", company)[:120] or "HN comment"
    role = _SPACE_RE.sub(" ", role)[:160] or "HN job post"
    return company, role, location[:120], onsite


def _location(value):
    text = _clean_part(value)
    if not text:
        return "Remote (per HN post)"
    if re.search(r"\b(remote|onsite|hybrid|worldwide|anywhere)\b", text, re.I):
        return text
    return "Remote (" + text + ")"


def parse_comment(hit, thread_id):
    """Map one top-level HN comment to a job dict, or None when it is noise."""
    raw = hit.get("comment_text") or ""
    text = _comment_text(raw)
    lines = text.splitlines()
    first = lines[0] if lines else ""
    if not _looks_like_job(first, text):
        return None
    company, title, location, _onsite = _parse_header(first)
    if not _ROLE_RE.search(title) or title.casefold() == company.casefold():
        body_role = _body_role(text)
        if body_role:
            title = body_role
    comment_id = str(hit.get("objectID") or "").strip()
    return {
        "title": title,
        "company": company,
        "location": _location(location),
        "url": _pick_url(raw, comment_id),
        "desc": text[:HN_DESCRIPTION_LIMIT],
        "origin": HN_ORIGIN,
        "posted_at": str(hit.get("created_at") or ""),
        "expires_at": "",
    }


def cache_is_fresh(snapshot):
    fetched_at = str(snapshot.get("fetched_at") or "")
    try:
        parsed = datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - parsed).total_seconds()
    return age < HN_CACHE_MAX_AGE_DAYS * 86400


def refresh_hn_snapshot(requester=None):
    """Fetch the latest monthly thread and replace its cached snapshot."""
    thread = _latest_thread(requester)
    hits = _fetch_comments(thread["id"], requester)
    jobs = []
    seen = set()
    top_level = 0
    for hit in hits:
        if str(hit.get("parent_id")) != str(thread["id"]):
            continue
        top_level += 1
        job = parse_comment(hit, thread["id"])
        if not job or job["url"] in seen:
            continue
        seen.add(job["url"])
        jobs.append(job)

    fetched_at = _now_iso()
    thread_url = "https://news.ycombinator.com/item?id=" + thread["id"]
    db.save_hn_snapshot(
        thread["id"], thread["title"], thread_url, jobs, fetched_at,
    )
    print(
        "  [HN] Snapshot " + thread["title"] + ": "
        + str(len(jobs)) + " roles from " + str(top_level) + " top-level comments."
    )
    return {
        "thread_id": thread["id"],
        "title": thread["title"],
        "thread_url": thread_url,
        "fetched_at": fetched_at,
        "jobs": jobs,
        "fetched": top_level,
    }


def get_hn_jobs(return_stats=False, refresh=False, requester=None):
    """Return cached HN roles, refreshing only when stale or asked to."""
    snapshot = db.get_hn_snapshot()
    stats = {"source": HN_ORIGIN, "fetched": 0, "error": ""}
    if snapshot and not refresh and cache_is_fresh(snapshot):
        jobs = snapshot.get("jobs") or []
        stats["fetched"] = len(jobs)
        print(
            "  [HN] Using cached snapshot " + str(snapshot.get("title") or "")
            + " (" + str(len(jobs)) + " roles, fetched "
            + str(snapshot.get("fetched_at") or "") + ")."
        )
        return (jobs, {HN_ORIGIN: stats}) if return_stats else jobs

    try:
        result = refresh_hn_snapshot(requester)
        jobs = result["jobs"]
        stats["fetched"] = result["fetched"]
    except Exception as exc:
        stats["error"] = str(exc)
        if snapshot and snapshot.get("jobs"):
            jobs = snapshot["jobs"]
            stats["fetched"] = len(jobs)
            print("[HN] Refresh failed; using the cached snapshot:", exc)
        else:
            jobs = []
            print("[HN] Refresh failed with no cached snapshot:", exc)
    return (jobs, {HN_ORIGIN: stats}) if return_stats else jobs


def main():
    parser = argparse.ArgumentParser(description="Refresh the HN hiring snapshot.")
    parser.add_argument(
        "--refresh", action="store_true",
        help="fetch the latest monthly thread even when the cache is fresh",
    )
    args = parser.parse_args()
    if args.refresh:
        result = refresh_hn_snapshot()
        print(
            "Stored " + str(len(result["jobs"])) + " roles for "
            + result["thread_id"] + "."
        )
        return
    jobs = get_hn_jobs()
    print("HN roles available: " + str(len(jobs)) + ".")


if __name__ == "__main__":
    main()
