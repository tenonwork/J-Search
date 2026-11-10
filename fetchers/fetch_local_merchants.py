import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

from .fetch_config import (
    DISCOVERY_MAX_CONSECUTIVE_FAILURES,
    DISCOVERY_QUERY_DELAY_SECONDS,
    expected_discovery_seconds,
)
from .local_common import (
    HEADERS,
    LOCAL_DESCRIPTION_LIMIT,
    LOCAL_LOCATION,
    clean_text,
    is_title_only,
    mark_title_only_teasers,
)

BRIGHTERMONDAY_PAGES = [
    "https://www.brightermonday.co.ke/jobs",
]

JOBSINKENYA_PAGES = [
    "https://www.jobsinkenya.co.ke/",
]

MYJOBMAG_PAGES = [
    "https://www.myjobmag.co.ke/jobs",
]

# BrighterMonday's robots.txt allows /listings/, but its terms prohibit screen
# scraping and data mining without prior written consent. Its detail pages are
# therefore never fetched; every BrighterMonday row stays a title-only teaser.
BRIGHTERMONDAY_DETAIL_ALLOWED = False

# JobsInKenya's robots.txt is permissive, its terms page has no scraping
# restriction, and detail pages are static HTML. These are safe to enrich.
JOBSINKENYA_DETAIL_ALLOWED = True

DETAIL_FETCH_LIMIT = 60
DETAIL_CONCURRENCY = 2
DETAIL_DELAY_SECONDS = 1.0
DETAIL_TIMEOUT = 10
DETAIL_FAILURE_RETRY_SECONDS = 24 * 60 * 60
DETAIL_MAX_ATTEMPTS = 3


def detail_fetch_limit():
    """Per-run detail cap, configurable with JSEARCH_DETAIL_FETCH_LIMIT."""
    try:
        return max(0, int(os.environ.get("JSEARCH_DETAIL_FETCH_LIMIT", DETAIL_FETCH_LIMIT)))
    except (TypeError, ValueError):
        return DETAIL_FETCH_LIMIT


def _format_duration(seconds):
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes = int(seconds // 60)
    remainder = seconds - (minutes * 60)
    if remainder:
        return f"{minutes}m {remainder:.0f}s"
    return f"{minutes}m"


def _scrape_brightermonday():
    """BrighterMonday Kenya - listing titles only (detail fetching is blocked)."""
    jobs = []
    seen = set()
    for page in BRIGHTERMONDAY_PAGES:
        try:
            r = requests.get(page, headers=HEADERS, timeout=20)
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, 'html.parser')
            for a in soup.find_all('a', href=True):
                href = a['href']
                if '/listings/' not in href:
                    continue
                title = clean_text(a.get_text(' '))
                if len(title) < 6:
                    continue
                if not href.startswith('http'):
                    href = 'https://www.brightermonday.co.ke' + href
                if href in seen:
                    continue
                seen.add(href)
                jobs.append({
                    "title": title[:110],
                    "company": "BrighterMonday",
                    "location": LOCAL_LOCATION,
                    "url": href,
                    "desc": title,
                    "teaser": True,
                })
        except Exception as e:
            print("    [BrighterMonday] Failed: " + str(e))
    return jobs


def _scrape_jobsinkenya():
    """JobsInKenya - individual /job/ pages, title-only until detail enrichment."""
    jobs = []
    seen = set()
    for page in JOBSINKENYA_PAGES:
        try:
            r = requests.get(page, headers=HEADERS, timeout=20)
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, 'html.parser')
            for a in soup.find_all('a', href=True):
                href = a['href']
                if '/job/' not in href:
                    continue
                title = clean_text(a.get_text(' '))
                if len(title) < 6:
                    continue
                if not href.startswith('http'):
                    href = 'https://www.jobsinkenya.co.ke' + href
                if href in seen:
                    continue
                seen.add(href)
                jobs.append({
                    "title": title[:110],
                    "company": "JobsInKenya",
                    "location": LOCAL_LOCATION,
                    "url": href,
                    "desc": title,
                    "teaser": True,
                })
        except Exception as e:
            print("    [JobsInKenya] Failed: " + str(e))
    return jobs


def _myjobmag_job(item):
    """One static MyJobMag listing card, or None when it is not a job."""
    link = item.select_one('.mag-b h2 a') or item.select_one('h2 a')
    if link is None:
        return None
    href = link.get('href', '')
    if '/job/' not in href:
        return None
    title = clean_text(link.get_text(' '))
    if len(title) < 6:
        return None
    if not href.startswith('http'):
        href = 'https://www.myjobmag.co.ke' + href
    logo = item.select_one('.job-logo img')
    company = clean_text(logo.get('alt')) if logo is not None else ''
    company = re.sub(r'\s+Kenya$', '', company).strip() or 'MyJobMag'
    desc_node = item.select_one('.job-desc')
    description = clean_text(desc_node.get_text(' ')) if desc_node is not None else ''
    job = {
        "title": title[:110],
        "company": company[:110],
        "location": LOCAL_LOCATION,
        "url": href,
        "desc": (description or title)[:LOCAL_DESCRIPTION_LIMIT],
    }
    if is_title_only(job):
        job['teaser'] = True
    return job


def _scrape_myjobmag():
    """MyJobMag Kenya - static public listing page (checked 2026-11-10)."""
    jobs = []
    seen = set()
    for page in MYJOBMAG_PAGES:
        try:
            r = requests.get(page, headers=HEADERS, timeout=20)
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, 'html.parser')
            for item in soup.select('li.job-list-li'):
                job = _myjobmag_job(item)
                if job is None or job['url'] in seen:
                    continue
                seen.add(job['url'])
                jobs.append(job)
        except Exception as e:
            print("    [MyJobMag] Failed: " + str(e))
    return jobs


def get_myjobmag_jobs():
    """Fetch the extra static board separately so older callers keep their shape."""
    print("  [Local] Searching MyJobMag...")
    jobs = _scrape_myjobmag()
    if jobs:
        print("    [MyJobMag] " + str(len(jobs)) + " listings.")
    return mark_title_only_teasers(jobs)


_DDG_CHALLENGE_MARKERS = (
    "anomaly",
    "unusual traffic",
    "captcha",
    "not a robot",
    "automated requests",
    "challenge-form",
    "bots use duckduckgo",
)


def _ddg_is_challenged(response):
    """True when DuckDuckGo returned a block page rather than search results."""
    if response.status_code in (403, 429, 503):
        return True
    body = str(getattr(response, "text", "") or "").lower()
    return any(marker in body for marker in _DDG_CHALLENGE_MARKERS)


def _scrape_ddg(query):
    """DuckDuckGo HTML search - optional extra source."""
    jobs = []
    try:
        r = requests.post("https://html.duckduckgo.com/html/",
                          data={'q': query}, headers=HEADERS, timeout=15)
        if _ddg_is_challenged(r):
            print('    [Discovery] Challenged or blocked response for "' + query + '".')
            return jobs
        if r.status_code != 200:
            print('    [Discovery] HTTP ' + str(r.status_code) + ' for "' + query + '".')
            return jobs
        soup = BeautifulSoup(r.text, 'html.parser')
        for result in soup.find_all('div', class_='result'):
            a = result.find('a', class_='result__a')
            if not a:
                continue
            title = clean_text(a.get_text(' '))
            href = a.get('href', '')
            if not title or not href:
                continue
            snippet_el = result.find('a', class_='result__snippet')
            snippet = clean_text(snippet_el.get_text(' ')) if snippet_el else title
            jobs.append({
                "title": title[:110],
                "company": "Web search",
                "location": LOCAL_LOCATION,
                "url": href,
                "desc": snippet[:LOCAL_DESCRIPTION_LIMIT],
            })
    except Exception as exc:
        print('    [Discovery] Failed for "' + query + '": ' + str(exc))
    return jobs


def extract_jobsinkenya_description(html):
    """Read the article body from a JobsInKenya detail page."""
    soup = BeautifulSoup(html, 'html.parser')
    for tag in soup(['script', 'style', 'nav', 'header', 'footer', 'form']):
        tag.decompose()
    node = None
    for selector in ('article', '.entry-content', 'main', '#content'):
        node = soup.select_one(selector)
        if node is not None:
            break
    text = clean_text(node.get_text(' ')) if node is not None else ''
    return text[:LOCAL_DESCRIPTION_LIMIT]


def fetch_jobsinkenya_detail(url, timeout=DETAIL_TIMEOUT):
    """Fetch and extract one JobsInKenya detail page."""
    response = requests.get(url, headers=HEADERS, timeout=timeout)
    if response.status_code != 200:
        raise RuntimeError("detail page returned HTTP " + str(response.status_code))
    description = extract_jobsinkenya_description(response.text)
    if not description:
        raise RuntimeError("detail page had no readable description")
    return description


class _DetailSpacer:
    """Share a polite one-second gap between concurrent detail requests."""

    def __init__(self, delay=DETAIL_DELAY_SECONDS):
        self.delay = max(0.0, float(delay))
        self._lock = threading.Lock()
        self._next_at = 0.0

    def wait(self):
        now = time.monotonic()
        with self._lock:
            start = max(now, self._next_at)
            self._next_at = start + self.delay
        if start > now:
            time.sleep(start - now)


def _cache_entry(cache, url):
    entry = (cache or {}).get(url)
    return entry if isinstance(entry, dict) else {}


def _cache_attempts(entry):
    try:
        return max(0, int((entry or {}).get('attempts') or 0))
    except (TypeError, ValueError):
        return 0


def _parse_cache_time(value):
    """Read the SQLite timestamp or the ISO timestamp kept in memory."""
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or '').strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _failure_retry_due(entry, now):
    last_attempt = _parse_cache_time((entry or {}).get('fetched_at'))
    if last_attempt is None:
        return True
    return now >= last_attempt + timedelta(seconds=DETAIL_FAILURE_RETRY_SECONDS)


def _has_stored_description(job, stored):
    description = clean_text((stored or {}).get(job.get('url')))
    if not description:
        return False
    return not is_title_only({'title': job.get('title'), 'desc': description})


def enrich_jobsinkenya_descriptions(
    jobs,
    cache=None,
    stored=None,
    limit=None,
    fetch=None,
    on_result=None,
    delay=DETAIL_DELAY_SECONDS,
    concurrency=DETAIL_CONCURRENCY,
    now=None,
):
    """Fill missing JobsInKenya descriptions without ever dropping a row.

    ``cache`` is the persisted URL cache. A successful URL stays cached
    permanently. A failed URL is eligible again after 24 hours, for at most
    three attempts, after which it is treated as permanent. A failed fetch
    leaves the title as the description and sets ``teaser``.
    """
    cache = cache if isinstance(cache, dict) else {}
    stored = stored if isinstance(stored, dict) else {}
    fetch = fetch or fetch_jobsinkenya_detail
    limit = detail_fetch_limit() if limit is None else max(0, int(limit))
    concurrency = max(1, min(2, int(concurrency or 1)))
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)

    candidates = []
    for job in jobs or []:
        if job.get('company') != 'JobsInKenya':
            if is_title_only(job):
                job['teaser'] = True
            continue
        url = str(job.get('url') or '').strip()
        entry = _cache_entry(cache, url)
        status = str(entry.get('status') or '')
        cached = str(entry.get('description') or '')
        attempts = _cache_attempts(entry)
        if status == 'ok' and cached:
            job['desc'] = cached[:LOCAL_DESCRIPTION_LIMIT]
            job['teaser'] = False
            continue
        if _has_stored_description(job, stored):
            job['desc'] = clean_text(stored[job['url']])[:LOCAL_DESCRIPTION_LIMIT]
            job['teaser'] = False
            continue
        if not is_title_only(job):
            job['teaser'] = False
            continue
        if status == 'failed':
            if attempts >= DETAIL_MAX_ATTEMPTS:
                job['desc'] = job.get('title') or ''
                job['teaser'] = True
                continue
            if not _failure_retry_due(entry, now):
                job['desc'] = job.get('title') or ''
                job['teaser'] = True
                continue
        candidates.append((job, attempts))

    if limit and len(candidates) > limit:
        print(
            "    [JobsInKenya] Detail fetch capped at " + str(limit)
            + " of " + str(len(candidates)) + " missing descriptions."
        )
        candidates = candidates[:limit]

    if candidates:
        spacer = _DetailSpacer(delay)

        def work(item):
            job, attempts = item
            spacer.wait()
            try:
                return job, fetch(job['url']), None, attempts
            except Exception as exc:
                return job, '', exc, attempts

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = [
                executor.submit(work, item) for item in candidates
            ]
            for future in as_completed(futures):
                job, description, error, attempts = future.result()
                url = job.get('url', '')
                description = clean_text(description)[:LOCAL_DESCRIPTION_LIMIT]
                next_attempts = attempts + 1
                if description:
                    job['desc'] = description
                    job['teaser'] = False
                    cache[url] = {
                        'status': 'ok',
                        'description': description,
                        'attempts': next_attempts,
                        'fetched_at': now.isoformat(timespec='seconds'),
                    }
                    if on_result:
                        on_result(url, description, 'ok')
                else:
                    job['desc'] = job.get('title') or ''
                    job['teaser'] = True
                    cache[url] = {
                        'status': 'failed',
                        'description': '',
                        'attempts': next_attempts,
                        'fetched_at': now.isoformat(timespec='seconds'),
                    }
                    if on_result:
                        on_result(url, '', 'failed')
                    if next_attempts >= DETAIL_MAX_ATTEMPTS:
                        print(
                            "    [JobsInKenya] Detail fetch failed permanently after "
                            + str(next_attempts) + " attempts: " + url
                        )
                    elif error:
                        print(
                            "    [JobsInKenya] Detail fetch failed for "
                            + url + ": " + str(error)
                        )

    return mark_title_only_teasers(jobs)


def get_local_board_jobs(queries=None, discovery_delay=None,
                         max_consecutive_failures=None):
    """Fetch local job-board listings plus optional user-defined web searches."""
    queries = [str(query).strip() for query in (queries or []) if str(query).strip()]
    print("  [Local] Searching local job boards...")

    seen_urls = set()
    local_listings = []

    def add(jobs):
        for job in jobs:
            if job['url'] in seen_urls:
                continue
            seen_urls.add(job['url'])
            local_listings.append(job)

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {
            executor.submit(_scrape_brightermonday): "BrighterMonday",
            executor.submit(_scrape_jobsinkenya): "JobsInKenya",
        }
        for future in as_completed(futures):
            name = futures[future]
            try:
                jobs = future.result()
                if jobs:
                    print("    [" + name + "] " + str(len(jobs)) + " listings.")
                add(jobs)
            except Exception as e:
                print("    [" + name + "] Error: " + str(e))

    try:
        delay = (DISCOVERY_QUERY_DELAY_SECONDS if discovery_delay is None
                 else float(discovery_delay))
    except (TypeError, ValueError):
        delay = DISCOVERY_QUERY_DELAY_SECONDS
    delay = max(0.0, delay)
    try:
        max_failures = int(
            max_consecutive_failures
            if max_consecutive_failures is not None
            else DISCOVERY_MAX_CONSECUTIVE_FAILURES
        )
    except (TypeError, ValueError):
        max_failures = DISCOVERY_MAX_CONSECUTIVE_FAILURES
    max_failures = max(1, max_failures)

    ran = 0
    skipped = 0
    if queries:
        expected = expected_discovery_seconds(len(queries), delay)
        print(
            "  [Local] Discovery: " + str(len(queries)) + " queries, "
            + f"{delay:g}s between queries; expected wait "
            + _format_duration(expected) + "."
        )
        consecutive_failures = 0
        for index, query in enumerate(queries):
            if index:
                time.sleep(delay)
            ran += 1
            try:
                found = _scrape_ddg(query)
            except Exception as exc:
                print('    [Discovery] Query failed: ' + str(exc))
                found = []
            if found:
                add(found)
                consecutive_failures = 0
                continue
            consecutive_failures += 1
            if consecutive_failures >= max_failures:
                skipped = len(queries) - ran
                print(
                    "    [Discovery] Stopped after "
                    + str(consecutive_failures)
                    + " consecutive challenged, blocked or empty responses."
                )
                break
    print(
        "  [Local] Discovery searches: " + str(ran) + " ran, "
        + str(skipped) + " skipped."
    )

    print("  [Local] Found " + str(len(local_listings)) + " local postings.")
    return mark_title_only_teasers(local_listings)
