import unittest
from pathlib import Path
from unittest.mock import patch

from fetchers import fetch_config
from fetchers import fetch_live_jobs as live
from fetchers import fetch_rss_jobs as rss


ROOT = Path(__file__).resolve().parents[1]
RETAINED = {'workingnomads', 'jobicy', 'himalayas', 'remoteok', 'weworkremotely', 'hn'}
RETIRED_NAMES = {
    'remotive': 'Remotive',
    'jobspresso': 'Jobspresso',
    'jobserve': 'JobServe',
    'eu-remote': 'EU Remote',
}


class SourceRetentionTests(unittest.TestCase):
    def test_retired_sources_are_not_configured_anywhere(self):
        retired = set(fetch_config.RETIRED_SOURCES)
        self.assertEqual(retired, set(RETIRED_NAMES))
        self.assertFalse(retired & set(fetch_config.SOURCE_URLS))
        self.assertFalse(retired & {
            source for source, _parameter, _value in fetch_config.FETCH_PARAMETERS
        })
        for name, url in rss.RSS_FEEDS:
            haystack = (name + ' ' + url).lower().replace('-', '')
            for source in retired:
                self.assertNotIn(source.replace('-', ''), haystack)

    def test_fetcher_modules_do_not_name_retired_sources(self):
        for relative in ('fetchers/fetch_live_jobs.py', 'fetchers/fetch_rss_jobs.py'):
            text = (ROOT / relative).read_text(encoding='utf-8').lower()
            for token in ('remotive', 'jobspresso', 'jobserve', 'eu-remote', 'euremote'):
                self.assertNotIn(token, text, relative)

    def test_only_retained_global_fetchers_are_submitted(self):
        called = []

        def stub(name):
            def fetch(_requester=None, _report=None):
                called.append(name)
                return []
            return fetch

        with patch.object(live, '_fetch_workingnomads', stub('WorkingNomads')), \
                patch.object(live, '_fetch_jobicy', stub('Jobicy')), \
                patch.object(live, '_fetch_himalayas', stub('Himalayas')), \
                patch.object(live, '_fetch_remoteok', stub('RemoteOK')):
            jobs = live.get_live_remote_jobs()

        self.assertEqual(jobs, [])
        self.assertEqual(
            set(called),
            {'WorkingNomads', 'Jobicy', 'Himalayas', 'RemoteOK'},
        )

    def test_only_the_retained_rss_feeds_are_requested(self):
        calls = []

        def fake_feed(name, url, report=None):
            calls.append((name, url))
            return []

        with patch.object(rss, '_fetch_feed', side_effect=fake_feed):
            jobs = rss.get_rss_remote_jobs()

        self.assertEqual(jobs, [])
        self.assertEqual({name for name, _url in calls}, {'WeWorkRemotely'})
        self.assertEqual(
            {url for _name, url in calls},
            {url for _name, url in rss.RSS_FEEDS},
        )
        self.assertEqual(len(calls), 4)


class AttributionTests(unittest.TestCase):
    def test_retained_sources_have_attribution_metadata(self):
        self.assertEqual(set(fetch_config.SOURCE_ATTRIBUTION), RETAINED)
        for source, meta in fetch_config.SOURCE_ATTRIBUTION.items():
            self.assertTrue(meta['name'].strip(), source)
            self.assertTrue(meta['url'].startswith('https://'), source)
            self.assertTrue(meta['credit'].strip(), source)

    def test_dashboard_footer_lists_every_credit_and_link(self):
        app = (ROOT / 'frontend/src/App.jsx').read_text(encoding='utf-8')
        for meta in fetch_config.SOURCE_ATTRIBUTION.values():
            self.assertIn(meta['name'], app)
            self.assertIn(meta['url'], app)

    def test_source_policy_document_names_retained_and_retired_sources(self):
        policy = (ROOT / 'docs/SOURCES.md').read_text(encoding='utf-8')
        for meta in fetch_config.SOURCE_ATTRIBUTION.values():
            self.assertIn(meta['name'], policy)
        for display_name in RETIRED_NAMES.values():
            self.assertIn(display_name, policy)
        self.assertIn('No apply-page fetching', policy)
        self.assertIn('application form', policy)

    def test_android_signing_and_build_output_are_gitignored(self):
        ignored = (ROOT / '.gitignore').read_text(encoding='utf-8').splitlines()
        for pattern in ('*.keystore', 'keystore.properties', '/android/app/build/'):
            self.assertIn(pattern, ignored)

    def test_planned_requests_match_the_retained_sources(self):
        counts = fetch_config.planned_request_counts()
        self.assertEqual(set(counts), RETAINED - {'weworkremotely', 'hn'})
        self.assertEqual(fetch_config.planned_request_total(), 44)


if __name__ == '__main__':
    unittest.main()
