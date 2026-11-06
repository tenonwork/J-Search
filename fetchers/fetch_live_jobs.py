import re
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
}


def _strip_html(text):
    if not text:
        return ""
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'&[a-z]+;', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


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


def remotive_category_slugs(categories):
    """Software Development, plus AI or machine learning when Remotive lists it."""
    chosen = []
    for item in categories or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").lower()
        slug = str(item.get("slug") or "").strip()
        if not slug:
            continue
        if "software" in name or slug in ("software-dev", "software-development"):
            chosen.append(slug)
            continue
        if re.search(r"\b(?:ai|machine learning|artificial intelligence)\b", name) or slug in ("ai", "machine-learning"):
            chosen.append(slug)
    return chosen or ["software-dev"]


def _fetch_workingnomads():
    """Working Nomads - public JSON feed (most reliable global source)."""
    url = "https://www.workingnomads.com/api/exposed_jobs/"
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return []
        jobs = []
        for job in r.json():
            location = job.get('location') or 'Remote'
            jobs.append({
                "title": job.get("title", "Untitled Role"),
                "company": job.get("company_name", "Unknown Company"),
                "location": "Remote (" + location + ")",
                "url": job.get("url", "#"),
                "desc": _strip_html(job.get("description", "")) + " " + (job.get("tags") or ""),
            })
        return jobs
    except Exception as e:
        print("  [Global][WorkingNomads] Failed: " + str(e))
        return []


def _remotive_job(job):
    location = str(job.get("candidate_required_location") or "")
    if not keeps_open_region(location):
        return None
    return {
        "title": job.get("title", "Untitled Role"),
        "company": job.get("company_name", "Unknown Company"),
        "location": "Remote (" + (location or "Global") + ")",
        "url": job.get("url", "#"),
        "desc": _strip_html(job.get("description", "") or ""),
    }


def _fetch_remotive():
    """Remotive software and AI jobs that are not limited to the US, UK, or LATAM."""
    try:
        categories = requests.get(
            "https://remotive.com/api/remote-jobs/categories",
            headers=HEADERS,
            timeout=20,
        )
        slugs = ["software-dev"]
        if categories.status_code == 200:
            payload = categories.json()
            rows = payload.get("jobs") if isinstance(payload, dict) else payload
            if isinstance(payload, dict) and not rows:
                rows = payload.get("categories") or payload.get("data") or []
            slugs = remotive_category_slugs(rows if isinstance(rows, list) else [])
        jobs = []
        seen = set()
        for slug in slugs:
            response = requests.get(
                "https://remotive.com/api/remote-jobs",
                headers=HEADERS,
                params={"category": slug},
                timeout=20,
            )
            if response.status_code != 200:
                continue
            for raw in response.json().get("jobs", []):
                job = _remotive_job(raw)
                if not job or job["url"] in seen:
                    continue
                seen.add(job["url"])
                jobs.append(job)
        return jobs
    except Exception as e:
        print("  [Global][Remotive] Failed: " + str(e))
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
    }


def _fetch_himalayas():
    """Worldwide software and machine-learning roles, two pages of each query."""
    url = "https://himalayas.app/jobs/api/search"
    jobs = []
    seen = set()
    try:
        for query in ("software engineer", "machine learning"):
            for page in (1, 2):
                response = requests.get(url, headers=HEADERS, params={
                    "worldwide": "true",
                    "sort": "recent",
                    "q": query,
                    "page": page,
                }, timeout=20)
                if response.status_code != 200:
                    break
                batch = response.json().get("jobs") or []
                for raw in batch:
                    if not himalayas_is_software(raw):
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
        jobs.append({
            "title": job.get("position") or "Untitled Role",
            "company": job.get("company") or "Unknown Company",
            "location": "Remote (" + str(job.get("location") or "Worldwide") + ")",
            "url": job.get("url") or job.get("apply_url") or "#",
            "desc": _strip_html(job.get("description") or "") + " " + " ".join(str(tag) for tag in tags),
        })
    return jobs


def _fetch_remoteok():
    """Remote OK dev and AI tags. Descriptions are the full posting."""
    url = "https://remoteok.com/api"
    jobs = []
    seen = set()
    try:
        for tag in ("dev", "ai"):
            response = requests.get(url, headers=HEADERS, params={"tag": tag}, timeout=25)
            if response.status_code != 200:
                continue
            for job in _remoteok_jobs(response.json()):
                if not keeps_open_region(job.get("location")) or job["url"] in seen:
                    continue
                seen.add(job["url"])
                jobs.append(job)
        return jobs
    except Exception as e:
        print("  [Global][RemoteOK] Failed: " + str(e))
        return jobs


def _fetch_jobicy():
    """Jobicy API."""
    url = "https://jobicy.com/api/v2/remote-jobs?count=50"
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        if r.status_code != 200:
            return []
        data = r.json()
        raw = data.get('jobs', []) if isinstance(data, dict) else data
        jobs = []
        for job in raw:
            location = job.get('jobLocation') or job.get('location') or 'Global'
            jobs.append({
                "title": job.get("jobTitle") or job.get("title", "Untitled Role"),
                "company": job.get("companyName") or job.get("company", "Unknown Company"),
                "location": "Remote (" + str(location) + ")",
                "url": job.get("url") or job.get("jobUrl") or "#",
                "desc": _strip_html(job.get("jobDescription") or job.get("description", "")),
            })
        return jobs
    except Exception as e:
        print("  [Global][Jobicy] Failed: " + str(e))
        return []


def get_live_remote_jobs():
    """Fetch live remote jobs from every reachable global source, in parallel."""
    print("  [Global] Fetching from remote job sources...")

    fetchers = [
        ("WorkingNomads", _fetch_workingnomads),
        ("Remotive", _fetch_remotive),
        ("Jobicy", _fetch_jobicy),
        ("Himalayas", _fetch_himalayas),
        ("RemoteOK", _fetch_remoteok),
    ]

    all_jobs = []
    with ThreadPoolExecutor(max_workers=len(fetchers)) as executor:
        futures = {executor.submit(fn): name for name, fn in fetchers}
        for future in as_completed(futures):
            name = futures[future]
            try:
                jobs = future.result()
                if jobs:
                    print("  [Global][" + name + "] Retrieved " + str(len(jobs)) + " postings.")
                    all_jobs.extend(jobs)
            except Exception as e:
                print("  [Global][" + name + "] Error: " + str(e))

    return all_jobs
