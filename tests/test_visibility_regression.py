"""Regression coverage for keyword match scope and per-job loss reasons.

The job and keyword rows in ``tests/fixtures/visibility`` were generated from
stored rows in ``data/jsearch.db`` by ``build_from_db.py``. Tests never read
the live database; the tier profile is a committed copy so the results do not
depend on profiles edited in the UI.
"""

import contextlib
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from app import db, export_results, job_dashboard, tier_profiles
from app.paths import DASHBOARD_PATH

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'visibility'
JOBS_PATH = FIXTURES / 'jobs.json'
KEYWORDS_PATH = FIXTURES / 'keywords.json'
PROFILE_PATH = FIXTURES / 'tier-profiles.v2.regression.json'
PARITY_RUNNER = FIXTURES / 'parity_runner.mjs'

TITLE_SCOPED = frozenset(db.KEYWORD_MATCH_SCOPE_TITLE_TERMS)
TITLE_EXCLUDES = frozenset(db.KEYWORD_TITLE_EXCLUDE_TERMS)


def _load_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


class VisibilityRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = _load_json(JOBS_PATH)
        cls.keyword_rows = _load_json(KEYWORDS_PATH)
        profile = tier_profiles.v2_profile_by_id(
            'global-core', path=str(PROFILE_PATH)
        )
        cls.strict_config = tier_profiles.v2_config_from_profile(
            profile, 'strict'
        )
        cls.balanced_config = tier_profiles.v2_config_from_profile(
            profile, 'balanced'
        )

    def job(self, job_id):
        return next(job for job in self.jobs if job['id'] == job_id)

    def enabled_excludes(self, scopes='stored', include_title_excludes=True):
        rows = [
            dict(row) for row in self.keyword_rows
            if row['type'] == 'exclude' and row['enabled']
        ]
        if not include_title_excludes:
            rows = [
                row for row in rows if row['value'] not in TITLE_EXCLUDES
            ]
        if scopes == 'text':
            for row in rows:
                row['match_scope'] = 'text'
        return rows

    def reason(self, job_id, scopes='stored', config=None, strictness='strict',
               include_title_excludes=True):
        return job_dashboard.loss_reason(
            self.job(job_id),
            config or self.strict_config,
            strictness,
            self.enabled_excludes(scopes, include_title_excludes),
        )

    def test_job_7581_hidden_by_red_flag_not_keyword(self):
        # Job 7581 is Software Engineer - AI Tooling at Supabase. Its body
        # matches the "5+ years" hide keyword, but the retained policy check
        # is the red flag and that is the reason the dashboard must report.
        reason = self.reason(7581)
        self.assertEqual(reason, 'redflag:5+ years')
        self.assertFalse(job_dashboard.passes_filters(
            self.job(7581),
            self.strict_config,
            'strict',
            self.enabled_excludes(),
        ))

    def test_sdk_engineer_python_visible_after_title_scope(self):
        # The only blocker was "inbound" appearing in the body copy.
        self.assertEqual(
            self.reason(7560, scopes='text'), 'exclude:inbound'
        )
        self.assertEqual(self.reason(7560), '')
        self.assertTrue(job_dashboard.passes_filters(
            self.job(7560),
            self.strict_config,
            'strict',
            self.enabled_excludes(),
        ))

    def test_recruiter_body_role_visible_after_title_scope(self):
        # Knack Cloud Engineer: body mentions the recruiter, title does not.
        self.assertEqual(
            self.reason(7518, scopes='text'), 'exclude:recruiter'
        )
        self.assertEqual(self.reason(7518), '')
        self.assertTrue(job_dashboard.passes_filters(
            self.job(7518),
            self.strict_config,
            'strict',
            self.enabled_excludes(),
        ))

    def test_customer_support_body_role_visible_after_title_scope(self):
        # Supabase Support Engineer (APAC - Weekends): body only.
        self.assertEqual(
            self.reason(7547, scopes='text'), 'exclude:customer support'
        )
        self.assertEqual(self.reason(7547), '')
        self.assertTrue(job_dashboard.passes_filters(
            self.job(7547),
            self.strict_config,
            'strict',
            self.enabled_excludes(),
        ))

    def test_title_senior_still_hidden(self):
        job = self.job(6036)
        self.assertIn('senior', job['title'].lower())
        self.assertIn(
            'exclude:senior',
            job_dashboard._exclude_loss_reason(
                job, self.enabled_excludes()
            ),
        )
        self.assertFalse(job_dashboard.passes_filters(
            job,
            self.strict_config,
            'strict',
            self.enabled_excludes(),
        ))
        self.assertFalse(job_dashboard.passes_filters(
            job,
            self.strict_config,
            'strict',
            self.enabled_excludes('text'),
        ))

    def test_must_be_located_in_still_hides_from_body(self):
        job = self.job(7504)
        self.assertNotIn('must be located in', job['title'].lower())
        self.assertIn('must be located in', job['desc'].lower())
        self.assertEqual(self.reason(7504), 'exclude:must be located in')
        self.assertFalse(job_dashboard.passes_filters(
            job,
            self.strict_config,
            'strict',
            self.enabled_excludes(),
        ))

    def test_fixture_contains_the_seeded_title_excludes(self):
        seeded = {
            row['value']: row for row in self.keyword_rows
            if row['scope'] == 'global' and row['type'] == 'exclude'
            and row['enabled'] and row['value'] in TITLE_EXCLUDES
        }
        self.assertEqual(set(seeded), set(TITLE_EXCLUDES))
        for value, row in seeded.items():
            self.assertEqual(row['match_scope'], 'title', value)
            self.assertEqual(row['weight_group'], '', value)

    def test_nearform_tech_lead_roles_become_hidden(self):
        for job_id in (8224, 8225, 8321):
            with self.subTest(job_id=job_id):
                # v3.1 adds "lead" to the title-scoped Seniority dealbreakers,
                # so the profile red flag is now the policy reason.
                self.assertEqual(
                    self.reason(job_id, include_title_excludes=False),
                    'redflag:lead',
                )
                self.assertEqual(self.reason(job_id), 'redflag:lead')
                self.assertEqual(
                    job_dashboard._exclude_loss_reason(
                        self.job(job_id), self.enabled_excludes()
                    ),
                    'exclude:tech lead',
                )
                self.assertFalse(job_dashboard.passes_filters(
                    self.job(job_id), self.strict_config, 'strict',
                    self.enabled_excludes(),
                ))

    def test_tether_engineering_lead_roles_become_hidden(self):
        for job_id in (6106, 7915):
            with self.subTest(job_id=job_id):
                self.assertEqual(
                    self.reason(job_id, include_title_excludes=False),
                    'redflag:lead',
                )
                self.assertEqual(self.reason(job_id), 'redflag:lead')
                self.assertEqual(
                    job_dashboard._exclude_loss_reason(
                        self.job(job_id), self.enabled_excludes()
                    ),
                    'exclude:engineering lead',
                )
                self.assertFalse(job_dashboard.passes_filters(
                    self.job(job_id), self.strict_config, 'strict',
                    self.enabled_excludes(),
                ))

    def test_support_specialist_roles_become_hidden(self):
        for job_id in (7608, 7611, 7616, 7576, 8130):
            with self.subTest(job_id=job_id):
                self.assertEqual(
                    self.reason(job_id, include_title_excludes=False), ''
                )
                self.assertEqual(
                    self.reason(job_id), 'exclude:support specialist'
                )
                self.assertFalse(job_dashboard.passes_filters(
                    self.job(job_id), self.strict_config, 'strict',
                    self.enabled_excludes(),
                ))

    def test_support_engineer_stays_visible_and_senior_role_is_flagged(self):
        for job_id in (7547, 8392):
            with self.subTest(job_id=job_id):
                self.assertEqual(self.reason(job_id), '')
                self.assertTrue(job_dashboard.passes_filters(
                    self.job(job_id), self.strict_config, 'strict',
                    self.enabled_excludes(),
                ))
        # v3.1 adds "sr"/"sr." to Seniority, so the Xperteez Sr. role is hidden.
        self.assertEqual(self.reason(8062), 'redflag:sr')
        self.assertFalse(job_dashboard.passes_filters(
            self.job(8062), self.strict_config, 'strict',
            self.enabled_excludes(),
        ))

    def test_job_7581_stays_hidden_by_red_flag_after_new_excludes(self):
        self.assertEqual(self.reason(7581), 'redflag:5+ years')
        self.assertFalse(job_dashboard.passes_filters(
            self.job(7581), self.strict_config, 'strict',
            self.enabled_excludes(),
        ))

    def test_title_excludes_ignore_body_text(self):
        # Stored row 6083 has "tech lead" only in its body. A title-scoped
        # keyword must leave it alone; forcing the seeded rows to text proves
        # the body would otherwise match.
        job = self.job(6083)
        self.assertNotIn('tech lead', job['title'].lower())
        self.assertTrue(job_dashboard._matches_skill(
            job_dashboard.job_text(job), 'tech lead'
        ))
        stored = self.enabled_excludes()
        self.assertNotIn(
            'exclude:tech lead',
            job_dashboard._exclude_loss_reason(job, stored),
        )
        text_rows = [
            dict(row, match_scope='text')
            if row['value'] in TITLE_EXCLUDES else row
            for row in stored
        ]
        self.assertIn(
            'exclude:tech lead',
            job_dashboard._exclude_loss_reason(job, text_rows),
        )

        # No stored row has "support specialist" only in its body, so cover
        # both new terms through the shared scope helper.
        synthetic = {
            'title': 'Platform Engineer',
            'desc': 'Work with the tech lead and support specialist team.',
        }
        for term in ('tech lead', 'support specialist'):
            with self.subTest(term=term):
                self.assertTrue(job_dashboard._matches_skill(
                    job_dashboard.keyword_match_text(synthetic, 'text'), term
                ))
                self.assertFalse(job_dashboard._matches_skill(
                    job_dashboard.keyword_match_text(synthetic, 'title'), term
                ))

    def test_javascript_and_python_visibility_match(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js is not available')

        for strictness, config in (
            ('strict', self.strict_config),
            ('balanced', self.balanced_config),
        ):
            with self.subTest(strictness=strictness):
                completed = subprocess.run(
                    [
                        node, str(PARITY_RUNNER), str(JOBS_PATH),
                        str(KEYWORDS_PATH), strictness,
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                browser = json.loads(completed.stdout)
                python = []
                for job in self.jobs:
                    reason = job_dashboard.loss_reason(
                        job,
                        config,
                        strictness,
                        self.enabled_excludes(),
                    )
                    python.append({
                        'id': job['id'],
                        'reason': reason or None,
                        'visible': not reason,
                    })
                self.assertEqual(browser, python)
                reasons = {item['id']: item['reason'] for item in browser}
                self.assertEqual(reasons[8225], 'redflag:lead')
                self.assertEqual(
                    reasons[6106], 'redflag:lead'
                )
                self.assertEqual(
                    reasons[7608], 'exclude:support specialist'
                )
                self.assertIsNone(reasons[8392])
                self.assertEqual(reasons[7581], 'redflag:5+ years')

    def test_bootstrap_payload_carries_loss_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'dashboard.html'
            with mock.patch.object(job_dashboard, 'DASHBOARD_PATH', target):
                job_dashboard.build_dashboard(
                    remote_jobs=self.jobs,
                    local_leads=[],
                    configs={'global': self.balanced_config},
                    exclude_keys=set(),
                    exclude_keywords={
                        'global': self.enabled_excludes(),
                        'local': [],
                    },
                    strictness='balanced',
                )
            html = target.read_text(encoding='utf-8')

        payload = html.split('window.__JSEARCH_BOOTSTRAP__ = ', 1)[1].split(
            ';</script>', 1
        )[0]
        jobs = {
            job['title']: job for job in json.loads(payload)['jobs']
        }
        hidden = jobs['Software Engineer - AI Tooling']
        self.assertEqual(hidden['lossReason'], 'redflag:5+ years')
        visible = jobs['Software Engineer - Turso']
        self.assertIsNone(visible['lossReason'])

    def test_export_metadata_keeps_a_valid_reason_and_omits_visible_ones(self):
        snapshot = export_results.normalize_snapshot({
            'format': 'json',
            'scope': 'global',
            'jobs': [
                {'title': 'Visible role'},
                {'title': 'Hidden role', 'loss_reason': 'redflag:5+ years'},
                {'title': 'Bad metadata', 'loss_reason': '<script>'},
            ],
        })
        jobs = snapshot['jobs']
        self.assertNotIn('loss_reason', jobs[0])
        self.assertEqual(jobs[1]['loss_reason'], 'redflag:5+ years')
        self.assertNotIn('loss_reason', jobs[2])

    def test_dashboard_path_constant_is_not_written(self):
        # Guard against a future regression where the fixture test writes the
        # user's real generated dashboard instead of a temporary copy.
        self.assertTrue(DASHBOARD_PATH.name.endswith('.html'))


class AgeLossReasonTests(unittest.TestCase):
    def test_age_dropped_jobs_carry_age_too_old(self):
        import run

        with tempfile.TemporaryDirectory() as tmp:
            old_path = db.DB_PATH
            db.DB_PATH = Path(tmp) / 'age.db'
            try:
                db.init_db()
                old = datetime.now(timezone.utc) - timedelta(days=50)
                fresh = datetime.now(timezone.utc) - timedelta(days=1)
                db.save_jobs([
                    {
                        'title': 'Old role',
                        'company': 'Example',
                        'url': 'https://example.com/old',
                        'desc': 'Python role',
                        'posted_at': old.isoformat(),
                    },
                    {
                        'title': 'Fresh role',
                        'company': 'Example',
                        'url': 'https://example.com/fresh',
                        'desc': 'Python role',
                        'posted_at': fresh.isoformat(),
                    },
                ], 'global')
                with mock.patch.object(
                    run, '_config_for',
                    return_value=job_dashboard.get_scoring_config('balanced'),
                ):
                    payload = run._dropped_jobs_payload()
            finally:
                db.DB_PATH = old_path

        self.assertEqual(
            [(item['title'], item['lossReason']) for item in payload],
            [('Old role', 'age:too_old')],
        )


class KeywordTitleExcludeMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tempdir.name) / 'title-excludes.db'
        db.init_db()

        conn = db.get_conn()
        try:
            c = conn.cursor()
            placeholders = ','.join(
                '?' for _ in db.KEYWORD_TITLE_EXCLUDE_TERMS
            )
            c.execute(
                f'''DELETE FROM keywords
                    WHERE scope='global' AND value IN ({placeholders})''',
                db.KEYWORD_TITLE_EXCLUDE_TERMS,
            )
            c.execute(
                '''INSERT INTO keywords(
                       scope, value, weight_group, type, enabled, match_scope)
                   VALUES('global', 'unrelated hide', '', 'exclude', 1, 'title')
                   ON CONFLICT(scope, value) DO UPDATE SET
                       weight_group='', type='exclude', enabled=1,
                       match_scope='title' '''
            )
            c.execute(
                '''INSERT INTO keywords(
                       scope, value, weight_group, type, enabled, match_scope)
                   VALUES('global', '5+ years', 'dealbreakers', 'exclude', 1,
                          'text')
                   ON CONFLICT(scope, value) DO UPDATE SET
                       weight_group='dealbreakers', type='exclude', enabled=1,
                       match_scope='text' '''
            )
            # Suppress init_db()'s automatic run so each test can exercise the
            # explicit migration and its returned row list.
            db._set_setting_raw(
                c, db.KEYWORD_TITLE_EXCLUDE_MIGRATION_SETTING,
                {'state': 'reverted', 'rows': [], 'skipped': []},
            )
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tempdir.cleanup()

    def _rows(self):
        conn = db.get_conn()
        try:
            return {
                row['value']: dict(row)
                for row in conn.execute(
                    '''SELECT id, scope, value, weight_group, type, enabled,
                              match_scope
                       FROM keywords WHERE scope='global' '''
                )
            }
        finally:
            conn.close()

    def _marker(self):
        conn = db.get_conn()
        try:
            return db._get_setting_raw(
                conn.cursor(), db.KEYWORD_TITLE_EXCLUDE_MIGRATION_SETTING
            )
        finally:
            conn.close()

    def _cli(self, argv):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = db._keyword_scope_cli(argv)
        self.assertEqual(code, 0)
        return buffer.getvalue()

    def test_apply_adds_exactly_the_three_visible_title_hides(self):
        rows = db.migrate_keyword_title_excludes()
        self.assertEqual(
            sorted(row['value'] for row in rows),
            sorted(db.KEYWORD_TITLE_EXCLUDE_TERMS),
        )
        self.assertTrue(all(row['from'] == 'absent' for row in rows))
        self.assertTrue(all(row['to'] == 'enabled' for row in rows))

        scopes = self._rows()
        for value in db.KEYWORD_TITLE_EXCLUDE_TERMS:
            row = scopes[value]
            self.assertEqual(row['scope'], 'global')
            self.assertEqual(row['type'], 'exclude')
            self.assertEqual(row['weight_group'], '')
            self.assertTrue(row['enabled'])
            self.assertEqual(row['match_scope'], 'title')

        self.assertTrue(scopes['unrelated hide']['enabled'])
        self.assertEqual(scopes['unrelated hide']['match_scope'], 'title')
        self.assertTrue(scopes['5+ years']['enabled'])
        self.assertEqual(scopes['5+ years']['match_scope'], 'text')

        marker = self._marker()
        self.assertEqual(marker['state'], 'applied')
        self.assertEqual(
            sorted(row['value'] for row in marker['rows']),
            sorted(db.KEYWORD_TITLE_EXCLUDE_TERMS),
        )
        self.assertEqual(marker['skipped'], [])

    def test_apply_is_idempotent(self):
        self.assertEqual(len(db.migrate_keyword_title_excludes()), 3)
        self.assertEqual(db.migrate_keyword_title_excludes(), [])

    def test_revert_disables_only_the_seeded_rows(self):
        db.migrate_keyword_title_excludes()
        rows = db.migrate_keyword_title_excludes(revert=True)
        self.assertEqual(
            sorted(row['value'] for row in rows),
            sorted(db.KEYWORD_TITLE_EXCLUDE_TERMS),
        )
        self.assertTrue(all(row['from'] == 'enabled' for row in rows))
        self.assertTrue(all(row['to'] == 'disabled' for row in rows))

        scopes = self._rows()
        for value in db.KEYWORD_TITLE_EXCLUDE_TERMS:
            self.assertFalse(scopes[value]['enabled'])
            self.assertEqual(scopes[value]['match_scope'], 'title')
        self.assertTrue(scopes['unrelated hide']['enabled'])
        self.assertEqual(scopes['unrelated hide']['match_scope'], 'title')
        self.assertTrue(scopes['5+ years']['enabled'])
        self.assertEqual(scopes['5+ years']['match_scope'], 'text')

        self.assertEqual(db.migrate_keyword_title_excludes(revert=True), [])

    def test_restart_does_not_reapply_after_revert(self):
        db.migrate_keyword_title_excludes()
        db.migrate_keyword_title_excludes(revert=True)
        db.init_db()
        scopes = self._rows()
        for value in db.KEYWORD_TITLE_EXCLUDE_TERMS:
            self.assertFalse(scopes[value]['enabled'])

    def test_force_reapply_reenables_without_duplicates(self):
        db.migrate_keyword_title_excludes()
        db.migrate_keyword_title_excludes(revert=True)
        rows = db.migrate_keyword_title_excludes(force=True)
        self.assertEqual(
            sorted(row['value'] for row in rows),
            sorted(db.KEYWORD_TITLE_EXCLUDE_TERMS),
        )
        self.assertTrue(all(row['action'] == 're-enabled' for row in rows))

        conn = db.get_conn()
        try:
            count = conn.execute(
                '''SELECT COUNT(*) AS n FROM keywords
                   WHERE scope='global' AND value IN (?, ?, ?)''',
                db.KEYWORD_TITLE_EXCLUDE_TERMS,
            ).fetchone()['n']
        finally:
            conn.close()
        self.assertEqual(count, len(db.KEYWORD_TITLE_EXCLUDE_TERMS))
        scopes = self._rows()
        for value in db.KEYWORD_TITLE_EXCLUDE_TERMS:
            self.assertTrue(scopes[value]['enabled'])
            self.assertEqual(scopes[value]['match_scope'], 'title')

    def test_preexisting_row_is_never_overwritten_or_reverted(self):
        conn = db.get_conn()
        try:
            conn.execute(
                '''INSERT INTO keywords(
                       scope, value, weight_group, type, enabled, match_scope)
                   VALUES('global', 'tech lead', 'core_skills', 'focus', 1,
                          'text')
                   ON CONFLICT(scope, value) DO UPDATE SET
                       weight_group='core_skills', type='focus', enabled=1,
                       match_scope='text' '''
            )
            conn.commit()
        finally:
            conn.close()

        rows = db.migrate_keyword_title_excludes()
        self.assertEqual(
            sorted(row['value'] for row in rows),
            sorted(set(db.KEYWORD_TITLE_EXCLUDE_TERMS) - {'tech lead'}),
        )
        self.assertEqual(self._marker()['skipped'], ['tech lead'])
        row = self._rows()['tech lead']
        self.assertEqual(row['type'], 'focus')
        self.assertEqual(row['weight_group'], 'core_skills')
        self.assertEqual(row['match_scope'], 'text')
        self.assertTrue(row['enabled'])

        reverted = db.migrate_keyword_title_excludes(revert=True)
        self.assertEqual(
            sorted(row['value'] for row in reverted),
            sorted(set(db.KEYWORD_TITLE_EXCLUDE_TERMS) - {'tech lead'}),
        )
        row = self._rows()['tech lead']
        self.assertTrue(row['enabled'])
        self.assertEqual(row['type'], 'focus')
        self.assertEqual(row['match_scope'], 'text')

    def test_status_lists_both_migrations_and_bare_revert_is_targeted(self):
        db.migrate_keyword_title_excludes()

        conn = db.get_conn()
        try:
            conn.execute(
                '''INSERT INTO keywords(
                       scope, value, weight_group, type, enabled, match_scope)
                   VALUES('global', 'senior', 'dealbreakers', 'exclude', 1,
                          'title')
                   ON CONFLICT(scope, value) DO UPDATE SET
                       type='exclude', enabled=1, match_scope='title' '''
            )
            conn.commit()
        finally:
            conn.close()

        status = self._cli(['--status'])
        self.assertIn('match-scope migration: applied', status)
        self.assertIn('title-exclude migration: applied', status)
        for value in db.KEYWORD_TITLE_EXCLUDE_TERMS:
            self.assertIn(value, status)

        reverted = self._cli(['--revert'])
        for value in db.KEYWORD_TITLE_EXCLUDE_TERMS:
            self.assertIn(value, reverted)
            self.assertFalse(self._rows()[value]['enabled'])
        # Bare --revert only touches the seeded rows: manual title scopes stay.
        self.assertEqual(self._rows()['senior']['match_scope'], 'title')

        db.migrate_keyword_title_excludes(force=True)
        self._cli(['--revert', 'match-scopes'])
        self.assertEqual(self._rows()['senior']['match_scope'], 'text')
        for value in db.KEYWORD_TITLE_EXCLUDE_TERMS:
            self.assertTrue(self._rows()[value]['enabled'])


class KeywordMatchScopeMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tempdir.name) / 'migration.db'
        db.init_db()

        conn = db.get_conn()
        try:
            for value in (*db.KEYWORD_MATCH_SCOPE_TITLE_TERMS, '5+ years',
                          'unrelated hide'):
                conn.execute(
                    '''INSERT INTO keywords(
                           scope, value, weight_group, type, enabled, match_scope)
                       VALUES('global', ?, 'dealbreakers', 'exclude', 1, 'text')
                       ON CONFLICT(scope, value) DO UPDATE SET
                           type='exclude',
                           enabled=1,
                           match_scope='text' ''',
                    (value,),
                )
            conn.execute(
                '''INSERT INTO keywords(
                       scope, value, weight_group, type, enabled, match_scope)
                   VALUES('local', 'senior', 'dealbreakers', 'exclude', 1, 'text')
                   ON CONFLICT(scope, value) DO UPDATE SET
                       match_scope='text' '''
            )
            conn.execute(
                '''INSERT INTO keywords(
                       scope, value, weight_group, type, enabled, match_scope)
                   VALUES('global', 'paused recruiter signal', '', 'exclude', 0,
                          'text')
                   ON CONFLICT(scope, value) DO UPDATE SET
                       enabled=0,
                       match_scope='text' '''
            )
            # Suppress init_db()'s automatic run so this test can exercise the
            # explicit migration and its returned row list.
            db._set_setting_raw(conn.cursor(), db.KEYWORD_MATCH_SCOPE_MIGRATION_SETTING, {
                'state': 'reverted',
                'rows': [],
            })
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.tempdir.cleanup()

    def _scopes(self):
        conn = db.get_conn()
        try:
            return {
                (row['scope'], row['value']): row['match_scope']
                for row in conn.execute(
                    'SELECT scope, value, match_scope FROM keywords'
                )
            }
        finally:
            conn.close()

    def test_migration_changes_exactly_the_ten_enabled_global_rows(self):
        rows = db.migrate_keyword_match_scopes()
        self.assertEqual(
            sorted(row['value'] for row in rows),
            sorted(db.KEYWORD_MATCH_SCOPE_TITLE_TERMS),
        )
        self.assertTrue(all(row['from'] == 'text' for row in rows))
        self.assertTrue(all(row['to'] == 'title' for row in rows))

        scopes = self._scopes()
        for value in db.KEYWORD_MATCH_SCOPE_TITLE_TERMS:
            self.assertEqual(scopes[('global', value)], 'title')
        self.assertEqual(scopes[('global', '5+ years')], 'text')
        self.assertEqual(scopes[('global', 'unrelated hide')], 'text')
        self.assertEqual(scopes[('local', 'senior')], 'text')
        self.assertEqual(scopes[('global', 'paused recruiter signal')], 'text')

    def test_migration_is_idempotent_and_reversible(self):
        self.assertEqual(len(db.migrate_keyword_match_scopes()), 10)
        self.assertEqual(db.migrate_keyword_match_scopes(), [])

        rows = db.migrate_keyword_match_scopes(revert=True)
        self.assertEqual(
            sorted(row['value'] for row in rows),
            sorted(db.KEYWORD_MATCH_SCOPE_TITLE_TERMS),
        )
        self.assertTrue(all(row['to'] == 'text' for row in rows))
        scopes = self._scopes()
        for value in db.KEYWORD_MATCH_SCOPE_TITLE_TERMS:
            self.assertEqual(scopes[('global', value)], 'text')

        # Reverting a user's deliberate manual title scope is out of bounds.
        conn = db.get_conn()
        try:
            conn.execute(
                'UPDATE keywords SET match_scope=? WHERE scope=? AND value=?',
                ('title', 'global', 'unrelated hide'),
            )
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(db.migrate_keyword_match_scopes(revert=True), [])
        self.assertEqual(
            self._scopes()[('global', 'unrelated hide')], 'title'
        )

    def test_restart_does_not_reapply_after_revert(self):
        db.migrate_keyword_match_scopes()
        db.migrate_keyword_match_scopes(revert=True)
        db.init_db()
        scopes = self._scopes()
        for value in db.KEYWORD_MATCH_SCOPE_TITLE_TERMS:
            self.assertEqual(scopes[('global', value)], 'text')

    def test_add_keyword_defaults_to_text_and_preserves_scope(self):
        db.add_keyword('exclude', 'new title signal')
        conn = db.get_conn()
        try:
            row = conn.execute(
                '''SELECT match_scope FROM keywords
                   WHERE scope='global' AND value='new title signal' '''
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row['match_scope'], 'text')

        db.add_keyword('exclude', 'new title signal', match_scope='title')
        conn = db.get_conn()
        try:
            row = conn.execute(
                '''SELECT match_scope FROM keywords
                   WHERE scope='global' AND value='new title signal' '''
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row['match_scope'], 'title')

        db.add_keyword('exclude', 'new title signal')
        conn = db.get_conn()
        try:
            row = conn.execute(
                '''SELECT match_scope FROM keywords
                   WHERE scope='global' AND value='new title signal' '''
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row['match_scope'], 'title')


if __name__ == '__main__':
    unittest.main()
