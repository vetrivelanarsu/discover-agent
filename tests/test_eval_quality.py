"""Synthetic human-evaluation tests; no real editorial labels or services."""

import json
import random
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic import ValidationError

from eval_quality import (
    Rating, blank_ratings, headline_scores, hide_heading, load_ratings, main,
    prepare, read_json, review_summary, score, write_package,
)
from reviewer import ArticleEvidence
from shared_state import RunState


TITLE = "Council considers support"
BODY = TITLE + "\nThe council proposes a support scheme. A vote is due next week."
TARGET = "Families can apply for help with food costs. More details follow."


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def make_fixture(directory):
    """Write reusable synthetic inputs for unit and browser checks."""
    directory = Path(directory)
    source = {"id": 1, "title": TITLE, "body": BODY}
    write_json(directory / "corpus.json", {"articles": [source,
        {"id": 2, "title": "Food support", "body": TARGET}]})
    headline = {"article_id": 1, "source_title": TITLE, "model": "fixture-generator",
        "prompt_version": "headline_v1", "body_chars_supplied": len(BODY), "body_truncated": False,
        "requests": 1, "token_usage": {}, "ready_for_review": [
            {"text": "Council proposes support scheme"}, {"text": "Support scheme awaits council vote"}],
        "rejected": [{"text": "Council approves scheme!", "reasons": ["fixture-code-reason"]}]}
    write_json(directory / "headlines.json", headline)
    review = {"article_id": 1, "source_title": TITLE, "requested_model": "fixture-reviewer",
        "model": "fixture-reviewer", "prompt_version": "reviewer_v1", "vocabulary_version": "tag_vocabulary_v1",
        "status": "complete", "requests": 1, "source_excerpt": {"article_id": 1, "body_chars": len(BODY), "body_truncated": False},
        "link_excerpts": [{"article_id": 2, "body_chars": 25, "body_truncated": True}],
        "items": [
            {"suggestion_id": "h1", "kind": "headline", "suggestion": "Council proposes support scheme", "status": "accepted", "reviewed_by": "model", "reasons": ["fixture-machine-reason"]},
            {"suggestion_id": "h2", "kind": "headline", "suggestion": "Council approves support scheme", "status": "rejected", "reviewed_by": "model", "reasons": ["fixture-machine-reason"]},
            {"suggestion_id": "t1", "kind": "tag", "suggestion": "public-policy", "status": "accepted", "reviewed_by": "model"},
            {"suggestion_id": "l1", "kind": "link", "suggestion": {"id": 2, "classification": "related", "usefulness": 4}, "status": "rejected", "reviewed_by": "model"},
            {"suggestion_id": "code", "kind": "headline", "suggestion": "CLICK THIS!", "status": "rejected", "reviewed_by": "code"},
            {"suggestion_id": "unreviewed", "kind": "tag", "suggestion": "economy"},
        ]}
    write_json(directory / "review.json", review)
    write_json(directory / "golden.json", {"1": {"should_link": [2]}})
    return write_json(directory / "manifest.json", {
        "schema_version": "quality_inputs_v1", "corpus": "corpus.json", "headline_runs": ["headlines.json"],
        "review_runs": [{"path": "review.json", "cohort": "manual_smoke"}],
        "previously_exposed_article_ids": [1], "golden_links": "golden.json"})


class QualityTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.manifest = make_fixture(self.directory)
        self.key = prepare(self.manifest, random.Random(7))

    def change_file(self, name, change):
        path = self.directory / name
        data = read_json(path)
        change(data)
        write_json(path, data)

    def ratings_file(self, section, values=None):
        data = blank_ratings(self.key["packets"][section])
        data["rater"] = "Synthetic test rater"
        if values:
            for row in data["ratings"]:
                row.update(values)
        return write_json(self.directory / f"{section}.json", data)

    def pipeline_file(self, review=True):
        state = RunState(article_id=1, requested_model="fixture-reviewer", source=ArticleEvidence(id=1, title=TITLE, body=BODY),
                         stages={}, request_limit=5, request_interval_seconds=0)
        if review:
            state.review = read_json(self.directory / "review.json")
            state.link_evidence = {2: ArticleEvidence(id=2, title="Food support", body=TARGET)}
        else:
            state.suggestion_history = [{"version_id": "v1", "lineage_id": "h1", "kind": "headline", "agent": "headlines",
                                        "attempt": 0, "suggestion": "Pending headline", "status": "unreviewed"}]
        write_json(self.directory / "pipeline.json", state.model_dump(mode="json"))
        self.change_file("manifest.json", lambda data: data.update(review_runs=[{"path": "pipeline.json", "cohort": "pipeline"}]))

    def test_public_packets_mask_origins_and_machine_verdicts(self):
        public = json.dumps(self.key["packets"])
        for secret in ("fixture-generator", "fixture-reviewer", "fixture-machine-reason", "machine_verdict", "origins", "article_id"):
            self.assertNotIn(secret, public)
        headlines = self.key["packets"]["headlines"]["cases"][0]
        self.assertNotIn("source_title", headlines)
        self.assertTrue(headlines["heading_removed"])
        self.assertNotIn(TITLE, headlines["source_body"])
        self.assertEqual(len(headlines["items"]), 4)
        self.assertEqual(self.key["excluded"], {"code_only": 1, "unreviewed": 1})
        self.assertEqual(len(self.key["packets"]["reviewer"]["cases"][0]["items"]), 4)

    def test_reconstructed_evidence_has_exact_excerpt_and_proposed_link_claims(self):
        case = self.key["packets"]["reviewer"]["cases"][0]
        self.assertIn("reconstructed", case["evidence_note"])
        link = next(item for item in case["items"] if item["kind"] == "link")
        self.assertEqual(link["target"]["body"], TARGET[:25])
        self.assertTrue(link["target"]["truncated"])
        self.assertEqual(link["proposed_category"], "related")
        self.assertEqual(link["proposed_usefulness"], 4)
        self.assertIn("public-policy", self.key["packets"]["reviewer"]["tag_definitions"])

    def test_duplicate_files_and_exact_candidate_texts_do_not_inflate_counts(self):
        duplicate = self.directory / "copy.json"
        duplicate.write_bytes((self.directory / "headlines.json").read_bytes())
        self.change_file("manifest.json", lambda data: data["headline_runs"].extend(["headlines.json", "copy.json"]))
        self.assertEqual(len(prepare(self.manifest)["items"]), 8)
        self.change_file("headlines.json", lambda data: data["ready_for_review"].append({"text": TITLE}))
        self.change_file("manifest.json", lambda data: data.update(headline_runs=["headlines.json"]))
        key = prepare(self.manifest)
        self.assertEqual(len(key["items"]), 8)
        original = next(item for item in key["items"].values() if item.get("origins", [{}])[0].get("origin") == "original")
        self.assertEqual(len(original["origins"]), 2)

    def test_duplicate_reviews_are_counted_once(self):
        self.change_file("manifest.json", lambda data: data["review_runs"].append(data["review_runs"][0]))
        self.assertEqual(len(prepare(self.manifest)["items"]), 8)

    def test_source_title_mismatch_fails_closed(self):
        self.change_file("headlines.json", lambda data: data.update(source_title="Different title"))
        with self.assertRaises(ValueError):
            prepare(self.manifest)

    def test_inconsistent_or_negative_excerpt_lengths_are_rejected(self):
        original = read_json(self.directory / "review.json")
        for count in (-1, 0, len(BODY) - 1, len(BODY) + 1):
            with self.subTest(count=count):
                data = deepcopy(original)
                data["source_excerpt"]["body_chars"] = count
                write_json(self.directory / "review.json", data)
                with self.assertRaises(ValueError):
                    prepare(self.manifest)

    def test_unknown_policy_version_is_not_silently_scored_with_v1_rules(self):
        self.change_file("review.json", lambda data: data.update(prompt_version="reviewer_future"))
        with self.assertRaises(ValueError):
            prepare(self.manifest)

    def test_heading_mask_preserves_text_and_rejects_other_occurrences(self):
        text, removed = hide_heading(ArticleEvidence(id=1, title=TITLE, body="\n" + BODY))
        self.assertTrue(removed)
        self.assertEqual(text, BODY.split("\n", 1)[1])
        with self.assertRaises(ValueError):
            hide_heading(ArticleEvidence(id=1, title=TITLE, body="A paragraph says " + TITLE))

    def test_no_review_is_excluded_and_not_a_rejection(self):
        self.pipeline_file(review=False)
        key = prepare(self.manifest)
        self.assertEqual(key["excluded"], {"unreviewed": 1, "runs_without_review": 1})
        self.assertEqual(key["packets"]["reviewer"]["cases"], [])

    def test_pipeline_review_uses_own_evidence_and_can_qualify_as_unexposed(self):
        self.pipeline_file()
        self.change_file("corpus.json", lambda data: data["articles"][1].update(body="Different corpus body"))
        self.change_file("manifest.json", lambda data: data.update(previously_exposed_article_ids=[]))
        self.key = prepare(self.manifest)
        path = self.ratings_file("reviewer", {"decision": "accept", "familiarity": "new"})
        report = score(self.key, [path])
        self.assertEqual(report["reviewer_unexposed"][0]["items"], 4)
        self.assertEqual(report["reviewer_unexposed"][0]["false_rejections"], 2)
        link = next(item for item in self.key["packets"]["reviewer"]["cases"][0]["items"] if item["kind"] == "link")
        self.assertEqual(link["target"]["body"], TARGET[:25])

    def test_blank_ratings_have_no_accuracy_claims_or_human_golden_prefills(self):
        paths = [self.ratings_file(section) for section in ("headlines", "reviewer")]
        report = score(self.key, paths)
        self.assertEqual(report["status"], "awaiting_ratings")
        self.assertEqual(report["completed_items"], 0)
        self.assertIsNone(report["reviewer_exploratory"][0]["agreement"]["value"])
        self.assertEqual(report["reviewer_exploratory"][0]["unrated"], 4)
        self.assertFalse(report["existing_golden_link_comparisons"][0]["agrees"])
        self.assertEqual(report["headline_unexposed"], [])
        self.assertEqual(report["reviewer_unexposed"], [])

    def test_partial_dimension_and_missing_sections_are_reported(self):
        path = self.ratings_file("headlines", {"clarity": 3})
        report = score(self.key, [path])
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["completed_items"], 0)
        self.assertEqual(report["expected_items"], 8)
        self.assertEqual(report["reviewer_exploratory"][0]["unrated"], 4)

    def test_ratings_require_matching_package_unique_known_ids_and_human_name(self):
        for change in (
            lambda data: data.update(package_id="wrong"),
            lambda data: data["ratings"].append(data["ratings"][0]),
            lambda data: data["ratings"][0].update(item_id="unknown"),
            lambda data: data.update(section="reviewer"),
            lambda data: data.update(rater=" "),
            lambda data: data["ratings"][0].update(decision="accept"),
        ):
            with self.subTest(change=change):
                path = self.ratings_file("headlines", {"accuracy": "supported"})
                self.change_file(path.name, change)
                with self.assertRaises(ValueError):
                    load_ratings(self.key, [path])
        path = self.ratings_file("headlines")
        with self.assertRaises(ValueError):
            load_ratings(self.key, [path, path])

    def test_rating_scores_reject_booleans_strings_out_of_range_and_unknown_fields(self):
        for value in (True, "3", 0, 6, 2.5):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                Rating(item_id="test", clarity=value)
        with self.assertRaises(ValidationError):
            Rating(item_id="test", guessed_label="supported")

    def test_reviewer_confusion_counts_have_correct_denominators(self):
        rows = [({"article_id": 1, "machine_verdict": machine}, Rating(item_id=str(index), decision=human))
                for index, (machine, human) in enumerate([
                    ("rejected", "reject"), ("rejected", "accept"), ("accepted", "reject"),
                    ("accepted", "accept"), ("accepted", "unsure"), ("rejected", None)])]
        result = review_summary(rows)
        for name in ("true_catches", "false_rejections", "missed_problems", "correct_acceptances", "unsure", "unrated"):
            self.assertEqual(result[name], 1)
        for name in ("problem_recall", "rejection_precision", "false_rejection_rate", "agreement"):
            self.assertEqual(result[name]["value"], 0.5)
        self.assertEqual(result["agreement"]["denominator"], 4)
        self.assertEqual(result["source_articles"], 1)

    def test_paired_headline_deltas_weight_articles_not_number_of_candidates(self):
        key = {"items": {}, "cases": {"a": {"article_id": 1}, "b": {"article_id": 2}}}
        ratings = {}
        # Article 1 improves by 4 with three candidates; article 2 falls by 4 with one.
        for case, values in (("a", [1, 5, 5, 5]), ("b", [5, 1])):
            for index, value in enumerate(values):
                identifier = case + str(index)
                origin = {"origin": "original"} if index == 0 else {"origin": "generated", "model": "g", "prompt": "p"}
                key["items"][identifier] = {"section": "headlines", "case_id": case, "origins": [origin]}
                ratings[identifier] = Rating(item_id=identifier, clarity=value)
        generated = next(group for group in headline_scores(key, ratings) if group["origin"] == "generated")
        self.assertEqual(generated["paired_article_mean_difference"]["clarity"], {"n": 2, "mean": 0.0})
        self.assertIsNone(generated["factual_support"]["value"])

    def test_unexposed_headlines_require_whole_case_complete_and_unrecognized(self):
        for case in self.key["cases"].values():
            case["previously_exposed"] = False
        path = self.ratings_file("headlines", {"accuracy": "supported", "clarity": 4, "usefulness": 4, "familiarity": "new"})
        report = score(self.key, [path])
        self.assertEqual(len(report["headline_unexposed"]), 2)
        self.change_file(path.name, lambda data: data["ratings"][0].update(familiarity="seen"))
        self.assertEqual(score(self.key, [path])["headline_unexposed"], [])
        self.change_file(path.name, lambda data: data["ratings"][0].update(familiarity="new", usefulness=None))
        self.assertEqual(score(self.key, [path])["headline_unexposed"], [])

    def test_manual_reconstructed_reviews_do_not_become_primary_with_new_labels(self):
        for case in self.key["cases"].values():
            case["previously_exposed"] = False
        path = self.ratings_file("reviewer", {"decision": "unsure", "familiarity": "new"})
        report = score(self.key, [path])
        self.assertEqual(report["reviewer_unexposed"], [])
        self.assertEqual(report["reviewer_exploratory"][0]["unsure"], 4)
        self.assertIsNone(report["reviewer_exploratory"][0]["problem_recall"]["value"])

    def test_package_html_escapes_script_text_and_refuses_overwrite(self):
        malicious = '</script><script>window.injected=true</script>'
        self.key["packets"]["headlines"]["cases"][0]["items"][0]["text"] = malicious
        target = self.directory / "packet"
        write_package(self.key, target)
        html = (target / "headlines.html").read_text()
        self.assertNotIn(malicious, html)
        self.assertIn('\\u003c/script\\u003e', html)
        self.assertNotIn("fixture-generator", html)
        self.assertNotIn("fixture-machine-reason", html)
        with self.assertRaises(ValueError):
            write_package(self.key, target)
        self.assertEqual((target / "headlines.html").read_text(), html)

    def test_cli_prepare_and_blank_score_are_offline_and_preserve_existing_report(self):
        target = self.directory / "kit"
        with patch("google.genai.Client", side_effect=AssertionError("No model clients")), \
             patch("psycopg.connect", side_effect=AssertionError("No database")), patch("builtins.print"):
            self.assertEqual(main(["prepare", "--manifest", str(self.manifest), "--output", str(target)]), 0)
            report = self.directory / "report.json"
            args = ["score", "--key", str(target / "answer_key.json"), "--ratings", str(target / "headlines_ratings.blank.json"), "--output", str(report)]
            self.assertEqual(main(args), 0)
            self.assertEqual(read_json(report)["status"], "awaiting_ratings")
            self.assertEqual(main(args), 1)
            self.assertEqual(read_json(report)["status"], "awaiting_ratings")


if __name__ == "__main__":
    unittest.main()
