import io
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import db
from fetchers import fetch_config
from fetchers import fetch_local_merchants as local


UTC = timezone.utc
BASE_TIME = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
JOB_URL = 'https://www.jobsinkenya.co.ke/job/systems-developer/'


def make_job(url='https://example.com/job/1', title='Systems Developer',
             company='Board', description='Build and maintain internal systems.'):
    return {
        'title': title,
        'company': company,
        'location': 'Local (Kenya / East Africa)',
        'url': url,
        'desc': description,
    }


def detail_job(description=None):
    return make_job(
        url=JOB_URL,
        title='Systems Developer',
        company='JobsInKenya',
        description=title_only(description),
    )


def title_only(description=None):
    return 'Systems Developer' if description is None else description


class FakeResponse:
    def __init__(self, status_code=200, text=''):
        self.status_code = status_code
        self.text = text


class DiscoveryTests(unittest.TestCase):
    def _board_patches(self):
        return (
            patch.object(local, '_scrape_brightermonday', return_value=[]),
            patch.object(local, '_scrape_jobsinkenya', return_value=[]),
        )

    def test_discovery_delay_is_configurable_and_reported(self):
        queries = ['query ' + str(index) for index in range(20)]
        found = [make_job()]
        board, jobs = self._board_patches()
        with board, jobs, \
                patch.object(local, '_scrape_ddg', return_value=found) as ddg, \
                patch.object(local.time, 'sleep') as sleep:
            output = io.StringIO()
            with redirect_stdout(output):
                local.get_local_board_jobs(queries)
        self.assertEqual(ddg.call_count, 20)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [fetch_config.DISCOVERY_QUERY_DELAY_SECONDS] * 19,
        )
        self.assertIn('20 queries', output.getvalue())
        self.assertIn('expected wait 47.5s', output.getvalue())
        self.assertIn('20 ran, 0 skipped', output.getvalue())

    def test_expected_duration_helper_uses_the_configured_gap(self):
        self.assertEqual(
            fetch_config.expected_discovery_seconds(20),
            19 * fetch_config.DISCOVERY_QUERY_DELAY_SECONDS,
        )
        self.assertEqual(fetch_config.expected_discovery_seconds(1), 0)
        self.assertEqual(fetch_config.expected_discovery_seconds(0), 0)

    def test_two_consecutive_empty_responses_stop_the_phase(self):
        queries = ['one', 'two', 'three', 'four', 'five']
        calls = []

        def search(query):
            calls.append(query)
            return []

        board, jobs = self._board_patches()
        with board, jobs, patch.object(local, '_scrape_ddg', side_effect=search):
            output = io.StringIO()
            with redirect_stdout(output):
                result = local.get_local_board_jobs(queries, discovery_delay=0)
        self.assertEqual(calls, ['one', 'two'])
        self.assertEqual(result, [])
        self.assertIn('2 ran, 3 skipped', output.getvalue())
        self.assertIn('Stopped after 2 consecutive', output.getvalue())

    def test_a_success_resets_the_consecutive_failure_count(self):
        queries = ['one', 'two', 'three', 'four', 'five']
        calls = []

        def search(query):
            calls.append(query)
            if query == 'two':
                return [make_job(url='https://example.com/two')]
            return []

        board, jobs = self._board_patches()
        with board, jobs, patch.object(local, '_scrape_ddg', side_effect=search):
            output = io.StringIO()
            with redirect_stdout(output):
                local.get_local_board_jobs(queries, discovery_delay=0)
        self.assertEqual(calls, ['one', 'two', 'three', 'four'])
        self.assertIn('4 ran, 1 skipped', output.getvalue())

    def test_discovery_exceptions_never_fail_the_run(self):
        board_job = make_job(url='https://example.com/board')

        def search(_query):
            raise RuntimeError('search endpoint down')

        board, jobs = self._board_patches()
        with patch.object(local, '_scrape_brightermonday', return_value=[board_job]), \
                jobs, \
                patch.object(local, '_scrape_ddg', side_effect=search):
            output = io.StringIO()
            with redirect_stdout(output):
                result = local.get_local_board_jobs(
                    ['one', 'two', 'three'], discovery_delay=0,
                )
        self.assertEqual([job['title'] for job in result], ['Systems Developer'])
        self.assertIn('2 ran, 1 skipped', output.getvalue())
        self.assertIn('Query failed', output.getvalue())

    def test_blocked_response_is_treated_as_an_empty_search(self):
        with patch.object(
            local.requests, 'post',
            return_value=FakeResponse(403, 'blocked'),
        ):
            output = io.StringIO()
            with redirect_stdout(output):
                jobs = local._scrape_ddg('systems developer')
        self.assertEqual(jobs, [])
        self.assertIn('Challenged or blocked', output.getvalue())

    def test_challenge_marker_in_a_200_response_is_detected(self):
        with patch.object(
            local.requests, 'post',
            return_value=FakeResponse(200, 'Unusual traffic from your network'),
        ):
            output = io.StringIO()
            with redirect_stdout(output):
                jobs = local._scrape_ddg('systems developer')
        self.assertEqual(jobs, [])
        self.assertIn('Challenged or blocked', output.getvalue())

    def test_an_ordinary_result_that_mentions_challenge_is_not_blocked(self):
        html = (
            '<div class="result">'
            '<a class="result__a" href="https://example.com/job">'
            'Challenge yourself as a systems developer</a>'
            '<a class="result__snippet">Build reliable services.</a>'
            '</div>'
        )
        with patch.object(
            local.requests, 'post',
            return_value=FakeResponse(200, html),
        ):
            jobs = local._scrape_ddg('systems developer')
        self.assertEqual(len(jobs), 1)
        self.assertEqual(
            jobs[0]['url'], 'https://example.com/job',
        )


class DetailRetryTests(unittest.TestCase):
    def _cache(self, status, attempts, fetched_at):
        return {
            JOB_URL: {
                'status': status,
                'description': '' if status == 'failed' else 'Cached description',
                'attempts': attempts,
                'fetched_at': fetched_at.isoformat(),
            }
        }

    def test_failed_detail_is_not_retried_before_24_hours(self):
        cache = self._cache('failed', 1, BASE_TIME)
        calls = []
        jobs = [detail_job()]
        local.enrich_jobsinkenya_descriptions(
            jobs, cache=cache, stored={},
            fetch=lambda url: calls.append(url) or 'Fresh description',
            now=BASE_TIME + timedelta(hours=23),
            delay=0,
        )
        self.assertEqual(calls, [])
        self.assertTrue(jobs[0]['teaser'])
        self.assertEqual(cache[JOB_URL]['attempts'], 1)

    def test_failed_detail_is_retried_after_24_hours_and_can_succeed(self):
        cache = self._cache('failed', 1, BASE_TIME)
        calls = []
        jobs = [detail_job()]
        local.enrich_jobsinkenya_descriptions(
            jobs, cache=cache, stored={},
            fetch=lambda url: calls.append(url) or 'Fresh description',
            now=BASE_TIME + timedelta(hours=24, seconds=1),
            delay=0,
        )
        self.assertEqual(calls, [JOB_URL])
        self.assertFalse(jobs[0]['teaser'])
        self.assertEqual(cache[JOB_URL]['status'], 'ok')
        self.assertEqual(cache[JOB_URL]['attempts'], 2)
        self.assertEqual(cache[JOB_URL]['description'], 'Fresh description')

    def test_failed_detail_is_permanent_after_three_attempts(self):
        cache = self._cache('failed', 3, BASE_TIME)
        calls = []
        jobs = [detail_job()]
        local.enrich_jobsinkenya_descriptions(
            jobs, cache=cache, stored={},
            fetch=lambda url: calls.append(url) or 'Fresh description',
            now=BASE_TIME + timedelta(days=10),
            delay=0,
        )
        self.assertEqual(calls, [])
        self.assertTrue(jobs[0]['teaser'])
        self.assertEqual(cache[JOB_URL]['status'], 'failed')

    def test_three_failed_attempts_are_the_limit(self):
        cache = {}
        calls = []

        def fail(url):
            calls.append(url)
            raise RuntimeError('still down')

        current = BASE_TIME
        for _attempt in range(3):
            jobs = [detail_job()]
            local.enrich_jobsinkenya_descriptions(
                jobs, cache=cache, stored={}, fetch=fail, now=current, delay=0,
            )
            self.assertTrue(jobs[0]['teaser'])
            current += timedelta(hours=24, seconds=1)

        self.assertEqual(len(calls), 3)
        self.assertEqual(cache[JOB_URL]['status'], 'failed')
        self.assertEqual(cache[JOB_URL]['attempts'], 3)

        jobs = [detail_job()]
        local.enrich_jobsinkenya_descriptions(
            jobs, cache=cache, stored={}, fetch=fail,
            now=current + timedelta(days=1), delay=0,
        )
        self.assertEqual(len(calls), 3)
        self.assertTrue(jobs[0]['teaser'])

    def test_successful_detail_stays_permanent(self):
        cache = self._cache('ok', 1, BASE_TIME)
        calls = []
        jobs = [detail_job()]
        local.enrich_jobsinkenya_descriptions(
            jobs, cache=cache, stored={},
            fetch=lambda url: calls.append(url) or 'Fresh description',
            now=BASE_TIME + timedelta(days=365),
            delay=0,
        )
        self.assertEqual(calls, [])
        self.assertEqual(jobs[0]['desc'], 'Cached description')
        self.assertFalse(jobs[0]['teaser'])


class DetailCacheDatabaseTests(unittest.TestCase):
    def test_old_cache_table_is_migrated_with_attempts_and_backed_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_path = db.DB_PATH
            path = Path(tmp) / 'migrate.db'
            db.DB_PATH = path
            try:
                conn = sqlite3.connect(path)
                conn.execute('''CREATE TABLE local_detail_cache(
                    url TEXT PRIMARY KEY,
                    description TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )''')
                conn.execute(
                    '''INSERT INTO local_detail_cache(url, description, status)
                       VALUES(?,?,?)''',
                    ('https://example.com/old', '', 'failed'),
                )
                conn.commit()
                conn.close()

                db.init_db()
                cache = db.get_local_detail_cache()
                self.assertEqual(cache['https://example.com/old']['attempts'], 1)
                self.assertTrue(cache['https://example.com/old']['fetched_at'])
                backups = list(Path(tmp).glob('migrate.db.bak-*'))
                self.assertEqual(len(backups), 1)
            finally:
                db.DB_PATH = old_path

    def test_failed_attempts_are_incremented_and_success_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_path = db.DB_PATH
            db.DB_PATH = Path(tmp) / 'cache.db'
            try:
                db.save_local_detail_entries([
                    {'url': 'https://example.com/one', 'description': '',
                     'status': 'failed', 'attempts': 1},
                ])
                cache = db.get_local_detail_cache()
                self.assertEqual(cache['https://example.com/one']['attempts'], 1)

                db.save_local_detail_entries([
                    {'url': 'https://example.com/one', 'description': '',
                     'status': 'failed', 'attempts': 2},
                ])
                cache = db.get_local_detail_cache()
                self.assertEqual(cache['https://example.com/one']['attempts'], 2)
                self.assertEqual(cache['https://example.com/one']['status'], 'failed')

                db.save_local_detail_entries([
                    {'url': 'https://example.com/one', 'description': 'Recovered',
                     'status': 'ok', 'attempts': 3},
                ])
                cache = db.get_local_detail_cache()
                self.assertEqual(cache['https://example.com/one']['status'], 'ok')
                self.assertEqual(cache['https://example.com/one']['description'], 'Recovered')
            finally:
                db.DB_PATH = old_path


class MyJobMagIndependenceTests(unittest.TestCase):
    def test_myjobmag_runs_when_all_other_local_sources_are_empty(self):
        import run

        myjobmag_job = make_job(
            url='https://www.myjobmag.co.ke/job/systems-developer',
            company='MyJobMag',
        )
        with patch.object(run.db, 'get_discovery_queries', return_value=[]), \
                patch.object(run.db, 'get_local_sites', return_value=[]), \
                patch.object(run, 'get_local_board_jobs', return_value=[]), \
                patch.object(run, 'get_career_site_jobs', return_value=[]), \
                patch.object(run, 'get_myjobmag_jobs',
                             return_value=[myjobmag_job]) as myjobmag:
            jobs = run._fetch_local_jobs()
        self.assertEqual(jobs, [myjobmag_job])
        myjobmag.assert_called_once_with()

    def test_myjobmag_runs_when_the_board_fetch_raises(self):
        import run

        myjobmag_job = make_job(
            url='https://www.myjobmag.co.ke/job/systems-developer',
            company='MyJobMag',
        )
        with patch.object(run.db, 'get_discovery_queries', return_value=[]), \
                patch.object(run.db, 'get_local_sites', return_value=[]), \
                patch.object(run, 'get_local_board_jobs',
                             side_effect=RuntimeError('boards down')), \
                patch.object(run, 'get_career_site_jobs', return_value=[]), \
                patch.object(run, 'get_myjobmag_jobs',
                             return_value=[myjobmag_job]) as myjobmag:
            jobs = run._fetch_local_jobs()
        self.assertEqual(jobs, [myjobmag_job])
        myjobmag.assert_called_once_with()

    def test_myjobmag_failure_keeps_the_other_local_jobs(self):
        import run

        board_job = make_job(url='https://example.com/board')
        with patch.object(run.db, 'get_discovery_queries', return_value=[]), \
                patch.object(run.db, 'get_local_sites', return_value=[]), \
                patch.object(run, 'get_local_board_jobs', return_value=[board_job]), \
                patch.object(run, 'get_career_site_jobs', return_value=[]), \
                patch.object(run, 'get_myjobmag_jobs',
                             side_effect=RuntimeError('MyJobMag down')):
            jobs = run._fetch_local_jobs()
        self.assertEqual(jobs, [board_job])

    def test_myjobmag_runs_when_description_enrichment_raises(self):
        import run

        board_job = make_job(url='https://example.com/board')
        myjobmag_job = make_job(
            url='https://www.myjobmag.co.ke/job/systems-developer',
            company='MyJobMag',
        )
        with patch.object(run.db, 'get_discovery_queries', return_value=[]), \
                patch.object(run.db, 'get_local_sites', return_value=[]), \
                patch.object(run, 'get_local_board_jobs', return_value=[board_job]), \
                patch.object(run, '_enrich_local_descriptions',
                             side_effect=RuntimeError('enrichment down')), \
                patch.object(run, 'get_career_site_jobs', return_value=[]), \
                patch.object(run, 'get_myjobmag_jobs',
                             return_value=[myjobmag_job]) as myjobmag:
            jobs = run._fetch_local_jobs()
        self.assertEqual(jobs, [board_job, myjobmag_job])
        myjobmag.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
