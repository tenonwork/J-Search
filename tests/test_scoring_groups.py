import json
import tempfile
import unittest
from pathlib import Path

from app import tier_profiles
from app.job_dashboard import (
    MAX_GROUP_TERMS,
    MAX_KEYWORD_LENGTH,
    _matches_skill,
    body_text,
    get_scoring_config,
    job_text,
    normalize_group,
    normalize_scoring_profile,
    passes_filters,
    score_job,
    title_text,
)
from app.tier_profiles import TierProfileError


V2_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tier-profiles.v2.fixture.json"
OVERLAP_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "tier-profiles.v2.overlap.fixture.json"
)

EXPECTED_V2_GROUPS = {
    "global-core": [
        ("Role-type", 8, "title"),
        ("AI & infrastructure", 10, "both"),
        ("Core skills", 4, "both"),
        ("Good matches", 3, "both"),
    ],
    "global-adjacent": [
        ("Role-type", 8, "title"),
        ("Adjacent roles", 8, "title"),
        ("AI & infrastructure", 5, "both"),
        ("Core skills", 3, "both"),
        ("Good matches", 3, "both"),
    ],
    "global-wide": [
        ("Role-type", 8, "title"),
        ("Teaching & training", 8, "title"),
        ("Core skills", 2, "both"),
        ("Good matches", 3, "both"),
    ],
    "local-core": [
        ("Role-type", 8, "title"),
        ("AI & infrastructure", 10, "both"),
        ("Core skills", 4, "both"),
        ("Good matches", 5, "both"),
        ("POS systems", 5, "both"),
    ],
    "local-adjacent": [
        ("Role-type", 8, "title"),
        ("Adjacent roles", 8, "title"),
        ("AI & infrastructure", 5, "both"),
        ("Core skills", 3, "both"),
        ("Good matches", 5, "both"),
        ("POS systems", 5, "both"),
    ],
    "local-wide": [
        ("Role-type", 8, "title"),
        ("Teaching & training", 8, "title"),
        ("Core skills", 2, "both"),
        ("Good matches", 5, "both"),
    ],
}


def _job(title, desc="", **extra):
    return {"title": title, "company": "Example", "desc": desc, **extra}


class TextAndScopeTests(unittest.TestCase):
    def test_title_and_body_helpers_ignore_a_teaser_body(self):
        full = _job("React Engineer", "Senior Python role")
        teaser = _job("React Engineer", "Senior Python role", teaser=True)
        self.assertEqual(title_text(full), "react engineer")
        self.assertEqual(body_text(full), "senior python role")
        self.assertEqual(job_text(full), "react engineer senior python role")
        self.assertEqual(body_text(teaser), "")
        self.assertEqual(job_text(teaser), "react engineer")

    def test_groups_only_match_their_scope(self):
        config = {
            "groups": [
                {"name": "Title only", "weight": 10, "scope": "title",
                 "keywords": ["alpha"], "kind": "positive"},
                {"name": "Body only", "weight": 5, "scope": "body",
                 "keywords": ["beta"], "kind": "positive"},
                {"name": "Either", "weight": 3, "scope": "both",
                 "keywords": ["gamma"], "kind": "positive"},
            ]
        }
        score, matches, flags = score_job(_job("Alpha role", "beta gamma"), config)
        self.assertEqual(score, 18)
        self.assertEqual(matches, ["alpha", "beta", "gamma"])
        self.assertEqual(flags, [])

        score, matches, _flags = score_job(_job("Coordinator", "beta gamma"), config)
        self.assertEqual(score, 8)
        self.assertEqual(matches, ["beta", "gamma"])

    def test_teaser_filters_and_scoring_agree(self):
        config = get_scoring_config("balanced", {
            "core_skills": ["react"],
            "core_weight": 8,
            "ai_skills": [],
            "good_matches": [],
            "pos_skills": [],
            "dealbreakers": ["senior"],
        })
        teaser = _job("React Engineer", "senior", teaser=True)
        score, _matches, flags = score_job(teaser, config)
        self.assertEqual(score, 8)
        self.assertEqual(flags, [])
        self.assertTrue(passes_filters(teaser, config, "balanced"))

    def test_legacy_group_scopes_are_honoured(self):
        config = get_scoring_config("balanced", {
            "core_skills": ["react"],
            "core_weight": 10,
            "ai_skills": [],
            "good_matches": [],
            "pos_skills": [],
            "dealbreakers": [],
            "group_scopes": {"core_skills": "title"},
        })
        self.assertEqual(score_job(_job("Coordinator", "react"), config)[0], 0)
        self.assertEqual(score_job(_job("React Coordinator", ""), config)[0], 10)


class BoundaryTests(unittest.TestCase):
    def test_punctuation_and_suffixes_do_not_slip_through(self):
        blocked = (
            ("u.s. citizenship", "u.s. citizen"),
            ("15+ years", "5+ years"),
            ("c++17", "c++"),
            ("node.jsx", "node.js"),
            (".net8", ".net"),
            ("internal tools", "intern"),
            ("search/filter", "h/f"),
        )
        for text, term in blocked:
            self.assertFalse(_matches_skill(text.lower(), term), (text, term))

        allowed = (
            ("u.s. citizenship", "u.s. citizenship"),
            ("5+ years of experience", "5+ years"),
            ("c++ developer", "c++"),
            ("node.js developer", "node.js"),
            (".net developer", ".net"),
            ("people ops intern", "intern"),
        )
        for text, term in allowed:
            self.assertTrue(_matches_skill(text.lower(), term), (text, term))


class V2ProfileTests(unittest.TestCase):
    def test_fixture_loads_all_six_profiles(self):
        profiles = tier_profiles.load_v2_profiles(V2_FIXTURE)
        self.assertEqual(list(EXPECTED_V2_GROUPS), [p["id"] for p in profiles])
        for profile in profiles:
            self.assertTrue(profile["name"])
            role_type = next(
                group for group in profile["groups"] if group["name"] == "Role-type"
            )
            self.assertEqual(role_type["scope"], "title")
            self.assertIn("intern", role_type["keywords"])
            self.assertTrue(
                any(
                    group["weight"] == -40 and group["red_flag"]
                    for group in profile["dealbreaker_groups"]
                )
            )
            soft = next(
                group for group in profile["dealbreaker_groups"]
                if group["name"] == "Degree (soft)"
            )
            self.assertEqual(soft["weight"], -10)
            self.assertFalse(soft["red_flag"])

    def test_v2_scores_with_exact_file_names_and_weights(self):
        config = tier_profiles.v2_scoring_config("global-core", path=V2_FIXTURE)
        self.assertEqual(config["profile_id"], "global-core")
        self.assertEqual(config["profile_name"], "Global core")
        self.assertEqual(
            [(group["name"], group["weight"], group["scope"])
             for group in config["groups"][:4]],
            EXPECTED_V2_GROUPS["global-core"],
        )
        self.assertEqual(
            score_job(_job("Software Engineer", "react remote"), config)[:2],
            (15, ["software engineer", "react", "remote"]),
        )

    def test_soft_degree_only_subtracts_points(self):
        config = tier_profiles.v2_scoring_config("global-core", path=V2_FIXTURE)
        score, matches, flags = score_job(
            _job("Coordinator", "bachelor required"), config
        )
        self.assertEqual(score, -10)
        self.assertEqual(matches, [])
        self.assertEqual(flags, [])

    def test_every_hard_dealbreaker_group_still_flags(self):
        config = tier_profiles.v2_scoring_config("global-core", path=V2_FIXTURE)
        hard = [
            group for group in config["groups"]
            if group["kind"] == "dealbreaker" and group["weight"] == -40
        ]
        self.assertTrue(hard)
        for group in hard:
            term = group["keywords"][0]
            if group["scope"] == "title":
                job = _job(term.title(), "")
            else:
                job = _job("Coordinator", term)
            _score, _matches, flags = score_job(job, config)
            self.assertIn(term, flags, group["name"])

    def test_focused_v2_check_is_still_stale(self):
        checks = tier_profiles.v2_regression_checks(V2_FIXTURE)
        must = next(item for item in checks if item.get("must_surface"))
        config = tier_profiles.v2_scoring_config(must["profile"], path=V2_FIXTURE)
        score, matches, flags = score_job(
            _job("Software Engineer (f/m/d)", "code review javascript react sql typescript remote"),
            config,
        )
        # Role-type adds 8 to the v1 score of 19; the file still asks for 35.
        self.assertEqual(score, 27)
        self.assertLess(score, must["min_score"])
        self.assertIn("software engineer", matches)
        self.assertEqual(flags, [])

    def test_v2_must_not_surface_jobs_hit_real_dealbreaker_groups(self):
        checks = tier_profiles.v2_regression_checks(V2_FIXTURE)
        blocked = next(item for item in checks if item.get("must_not_surface"))
        config = tier_profiles.v2_scoring_config("global-core", path=V2_FIXTURE)
        phrases = {
            "Defense Unicorns | Forward Deployed Engineer (FDE) C-UAS":
                "requires u.s. citizenship and an active ts/sci clearance",
            "Taktile | People Ops Intern": "people ops",
            "Circuithub | Software Engineer, Operations Research": "operations research",
        }
        self.assertEqual(list(phrases), blocked["must_not_surface"])
        for label, desc in phrases.items():
            job = _job(label.split(" | ", 1)[1], desc, source="global")
            score, _matches, flags = score_job(job, config)
            self.assertTrue(flags, label)
            self.assertLess(score, 0, label)
            self.assertFalse(passes_filters(job, config, "balanced"), label)

    def test_loader_rejects_too_many_terms(self):
        document = {
            "version": 2,
            "profiles": [{
                "id": "too-big",
                "name": "Too big",
                "scope": "global",
                "groups": [{
                    "name": "Role-type",
                    "weight": 8,
                    "scope": "title",
                    "keywords": [f"term {index}" for index in range(MAX_GROUP_TERMS + 1)],
                }],
                "dealbreaker_groups": [{
                    "name": "Seniority",
                    "weight": -40,
                    "scope": "title",
                    "keywords": ["senior"],
                }],
            }],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.v2.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaises(TierProfileError):
                tier_profiles.load_v2_profiles(path)

    def test_loader_rejects_bad_scope_and_duplicate_group_names(self):
        base = {
            "version": 2,
            "profiles": [{
                "id": "bad",
                "name": "Bad",
                "scope": "global",
                "groups": [{
                    "name": "Role-type",
                    "weight": 8,
                    "scope": "titles",
                    "keywords": ["intern"],
                }],
                "dealbreaker_groups": [{
                    "name": "Seniority",
                    "weight": -40,
                    "scope": "title",
                    "keywords": ["senior"],
                }],
            }],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.v2.json"
            path.write_text(json.dumps(base), encoding="utf-8")
            with self.assertRaises(TierProfileError):
                tier_profiles.load_v2_profiles(path)

    def test_normalize_group_caps_terms_and_clamps_weights(self):
        group = normalize_group({
            "name": "  Big   group ",
            "weight": 999,
            "scope": "unknown",
            "keywords": [f"term {index}" for index in range(MAX_GROUP_TERMS + 50)],
        })
        self.assertEqual(group["name"], "Big group")
        self.assertEqual(group["weight"], 100)
        self.assertEqual(group["scope"], "both")
        self.assertEqual(len(group["keywords"]), MAX_GROUP_TERMS)

    def test_soft_group_is_clamped_without_a_red_flag(self):
        group = normalize_group(
            {"name": "Degree (soft)", "weight": -10, "scope": "both",
             "red_flag": False, "keywords": ["bachelor"]},
            "dealbreaker",
        )
        self.assertEqual(group["weight"], -10)
        self.assertFalse(group["red_flag"])
        self.assertEqual(group["kind"], "dealbreaker")


class V2LoaderWarningTests(unittest.TestCase):
    def test_overlap_is_a_warning_not_an_error(self):
        profile = tier_profiles.load_v2_profiles(OVERLAP_FIXTURE)[0]
        self.assertEqual(profile["id"], "overlap")
        messages = " ".join(profile["warnings"])
        self.assertIn("intern", messages)
        self.assertIn("Role-type", messages)
        self.assertIn("Internship & graduate", messages)

    def test_clean_fixture_has_no_overlap_warnings(self):
        profiles = tier_profiles.load_v2_profiles(V2_FIXTURE)
        self.assertTrue(all(not profile["warnings"] for profile in profiles))


class TitleScopedDealbreakerTests(unittest.TestCase):
    def setUp(self):
        self.config = tier_profiles.v2_scoring_config(
            "global-core", path=V2_FIXTURE
        )

    def test_title_scoped_dealbreaker_penalises_a_title_match(self):
        score, _matches, flags = score_job(
            _job("Senior Engineer", ""), self.config
        )
        self.assertEqual(score, -40)
        self.assertEqual(flags, ["senior"])

    def test_title_scoped_dealbreaker_ignores_the_same_term_in_the_body(self):
        score, _matches, flags = score_job(
            _job("Coordinator", "senior"), self.config
        )
        self.assertEqual(score, 0)
        self.assertEqual(flags, [])

    def test_title_scoped_dealbreaker_ignores_a_teaser_body(self):
        score, _matches, flags = score_job(
            _job("Coordinator", "senior", teaser=True), self.config
        )
        self.assertEqual(score, 0)
        self.assertEqual(flags, [])


class CustomScoringLimitTests(unittest.TestCase):
    def test_custom_scoring_allows_300_terms_and_60_character_keywords(self):
        values = [
            "x" * MAX_KEYWORD_LENGTH,
            "y" * (MAX_KEYWORD_LENGTH + 1),
        ] + [f"term {index}" for index in range(MAX_GROUP_TERMS + 25)]
        clean = normalize_scoring_profile({"core_skills": values})

        self.assertEqual(len(clean["core_skills"]), MAX_GROUP_TERMS)
        self.assertEqual(clean["core_skills"][0], "x" * MAX_KEYWORD_LENGTH)
        self.assertNotIn("y" * (MAX_KEYWORD_LENGTH + 1), clean["core_skills"])

    def test_hundred_term_core_list_scores_all_terms(self):
        terms = [f"skill {index:03d}" for index in range(100)]
        config = get_scoring_config("balanced", {
            "core_skills": terms,
            "core_weight": 1,
            "ai_skills": [],
            "good_matches": [],
            "pos_skills": [],
            "dealbreakers": [],
        })

        core = next(group for group in config["groups"] if group["name"] == "Core skills")
        self.assertEqual(len(core["keywords"]), 100)
        score, matches, flags = score_job(
            _job("Coordinator", " ".join(terms)), config
        )
        self.assertEqual(score, 100)
        self.assertEqual(matches, terms)
        self.assertEqual(flags, [])

    def test_senior_staff_and_phd_fire_from_custom_beyond_the_old_cap(self):
        filler = [f"filler role {index:03d}" for index in range(50)]
        config = get_scoring_config("balanced", {
            "core_skills": [],
            "core_weight": 0,
            "ai_skills": [],
            "ai_weight": 0,
            "good_matches": [],
            "good_weight": 0,
            "pos_skills": [],
            "pos_weight": 0,
            "dealbreakers": filler + ["senior", "staff", "phd"],
            "dealbreaker_weight": -30,
        })

        group = next(
            item for item in config["groups"] if item["kind"] == "dealbreaker"
        )
        self.assertEqual(len(group["keywords"]), 53)
        cases = (
            ("senior", "Senior Engineer", ""),
            ("staff", "Staff Engineer", ""),
            ("phd", "Coordinator", "phd required"),
        )
        for term, title, desc in cases:
            score, _matches, flags = score_job(
                _job(title, desc, source="global"), config
            )
            self.assertEqual(score, -30, term)
            self.assertIn(term, flags, term)


if __name__ == "__main__":
    unittest.main()
