"""Regenerate the visibility fixtures from stored batch rows.

Run manually from the repository root:

    python tests/fixtures/visibility/build_from_db.py

The generated JSON is committed so tests never read the live database. Job
rows come from batch 20261118T121955-d9e1a4; the keyword rows are copied from
the global workspace with the ten title-scoped migration values applied and the
three seeded title excludes appended.

The committed job descriptions are synthetic. They never contain the source
posting text. Use ``--full-local`` to write a local-only copy with the stored
descriptions under the ignored ``.local/`` directory; that copy must never be
committed.
"""

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import job_dashboard, tier_profiles

DB_PATH = ROOT / "data" / "jsearch.db"
HERE = Path(__file__).resolve().parent
PROFILE_PATH = HERE / "tier-profiles.v2.regression.json"
LIVE_PROFILE_PATH = ROOT / "jsearch-tier-profiles.v2.json"
LOCAL_DIR = HERE / ".local"
FULL_LOCAL_PATH = LOCAL_DIR / "jobs.full.json"

DESCRIPTION_CAP = 500
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d ().-]{7,}\d)(?!\d)")

JOB_IDS = (
    7581,  # Supabase - Software Engineer - AI Tooling (redflag: 5+ years)
    7560,  # Supabase - SDK Engineer - Python (body "inbound")
    7518,  # Knack - Cloud Engineer (body "recruiter")
    7547,  # Supabase - Support Engineer (APAC - Weekends) (body "customer support")
    6036,  # Proxify - Senior AI Engineer (title "senior")
    7504,  # Bitovi - Backend / Platform Developer (body "must be located in")
    7570,  # Supabase - Software Engineer - Turso (visible)
    8243,  # Supabase - AI Platform Engineer (visible, Jobicy mirror)
    8224,  # Nearform - Tech Lead - React & Python (new "tech lead" hide)
    8225,  # Nearform - Tech Lead - Python (new "tech lead" hide)
    8321,  # Nearform - Tech Lead - Python & AI (new "tech lead" hide)
    6106,  # Tether - Product Engineering Lead (new "engineering lead" hide)
    7915,  # Tether - Product Engineering Lead, Keet (new "engineering lead")
    7608,  # Linear - Product Support Specialist, APAC (new hide)
    7611,  # Linear - Product Support Specialist, APAC (new hide)
    7616,  # Linear - Product Support Specialist, Eastern/Central (new hide)
    7576,  # Supabase - Billing Support Specialist (new hide)
    8130,  # 6sense - IT Support Specialist (broad "support specialist" hit)
    8392,  # D2B - Technical Support Engineer (must stay visible)
    8062,  # Xperteez - Sr. Full-Stack Software Engineer (must stay visible)
    6083,  # Silver.dev - Feltsense AI Engineer (body-only "tech lead")
)

TITLE_SCOPES = {
    "senior", "director", "staff", "head of", "vp of", "recruiter",
    "inbound", "customer support", "machine learning engineer",
    "security engineer",
}

TITLE_EXCLUDES = ("tech lead", "support specialist", "engineering lead")

# Synthetic descriptions are deliberately short and contain only the signals
# the regression tests need. They are not excerpts from the source postings.
SYNTHETIC_DESCRIPTIONS = {
    6036: (
        "Backend-focused AI engineering role using Python, Supabase, Postgres, "
        "SQLite, MCP, agentic tooling, React, and TypeScript in a remote team."
    ),
    6083: (
        "Partner with the tech lead on agentic AI tooling, MCP servers, "
        "Postgres, Supabase, SQLite, React, TypeScript, and remote automation. "
        "4+ years of backend experience."
    ),
    6106: (
        "Lead product engineering for a remote digital finance platform using "
        "React, TypeScript, and Postgres."
    ),
    7504: (
        "Backend platform consultant. Must be located in Canada. Work with "
        "Kubernetes, Kafka, and Postgres."
    ),
    7518: (
        "Cloud engineer working with Postgres, SQLite, automation, and remote "
        "infrastructure. Coordinate with our recruiter."
    ),
    7547: (
        "Support engineer providing customer support for APAC weekend "
        "coverage. Work with Postgres, Supabase, and remote developer tooling."
    ),
    7560: (
        "SDK engineer building Python tooling for Postgres and Supabase. "
        "Handle inbound requests and remote developer support."
    ),
    7570: (
        "Software engineer for a remote SQLite and Postgres database team, "
        "building agentic developer tools."
    ),
    7576: (
        "Billing support specialist resolving customer billing questions for "
        "a remote Postgres platform."
    ),
    7581: (
        "Must have 5+ years of experience building AI tooling with Postgres, "
        "Supabase, MCP, agentic systems, React, TypeScript, SQLite, and remote "
        "automation."
    ),
    7608: (
        "Product support specialist for APAC, helping customers use a remote "
        "Postgres and React product."
    ),
    7611: (
        "Product support specialist for APAC, helping customers use a remote "
        "Postgres and React product."
    ),
    7616: (
        "Product support specialist for Eastern/Central time zones, "
        "supporting a remote React and Postgres product."
    ),
    7915: (
        "Product engineering lead for a remote peer-to-peer messaging app "
        "using React and TypeScript."
    ),
    8062: (
        "Full-stack software engineer for a remote contract project using "
        "Python, React, TypeScript, and Postgres."
    ),
    8130: (
        "IT support specialist providing remote technical support for "
        "enterprise customers using Postgres and automation."
    ),
    8224: (
        "Tech lead for a remote React and Python platform team building "
        "Postgres-backed applications."
    ),
    8225: (
        "Tech lead for a remote Python and AI platform team using Postgres and "
        "agentic tooling."
    ),
    8243: (
        "AI platform engineer building remote agentic systems with Postgres, "
        "Supabase, MCP, and automation."
    ),
    8321: (
        "Tech lead for a remote Python and AI team building agentic tools with "
        "Postgres and MCP."
    ),
    8392: (
        "Technical support engineer helping remote customers with Postgres, "
        "automation, and developer tooling."
    ),
}

JOB_FIELDS = (
    "id",
    "title",
    "company",
    "location",
    "url",
    "desc",
    "stored_score",
    "stored_red_flags",
    "origin",
    "batch_id",
    "posted_at",
    "fetched_at",
    "expires_at",
    "teaser",
    "source",
)


def _has_phone(text):
    for match in PHONE_RE.finditer(text):
        if sum(character.isdigit() for character in match.group(0)) >= 8:
            return True
    return False


def validate_description(job_id, description):
    if len(description) > DESCRIPTION_CAP:
        raise SystemExit(
            f"description for job {job_id} is {len(description)} chars; "
            f"cap is {DESCRIPTION_CAP}"
        )
    if EMAIL_RE.search(description):
        raise SystemExit(f"description for job {job_id} contains an email address")
    if _has_phone(description):
        raise SystemExit(f"description for job {job_id} contains a phone number")


def _profile():
    path = PROFILE_PATH if PROFILE_PATH.exists() else LIVE_PROFILE_PATH
    if not path.exists():
        raise SystemExit(
            f"missing tier profile: {PROFILE_PATH} or {LIVE_PROFILE_PATH}"
        )
    profile = tier_profiles.v2_profile_by_id("global-core", path=str(path))
    return tier_profiles.v2_config_from_profile(profile, "strict")


def _job_record(row, description, score, red_flags):
    record = {
        "id": row["id"],
        "title": row["title"],
        "company": row["company"],
        "location": row["location"],
        "url": row["url"],
        "desc": description,
        "stored_score": score,
        "stored_red_flags": list(red_flags or []),
        "origin": row["origin"],
        "batch_id": row["batch_id"],
        "posted_at": row["posted_at"],
        "fetched_at": row["fetched_at"],
        "expires_at": row["expires_at"],
        "teaser": bool(row["teaser"]),
        "source": "global",
    }
    return {field: record[field] for field in JOB_FIELDS}


def build_jobs(conn, include_full=False):
    missing = set(JOB_IDS) - set(SYNTHETIC_DESCRIPTIONS)
    if missing:
        raise SystemExit(f"missing synthetic descriptions: {sorted(missing)}")

    placeholders = ",".join("?" for _ in JOB_IDS)
    rows = conn.execute(
        f"""SELECT id, title, company, location, url, description, score,
                   redflags, origin, batch_id, posted_at, fetched_at, expires_at,
                   teaser
            FROM jobs WHERE id IN ({placeholders}) ORDER BY id""",
        JOB_IDS,
    ).fetchall()

    found = {row["id"] for row in rows}
    if found != set(JOB_IDS):
        raise SystemExit(
            f"database rows differ from fixture ids: missing {sorted(set(JOB_IDS) - found)}, "
            f"unexpected {sorted(found - set(JOB_IDS))}"
        )

    config = _profile()
    jobs = []
    full_jobs = []
    for row in rows:
        description = SYNTHETIC_DESCRIPTIONS[row["id"]]
        validate_description(row["id"], description)
        synthetic = _job_record(row, description, 0, [])
        score, _goods, red_flags = job_dashboard.score_job(synthetic, config)
        jobs.append(_job_record(row, description, score, red_flags))
        if include_full:
            full_jobs.append(
                _job_record(
                    row,
                    row["description"] or "",
                    row["score"] or 0,
                    json.loads(row["redflags"] or "[]"),
                )
            )
    return jobs, full_jobs


def build_keywords(conn):
    title_scoped = TITLE_SCOPES | set(TITLE_EXCLUDES)
    keywords = [{
        "scope": row["scope"],
        "value": row["value"],
        "weight_group": row["weight_group"] or "",
        "type": row["type"],
        "enabled": bool(row["enabled"]),
        "match_scope": (
            "title"
            if row["scope"] == "global" and row["type"] == "exclude"
            and row["enabled"] and row["value"] in title_scoped
            else "text"
        ),
    } for row in conn.execute(
        """SELECT scope, value, weight_group, type, enabled
           FROM keywords WHERE scope='global' ORDER BY value"""
    )]

    existing_values = {row["value"] for row in keywords}
    for value in TITLE_EXCLUDES:
        if value in existing_values:
            continue
        keywords.append({
            "scope": "global",
            "value": value,
            "weight_group": "",
            "type": "exclude",
            "enabled": True,
            "match_scope": "title",
        })
    keywords.sort(key=lambda row: (row["scope"], row["value"]))
    return keywords


def _write_json(path, data):
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def main(include_full=False):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        jobs, full_jobs = build_jobs(conn, include_full=include_full)
        keywords = build_keywords(conn)
    finally:
        conn.close()

    _write_json(HERE / "jobs.json", jobs)
    _write_json(HERE / "keywords.json", keywords)
    if include_full:
        LOCAL_DIR.mkdir(parents=True, exist_ok=True)
        _write_json(FULL_LOCAL_PATH, full_jobs)

    print(
        f"Wrote {len(jobs)} synthetic jobs and {len(keywords)} keywords. "
        "The tier-profile fixture was left unchanged."
    )
    if include_full:
        print(f"Wrote local-only full descriptions to {FULL_LOCAL_PATH}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--full-local",
        action="store_true",
        help="also write stored descriptions to the ignored .local/ directory",
    )
    main(include_full=parser.parse_args().full_local)
