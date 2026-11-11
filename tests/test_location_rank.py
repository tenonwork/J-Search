import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import job_dashboard, location_rank


class DetectionTests(unittest.TestCase):
    def test_open_tokens_win_over_place_names(self):
        for location in (
            'Remote (Worldwide)',
            'Remote (Anywhere)',
            'Remote (Work from anywhere)',
            'Remote (Global)',
            'Remote (EMEA)',
            'Remote (Africa)',
            'Remote (Nairobi, Kenya)',
            'Remote (EMEA, Germany)',
            'Local (Kenya / East Africa)',
        ):
            with self.subTest(location=location):
                self.assertFalse(location_rank.is_region_restricted(location))

    def test_country_and_region_locations_are_flagged(self):
        for location in (
            'Remote (USA)',
            'Remote (Canada,  USA)',
            'Remote (UK)',
            'Remote (Germany)',
            'Remote (Poland)',
            'Remote (Bengaluru, Bengaluru, Karnataka, India)',
            'Remote (São Paulo, Brazil)',
            'Remote (Warszawa, Woj. Mazowieckie, Polska)',
            'Remote (Ciudad de México, México)',
            'Remote (Europe)',
            'Remote (LATAM,  Canada,  USA)',
            'Remote (APAC)',
            'Remote (Ontario)',
            'Remote (U.S. Only)',
        ):
            with self.subTest(location=location):
                self.assertTrue(location_rank.is_region_restricted(location))

    def test_city_only_and_timezone_locations_are_not_guessed_at(self):
        for location in (
            '',
            None,
            'Remote',
            'Remote (Remote)',
            'Remote (Remote, )',
            'Remote (Time zone: CET (+/- 3 hours))',
            'Remote (CET (+/- 3 hours))',
            'Remote (Chiasson Office, )',
            'Remote (Greater Montreal Metropolitan Area)',
        ):
            with self.subTest(location=location):
                self.assertFalse(location_rank.is_region_restricted(location))

    def test_hyphenated_worldwide_normalizes_before_matching(self):
        self.assertFalse(location_rank.is_region_restricted('Remote (World-wide)'))

    def test_penalty_changes_rank_only(self):
        restricted_rank, restricted = location_rank.rank_score(30, 'Remote (USA)')
        open_rank, open_flag = location_rank.rank_score(30, 'Remote (Worldwide)')

        self.assertEqual(restricted_rank, 10)
        self.assertTrue(restricted)
        self.assertEqual(open_rank, 30)
        self.assertFalse(open_flag)

    def test_rank_can_go_negative_without_affecting_visibility(self):
        rank, restricted = location_rank.rank_score(5, 'Remote (Canada)')
        self.assertEqual(rank, -15)
        self.assertTrue(restricted)

    def test_custom_penalty_and_open_tokens(self):
        config = location_rank.RankConfig(
            penalty=35, open_tokens=('Europe', 'Anywhere'),
        )
        self.assertEqual(
            location_rank.rank_score(40, 'Remote (Canada)', config)[0], 5,
        )
        self.assertFalse(
            location_rank.is_region_restricted('Remote (Europe)', config),
        )
        self.assertTrue(
            location_rank.is_region_restricted('Remote (Canada)', config),
        )

    def test_environment_overrides(self):
        config = location_rank.config_from_env({
            location_rank.PENALTY_ENV: '35',
            location_rank.OPEN_TOKENS_ENV: 'Worldwide, Kenya',
        })
        self.assertEqual(config.penalty, 35)
        self.assertEqual(config.open_tokens, ('worldwide', 'kenya'))

    def test_invalid_environment_penalty_falls_back(self):
        config = location_rank.config_from_env({
            location_rank.PENALTY_ENV: 'not-a-number',
        })
        self.assertEqual(config.penalty, location_rank.DEFAULT_PENALTY)
        self.assertEqual(config.open_tokens, location_rank.DEFAULT_OPEN_TOKENS)


class DashboardPayloadTests(unittest.TestCase):
    def _payload(self, jobs):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'dashboard.html'
            with mock.patch.object(job_dashboard, 'DASHBOARD_PATH', target):
                job_dashboard.build_dashboard(
                    remote_jobs=jobs,
                    local_leads=[],
                    config=job_dashboard.get_scoring_config('balanced'),
                )
            html = target.read_text(encoding='utf-8')
        raw = html.split('window.__JSEARCH_BOOTSTRAP__ = ', 1)[1].split(
            ';</script>', 1
        )[0]
        return json.loads(raw)

    def test_payload_keeps_match_score_and_adds_rank_fields(self):
        job = {
            'title': 'Platform Engineer',
            'company': 'Example Co',
            'location': 'Remote (USA)',
            'url': 'https://example.com/jobs/ranked',
            'desc': '',
        }
        data = self._payload([job])
        row = data['jobs'][0]

        self.assertEqual(row['score'], 0)
        self.assertEqual(row['rankScore'], -20)
        self.assertTrue(row['regionRestricted'])

    def test_open_location_keeps_the_same_rank(self):
        job = {
            'title': 'Platform Engineer',
            'company': 'Example Co',
            'location': 'Remote (Worldwide)',
            'url': 'https://example.com/jobs/open',
            'desc': '',
        }
        row = self._payload([job])['jobs'][0]

        self.assertEqual(row['score'], row['rankScore'])
        self.assertFalse(row['regionRestricted'])


if __name__ == '__main__':
    unittest.main()
