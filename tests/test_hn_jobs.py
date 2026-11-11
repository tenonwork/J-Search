import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import db
from fetchers import fetch_hn_jobs as hn


TOP_COMMENT = (
    'Acme | Senior Backend Engineer | Remote (Worldwide) | Full Time'
    '<p>We are hiring a backend engineer to build reliable systems.</p>'
    '<p>Apply: <a href="https://jobs.ashbyhq.com/acme/123">'
    'https://jobs.ashbyhq.com/acme/123</a></p>'
)

REPLY = ('<p>What is the salary range?</p>')


class FakeResponse:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


class FakeRequester:
    def __init__(self, handler=None):
        self.handler = handler
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        if self.handler is None:
            raise RuntimeError("network disabled")
        return self.handler(url, params or {})


def _thread_payload():
    return {"hits": [{
        "objectID": "999",
        "title": "Ask HN: Who is hiring? (November 2026)",
        "created_at": "2026-11-02T16:01:37Z",
    }]}


def _comments_payload():
    return {
        "nbPages": 1,
        "hits": [
            {
                "objectID": "1001",
                "parent_id": "999",
                "story_id": "999",
                "created_at": "2026-11-03T10:00:00Z",
                "comment_text": TOP_COMMENT,
            },
            {
                "objectID": "1002",
                "parent_id": "1001",
                "story_id": "999",
                "created_at": "2026-11-03T11:00:00Z",
                "comment_text": REPLY,
            },
            {
                "objectID": "1003",
                "parent_id": "999",
                "story_id": "999",
                "created_at": "2026-11-03T12:00:00Z",
                "comment_text": ".",
            },
        ],
    }


def _successful_requester():
    def handler(url, _params):
        if url.endswith("search_by_date"):
            return FakeResponse(_thread_payload())
        return FakeResponse(_comments_payload())

    return FakeRequester(handler)


class CrawlPolicyTests(unittest.TestCase):
    def test_request_delay_matches_the_hn_crawl_delay(self):
        self.assertEqual(hn.HN_CRAWL_DELAY_SECONDS, 30)

    def test_snapshot_cache_lasts_thirty_days(self):
        self.assertEqual(hn.HN_CACHE_MAX_AGE_DAYS, 30)

    def test_origin_label_is_only_for_hn(self):
        self.assertEqual(hn.origin_label("hn"), "Hacker News")
        self.assertEqual(hn.origin_label("jobicy"), "")


class CommentParsingTests(unittest.TestCase):
    def test_pipe_header_becomes_a_job_and_prefers_the_ats_link(self):
        job = hn.parse_comment(
            {"objectID": "1001", "comment_text": TOP_COMMENT},
            "999",
        )
        self.assertIsNotNone(job)
        self.assertEqual(job["company"], "Acme")
        self.assertEqual(job["title"], "Senior Backend Engineer")
        self.assertEqual(job["location"], "Remote (Worldwide)")
        self.assertEqual(job["url"], "https://jobs.ashbyhq.com/acme/123")
        self.assertEqual(job["origin"], "hn")
        self.assertIn("backend engineer", job["desc"])
        self.assertEqual(job["posted_at"], "")

    def test_comment_without_a_link_falls_back_to_the_hn_comment(self):
        raw = (
            "Acme | Platform Engineer | Remote | Full Time"
            "<p>Build the platform with us.</p>"
        )
        job = hn.parse_comment({"objectID": "1001", "comment_text": raw}, "999")
        self.assertEqual(job["url"], "https://news.ycombinator.com/item?id=1001")

    def test_reply_candidate_and_noise_comments_are_skipped(self):
        samples = [
            "I'm a full-stack developer looking for remote work.",
            "I am a backend engineer with five years of experience.",
            "Location: Berlin, Germany",
            ".",
            "",
        ]
        for raw in samples:
            with self.subTest(raw=raw):
                self.assertIsNone(
                    hn.parse_comment({"objectID": "1", "comment_text": raw}, "999")
                )

    def test_body_role_fills_a_header_that_only_names_the_company(self):
        raw = (
            'LiveKit|<a href="https://livekit.io/">https://livekit.io/</a>|'
            ' VoiceAI | webRTC | Remote | Full Time'
            '<p>Hiring:</p>'
            '<p>&gt;&gt; Solutions Architect | UK (Remote): '
            '<a href="https://jobs.ashbyhq.com/livekit/1">link</a></p>'
        )
        job = hn.parse_comment({"objectID": "1001", "comment_text": raw}, "999")
        self.assertEqual(job["company"], "LiveKit")
        self.assertEqual(job["title"], "Solutions Architect")
        self.assertEqual(job["url"], "https://jobs.ashbyhq.com/livekit/1")

    def test_single_line_role_is_kept_with_a_readable_default(self):
        job = hn.parse_comment(
            {"objectID": "1001", "comment_text": "DevOps Engineer"},
            "999",
        )
        self.assertIsNotNone(job)
        self.assertEqual(job["title"], "DevOps Engineer")
        self.assertEqual(job["company"], "HN comment")
        self.assertEqual(job["location"], "Remote (per HN post)")

    def test_posted_at_is_preserved_from_the_hit(self):
        job = hn.parse_comment(
            {
                "objectID": "1001",
                "comment_text": TOP_COMMENT,
                "created_at": "2026-11-03T10:00:00Z",
            },
            "999",
        )
        self.assertEqual(job["posted_at"], "2026-11-03T10:00:00Z")


class SnapshotCacheTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tempdir.name) / "hn.db"
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tempdir.cleanup()

    def _job(self, url="https://example.com/hn-1"):
        return {
            "title": "Engineer",
            "company": "Acme",
            "location": "Remote",
            "url": url,
            "desc": "body",
            "origin": "hn",
        }

    def _save(self, fetched_at):
        db.save_hn_snapshot(
            "999",
            "Ask HN: Who is hiring? (November 2026)",
            "https://news.ycombinator.com/item?id=999",
            [self._job()],
            fetched_at,
        )

    def test_snapshot_round_trip_keeps_one_row_per_thread(self):
        self.assertTrue(db.save_hn_snapshot(
            "999",
            "November",
            "https://news.ycombinator.com/item?id=999",
            [self._job(), self._job("https://example.com/hn-2")],
            "2026-11-03T10:00:00+00:00",
        ))
        self.assertTrue(db.save_hn_snapshot(
            "999",
            "November updated",
            "https://news.ycombinator.com/item?id=999",
            [self._job()],
            "2026-11-04T10:00:00+00:00",
        ))

        snapshot = db.get_hn_snapshot("999")
        self.assertEqual(snapshot["title"], "November updated")
        self.assertEqual(snapshot["job_count"], 1)
        self.assertEqual(len(snapshot["jobs"]), 1)
        self.assertEqual(snapshot["jobs"][0]["origin"], "hn")

        rows = db.get_hn_snapshots()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["thread_id"], "999")

    def test_fresh_cache_uses_no_network(self):
        self._save(datetime.now(timezone.utc).replace(microsecond=0).isoformat())
        requester = FakeRequester()

        jobs, stats = hn.get_hn_jobs(return_stats=True, requester=requester)

        self.assertEqual(requester.calls, [])
        self.assertEqual([job["url"] for job in jobs], ["https://example.com/hn-1"])
        self.assertEqual(set(stats), {hn.HN_ORIGIN})
        stats = stats[hn.HN_ORIGIN]
        self.assertEqual(stats["fetched"], 1)
        self.assertEqual(stats["error"], "")

    def test_stale_cache_refreshes_and_replaces_the_snapshot(self):
        old = (
            datetime.now(timezone.utc) - timedelta(days=60)
        ).replace(microsecond=0).isoformat()
        self._save(old)
        requester = _successful_requester()

        with patch.object(hn, "_wait_for_crawl_delay"):
            jobs, stats = hn.get_hn_jobs(return_stats=True, requester=requester)

        self.assertEqual(len(requester.calls), 2)
        stats = stats[hn.HN_ORIGIN]
        self.assertEqual(stats["error"], "")
        self.assertEqual(stats["fetched"], 2)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["url"], "https://jobs.ashbyhq.com/acme/123")

        snapshot = db.get_hn_snapshot("999")
        self.assertEqual(snapshot["title"], "Ask HN: Who is hiring? (November 2026)")
        self.assertEqual(snapshot["job_count"], 1)
        self.assertEqual(snapshot["thread_url"], "https://news.ycombinator.com/item?id=999")

    def test_refresh_parameter_ignores_a_fresh_cache(self):
        self._save(datetime.now(timezone.utc).replace(microsecond=0).isoformat())
        requester = _successful_requester()

        with patch.object(hn, "_wait_for_crawl_delay"):
            jobs = hn.get_hn_jobs(refresh=True, requester=requester)

        self.assertEqual(len(requester.calls), 2)
        self.assertEqual([job["url"] for job in jobs],
                         ["https://jobs.ashbyhq.com/acme/123"])

    def test_refresh_failure_falls_back_to_the_cached_snapshot(self):
        old = (
            datetime.now(timezone.utc) - timedelta(days=60)
        ).replace(microsecond=0).isoformat()
        self._save(old)
        requester = FakeRequester()

        jobs, stats = hn.get_hn_jobs(return_stats=True, requester=requester)

        self.assertEqual([job["url"] for job in jobs],
                         ["https://example.com/hn-1"])
        stats = stats[hn.HN_ORIGIN]
        self.assertEqual(stats["error"], "network disabled")
        self.assertEqual(stats["fetched"], 1)

    def test_refresh_failure_without_a_cache_returns_no_jobs(self):
        requester = FakeRequester()
        jobs, stats = hn.get_hn_jobs(return_stats=True, requester=requester)
        self.assertEqual(jobs, [])
        self.assertEqual(set(stats), {hn.HN_ORIGIN})
        self.assertEqual(stats[hn.HN_ORIGIN]["error"], "network disabled")


class RunPayloadTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tempdir.name) / "payload.db"
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tempdir.cleanup()

    def test_payload_reports_snapshot_metadata_and_delay(self):
        import run

        db.save_hn_snapshot(
            "999",
            "Ask HN: Who is hiring? (November 2026)",
            "https://news.ycombinator.com/item?id=999",
            [{"title": "Engineer", "url": "https://example.com/1"}],
            datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        )
        payload = run._hn_payload()
        self.assertEqual(payload["snapshot"]["thread_id"], "999")
        self.assertEqual(payload["snapshot"]["job_count"], 1)
        self.assertTrue(payload["snapshot"]["fresh"])
        self.assertEqual(payload["cache_max_age_days"], 30)
        self.assertEqual(payload["crawl_delay_seconds"], 30)
        self.assertFalse(payload["refreshing"])
        self.assertEqual(len(payload["snapshots"]), 1)

    def test_origin_labels_cover_hn_ats_and_plain_sources(self):
        import run

        self.assertEqual(run._origin_label("hn"), "Hacker News")
        self.assertEqual(run._origin_label("ats:supabase"), "Supabase")
        self.assertEqual(run._origin_label("jobicy"), "")


if __name__ == "__main__":
    unittest.main()
