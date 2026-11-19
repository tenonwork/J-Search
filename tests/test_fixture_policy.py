"""Publishability checks for committed test fixtures.

Fixtures must stay small, synthetic, and free of contact details. They may
keep attribution fields such as a company, title, and the original URL, but
they must not contain a full third-party posting or a copied contact address.
"""

import json
import re
import unittest
from html import unescape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests' / 'fixtures'
VISIBILITY = FIXTURES / 'visibility'

DESCRIPTION_CAP = 500
HTML_TEXT_CAP = 500
EMAIL_RE = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
PHONE_RE = re.compile(r'(?<!\d)(?:\+?\d[\d ().-]{7,}\d)(?!\d)')
TAG_RE = re.compile(r'<[^>]+>')
SCRIPT_RE = re.compile(r'<(script|style)[^>]*>.*?</\1>', re.I | re.S)

FULL_TEXT_MARKERS = (
    'About us: Talent has no borders',
    'Join Tether and Shape the Future',
    'Supabase is the Postgres development platform',
    'Caylent is an AI-first cloud services company',
    "At Linear, we're building the product development system",
    'TP is a trusted partner to many of the world',
)


def _load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def _visible_text(html):
    html = SCRIPT_RE.sub(' ', html)
    return re.sub(r'\s+', ' ', unescape(TAG_RE.sub(' ', html))).strip()


def _has_phone(text):
    for match in PHONE_RE.finditer(text):
        if sum(character.isdigit() for character in match.group(0)) >= 8:
            return True
    return False


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)


class FixturePolicyTests(unittest.TestCase):
    def assert_publishable_text(self, text, label, cap=DESCRIPTION_CAP):
        self.assertLessEqual(len(text), cap, f'{label} is over the cap')
        self.assertIsNone(EMAIL_RE.search(text), f'{label} contains an email')
        self.assertFalse(_has_phone(text), f'{label} contains a phone number')

    def test_visibility_jobs_have_synthetic_capped_descriptions(self):
        jobs = _load(VISIBILITY / 'jobs.json')
        self.assertEqual(len(jobs), 21)
        for job in jobs:
            self.assert_publishable_text(
                job.get('desc') or '', f"visibility job {job['id']}"
            )

    def test_himalayas_fixture_is_minimal(self):
        data = _load(FIXTURES / 'himalayas_search.json')
        for index, job in enumerate(data.get('jobs') or []):
            self.assert_publishable_text(
                job.get('description') or '', f'himalayas description {index}'
            )
            self.assert_publishable_text(
                job.get('excerpt') or '', f'himalayas excerpt {index}'
            )

    def test_jobicy_fixture_is_minimal(self):
        data = _load(FIXTURES / 'jobicy_jobs.json')
        for index, job in enumerate(data.get('jobs') or []):
            self.assert_publishable_text(
                job.get('jobDescription') or '', f'jobicy description {index}'
            )
            self.assert_publishable_text(
                job.get('jobExcerpt') or '', f'jobicy excerpt {index}'
            )

    def test_remotive_fixture_is_synthetic(self):
        data = _load(FIXTURES / 'remotive_jobs.json')
        for index, job in enumerate(data.get('jobs') or []):
            self.assert_publishable_text(
                job.get('description') or '', f'remotive description {index}'
            )

    def test_remoteok_fixture_is_minimal(self):
        rows = _load(FIXTURES / 'remoteok_encoding.json')
        for index, row in enumerate(rows):
            if 'legal' in row:
                self.assert_publishable_text(
                    row.get('legal') or '', f'remoteok legal {index}'
                )
            if 'description' in row:
                self.assert_publishable_text(
                    row.get('description') or '', f'remoteok description {index}'
                )

    def test_html_parser_fixtures_are_synthetic_and_contact_free(self):
        for name in ('jobsinkenya_detail.html', 'myjobmag_listing.html'):
            path = FIXTURES / name
            text = _visible_text(path.read_text(encoding='utf-8'))
            self.assertLessEqual(len(text), HTML_TEXT_CAP, name)
            self.assertIsNone(EMAIL_RE.search(text), name)
            self.assertFalse(_has_phone(text), name)
            lowered = text.lower()
            self.assertNotIn('fanisi.net', lowered, name)
            self.assertNotIn('@', text, name)

    def test_known_full_description_boilerplate_is_absent(self):
        corpus = []
        for path in (
            VISIBILITY / 'jobs.json',
            FIXTURES / 'himalayas_search.json',
            FIXTURES / 'jobicy_jobs.json',
            FIXTURES / 'remotive_jobs.json',
            FIXTURES / 'remoteok_encoding.json',
            FIXTURES / 'jobsinkenya_detail.html',
            FIXTURES / 'myjobmag_listing.html',
        ):
            corpus.append(path.read_text(encoding='utf-8'))
        combined = '\n'.join(corpus)
        for marker in FULL_TEXT_MARKERS:
            self.assertNotIn(marker, combined, marker)

    def test_keywords_and_profiles_have_no_cv_text(self):
        for path in (
            VISIBILITY / 'keywords.json',
            VISIBILITY / 'tier-profiles.v2.regression.json',
            FIXTURES / 'tier-profiles.v1.fixture.json',
            FIXTURES / 'tier-profiles.v2.fixture.json',
            FIXTURES / 'tier-profiles.v2.overlap.fixture.json',
        ):
            data = _load(path)
            for value in _strings(data):
                self.assertIsNone(EMAIL_RE.search(value), f'{path}: {value[:40]}')
                self.assertNotIn('\n', value, f'{path}: multiline string')
                self.assertLessEqual(len(value), 500, f'{path}: long string')


if __name__ == '__main__':
    unittest.main()
