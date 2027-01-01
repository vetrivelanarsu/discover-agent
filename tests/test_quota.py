import json
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from google import genai
from google.genai import errors, types

from eval_links import collect_live_run_data
from rerank import (
    FALLBACK_MODEL, MAX_OUTPUT_TOKENS, MAX_PROMPT_CHARS, MODEL,
    RequestBudget, RetrievedCandidate, generate_response, rerank_article,
    RerankResult,
)


CANDIDATES = [RetrievedCandidate(id=9, title="Fuel duty", body="Proposal", similarity=0.8)]


class QuotaTests(unittest.TestCase):
    def run_with_responses(self, responses, max_requests=2):
        calls = []

        def handle(request):
            calls.append(request)
            code = responses[len(calls) - 1]
            if code != 200:
                return httpx.Response(code, json={"error": {"code": code, "message": "Test error"}})
            result = {"assessments": [{
                "id": 9, "classification": "related", "usefulness": 4, "reason": "Useful policy context.",
            }]}
            return httpx.Response(200, json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(result)}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 40, "totalTokenCount": 160},
            })

        with (
            genai.Client(api_key="test-key", http_options=types.HttpOptions(
                client_args={"transport": httpx.MockTransport(handle)},
                retry_options=types.HttpRetryOptions(attempts=5),
            )) as client,
            patch("rerank.retrieve_candidates", return_value=("Source", "Body", CANDIDATES)),
            patch("sys.stdout", new_callable=StringIO),
        ):
            try:
                result = rerank_article(None, client, 57, budget=RequestBudget(max_requests, 0))
            except (errors.APIError, ValueError) as exc:
                return calls, exc
        return calls, result

    def test_429_makes_one_http_request_even_with_sdk_retries_enabled(self):
        calls, error = self.run_with_responses([429])
        self.assertIsInstance(error, errors.ClientError)
        self.assertEqual(error.code, 429)
        self.assertEqual(len(calls), 1)

    def test_service_failure_uses_one_fallback_and_preserves_usage(self):
        for code in (503, 504):
            with self.subTest(code=code):
                calls, result = self.run_with_responses([code, 200])
                self.assertEqual(len(calls), 2)
                self.assertIn(MODEL, calls[0].url.path)
                self.assertIn(FALLBACK_MODEL, calls[1].url.path)
                self.assertEqual(result.model, FALLBACK_MODEL)
                self.assertEqual(result.requests, 2)
                self.assertEqual(result.token_usage["total_token_count"], 160)
                for call in calls:
                    config = json.loads(call.content)["generationConfig"]
                    self.assertEqual(config["maxOutputTokens"], MAX_OUTPUT_TOKENS)
                    thinking = config["thinkingConfig"]
                    self.assertEqual(thinking.get("thinkingLevel", thinking.get("thinking_level")), "MINIMAL")

    def test_fallback_quota_error_stops_all_requests(self):
        calls, error = self.run_with_responses([503, 429])
        self.assertEqual(len(calls), 2)
        self.assertEqual(error.code, 429)

    def test_request_budget_counts_failed_primary_and_blocks_fallback(self):
        calls, error = self.run_with_responses([503], max_requests=1)
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(error, ValueError)
        self.assertIn("budget exhausted", str(error))

    def test_nontransient_error_does_not_use_fallback(self):
        calls, error = self.run_with_responses([404])
        self.assertEqual(len(calls), 1)
        self.assertEqual(error.code, 404)

    def test_budget_spaces_request_starts_and_rejects_overflow(self):
        budget = RequestBudget(max_requests=2, interval_seconds=20)
        with patch("rerank.time.monotonic", side_effect=[0, 5, 20]), patch("rerank.time.sleep") as sleep:
            budget.reserve()
            budget.reserve()
            sleep.assert_called_once_with(15)
            with self.assertRaisesRegex(ValueError, "budget exhausted"):
                budget.reserve()
        self.assertEqual(budget.used, 2)

    def test_large_prompt_rejected_before_quota_is_used(self):
        client = Mock()
        budget = RequestBudget()
        with self.assertRaisesRegex(ValueError, "input limit"):
            generate_response(client, MODEL, "x" * (MAX_PROMPT_CHARS + 1), budget)
        client.models.generate_content.assert_not_called()
        self.assertEqual(budget.used, 0)

    def test_truncated_response_is_not_regenerated(self):
        client = Mock()
        client.models.generate_content.return_value = types.GenerateContentResponse(
            candidates=[types.Candidate(finish_reason=types.FinishReason.MAX_TOKENS)],
        )
        with patch("rerank.retrieve_candidates", return_value=("Source", "Body", CANDIDATES)):
            with self.assertRaisesRegex(ValueError, "output token cap"):
                rerank_article(None, client, 57)
        client.models.generate_content.assert_called_once()

    def test_evaluation_budget_checked_before_clients_are_opened(self):
        with patch("eval_links.psycopg.connect") as database, patch("eval_links.genai.Client") as client:
            with self.assertRaisesRegex(ValueError, "exceeding"):
                collect_live_run_data(MODEL, runs=3, max_requests=1)
        database.assert_not_called()
        client.assert_not_called()

    def test_evaluation_saves_completed_runs_and_stops_on_429(self):
        result = RerankResult(requested_model=MODEL, model=MODEL, candidates=[], chosen=[])
        quota_error = errors.ClientError(429, {"error": {"code": 429, "message": "Quota"}})

        def rerank(*_args, budget, **_kwargs):
            budget.interval_seconds = 0
            budget.reserve()
            if budget.used == 2:
                raise quota_error
            return result

        with (
            patch.dict("os.environ", DATABASE_URL="test", GEMINI_API_KEY="test"),
            patch("eval_links.psycopg.connect"),
            patch("eval_links.genai.Client"),
            patch("eval_links.register_vector"),
            patch("eval_links.retrieve_candidates", return_value=("Title", "Body", CANDIDATES)),
            patch("eval_links.rerank_article", side_effect=rerank) as generate,
            patch("eval_links.save_run_file", return_value=Path("incomplete.json")) as save,
            patch("sys.stdout", new_callable=StringIO),
        ):
            with self.assertRaises(errors.ClientError):
                collect_live_run_data(MODEL, runs=3, article_id=57, max_requests=3)
        self.assertEqual(generate.call_count, 2)
        data = save.call_args.args[0]
        self.assertTrue(data["incomplete"])
        self.assertEqual(data["requests_used"], 2)
        self.assertEqual(len(data["cases"]["57"]["runs"]), 1)


if __name__ == "__main__":
    unittest.main()
