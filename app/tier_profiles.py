"""Load tier profiles from the v1 flat file or the v2 named-group file.

The v1 loader maps display names onto the five legacy weight slots. The v2
loader keeps each profile's own group names, scopes and weights, validates the
file independently, and compiles it onto the same scoring engine.
"""

import json
import re
from pathlib import Path

from app.job_dashboard import get_scoring_config

TIER_PATH = Path(__file__).resolve().parents[1] / "jsearch-tier-profiles.json"
TIER_V2_PATH = Path(__file__).resolve().parents[1] / "jsearch-tier-profiles.v2.json"

MAX_V2_GROUP_TERMS = 300
MAX_V2_KEYWORD_LENGTH = 60
MAX_V2_GROUP_NAME_LENGTH = 80
V2_GROUP_SCOPES = ("title", "body", "both")
_PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


class TierProfileError(ValueError):
    """A v2 tier profile file is missing, malformed or internally inconsistent."""

# Display names in the tier file. "Adjacent roles" uses the AI slot because
# that slot is the only one free at weight 8. The AI list then shares the POS
# slot when both weights are 5.
_FIELD_BY_GROUP = {
    "ai & infrastructure": "ai_skills",
    "core skills": "core_skills",
    "good matches": "good_matches",
    "pos systems": "pos_skills",
    "adjacent roles": "ai_skills",
}
_WEIGHT_KEY = {
    "ai_skills": "ai_weight",
    "core_skills": "core_weight",
    "good_matches": "good_weight",
    "pos_skills": "pos_weight",
    "dealbreakers": "dealbreaker_weight",
}


def load_tier_file(path=None):
    source = Path(path) if path is not None else TIER_PATH
    return json.loads(source.read_text(encoding="utf-8"))


def profile_by_id(profile_id, path=None):
    for profile in load_tier_file(path).get("profiles") or []:
        if profile.get("id") == profile_id:
            return profile
    raise KeyError(profile_id)


def regression_checks(path=None):
    return list(load_tier_file(path).get("regression_checks") or [])


def rows_and_weights(profile):
    """Return keyword rows and shared weights for one profile object."""
    buckets = {}
    weights = {}
    for group in profile.get("groups") or []:
        name = " ".join(str(group.get("name") or "").lower().split())
        field = _FIELD_BY_GROUP.get(name)
        if not field:
            raise ValueError(f"Unknown tier group: {group.get('name')}")
        weight = int(group["weight"])
        keywords = list(group.get("keywords") or [])
        if field in buckets and name == "ai & infrastructure":
            field = "pos_skills"
        if field in buckets:
            if weights[_WEIGHT_KEY[field]] != weight:
                raise ValueError(f"Cannot merge {name} into {field}")
            buckets[field].extend(keywords)
        else:
            buckets[field] = keywords
            weights[_WEIGHT_KEY[field]] = weight

    dealbreakers = profile.get("dealbreakers") or {}
    weights["dealbreaker_weight"] = int(dealbreakers.get("weight"))
    buckets["dealbreakers"] = list(dealbreakers.get("keywords") or [])

    rows = []
    for field, keywords in buckets.items():
        kw_type = "score" if field == "dealbreakers" else "focus"
        for value in keywords:
            rows.append({
                "value": value,
                "weight_group": field,
                "type": kw_type,
                "enabled": True,
            })
    return rows, weights


def scoring_config(profile_id, preset="balanced", path=None):
    """Score with a v1 tier profile without writing it to the database."""
    rows, weights = rows_and_weights(profile_by_id(profile_id, path))
    for row in rows:
        weights.setdefault(row["weight_group"], []).append(row["value"])
    return get_scoring_config(preset, weights)


# ---------------------------------------------------------------------------
# V2 profiles: named groups with their own scopes and weights.
# ---------------------------------------------------------------------------

def _v2_text(value, field, limit):
    if not isinstance(value, str):
        raise TierProfileError(f"{field} must be a string")
    value = " ".join(value.split())
    if not value or len(value) > limit:
        raise TierProfileError(f"{field} must be 1-{limit} characters")
    return value


def _v2_keyword(value, field):
    if not isinstance(value, str):
        raise TierProfileError(f"{field} contains a non-string keyword")
    value = " ".join(value.lower().split()).strip(" ,;:")
    if not value or len(value) > MAX_V2_KEYWORD_LENGTH:
        raise TierProfileError(
            f"{field} contains a keyword outside 1-{MAX_V2_KEYWORD_LENGTH} characters"
        )
    return value


def _v2_group(raw, kind, profile_id, seen_names):
    field = f"profile {profile_id!r} {kind} group"
    if not isinstance(raw, dict):
        raise TierProfileError(f"{field} must be an object")
    name = _v2_text(raw.get("name"), f"{field} name", MAX_V2_GROUP_NAME_LENGTH)
    name_key = name.lower()
    if name_key in seen_names:
        raise TierProfileError(f"{field} repeats the group name {name!r}")
    seen_names.add(name_key)

    try:
        weight = int(raw.get("weight"))
    except (TypeError, ValueError):
        raise TierProfileError(f"{field} {name!r} needs an integer weight")
    if kind == "positive":
        if not 0 <= weight <= 100:
            raise TierProfileError(f"{field} {name!r} must weigh 0-100")
        red_flag = False
    else:
        if not -100 <= weight <= 0:
            raise TierProfileError(f"{field} {name!r} must weigh -100-0")
        red_flag = raw.get("red_flag", True)
        if not isinstance(red_flag, bool):
            raise TierProfileError(f"{field} {name!r} red_flag must be true or false")

    scope = raw.get("scope", "both")
    if scope not in V2_GROUP_SCOPES:
        raise TierProfileError(
            f"{field} {name!r} scope must be one of {', '.join(V2_GROUP_SCOPES)}"
        )

    only_with_other_match = raw.get("only_with_other_match", False)
    if not isinstance(only_with_other_match, bool):
        raise TierProfileError(
            f"{field} {name!r} only_with_other_match must be true or false"
        )
    if kind == "dealbreaker":
        if only_with_other_match:
            raise TierProfileError(
                f"{field} {name!r} only_with_other_match is only valid on "
                "positive groups"
            )
        only_with_other_match = False

    keywords = raw.get("keywords")
    if not isinstance(keywords, (list, tuple)):
        raise TierProfileError(f"{field} {name!r} needs a keyword list")
    if len(keywords) > MAX_V2_GROUP_TERMS:
        raise TierProfileError(
            f"{field} {name!r} has more than {MAX_V2_GROUP_TERMS} terms"
        )
    clean = []
    seen = set()
    for value in keywords:
        keyword = _v2_keyword(value, f"{field} {name!r}")
        if keyword in seen:
            continue
        seen.add(keyword)
        clean.append(keyword)
    if not clean:
        raise TierProfileError(f"{field} {name!r} has no usable keywords")

    return {
        "name": name,
        "weight": weight,
        "scope": scope,
        "keywords": clean,
        "kind": kind,
        "red_flag": red_flag,
        "only_with_other_match": only_with_other_match,
    }


def _v2_profile(raw, seen_ids):
    if not isinstance(raw, dict):
        raise TierProfileError("Each v2 profile must be an object")
    profile_id = raw.get("id")
    if not isinstance(profile_id, str) or not _PROFILE_ID_RE.match(profile_id):
        raise TierProfileError("Each v2 profile needs a safe id")
    if profile_id in seen_ids:
        raise TierProfileError(f"Duplicate v2 profile id: {profile_id}")
    seen_ids.add(profile_id)

    scope = raw.get("scope")
    if scope not in ("global", "local"):
        raise TierProfileError(f"Profile {profile_id!r} scope must be global or local")
    name = _v2_text(
        raw.get("name") or profile_id, f"Profile {profile_id!r} name", 80
    )
    tier = raw.get("tier") or ""
    if not isinstance(tier, str):
        raise TierProfileError(f"Profile {profile_id!r} tier must be a string")

    positive = raw.get("groups")
    negative = raw.get("dealbreaker_groups")
    if not isinstance(positive, (list, tuple)) or not positive:
        raise TierProfileError(f"Profile {profile_id!r} needs at least one group")
    if not isinstance(negative, (list, tuple)) or not negative:
        raise TierProfileError(
            f"Profile {profile_id!r} needs at least one dealbreaker group"
        )

    seen_names = set()
    groups = [
        _v2_group(group, "positive", profile_id, seen_names)
        for group in positive
    ]
    dealbreaker_groups = [
        _v2_group(group, "dealbreaker", profile_id, seen_names)
        for group in negative
    ]

    positive_terms = {}
    for group in groups:
        for keyword in group["keywords"]:
            positive_terms.setdefault(keyword, []).append(group["name"])
    dealbreaker_terms = {}
    for group in dealbreaker_groups:
        for keyword in group["keywords"]:
            dealbreaker_terms.setdefault(keyword, []).append(group["name"])

    warnings = []
    for keyword in sorted(set(positive_terms) & set(dealbreaker_terms)):
        warnings.append(
            f"term {keyword!r} appears in positive group(s) "
            f"{', '.join(sorted(set(positive_terms[keyword])))} and "
            f"dealbreaker group(s) "
            f"{', '.join(sorted(set(dealbreaker_terms[keyword])))}"
        )

    return {
        "id": profile_id,
        "name": name,
        "scope": scope,
        "tier": tier[:40],
        "groups": groups,
        "dealbreaker_groups": dealbreaker_groups,
        "warnings": warnings,
    }


def load_v2_document(path=None):
    """Read and validate the v2 file, returning profiles plus top-level notes."""
    source = Path(path) if path is not None else TIER_V2_PATH
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, json.JSONDecodeError) as exc:
        raise TierProfileError(f"Could not read {source.name}: {exc}") from exc

    if not isinstance(data, dict):
        raise TierProfileError("The v2 profile file must contain an object")
    if data.get("version") != 2:
        raise TierProfileError("The v2 profile file must declare version 2")
    raw_profiles = data.get("profiles")
    if not isinstance(raw_profiles, (list, tuple)) or not raw_profiles:
        raise TierProfileError("The v2 profile file needs at least one profile")

    seen_ids = set()
    profiles = [_v2_profile(raw, seen_ids) for raw in raw_profiles]
    notes = data.get("notes")
    checks = data.get("regression_checks")
    return {
        "version": 2,
        "notes": list(notes) if isinstance(notes, (list, tuple)) else [],
        "regression_checks": list(checks) if isinstance(checks, (list, tuple)) else [],
        "profiles": profiles,
    }


def load_v2_profiles(path=None):
    return load_v2_document(path)["profiles"]


def v2_profile_by_id(profile_id, path=None):
    for profile in load_v2_profiles(path):
        if profile.get("id") == profile_id:
            return profile
    raise KeyError(profile_id)


def v2_regression_checks(path=None):
    return list(load_v2_document(path).get("regression_checks") or [])


def v2_catalog(path=None):
    """Selector-safe metadata; the file's groups and keywords stay private."""
    return [
        {
            "id": profile["id"],
            "name": profile["name"],
            "scope": profile["scope"],
            "tier": profile["tier"],
        }
        for profile in load_v2_profiles(path)
    ]


def v2_config_from_profile(profile, preset="balanced"):
    """Compile one already-validated v2 profile onto the scoring engine."""
    config = get_scoring_config(preset, {
        "groups": profile.get("groups") or [],
        "dealbreaker_groups": profile.get("dealbreaker_groups") or [],
    })
    config["profile_id"] = profile["id"]
    config["profile_name"] = profile.get("name") or profile["id"]
    return config


def v2_scoring_config(profile_id, preset="balanced", path=None):
    profile = v2_profile_by_id(profile_id, path)
    return v2_config_from_profile(profile, preset)
