import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from app import db, freshness, job_dashboard
from app.dates import as_utc, to_iso
from fetchers import fetch_live_jobs as live_jobs


NOW = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)


def _job(**overrides):
    value = {
        'title': 'Engineer',
        'company': 'Acme',
        'url': 'https://example.com/1',
        'posted_at': '',
        'expires_at': '',
        'fetched_at': '2026-11-10 12:00:00',
    }
    value.update(overrides)
    return value


class TimestampTests(unittest.TestCase):
    def test_parses_iso_epoch_and_sqlite_values(self):
        self.assertEqual(
            to_iso('2026-11-10T10:00:00Z'), '2026-11-10T10:00:00+00:00',
        )
        self.assertEqual(
            to_iso(1794111616), '2026-11-08T04:20:16+00:00',
        )
        self.assertEqual(
            to_iso(1794111616000), '2026-11-08T04:20:16+00:00',
        )
        self.assertEqual(
            to_iso('2026-11-10 10:00:00'), '2026-11-10T10:00:00+00:00',
        )
        self.assertEqual(
            to_iso('2026-11-10'), '2026-11-10T00:00:00+00:00',
        )

    def test_unusable_values_return_empty(self):
        for value in (None, '', 'not a date', '2026-13-01', object()):
            with self.subTest(value=value):
                self.assertEqual(to_iso(value), '')
                self.assertIsNone(as_utc(value))


class FreshnessRuleTests(unittest.TestCase):
    def test_source_expiry_always_drops_even_with_the_age_cap_off(self):
        expired = _job(expires_at='2026-11-10T00:00:00+00:00')
        future = _job(expires_at='2026-11-12T00:00:00+00:00')
        invalid = _job(expires_at='not a date')

        self.assertEqual(freshness.drop_reason(expired, now=NOW, age_cap=False), 'expired')
        self.assertEqual(freshness.drop_reason(future, now=NOW, age_cap=False), '')
        self.assertEqual(freshness.drop_reason(invalid, now=NOW, age_cap=False), '')

    def test_dated_jobs_drop_after_45_days(self):
        exactly_45 = _job(posted_at='2026-09-27T12:00:00+00:00')
        older = _job(posted_at='2026-09-26T12:00:00+00:00')

        self.assertEqual(freshness.drop_reason(exactly_45, now=NOW, age_cap=True), '')
        self.assertEqual(
            freshness.drop_reason(older, now=NOW, age_cap=True),
            'older_than_45_days',
        )

    def test_undated_jobs_drop_after_30_days_since_first_seen(self):
        exactly_30 = _job(fetched_at='2026-10-12 12:00:00')
        older = _job(fetched_at='2026-10-11 12:00:00')

        self.assertEqual(freshness.drop_reason(exactly_30, now=NOW, age_cap=True), '')
        self.assertEqual(
            freshness.drop_reason(older, now=NOW, age_cap=True),
            'undated_older_than_30_days',
        )

    def test_date_wins_over_an_old_first_seen(self):
        job = _job(
            posted_at='2026-11-01T00:00:00+00:00',
            fetched_at='2026-01-01 00:00:00',
        )
        self.assertEqual(freshness.drop_reason(job, now=NOW, age_cap=True), '')

    def test_age_cap_off_keeps_old_dated_and_undated_jobs(self):
        jobs = [
            _job(url='https://example.com/dated',
                 posted_at='2026-01-01T00:00:00+00:00'),
            _job(url='https://example.com/undated',
                 fetched_at='2026-01-01 00:00:00'),
        ]
        kept, stats = freshness.filter_fresh_jobs(
            jobs, now=NOW, age_cap=False, return_stats=True,
        )
        self.assertEqual(len(kept), 2)
        self.assertFalse(stats['age_cap'])
        self.assertEqual(stats['kept'], 2)

    def test_future_and_missing_dates_stay(self):
        for job in (
            _job(posted_at='2026-12-01T00:00:00+00:00'),
            _job(fetched_at=''),
            _job(posted_at='garbage', fetched_at='garbage'),
        ):
            with self.subTest(job=job):
                self.assertEqual(freshness.drop_reason(job, now=NOW, age_cap=True), '')

    def test_mixed_batch_reports_each_drop_reason(self):
        jobs = [
            _job(url='https://example.com/keep'),
            _job(url='https://example.com/expired',
                 expires_at='2026-11-01T00:00:00+00:00'),
            _job(url='https://example.com/old',
                 posted_at='2026-09-01T00:00:00+00:00'),
            _job(url='https://example.com/undated',
                 fetched_at='2026-09-01 00:00:00'),
        ]
        kept, stats = freshness.filter_fresh_jobs(
            jobs, now=NOW, age_cap=True, return_stats=True,
        )
        self.assertEqual([job['url'] for job in kept], ['https://example.com/keep'])
        self.assertEqual(stats['kept'], 1)
        self.assertEqual(stats['expired'], 1)
        self.assertEqual(stats['older_than_45_days'], 1)
        self.assertEqual(stats['undated_older_than_30_days'], 1)
        self.assertEqual(
            freshness.summary(stats),
            '1 expired, 1 older than 45 days, '
            '1 undated and first seen over 30 days ago',
        )

    def test_age_cap_environment_switch(self):
        self.assertTrue(freshness.age_cap_enabled({}))
        for value in ('0', 'false', 'no', 'off'):
            with self.subTest(value=value):
                self.assertFalse(
                    freshness.age_cap_enabled({freshness.AGE_CAP_ENV: value}),
                )
        for value in ('1', 'true', 'yes', 'on', 'anything'):
            with self.subTest(value=value):
                self.assertTrue(
                    freshness.age_cap_enabled({freshness.AGE_CAP_ENV: value}),
                )


class DatabaseFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tempdir.name) / 'freshness.db'
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tempdir.cleanup()

    def _save(self, batch_id, **extra):
        db.save_jobs([{
            'title': 'Engineer',
            'company': 'Acme',
            'location': 'Remote',
            'url': 'https://example.com/role',
            'desc': 'Build things.',
            'score': 1,
            **extra,
        }], 'global', batch_id=batch_id)

    def test_posted_and_expiry_round_trip(self):
        self._save(
            'batch-one',
            posted_at='2026-11-01T00:00:00+00:00',
            expires_at='2026-12-01T00:00:00+00:00',
        )
        row = db.get_jobs('global')[0]
        self.assertEqual(row['posted_at'], '2026-11-01T00:00:00+00:00')
        self.assertEqual(row['expires_at'], '2026-12-01T00:00:00+00:00')

    def test_resaving_preserves_first_seen_and_known_dates(self):
        self._save(
            'batch-one',
            posted_at='2026-11-01T00:00:00+00:00',
            expires_at='2026-12-01T00:00:00+00:00',
        )
        first = db.get_jobs('global')[0]

        conn = sqlite3.connect(db.DB_PATH)
        conn.execute(
            "UPDATE jobs SET fetched_at='2026-10-01 00:00:00' WHERE url=?",
            ('https://example.com/role',),
        )
        conn.commit()
        conn.close()

        self._save('batch-two')
        second = db.get_jobs('global')[0]

        self.assertEqual(len(db.get_jobs('global')), 1)
        self.assertEqual(second['id'], first['id'])
        self.assertEqual(second['batch_id'], 'batch-two')
        self.assertEqual(second['fetched_at'], '2026-10-01 00:00:00')
        self.assertEqual(second['posted_at'], '2026-11-01T00:00:00+00:00')
        self.assertEqual(second['expires_at'], '2026-12-01T00:00:00+00:00')

    def test_resaving_updates_dates_when_the_source_supplies_new_ones(self):
        self._save('batch-one', posted_at='2026-11-01T00:00:00+00:00')
        self._save('batch-two', posted_at='2026-11-05T00:00:00+00:00')
        row = db.get_jobs('global')[0]
        self.assertEqual(row['posted_at'], '2026-11-05T00:00:00+00:00')


class FetcherDateTests(unittest.TestCase):
    def test_himalayas_and_jobicy_dates_are_mapped(self):
        himalayas = live_jobs._himalayas_job({
            'title': 'Engineer',
            'companyName': 'Acme',
            'pubDate': 1794111616,
            'expiryDate': 1796695842,
            'locationRestrictions': [],
        })
        self.assertEqual(himalayas['posted_at'], '2026-11-08T04:20:16+00:00')
        self.assertEqual(himalayas['expires_at'], '2026-12-08T02:10:42+00:00')

        jobicy = live_jobs._jobicy_job({
            'jobTitle': 'Engineer',
            'companyName': 'Acme',
            'pubDate': '2026-11-10T04:22:03+00:00',
        })
        self.assertEqual(jobicy['posted_at'], '2026-11-10T04:22:03+00:00')

    def test_remoteok_uses_its_iso_date(self):
        jobs = live_jobs._remoteok_jobs([{
            'position': 'Engineer',
            'company': 'Acme',
            'url': 'https://remoteok.com/remote-jobs/1',
            'date': '2026-11-10T10:00:00+00:00',
            'epoch': 1794304800,
        }])
        self.assertEqual(jobs[0]['posted_at'], '2026-11-10T10:00:00+00:00')

    def test_working_nomads_uses_pub_date(self):
        class Response:
            status_code = 200
            content = json.dumps([{
                'title': 'Engineer',
                'company_name': 'Acme',
                'location': 'Worldwide',
                'url': 'https://workingnomads.com/jobs/1',
                'description': 'Build things.',
                'pub_date': '2026-11-10T10:00:00Z',
            }]).encode('utf-8')

        class Requester:
            def get(self, _source, _url):
                return Response()

        jobs = live_jobs._fetch_workingnomads(requester=Requester())
        self.assertEqual(jobs[0]['posted_at'], '2026-11-10T10:00:00+00:00')


class DashboardFreshnessTests(unittest.TestCase):
    def test_expired_rows_never_reach_the_bootstrap(self):
        now = datetime.now(timezone.utc)
        fresh = {
            'title': 'Fresh',
            'company': 'Acme',
            'location': 'Remote',
            'url': 'https://example.com/fresh',
            'desc': '',
            'expires_at': (now + timedelta(days=30)).isoformat(),
        }
        expired = dict(
            fresh,
            title='Expired',
            url='https://example.com/expired',
            expires_at=(now - timedelta(days=30)).isoformat(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'dashboard.html'
            with mock.patch.object(job_dashboard, 'DASHBOARD_PATH', target):
                job_dashboard.build_dashboard(
                    remote_jobs=[fresh, expired],
                    local_leads=[],
                    config=job_dashboard.get_scoring_config('balanced'),
                )
            html = target.read_text(encoding='utf-8')
        raw = html.split('window.__JSEARCH_BOOTSTRAP__ = ', 1)[1].split(
            ';</script>', 1
        )[0]
        data = json.loads(raw)
        self.assertEqual([job['title'] for job in data['jobs']], ['Fresh'])


if __name__ == '__main__':
    unittest.main()
