import unittest
from pathlib import Path

from app.job_dashboard import _is_blocked, _matches_skill, score_job
from fetchers.fetch_rss_jobs import is_global_noise, without_global_noise
import fetchers.fetch_live_jobs as live_jobs


class GlobalFeedFilterTests(unittest.TestCase):
    def test_arbeitnow_is_not_fetched(self):
        source = Path(live_jobs.__file__).read_text(encoding='utf-8').lower()
        self.assertNotIn('arbeitnow', source)
        names = [name for name, _fn in [
            ("WorkingNomads", live_jobs._fetch_workingnomads),
            ("Jobicy", live_jobs._fetch_jobicy),
            ("Himalayas", live_jobs._fetch_himalayas),
            ("RemoteOK", live_jobs._fetch_remoteok),
        ]]
        self.assertIn('Himalayas', names)
        self.assertIn('RemoteOK', names)

    def test_clearance_wording_matches_without_catching_internal(self):
        citizenship = "this role requires u.s. citizenship and an active ts/sci clearance."
        self.assertFalse(_matches_skill(citizenship, "u.s. citizen"))
        self.assertTrue(_matches_skill(citizenship, "u.s. citizenship"))
        self.assertTrue(_matches_skill("requires u.s. citizen status", "u.s. citizen"))
        self.assertTrue(_matches_skill(citizenship, "ts/sci"))
        self.assertTrue(_matches_skill("requires us citizenship", "us citizenship"))
        self.assertTrue(_matches_skill("an active clearance is required", "active clearance"))
        self.assertTrue(_matches_skill("secret clearance required", "secret clearance"))
        self.assertTrue(_matches_skill("department of defense (dod) work", "dod"))
        self.assertTrue(_matches_skill("people ops intern", "people ops"))
        self.assertTrue(_matches_skill("people ops intern", "intern"))
        self.assertFalse(_matches_skill("an internal tools role", "intern"))

    def test_new_boards_keep_full_descriptions(self):
        himalayas = live_jobs._himalayas_job({
            "title": "Software Engineer",
            "companyName": "Focused",
            "description": "<p>Build the product.</p>",
            "applicationLink": "https://himalayas.app/companies/focused/jobs/software-engineer",
            "locationRestrictions": [],
        })
        self.assertEqual(himalayas["company"], "Focused")
        self.assertEqual(himalayas["desc"], "Build the product.")
        self.assertIn("himalayas.app", himalayas["url"])
        remoteok = live_jobs._remoteok_jobs([
            {"legal": "banner"},
            {
                "position": "Software Engineer",
                "company": "Focused",
                "location": "Worldwide",
                "url": "https://remoteOK.com/remote-jobs/example",
                "description": "<p>Ships React.</p>",
                "tags": ["react"],
            },
        ])
        self.assertEqual(len(remoteok), 1)
        self.assertIn("Ships React.", remoteok[0]["desc"])
        self.assertIn("react", remoteok[0]["desc"])

    def test_open_regions_stay_and_country_limits_go(self):
        for location in ("", "Remote", "Worldwide", "Anywhere", "Africa", "EMEA", "Global"):
            self.assertTrue(live_jobs.keeps_open_region(location), location)
        for location in ("United States", "USA", "North America", "UK", "LATAM", "Latin America"):
            self.assertFalse(live_jobs.keeps_open_region(location), location)
        self.assertTrue(live_jobs.keeps_open_region("Worldwide, United States"))

    def test_himalayas_drops_non_software_parents(self):
        self.assertTrue(live_jobs.himalayas_is_software({"parentCategories": []}))
        self.assertTrue(live_jobs.himalayas_is_software({"parentCategories": ["Engineering"]}))
        self.assertTrue(live_jobs.himalayas_is_software({"parentCategories": ["Data"]}))
        self.assertFalse(live_jobs.himalayas_is_software({"parentCategories": ["Sales"]}))
        self.assertFalse(live_jobs.himalayas_is_software({"parentCategories": ["Email"]}))

    def test_programming_feed_replaces_the_all_jobs_feed(self):
        from fetchers.fetch_rss_jobs import RSS_FEEDS
        urls = [url for _name, url in RSS_FEEDS]
        self.assertEqual(
            urls,
            [
                "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
                "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
                "https://weworkremotely.com/categories/remote-front-end-programming-jobs.rss",
                "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss",
            ],
        )
        self.assertNotIn(
            "https://weworkremotely.com/categories/remote-programming-jobs.rss",
            urls,
        )

    def test_region_phrases_match(self):
        self.assertTrue(_matches_skill("this role is us-only", "us-only"))
        self.assertTrue(_matches_skill("united states only", "united states only"))
        self.assertTrue(_matches_skill("candidates must be located in texas", "must be located in"))
        self.assertTrue(_matches_skill("u.s. only applicants", "u.s. only"))

    def test_gated_hosts_are_blocked(self):
        self.assertFalse(_is_blocked('https://remoteok.com/remote-jobs/software-engineer-123'))
        self.assertTrue(_is_blocked('https://www.linkedin.com/jobs/view/1'))

    def test_blog_posts_and_non_job_titles_are_dropped(self):
        jobs = [
            {'title': 'How to land a remote job', 'url': 'https://euremotejobs.com/blog/how-to-land'},
            {'title': 'Registered Nurse', 'url': 'https://jobicy.com/jobs/nurse'},
            {'title': 'Account Executive', 'url': 'https://example.com/ae'},
            {'title': 'Werkstudent Software', 'url': 'https://example.com/werk'},
            {'title': 'Forward Deployed Engineer', 'url': 'https://example.com/fde'},
        ]
        kept = without_global_noise(jobs)
        self.assertEqual([job['title'] for job in kept], ['Forward Deployed Engineer'])
        self.assertTrue(is_global_noise(jobs[0]))

    def test_teaser_scores_the_title_only(self):
        config = {
            'core_skills': ['react'],
            'core_weight': 10,
            'ai_skills': [],
            'good_matches': [],
            'pos_skills': [],
            'dealbreakers': [],
        }
        full = score_job({
            'title': 'Office Manager',
            'desc': 'We use React every day.',
        }, config)
        teaser = score_job({
            'title': 'Office Manager',
            'desc': 'We use React every day.',
            'teaser': True,
        }, config)
        self.assertEqual(full[0], 10)
        self.assertEqual(teaser[0], 0)
        titled = score_job({
            'title': 'React Engineer',
            'desc': 'Short teaser.',
            'teaser': True,
        }, config)
        self.assertEqual(titled[0], 10)


if __name__ == '__main__':
    unittest.main()
