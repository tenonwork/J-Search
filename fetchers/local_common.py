"""Shared constants and helpers for the local job sources."""

import re

from .fetch_config import USER_AGENT

HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}

LOCAL_LOCATION = "Local (Kenya / East Africa)"
LOCAL_DESCRIPTION_LIMIT = 6000


def clean_text(text):
    return re.sub(r'\s+', ' ', (text or '')).strip()


def is_title_only(job):
    """True when the stored description adds nothing beyond the title."""
    title = clean_text(job.get('title')).casefold()
    description = clean_text(job.get('desc')).casefold()
    return not description or description == title


def mark_title_only_teasers(jobs):
    """Flag every title-only row so scoring and filtering treat it as a teaser."""
    for job in jobs or []:
        if is_title_only(job):
            job['teaser'] = True
    return jobs
