"""Central configuration for every parameterised global job fetch.

Rows are ``(source, parameter, value)``. Fetcher code reads these rows instead
of hard-coding queries, so adding or removing a search is an edit in one place.
Only parameters that the source's public API actually documents are listed.
Anything the boards do not support is kept in ``SKIPPED_FETCH_PARAMETERS`` with
the reason, so a run can report the omission without guessing a slug or tag.

Local scraping parameters live in :mod:`fetchers.fetch_local_merchants`; this
module only covers the global API/RSS-style feeds.
"""

import json
import threading
import time
from collections import Counter

import requests

USER_AGENT = (
    "J-Search/1.0 (+https://github.com/tenonwork/J-Search; "
    "personal job-search pipeline)"
)

DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json, text/plain, */*",
}

SOURCE_URLS = {
    "workingnomads": "https://www.workingnomads.com/api/exposed_jobs/",
    "jobicy": "https://jobicy.com/api/jobs",
    "himalayas": "https://himalayas.app/jobs/api/search",
    "remoteok": "https://remoteok.com/api",
}

# Sources kept by the retention policy. Names and home-page links are shown in
# the dashboard footer so every listing has visible attribution and a link back.
SOURCE_ATTRIBUTION = {
    "workingnomads": {
        "name": "Working Nomads",
        "url": "https://www.workingnomads.com/",
        "credit": "Listing data via Working Nomads",
    },
    "jobicy": {
        "name": "Jobicy",
        "url": "https://jobicy.com/",
        "credit": "Listing data via Jobicy; every card links to the original posting",
    },
    "himalayas": {
        "name": "Himalayas",
        "url": "https://himalayas.app/",
        "credit": "Listing data via Himalayas; apply links use the supplied applicationLink",
    },
    "remoteok": {
        "name": "Remote OK",
        "url": "https://remoteok.com/",
        "credit": "Listing data via Remote OK; link back to Remote OK when sharing",
    },
    "weworkremotely": {
        "name": "We Work Remotely",
        "url": "https://weworkremotely.com/",
        "credit": "Listing data via We Work Remotely",
    },
    "hn": {
        "name": "Hacker News",
        "url": "https://news.ycombinator.com/",
        "credit": "Who is hiring threads via Hacker News and the public Algolia API",
    },
}

# Removed under the Stage 2 retention policy. Kept here as machine-readable
# documentation so a fetch path cannot quietly reintroduce them.
RETIRED_SOURCES = {
    "remotive": "Terms prohibit automated access without permission; robots disallow /api/*",
    "jobspresso": "robots disallow query-string feeds and terms prohibit public display",
    "jobserve": "configured RSS endpoint is broken",
    "eu-remote": "terms are unreachable (HTTP 520) and the feed is unreliable",
}

REQUEST_TIMEOUT = 20
REQUEST_DELAY_SECONDS = 0.5
RETRY_BACKOFF_SECONDS = 1.5
MAX_RETRIES = 1
RETRY_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

# Planned worst case from the rows below is 44 requests. The extra headroom
# lets a retry run without silently dropping the tail of a source.
MAX_REQUESTS_PER_RUN = 60
MAX_REQUESTS_PER_SOURCE = 25

# Himalayas returns 20 jobs per page. Keep the original two-page depth for the
# two original searches; broadened searches need one page to stay polite.
DEFAULT_HIMALAYAS_PAGES = 1
HIMALAYAS_PAGES = {
    "software engineer": 2,
    "machine learning": 2,
}

FETCH_PARAMETERS = (
    # Himalayas q= (existing searches first, then the profile union).
    ("himalayas", "q", "software engineer"),
    ("himalayas", "q", "machine learning"),
    ("himalayas", "q", "full stack"),
    ("himalayas", "q", "typescript"),
    ("himalayas", "q", "react native"),
    ("himalayas", "q", "supabase"),
    ("himalayas", "q", "integration engineer"),
    ("himalayas", "q", "technical support"),
    ("himalayas", "q", "it support"),
    ("himalayas", "q", "sysadmin"),
    ("himalayas", "q", "devops"),
    ("himalayas", "q", "solutions engineer"),
    ("himalayas", "q", "implementation engineer"),
    ("himalayas", "q", "automation engineer"),
    ("himalayas", "q", "instructor"),
    ("himalayas", "q", "technical trainer"),
    ("himalayas", "q", "coding instructor"),
    # RemoteOK tag= (tags verified against the live API on 2026-11-10).
    ("remoteok", "tag", "dev"),
    ("remoteok", "tag", "ai"),
    ("remoteok", "tag", "full-stack"),
    ("remoteok", "tag", "typescript"),
    ("remoteok", "tag", "react"),
    ("remoteok", "tag", "support"),
    ("remoteok", "tag", "devops"),
    ("remoteok", "tag", "instructor"),
    ("remoteok", "tag", "education"),
    # Jobicy count/tag= (the documented public /api/jobs filters).
    ("jobicy", "count", "50"),
    ("jobicy", "tag", "full stack"),
    ("jobicy", "tag", "typescript"),
    ("jobicy", "tag", "react native"),
    ("jobicy", "tag", "supabase"),
    ("jobicy", "tag", "integration engineer"),
    ("jobicy", "tag", "technical support"),
    ("jobicy", "tag", "sysadmin"),
    ("jobicy", "tag", "devops"),
    ("jobicy", "tag", "solutions engineer"),
    # "implementation engineer" returned HTTP 400; the documented keyword tag
    # form "implementation" returns results and covers the same family.
    ("jobicy", "tag", "implementation"),
    ("jobicy", "tag", "automation engineer"),
    ("jobicy", "tag", "instructor"),
    ("jobicy", "tag", "technical trainer"),
    ("jobicy", "tag", "coding instructor"),
)

SKIPPED_FETCH_PARAMETERS = (
    (
        "remoteok",
        "tag",
        "react-native",
        "live API returned only the legal banner; the supported tag is react",
    ),
    (
        "remoteok",
        "tag",
        "supabase",
        "live API returned only the legal banner",
    ),
    (
        "remoteok",
        "tag",
        "integration-engineer",
        "live API returned only the legal banner",
    ),
    (
        "remoteok",
        "tag",
        "sysadmin",
        "live API returned only the legal banner",
    ),
    (
        "remoteok",
        "tag",
        "solutions-engineer",
        "live API returned only the legal banner",
    ),
    (
        "remoteok",
        "tag",
        "implementation-engineer",
        "live API returned only the legal banner",
    ),
    (
        "remoteok",
        "tag",
        "automation-engineer",
        "live API returned only the legal banner",
    ),
    (
        "workingnomads",
        "query",
        "any",
        "the public exposed_jobs feed has no documented query, tag or category",
    ),
)


def rows_for(source, parameter=None):
    """Configured values for one source, optionally filtered by parameter."""
    return [
        value for row_source, row_parameter, value in FETCH_PARAMETERS
        if row_source == source
        and (parameter is None or row_parameter == parameter)
    ]


def parameter_rows(source):
    """All ``(parameter, value)`` pairs for one source, in config order."""
    return [
        (parameter, value)
        for row_source, parameter, value in FETCH_PARAMETERS
        if row_source == source
    ]


def planned_request_counts():
    """HTTP request count per source implied by the current rows."""
    counts = {"workingnomads": 1}
    for source in SOURCE_URLS:
        if source == "workingnomads":
            continue
        if source == "himalayas":
            counts[source] = sum(
                HIMALAYAS_PAGES.get(query, DEFAULT_HIMALAYAS_PAGES)
                for query in rows_for(source, "q")
            )
        else:
            counts[source] = len(parameter_rows(source))
    return counts


def planned_request_total():
    return sum(planned_request_counts().values())


# Local DuckDuckGo discovery pacing. Queries run one at a time so the gap is
# real, and a short run of blocked/empty responses stops the phase early.
DISCOVERY_QUERY_DELAY_SECONDS = 2.5
DISCOVERY_MAX_CONSECUTIVE_FAILURES = 2


def expected_discovery_seconds(query_count, delay=None):
    """Expected wall-clock wait for ``query_count`` searches at the configured gap."""
    try:
        count = max(0, int(query_count))
    except (TypeError, ValueError):
        return 0.0
    if delay is None:
        delay = DISCOVERY_QUERY_DELAY_SECONDS
    try:
        gap = max(0.0, float(delay))
    except (TypeError, ValueError):
        gap = DISCOVERY_QUERY_DELAY_SECONDS
    return max(0, count - 1) * gap


class RequestBudget:
    """Thread-safe per-run cap shared by every global source."""

    def __init__(self, max_total=MAX_REQUESTS_PER_RUN,
                 max_per_source=MAX_REQUESTS_PER_SOURCE):
        self.max_total = max_total
        self.max_per_source = max_per_source
        self._total = 0
        self._per_source = Counter()
        self._lock = threading.Lock()
        self.skipped = Counter()

    def take(self, source):
        with self._lock:
            if self._total >= self.max_total:
                self.skipped[source] += 1
                return False
            if self._per_source[source] >= self.max_per_source:
                self.skipped[source] += 1
                return False
            self._total += 1
            self._per_source[source] += 1
            return True

    @property
    def total(self):
        with self._lock:
            return self._total


class PoliteRequester:
    """Small requests wrapper with a per-source delay, retry and request cap."""

    def __init__(self, budget=None, delay=REQUEST_DELAY_SECONDS,
                 backoff=RETRY_BACKOFF_SECONDS, timeout=REQUEST_TIMEOUT,
                 max_retries=MAX_RETRIES):
        self.budget = budget or RequestBudget()
        self.delay = max(0.0, float(delay))
        self.backoff = max(0.0, float(backoff))
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self._lock = threading.Lock()
        self._next_at = {}
        self._requests = 0

    @property
    def requests_made(self):
        with self._lock:
            return self._requests

    def _wait_turn(self, source):
        """Reserve this source's next slot without sleeping under the lock."""
        now = time.monotonic()
        with self._lock:
            start = max(now, self._next_at.get(source, now))
            self._next_at[source] = start + self.delay
        if start > now:
            time.sleep(start - now)

    def get(self, source, url, params=None, timeout=None, headers=None):
        last_error = None
        headers = DEFAULT_HEADERS if headers is None else headers
        for attempt in range(self.max_retries + 1):
            if not self.budget.take(source):
                if self.budget.skipped[source] == 1:
                    print("  [Fetch] Request budget reached for " + source + ".")
                return None
            self._wait_turn(source)
            try:
                response = requests.get(
                    url,
                    headers=headers,
                    params=params,
                    timeout=timeout or self.timeout,
                )
            except Exception as exc:  # network errors are per-source failures
                last_error = exc
                if attempt >= self.max_retries:
                    raise
                time.sleep(self.backoff * (attempt + 1))
                continue
            with self._lock:
                self._requests += 1
            if (response.status_code in RETRY_STATUS_CODES
                    and attempt < self.max_retries):
                time.sleep(self.backoff * (attempt + 1))
                continue
            return response
        if last_error:
            raise last_error
        return None


def decode_json_bytes(content):
    """Decode JSON explicitly as UTF-8 instead of trusting the response headers."""
    if isinstance(content, str):
        text = content
    else:
        text = bytes(content).decode("utf-8-sig")
    return json.loads(text)
