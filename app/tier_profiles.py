"""Load tier profiles from jsearch-tier-profiles.json onto the five weight slots."""

import json
from pathlib import Path

from app.job_dashboard import get_scoring_config

TIER_PATH = Path(__file__).resolve().parents[1] / "jsearch-tier-profiles.json"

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


def load_tier_file():
    return json.loads(TIER_PATH.read_text(encoding="utf-8"))


def profile_by_id(profile_id):
    for profile in load_tier_file().get("profiles") or []:
        if profile.get("id") == profile_id:
            return profile
    raise KeyError(profile_id)


def regression_checks():
    return list(load_tier_file().get("regression_checks") or [])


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


def scoring_config(profile_id, preset="balanced"):
    """Score with a tier profile without writing it to the database."""
    rows, weights = rows_and_weights(profile_by_id(profile_id))
    for row in rows:
        weights.setdefault(row["weight_group"], []).append(row["value"])
    return get_scoring_config(preset, weights)
