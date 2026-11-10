import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import db
from fetchers import fetch_ats_jobs as ats


class FakeResponse:
    def __init__(self, status=200, payload=None, text=None):
        self.status_code = status
        self._payload = payload
        self.text = text or json.dumps(payload or {})

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeRequester:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append((url, headers, timeout))
        return self.response


class BoardConfigTests(unittest.TestCase):
    def test_seed_is_supported_unique_and_within_the_board_cap(self):
        self.assertEqual(len(ats.ATS_BOARDS), 14)
        self.assertLessEqual(len(ats.ATS_BOARDS), ats.MAX_BOARDS_PER_RUN)
        origins = [ats.board_origin(board) for board in ats.ATS_BOARDS]
        self.assertEqual(len(origins), len(set(origins)))
        self.assertEqual(
            {board["provider"] for board in ats.ATS_BOARDS},
            {"ashby", "greenhouse", "lever"},
        )

    def test_deferred_boards_are_absent(self):
        companies = {board["company"].lower() for board in ats.ATS_BOARDS}
        for deferred in ("cal.com", "deel", "automattic", "hasura", "remote", "neon"):
            self.assertNotIn(deferred, companies)

    def test_clickhouse_keeps_only_langfuse_titles(self):
        clickhouse = next(
            board for board in ats.ATS_BOARDS
            if board["company"] == "ClickHouse"
        )
        self.assertEqual(clickhouse["title_filter"], "Langfuse")

    def test_origins_have_display_labels(self):
        self.assertEqual(ats.origin_label("ats:supabase"), "Supabase")
        self.assertEqual(ats.origin_label("ats:clickhouse"), "ClickHouse")
        self.assertEqual(ats.origin_label("jobicy"), "")

    def test_pacing_is_one_request_per_second(self):
        self.assertEqual(ats.REQUEST_INTERVAL_SECONDS, 1.0)


class AshbyParserTests(unittest.TestCase):
    def test_maps_listed_jobs_and_skips_unlisted(self):
        payload = {"jobs": [
            {
                "title": "Platform Engineer",
                "location": "Remote, Global",
                "jobUrl": "https://jobs.ashbyhq.com/supabase/1",
                "descriptionHtml": "<p>Build &amp; ship.</p>",
                "publishedAt": "2026-07-31T18:56:39.246+00:00",
                "isListed": True,
            },
            {
                "title": "Hidden Role",
                "jobUrl": "https://jobs.ashbyhq.com/supabase/2",
                "isListed": False,
            },
        ]}
        jobs = ats._ashby_jobs(payload, "Supabase", "ats:supabase")
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["company"], "Supabase")
        self.assertEqual(job["origin"], "ats:supabase")
        self.assertEqual(job["location"], "Remote, Global")
        self.assertEqual(job["desc"], "Build & ship.")
        self.assertEqual(job["posted_at"], "2026-07-31T18:56:39+00:00")

    def test_missing_location_defaults_to_worldwide(self):
        jobs = ats._ashby_jobs(
            {"jobs": [{"title": "Engineer", "jobUrl": "https://example.com/1"}]},
            "Example",
            "ats:example",
        )
        self.assertEqual(jobs[0]["location"], "Remote (Worldwide)")


class GreenhouseParserTests(unittest.TestCase):
    def test_maps_content_location_and_dates(self):
        payload = {"jobs": [{
            "title": "Software Engineer",
            "location": {"name": "Remote - Germany"},
            "absolute_url": "https://job-boards.greenhouse.io/vercel/jobs/1",
            "content": "&lt;p&gt;Ship &amp;amp; learn.&lt;/p&gt;",
            "first_published": "2026-10-22T11:22:01-04:00",
            "application_deadline": "2026-12-01",
        }]}
        jobs = ats._greenhouse_jobs(payload, "Vercel", "ats:vercel")
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["location"], "Remote - Germany")
        self.assertEqual(job["desc"], "Ship & learn.")
        self.assertEqual(job["posted_at"], "2026-10-22T15:22:01+00:00")
        self.assertEqual(job["expires_at"], "2026-12-01T00:00:00+00:00")


class LeverParserTests(unittest.TestCase):
    def test_maps_categories_plain_description_and_epoch_date(self):
        payload = [{
            "text": "Backend Engineer",
            "categories": {
                "location": "Canada, Central America",
                "allLocations": ["Canada", "Central America"],
            },
            "hostedUrl": "https://jobs.lever.co/toptal/1",
            "descriptionPlain": "Build the network.",
            "additionalPlain": "Remote role.",
            "createdAt": 1789027672366,
        }]
        jobs = ats._lever_jobs(payload, "Toptal", "ats:toptal")
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["location"], "Remote (Canada, Central America)")
        self.assertEqual(job["desc"], "Build the network. Remote role.")
        self.assertTrue(job["posted_at"].startswith("2026-09-"))
        self.assertEqual(job["expires_at"], "")


class FetchBoardTests(unittest.TestCase):
    def test_fetch_board_records_first_error_and_skips_pacing(self):
        board = {"company": "Sentry", "provider": "ashby", "token": "sentry"}
        requester = FakeRequester(FakeResponse(status=503))
        report = ats.SourceReport("ats:sentry")
        jobs = ats._fetch_board(board, requester=requester, report=report, pace=False)
        self.assertEqual(jobs, [])
        self.assertEqual(report.error, "HTTP 503")
        self.assertEqual(len(requester.calls), 1)
        self.assertIn("api.ashbyhq.com", requester.calls[0][0])

    def test_title_filter_is_case_insensitive(self):
        board = next(
            board for board in ats.ATS_BOARDS
            if board["company"] == "ClickHouse"
        )
        payload = {"jobs": [
            {"title": "Langfuse - Backend Engineer", "jobUrl": "https://example.com/1"},
            {"title": "Cloud Engineer", "jobUrl": "https://example.com/2"},
            {"title": "Head of Marketing, Langfuse", "jobUrl": "https://example.com/3"},
        ]}
        requester = FakeRequester(FakeResponse(payload=payload))
        report = ats.SourceReport("ats:clickhouse")
        jobs = ats._fetch_board(board, requester=requester, report=report, pace=False)
        self.assertEqual(
            [job["title"] for job in jobs],
            ["Langfuse - Backend Engineer", "Head of Marketing, Langfuse"],
        )
        self.assertEqual(report.fetched, 3)

    def test_one_board_failure_does_not_fail_the_ats_run(self):
        calls = []

        def fake_fetch(board, report=None, pace=True):
            calls.append(board["company"])
            if len(calls) == 1:
                raise RuntimeError("board down")
            return [{
                "title": "Engineer",
                "company": board["company"],
                "location": "Remote",
                "url": "https://example.com/" + board["token"],
                "desc": "body",
                "origin": ats.board_origin(board),
            }]

        with patch.object(ats, "_fetch_board", side_effect=fake_fetch), \
                patch.object(ats, "_pace"):
            jobs, stats = ats.get_ats_jobs(return_stats=True)

        self.assertEqual(len(jobs), len(ats.ATS_BOARDS) - 1)
        first = ats.board_origin(ats.ATS_BOARDS[0])
        self.assertEqual(stats[first]["error"], "board down")
        self.assertEqual(stats[ats.board_origin(ats.ATS_BOARDS[1])]["fetched"], 0)


class OriginPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tempdir.name) / "ats.db"
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tempdir.cleanup()

    def test_origin_round_trips_through_save_and_get(self):
        db.save_jobs([{
            "title": "Engineer",
            "company": "Supabase",
            "location": "Remote",
            "url": "https://example.com/ats",
            "desc": "body",
            "score": 10,
            "matches": [],
            "redFlags": [],
            "origin": "ats:supabase",
        }], "global")
        row = db.get_jobs("global")[0]
        self.assertEqual(row["origin"], "ats:supabase")
        self.assertEqual(row["source"], "global")


if __name__ == "__main__":
    unittest.main()
