import unittest
from pathlib import Path
from unittest import mock

from app.job_dashboard import passes_filters, score_job
from app.tier_profiles import profile_by_id, regression_checks, rows_and_weights, scoring_config


FIXTURE = Path(__file__).resolve().parent / "fixtures" / "tier-profiles.v1.fixture.json"

# The last stored Focused posting is gone. These are the matches it had.
FOCUSED_DESC = "code review javascript react sql typescript remote"


def _job(label, desc):
    company, title = label.split(" | ", 1)
    return {
        "title": title,
        "company": company,
        "source": "global",
        "desc": desc,
    }


class TierProfileTests(unittest.TestCase):
    def test_local_core_uses_the_file_names_and_weights(self):
        profile = profile_by_id("local-core", FIXTURE)
        rows, weights = rows_and_weights(profile)
        self.assertEqual(profile["id"], "local-core")
        self.assertEqual(weights["ai_weight"], 10)
        self.assertEqual(weights["core_weight"], 4)
        self.assertEqual(weights["good_weight"], 5)
        self.assertEqual(weights["pos_weight"], 5)
        self.assertEqual(weights["dealbreaker_weight"], -40)
        groups = {row["value"]: row["weight_group"] for row in rows}
        self.assertEqual(groups["claude"], "ai_skills")
        self.assertEqual(groups["react"], "core_skills")
        self.assertEqual(groups["nairobi"], "good_matches")
        self.assertEqual(groups["point of sale"], "pos_skills")
        self.assertEqual(groups["qa engineer"], "dealbreakers")
        self.assertEqual(groups["staff"], "dealbreakers")

    def test_local_adjacent_keeps_the_weight_8_list_and_merges_equal_fives(self):
        rows, weights = rows_and_weights(profile_by_id("local-adjacent", FIXTURE))
        groups = {row["value"]: row["weight_group"] for row in rows}
        self.assertEqual(weights["ai_weight"], 8)
        self.assertEqual(weights["core_weight"], 3)
        self.assertEqual(weights["pos_weight"], 5)
        self.assertEqual(groups["it support"], "ai_skills")
        self.assertEqual(groups["claude"], "pos_skills")
        self.assertEqual(groups["point of sale"], "pos_skills")
        self.assertNotIn("customer support", groups)
        self.assertNotIn("inbound", groups)

    def test_v1_golden_scores_are_stable(self):
        golden = {
            "global-core": (19, -29, -36, -32),
            "global-adjacent": (15, -31, -37, -34),
            "local-core": (21, -27, -36, -32),
            "local-adjacent": (17, -29, -37, -34),
        }
        jobs = (
            ("Focused | Software Engineer (f/m/d)", FOCUSED_DESC),
            ("Example | Software Engineer", "senior llm react remote"),
            ("Example | Software Engineer", "senior react"),
            ("Example | Software Engineer", "senior llm react"),
        )
        for profile_id, expected in golden.items():
            config = scoring_config(profile_id, path=FIXTURE)
            scores = tuple(
                score_job(_job(label, desc), config)[0] for label, desc in jobs
            )
            self.assertEqual(scores, expected, profile_id)

    def test_focused_regression_check_is_stale(self):
        # STALE: the file asks for 35, but this posting reaches only 19 under
        # the profile's own weights. Keep the check visible instead of quietly
        # lowering the threshold.
        checks = regression_checks(FIXTURE)
        must = next(item for item in checks if item.get("must_surface"))
        self.assertEqual(must["profile"], "global-core")
        self.assertEqual(must["must_surface"], "Focused | Software Engineer (f/m/d)")
        self.assertEqual(must["min_score"], 35)
        config = scoring_config("global-core", path=FIXTURE)
        score, matches, flags = score_job(_job(must["must_surface"], FOCUSED_DESC), config)
        self.assertEqual(score, 19)
        self.assertLess(score, must["min_score"])
        self.assertIn("react", matches)
        self.assertIn("typescript", matches)
        self.assertEqual(flags, [])

    def test_every_must_not_surface_job_matches_a_real_dealbreaker(self):
        checks = regression_checks(FIXTURE)
        blocked = next(item for item in checks if item.get("must_not_surface"))
        phrases = {
            "Defense Unicorns | Forward Deployed Engineer (FDE) C-UAS":
                "requires u.s. citizenship and an active ts/sci clearance",
            "Taktile | People Ops Intern": "people ops",
            "Circuithub | Software Engineer, Operations Research": "operations research",
        }
        self.assertEqual(list(phrases), blocked["must_not_surface"])
        config = scoring_config("global-core", path=FIXTURE)
        for label, desc in phrases.items():
            job = _job(label, desc)
            score, _matches, flags = score_job(job, config)
            # Each exclusion must come from a real dealbreaker hit, not from
            # the minimum-score threshold.
            self.assertTrue(flags, label)
            self.assertLess(score, 0, label)
            self.assertFalse(passes_filters(job, config, "balanced"), label)


class PipelineStartTests(unittest.TestCase):
    def test_a_second_global_click_prints_that_it_was_skipped(self):
        import run

        previous = run._pipeline_running
        run._pipeline_running = True
        try:
            with mock.patch("builtins.print") as printed:
                started = run._start_pipeline("global")
        finally:
            run._pipeline_running = previous
        self.assertFalse(started)
        printed.assert_called_with(
            "Global run skipped; a scrape is already in progress.",
            flush=True,
        )
