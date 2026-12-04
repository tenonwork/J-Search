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
        ("AI & infrastructure", 10, "both"),
        ("Core skills", 4, "both"),
        ("Good matches", 3, "both"),
        ("Infrastructure & tooling", 2, "both"),
    ],
    "global-adjacent": [
        ("Adjacent roles", 8, "title"),
        ("AI & infrastructure", 5, "both"),
        ("Core skills", 3, "both"),
        ("Good matches", 3, "both"),
        ("Infrastructure & tooling", 2, "both"),
    ],
    "global-wide": [
        ("Teaching & training", 8, "title"),
        ("Core skills", 2, "both"),
        ("Good matches", 3, "both"),
        ("Infrastructure & tooling", 2, "both"),
    ],
    "local-core": [
        ("AI & infrastructure", 10, "both"),
        ("Core skills", 4, "both"),
        ("Good matches", 5, "both"),
        ("POS systems", 5, "both"),
        ("Infrastructure & tooling", 2, "both"),
    ],
    "local-adjacent": [
        ("Adjacent roles", 8, "title"),
        ("AI & infrastructure", 5, "both"),
        ("Core skills", 3, "both"),
        ("Good matches", 5, "both"),
        ("POS systems", 5, "both"),
        ("Infrastructure & tooling", 2, "both"),
    ],
    "local-wide": [
        ("Teaching & training", 8, "title"),
        ("Core skills", 2, "both"),
        ("Good matches", 5, "both"),
        ("Infrastructure & tooling", 2, "both"),
    ],
    "global-entry": [
        ("Entry roles", 8, "title"),
        ("Entry-level signals", 5, "both"),
        ("Core skills", 2, "both"),
        ("Good matches", 3, "both"),
    ],
    "local-entry": [
        ("Entry roles", 8, "title"),
        ("Entry-level signals", 5, "both"),
        ("Core skills", 2, "both"),
        ("POS systems", 5, "both"),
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
    def test_fixture_loads_all_eight_profiles(self):
        profiles = tier_profiles.load_v2_profiles(V2_FIXTURE)
        self.assertEqual(list(EXPECTED_V2_GROUPS), [p["id"] for p in profiles])
        for profile in profiles:
            self.assertTrue(profile["name"])
            self.assertEqual(
                [(group["name"], group["weight"], group["scope"])
                 for group in profile["groups"]],
                EXPECTED_V2_GROUPS[profile["id"]],
            )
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
        self.assertEqual(config["profile_name"], "Global Core")
        self.assertEqual(
            [(group["name"], group["weight"], group["scope"])
             for group in config["groups"][:4]],
            EXPECTED_V2_GROUPS["global-core"],
        )
        self.assertEqual(
            score_job(_job("Software Engineer", "react remote"), config)[:2],
            (7, ["react", "remote"]),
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

    def test_focused_v2_check_uses_the_measured_score(self):
        checks = tier_profiles.v2_regression_checks(V2_FIXTURE)
        must = next(item for item in checks if item.get("must_surface"))
        config = tier_profiles.v2_scoring_config(must["profile"], path=V2_FIXTURE)
        score, matches, flags = score_job(
            _job("Software Engineer (f/m/d)", "code review javascript react sql typescript remote"),
            config,
        )
        # The v3.1 file no longer has a Role-type group, so the measured live
        # global-core score is 19 and the check now passes at that score.
        self.assertEqual(score, 19)
        self.assertEqual(must["min_score"], 19)
        self.assertGreaterEqual(score, must["min_score"])
        self.assertIn("react", matches)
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
                    "name": "Target roles",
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
                    "name": "Target roles",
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


class V32MatcherBehaviourTests(unittest.TestCase):
    def setUp(self):
        self.config = tier_profiles.v2_scoring_config(
            "global-core", path=V2_FIXTURE
        )

    def test_hybrid_cloud_is_not_a_work_arrangement_flag(self):
        score, matches, flags = score_job(
            _job("Software Engineer", "hybrid cloud infrastructure"), self.config
        )
        self.assertEqual((score, matches, flags), (0, [], []))

    def test_must_be_based_in_kenya_is_not_a_clearance_flag(self):
        score, matches, flags = score_job(
            _job("Software Engineer", "must be based in Kenya"), self.config
        )
        self.assertEqual((score, matches, flags), (0, [], []))

    def test_sr_flags_once_for_period_and_non_period_titles(self):
        for title, expected in (
            ("Sr. Engineer", "sr"),
            ("Sr Engineer", "sr"),
            ("Senior Engineer", "senior"),
        ):
            with self.subTest(title=title):
                score, _matches, flags = score_job(_job(title, ""), self.config)
                self.assertEqual(score, -40)
                self.assertEqual(flags, [expected])

    def test_early_experience_variants_are_soft(self):
        for term in ("3+ years", "3-5 years", "3\u20135 years", "3 to 5 years"):
            with self.subTest(term=term):
                score, _matches, flags = score_job(
                    _job("Software Engineer", f"{term} experience"), self.config
                )
                self.assertEqual(score, -15)
                self.assertEqual(flags, [])

    def test_five_plus_years_is_still_a_hard_flag(self):
        score, _matches, flags = score_job(
            _job("Software Engineer", "5+ years experience"), self.config
        )
        self.assertEqual(score, -40)
        self.assertEqual(flags, ["5+ years"])

    def test_entry_level_hyphen_matches_only_the_entry_tiers(self):
        for profile_id in ("global-entry", "local-entry"):
            config = tier_profiles.v2_scoring_config(
                profile_id, path=V2_FIXTURE
            )
            for title in ("Entry Level Software Engineer",
                          "Entry-Level Software Engineer"):
                with self.subTest(profile=profile_id, title=title):
                    score, matches, flags = score_job(_job(title), config)
                    self.assertEqual(score, 5)
                    self.assertEqual(len(matches), 1)
                    self.assertEqual(flags, [])

        score, matches, _flags = score_job(
            _job("Entry-Level Software Engineer"), self.config
        )
        self.assertEqual((score, matches), (0, []))

    def test_claude_code_and_mcp_expansions_count_once(self):
        score, matches, flags = score_job(
            _job("Software Engineer", "Claude Code"), self.config
        )
        self.assertEqual((score, matches, flags), (10, ["claude"], []))

        score, matches, flags = score_job(
            _job("Software Engineer", "Model Context Protocol (MCP)"),
            self.config,
        )
        self.assertEqual((score, matches, flags), (10, ["mcp"], []))


class V32TitleDealbreakerTests(unittest.TestCase):
    LOCAL_PROFILES = ("local-core", "local-adjacent", "local-wide", "local-entry")
    ALL_PROFILES = (
        "global-core", "global-adjacent", "global-wide", "local-core",
        "local-adjacent", "local-wide", "global-entry", "local-entry",
    )

    def test_listing_and_vendor_pages_are_hidden_in_every_local_profile(self):
        for profile_id in self.LOCAL_PROFILES:
            config = tier_profiles.v2_scoring_config(
                profile_id, path=V2_FIXTURE
            )
            for title in (
                "IT Support Jobs - Latest Jobs in Kenya",
                "POS System in Kenya | Retail POS Software",
            ):
                with self.subTest(profile=profile_id, title=title):
                    job = _job(title, source="local")
                    self.assertLess(score_job(job, config)[0], 0)
                    self.assertFalse(passes_filters(job, config, "balanced"))

            with self.subTest(profile=profile_id, title="POS Support Technician"):
                job = _job("POS Support Technician", source="local")
                self.assertTrue(passes_filters(job, config, "balanced"))

    def test_new_off_target_terms_hide_hris_and_customer_success(self):
        for profile_id in self.ALL_PROFILES:
            config = tier_profiles.v2_scoring_config(
                profile_id, path=V2_FIXTURE
            )
            for title, expected in (
                ("HRIS Analyst", "hris"),
                ("Customer Success Manager", "customer success"),
            ):
                with self.subTest(profile=profile_id, title=title):
                    job = _job(title, source="global")
                    _score, _matches, flags = score_job(job, config)
                    self.assertIn(expected, flags)
                    self.assertFalse(passes_filters(job, config, "balanced"))


class V2LoaderWarningTests(unittest.TestCase):
    def test_overlap_is_a_warning_not_an_error(self):
        profile = tier_profiles.load_v2_profiles(OVERLAP_FIXTURE)[0]
        self.assertEqual(profile["id"], "overlap")
        messages = " ".join(profile["warnings"])
        self.assertIn("intern", messages)
        self.assertIn("Entry roles", messages)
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
