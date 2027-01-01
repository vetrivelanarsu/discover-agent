import json
import unittest
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
import psycopg
from google import genai
from google.genai import types
from pydantic import ValidationError

from headlines import HeadlineDraft
from rerank import MAX_PROMPT_CHARS, MODEL, RequestBudget
from reviewer import (
    MAX_LINK_CHARS, MAX_OUTPUT_TOKENS, MAX_REASON_CHARS, MAX_SOURCE_CHARS,
    ArticleEvidence, ReviewDecision, ReviewInput, ReviewLink, ReviewResponse,
    build_prompt, check_suggestions, main, review_article, review_suggestions,
)
from tagger import load_vocabulary


SOURCE = ArticleEvidence(
    id=60, title="Council plans winter support",
    body="The council proposes a £150,000 winter support scheme. Councillors will vote on Thursday.",
)
TARGET = ArticleEvidence(
    id=42, title="Help with food costs", body="The scheme helps eligible families pay for food.",
)
HEADLINE = "Council proposes £150,000 winter support scheme"


def link(article_id=42, classification="explainer", usefulness=3):
    return ReviewLink(id=article_id, classification=classification, usefulness=usefulness)


def submission(**kwargs):
    return ReviewInput(article_id=SOURCE.id, **kwargs)


def decision(suggestion_id="headline-1", verdict="accept", reason="The source describes a proposal."):
    return ReviewDecision(suggestion_id=suggestion_id, verdict=verdict, reason=reason)


def client_returning(decisions):
    client = Mock()
    client.models.generate_content.return_value = types.GenerateContentResponse(
        parsed=ReviewResponse(decisions=decisions),
    )
    return client


class ReviewSchemaTests(unittest.TestCase):
    def test_input_accepts_empty_and_partial_batches(self):
        self.assertEqual(submission().headlines, [])
        self.assertEqual(submission(tags=["energy"]).tags, ["energy"])

    def test_input_rejects_unknown_fields_wrong_types_and_excess_items(self):
        for fields in (
            {"headines": []}, {"headlines": [HEADLINE]}, {"tags": [True]},
            {"tags": ["energy"] * 4}, {"headlines": [{"text": HEADLINE}] * 4},
            {"links": [link().model_dump()] * 4},
            {"links": [{"id": True, "classification": "explainer", "usefulness": 3}]},
            {"links": [{"id": 42, "classification": "explainer", "usefulness": 6}]},
            {"links": [{"id": 42, "classification": "unknown", "usefulness": 3}]},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                ReviewInput.model_validate({"article_id": 60, **fields})

    def test_decisions_require_valid_verdicts_and_specific_bounded_text(self):
        for fields in (
            {"verdict": "maybe"}, {"reason": ""}, {"reason": " \n"},
            {"reason": "x" * (MAX_REASON_CHARS + 1)}, {"reason": 123},
            {"suggestion_id": ""},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                ReviewDecision.model_validate({**decision().model_dump(), **fields})


class ReviewCodeChecksTests(unittest.TestCase):
    def check(self, batch, targets=None):
        return check_suggestions(batch, targets or {42: TARGET}, load_vocabulary())

    def test_headline_style_and_duplicates_match_existing_checks(self):
        items = self.check(submission(headlines=[
            HeadlineDraft(text=HEADLINE), HeadlineDraft(text=HEADLINE + "."),
            HeadlineDraft(text="COUNCIL APPROVES FUNDING!"),
        ]))
        self.assertEqual(items[0].status, "unreviewed")
        self.assertIn("Duplicate", items[1].reasons[0])
        self.assertTrue(any("sentence case" in reason for reason in items[2].reasons))
        self.assertTrue(any("Exclamation" in reason for reason in items[2].reasons))
        self.assertEqual(items[2].suggestion, "COUNCIL APPROVES FUNDING!")

    def test_invalid_headline_does_not_block_valid_variant(self):
        items = self.check(submission(headlines=[
            HeadlineDraft(text="Council votes!"), HeadlineDraft(text="Council votes"),
        ]))
        self.assertEqual([item.status for item in items], ["rejected", "unreviewed"])

    def test_tags_require_exact_membership_and_uniqueness(self):
        items = self.check(submission(tags=["Energy", "energy", "energy"]))
        self.assertEqual([item.status for item in items], ["rejected", "unreviewed", "rejected"])
        self.assertIn("exact key", items[0].reasons[0])
        self.assertIn("Duplicate", items[2].reasons[0])

    def test_links_reject_self_missing_and_duplicate_targets(self):
        items = self.check(submission(links=[link(60), link(), link()]))
        self.assertTrue(any("itself" in reason for reason in items[0].reasons))
        self.assertEqual(items[1].status, "unreviewed")
        self.assertIn("Duplicate", items[2].reasons[0])
        missing = self.check(submission(links=[link(999)]))[0]
        self.assertIn("missing", missing.reasons[0])

    def test_links_reject_missing_body_and_mismatched_evidence_ids(self):
        for target in (TARGET.model_copy(update={"body": " "}), TARGET.model_copy(update={"id": 43})):
            with self.subTest(target=target):
                item = self.check(submission(links=[link()]), {42: target})[0]
                self.assertEqual(item.status, "rejected")
                self.assertIn("evidence", item.reasons[0])

    def test_existing_usefulness_floors_and_not_useful_are_enforced(self):
        for category in ("same_story", "related", "explainer"):
            with self.subTest(category=category):
                self.assertEqual(self.check(submission(links=[link(classification=category)]))[0].status, "unreviewed")
                item = self.check(submission(links=[link(classification=category, usefulness=2)]))[0]
                self.assertIn("floor of 3", item.reasons[0])
        item = self.check(submission(links=[link(classification="not_useful", usefulness=5)]))[0]
        self.assertIn("not useful", item.reasons[0])

    def test_link_category_limits_are_checked_before_model_review(self):
        targets = {i: TARGET.model_copy(update={"id": i}) for i in (42, 43, 44)}
        items = self.check(submission(links=[link(i, "same_story") for i in targets]), targets)
        self.assertEqual([item.status for item in items], ["unreviewed", "unreviewed", "rejected"])
        self.assertIn("two same-story", items[2].reasons[0])
        items = self.check(submission(links=[link(42, "related"), link(43, "explainer")]), targets)
        self.assertEqual(items[1].status, "rejected")
        self.assertIn("one related or explainer", items[1].reasons[0])

    def test_empty_and_entirely_rejected_batches_use_no_model_request(self):
        for batch in (submission(), submission(tags=["sports", "Energy"])):
            with self.subTest(batch=batch):
                client = Mock()
                result = review_suggestions(client, batch, SOURCE, {})
                self.assertEqual(result.status, "complete")
                self.assertEqual(result.requests, 0)
                self.assertIsNone(result.model)
                self.assertEqual(result.token_usage, {})
                client.models.generate_content.assert_not_called()


class ReviewInputTests(unittest.TestCase):
    def test_prompt_only_contains_pending_items_and_their_evidence(self):
        batch = submission(headlines=[HeadlineDraft(text=HEADLINE)], tags=["sports"], links=[link()])
        items = check_suggestions(batch, {42: TARGET}, load_vocabulary())
        pending = [item for item in items if item.status == "unreviewed"]
        prompt = build_prompt(SOURCE, pending, {42: TARGET}, load_vocabulary())
        self.assertIn(TARGET.body, prompt)
        self.assertIn('"suggestion_id": "headline-1"', prompt)
        self.assertNotIn('"suggestion_id": "tag-1"', prompt)
        self.assertNotIn('"sports"', prompt)
        self.assertNotIn(load_vocabulary()["energy"], prompt)

    def test_full_batch_fits_and_truncation_is_explicit(self):
        source = SOURCE.model_copy(update={"body": "A" * MAX_SOURCE_CHARS + "OMITTED_SOURCE"})
        targets = {
            i: TARGET.model_copy(update={"id": i, "body": "B" * MAX_LINK_CHARS + "OMITTED_LINK"})
            for i in (42, 43, 44)
        }
        batch = submission(
            headlines=[HeadlineDraft(text=f"Council considers funding option {i}") for i in range(3)],
            tags=["public-policy", "personal-finance", "pensions"],
            links=[link(42, "same_story"), link(43, "same_story"), link(44, "explainer")],
        )
        pending = check_suggestions(batch, targets, load_vocabulary())
        prompt = build_prompt(source, pending, targets, load_vocabulary())
        self.assertLessEqual(len(prompt), MAX_PROMPT_CHARS)
        self.assertNotIn("OMITTED_", prompt)
        self.assertEqual(prompt.count('"body_truncated": true'), 4)
        self.assertIn(load_vocabulary()["energy"], prompt)
        client = client_returning([decision(item.suggestion_id) for item in pending])
        result = review_suggestions(client, batch, source, targets)
        self.assertEqual(result.status, "complete")
        self.assertEqual(len(result.items), 9)
        self.assertTrue(result.source_excerpt.body_truncated)
        self.assertEqual(result.source_excerpt.body_chars, MAX_SOURCE_CHARS)
        self.assertTrue(all(info.body_truncated for info in result.link_excerpts))

    def test_invalid_source_or_prompt_keeps_items_unreviewed_without_a_call(self):
        for updates in ({"body": " "}, {"title": "x" * MAX_PROMPT_CHARS}):
            with self.subTest(updates=list(updates)):
                client = Mock()
                budget = RequestBudget(max_requests=1)
                result = review_suggestions(
                    client, submission(tags=["energy", "sports"]), SOURCE.model_copy(update=updates), {}, budget=budget,
                )
                self.assertEqual(result.status, "incomplete")
                self.assertEqual([item.status for item in result.items], ["unreviewed", "rejected"])
                self.assertEqual(result.requests, 0)
                self.assertEqual(budget.used, 0)
                client.models.generate_content.assert_not_called()

    def test_mismatched_source_id_fails_before_generation(self):
        client = Mock()
        with self.assertRaisesRegex(ValueError, "does not match"):
            review_suggestions(client, submission(tags=["energy"]), SOURCE.model_copy(update={"id": 61}), {})
        client.models.generate_content.assert_not_called()

    def test_article_content_remains_json_data(self):
        source = SOURCE.model_copy(update={"title": 'A "title"', "body": "{review_data} is source text"})
        items = check_suggestions(submission(tags=["energy"]), {}, load_vocabulary())
        prompt = build_prompt(source, items, {}, load_vocabulary())
        self.assertIn('A \\"title\\"', prompt)
        self.assertIn("{review_data} is source text", prompt)

    def test_database_reads_source_and_targets_in_two_parameterised_queries(self):
        conn, client = Mock(), Mock()
        conn.execute.return_value.fetchone.return_value = (60, SOURCE.title, SOURCE.body)
        conn.execute.return_value.fetchall.return_value = [(42, TARGET.title, TARGET.body)]
        batch = submission(links=[link(), link(), link(60)])
        with patch("reviewer.review_suggestions") as review:
            review_article(conn, client, batch, model="explicit-model")
        self.assertEqual(conn.execute.call_args_list[0].args, (
            "select id, title, body from articles where id = %s", (60,),
        ))
        self.assertEqual(conn.execute.call_args_list[1].args, (
            "select id, title, body from articles where id = any(%s)", ([42],),
        ))
        self.assertEqual(conn.execute.call_count, 2)
        self.assertEqual(review.call_args.args[2], SOURCE)
        self.assertEqual(review.call_args.args[3], {42: TARGET})
        self.assertEqual(review.call_args.kwargs["model"], "explicit-model")

    def test_missing_source_never_reaches_the_model(self):
        conn, client = Mock(), Mock()
        conn.execute.return_value.fetchone.return_value = None
        with self.assertRaisesRegex(ValueError, "No article"):
            review_article(conn, client, submission(tags=["energy"]))
        client.models.generate_content.assert_not_called()


class ReviewGenerationTests(unittest.TestCase):
    def call_with_transport(self, handler, batch=None):
        with genai.Client(api_key="test-key", http_options=types.HttpOptions(
            client_args={"transport": httpx.MockTransport(handler)},
            retry_options=types.HttpRetryOptions(attempts=5),
        )) as client:
            return review_suggestions(
                client, batch or submission(headlines=[HeadlineDraft(text=HEADLINE)]), SOURCE, {42: TARGET},
            )

    def test_sdk_caps_usage_and_all_three_suggestion_types(self):
        requests = []
        batch = submission(headlines=[HeadlineDraft(text=HEADLINE)], tags=["energy"], links=[link()])
        decisions = [
            decision("headline-1"),
            decision("tag-1", "reject", "The article does not discuss energy as a substantial subject."),
            decision("link-1", "accept", "The target explains another source of household support."),
        ]

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={
                "candidates": [{
                    "content": {"role": "model", "parts": [{"text": ReviewResponse(decisions=decisions).model_dump_json()}]},
                    "finishReason": "STOP",
                }],
                "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 100, "totalTokenCount": 1100},
            })

        result = self.call_with_transport(handle, batch)
        self.assertEqual(result.status, "complete")
        self.assertIsNone(result.error)
        self.assertEqual([item.status for item in result.items], ["accepted", "rejected", "accepted"])
        self.assertTrue(all(item.reviewed_by == "model" for item in result.items))
        self.assertEqual(result.items[0].suggestion, HEADLINE)
        self.assertEqual(result.items[2].suggestion, link())
        self.assertEqual(len(requests), 1)
        self.assertEqual(result.requests, 1)
        self.assertEqual(result.model, MODEL)
        self.assertEqual(result.prompt_version, "reviewer_v1")
        self.assertEqual(result.vocabulary_version, "tag_vocabulary_v1")
        self.assertEqual(result.token_usage["total_token_count"], 1100)
        self.assertIsNone(result.token_usage["thoughts_token_count"])
        config = json.loads(requests[0].content)["generationConfig"]
        self.assertEqual(config["maxOutputTokens"], MAX_OUTPUT_TOKENS)
        self.assertEqual(config["responseMimeType"], "application/json")
        thinking = config["thinkingConfig"]
        self.assertEqual(thinking.get("thinkingLevel", thinking.get("thinking_level")), "MINIMAL")

    def test_http_errors_preserve_code_rejections_and_never_retry(self):
        for status in (429, 503, 504):
            requests = []

            def handle(request, *, record_request=requests.append, status=status):
                record_request(request)
                return httpx.Response(status, json={"error": {"code": status, "message": "private-api-detail"}})

            with self.subTest(status=status):
                result = self.call_with_transport(handle, submission(tags=["energy", "sports"]))
                self.assertEqual(len(requests), 1)
                self.assertEqual(result.requests, 1)
                self.assertEqual(result.status, "incomplete")
                self.assertEqual([item.status for item in result.items], ["unreviewed", "rejected"])
                self.assertEqual(result.items[1].reviewed_by, "code")
                self.assertNotIn("private-api-detail", result.model_dump_json())
                self.assertTrue(all(value is None for value in result.token_usage.values()))

    def test_timeout_preserves_unreviewed_status_without_retry(self):
        requests = []

        def handle(request):
            requests.append(request)
            raise httpx.ReadTimeout("private-connection-detail", request=request)

        result = self.call_with_transport(handle)
        self.assertEqual(len(requests), 1)
        self.assertEqual(result.status, "incomplete")
        self.assertEqual(result.items[0].status, "unreviewed")
        self.assertNotIn("private-connection-detail", result.model_dump_json())

    def test_decision_coverage_is_atomic_and_cannot_override_code_rejections(self):
        for decisions in (
            [], [decision(), decision()], [decision("unknown")],
            [decision(), decision("tag-1")],
        ):
            with self.subTest(decisions=decisions):
                client = client_returning(decisions)
                batch = submission(headlines=[HeadlineDraft(text=HEADLINE)], tags=["sports"])
                result = review_suggestions(client, batch, SOURCE, {})
                self.assertEqual(result.status, "incomplete")
                self.assertEqual([item.status for item in result.items], ["unreviewed", "rejected"])
                self.assertIn("exact key", result.items[1].reasons[0])
                client.models.generate_content.assert_called_once()

    def test_decisions_match_ids_even_when_reordered(self):
        client = client_returning([decision("tag-1", "reject"), decision("headline-1")])
        result = review_suggestions(
            client, submission(headlines=[HeadlineDraft(text=HEADLINE)], tags=["energy"]), SOURCE, {},
        )
        self.assertEqual([item.status for item in result.items], ["accepted", "rejected"])

    def test_malformed_empty_and_truncated_responses_never_accept(self):
        responses = [types.GenerateContentResponse()]
        for finish in ("MAX_TOKENS", "SAFETY"):
            responses.append(types.GenerateContentResponse(
                parsed=ReviewResponse(decisions=[decision()]),
                candidates=[types.Candidate(finish_reason=finish)],
                usage_metadata=types.GenerateContentResponseUsageMetadata(total_token_count=123),
            ))
        for text in ('{', '{"decisions": []}', json.dumps({"decisions": [{**decision().model_dump(), "reason": " "}]})):
            responses.append(types.GenerateContentResponse(candidates=[types.Candidate(
                content=types.Content(parts=[types.Part(text=text)]), finish_reason="STOP",
            )]))
        for response in responses:
            with self.subTest(response=response):
                client = Mock()
                client.models.generate_content.return_value = response
                result = review_suggestions(client, submission(headlines=[HeadlineDraft(text=HEADLINE)]), SOURCE, {})
                self.assertEqual(result.status, "incomplete")
                self.assertEqual(result.items[0].status, "unreviewed")
                if response.usage_metadata:
                    self.assertEqual(result.token_usage["total_token_count"], 123)
                client.models.generate_content.assert_called_once()

    def test_exhausted_budget_records_zero_requests_and_preserves_code_checks(self):
        client = Mock()
        result = review_suggestions(
            client, submission(tags=["energy", "sports"]), SOURCE, {},
            budget=RequestBudget(max_requests=1, used=1),
        )
        self.assertEqual(result.requests, 0)
        self.assertEqual(result.status, "incomplete")
        self.assertIn("budget exhausted", result.error)
        self.assertEqual([item.status for item in result.items], ["unreviewed", "rejected"])
        client.models.generate_content.assert_not_called()


class ReviewCliTests(unittest.TestCase):
    def test_cli_saves_incomplete_result_and_exits_nonzero_without_regeneration(self):
        batch = submission(tags=["energy", "sports"])
        result = review_suggestions(
            Mock(), batch, SOURCE, {}, budget=RequestBudget(max_requests=0),
        )
        with TemporaryDirectory() as directory:
            input_path = Path(directory) / "input.json"
            input_path.write_text(batch.model_dump_json(), encoding="utf-8")
            output_path = Path(directory) / "nested" / "result.json"
            with (
                patch("sys.argv", ["reviewer.py", str(input_path), "--output", str(output_path)]),
                patch("reviewer.load_dotenv"),
                patch.dict("os.environ", DATABASE_URL="test", GEMINI_API_KEY="test"),
                patch("reviewer.psycopg.connect"),
                patch("reviewer.genai.Client"),
                patch("reviewer.review_article", return_value=result) as review,
                patch("sys.stdout", new_callable=StringIO),
                self.assertRaises(SystemExit) as stopped,
            ):
                main()
            self.assertEqual(stopped.exception.code, 1)
            saved = json.loads(output_path.read_text())
            self.assertEqual(saved["status"], "incomplete")
            self.assertEqual([item["status"] for item in saved["items"]], ["unreviewed", "rejected"])
            review.assert_called_once()

    def test_invalid_input_fails_before_opening_clients(self):
        with TemporaryDirectory() as directory:
            input_path = Path(directory) / "input.json"
            input_path.write_text('{"article_id": 60, "tags": [123]}', encoding="utf-8")
            with (
                patch("sys.argv", ["reviewer.py", str(input_path)]),
                patch("reviewer.psycopg.connect") as database,
                patch("reviewer.genai.Client") as client,
                patch("sys.stderr", new_callable=StringIO),
                self.assertRaises(SystemExit),
            ):
                main()
            database.assert_not_called()
            client.assert_not_called()

    def test_database_errors_suppress_connection_details(self):
        with TemporaryDirectory() as directory:
            input_path = Path(directory) / "input.json"
            input_path.write_text(submission().model_dump_json(), encoding="utf-8")
            with (
                patch("sys.argv", ["reviewer.py", str(input_path)]),
                patch("reviewer.load_dotenv"),
                patch.dict("os.environ", DATABASE_URL="test", GEMINI_API_KEY="test"),
                patch("reviewer.psycopg.connect", side_effect=psycopg.OperationalError("private-connection-detail")),
                patch("sys.stderr", new_callable=StringIO) as output,
                self.assertRaises(SystemExit),
            ):
                main()
            self.assertNotIn("private-connection-detail", output.getvalue())


if __name__ == "__main__":
    unittest.main()
