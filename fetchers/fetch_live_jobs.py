import html
import re

from concurrent.futures import ThreadPoolExecutor, as_completed

from app.dates import to_iso
from app.normalization import normalize_job

from .fetch_config import (
    DEFAULT_HIMALAYAS_PAGES,
    HIMALAYAS_PAGES,
    PoliteRequester,
    SKIPPED_FETCH_PARAMETERS,
    SOURCE_URLS,
    decode_json_bytes,
    planned_request_counts,
    planned_request_total,
    rows_for,
)
from .fetch_report import SourceReport

_SOFTWARE_ONLY_QUERIES = frozenset({"software engineer", "machine learning"})


def _strip_html(text):
    if not text:
        return ""
    text = re.sub(r'<[^>]+>', ' ', str(text))
    text = html.unescape(text)
    return re.sub(r'\s+', ' ', text).strip()


def repair_mojibake(text):
    """Undo UTF-8 text that a board escaped byte-by-byte as Latin-1 code points.

    Remote OK's JSON contains literal escapes such as ``\\u00e2\\u0084\\u00a2``
    for a trademark sign. Decoding JSON as UTF-8 is not enough, because the
    server has already turned the UTF-8 bytes into individual code points. The
    Latin-1 round-trip below restores the original characters.
    """
    if not text:
        return text
    text = str(text)
    if not re.search(r'[\u00c2-\u00f4]', text):
        return text
    for encoding in ('latin-1', 'cp1252'):
        try:
            return text.encode(encoding).decode('utf-8')
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
    return text


def _deep_repair(value):
    """Repair every string in a decoded JSON value."""
    if isinstance(value, str):
        return repair_mojibake(value)
    if isinstance(value, list):
        return [_deep_repair(item) for item in value]
    if isinstance(value, dict):
        return {key: _deep_repair(item) for key, item in value.items()}
    return value


def _decode_json(response):
    """Decode a response body explicitly as UTF-8, then repair board mojibake."""
    return _deep_repair(decode_json_bytes(response.content))


_OPEN_REGION = re.compile(r"\b(?:worldwide|anywhere|global|africa|emea)\b", re.IGNORECASE)
_CLOSED_REGION = re.compile(
    r"\b(?:united states|usa|u\.s\.a\.|u\.s\.|us|north america|uk|united kingdom|latam|latin america)\b",
    re.IGNORECASE,
)


def keeps_open_region(location):
    """Keep worldwide, Africa, and EMEA roles. Drop an explicit US, UK, or LATAM limit.

    An empty location, or one that only says Remote, stays. A board that
    already says Worldwide is kept even if another region is named beside it.
    """
    text = str(location or "").strip()
    if not text:
        return True
    if _OPEN_REGION.search(text):
        return True
    if _CLOSED_REGION.search(text):
        return False
    return True


def himalayas_is_software(job):
    """Drop Himalayas roles whose parent category is present and not software or AI."""
    parents = job.get("parentCategories") or []
    if not parents:
        return True
    blob = " ".join(str(parent).lower() for parent in parents)
    return re.search(r"\b(?:engineering|developer|data|ai)\b", blob) is not None


def _fetch_workingnomads(requester=None, report=None):
    """Working Nomads - public JSON feed (most reliable global source)."""
    requester = requester or PoliteRequester()
    report = report or SourceReport("workingnomads")
    try:
        response = requester.get("workingnomads", SOURCE_URLS["workingnomads"])
        if response is None:
            report.fail("no response")
            return []
        if response.status_code != 200:
            report.fail("HTTP " + str(response.status_code))
            return []
        payload = _decode_json(response)
        report.add(len(payload))
        jobs = []
        for job in payload:
            location = job.get('location') or 'Remote'
            jobs.append({
                "title": job.get("title", "Untitled Role"),
                "company": job.get("company_name", "Unknown Company"),
                "location": "Remote (" + location + ")",
                "url": job.get("url", "#"),
                "desc": _strip_html(job.get("description", "")) + " " + (job.get("tags") or ""),
                "origin": "workingnomads",
                "posted_at": to_iso(
                    job.get("pub_date") or job.get("date")
                    or job.get("published_at") or job.get("created_at")
                ),
                "expires_at": to_iso(
                    job.get("expiry_date") or job.get("expires_at")
                ),
            })
        return jobs
    except Exception as e:
        report.fail(e)
        print("  [Global][WorkingNomads] Failed: " + str(e))
        return []


def _himalayas_job(job):
    """One Himalayas API job, using the apply link the API requires."""
    restrictions = job.get('locationRestrictions') or []
    places = [
        item.get('name') for item in restrictions
        if isinstance(item, dict) and item.get('name')
    ]
    description = _strip_html(job.get('description') or job.get('excerpt') or '')
    return {
        "title": job.get("title") or "Untitled Role",
        "company": job.get("companyName") or "Unknown Company",
        "location": "Remote (" + (", ".join(places) or "Worldwide") + ")",
        "url": job.get("applicationLink") or job.get("guid") or "#",
        "desc": description,
        "origin": "himalayas",
        "posted_at": to_iso(job.get("pubDate")),
        "expires_at": to_iso(job.get("expiryDate")),
    }


def _fetch_himalayas(requester=None, report=None):
    """Every configured Himalayas query, with the original queries two pages deep."""
    requester = requester or PoliteRequester()
    report = report or SourceReport("himalayas")
    jobs = []
    seen = set()
    try:
        for query in rows_for("himalayas", "q"):
            pages = HIMALAYAS_PAGES.get(query, DEFAULT_HIMALAYAS_PAGES)
            for page in range(1, pages + 1):
                response = requester.get(
                    "himalayas",
                    SOURCE_URLS["himalayas"],
                    params={
                        "worldwide": "true",
                        "sort": "recent",
                        "q": query,
                        "page": page,
                    },
                )
                if response is None:
                    report.fail("no response")
                    break
                if response.status_code != 200:
                    report.fail("HTTP " + str(response.status_code))
                    break
                batch = _decode_json(response).get("jobs") or []
                report.add(len(batch))
                for raw in batch:
                    if query in _SOFTWARE_ONLY_QUERIES and not himalayas_is_software(raw):
                        continue
                    job = _himalayas_job(raw)
                    if job["url"] in seen:
                        continue
                    seen.add(job["url"])
                    jobs.append(job)
                if len(batch) < 20:
                    break
        return jobs
    except Exception as e:
        report.fail(e)
        print("  [Global][Himalayas] Failed: " + str(e))
        return jobs


def _remoteok_jobs(payload):
    """Remote OK's first JSON item is a legal banner, not a job."""
    jobs = []
    for job in payload or []:
        if not isinstance(job, dict) or not job.get('position'):
            continue
        tags = job.get('tags') or []
        if not isinstance(tags, list):
            tags = []
        jobs.append(normalize_job({
            "title": job.get("position") or "Untitled Role",
            "company": job.get("company") or "Unknown Company",
            "location": "Remote (" + str(job.get("location") or "Worldwide") + ")",
            "url": job.get("url") or job.get("apply_url") or "#",
            "desc": _strip_html(job.get("description") or "") + " " + " ".join(str(tag) for tag in tags),
            "origin": "remoteok",
            "posted_at": to_iso(job.get("date") or job.get("epoch")),
        }))
    return jobs


def _fetch_remoteok(requester=None, report=None):
    """Remote OK's verified tags, deduplicated by job URL."""
    requester = requester or PoliteRequester()
    report = report or SourceReport("remoteok")
    jobs = []
    seen = set()
    try:
        for tag in rows_for("remoteok", "tag"):
            response = requester.get(
                "remoteok",
                SOURCE_URLS["remoteok"],
                params={"tag": tag},
            )
            if response is None:
                report.fail("no response")
                continue
            if response.status_code != 200:
                report.fail("HTTP " + str(response.status_code))
                continue
            payload = _decode_json(response)
            report.add(sum(
                1 for item in payload
                if isinstance(item, dict) and item.get("position")
            ))
            for job in _remoteok_jobs(payload):
                if not keeps_open_region(job.get("location")) or job["url"] in seen:
                    continue
                seen.add(job["url"])
                jobs.append(job)
        return jobs
    except Exception as e:
        report.fail(e)
        print("  [Global][RemoteOK] Failed: " + str(e))
        return jobs


def _jobicy_job(job):
    location = (
        job.get('jobGeo') or job.get('jobLocation')
        or job.get('location') or 'Global'
    )
    return {
        "title": job.get("jobTitle") or job.get("title", "Untitled Role"),
        "company": job.get("companyName") or job.get("company", "Unknown Company"),
        "location": "Remote (" + str(location) + ")",
        "url": job.get("url") or job.get("jobUrl") or "#",
        "desc": _strip_html(
            job.get("jobDescription") or job.get("description")
            or job.get("jobExcerpt") or ""
        ),
        "origin": "jobicy",
        "posted_at": to_iso(job.get("pubDate")),
        "expires_at": to_iso(job.get("expiryDate")),
    }


def _fetch_jobicy(requester=None, report=None):
    """Jobicy's public /api/jobs feed: the base list plus documented tag filters."""
    requester = requester or PoliteRequester()
    report = report or SourceReport("jobicy")
    jobs = []
    seen = set()
    try:
        count_rows = rows_for("jobicy", "count")
        count = count_rows[0] if count_rows else "50"
        requests_to_make = [{"count": count}]
        requests_to_make.extend(
            {"count": count, "tag": tag}
            for tag in rows_for("jobicy", "tag")
        )
        for params in requests_to_make:
            response = requester.get(
                "jobicy",
                SOURCE_URLS["jobicy"],
                params=params,
            )
            if response is None:
                report.fail("no response")
                continue
            if response.status_code != 200:
                report.fail("HTTP " + str(response.status_code))
                continue
            data = _decode_json(response)
            raw = data.get('jobs', []) if isinstance(data, dict) else data
            report.add(len(raw))
            for item in raw:
                job = _jobicy_job(item)
                if job["url"] in seen:
                    continue
                seen.add(job["url"])
                jobs.append(job)
        return jobs
    except Exception as e:
        report.fail(e)
        print("  [Global][Jobicy] Failed: " + str(e))
        return jobs


def get_live_remote_jobs(return_stats=False):
    """Fetch live remote jobs from every reachable global source, in parallel.

    ``return_stats`` returns ``(jobs, {source: {fetched, error}})`` for the run
    table. The default stays a plain list for existing callers.
    """
    print("  [Global] Fetching from remote job sources...")
    counts = planned_request_counts()
    plan = ", ".join(
        name + "=" + str(count) for name, count in counts.items()
    )
    print("  [Global] Request plan: " + plan + " (total " + str(planned_request_total()) + ").")
    if SKIPPED_FETCH_PARAMETERS:
        print(
            "  [Global] Unsupported parameter rows skipped: "
            + str(len(SKIPPED_FETCH_PARAMETERS)) + " (see fetch_config)."
        )

    requester = PoliteRequester()
    reports = {
        key: SourceReport(key)
        for key in ("workingnomads", "jobicy", "himalayas", "remoteok")
    }
    fetchers = [
        ("WorkingNomads", "workingnomads", _fetch_workingnomads),
        ("Jobicy", "jobicy", _fetch_jobicy),
        ("Himalayas", "himalayas", _fetch_himalayas),
        ("RemoteOK", "remoteok", _fetch_remoteok),
    ]

    all_jobs = []
    with ThreadPoolExecutor(max_workers=len(fetchers)) as executor:
        futures = {
            executor.submit(fn, requester, reports[key]): (name, key)
            for name, key, fn in fetchers
        }
        for future in as_completed(futures):
            name, key = futures[future]
            report = reports[key]
            try:
                jobs = future.result()
                if jobs and not report.fetched:
                    report.add(len(jobs))
                if jobs:
                    print("  [Global][" + name + "] Retrieved " + str(len(jobs)) + " postings.")
                    all_jobs.extend(jobs)
            except Exception as e:
                report.fail(e)
                print("  [Global][" + name + "] Error: " + str(e))

    print(
        "  [Global] Requests made: " + str(requester.requests_made)
        + " / cap " + str(requester.budget.max_total) + "."
    )
    if return_stats:
        return all_jobs, {
            key: report.as_dict() for key, report in reports.items()
        }
    return all_jobs
