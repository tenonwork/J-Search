"""
run.py — Unified J-Search pipeline entry point.

Starts a lightweight local HTTP server with a single-page dashboard.
Users can set filters/preferences, run Global/Local scrapes separately,
and filter/sort results client-side without re-scraping.

Usage:
    python run.py      (keep terminal open; Ctrl+C to stop)
"""

import getpass
import json
import os
import secrets
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from fetchers.fetch_ats_jobs import get_ats_jobs, origin_label as ats_origin_label
from fetchers.fetch_hn_jobs import (
    HN_CACHE_MAX_AGE_DAYS,
    HN_CRAWL_DELAY_SECONDS,
    cache_is_fresh as hn_cache_is_fresh,
    get_hn_jobs,
    origin_label as hn_origin_label,
    refresh_hn_snapshot,
)
from fetchers.fetch_live_jobs import get_live_remote_jobs
from fetchers.fetch_local_merchants import (
    enrich_jobsinkenya_descriptions, get_local_board_jobs, get_myjobmag_jobs,
)
from fetchers.local_common import mark_title_only_teasers
from fetchers.fetch_career_sites import (
    extract_urls, get_career_site_jobs, scan_career_site,
)
from fetchers.fetch_rss_jobs import get_rss_remote_jobs, without_global_noise
from app.job_dashboard import (
    build_dashboard, get_scoring_config, score_job, _is_blocked, _matches_skill,
    job_key, job_text, passes_filters, loss_reason_for_score,
    merge_weight_overrides, normalize_scoring_profile, profile_from_config,
    weights_view, WEIGHT_FIELDS,
)
from app.applied_page import build_decisions_page
from app.env import load_dotenv
from app.normalization import normalize_job
from app.paths import DASHBOARD_PATH, DASHBOARD_STATIC_DIR, FAILED_BATCH_DIR
from app import cv_import, cv_profile, db, export_results, freshness, llm_client, location_rank, tier_profiles

# A server started with redirected stdin would otherwise block-buffer the
# "Retrieved" lines from the background scrape until the process exits.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(line_buffering=True)
    except Exception:
        pass

# Load local model/provider configuration before reading the host settings.
load_dotenv()

PORT = 8765
HOST = os.environ.get('JSEARCH_HOST', '127.0.0.1')

_pipeline_lock = threading.Lock()
_dashboard_lock = threading.Lock()
_pipeline_running = False
_hn_refreshing = False
_hn_refresh_lock = threading.Lock()
_global_jobs = []
_local_jobs = []
_scoring_profile = None
_profile_loaded = False
_v2_profiles = []
_v2_profile_map = {}
_v2_profiles_error = None

# Short-lived server-side previews for the Local Sources review gate.
_scan_cache = {}
_scan_cache_lock = threading.Lock()
_SCAN_TTL_SECONDS = 15 * 60
_SCAN_CACHE_LIMIT = 24


def _site_key(url):
    parsed = urlparse(url or '')
    host = parsed.netloc.lower().removeprefix('www.')
    path = (parsed.path or '/').rstrip('/')
    return host + path + ('?' + parsed.query if parsed.query else '')


def _store_scan(result):
    token = secrets.token_urlsafe(18)
    now = time.time()
    with _scan_cache_lock:
        for key in list(_scan_cache):
            if _scan_cache[key]['expires'] < now:
                _scan_cache.pop(key, None)
        while len(_scan_cache) >= _SCAN_CACHE_LIMIT:
            _scan_cache.pop(next(iter(_scan_cache)), None)
        _scan_cache[token] = {'result': result, 'expires': now + _SCAN_TTL_SECONDS}
    return token


def _get_scan(token):
    with _scan_cache_lock:
        entry = _scan_cache.get(token)
        if not entry:
            return None
        if entry['expires'] < time.time():
            _scan_cache.pop(token, None)
            return None
        return entry['result']


def _enrich_local_descriptions(jobs):
    """Fill missing JobsInKenya descriptions, using the persistent URL cache."""
    if not jobs or not any(job.get('company') == 'JobsInKenya' for job in jobs):
        return mark_title_only_teasers(jobs)
    try:
        cache = db.get_local_detail_cache()
        stored = {
            job.get('url'): job.get('desc') or ''
            for job in db.get_jobs('local')
        }
    except Exception as exc:
        print('[Local] Could not load detail cache:', exc)
        return mark_title_only_teasers(jobs)

    new_entries = []

    def collect(url, description, status):
        entry = cache.get(url) or {}
        new_entries.append({
            'url': url,
            'description': description,
            'status': status,
            'attempts': entry.get('attempts', 0),
        })

    jobs = enrich_jobsinkenya_descriptions(
        jobs,
        cache=cache,
        stored=stored,
        on_result=collect,
    )
    if new_entries:
        try:
            db.save_local_detail_entries(new_entries)
        except Exception as exc:
            print('[Local] Could not save detail cache:', exc)
    return mark_title_only_teasers(jobs)


def _fetch_local_jobs():
    """Fetch board sources plus every enabled watched career page."""
    try:
        queries = db.get_discovery_queries()
    except Exception as exc:
        print('[Local] Could not load discovery searches:', exc)
        queries = []
    try:
        jobs = get_local_board_jobs(queries)
    except Exception as exc:
        print('[Local] Board fetch failed:', exc)
        jobs = []
    try:
        jobs = _enrich_local_descriptions(jobs)
    except Exception as exc:
        print('[Local] Description enrichment failed:', exc)
    try:
        sites = db.get_local_sites()
    except Exception as exc:
        print('[Local sites] Could not load watched sources:', exc)
        sites = []
    try:
        jobs = jobs + get_career_site_jobs(sites)
    except Exception as exc:
        print('[Local sites] Fetch failed:', exc)
    # MyJobMag is an independent static board: it runs even when the other
    # Local sources return nothing or fail.
    try:
        jobs = jobs + get_myjobmag_jobs()
    except Exception as exc:
        print('[Local] MyJobMag failed:', exc)
    return mark_title_only_teasers(jobs)


def _load_scoring_profile():
    global _scoring_profile, _profile_loaded
    try:
        _scoring_profile = db.get_scoring_profile()
    except Exception as e:
        print('[DB] Could not load scoring profile:', e)
        _scoring_profile = None
    finally:
        _profile_loaded = True


def _ensure_scoring_profile():
    """Load the saved workspace on first use, not at import time.

    Tests import this module without a temporary database; doing DB work at
    import time would touch the live file.
    """
    if not _profile_loaded:
        _load_scoring_profile()


def _reload_tier_profiles(path=None):
    """Load the read-only v2 profiles, keeping the old catalog on failure."""
    global _v2_profiles, _v2_profile_map, _v2_profiles_error
    try:
        profiles = tier_profiles.load_v2_profiles(path)
    except FileNotFoundError:
        _v2_profiles = []
        _v2_profile_map = {}
        _v2_profiles_error = 'not found'
        return False
    except Exception as exc:
        _v2_profiles_error = str(exc)
        print('[Profiles] Could not load v2 tier profiles:', exc)
        return False

    source = tier_profiles.TIER_V2_PATH if path is None else path
    _v2_profiles = profiles
    _v2_profile_map = {profile['id']: profile for profile in profiles}
    _v2_profiles_error = None
    for profile in profiles:
        for warning in profile.get('warnings') or []:
            print(f"[Profiles] Warning in {profile['id']}: {warning}")
    print(f'[Profiles] Loaded {len(profiles)} v2 tier profiles -> {source}')
    return True


def _profile_catalog(scope):
    """Read-only selectors for one scope; Custom is always available."""
    catalog = [{
        'id': 'custom',
        'name': 'Custom (workspace)',
        'scope': scope,
        'kind': 'custom',
    }]
    for profile in _v2_profiles:
        if profile.get('scope') != scope:
            continue
        catalog.append({
            'id': profile['id'],
            'name': profile['name'],
            'scope': profile['scope'],
            'tier': profile.get('tier') or '',
            'kind': 'tier',
        })
    return catalog


def _active_profile_entry(scope):
    """The selector actually in force, falling back to Custom if stale."""
    profile_id = db.get_active_profile_id(scope)
    profile = _v2_profile_map.get(profile_id)
    if profile and profile.get('scope') == scope:
        return {
            'id': profile['id'],
            'name': profile['name'],
            'scope': scope,
            'kind': 'tier',
        }
    return {
        'id': 'custom',
        'name': 'Custom (workspace)',
        'scope': scope,
        'kind': 'custom',
    }


def _active_profile_id(scope):
    return _active_profile_entry(scope)['id']


def _set_custom_profile(scopes):
    for scope in scopes:
        if scope in db.KEYWORD_SCOPES:
            db.set_active_profile_id(scope, 'custom')


def _profile_for_scope(scope):
    """Shared weights plus the enabled keyword lists for one source.

    This is a scoring path, so it uses the v2 limits (300 terms per group and
    60 characters per keyword). The smaller legacy caps belong to the CV/LLM
    proposal intake, not to reading the Custom workspace.
    """
    _ensure_scoring_profile()
    profile = dict(_scoring_profile or {})
    try:
        profile.update(db.get_scoring_lists(scope))
    except Exception as e:
        print('[DB] Could not load keywords:', e)
    return normalize_scoring_profile(profile)


def _custom_config_for(scope, preset="balanced"):
    """The editable workspace config, ignoring any read-only active tier."""
    config = get_scoring_config(preset, _profile_for_scope(scope))
    config['profile_id'] = 'custom'
    config['profile_name'] = 'Custom (workspace)'
    return config


def _config_for(scope, preset="balanced"):
    entry = _active_profile_entry(scope)
    if entry['id'] != 'custom':
        return tier_profiles.v2_config_from_profile(
            _v2_profile_map[entry['id']], preset
        )
    return _custom_config_for(scope, preset)


_reload_tier_profiles()


def _prompt_for_missing_api_key():
    """Ask for a hosted provider key when none is configured.

    The key stays in this process's environment only: it is never written to
    ``.env`` or the database. Local endpoints are skipped because Ollama and
    similar servers normally accept unauthenticated requests.
    """
    config = llm_client.get_config()
    if config['api_key'] or llm_client.is_local_url(config['base_url']):
        return

    host = llm_client.provider_host(config['base_url'])
    if not sys.stdin.isatty():
        print(f'[LLM] No API key for {host}. Set JSEARCH_LLM_API_KEY before analysing a CV.')
        return

    print(f'[LLM] No API key found for {host}.')
    try:
        key = getpass.getpass(
            'Paste JSEARCH_LLM_API_KEY (hidden, Enter to skip): '
        ).strip()
    except (EOFError, KeyboardInterrupt):
        print('\n[LLM] No key entered. CV analysis will be unavailable until configured.')
        return

    if key:
        os.environ['JSEARCH_LLM_API_KEY'] = key
        print('[LLM] Key loaded for this session only; it is not written to disk.')
    else:
        print('[LLM] No key entered. CV analysis will be unavailable until configured.')


def _score_for_storage(jobs, scope='global', batch_id=None, profile_id=None):
    """Attach score/matches/redFlags and fetch-time metadata for storage."""
    config = _config_for(scope)
    profile_id = profile_id or config.get('profile_id') or 'custom'
    scored = []
    for job in jobs:
        job = normalize_job(job)
        score, goods, bads = score_job(job, config)
        enriched = dict(job)
        enriched['score'] = score
        enriched['matches'] = goods
        enriched['redFlags'] = bads
        enriched['batch_id'] = batch_id
        enriched['fetched_under_profile'] = profile_id
        scored.append(enriched)
    return scored


def _deduplicate_jobs(jobs):
    seen = set()
    unique = []
    for job in jobs:
        key = job_key(job.get('url', ''), job.get('title', ''),
                      job.get('company', ''), job.get('location', ''))
        if key in seen:
            continue
        seen.add(key)
        unique.append(job)
    return unique


def _seed_discovery_queries():
    """Add the bundled local searches once, without touching existing ones."""
    try:
        result = db.seed_discovery_queries()
    except Exception as exc:
        print('[Local] Could not seed discovery searches:', exc)
        return None
    print(
        '[Local] Discovery searches: '
        + str(len(result['existing'])) + ' existing, '
        + str(len(result['added'])) + ' added.'
    )
    return result


def _origin_label(origin):
    """Dashboard label for an ATS company or Hacker News origin."""
    return ats_origin_label(origin) or hn_origin_label(origin)


def _hn_payload():
    """Snapshot metadata for GET /api/hn; the roles themselves are Global rows."""
    snapshot = db.get_hn_snapshot()
    latest = None
    if snapshot:
        latest = {
            "thread_id": snapshot.get("thread_id"),
            "title": snapshot.get("title"),
            "thread_url": snapshot.get("thread_url"),
            "fetched_at": snapshot.get("fetched_at"),
            "job_count": int(snapshot.get("job_count") or 0),
            "fresh": bool(hn_cache_is_fresh(snapshot)),
        }
    return {
        "snapshot": latest,
        "snapshots": db.get_hn_snapshots(),
        "refreshing": _hn_refreshing,
        "cache_max_age_days": HN_CACHE_MAX_AGE_DAYS,
        "crawl_delay_seconds": HN_CRAWL_DELAY_SECONDS,
    }


def _start_hn_refresh():
    """Refresh the HN snapshot in the background. Returns False when busy."""
    global _hn_refreshing
    with _hn_refresh_lock:
        if _hn_refreshing:
            return False
        _hn_refreshing = True

    def worker():
        global _hn_refreshing
        try:
            refresh_hn_snapshot()
        except Exception as exc:
            print('[HN] Manual refresh failed:', exc)
        finally:
            _hn_refreshing = False

    threading.Thread(target=worker, daemon=True).start()
    return True


def _fresh_jobs_with_report(jobs, label, log=True):
    """Filter stale jobs and count drops per origin for the run table."""
    now = datetime.now(timezone.utc)
    age_cap = freshness.age_cap_enabled()
    kept, stats = freshness.filter_fresh_jobs(
        jobs, now=now, age_cap=age_cap, return_stats=True,
    )
    dropped = freshness.summary(stats)
    if dropped and log:
        print('[Freshness] ' + label + ': dropped ' + dropped + '.')

    kept_ids = {id(job) for job in kept}
    by_origin = {}
    for job in jobs or []:
        origin = str(job.get('origin') or 'unknown')
        counts = by_origin.setdefault(origin, {
            'expired': 0,
            'older_than_45_days': 0,
            'undated_older_than_30_days': 0,
        })
        if id(job) in kept_ids:
            continue
        reason = freshness.drop_reason(job, now=now, age_cap=age_cap)
        if reason in counts:
            counts[reason] += 1
    return kept, by_origin, stats


def _fresh_jobs(jobs, label, log=True):
    """Apply source expiry and the optional age cap, with a one-line log."""
    kept, _by_origin, _stats = _fresh_jobs_with_report(jobs, label, log=log)
    return kept


def _load_jobs_from_db():
    """Load persisted jobs from SQLite when nothing is in memory."""
    global _global_jobs, _local_jobs
    try:
        if not _global_jobs:
            _global_jobs = _fresh_jobs(db.get_jobs('global'), 'Global load')
        if not _local_jobs:
            _local_jobs = _fresh_jobs(db.get_jobs('local'), 'Local load')
    except Exception as e:
        print('[DB] Could not load jobs:', e)


def _decision_keys():
    try:
        return db.get_decision_keys()
    except Exception as e:
        print('[DB] Could not load decisions:', e)
        return set()


def _decision_counts():
    try:
        counts = db.get_decision_counts()
        return {
            'applied_count': counts.get('applied', 0),
            'dismissed_count': counts.get('dismissed', 0),
        }
    except Exception as e:
        print('[DB] Could not count decisions:', e)
        return {'applied_count': 0, 'dismissed_count': 0}


def _build_dashboard():
    counts = _decision_counts()
    try:
        catalog = {scope: _profile_catalog(scope) for scope in db.KEYWORD_SCOPES}
        active = {scope: _active_profile_entry(scope) for scope in db.KEYWORD_SCOPES}
        batches = db.get_latest_batches()
    except Exception as exc:
        print('[Profiles] Could not build selector metadata:', exc)
        catalog, active, batches = {}, {}, {}
    with _dashboard_lock:
        build_dashboard(
            remote_jobs=_global_jobs,
            local_leads=_local_jobs,
            configs={
                'global': _config_for('global'),
                'local': _config_for('local'),
            },
            exclude_keys=_decision_keys(),
            applied_count=counts['applied_count'],
            dismissed_count=counts['dismissed_count'],
            profile_catalog=catalog,
            active_profiles=active,
            latest_batches=batches,
            exclude_keywords={
                'global': _scoped_excludes('global'),
                'local': _scoped_excludes('local'),
            },
            strictness='balanced',
        )


def _api_jobs(strictness='balanced'):
    """Scored jobs for the JSON endpoint, minus applied/hidden postings.

    Scores are recomputed here under each scope's active profile. Nothing is
    written back to the jobs table; this is the read-time re-score. Each job
    also carries the first reason it is hidden in this view, or None.
    """
    if strictness not in ('strict', 'balanced', 'lenient'):
        strictness = 'balanced'
    exclude = _decision_keys()
    scored_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    all_jobs = []
    for source, jobs in (
        ('global', _fresh_jobs(_global_jobs, 'Global read')),
        ('local', _fresh_jobs(_local_jobs, 'Local read')),
    ):
        config = _config_for(source)
        excludes = _scoped_excludes(source)
        profile_id = config.get('profile_id') or 'custom'
        profile_name = config.get('profile_name') or 'Custom (workspace)'
        for job in jobs:
            url = job.get('url', '')
            if _is_blocked(url):
                continue
            key = job_key(url, job.get('title', ''), job.get('company', ''),
                          job.get('location', ''))
            if key in exclude:
                continue
            score, goods, bads = score_job(job, config)
            rank, region_restricted = location_rank.rank_score(
                score, job.get('location'),
            )
            loss = loss_reason_for_score(
                job, config, strictness, excludes, score, bads,
            )
            all_jobs.append({
                "key": key,
                "title": job.get('title'),
                "company": job.get('company'),
                "location": job.get('location'),
                "url": job.get('url'),
                "desc": job.get('desc'),
                "score": score,
                "rankScore": rank,
                "regionRestricted": region_restricted,
                "matches": goods,
                "redFlags": bads,
                "source": source,
                "teaser": bool(job.get('teaser')),
                "origin": job.get('origin') or '',
                "originLabel": _origin_label(job.get('origin')),
                "profile_id": profile_id,
                "profileName": profile_name,
                "batch_id": job.get('batch_id'),
                "fetched_under_profile": job.get('fetched_under_profile'),
                "scored_at": scored_at,
                "lossReason": loss or None,
            })
    return all_jobs


def _enabled_keywords(kind, scope='global'):
    try:
        return [
            item['value'] for item in db.get_keywords(scope).get(kind, [])
            if item.get('enabled')
        ]
    except Exception:
        return []


def _scoped_excludes(scope='global'):
    """Enabled hide keywords with their match scope for one tab."""
    try:
        return [
            {
                'value': item['value'],
                'match_scope': item.get('match_scope') or 'text',
                'enabled': True,
            }
            for item in db.get_keywords(scope).get('exclude', [])
            if item.get('enabled')
        ]
    except Exception:
        return []


def _scoped_excludes_for(values, scope='global'):
    """Give proposed keyword strings the stored scope, defaulting to text."""
    try:
        scopes = {
            item['value']: item.get('match_scope') or 'text'
            for item in db.get_keywords(scope).get('exclude', [])
        }
    except Exception:
        scopes = {}
    return [
        {'value': value, 'match_scope': scopes.get(value, 'text')}
        for value in values or () if value
    ]


_AGE_REASONS = {
    'expired': 'age:too_old',
    'older_than_45_days': 'age:too_old',
    'undated_older_than_30_days': 'age:too_old',
}


def _dropped_jobs_payload():
    """Per-job metadata for roles the freshness rules dropped."""
    out = []
    for source in ('global', 'local'):
        config = _config_for(source)
        for job in db.get_jobs(source):
            reason = freshness.drop_reason(job)
            if not reason:
                continue
            score, _goods, _bads = score_job(job, config)
            out.append({
                'title': job.get('title'),
                'company': job.get('company'),
                'url': job.get('url'),
                'source': source,
                'origin': job.get('origin') or '',
                'score': score,
                'lossReason': _AGE_REASONS.get(reason, 'age:' + reason),
            })
    return out


def _merge_values(base, extra):
    out = []
    seen = set()
    for value in list(base or []) + list(extra or []):
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _impact(profile, exclude, focus, strictness='balanced', scope='global',
            mode='add'):
    """Compare visibility under the current and proposed configurations."""
    if strictness not in ('strict', 'balanced', 'lenient'):
        strictness = 'balanced'
    scope = scope if scope in ('global', 'local', 'both') else 'global'
    targets = {'global', 'local'} if scope == 'both' else {scope}
    exclude = [value for value in (exclude or []) if value]
    focus = [value for value in (focus or []) if value]

    before = after = scoring_only = newly_highlighted = 0
    per_source = {}
    for source, jobs in (('global', _global_jobs), ('local', _local_jobs)):
        jobs = _fresh_jobs(jobs, source.title() + ' preview', log=False)
        usable = [job for job in jobs if not _is_blocked(job.get('url', ''))]
        current_config = _config_for(source, strictness)
        current_exclude = _enabled_keywords('exclude', source)
        current_exclude_scoped = _scoped_excludes_for(current_exclude, source)
        current_focus = _enabled_keywords('focus', source)

        if source in targets:
            proposed_profile = dict(profile or {})
            if mode != 'replace':
                current_lists = _profile_for_scope(source)
                for field in (
                    'core_skills', 'ai_skills', 'good_matches',
                    'pos_skills', 'dealbreakers',
                ):
                    proposed_profile[field] = _merge_values(
                        current_lists.get(field, []),
                        proposed_profile.get(field, []),
                    )
            proposed = get_scoring_config(strictness, proposed_profile)
            next_exclude = (
                exclude if mode == 'replace'
                else _merge_values(current_exclude, exclude)
            )
            next_focus = (
                focus if mode == 'replace'
                else _merge_values(current_focus, focus)
            )
        else:
            proposed = current_config
            next_exclude = current_exclude
            next_focus = current_focus
        next_exclude_scoped = _scoped_excludes_for(next_exclude, source)

        def visible(job, config, excludes):
            item = dict(job)
            item['source'] = source
            return passes_filters(item, config, strictness, excludes)

        def focused(job, keywords):
            text = job_text(job)
            return any(_matches_skill(text, keyword) for keyword in keywords)

        source_before = sum(
            1 for job in usable
            if visible(job, current_config, current_exclude_scoped)
        )
        source_scoring = sum(
            1 for job in usable
            if visible(job, proposed, current_exclude_scoped)
        )
        source_after = sum(
            1 for job in usable
            if visible(job, proposed, next_exclude_scoped)
        )
        per_source[source] = {'before': source_before, 'after': source_after}
        before += source_before
        scoring_only += source_scoring
        after += source_after
        for job in usable:
            if (
                visible(job, proposed, next_exclude_scoped)
                and focused(job, next_focus)
                and not focused(job, current_focus)
            ):
                newly_highlighted += 1

    return {
        'before': before,
        'after': after,
        'hidden_by_score': max(0, before - scoring_only),
        'hidden_by_exclude': max(0, scoring_only - after),
        'newly_visible': max(0, after - before),
        'newly_highlighted': newly_highlighted,
        'global': per_source['global'],
        'local': per_source['local'],
    }


def _profiles_payload():
    """Selector catalog, active choices and the latest batch per scope."""
    return {
        'active': {
            scope: _active_profile_entry(scope) for scope in db.KEYWORD_SCOPES
        },
        'profiles': {
            scope: _profile_catalog(scope) for scope in db.KEYWORD_SCOPES
        },
        'latest_batches': db.get_latest_batches(),
        'v2': {
            'loaded': bool(_v2_profiles),
            'count': len(_v2_profiles),
            'error': _v2_profiles_error,
        },
    }


def _api_profile():
    return {
        'profile': profile_from_config(_config_for('global')),
        'effective': _config_for('global'),
        'effective_scopes': {
            'global': _config_for('global'),
            'local': _config_for('local'),
        },
        'candidate': db.get_candidate_profile(),
        'reason_counts': db.get_decision_reason_counts(),
        'llm': llm_client.public_config(),
        'active_profiles': {
            scope: _active_profile_entry(scope) for scope in db.KEYWORD_SCOPES
        },
    }


def _weights_payload(scope='global'):
    """Current editable weights plus the keyword lists they apply to."""
    scope = scope if scope in db.KEYWORD_SCOPES else 'global'
    _ensure_scoring_profile()
    # The weights form always edits the Custom workspace, even while a
    # read-only tier profile is active.
    payload = weights_view(_custom_config_for(scope), _scoring_profile)
    payload['focus'] = _enabled_keywords('focus', scope)
    payload['exclude'] = _enabled_keywords('exclude', scope)
    payload['scope'] = scope
    payload['active_profile'] = _active_profile_entry(scope)
    payload['saved'] = bool(_scoring_profile) and any(
        key in _scoring_profile for key in WEIGHT_FIELDS
    )
    return payload


def _workspace_payload():
    """Everything the unified keyword/weight modal needs in one payload."""
    _ensure_scoring_profile()
    view = weights_view(_custom_config_for('global'), _scoring_profile)
    groups = [
        {
            'key': group['key'],
            'list_field': group['list_field'],
            'label': group['label'],
            'description': group['description'],
            'tone': group['tone'],
            'min': group['min'],
            'max': group['max'],
        }
        for group in view['groups']
    ]
    scopes = {scope: [] for scope in db.KEYWORD_SCOPES}
    try:
        for row in db.get_keyword_rows():
            scopes.setdefault(row['scope'], []).append(row)
    except Exception as e:
        print('[DB] Could not load keyword workspace:', e)
    return {
        'weights': view['weights'],
        'defaults': view['defaults'],
        'groups': groups,
        'scopes': scopes,
        'saved': bool(_scoring_profile) and any(
            key in _scoring_profile for key in WEIGHT_FIELDS
        ),
    }


_STORE_TEXT_FIELDS = (
    'title', 'company', 'location', 'url', 'desc', 'origin',
    'posted_at', 'expires_at', 'batch_id', 'fetched_under_profile',
)
_STORE_LIST_FIELDS = ('matches', 'redFlags')


def _log_store_failure(scope, exc, jobs, fetch_stats=None):
    """Print a full traceback plus the job and stats shapes at the failure.

    The batch handler used to print only ``str(exc)``, which hid the file,
    line and which source supplied a malformed value. This keeps the original
    exception first, then names malformed job fields and non-dict fetch_stats
    entries so a future storage failure is diagnosable from the terminal log.
    """
    print('[DB] Could not store the ' + scope + ' batch:', exc)
    traceback.print_exc(file=sys.stdout)

    origins = {}
    malformed = []
    for job in jobs or []:
        if not isinstance(job, dict):
            malformed.append(('unknown', '<job>', type(job).__name__))
            continue
        origin = str(job.get('origin') or 'unknown')
        origins[origin] = origins.get(origin, 0) + 1
        for field in _STORE_TEXT_FIELDS:
            value = job.get(field)
            if value is not None and not isinstance(value, str):
                malformed.append((origin, field, type(value).__name__))
        for field in _STORE_LIST_FIELDS:
            value = job.get(field)
            if value is not None and not isinstance(value, (list, tuple)):
                malformed.append((origin, field, type(value).__name__))

    print(
        '[DB] Jobs: ' + str(sum(origins.values())) + '; origins: '
        + (', '.join(name + '=' + str(count)
                     for name, count in sorted(origins.items())) or 'none')
    )
    if malformed:
        for origin, field, kind in malformed[:20]:
            print(
                '[DB] Malformed job field: source=' + repr(origin)
                + ' field=' + repr(field) + ' type=' + kind
            )
    else:
        print('[DB] No malformed job fields detected.')

    if fetch_stats:
        print('[DB] fetch_stats entries:')
        for key, value in fetch_stats.items():
            print('[DB]   key=' + repr(key) + ' type=' + type(value).__name__)
            if not isinstance(value, dict):
                print(
                    '[DB]   ^ malformed stats entry: source=' + repr(key)
                    + ' expected a dict, got ' + type(value).__name__
                    + ' value=' + repr(value)
                )


def _dump_failed_batch(source, jobs, error, fetch_stats=None):
    """Write a failed fetch to ``data/failed_batches`` and return the path."""
    FAILED_BATCH_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    scope = ''.join(
        char for char in str(source or 'batch').lower()
        if char.isalnum() or char in '-_'
    ) or 'batch'
    path = FAILED_BATCH_DIR / (stamp + '-' + scope + '.json')
    payload = {
        'scope': source,
        'saved_at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'error': str(error),
        'job_count': len(jobs or []),
        'jobs': list(jobs or []),
        'fetch_stats': fetch_stats or {},
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding='utf-8',
    )
    print('[DB] Fetched jobs saved to ' + str(path), flush=True)
    return path


def _abort_failed_run(source, path=None):
    """End with a non-zero status; a failed batch must never look successful."""
    location = str(path) if path else 'the failed-batch file (write also failed)'
    print(
        '[DB] Aborting the ' + str(source) + ' run; the fetch is preserved in '
        + location + '.',
        flush=True,
    )
    if threading.current_thread() is threading.main_thread():
        raise SystemExit(1)
    os._exit(1)


def _store_or_abort(jobs, source, fetch_stats=None):
    """Store one batch, or dump the fetch and terminate on a storage failure."""
    try:
        return _store_batch(jobs, source, fetch_stats=fetch_stats)
    except Exception as exc:
        _log_store_failure(source.title(), exc, jobs, fetch_stats)
        try:
            path = _dump_failed_batch(source, jobs, exc, fetch_stats)
        except Exception as dump_exc:
            print('[DB] Could not write the failed-batch file:', dump_exc, flush=True)
            path = None
        _abort_failed_run(source, path)
        raise


def _build_batch_stats(scored, fetch_stats, strict_min, fresh_by_origin=None):
    """One run-table row per source for the stored batch.

    ``fetched`` comes from the fetcher's raw item count. The remaining counts
    are measured after noise filtering and dedupe, so they describe what the
    dashboard can actually see. Jobs from an unlabelled origin still get a
    row instead of being silently dropped from the table.
    """
    fresh_by_origin = fresh_by_origin or {}

    def _fresh_counts(origin):
        counts = fresh_by_origin.get(origin) or {}
        return (
            counts.get('expired', 0),
            counts.get('older_than_45_days', 0)
            + counts.get('undated_older_than_30_days', 0),
        )

    rows = {}
    for source, stats in (fetch_stats or {}).items():
        if not isinstance(stats, dict):
            print(
                '[DB] Ignoring malformed fetch stats for ' + repr(source)
                + ': expected a dict, got ' + type(stats).__name__ + '.'
            )
            continue
        expired, aged = _fresh_counts(source)
        rows[source] = {
            'source': source,
            'fetched': stats.get('fetched', 0),
            'kept': 0,
            'strict': 0,
            'redflag': 0,
            'below10': 0,
            'dropped_expired': expired,
            'dropped_age': aged,
            'error': stats.get('error', '') or '',
        }

    for job in scored:
        origin = str(job.get('origin') or 'unknown')
        row = rows.setdefault(origin, {
            'source': origin,
            'fetched': 0,
            'kept': 0,
            'strict': 0,
            'redflag': 0,
            'below10': 0,
            'dropped_expired': _fresh_counts(origin)[0],
            'dropped_age': _fresh_counts(origin)[1],
            'error': '',
        })
        score = job.get('score') or 0
        red_flags = job.get('redFlags') or []
        row['kept'] += 1
        if red_flags:
            row['redflag'] += 1
        if score < 10:
            row['below10'] += 1
        if not red_flags and score >= strict_min:
            row['strict'] += 1

    return [rows[key] for key in sorted(rows)]


def _print_batch_stats(rows, batch_id=''):
    """Print the per-source run table for the terminal log."""
    if not rows:
        return
    heading = '  Run table'
    if batch_id:
        heading += f' ({batch_id})'
    print()
    print(heading + ':')
    print(
        f"    {'source':<16}{'fetched':>8}{'drop-exp':>9}{'drop-age':>9}"
        f"{'kept':>7}{'strict':>8}{'redflag':>9}{'<10':>6}  error"
    )
    for row in rows:
        error = str(row.get('error') or '')
        if len(error) > 100:
            error = error[:97] + '...'
        print(
            f"    {str(row.get('source', '')):<16}"
            f"{row.get('fetched', 0):>8}"
            f"{row.get('dropped_expired', 0):>9}"
            f"{row.get('dropped_age', 0):>9}"
            f"{row.get('kept', 0):>7}{row.get('strict', 0):>8}"
            f"{row.get('redflag', 0):>9}{row.get('below10', 0):>6}  {error}"
        )


def _store_batch(jobs, source, fetch_stats=None):
    """Score, store and stamp one run's jobs with a fresh batch id."""
    batch_id = db.new_batch_id()
    jobs, fresh_by_origin, _fresh_stats = _fresh_jobs_with_report(
        jobs, source.title() + ' fetch',
    )
    config = _config_for(source)
    profile_id = config.get('profile_id') or 'custom'
    scored = _score_for_storage(jobs, source, batch_id, profile_id)
    rows = None
    if fetch_stats is not None:
        strict_min = _config_for(source, 'strict').get('min_score_remote', 10)
        rows = _build_batch_stats(
            scored, fetch_stats, strict_min, fresh_by_origin,
        )
    try:
        db.save_jobs(scored, source, batch_id=batch_id, profile_id=profile_id)
        db.set_latest_batch(source, batch_id)
        if rows is not None:
            try:
                db.save_batch_stats(batch_id, rows)
            except Exception as exc:
                print('[DB] Could not store the run table:', exc)
    finally:
        if rows is not None:
            _print_batch_stats(rows, batch_id)
    return scored


def run_pipeline_global():
    global _pipeline_running, _global_jobs
    _pipeline_running = True
    try:
        print("=" * 50)
        print("  J-Search Pipeline Starting (GLOBAL)")
        print("=" * 50)

        remote_jobs, live_stats = get_live_remote_jobs(return_stats=True)
        rss_jobs, rss_stats = get_rss_remote_jobs(return_stats=True)
        ats_jobs, ats_stats = get_ats_jobs(return_stats=True)
        hn_jobs, hn_stats = get_hn_jobs(return_stats=True)
        fetch_stats = {**live_stats, **rss_stats, **ats_stats, **hn_stats}

        all_remote_combined = remote_jobs + rss_jobs + ats_jobs + hn_jobs
        all_remote = without_global_noise(_deduplicate_jobs(all_remote_combined))
        _global_jobs = all_remote
        _global_jobs = _store_or_abort(all_remote, 'global', fetch_stats)
        db.delete_jobs_not_in('global', [job.get('url') for job in _global_jobs])

        print()
        print(f"  Global jobs fetched : {len(_global_jobs)} (unique)")
        print()
        _build_dashboard()
        print("  Pipeline complete.")
    finally:
        _pipeline_running = False


def run_pipeline_local():
    global _pipeline_running, _local_jobs
    _pipeline_running = True
    try:
        print("=" * 50)
        print("  J-Search Pipeline Starting (LOCAL)")
        print("=" * 50)

        local_leads = _fetch_local_jobs()
        all_local = _deduplicate_jobs(local_leads)
        _local_jobs = all_local
        _local_jobs = _store_or_abort(all_local, 'local')

        print()
        print(f"  Local jobs fetched : {len(_local_jobs)} (unique)")
        print()
        _build_dashboard()
        print("  Pipeline complete.")
    finally:
        _pipeline_running = False


def run_pipeline_all():
    global _pipeline_running, _global_jobs, _local_jobs
    _pipeline_running = True
    try:
        print("=" * 50)
        print("  J-Search Pipeline Starting (ALL)")
        print("=" * 50)

        remote_jobs, live_stats = get_live_remote_jobs(return_stats=True)
        rss_jobs, rss_stats = get_rss_remote_jobs(return_stats=True)
        ats_jobs, ats_stats = get_ats_jobs(return_stats=True)
        hn_jobs, hn_stats = get_hn_jobs(return_stats=True)
        fetch_stats = {**live_stats, **rss_stats, **ats_stats, **hn_stats}
        local_leads = _fetch_local_jobs()

        all_remote_combined = remote_jobs + rss_jobs + ats_jobs + hn_jobs
        all_remote = without_global_noise(_deduplicate_jobs(all_remote_combined))
        all_local = _deduplicate_jobs(local_leads)
        _global_jobs = all_remote
        _local_jobs = all_local
        _global_jobs = _store_or_abort(all_remote, 'global', fetch_stats)
        db.delete_jobs_not_in('global', [job.get('url') for job in _global_jobs])
        _local_jobs = _store_or_abort(all_local, 'local')

        print()
        print(f"  Global jobs fetched : {len(_global_jobs)} (unique)")
        print(f"  Local jobs fetched : {len(_local_jobs)} (unique)")
        print()
        _build_dashboard()
        print("  Pipeline complete.")
    finally:
        _pipeline_running = False


_PIPELINE_LABELS = {
    'global': 'Global',
    'local': 'Local',
    'all': 'All',
}


def _start_pipeline(mode):
    """Start a pipeline run in the background. Sets the running flag before
    returning so the loading page never sees a false 'done' state."""
    global _pipeline_running
    label = _PIPELINE_LABELS.get(mode, 'All')
    if _pipeline_running:
        print(f"{label} run skipped; a scrape is already in progress.", flush=True)
        return False

    print(f"{label} run started", flush=True)
    target = {
        'global': run_pipeline_global,
        'local': run_pipeline_local,
        'all': run_pipeline_all,
    }.get(mode, run_pipeline_all)

    _pipeline_running = True
    threading.Thread(target=target, daemon=True).start()
    return True


STATIC_CONTENT_TYPES = {
    '.css': 'text/css; charset=utf-8',
    '.js': 'text/javascript; charset=utf-8',
    '.json': 'application/json; charset=utf-8',
    '.html': 'text/html; charset=utf-8',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.svg': 'image/svg+xml',
    '.ico': 'image/x-icon',
    '.woff': 'font/woff',
    '.woff2': 'font/woff2',
}


LOADING_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Searching for Jobs...</title>
    <style>
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background: #0f172a;
            margin: 0;
            height: 100vh;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            gap: 24px;
            color: white;
        }
        .spinner {
            width: 64px;
            height: 64px;
            border: 6px solid rgba(255,255,255,0.15);
            border-top-color: #60a5fa;
            border-radius: 50%;
            animation: spin 0.9s linear infinite;
        }
        @keyframes spin { to { transform: rotate(360deg); } }
        h1 { font-size: 22px; font-weight: 600; margin: 0; opacity: 0.95; }
        p { font-size: 15px; margin: 0; opacity: 0.7; }
    </style>
</head>
<body>
    <div class="spinner"></div>
    <h1>Fetching new results...</h1>
    <p>This may take a moment while the scrapers run.</p>
    <script>
        async function checkStatus() {
            try {
                const res = await fetch('/status', { cache: 'no-store' });
                if (!res.ok) throw new Error('status');
                const data = await res.json();
                if (!data.running) {
                    window.location.replace('/');
                    return;
                }
            } catch (e) {}
            setTimeout(checkStatus, 1000);
        }
        checkStatus();
    </script>
</body>
</html>
"""


# The browser closes the socket when a refresh or a second tab cancels an
# in-flight download. That is not a failed request.
_CLIENT_DISCONNECT_ERRORS = (
    BrokenPipeError,
    ConnectionAbortedError,
    ConnectionResetError,
)


class DashboardHandler(BaseHTTPRequestHandler):

    def _read_json(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode('utf-8'))
        except Exception:
            return {}

    def _read_raw_body(self, limit):
        """Read a binary request body, refusing anything above ``limit``.

        Returns ``(body, error)`` where ``error`` is one of ``empty``,
        ``too_large`` or ``invalid``.
        """
        try:
            length = int(self.headers.get('Content-Length', 0))
        except (TypeError, ValueError):
            return None, 'invalid'
        if length <= 0:
            return None, 'empty'
        if length > limit:
            return None, 'too_large'
        try:
            return self.rfile.read(length), None
        except OSError:
            return None, 'invalid'

    def _handle_profile_extract(self):
        body, error = self._read_raw_body(cv_import.MAX_UPLOAD_BYTES)
        if error == 'too_large':
            self._respond_json(413, {'error': 'That file is larger than 10 MB.'})
            return
        if error == 'empty':
            self._respond_json(400, {'error': 'Choose a PDF, DOCX or TXT file first.'})
            return
        if error:
            self._respond_json(400, {'error': 'Could not read that upload.'})
            return

        try:
            result = cv_import.extract_text(body)
        except cv_import.ExtractError as exc:
            self._respond_json(400, {'error': str(exc)})
            return
        except Exception:
            # Never include parser details or file content in the response.
            self._respond_json(500, {'error': 'Could not read that file.'})
            return

        self._respond_json(200, result)

    def _handle_llm_test(self):
        """Verify the configured model with a tiny, CV-free prompt."""
        try:
            result = llm_client.ping()
        except llm_client.LLMError as exc:
            self._respond_json(502, {'error': str(exc)})
            return
        except Exception:
            self._respond_json(500, {'error': 'Could not test the model connection.'})
            return
        self._respond_json(200, result)

    def _serve_decisions_page(self, status):
        try:
            decisions = db.get_decisions(status)
        except Exception as e:
            print('[DB] Could not load decisions:', e)
            decisions = []
        counts = _decision_counts()
        page = build_decisions_page(
            decisions, status,
            applied_count=counts['applied_count'],
            dismissed_count=counts['dismissed_count'],
        )
        self._respond(200, page.encode('utf-8'), 'text/html; charset=utf-8')

    def _respond_json(self, code, payload):
        body = json.dumps(payload).encode('utf-8')
        self._respond(code, body, 'application/json')

    def _handle_profile_analyze(self):
        data = self._read_json()
        cv_text = str(data.get('cv_text') or '')
        preferences = str(data.get('preferences') or '')
        scope = data.get('scope') if data.get('scope') in db.KEYWORD_SCOPES else 'global'
        if len(cv_text.strip()) < 40:
            self._respond_json(400, {'error': 'Paste a few lines of your CV first.'})
            return

        try:
            analysis, warnings = cv_profile.analyze_cv(cv_text)
        except llm_client.LLMError as exc:
            self._respond_json(503, {'error': str(exc)})
            return
        except Exception as exc:
            self._respond_json(500, {'error': 'Analysis failed: ' + str(exc)})
            return

        try:
            reason_counts = db.get_decision_reason_counts()
            proposal = cv_profile.build_proposal(
                analysis,
                preferences=preferences,
                current_profile=_profile_for_scope(scope),
                current_focus=_enabled_keywords('focus', scope),
                current_exclude=_enabled_keywords('exclude', scope),
                reason_counts=reason_counts,
            )
            proposal['warnings'] = warnings + proposal.get('warnings', [])
            db.save_candidate_profile(analysis)
            impact = _impact(
                proposal['profile'],
                [item['value'] for item in proposal['exclude'] if item['checked']],
                proposal['focus'],
                strictness=data.get('strictness', 'balanced'),
                scope=data.get('scope', 'global'),
                mode='add',
            )
        except Exception as exc:
            self._respond_json(500, {'error': 'Could not build the proposal: ' + str(exc)})
            return

        self._respond_json(200, {
            'proposal': proposal,
            'impact': impact,
            'reason_counts': reason_counts,
            'warnings': warnings,
        })

    def _handle_profile_preview(self):
        data = self._read_json()
        try:
            profile = cv_profile.clean_profile(data.get('profile') or {})
            focus = cv_profile.clean_keyword_list(data.get('focus') or [])
            exclude = cv_profile.clean_keyword_list(data.get('exclude') or [])
            impact = _impact(
                profile, exclude, focus,
                strictness=data.get('strictness', 'balanced'),
                scope=data.get('scope', 'global'),
                mode=data.get('mode', 'add'),
            )
        except Exception as exc:
            self._respond_json(400, {'error': 'Could not preview that profile: ' + str(exc)})
            return
        self._respond_json(200, {'impact': impact})

    def _handle_profile_apply(self):
        data = self._read_json()
        try:
            profile = cv_profile.clean_profile(data.get('profile') or {})
            focus = cv_profile.clean_keyword_list(data.get('focus') or [])
            exclude = cv_profile.clean_keyword_list(data.get('exclude') or [])
        except Exception as exc:
            self._respond_json(400, {'error': 'Invalid profile: ' + str(exc)})
            return

        requested = data.get('scope', 'global')
        if requested == 'both':
            scopes = list(db.KEYWORD_SCOPES)
        elif requested in db.KEYWORD_SCOPES:
            scopes = [requested]
        else:
            scopes = ['global']
        mode = 'replace' if data.get('mode') == 'replace' else 'add'

        if not db.save_scoring_profile(profile):
            self._respond_json(500, {'error': 'Could not save the scoring profile.'})
            return

        if not db.apply_profile_keywords(profile, focus, exclude, mode, scopes):
            self._respond_json(500, {
                'error': 'Could not save the imported keywords. Check the database and try again.',
            })
            return

        # CV import always targets the Custom workspace, so make that visible.
        _set_custom_profile(scopes)
        _load_scoring_profile()
        _build_dashboard()
        self._respond_json(200, {
            'status': 'ok',
            'reload': True,
            'focus_count': len(focus),
            'exclude_count': len(exclude),
            'scope': requested if requested in ('global', 'local', 'both') else 'global',
            'scopes': scopes,
            'mode': mode,
        })

    def _handle_profile_reset(self):
        db.delete_setting('scoring_profile')
        _load_scoring_profile()
        # Reset affects only the editable workspace, so both scopes must show
        # the workspace they were just reset onto.
        _set_custom_profile(db.KEYWORD_SCOPES)
        _build_dashboard()
        self._respond_json(200, {'status': 'ok', 'reload': True})

    def _handle_weights_save(self):
        """Persist only the score weights, leaving keyword lists untouched."""
        data = self._read_json()
        merged = merge_weight_overrides(db.get_scoring_profile(), data.get('weights'))
        if not merged:
            self._respond_json(400, {
                'error': 'Send at least one numeric weight (0-100, or -100-0 for dealbreakers).',
            })
            return
        if not db.save_scoring_profile(merged):
            self._respond_json(500, {'error': 'Could not save the score weights.'})
            return

        _load_scoring_profile()
        # Saved weights belong to the Custom workspace; a tier profile would
        # ignore them, so switching makes the edit visible.
        _set_custom_profile(db.KEYWORD_SCOPES)
        _build_dashboard()
        payload = _weights_payload()
        payload['status'] = 'ok'
        self._respond_json(200, payload)

    def _handle_set_active_profile(self):
        """Select the read-only tier profile or the Custom workspace."""
        data = self._read_json()
        scope = data.get('scope')
        profile_id = data.get('profile_id')
        if scope not in db.KEYWORD_SCOPES:
            self._respond_json(400, {'error': 'scope must be global or local'})
            return
        if not isinstance(profile_id, str) or not profile_id.strip():
            self._respond_json(400, {'error': 'profile_id is required'})
            return
        profile_id = profile_id.strip()[:80]

        if profile_id != 'custom':
            profile = _v2_profile_map.get(profile_id)
            if not profile or profile.get('scope') != scope:
                self._respond_json(400, {
                    'error': 'Unknown profile for this scope.',
                })
                return
        if not db.set_active_profile_id(scope, profile_id):
            self._respond_json(500, {'error': 'Could not save the active profile.'})
            return

        _build_dashboard()
        payload = _profiles_payload()
        payload['status'] = 'ok'
        self._respond_json(200, payload)

    def _handle_profiles_reload(self):
        """Re-read the v2 file without restarting the server."""
        ok = _reload_tier_profiles()
        _build_dashboard()
        payload = _profiles_payload()
        payload['status'] = 'ok' if ok else 'error'
        if not ok:
            payload['error'] = _v2_profiles_error or 'Could not load v2 tier profiles.'
            self._respond_json(500, payload)
            return
        self._respond_json(200, payload)

    def _handle_local_sites_scan(self):
        data = self._read_json()
        text = str(data.get('text') or '')[:20000]
        urls = extract_urls(text)
        if not urls:
            self._respond_json(400, {
                'error': 'Paste a link or a WhatsApp message containing a link.',
            })
            return

        results = []
        for url in urls:
            try:
                result = scan_career_site({'url': url})
            except Exception as exc:
                results.append({
                    'input_url': url,
                    'error': str(exc) or 'Could not read that link.',
                    'jobs': [],
                    'warnings': [],
                })
                continue
            result['token'] = _store_scan(result)
            results.append(result)

        self._respond_json(200, {'results': results})

    def _handle_local_sites_apply(self):
        global _local_jobs
        data = self._read_json()
        token = str(data.get('token') or '')
        cached = _get_scan(token)
        if not cached:
            self._respond_json(400, {
                'error': 'That scan expired. Scan the link again before importing.',
            })
            return

        watch = bool(data.get('watch', True))
        requested = data.get('jobs')
        if isinstance(requested, list):
            requested_urls = {str(url) for url in requested}
            jobs = [job for job in cached['jobs'] if job.get('url') in requested_urls]
        else:
            jobs = list(cached['jobs'])

        if not jobs and not watch:
            self._respond_json(400, {
                'error': 'Select at least one role, or choose to watch the page.',
            })
            return

        watched = False
        if watch:
            try:
                sites = db.get_local_sites()
            except Exception:
                sites = []
            key = _site_key(cached['resolved_url'])
            existing = next(
                (site for site in sites if _site_key(site.get('url', '')) == key),
                None,
            )
            if existing:
                existing['enabled'] = True
                existing['label'] = existing.get('label') or cached.get('label') or ''
            else:
                sites.append({
                    'url': cached['resolved_url'],
                    'label': cached.get('label') or '',
                    'enabled': True,
                })
            if not db.save_local_sites(sites):
                self._respond_json(500, {'error': 'Could not save the watched source.'})
                return
            watched = True

        if jobs:
            _load_jobs_from_db()
            try:
                stored = _store_batch(jobs, 'local')
            except Exception as exc:
                print('[DB] Could not store the imported Local batch:', exc)
                stored = jobs
            _local_jobs = _deduplicate_jobs((_local_jobs or []) + stored)
            _build_dashboard()

        self._respond_json(200, {
            'status': 'ok',
            'imported': len(jobs),
            'watched': watched,
            'site_count': len(db.get_local_sites()),
        })

    def _handle_local_sites_state(self):
        data = self._read_json()
        url = str(data.get('url') or '').strip()
        enabled = bool(data.get('enabled', True))
        sites = db.get_local_sites()
        key = _site_key(url)
        found = False
        for site in sites:
            if _site_key(site.get('url', '')) == key:
                site['enabled'] = enabled
                found = True
                break
        if not found:
            self._respond_json(404, {'error': 'That source is not in the watchlist.'})
            return
        if not db.save_local_sites(sites):
            self._respond_json(500, {'error': 'Could not update the watched source.'})
            return
        self._respond_json(200, {'status': 'ok', 'sites': db.get_local_sites()})

    def _handle_local_sites_delete(self):
        data = self._read_json()
        url = str(data.get('url') or '').strip()
        key = _site_key(url)
        sites = [
            site for site in db.get_local_sites()
            if _site_key(site.get('url', '')) != key
        ]
        if not db.save_local_sites(sites):
            self._respond_json(500, {'error': 'Could not remove the watched source.'})
            return
        self._respond_json(200, {'status': 'ok', 'sites': db.get_local_sites()})

    def do_GET(self):
        global _pipeline_running
        path = urlparse(self.path).path

        if path == '/':
            _load_jobs_from_db()
            # Pipelines and every mutating API rebuild the file themselves.
            # Rebuilding on each page load made a 750-job dashboard take ~5s,
            # which kept the loading page from ever finishing its redirect.
            if not DASHBOARD_PATH.exists() or DASHBOARD_PATH.stat().st_size == 0:
                try:
                    _build_dashboard()
                except Exception as e:
                    print('[Dashboard] Rebuild failed:', e)
            # Hold the build lock while reading so a concurrent pipeline
            # rebuild cannot truncate the file mid-response.
            with _dashboard_lock:
                self._serve_file(DASHBOARD_PATH, 'text/html; charset=utf-8')
        elif path.startswith('/static/'):
            self._serve_static(path[len('/static/'):])
        elif path in ('/favicon.ico', '/favicon-32.png'):
            self._serve_static('favicon-32.png')
        elif path in ('/icon-64.png', '/apple-touch-icon.png', '/icon-512.png'):
            self._serve_static(path.lstrip('/'))
        elif path.startswith('/run'):
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            mode = params.get('mode', ['all'])[0]
            _start_pipeline(mode)
            self._respond(200, LOADING_PAGE.encode('utf-8'), 'text/html; charset=utf-8')
        elif path == '/status':
            status = {"running": _pipeline_running}
            body = json.dumps(status).encode('utf-8')
            self._respond(200, body, 'application/json')
        elif path == '/applied':
            self._serve_decisions_page('applied')
        elif path == '/hidden':
            self._serve_decisions_page('dismissed')
        elif path == '/api/keywords':
            payload = {
                scope: db.get_keywords(scope)
                for scope in db.KEYWORD_SCOPES
            }
            payload['focus'] = payload['global']['focus']
            payload['exclude'] = payload['global']['exclude']
            body = json.dumps(payload).encode('utf-8')
            self._respond(200, body, 'application/json')
        elif path == '/api/profile':
            self._respond_json(200, _api_profile())
        elif path == '/api/profiles':
            self._respond_json(200, _profiles_payload())
        elif path == '/api/weights':
            scope = parse_qs(urlparse(self.path).query).get('scope', ['global'])[0]
            self._respond_json(200, _weights_payload(scope))
        elif path == '/api/keyword-workspace':
            self._respond_json(200, _workspace_payload())
        elif path == '/api/local-sites':
            self._respond_json(200, {'sites': db.get_local_sites()})
        elif path == '/api/discovery-queries':
            self._respond_json(200, {'queries': db.get_discovery_queries()})
        elif path == '/api/hn':
            self._respond_json(200, _hn_payload())
        elif path == '/api/jobs':
            _load_jobs_from_db()
            strictness = parse_qs(urlparse(self.path).query).get(
                'strictness', ['balanced']
            )[0]
            if strictness not in ('strict', 'balanced', 'lenient'):
                strictness = 'balanced'
            body = json.dumps(_api_jobs(strictness)).encode('utf-8')
            self._respond(200, body, 'application/json')
        elif path == '/api/jobs/dropped':
            self._respond_json(200, _dropped_jobs_payload())
        elif path == '/api/decisions':
            status = parse_qs(urlparse(self.path).query).get('status', [None])[0]
            if status not in ('applied', 'dismissed'):
                status = None
            body = json.dumps(db.get_decisions(status)).encode('utf-8')
            self._respond(200, body, 'application/json')
        else:
            self._respond(404, b'Not found')

    def do_POST(self):
        path = urlparse(self.path).path

        if path == '/refresh':
            _start_pipeline('all')
            self._respond(200, b'{"status":"ok"}', 'application/json')
        elif path == '/api/keywords/add':
            data = self._read_json()
            try:
                kw_type = data.get('type', 'focus')
                value = data.get('value', '')
                scope = data.get('scope', 'global')
                weight_group = data.get('weight_group', data.get('group', ''))
                match_scope = data.get('match_scope')
                if value:
                    db.add_keyword(
                        kw_type, value, weight_group, scope,
                        match_scope=match_scope,
                    )
            except Exception:
                pass
            self._respond(200, b'{"status":"ok"}', 'application/json')
        elif path == '/api/keywords/delete':
            data = self._read_json()
            try:
                kw_type = data.get('type', 'focus')
                values = data.get('values', [])
                scope = data.get('scope', 'global')
                if values:
                    db.delete_keywords(kw_type, values, scope)
            except Exception:
                pass
            self._respond(200, b'{"status":"ok"}', 'application/json')
        elif path == '/api/keywords/state':
            data = self._read_json()
            try:
                kw_type = data.get('type', 'focus')
                states = data.get('states', {})
                scope = data.get('scope', 'global')
                db.set_keyword_states(kw_type, states, scope)
            except Exception:
                pass
            self._respond(200, b'{"status":"ok"}', 'application/json')
        elif path == '/api/keyword-workspace':
            data = self._read_json()
            scopes = data.get('scopes')
            if not isinstance(scopes, dict) or any(
                not isinstance(scopes.get(scope), (list, tuple))
                for scope in db.KEYWORD_SCOPES
            ):
                self._respond_json(400, {
                    'error': 'Send both Global and Local keyword lists.',
                })
                return
            if not db.save_workspace(data.get('weights'), scopes):
                self._respond_json(400, {
                    'error': 'Could not save: add at least one weight and valid keywords.',
                })
                return
            # The workspace editor always writes the Custom lists for both
            # scopes, so both selectors must show what was just saved.
            _set_custom_profile(db.KEYWORD_SCOPES)
            _load_scoring_profile()
            _build_dashboard()
            payload = _workspace_payload()
            payload['status'] = 'ok'
            self._respond_json(200, payload)
        elif path == '/api/decisions':
            data = self._read_json()
            key = str(data.get('key') or '').strip()[:500]
            status = data.get('status')
            if not key or status not in ('applied', 'dismissed'):
                self._respond(400, b'{"error":"invalid decision"}', 'application/json')
                return
            reason = str(data.get('reason') or '').strip()
            note = str(data.get('note') or '').strip()
            job = data.get('job') if isinstance(data.get('job'), dict) else {}
            ok = db.set_decision(key, status, reason, note, job)
            if not ok:
                self._respond(500, b'{"error":"could not save decision"}', 'application/json')
                return
            payload = {'status': 'ok'}
            payload.update(_decision_counts())
            self._respond(200, json.dumps(payload).encode('utf-8'), 'application/json')
        elif path == '/api/decisions/delete':
            data = self._read_json()
            key = str(data.get('key') or '').strip()[:500]
            ok = db.delete_decision(key) if key else True
            if not ok:
                self._respond(500, b'{"error":"could not delete decision"}', 'application/json')
                return
            payload = {'status': 'ok'}
            payload.update(_decision_counts())
            self._respond(200, json.dumps(payload).encode('utf-8'), 'application/json')
        elif path == '/api/hn/refresh':
            started = _start_hn_refresh()
            self._respond_json(200, {
                'status': 'started' if started else 'busy',
                'refreshing': True,
            })
        elif path == '/api/profile/extract':
            self._handle_profile_extract()
        elif path == '/api/llm/test':
            self._handle_llm_test()
        elif path == '/api/profile/analyze':
            self._handle_profile_analyze()
        elif path == '/api/profile/preview':
            self._handle_profile_preview()
        elif path == '/api/profile/apply':
            self._handle_profile_apply()
        elif path == '/api/profile/reset':
            self._handle_profile_reset()
        elif path == '/api/profile/active':
            self._handle_set_active_profile()
        elif path == '/api/profiles/reload':
            self._handle_profiles_reload()
        elif path == '/api/weights':
            self._handle_weights_save()
        elif path == '/api/local-sites/scan':
            self._handle_local_sites_scan()
        elif path == '/api/local-sites/apply':
            self._handle_local_sites_apply()
        elif path == '/api/local-sites/state':
            self._handle_local_sites_state()
        elif path == '/api/local-sites/delete':
            self._handle_local_sites_delete()
        elif path == '/api/export':
            self._handle_export()
        elif path == '/api/discovery-queries':
            data = self._read_json()
            queries = data.get('queries')
            if not isinstance(queries, list):
                self._respond_json(400, {'error': 'Send a list of search queries.'})
                return
            if not db.save_discovery_queries(queries):
                self._respond_json(500, {'error': 'Could not save the discovery searches.'})
                return
            self._respond_json(200, {
                'status': 'ok',
                'queries': db.get_discovery_queries(),
            })
        elif path == '/run':
            data = self._read_json()
            mode = data.get('mode', 'all')
            _start_pipeline(mode)
            self._respond(200, b'{"status":"ok"}', 'application/json')
        else:
            self._respond(404, b'Not found')

    def _serve_static(self, relative_path):
        root = DASHBOARD_STATIC_DIR.resolve()
        candidate = (root / relative_path).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            self._respond(404, b'Not found')
            return
        if not candidate.is_file():
            self._respond(404, b'Not found')
            return
        content_type = STATIC_CONTENT_TYPES.get(
            candidate.suffix.lower(), 'application/octet-stream'
        )
        self._serve_file(candidate, content_type)

    def _serve_file(self, filename, content_type):
        try:
            with open(filename, 'rb') as f:
                data = f.read()
        except FileNotFoundError:
            self._respond(404, b'File not found.')
            return
        try:
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', len(data))
            self.send_header('Cache-Control', 'no-store, max-age=0')
            self.end_headers()
            self.wfile.write(data)
        except _CLIENT_DISCONNECT_ERRORS:
            return

    def _respond(self, code, body, content_type='text/plain', extra_headers=None):
        try:
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', len(body))
            self.send_header('Cache-Control', 'no-store, max-age=0')
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)
        except _CLIENT_DISCONNECT_ERRORS:
            return

    def _handle_export(self):
        """Download the roles the dashboard is currently showing."""
        body, error = self._read_raw_body(25 * 1024 * 1024)
        if error == 'too_large':
            self._respond_json(413, {'error': 'That export is too large.'})
            return
        if error:
            self._respond_json(400, {'error': 'Could not read the export request.'})
            return
        try:
            payload = json.loads(body.decode('utf-8'))
            filename, content_type, data = export_results.build_export(payload)
        except export_results.ExportError as exc:
            self._respond_json(400, {'error': str(exc)})
            return
        except Exception:
            self._respond_json(500, {'error': 'Could not build that export.'})
            return
        self._respond(200, data, content_type, {
            'Content-Disposition': f'attachment; filename="{filename}"',
        })

    def log_message(self, fmt, *args):
        pass


if __name__ == '__main__':
    _prompt_for_missing_api_key()
    _seed_discovery_queries()
    _load_jobs_from_db()
    _build_dashboard()

    server = ThreadingHTTPServer((HOST, PORT), DashboardHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    url = f'http://localhost:{PORT}'
    try:
        print(f'[Web] Dashboard live at {url} (bound to {HOST})')
    except Exception:
        print(f'Dashboard live at {url}')
    print('   Press Ctrl+C to stop.\n')

    webbrowser.open(url)

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print('\nShutting down server...')
        server.shutdown()
