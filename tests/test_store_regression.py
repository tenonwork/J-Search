"""Regression coverage for the Stage 2 batch-store failure.

The live Global run merged Hacker News stats, which are a flat
``{source, fetched, error}`` dict, into the per-source ``fetch_stats`` map.
``_build_batch_stats`` then called ``.get`` on the string ``'hackernews'`` and
raised ``AttributeError: 'str' object has no attribute 'get'`` after the fetch
had already completed. These tests pass one normalised job from every source
shape through the freshness filter and the real ``_store_batch`` path.
"""

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

from app import db, freshness
from fetchers import fetch_ats_jobs as ats
from fetchers import fetch_hn_jobs as hn
from fetchers import fetch_live_jobs as live
from fetchers import fetch_rss_jobs as rss
import run


NOW = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)

WWR_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>We Work Remotely</title>
    <item>
      <title>Acme: Backend Engineer</title>
      <region>Anywhere in the World</region>
      <country></country>
      <state></state>
      <link>https://example.com/wwr/1</link>
      <description>Build reliable systems.</description>
      <pubDate>Tue, 10 Nov 2026 10:00:00 +0000</pubDate>
      <expires_at>2026-12-01T00:00:00Z</expires_at>
    </item>
  </channel>
</rss>
"""

HN_COMMENT = (
    'Acme | Senior Backend Engineer | Remote (Worldwide) | Full Time'
    '<p>We are hiring a backend engineer to build reliable systems.</p>'
    '<p>Apply: <a href="https://jobs.ashbyhq.com/acme/123">'
    'https://jobs.ashbyhq.com/acme/123</a></p>'
)


class _WnResponse:
    status_code = 200

    def __init__(self, payload):
        self.content = json.dumps(payload).encode('utf-8')


class _WnRequester:
    def get(self, _source, _url):
        return _WnResponse([{
            'title': 'Platform Engineer',
            'company_name': 'Acme',
            'location': 'Worldwide',
            'url': 'https://workingnomads.com/jobs/1',
            'description': 'Build platforms.',
            'pub_date': '2026-11-10T10:00:00Z',
        }])


class _FeedResponse:
    status_code = 200
    content = WWR_XML


def _source_jobs():
    """One real fetcher output for every source type in the Global run."""
    remoteok = live._remoteok_jobs([{
        'position': 'Backend Engineer',
        'company': 'Acme',
        'location': 'Worldwide',
        'url': 'https://remoteok.com/remote-jobs/1',
        'description': '<p>Build APIs.</p>',
        'tags': ['python'],
        'date': '2026-11-10T10:00:00+00:00',
        'epoch': 1794304800,
    }])[0]

    jobicy = live._jobicy_job({
        'jobTitle': 'Data Engineer',
        'companyName': 'Acme',
        'jobGeo': 'Worldwide',
        'url': 'https://jobicy.com/jobs/1',
        'jobDescription': '<p>Build pipelines.</p>',
        'pubDate': '2026-11-10T04:22:03+00:00',
    })

    himalayas = live._himalayas_job({
        'title': 'Security Engineer',
        'companyName': 'Acme',
        'applicationLink': 'https://himalayas.app/companies/acme/jobs/1',
        'description': '<p>Build defences.</p>',
        'locationRestrictions': [],
        'pubDate': 1794111616,
        'expiryDate': 1796695842,
    })

    workingnomads = live._fetch_workingnomads(requester=_WnRequester())[0]

    with mock.patch.object(rss.requests, 'get', return_value=_FeedResponse()):
        wwr = rss._fetch_feed(
            'WeWorkRemotely',
            'https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss',
        )[0]

    ashby = ats._ashby_jobs({
        'jobs': [{
            'title': 'Ashby Engineer',
            'location': 'Remote',
            'jobUrl': 'https://jobs.ashbyhq.com/acme/1',
            'descriptionHtml': '<p>Build things.</p>',
            'publishedAt': '2026-11-01T00:00:00Z',
            'expiresAt': '2026-12-01T00:00:00Z',
            'isListed': True,
        }],
    }, 'Acme', 'ats:acme')[0]

    greenhouse = ats._greenhouse_jobs({
        'jobs': [{
            'title': 'Greenhouse Engineer',
            'location': {'name': 'Remote'},
            'absolute_url': 'https://boards.greenhouse.io/acme/jobs/1',
            'content': '<p>Build things.</p>',
            'first_published': '2026-11-01T00:00:00Z',
            'application_deadline': '2026-12-01T00:00:00Z',
        }],
    }, 'Acme', 'ats:acme')[0]

    lever = ats._lever_jobs({
        'postings': [{
            'text': 'Lever Engineer',
            'categories': {'location': 'Remote'},
            'hostedUrl': 'https://jobs.lever.co/acme/1',
            'descriptionPlain': 'Build things.',
            'createdAt': 1793520000000,
        }],
    }, 'Acme', 'ats:acme')[0]

    hackernews = hn.parse_comment({
        'objectID': '1001',
        'comment_text': HN_COMMENT,
        'created_at': '2026-11-03T10:00:00Z',
    }, '999')

    return [remoteok, jobicy, himalayas, workingnomads, wwr,
            ashby, greenhouse, lever, hackernews]


def _pipeline_fetch_stats():
    """The exact merge shape used by ``run_pipeline_global``."""
    live_stats = {
        origin: {'source': origin, 'fetched': 1, 'error': ''}
        for origin in ('remoteok', 'jobicy', 'himalayas', 'workingnomads')
    }
    rss_stats = {
        'weworkremotely': {
            'source': 'weworkremotely', 'fetched': 1, 'error': '',
        },
    }
    ats_stats = {
        'ats:acme': {'source': 'ats:acme', 'fetched': 3, 'error': ''},
    }
    hn_stats = {'hn': {'source': 'hn', 'fetched': 210, 'error': ''}}
    return {**live_stats, **rss_stats, **ats_stats, **hn_stats}


class StoreBatchAllSourceShapesTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tempdir.name) / 'store.db'
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tempdir.cleanup()

    def test_freshness_filter_keeps_every_source_shape(self):
        jobs = freshness.filter_fresh_jobs(
            _source_jobs(), now=NOW, age_cap=False,
        )
        self.assertEqual(len(jobs), 9)
        self.assertEqual(
            {job['origin'] for job in jobs},
            {'remoteok', 'jobicy', 'himalayas', 'workingnomads',
             'weworkremotely', 'ats:acme', 'hn'},
        )
        for job in jobs:
            with self.subTest(origin=job['origin']):
                self.assertTrue(job['posted_at'])

    def test_all_source_shapes_store_with_hn_fetch_stats(self):
        jobs = freshness.filter_fresh_jobs(
            _source_jobs(), now=NOW, age_cap=False,
        )

        stored = run._store_batch(
            jobs, 'global', fetch_stats=_pipeline_fetch_stats(),
        )

        self.assertEqual(len(stored), 9)
        batch_id = stored[0]['batch_id']
        self.assertTrue(batch_id)

        rows = db.get_jobs('global')
        self.assertEqual(len(rows), 9)
        by_origin = {}
        for row in rows:
            by_origin.setdefault(row['origin'], []).append(row)
        self.assertEqual(
            set(by_origin),
            {'remoteok', 'jobicy', 'himalayas', 'workingnomads',
             'weworkremotely', 'ats:acme', 'hn'},
        )
        for origin, group in by_origin.items():
            with self.subTest(origin=origin):
                self.assertTrue(group[0]['posted_at'])
                self.assertTrue(group[0]['fetched_at'])

        table = {row['source']: row for row in db.get_batch_stats(batch_id)}
        self.assertIn('hn', table)
        self.assertEqual(table['hn']['fetched'], 210)
        self.assertEqual(table['ats:acme']['fetched'], 3)
        for origin in by_origin:
            self.assertIn(origin, table)

    def test_run_table_reports_per_source_dropped_counts(self):
        jobs = [
            {
                'title': 'Fresh', 'company': 'Acme', 'location': 'Remote',
                'url': 'https://example.com/fresh', 'desc': 'Build things.',
                'origin': 'jobicy',
                'posted_at': '2026-11-10T00:00:00+00:00',
            },
            {
                'title': 'Expired', 'company': 'Acme', 'location': 'Remote',
                'url': 'https://example.com/expired', 'desc': 'Build things.',
                'origin': 'jobicy',
                'expires_at': '2020-01-01T00:00:00+00:00',
            },
            {
                'title': 'Old', 'company': 'Acme', 'location': 'Remote',
                'url': 'https://example.com/old', 'desc': 'Build things.',
                'origin': 'jobicy',
                'posted_at': '2020-01-01T00:00:00+00:00',
            },
        ]
        stored = run._store_batch(
            jobs, 'global',
            fetch_stats={
                'jobicy': {'source': 'jobicy', 'fetched': 3, 'error': ''},
            },
        )

        self.assertEqual(len(stored), 1)
        row = db.get_batch_stats(stored[0]['batch_id'])[0]
        self.assertEqual(row['fetched'], 3)
        self.assertEqual(row['dropped_expired'], 1)
        self.assertEqual(row['dropped_age'], 1)
        self.assertEqual(row['kept'], 1)

    def test_run_table_prints_when_save_jobs_fails(self):
        jobs = freshness.filter_fresh_jobs(
            _source_jobs(), now=NOW, age_cap=False,
        )
        buffer = StringIO()
        with mock.patch.object(
            run.db, 'save_jobs', side_effect=RuntimeError('disk full'),
        ), redirect_stdout(buffer):
            with self.assertRaises(RuntimeError):
                run._store_batch(
                    jobs, 'global', fetch_stats=_pipeline_fetch_stats(),
                )

        output = buffer.getvalue()
        self.assertIn('Run table', output)
        self.assertIn('drop-exp', output)
        self.assertIn('drop-age', output)
        self.assertIn('remoteok', output)

    def test_flat_hn_stats_degrade_safely_instead_of_aborting_the_store(self):
        jobs = freshness.filter_fresh_jobs(
            _source_jobs(), now=NOW, age_cap=False,
        )
        legacy_stats = {
            key: value for key, value in _pipeline_fetch_stats().items()
            if key != 'hn'
        }
        legacy_stats.update(
            {'source': 'hn', 'fetched': 210, 'error': ''}
        )

        buffer = StringIO()
        with redirect_stdout(buffer):
            stored = run._store_batch(
                jobs, 'global', fetch_stats=legacy_stats,
            )

        self.assertEqual(len(stored), 9)
        self.assertEqual(len(db.get_jobs('global')), 9)
        self.assertIn('Ignoring malformed fetch stats', buffer.getvalue())
        table = {
            row['source']: row
            for row in db.get_batch_stats(stored[0]['batch_id'])
        }
        self.assertEqual(table['hn']['fetched'], 0)
        self.assertEqual(table['hn']['kept'], 1)


if __name__ == '__main__':
    unittest.main()
