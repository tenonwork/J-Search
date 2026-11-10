import json
import tempfile
import unittest
from pathlib import Path

from app import db, tier_profiles
from app.job_dashboard import normalize_group, score_job
from app.normalization import normalize_job, strip_remoteok_block, unescape_html
from fetchers import fetch_live_jobs as live


REMOTEOK_BLOCK = (
    "Please mention the word **STELLARLY** and tag TOKEN when applying to show "
    "you read the job post completely (#TOKEN). This is a beta feature to avoid "
    "spam applicants. Companies can search these words to find applicants that "
    "read this and see they're human. react graphql javascript backend"
)


def config_with(core=(), good=(), gate=True):
    groups = []
    if core:
        groups.append(normalize_group({
            "name": "Core skills",
            "weight": 4,
            "scope": "both",
            "keywords": list(core),
        }, "positive"))
    if good:
        group = {
            "name": "Good matches",
            "weight": 3,
            "scope": "both",
            "keywords": list(good),
        }
        if gate:
            group["only_with_other_match"] = True
        groups.append(normalize_group(group, "positive"))
    return {"groups": groups}


class RemoteOkBlockTests(unittest.TestCase):
    def _jobs(self, description, tags=()):
        return live._remoteok_jobs([
            {"legal": "banner"},
            {
                "position": "Platform Engineer",
                "company": "Example",
                "location": "Worldwide",
                "url": "https://remoteok.com/remote-jobs/example",
                "description": description,
                "tags": list(tags),
            },
        ])

    def test_block_and_its_tag_list_never_supply_matches(self):
        job = self._jobs(
            "<p>We build APIs in Python and React.</p><br/>" + REMOTEOK_BLOCK,
            tags=("react", "graphql", "javascript", "backend"),
        )[0]
        self.assertNotIn("Please mention the word", job["desc"])
        self.assertNotIn("graphql", job["desc"])
        self.assertNotIn("javascript", job["desc"])

        score, matches, _flags = score_job(
            job, config_with(core=("react", "javascript", "backend", "python")),
        )
        self.assertEqual(score, 8)  # The real React + Python body mentions only.
        self.assertEqual(matches, ["react", "python"])

    def test_description_without_the_block_is_unchanged(self):
        job = self._jobs("<p>Ships React.</p>", tags=("react",))[0]
        self.assertEqual(job["desc"], "Ships React. react")

    def test_strip_leaves_real_body_mentions_alone(self):
        text = "React and GraphQL are the daily tools. " + REMOTEOK_BLOCK
        self.assertEqual(
            strip_remoteok_block(text),
            "React and GraphQL are the daily tools.",
        )

    def test_stored_rows_are_cleaned_on_read_without_being_rewritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_path = db.DB_PATH
            db.DB_PATH = Path(tmp) / "read.db"
            try:
                db.init_db()
                db.save_jobs([{
                    "title": "R&amp;S Engineer",
                    "company": "O&#39;Reilly &amp; Sons",
                    "location": "Montr&#233;al",
                    "url": "https://remoteok.com/remote-jobs/stored",
                    "desc": "Build React tools. " + REMOTEOK_BLOCK,
                }], "global")

                row = db.get_jobs("global")[0]
                self.assertEqual(row["title"], "R&S Engineer")
                self.assertEqual(row["company"], "O'Reilly & Sons")
                self.assertEqual(row["location"], "Montréal")
                self.assertEqual(row["desc"], "Build React tools.")

                conn = db.get_conn()
                try:
                    raw = conn.execute(
                        "SELECT title, company, description FROM jobs WHERE url=?",
                        ("https://remoteok.com/remote-jobs/stored",),
                    ).fetchone()
                finally:
                    conn.close()
                self.assertIn("Please mention the word", raw["description"])
                self.assertIn("&amp;", raw["title"])
                self.assertIn("&#39;", raw["company"])
            finally:
                db.DB_PATH = old_path

    def test_re_scoring_a_raw_stored_description_still_ignores_the_block(self):
        job = {
            "title": "Platform Engineer",
            "desc": "We build APIs in Python. " + REMOTEOK_BLOCK,
        }
        score, matches, _flags = score_job(
            job, config_with(core=("python", "react", "javascript", "backend")),
        )
        self.assertEqual(score, 4)
        self.assertEqual(matches, ["python"])


class HtmlEntityTests(unittest.TestCase):
    def test_all_display_fields_are_unescaped_once(self):
        job = {
            "title": "R&amp;S Engineer",
            "company": "O&#39;Reilly &amp; Sons",
            "location": "Montr&#233;al",
            "desc": "Builder&#39;s tools &amp; R&amp;S.",
        }
        clean = normalize_job(job)
        self.assertEqual(clean["title"], "R&S Engineer")
        self.assertEqual(clean["company"], "O'Reilly & Sons")
        self.assertEqual(clean["location"], "Montréal")
        self.assertEqual(clean["desc"], "Builder's tools & R&S.")

    def test_already_clean_text_is_unchanged_and_normalisation_is_idempotent(self):
        clean = {
            "title": "R&S Engineer",
            "company": "O'Reilly & Sons",
            "location": "Montréal",
            "desc": "Builder's tools & R&S.",
        }
        self.assertEqual(normalize_job(clean), clean)
        once = normalize_job({
            "title": "R&amp;S Engineer",
            "company": "O&#39;Reilly",
            "location": "Montr&#233;al",
            "desc": "Builder&#39;s tools &amp; R&amp;S.",
        })
        self.assertEqual(normalize_job(once), once)
        self.assertEqual(unescape_html(None), None)

    def test_entities_are_decoded_once_in_fetch_html_stripping(self):
        self.assertEqual(live._strip_html("<p>R&amp;S</p>"), "R&S")
        self.assertEqual(live._strip_html("<p>Builder&#39;s tools</p>"), "Builder's tools")

    def test_scoring_sees_decoded_entities(self):
        score, matches, _flags = score_job(
            {"title": "R&amp;S Engineer", "desc": "Builder&#39;s tools"},
            config_with(core=("r&s", "builder's")),
        )
        self.assertEqual(score, 8)
        self.assertEqual(matches, ["r&s", "builder's"])


class OnlyWithOtherMatchTests(unittest.TestCase):
    def test_gate_defaults_to_false_and_is_false_on_dealbreakers(self):
        positive = normalize_group({
            "name": "Good matches", "weight": 3, "keywords": ["remote"],
        }, "positive")
        self.assertFalse(positive["only_with_other_match"])

        gated = normalize_group({
            "name": "Good matches", "weight": 3, "keywords": ["remote"],
            "only_with_other_match": True,
        }, "positive")
        self.assertTrue(gated["only_with_other_match"])

        dealbreaker = normalize_group({
            "name": "Seniority", "weight": -40, "keywords": ["senior"],
            "only_with_other_match": True,
        }, "dealbreaker")
        self.assertFalse(dealbreaker["only_with_other_match"])

    def test_good_matches_contributes_nothing_without_another_positive_hit(self):
        config = config_with(core=("react",), good=("remote", "worldwide"))
        score, matches, _flags = score_job(
            {"title": "Engineer", "desc": "remote worldwide"}, config,
        )
        self.assertEqual(score, 0)
        self.assertEqual(matches, [])

        score, matches, _flags = score_job(
            {"title": "Engineer", "desc": "react remote worldwide"}, config,
        )
        self.assertEqual(score, 10)  # Core 4 + Good matches 3 + 3.
        self.assertEqual(matches, ["react", "remote", "worldwide"])

    def test_absent_flag_keeps_the_old_behaviour(self):
        config = config_with(core=(), good=("remote",), gate=False)
        score, matches, _flags = score_job(
            {"title": "Engineer", "desc": "remote"}, config,
        )
        self.assertEqual(score, 3)
        self.assertEqual(matches, ["remote"])

    def _load(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "profiles.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            return tier_profiles.load_v2_profiles(path)

    def _document(self, positive_extra=None, negative_extra=None):
        positive = {
            "name": "Core skills", "weight": 4, "scope": "both",
            "keywords": ["react"],
        }
        positive.update(positive_extra or {})
        negative = {
            "name": "Seniority", "weight": -40, "scope": "title",
            "keywords": ["senior"],
        }
        negative.update(negative_extra or {})
        return {
            "version": 2,
            "profiles": [{
                "id": "gate",
                "name": "Gate",
                "scope": "global",
                "tier": "core",
                "groups": [positive],
                "dealbreaker_groups": [negative],
            }],
        }

    def test_loader_preserves_the_flag_and_defaults_it_to_false(self):
        profile = self._load(self._document({"only_with_other_match": True}))[0]
        self.assertTrue(profile["groups"][0]["only_with_other_match"])
        self.assertFalse(profile["dealbreaker_groups"][0]["only_with_other_match"])

        profile = self._load(self._document())[0]
        self.assertFalse(profile["groups"][0]["only_with_other_match"])

    def test_loader_rejects_non_boolean_and_dealbreaker_flags(self):
        with self.assertRaises(tier_profiles.TierProfileError):
            self._load(self._document({"only_with_other_match": "yes"}))
        with self.assertRaises(tier_profiles.TierProfileError):
            self._load(self._document(negative_extra={"only_with_other_match": True}))

    def test_real_fixture_marks_good_matches_as_gated(self):
        fixture = (
            Path(__file__).resolve().parent / "fixtures" / "tier-profiles.v2.fixture.json"
        )
        profiles = tier_profiles.load_v2_profiles(fixture)
        for profile in profiles:
            good = next(
                group for group in profile["groups"]
                if group["name"] == "Good matches"
            )
            self.assertTrue(good["only_with_other_match"], profile["id"])

        config = tier_profiles.v2_scoring_config("global-core", path=fixture)
        score, matches, _flags = score_job(
            {"title": "Engineer", "desc": "remote"}, config,
        )
        self.assertEqual(score, 0)
        self.assertEqual(matches, [])


if __name__ == "__main__":
    unittest.main()
