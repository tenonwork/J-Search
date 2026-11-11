"""Freshness rules for stored and freshly fetched jobs.

Two rules are independent:

* Source expiry always applies. A job whose ``expires_at`` has passed is
  dropped even when the age cap is switched off.
* The age cap drops dated jobs older than 45 days and undated jobs whose first
  fetch is more than 30 days old.

The age cap is controlled by ``JSEARCH_FRESHNESS_AGE_CAP``. It ships enabled;
set the variable to ``0``, ``false``, ``no`` or ``off`` to keep old roles for
inspection while leaving expiry dropping active. The first-seen timestamp is
``fetched_at``; ``save_jobs`` preserves it when a URL is fetched again.
"""

import os
from datetime import datetime, timedelta, timezone

from .dates import as_utc

MAX_AGE_DAYS = 45
UNDATED_MAX_AGE_DAYS = 30
AGE_CAP_ENV = "JSEARCH_FRESHNESS_AGE_CAP"
DEFAULT_AGE_CAP_ENABLED = True

_EXPIRED = 'expired'
_TOO_OLD = 'older_than_45_days'
_UNDATED_OLD = 'undated_older_than_30_days'


def age_cap_enabled(environ=None):
    """Read the age-cap switch; unknown values keep the default."""
    source = os.environ if environ is None else environ
    raw = source.get(AGE_CAP_ENV)
    if raw is None or str(raw).strip() == '':
        return DEFAULT_AGE_CAP_ENABLED
    return str(raw).strip().lower() not in {'0', 'false', 'no', 'off'}


def drop_reason(job, now=None, age_cap=None):
    """Return why a job is stale, or an empty string when it should stay."""
    now = now or datetime.now(timezone.utc)
    if age_cap is None:
        age_cap = age_cap_enabled()

    expires_at = as_utc(job.get('expires_at'))
    if expires_at is not None and expires_at <= now:
        return _EXPIRED

    if not age_cap:
        return ''

    posted_at = as_utc(job.get('posted_at'))
    if posted_at is not None:
        if now - posted_at > timedelta(days=MAX_AGE_DAYS):
            return _TOO_OLD
        return ''

    first_seen = as_utc(job.get('fetched_at'))
    if first_seen is not None and now - first_seen > timedelta(days=UNDATED_MAX_AGE_DAYS):
        return _UNDATED_OLD
    return ''


def filter_fresh_jobs(jobs, now=None, age_cap=None, return_stats=False):
    """Keep fresh jobs, optionally returning per-reason drop counts."""
    now = now or datetime.now(timezone.utc)
    if age_cap is None:
        age_cap = age_cap_enabled()
    stats = {
        'kept': 0,
        'expired': 0,
        'older_than_45_days': 0,
        'undated_older_than_30_days': 0,
        'age_cap': bool(age_cap),
    }
    kept = []
    for job in jobs or []:
        reason = drop_reason(job, now=now, age_cap=age_cap)
        if reason:
            stats[reason] += 1
        else:
            kept.append(job)
    stats['kept'] = len(kept)
    if return_stats:
        return kept, stats
    return kept


def summary(stats):
    """One-line log summary for a fetch or load pass."""
    if not stats:
        return ''
    parts = []
    if stats.get('expired'):
        parts.append(str(stats['expired']) + ' expired')
    if stats.get('older_than_45_days'):
        parts.append(str(stats['older_than_45_days']) + ' older than 45 days')
    if stats.get('undated_older_than_30_days'):
        parts.append(
            str(stats['undated_older_than_30_days']) + ' undated and first seen over 30 days ago'
        )
    return ', '.join(parts)
