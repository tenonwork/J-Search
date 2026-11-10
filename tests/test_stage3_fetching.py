import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

from app import db
from fetchers import fetch_career_sites as sites
from fetchers import fetch_config as fetch_config
from fetchers import fetch_live_jobs as live
from fetchers import fetch_local_merchants as local


FIXTURES = Path(__file__).resolve().parent / 'fixtures'


class FakeResponse:
    def __init__(self, status=200, payload=None, content=None, text=None):
        self.status_code = status
        self.headers = {}
        if content is not None:
            self.content = content
        else:
            self.content = json.dumps(payload).encode('utf-8')
        self.text = text if text is not None else self.content.decode('utf-8', 'replace')


class FakeRequester:
    def __init__(self, payload=None, payload_for=None):
        self.payload = payload
        self.payload_for = payload_for or (lambda source, params: payload)
        self.calls = []

    def get(self, source, url, params=None, timeout=None, headers=None):
        params = params or {}
        self.calls.append((source, url, dict(params)))
        payload = self.payload_for(source, params)
        if isinstance(payload, FakeResponse):
            return payload
        return FakeResponse(payload=payload)


class FetchConfigTests(unittest.TestCase):
    def test_existing_queries_are_kept_and_union_is_added(self):
        himalayas = set(fetch_config.rows_for('himalayas', 'q'))
        self.assertIn('software engineer', himalayas)
        self.assertIn('machine learning', himalayas)
        for term in (
            'full stack', 'typescript', 'react native', 'supabase',
            'integration engineer', 'technical support', 'it support',
            'sysadmin', 'devops', 'solutions engineer',
            'implementation engineer', 'automation engineer', 'instructor',
            'technical trainer', 'coding instructor',
        ):
            self.assertIn(term, himalayas, term)

        remotive = set(fetch_config.rows_for('remotive', 'category'))
        self.assertIn('software-development', remotive)
        self.assertIn('artificial-intelligence', remotive)
        self.assertIn('education', remotive)

        remoteok = set(fetch_config.rows_for('remoteok', 'tag'))
        self.assertIn('dev', remoteok)
        self.assertIn('ai', remoteok)
        self.assertIn('typescript', remoteok)
        self.assertIn('support', remoteok)
        self.assertIn('education', remoteok)

    def test_planned_requests_are_computed_and_below_the_cap(self):
        counts = fetch_config.planned_request_counts()
        self.assertEqual(counts['workingnomads'], 1)
        self.assertEqual(counts['remotive'], 6)
        self.assertEqual(counts['himalayas'], 19)
        self.assertEqual(counts['remoteok'], 9)
        self.assertEqual(counts['jobicy'], 15)
        self.assertEqual(fetch_config.planned_request_total(), 50)
        self.assertLessEqual(
            fetch_config.planned_request_total(),
            fetch_config.MAX_REQUESTS_PER_RUN,
        )
        for source, count in counts.items():
            self.assertLessEqual(
                count, fetch_config.MAX_REQUESTS_PER_SOURCE, source
            )

    def test_unsupported_parameters_are_recorded_with_reasons(self):
        skipped = {
            (source, parameter, value)
            for source, parameter, value, _reason in fetch_config.SKIPPED_FETCH_PARAMETERS
        }
        self.assertIn(('remoteok', 'tag', 'supabase'), skipped)
        self.assertIn(('remoteok', 'tag', 'sysadmin'), skipped)
        self.assertIn(('workingnomads', 'query', 'any'), skipped)

    def test_request_budget_stops_at_the_cap(self):
        budget = fetch_config.RequestBudget(max_total=2, max_per_source=2)
        self.assertTrue(budget.take('himalayas'))
        self.assertTrue(budget.take('remoteok'))
        self.assertFalse(budget.take('jobicy'))
        self.assertEqual(budget.total, 2)
        self.assertEqual(budget.skipped['jobicy'], 1)

    def test_polite_requester_sends_the_descriptive_user_agent_by_default(self):
        captured = {}

        def fake_get(url, headers=None, params=None, timeout=None):
            captured['url'] = url
            captured['headers'] = dict(headers or {})
            return FakeResponse(payload={})

        with patch.object(fetch_config.requests, 'get', side_effect=fake_get):
            fetch_config.PoliteRequester(delay=0).get(
                'remoteok', 'https://remoteok.com/api', params={'tag': 'dev'},
            )
        self.assertIn('J-Search/1.0', captured['headers']['User-Agent'])
        self.assertEqual(captured['url'], 'https://remoteok.com/api')


class RemoteOkEncodingTests(unittest.TestCase):
    def _payload(self):
        content = (FIXTURES / 'remoteok_encoding.json').read_bytes()
        return live._decode_json(FakeResponse(content=content))

    def test_saved_response_is_repaired_after_explicit_utf8_decode(self):
        payload = self._payload()
        self.assertIn('\u2122', payload[1]['description'])
        self.assertNotIn('\u00e2\u0084\u00a2', payload[1]['description'])

        jobs = live._remoteok_jobs(payload)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['title'], 'Software Engineer')
        self.assertIn('Immunix\u2122', jobs[0]['desc'])
        self.assertNotIn('\u00e2\u0084\u00a2', jobs[0]['desc'])

    def test_explicit_utf8_decode_ignores_a_wrong_response_encoding(self):
        response = FakeResponse(content='{"jobs":[{"title":"Café"}]}'.encode('utf-8'))
        response.encoding = 'iso-8859-1'
        self.assertEqual(live._decode_json(response)['jobs'][0]['title'], 'Café')

    def test_repair_leaves_clean_text_alone(self):
        self.assertEqual(live.repair_mojibake('Café — already clean'), 'Café — already clean')


class GlobalFetcherFixtureTests(unittest.TestCase):
    def test_himalayas_uses_every_configured_query(self):
        requester = FakeRequester(payload={'jobs': []})
        live._fetch_himalayas(requester)
        queries = {
            params['q'] for _source, _url, params in requester.calls
            if params.get('q')
        }
        self.assertEqual(queries, set(fetch_config.rows_for('himalayas', 'q')))

    def test_himalayas_fixture_maps_a_job(self):
        fixture = json.loads((FIXTURES / 'himalayas_search.json').read_text(encoding='utf-8'))

        def payload_for(_source, params):
            return fixture if params.get('q') == 'typescript' else {'jobs': []}

        jobs = live._fetch_himalayas(FakeRequester(payload_for=payload_for))
        titles = {job['title'] for job in jobs}
        self.assertIn('Software Engineer (Electron.js)', titles)
        self.assertTrue(all(job['url'].startswith('https://himalayas.app/') for job in jobs))

    def test_remotive_fixture_keeps_open_regions_only(self):
        fixture = json.loads((FIXTURES / 'remotive_jobs.json').read_text(encoding='utf-8'))
        requester = FakeRequester(payload=fixture)
        jobs = live._fetch_remotive(requester)
        self.assertEqual([job['title'] for job in jobs], ['Tier III Service Desk Engineer'])
        self.assertEqual(len(requester.calls), 6)

    def test_jobicy_fixture_and_documented_tag_requests(self):
        fixture = json.loads((FIXTURES / 'jobicy_jobs.json').read_text(encoding='utf-8'))
        requester = FakeRequester(payload=fixture)
        jobs = live._fetch_jobicy(requester)
        self.assertEqual(
            {job['title'] for job in jobs},
            {'Senior Engineer', 'Software Engineer - Console'},
        )
        self.assertEqual(len(requester.calls), 15)
        self.assertTrue(any(params.get('tag') == 'typescript' for _s, _u, params in requester.calls))

    def test_remoteok_fixture_is_used_for_every_tag(self):
        payload = json.loads((FIXTURES / 'remoteok_encoding.json').read_text(encoding='utf-8'))
        requester = FakeRequester(payload=payload)
        jobs = live._fetch_remoteok(requester)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(len(requester.calls), 9)
        self.assertIn('\u2122', jobs[0]['desc'])

    def test_one_source_failure_does_not_fail_the_run(self):
        with patch.object(live, '_fetch_workingnomads', side_effect=RuntimeError('down')), \
                patch.object(live, '_fetch_remotive', return_value=[]), \
                patch.object(live, '_fetch_jobicy', return_value=[]), \
                patch.object(live, '_fetch_himalayas', return_value=[]), \
                patch.object(live, '_fetch_remoteok', return_value=[{
                    'title': 'Engineer', 'url': 'https://example.com/job',
                }]):
            jobs = live.get_live_remote_jobs()
        self.assertEqual([job['title'] for job in jobs], ['Engineer'])


class MyJobMagTests(unittest.TestCase):
    def test_static_listing_fixture_is_parsed(self):
        text = (FIXTURES / 'myjobmag_listing.html').read_text(encoding='utf-8')
        response = FakeResponse(text=text)
        with patch.object(local.requests, 'get', return_value=response):
            jobs = local._scrape_myjobmag()
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0]['company'], 'Teleperformance')
        self.assertIn('Operations Customer Expert', jobs[0]['title'])
        self.assertTrue(jobs[0]['url'].startswith('https://www.myjobmag.co.ke/job/'))
        self.assertFalse(jobs[0].get('teaser'))


class JobsInKenyaDetailTests(unittest.TestCase):
    @staticmethod
    def job(title='Business Development & Partnerships Executive',
            url='https://www.jobsinkenya.co.ke/job/business-development-partnerships-executive/'):
        return {
            'title': title,
            'company': 'JobsInKenya',
            'location': 'Local (Kenya / East Africa)',
            'url': url,
            'desc': title,
            'teaser': True,
        }

    def test_detail_fixture_is_extracted_and_capped(self):
        html = (FIXTURES / 'jobsinkenya_detail.html').read_text(encoding='utf-8')
        description = local.extract_jobsinkenya_description(html)
        self.assertIn('Business Development & Partnerships Executive', description)
        self.assertGreater(len(description), 1000)
        self.assertLessEqual(len(description), local.LOCAL_DESCRIPTION_LIMIT)

    def test_successful_detail_fetch_replaces_the_teaser(self):
        html = (FIXTURES / 'jobsinkenya_detail.html').read_text(encoding='utf-8')
        cache = {}
        results = []
        jobs = [self.job()]
        local.enrich_jobsinkenya_descriptions(
            jobs,
            cache=cache,
            stored={},
            fetch=lambda _url: local.extract_jobsinkenya_description(html),
            on_result=lambda url, desc, status: results.append((url, status)),
            delay=0,
        )
        self.assertFalse(jobs[0]['teaser'])
        self.assertIn('Business Development', jobs[0]['desc'])
        self.assertEqual(cache[self.job()['url']]['status'], 'ok')
        self.assertEqual(results, [(self.job()['url'], 'ok')])

    def test_failed_detail_fetch_leaves_a_teaser_and_is_not_retried(self):
        calls = []

        def fail(url):
            calls.append(url)
            raise RuntimeError('temporary failure')

        cache = {}
        jobs = [self.job()]
        local.enrich_jobsinkenya_descriptions(
            jobs, cache=cache, stored={}, fetch=fail, delay=0,
        )
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['desc'], jobs[0]['title'])
        self.assertTrue(jobs[0]['teaser'])
        self.assertEqual(cache[self.job()['url']]['status'], 'failed')

        local.enrich_jobsinkenya_descriptions(
            jobs, cache=cache, stored={}, fetch=fail, delay=0,
        )
        self.assertEqual(len(calls), 1)
        self.assertTrue(jobs[0]['teaser'])

    def test_stored_description_prevents_refetching(self):
        calls = []
        jobs = [self.job()]
        jobs[0]['desc'] = 'A stored full description from an earlier run.'
        local.enrich_jobsinkenya_descriptions(
            jobs,
            cache={},
            stored={self.job()['url']: 'A stored full description from an earlier run.'},
            fetch=lambda url: calls.append(url) or 'new text',
            delay=0,
        )
        self.assertEqual(calls, [])
        self.assertFalse(jobs[0]['teaser'])

    def test_brightermonday_is_never_detail_fetched(self):
        self.assertFalse(local.BRIGHTERMONDAY_DETAIL_ALLOWED)
        self.assertTrue(local.JOBSINKENYA_DETAIL_ALLOWED)
        calls = []
        jobs = [{
            'title': 'Software Developer',
            'company': 'BrighterMonday',
            'location': 'Local (Kenya / East Africa)',
            'url': 'https://www.brightermonday.co.ke/listings/software-developer',
            'desc': 'Software Developer',
            'teaser': True,
        }]
        local.enrich_jobsinkenya_descriptions(
            jobs, cache={}, stored={}, fetch=lambda url: calls.append(url),
            delay=0,
        )
        self.assertEqual(calls, [])
        self.assertTrue(jobs[0]['teaser'])

    def test_detail_limit_is_configurable(self):
        with patch.dict(local.os.environ, {'JSEARCH_DETAIL_FETCH_LIMIT': '7'}):
            self.assertEqual(local.detail_fetch_limit(), 7)
        with patch.dict(local.os.environ, {'JSEARCH_DETAIL_FETCH_LIMIT': 'bad'}):
            self.assertEqual(local.detail_fetch_limit(), local.DETAIL_FETCH_LIMIT)

    def test_detail_fetch_cap_is_honoured(self):
        calls = []

        def fetch(url):
            calls.append(url)
            return 'Full description for ' + url

        jobs = [self.job(title='Role one ' + str(index), url='https://example.com/job/' + str(index))
                for index in range(3)]
        local.enrich_jobsinkenya_descriptions(
            jobs, cache={}, stored={}, fetch=fetch, limit=2, delay=0,
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(sum(1 for job in jobs if job.get('teaser')), 1)

    def test_failed_detail_row_is_stored_as_a_teaser(self):
        import run

        with tempfile.TemporaryDirectory() as tmp:
            old_path = db.DB_PATH
            db.DB_PATH = Path(tmp) / 'detail.db'
            try:
                job = self.job()
                with patch.object(run.db, 'get_discovery_queries', return_value=[]), \
                        patch.object(run.db, 'get_local_sites', return_value=[]), \
                        patch.object(run, 'get_local_board_jobs', return_value=[job]), \
                        patch.object(run, 'get_myjobmag_jobs', return_value=[]), \
                        patch.object(local, 'fetch_jobsinkenya_detail',
                                     side_effect=RuntimeError('temporary failure')):
                    jobs = run._fetch_local_jobs()
                self.assertEqual(len(jobs), 1)
                self.assertTrue(jobs[0]['teaser'])
                db.save_jobs(jobs, 'local')
                stored = db.get_jobs('local')
                self.assertEqual(len(stored), 1)
                self.assertTrue(stored[0]['teaser'])
                self.assertEqual(stored[0]['desc'], stored[0]['title'])
            finally:
                db.DB_PATH = old_path


class LocalDescriptionAndSeedTests(unittest.TestCase):
    def test_database_marks_title_only_rows_as_teasers(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_path = db.DB_PATH
            db.DB_PATH = Path(tmp) / 'teaser.db'
            try:
                db.save_jobs([{
                    'title': 'Systems Developer',
                    'company': 'Board',
                    'location': 'Local',
                    'url': 'https://example.com/title-only',
                    'desc': 'Systems Developer',
                }], 'local')
                db.save_jobs([{
                    'title': 'Systems Developer',
                    'company': 'Board',
                    'location': 'Local',
                    'url': 'https://example.com/full',
                    'desc': 'Build and maintain internal systems.',
                }], 'local')
                rows = {row['url']: row for row in db.get_jobs('local')}
                self.assertTrue(rows['https://example.com/title-only']['teaser'])
                self.assertFalse(rows['https://example.com/full']['teaser'])

                # Older rows saved before teaser normalisation still read as
                # teasers without rewriting the jobs table.
                conn = sqlite3.connect(db.DB_PATH)
                conn.execute(
                    "UPDATE jobs SET teaser=0 WHERE url=?",
                    ('https://example.com/title-only',),
                )
                conn.commit()
                conn.close()
                rows = {row['url']: row for row in db.get_jobs('local')}
                self.assertTrue(rows['https://example.com/title-only']['teaser'])
            finally:
                db.DB_PATH = old_path

    def test_detail_cache_upgrades_failed_url_and_preserves_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_path = db.DB_PATH
            db.DB_PATH = Path(tmp) / 'cache.db'
            try:
                db.save_local_detail_entries([
                    {'url': 'https://example.com/one', 'description': '', 'status': 'failed'},
                ])
                self.assertEqual(db.save_local_detail_entries([
                    {'url': 'https://example.com/one', 'description': 'new', 'status': 'ok'},
                ]), 1)
                cache = db.get_local_detail_cache()
                self.assertEqual(cache['https://example.com/one']['status'], 'ok')
                self.assertEqual(cache['https://example.com/one']['description'], 'new')

                self.assertEqual(db.save_local_detail_entries([
                    {'url': 'https://example.com/one', 'description': '', 'status': 'failed'},
                ]), 0)
                cache = db.get_local_detail_cache()
                self.assertEqual(cache['https://example.com/one']['status'], 'ok')
                self.assertEqual(cache['https://example.com/one']['description'], 'new')
            finally:
                db.DB_PATH = old_path

    def test_discovery_seed_is_additive_and_idempotent(self):
        import run

        with tempfile.TemporaryDirectory() as tmp:
            old_path = db.DB_PATH
            db.DB_PATH = Path(tmp) / 'seed.db'
            try:
                self.assertEqual(db.get_discovery_queries(), [])
                first = db.seed_discovery_queries()
                self.assertEqual(first['existing'], [])
                self.assertEqual(len(first['added']), 20)
                self.assertEqual(len(db.get_discovery_queries()), 20)

                db.save_discovery_queries(['Accounting jobs Nairobi'])
                second = db.seed_discovery_queries()
                self.assertEqual(second['existing'], ['Accounting jobs Nairobi'])
                self.assertEqual(len(second['added']), 20)
                self.assertEqual(db.get_discovery_queries()[0], 'Accounting jobs Nairobi')
                self.assertEqual(len(db.get_discovery_queries()), 21)

                third = db.seed_discovery_queries()
                self.assertEqual(third['added'], [])
                self.assertEqual(len(db.get_discovery_queries()), 21)

                watchlist = db.get_local_sites()
                self.assertEqual(len(watchlist), 1)
                self.assertEqual(
                    watchlist[0]['url'],
                    'https://www.co-opbank.co.ke/career_tax/co-op-bank/',
                )
            finally:
                db.DB_PATH = old_path

    def test_career_page_description_caps_are_raised(self):
        long_text = ('word ' * 1500).strip()
        soup = BeautifulSoup(
            '<html><head><title>Systems Engineer</title></head><body>'
            '<main><p>' + long_text + '</p></main></body></html>',
            'html.parser',
        )
        self.assertEqual(len(sites._main_text(soup)), local.LOCAL_DESCRIPTION_LIMIT)

        description = 'x' * 4000
        page = (
            '<html><head><title>Systems Engineer</title>'
            '<meta name="description" content="' + description + '"></head>'
            '<body><main><h1>Systems Engineer</h1></main></body></html>'
        )
        job = sites._job_from_page(
            'https://example.com/jobs/systems-engineer',
            BeautifulSoup(page, 'html.parser'),
        )
        self.assertEqual(len(job['desc']), 4000)


if __name__ == '__main__':
    unittest.main()
