import os
import re
import json
from datetime import datetime, timezone
from urllib.parse import urlparse

from .normalization import strip_remoteok_block, unescape_html
from .paths import DASHBOARD_PATH
from . import freshness, location_rank
from fetchers.fetch_ats_jobs import origin_label as ats_origin_label
from fetchers.fetch_hn_jobs import origin_label as hn_origin_label


DASHBOARD_SHELL = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="theme-color" content="#0b0f19">
<meta name="description" content="J-Search — local-first job triage, scoring and application tracking.">
<title>J-Search — Your Digital Navigator</title>
<link rel="icon" type="image/png" sizes="32x32" href="/static/favicon-32.png">
<link rel="icon" type="image/png" sizes="64x64" href="/static/icon-64.png">
<link rel="icon" type="image/png" sizes="512x512" href="/static/icon-512.png">
<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">
<script>window.__JSEARCH_BOOTSTRAP__ = __BOOTSTRAP_JSON__;</script>
<link rel="stylesheet" href="/static/app.css">
<script type="module" src="/static/app.js"></script>
</head>
<body>
<div id="root"></div>
</body>
</html>
"""


BLOCKED_DOMAINS = {
    "linkedin.com",
    "glassdoor.com",
    "ziprecruiter.com",
    "monster.com",
    "careerbuilder.com",
    "dice.com",
    "hired.com",
    "ladders.com",
    "simplyhired.com",
}


DEFAULT_SCORING_CONFIG = {
    "preset": "balanced",
    "core_skills": ["postgresql", "supabase", "react native", "electron", "typescript", "react", "postgres", "expo", "fullstack", "full-stack", "backend"],
    "core_weight": 8,
    "ai_skills": ["mcp", "model context protocol", "llm", "ai agent", "claude", "sqlite", "data science", "python"],
    "ai_weight": 5,
    "good_matches": ["nairobi", "remote", "hybrid", "mid-level", "mid level", "contract", "point of sale"],
    "good_weight": 5,
    "pos_skills": ["pos"],
    "pos_weight": 5,
    "dealbreakers": ["senior", "lead", "staff", "architect", "manager", "10+ years", "8+ years", "phd", "clearance required"],
    "dealbreaker_weight": -30,
    "enforce_dealbreakers_remote": True,
    "min_score_remote": 5,
    "enforce_dealbreakers_local": False,
    "min_score_local": 0,
}


PROFILE_VERSION = 1

# Fields that can be stored in the settings table. Presets own thresholds and
# enforcement; the profile owns only the vocabulary and weights.
PROFILE_FIELDS = (
    "core_skills", "core_weight",
    "ai_skills", "ai_weight",
    "good_matches", "good_weight",
    "pos_skills", "pos_weight",
    "dealbreakers", "dealbreaker_weight",
)

# The editable score weights, in the order the dashboard shows them. `list_field`
# points at the keyword list each weight applies to. POS is a normal, editable
# group like the rest.
WEIGHT_GROUPS = (
    {
        "key": "core_weight",
        "list_field": "core_skills",
        "label": "Core skills",
        "description": "Your strongest stack keywords. Every match adds the full core weight.",
        "tone": "cyan",
        "min": 0,
        "max": 100,
    },
    {
        "key": "ai_weight",
        "list_field": "ai_skills",
        "label": "AI & infrastructure",
        "description": "AI, data and tooling keywords. Each match adds the AI weight.",
        "tone": "blue",
        "min": 0,
        "max": 100,
    },
    {
        "key": "good_weight",
        "list_field": "good_matches",
        "label": "Good matches",
        "description": "Location, work style and general fit terms such as remote, hybrid or Nairobi.",
        "tone": "emerald",
        "min": 0,
        "max": 100,
    },
    {
        "key": "pos_weight",
        "list_field": "pos_skills",
        "label": "POS systems",
        "description": "Point-of-sale terms such as pos, till or checkout. Each match adds the POS weight.",
        "tone": "amber",
        "min": 0,
        "max": 100,
    },
    {
        "key": "dealbreaker_weight",
        "list_field": "dealbreakers",
        "label": "Dealbreakers",
        "description": "Red flags such as senior, lead or 10+ years. Each match subtracts this penalty.",
        "tone": "rose",
        "min": -100,
        "max": 0,
    },
)

WEIGHT_FIELDS = tuple(group["key"] for group in WEIGHT_GROUPS)

# Scoring-path limits. Custom flat lists and v2 named groups share these so a
# long dealbreaker list is scored in full instead of silently losing its tail.
MAX_KEYWORD_LENGTH = 60
MAX_GROUP_TERMS = 300
MAX_PROFILE_TERMS = MAX_GROUP_TERMS

# The CV/LLM proposal and apply endpoints are review gates, so they keep the
# smaller legacy intake caps. Scoring paths must not use this map.
PROFILE_INTAKE_LIMITS = {
    "core_skills": 60,
    "ai_skills": 40,
    "good_matches": 40,
    "pos_skills": 40,
    "dealbreakers": 40,
}

_PROFILE_LIST_FIELDS = tuple(PROFILE_INTAKE_LIMITS)

_PROFILE_WEIGHT_RANGES = {
    "core_weight": (0, 100),
    "ai_weight": (0, 100),
    "good_weight": (0, 100),
    "pos_weight": (0, 100),
    "dealbreaker_weight": (-100, 0),
}

# Every scoring group is matched against one of these slices of a posting.
GROUP_SCOPES = ("title", "body", "both")
MAX_GROUP_NAME_LENGTH = 80

_LEGACY_POSITIVE_GROUPS = (
    ("core_skills", "core_weight", "Core skills"),
    ("ai_skills", "ai_weight", "AI & infrastructure"),
    ("good_matches", "good_weight", "Good matches"),
    ("pos_skills", "pos_weight", "POS systems"),
)


def _normalise_term(value):
    """Normalise one keyword for scoring, or return an empty string."""
    if not isinstance(value, str):
        return ""
    value = " ".join(value.lower().split()).strip(" ,;:")
    if not value or len(value) > MAX_KEYWORD_LENGTH:
        return ""
    return value


def _normalise_terms(values, max_terms=MAX_GROUP_TERMS):
    if not isinstance(values, (list, tuple)):
        return []
    out = []
    seen = set()
    for value in values:
        term = _normalise_term(value)
        if not term or term in seen:
            continue
        seen.add(term)
        out.append(term)
        if len(out) >= max_terms:
            break
    return out


def normalize_group(group, kind="positive", max_terms=MAX_GROUP_TERMS):
    """Return one safe scoring group, or None when it has no usable content.

    ``kind`` is ``positive`` (adds points and appears as a match) or
    ``dealbreaker`` (subtracts points and, unless ``red_flag`` is false,
    appears as a red flag).
    """
    if not isinstance(group, dict):
        return None
    name = " ".join(str(group.get("name") or "").split())[:MAX_GROUP_NAME_LENGTH]
    if not name:
        return None
    try:
        weight = int(group.get("weight"))
    except (TypeError, ValueError):
        return None
    scope = str(group.get("scope") or "both").strip().lower()
    if scope not in GROUP_SCOPES:
        scope = "both"
    keywords = _normalise_terms(group.get("keywords"), max_terms)
    if not keywords:
        return None

    if kind == "dealbreaker":
        weight = max(-100, min(0, weight))
        red_flag = bool(group.get("red_flag", True))
        only_with_other_match = False
    else:
        weight = max(0, min(100, weight))
        red_flag = False
        only_with_other_match = group.get("only_with_other_match") is True
    return {
        "name": name,
        "weight": weight,
        "scope": scope,
        "keywords": keywords,
        "kind": "dealbreaker" if kind == "dealbreaker" else "positive",
        "red_flag": red_flag,
        "only_with_other_match": only_with_other_match,
    }


def normalize_group_list(groups, kind="positive", max_terms=MAX_GROUP_TERMS):
    """Normalise a list of groups, dropping invalid or duplicate names."""
    if not isinstance(groups, (list, tuple)):
        return []
    out = []
    seen = set()
    for raw in groups:
        group = normalize_group(raw, kind, max_terms)
        if not group:
            continue
        key = group["name"].lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(group)
    return out


def _legacy_positive_groups(config):
    scopes = config.get("group_scopes")
    scopes = scopes if isinstance(scopes, dict) else {}
    groups = []
    for field, weight_key, label in _LEGACY_POSITIVE_GROUPS:
        keywords = _normalise_terms(config.get(field) or [])
        if not keywords:
            continue
        try:
            weight = int(config.get(weight_key, DEFAULT_SCORING_CONFIG[weight_key]))
        except (TypeError, ValueError):
            weight = int(DEFAULT_SCORING_CONFIG[weight_key])
        group = normalize_group({
            "name": label,
            "weight": weight,
            "scope": scopes.get(field, "both"),
            "keywords": keywords,
        }, "positive")
        if group:
            groups.append(group)
    return groups


def _legacy_dealbreaker_groups(config):
    keywords = _normalise_terms(
        config.get("dealbreakers", DEFAULT_SCORING_CONFIG["dealbreakers"])
    )
    if not keywords:
        return []
    scopes = config.get("group_scopes")
    scopes = scopes if isinstance(scopes, dict) else {}
    try:
        weight = int(
            config.get("dealbreaker_weight", DEFAULT_SCORING_CONFIG["dealbreaker_weight"])
        )
    except (TypeError, ValueError):
        weight = int(DEFAULT_SCORING_CONFIG["dealbreaker_weight"])
    group = normalize_group({
        "name": "Dealbreakers",
        "weight": weight,
        "scope": scopes.get("dealbreakers", "both"),
        "keywords": keywords,
        "red_flag": True,
    }, "dealbreaker")
    return [group] if group else []


def compile_legacy_groups(config):
    """Compile the flat profile model into the one normalised group list."""
    return _legacy_positive_groups(config) + _legacy_dealbreaker_groups(config)


def scoring_groups(config):
    """The groups score_job walks: explicit groups or the flat legacy model."""
    groups = config.get("groups") if isinstance(config, dict) else None
    if isinstance(groups, list):
        return groups
    return compile_legacy_groups(config or {})


def title_text(job):
    return unescape_html(job.get("title", "") or "").lower()


def body_text(job):
    """Description text used for scoring. Teasers are title-only postings."""
    if job.get("teaser"):
        return ""
    return strip_remoteok_block(unescape_html(job.get("desc", "") or "")).lower()


def job_text(job):
    """The posting text used for highlight/hide filters and full-text groups."""
    return (title_text(job) + " " + body_text(job)).strip()


def normalize_scoring_profile(profile):
    """Return only valid, normalised profile overrides.

    Unknown keys, wrong types and empty strings are dropped. This is the
    boundary between stored/HTTP data and the scoring engine.
    """
    if not isinstance(profile, dict):
        return {}

    clean = {}
    for field in _PROFILE_LIST_FIELDS:
        if field not in profile:
            continue
        values = profile[field]
        if not isinstance(values, (list, tuple)):
            continue
        out = []
        seen = set()
        for value in values:
            if not isinstance(value, str):
                continue
            value = " ".join(value.lower().split()).strip(" ,;:")
            if not value or len(value) > MAX_KEYWORD_LENGTH or value in seen:
                continue
            seen.add(value)
            out.append(value)
            if len(out) >= MAX_PROFILE_TERMS:
                break
        clean[field] = out

    for field, (low, high) in _PROFILE_WEIGHT_RANGES.items():
        if field not in profile:
            continue
        try:
            value = int(profile[field])
        except (TypeError, ValueError):
            continue
        clean[field] = max(low, min(high, value))

    # V2 profiles use named groups with their own scopes and weights. They are
    # preserved here so the loader and score_job share one code path with the
    # legacy flat lists.
    if "groups" in profile:
        clean["groups"] = normalize_group_list(profile.get("groups"), "positive")
    if "dealbreaker_groups" in profile:
        clean["dealbreaker_groups"] = normalize_group_list(
            profile.get("dealbreaker_groups"), "dealbreaker"
        )
    if "group_scopes" in profile and isinstance(profile.get("group_scopes"), dict):
        scopes = {}
        for field, scope in profile["group_scopes"].items():
            if field in _PROFILE_LIST_FIELDS and scope in GROUP_SCOPES:
                scopes[field] = scope
        if scopes:
            clean["group_scopes"] = scopes

    return clean


def get_scoring_config(preset=None, profile=None):
    """Build a scoring config from defaults, a saved profile and a preset.

    Every list is rebuilt so callers can never mutate DEFAULT_SCORING_CONFIG
    through a returned config. Both the legacy flat profile and a v2 profile's
    named groups are compiled into ``config['groups']``; score_job walks only
    that list.
    """
    config = {}
    for key, value in DEFAULT_SCORING_CONFIG.items():
        config[key] = list(value) if isinstance(value, list) else value

    normalized = normalize_scoring_profile(profile or {})
    group_scopes = normalized.pop("group_scopes", {})
    explicit_groups = normalized.pop("groups", None)
    explicit_dealbreakers = normalized.pop("dealbreaker_groups", None)
    for key, value in normalized.items():
        config[key] = list(value) if isinstance(value, list) else value

    config["group_scopes"] = dict(group_scopes)
    if explicit_groups is not None or explicit_dealbreakers is not None:
        groups = list(explicit_groups) if explicit_groups is not None else _legacy_positive_groups(config)
        groups += (
            list(explicit_dealbreakers)
            if explicit_dealbreakers is not None
            else _legacy_dealbreaker_groups(config)
        )
        config["groups"] = groups
    else:
        config["groups"] = compile_legacy_groups(config)

    if preset == "strict":
        config["enforce_dealbreakers_remote"] = True
        config["min_score_remote"] = 10
        config["enforce_dealbreakers_local"] = True
        config["min_score_local"] = 3
    elif preset == "lenient":
        config["enforce_dealbreakers_remote"] = False
        config["min_score_remote"] = 0
        config["enforce_dealbreakers_local"] = False
        config["min_score_local"] = -10
    else:
        preset = "balanced"

    config["preset"] = preset
    return config


def effective_profile(profile=None):
    """A full, JSON-safe profile for the UI and the settings table."""
    config = get_scoring_config("balanced", profile)
    result = {"version": PROFILE_VERSION}
    for field in PROFILE_FIELDS:
        value = config[field]
        result[field] = list(value) if isinstance(value, list) else value
    return result


def profile_from_config(config):
    """Flat profile (weights + lists) for a resolved per-scope config."""
    result = {"version": PROFILE_VERSION}
    for field in PROFILE_FIELDS:
        value = config.get(field, DEFAULT_SCORING_CONFIG.get(field))
        result[field] = list(value) if isinstance(value, list) else value
    return result


def weights_view(config=None, profile=None):
    """Everything the weights form needs to show and explain the scoring scale."""
    config = config or DEFAULT_SCORING_CONFIG

    groups = []
    for definition in WEIGHT_GROUPS:
        item = dict(definition)
        item["weight"] = int(config.get(definition["key"], DEFAULT_SCORING_CONFIG[definition["key"]]))
        item["keywords"] = list(config.get(definition["list_field"], []))
        item["system"] = False
        groups.append(item)

    return {
        "weights": {group["key"]: group["weight"] for group in groups},
        "defaults": {key: int(DEFAULT_SCORING_CONFIG[key]) for key in WEIGHT_FIELDS},
        "groups": groups,
        "profile": effective_profile(profile),
    }


def merge_weight_overrides(profile, weights):
    """Merge validated weight changes into the stored profile.

    Returns an empty dict when no valid weight was supplied, so callers can tell
    a bad request from a successful merge.
    """
    if not isinstance(weights, dict):
        return {}
    clean = normalize_scoring_profile({
        key: value for key, value in weights.items() if key in WEIGHT_FIELDS
    })
    if not clean:
        return {}
    merged = dict(normalize_scoring_profile(profile or {}))
    merged.update(clean)
    return normalize_scoring_profile(merged)


def _is_blocked(url: str) -> bool:
    try:
        host = urlparse(url).netloc.lower()
        host = host.removeprefix("www.")
        return any(host == blocked or host.endswith("." + blocked) for blocked in BLOCKED_DOMAINS)
    except Exception:
        return False


def job_key(url, title='', company='', location=''):
    """Stable identity for a posting across scrapes.

    jobs.id is not stable because save_jobs() uses INSERT OR REPLACE, so
    decisions are keyed on this value instead. Scheme, query string, fragment
    and a leading www. are ignored; URL-less jobs fall back to their details.
    """
    url = (url or '').strip()
    try:
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        if host.startswith('www.'):
            host = host[4:]
        scheme = parsed.scheme.lower()
        if scheme in ('http', 'https') and host:
            normalized = (host + parsed.path).lower().rstrip('/')
        else:
            normalized = ''
    except Exception:
        normalized = ''

    if not normalized:
        normalized = f"{title or ''}|{company or ''}|{location or ''}".lower().strip()
    return normalized or 'unknown'


def _matches_skill(text, skill):
    """Match one configured keyword against lower-cased job text.

    Both ends are guarded with explicit ASCII lookarounds. ``\\b`` alone was
    not enough for punctuation terms (``c++17``, ``.NET8``, ``node.jsx``) and
    Python's Unicode-aware ``\\w`` disagreed with JavaScript. ASCII lookarounds
    give the scorer and the dashboard the same boundary rule.
    """
    skill = " ".join(str(skill or "").lower().split())
    if not skill:
        return False
    pattern = r"(?<![A-Za-z0-9_])" + re.escape(skill) + r"(?![A-Za-z0-9_])"
    return re.search(pattern, text) is not None


def score_job(job, config=None):
    if config is None:
        config = DEFAULT_SCORING_CONFIG

    texts = {
        "title": title_text(job),
        "body": body_text(job),
    }
    texts["both"] = (texts["title"] + " " + texts["body"]).strip()

    score = 0
    matches_found = []
    red_flags_found = []
    match_keys = set()
    red_flag_keys = set()

    groups = scoring_groups(config)
    group_hits = []
    for group in groups:
        text = texts.get(group.get("scope"), texts["both"])
        group_hits.append([
            word for word in group.get("keywords") or []
            if _matches_skill(text, word)
        ])

    # A positive group with only_with_other_match is a bonus. It contributes
    # only when an ungated positive group also matched. The gate itself never
    # counts as support, so two gated groups cannot bootstrap each other.
    supported = any(
        group.get("kind") != "dealbreaker"
        and not group.get("only_with_other_match")
        and hits
        for group, hits in zip(groups, group_hits)
    )

    for group, hits in zip(groups, group_hits):
        if (
            group.get("kind") != "dealbreaker"
            and group.get("only_with_other_match")
            and not supported
        ):
            continue
        for word in hits:
            weight = int(group.get("weight", 0))
            score += weight
            if group.get("kind") == "dealbreaker":
                if group.get("red_flag", True) and word not in red_flag_keys:
                    red_flag_keys.add(word)
                    red_flags_found.append(word)
            elif word not in match_keys:
                match_keys.add(word)
                matches_found.append(word)

    return score, matches_found, red_flags_found


def keyword_match_text(job, match_scope="text"):
    """Text a hide keyword runs against: title only, or title plus body."""
    return title_text(job) if str(match_scope or "").lower() == "title" \
        else job_text(job)


def _exclude_loss_reason(job, exclude_keywords):
    """First enabled hide keyword that matches, in dashboard order."""
    for item in exclude_keywords or ():
        if isinstance(item, str):
            value = item
            match_scope = "text"
        elif isinstance(item, dict):
            if not item.get("enabled", True):
                continue
            value = item.get("value") or item.get("keyword") or ""
            match_scope = item.get("match_scope") or "text"
        else:
            continue
        value = str(value).strip()
        if not value:
            continue
        if _matches_skill(keyword_match_text(job, match_scope), value):
            return "exclude:" + value.lower()
    return ""


def _redflag_loss_reason(strictness, source, red_flags):
    """The policy flag that blocks this view, when one does."""
    if not red_flags:
        return ""
    if strictness == "strict" or (strictness == "balanced" and source == "global"):
        return "redflag:" + red_flags[0]
    return ""


def _score_loss_reason(config, strictness, source, score):
    """The score threshold that blocks this view, when one does."""
    if strictness == "strict":
        if source == "global" and score < config.get("min_score_remote", 10):
            return "score:below-" + str(config.get("min_score_remote", 10))
        if source == "local" and score < config.get("min_score_local", 3):
            return "score:below-" + str(config.get("min_score_local", 3))
    elif strictness == "balanced":
        if source == "global" and score < config.get("min_score_remote", 5):
            return "score:below-" + str(config.get("min_score_remote", 5))
        if source == "local" and score < config.get("min_score_local", 0):
            return "score:below-" + str(config.get("min_score_local", 0))
    return ""


def loss_reason_for_score(job, config, strictness, exclude_keywords,
                          score, red_flags):
    """Loss reason using a score that the caller already computed.

    A red flag is the policy reason even when a hide keyword also matches, so
    the retained strict rule stays legible for roles like job 7581.
    """
    reason = _redflag_loss_reason(strictness, job.get("source"), red_flags)
    if reason:
        return reason
    reason = _exclude_loss_reason(job, exclude_keywords)
    if reason:
        return reason
    return _score_loss_reason(
        config, strictness, job.get("source"), score,
    )


def loss_reason(job, config=None, strictness="balanced", exclude_keywords=()):
    """Why this job is hidden, or an empty string when it is visible.

    Mirrors the dashboard's client-side order: a red flag first, then hide
    keywords, then the score threshold. Visible jobs carry no reason.
    """
    if config is None:
        config = DEFAULT_SCORING_CONFIG
    score, _, red_flags = score_job(job, config)
    return loss_reason_for_score(
        job, config, strictness, exclude_keywords, score, red_flags,
    )


def passes_filters(job, config=None, strictness="balanced", exclude_keywords=()):
    """Python mirror of the dashboard's client-side visibility rules.

    Used for the profile impact preview so the numbers shown in the modal
    match what the dashboard will actually display.
    """
    return not loss_reason(job, config, strictness, exclude_keywords)


def _origin_label(origin):
    return ats_origin_label(origin) or hn_origin_label(origin)


def build_dashboard(remote_jobs=None, local_leads=None, config=None, configs=None,
                    exclude_keys=None, applied_count=0, dismissed_count=0,
                    profile_catalog=None, active_profiles=None,
                    latest_batches=None, exclude_keywords=None,
                    strictness="balanced"):
    remote_jobs = freshness.filter_fresh_jobs(remote_jobs or [])
    local_leads = freshness.filter_fresh_jobs(local_leads or [])
    if config is None:
        config = DEFAULT_SCORING_CONFIG
    configs = configs if isinstance(configs, dict) else {}
    exclude_keys = set(exclude_keys or ())
    if isinstance(exclude_keywords, dict):
        exclude_keywords = {
            source: list(values or ())
            for source, values in exclude_keywords.items()
        }
    else:
        exclude_keywords = {
            "global": list(exclude_keywords or ()),
            "local": list(exclude_keywords or ()),
        }
    scored_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    all_jobs_data = []

    def add_job(job, source):
        if _is_blocked(job.get('url', '')):
            return
        key = job_key(job.get('url', ''), job.get('title', ''),
                      job.get('company', ''), job.get('location', ''))
        if key in exclude_keys:
            return
        job_config = configs.get(source) or config
        score, goods, bads = score_job(job, job_config)
        rank, region_restricted = location_rank.rank_score(
            score, job.get('location'),
        )
        loss = loss_reason_for_score(
            job, job_config, strictness,
            exclude_keywords.get(source) or (), score, bads,
        )
        all_jobs_data.append({
            "id": len(all_jobs_data),
            "key": key,
            "title": job.get('title', ''),
            "company": job.get('company', ''),
            "location": job.get('location', ''),
            "url": job.get('url', '#'),
            "desc": job.get('desc', ''),
            "score": score,
            "rankScore": rank,
            "regionRestricted": region_restricted,
            "matches": goods,
            "redFlags": bads,
            "source": source,
            "teaser": bool(job.get('teaser')),
            "origin": job.get("origin") or "",
            "originLabel": _origin_label(job.get("origin")),
            "profile_id": job_config.get("profile_id") or "custom",
            "profileName": job_config.get("profile_name") or "Custom (workspace)",
            "batch_id": job.get("batch_id"),
            "fetched_under_profile": job.get("fetched_under_profile"),
            "scored_at": scored_at,
            "lossReason": loss or None,
        })

    for job in remote_jobs:
        add_job(job, "global")

    for job in local_leads:
        add_job(job, "local")

    bootstrap = {
        "jobs": all_jobs_data,
        "appliedCount": applied_count,
        "dismissedCount": dismissed_count,
        "profiles": profile_catalog if isinstance(profile_catalog, dict) else {},
        "activeProfiles": active_profiles if isinstance(active_profiles, dict) else {},
        "latestBatches": latest_batches if isinstance(latest_batches, dict) else {},
    }
    bootstrap_json = json.dumps(bootstrap).replace('</', '<\\/')
    html_content = DASHBOARD_SHELL.replace('__BOOTSTRAP_JSON__', bootstrap_json)

    DASHBOARD_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(DASHBOARD_PATH, "w", encoding="utf-8") as f:
        f.write(html_content)

    print("[OK] Dashboard compiled -> " + os.path.realpath(DASHBOARD_PATH))
