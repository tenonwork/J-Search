import unittest
from unittest import mock

from app.job_dashboard import passes_filters, score_job
from app.tier_profiles import profile_by_id, regression_checks, rows_and_weights, scoring_config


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
        profile = profile_by_id("local-core")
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
        rows, weights = rows_and_weights(profile_by_id("local-adjacent"))
        groups = {row["value"]: row["weight_group"] for row in rows}
        self.assertEqual(weights["ai_weight"], 8)
        self.assertEqual(weights["core_weight"], 3)
        self.assertEqual(weights["pos_weight"], 5)
        self.assertEqual(groups["it support"], "ai_skills")
        self.assertEqual(groups["claude"], "pos_skills")
        self.assertEqual(groups["point of sale"], "pos_skills")
        self.assertNotIn("customer support", groups)
        self.assertNotIn("inbound", groups)

    def test_global_core_regression_uses_the_file_names(self):
        checks = regression_checks()
        must = next(item for item in checks if item.get("must_surface"))
        blocked = next(item for item in checks if item.get("must_not_surface"))
        self.assertEqual(must["profile"], "global-core")
        self.assertEqual(must["must_surface"], "Focused | Software Engineer (f/m/d)")
        self.assertEqual(must["min_score"], 35)
        config = scoring_config("global-core")
        score, matches, flags = score_job(_job(must["must_surface"], FOCUSED_DESC), config)
        # Weight 4 on the known skills cannot reach the file's minimum of 35.
        self.assertEqual(score, 19)
        self.assertLess(score, must["min_score"])
        self.assertIn("react", matches)
        self.assertIn("typescript", matches)
        self.assertEqual(flags, [])

        phrases = {
            "Defense Unicorns | Forward Deployed Engineer (FDE) C-UAS":
                "requires u.s. citizenship and an active ts/sci clearance",
            "Taktile | People Ops Intern": "people ops",
            "Circuithub | Software Engineer, Operations Research": "operations research",
        }
        self.assertEqual(list(phrases), blocked["must_not_surface"])
        for label, desc in phrases.items():
            job = _job(label, desc)
            self.assertFalse(
                passes_filters(job, config, "balanced"),
                label,
            )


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
