import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
import sqlite3

from app import db
from fetchers import fetch_live_jobs as live
from fetchers import fetch_rss_jobs as rss
from fetchers.fetch_report import SourceReport
from run import _build_batch_stats, _log_store_failure


FEED_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Example feed</title>
    <item>
      <title>Acme: Backend Engineer</title>
      <region>Anywhere in the World</region>
      <country></country>
      <state></state>
      <link>https://example.com/jobs/1</link>
      <description>&lt;p&gt;Build reliable systems.&lt;/p&gt;</description>
      <pubDate>Tue, 10 Nov 2026 10:00:00 +0000</pubDate>
      <expires_at>2026-12-01T00:00:00Z</expires_at>
    </item>
  </channel>
</rss>
"""


class FakeResponse:
    status_code = 200
    content = FEED_XML


class SourceReportTests(unittest.TestCase):
    def test_counts_and_first_error_are_thread_safe_and_normalised(self):
        report = SourceReport("jobicy")
        report.add(3)
        report.add("2")
        report.add("not-a-number")
        self.assertEqual(report.fetched, 5)

        report.fail("first failure")
        report.fail("second failure")
        self.assertEqual(report.error, "first failure")
        self.assertEqual(
            report.as_dict(),
            {"source": "jobicy", "fetched": 5, "error": "first failure"},
        )

    def test_empty_error_has_a_readable_fallback(self):
        report = SourceReport("remoteok")
        report.fail(None)
        self.assertEqual(report.error, "unknown error")


class BatchStatsTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tempdir.name) / "stats.db"
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tempdir.cleanup()

    def test_rows_round_trip_and_reruns_replace_the_same_source(self):
        saved = db.save_batch_stats("batch-one", [
            {
                "source": "jobicy",
                "fetched": "12",
                "kept": 5,
                "strict": 2,
                "redflag": 1,
                "below10": 3,
                "dropped_expired": 4,
                "dropped_age": 7,
                "error": "",
            },
            {
                "source": "remoteok",
                "fetched": 0,
                "kept": 0,
                "strict": 0,
                "redflag": 0,
                "below10": 0,
                "error": "HTTP 500",
            },
        ])
        self.assertEqual(saved, 2)

        rows = {row["source"]: row for row in db.get_batch_stats("batch-one")}
        self.assertEqual(set(rows), {"jobicy", "remoteok"})
        self.assertEqual(rows["jobicy"]["fetched"], 12)
        self.assertEqual(rows["jobicy"]["kept"], 5)
        self.assertEqual(rows["jobicy"]["strict"], 2)
        self.assertEqual(rows["jobicy"]["redflag"], 1)
        self.assertEqual(rows["jobicy"]["below10"], 3)
        self.assertEqual(rows["jobicy"]["dropped_expired"], 4)
        self.assertEqual(rows["jobicy"]["dropped_age"], 7)
        self.assertEqual(rows["remoteok"]["error"], "HTTP 500")
        self.assertEqual(rows["remoteok"]["dropped_expired"], 0)
        self.assertEqual(rows["remoteok"]["dropped_age"], 0)

        db.save_batch_stats("batch-one", [{
            "source": "jobicy",
            "fetched": 1,
            "kept": 1,
            "strict": 1,
        }])
        rows = {row["source"]: row for row in db.get_batch_stats("batch-one")}
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows["jobicy"]["fetched"], 1)
        self.assertEqual(rows["jobicy"]["strict"], 1)

    def test_unfiltered_read_is_newest_batch_first(self):
        db.save_batch_stats("batch-a", [{"source": "jobicy", "fetched": 1}])
        db.save_batch_stats("batch-b", [{"source": "jobicy", "fetched": 2}])
        rows = db.get_batch_stats()
        self.assertEqual([row["batch_id"] for row in rows], ["batch-b", "batch-a"])

    def test_old_batch_stats_table_gets_additive_freshness_columns(self):
        conn = sqlite3.connect(db.DB_PATH)
        conn.execute('DROP TABLE batch_stats')
        conn.execute('''CREATE TABLE batch_stats(
            batch_id TEXT NOT NULL,
            source TEXT NOT NULL,
            fetched INTEGER NOT NULL DEFAULT 0,
            kept INTEGER NOT NULL DEFAULT 0,
            strict INTEGER NOT NULL DEFAULT 0,
            redflag INTEGER NOT NULL DEFAULT 0,
            below10 INTEGER NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(batch_id, source)
        )''')
        conn.commit()
        conn.close()

        db.init_db()

        conn = sqlite3.connect(db.DB_PATH)
        columns = {
            row[1] for row in conn.execute('PRAGMA table_info(batch_stats)')
        }
        conn.close()
        self.assertIn('dropped_expired', columns)
        self.assertIn('dropped_age', columns)


class LiveStatsTests(unittest.TestCase):
    def test_return_stats_reports_counts_and_source_errors(self):
        def fail(_requester=None, _report=None):
            raise RuntimeError("down")

        def ok(_requester=None, _report=None):
            return [{
                "title": "Engineer",
                "url": "https://example.com/job",
                "origin": "remoteok",
            }]

        with patch.object(live, "_fetch_workingnomads", side_effect=fail), \
                patch.object(live, "_fetch_jobicy", return_value=[]), \
                patch.object(live, "_fetch_himalayas", return_value=[]), \
                patch.object(live, "_fetch_remoteok", side_effect=ok):
            jobs, stats = live.get_live_remote_jobs(return_stats=True)

        self.assertEqual([job["title"] for job in jobs], ["Engineer"])
        self.assertEqual(stats["workingnomads"]["error"], "down")
        self.assertEqual(stats["remoteok"]["fetched"], 1)
        self.assertEqual(stats["remoteok"]["error"], "")


class BuildBatchStatsTests(unittest.TestCase):
    def test_strict_redflag_and_below_threshold_counts(self):
        scored = [
            {"origin": "jobicy", "score": 12, "redFlags": []},
            {"origin": "jobicy", "score": 4, "redFlags": []},
            {"origin": "jobicy", "score": 20, "redFlags": ["senior"]},
            {"origin": "weworkremotely", "score": 10, "redFlags": []},
        ]
        fetch_stats = {
            "jobicy": {"fetched": 50, "error": ""},
            "remoteok": {"fetched": 0, "error": "HTTP 500"},
        }
        rows = {
            row["source"]: row
            for row in _build_batch_stats(
                scored, fetch_stats, strict_min=10,
                fresh_by_origin={
                    "jobicy": {
                        "expired": 2,
                        "older_than_45_days": 3,
                        "undated_older_than_30_days": 1,
                    },
                },
            )
        }
        self.assertEqual(rows["jobicy"]["fetched"], 50)
        self.assertEqual(rows["jobicy"]["kept"], 3)
        self.assertEqual(rows["jobicy"]["strict"], 1)
        self.assertEqual(rows["jobicy"]["redflag"], 1)
        self.assertEqual(rows["jobicy"]["below10"], 1)
        self.assertEqual(rows["jobicy"]["dropped_expired"], 2)
        self.assertEqual(rows["jobicy"]["dropped_age"], 4)
        self.assertEqual(rows["weworkremotely"]["kept"], 1)
        self.assertEqual(rows["weworkremotely"]["strict"], 1)
        self.assertEqual(rows["remoteok"]["kept"], 0)
        self.assertEqual(rows["remoteok"]["error"], "HTTP 500")

    def test_non_dict_stats_entry_is_skipped_instead_of_crashing(self):
        scored = [{"origin": "hn", "score": 12, "redFlags": []}]
        buffer = StringIO()
        with redirect_stdout(buffer):
            rows = {
                row["source"]: row
                for row in _build_batch_stats(
                    scored,
                    {"source": "hn", "fetched": 210, "error": ""},
                    strict_min=10,
                )
            }

        self.assertIn("hn", rows)
        self.assertEqual(rows["hn"]["kept"], 1)
        self.assertIn("Ignoring malformed fetch stats", buffer.getvalue())


class StoreFailureDiagnosticsTests(unittest.TestCase):
    def _capture(self, jobs, fetch_stats):
        buffer = StringIO()
        try:
            raise AttributeError("'str' object has no attribute 'get'")
        except AttributeError as exc:
            with redirect_stdout(buffer):
                _log_store_failure('Global', exc, jobs, fetch_stats)
        return buffer.getvalue()

    def test_traceback_and_malformed_stats_entry_are_logged(self):
        jobs = [{
            'origin': 'jobicy', 'title': 'Engineer', 'score': 0,
            'matches': [], 'redFlags': [],
        }]
        fetch_stats = {
            'jobicy': {'fetched': 1, 'error': ''},
            'source': 'hackernews',
            'fetched': 210,
            'error': '',
        }
        output = self._capture(jobs, fetch_stats)

        self.assertIn('Traceback (most recent call last)', output)
        self.assertIn('test_observability.py', output)
        self.assertRegex(output, r'line \d+')
        self.assertIn("AttributeError: 'str' object has no attribute 'get'", output)
        self.assertIn('origins: jobicy=1', output)
        self.assertIn("key='source' type=str", output)
        self.assertIn(
            "malformed stats entry: source='source' expected a dict",
            output,
        )

    def test_malformed_job_field_names_the_source_and_field(self):
        jobs = [{
            'origin': 'ats:acme', 'title': 'Engineer', 'score': 0,
            'matches': 'not-a-list', 'redFlags': [],
        }]
        output = self._capture(jobs, None)

        self.assertIn(
            "Malformed job field: source='ats:acme' field='matches' type=str",
            output,
        )


class WeWorkRemotelyTests(unittest.TestCase):
    def test_entry_region_company_title_dates_and_teaser(self):
        report = SourceReport("weworkremotely")
        with patch.object(rss.requests, "get", return_value=FakeResponse()):
            jobs = rss._fetch_feed(
                "WeWorkRemotely",
                "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
                report,
            )

        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["title"], "Backend Engineer")
        self.assertEqual(job["company"], "Acme")
        self.assertEqual(job["location"], "Remote (Anywhere in the World)")
        self.assertEqual(job["url"], "https://example.com/jobs/1")
        self.assertEqual(job["origin"], "weworkremotely")
        self.assertEqual(job["posted_at"], "2026-11-10T10:00:00+00:00")
        self.assertEqual(job["expires_at"], "2026-12-01T00:00:00+00:00")
        self.assertTrue(job["teaser"])
        self.assertEqual(report.fetched, 1)
        self.assertEqual(report.error, "")

    def test_bad_date_is_empty_instead_of_invalid(self):
        self.assertEqual(rss.parse_feed_date("not a date"), "")
        self.assertEqual(rss.parse_feed_date(None), "")

    def test_feed_cap_is_high_enough_for_the_full_stack_page(self):
        self.assertGreaterEqual(rss.MAX_ENTRIES_PER_FEED, 102)

    def test_cross_feed_dedupe_and_one_feed_failure_is_isolated(self):
        duplicate = {
            "title": "Duplicated",
            "company": "Acme",
            "url": "https://example.com/duplicate",
            "origin": "weworkremotely",
        }
        unique = {
            "title": "Unique",
            "company": "Acme",
            "url": "https://example.com/unique",
            "origin": "weworkremotely",
        }
        calls = []

        def fake_feed(_name, url, report=None):
            calls.append(url)
            if len(calls) == 1:
                raise RuntimeError("feed down")
            return [duplicate] if len(calls) == 2 else [duplicate, unique]

        with patch.object(rss, "_fetch_feed", side_effect=fake_feed):
            jobs, stats = rss.get_rss_remote_jobs(return_stats=True)

        self.assertEqual(len(calls), 4)
        self.assertEqual(
            [job["url"] for job in jobs],
            ["https://example.com/duplicate", "https://example.com/unique"],
        )
        self.assertEqual(stats["weworkremotely"]["error"], "feed down")


if __name__ == "__main__":
    unittest.main()
