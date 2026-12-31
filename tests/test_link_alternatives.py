import json
import unittest
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from eval_links import CASES_PATH, evaluate_run_data, main, score


class AlternativeLinkTests(unittest.TestCase):
    def setUp(self):
        self.case = json.loads(CASES_PATH.read_text(encoding="utf-8"))["57"]

    def test_either_editorial_alternative_fulfils_all_three_requirements(self):
        for alternative in (9, 15):
            with self.subTest(alternative=alternative):
                result = score([59, 58, alternative], self.case)
                self.assertEqual(result["should_link"], 3)
                self.assertEqual(result["missed"], 0)
                self.assertEqual(result["acceptable"], 0)
                self.assertEqual(result["should_reject"], 0)

    def test_returning_both_alternatives_only_fulfils_one_requirement(self):
        result = score([59, 58, 9, 15], self.case)
        self.assertEqual(result["should_link"], 3)
        self.assertEqual(result["missed"], 0)

    def test_alternatives_cannot_replace_a_missing_same_story_link(self):
        result = score([59, 9, 15], self.case)
        self.assertEqual(result["should_link"], 2)
        self.assertEqual(result["missed"], 1)

    def test_acceptable_background_does_not_fulfil_the_alternative_group(self):
        result = score([59, 58, 26], self.case)
        self.assertEqual(result["should_link"], 2)
        self.assertEqual(result["acceptable"], 1)
        self.assertEqual(result["missed"], 1)

    def test_missing_both_alternatives_counts_as_one_missed_requirement(self):
        result = score([], self.case)
        self.assertEqual(result["should_link"], 0)
        self.assertEqual(result["missed"], 3)

    def test_rejected_candidate_is_still_penalized(self):
        result = score([59, 58, 43], self.case)
        self.assertEqual(result["should_reject"], 1)
        self.assertEqual(result["missed"], 1)

    def test_duplicate_selections_do_not_earn_extra_credit(self):
        self.assertEqual(score([59, 58, 9, 9], self.case), score([59, 58, 9], self.case))

    def test_cases_without_groups_keep_their_existing_scores(self):
        case = {"should_link": [1, 16, 2], "acceptable": [43], "should_reject": [56]}
        self.assertEqual(score([1, 16, 43, 56], case), {
            "should_link": 2, "acceptable": 1, "should_reject": 1, "missed": 1,
            "expect_none_pass": 0, "expect_none_fail": 0,
        })

    def test_multiple_groups_are_independent_requirements(self):
        case = {"should_link_one_of": [[9, 15], [21, 20]]}
        self.assertEqual(score([9, 15], case)["missed"], 1)
        self.assertEqual(score([9, 21], case)["should_link"], 2)

    def test_empty_or_overlapping_groups_cannot_inflate_scores(self):
        invalid_cases = [
            {"should_link_one_of": [[]]},
            {"should_link_one_of": [[9, 9]]},
            {"should_link_one_of": [[9, 15], [15, 21]]},
            *[
                {label: [9], "should_link_one_of": [[9, 15]]}
                for label in ("should_link", "acceptable", "should_reject")
            ],
        ]
        for case in invalid_cases:
            with self.subTest(case=case), self.assertRaises(ValueError):
                score([9, 15], case)


class CurrentLabelsReplayTests(unittest.TestCase):
    def test_cli_rescores_offline_only_when_requested_and_keeps_saved_labels(self):
        fixture = Path(__file__).parent / "fixtures" / "eval_replay_run.json"
        data = json.loads(fixture.read_text(encoding="utf-8"))
        data["cases"]["1"]["case"] = {
            "should_link": [11], "acceptable": [10], "should_reject": [12],
        }
        updated = {"1": {"should_link_one_of": [[10, 11]], "should_reject": [12]}}
        with TemporaryDirectory() as directory:
            saved_path = Path(directory) / "saved.json"
            cases_path = Path(directory) / "cases.json"
            saved_text = json.dumps(data)
            saved_path.write_text(saved_text, encoding="utf-8")
            cases_path.write_text(json.dumps(updated), encoding="utf-8")

            for use_current, expected in (
                (False, ["0.00", "1.00", "0.00", "1.00"]),
                (True, ["1.00", "0.00", "0.00", "0.00"]),
            ):
                arguments = ["eval_links.py", "--replay", str(saved_path)]
                if use_current:
                    arguments.append("--use-current-cases")
                with (
                    self.subTest(use_current=use_current),
                    patch("sys.argv", arguments),
                    patch("eval_links.CASES_PATH", cases_path),
                    patch("eval_links.genai.Client", side_effect=AssertionError("Live call")),
                    patch("eval_links.psycopg.connect", side_effect=AssertionError("Database call")),
                    patch("eval_links.print_table") as table,
                    patch("sys.stdout", new_callable=StringIO) as output,
                ):
                    main()
                reranker_row = table.call_args_list[0].args[1][1]
                self.assertEqual(reranker_row[5:], expected)
                if use_current:
                    self.assertIn("Using current golden labels", output.getvalue())
                    watched_ids = {row[1] for row in table.call_args_list[-1].args[1]}
                    self.assertTrue({"10", "11"}.issubset(watched_ids))
                else:
                    self.assertIn("stored in the saved evaluation", output.getvalue())
                self.assertEqual(saved_path.read_text(encoding="utf-8"), saved_text)

    def test_current_labels_flag_requires_replay_before_any_live_call(self):
        with (
            patch("sys.argv", ["eval_links.py", "--use-current-cases"]),
            patch("eval_links.collect_live_run_data", side_effect=AssertionError("Live call")),
            patch("sys.stderr", new_callable=StringIO),
            self.assertRaises(SystemExit) as error,
        ):
            main()
        self.assertEqual(error.exception.code, 2)

    def test_missing_current_case_is_reported_before_evaluation(self):
        data = {"cases": {"57": {"case": {}}}}
        with self.assertRaisesRegex(ValueError, "missing saved cases"):
            evaluate_run_data(data, current_cases={})


if __name__ == "__main__":
    unittest.main()
