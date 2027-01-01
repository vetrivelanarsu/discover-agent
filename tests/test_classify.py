import json
import unittest
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
from google import genai
from google.genai import errors, types
from pydantic import ValidationError

from classify import (
    MAX_BODY_CHARS, MAX_OUTPUT_TOKENS, MAX_REASON_CHARS, ClassificationError, ClassificationFailure,
    ClassificationResponse, build_prompt, classify_article, main,
)
from rerank import MAX_PROMPT_CHARS, MODEL, RequestBudget


TITLE = "Council considers winter support"
BODY = "The council proposes renewing its winter support scheme. Councillors will vote this week."


class ClassificationTests(unittest.TestCase):
    def call_with_transport(self, handler):
        with genai.Client(api_key="test-key", http_options=types.HttpOptions(
            client_args={"transport": httpx.MockTransport(handler)},
            retry_options=types.HttpRetryOptions(attempts=5),
        )) as client:
            return classify_article(client, 60, TITLE, BODY)

    def test_schema_allows_only_the_four_formats_and_a_bounded_reason(self):
        for article_type in ("breaking", "explainer", "long_form", "standard"):
            self.assertEqual(ClassificationResponse(article_type=article_type, reason="Source format.").article_type, article_type)
        for article_type, reason in (
            ("unknown", "Source format."), ("standard", ""), ("standard", " \n"),
            ("standard", "x" * (MAX_REASON_CHARS + 1)), ("standard", 123),
        ):
            with self.subTest(article_type=article_type, reason=reason), self.assertRaises(ValidationError):
                ClassificationResponse(article_type=article_type, reason=reason)

    def test_prompt_preserves_data_and_explicit_truncation(self):
        prompt = build_prompt('A "title"', "{article_data}" + "a" * MAX_BODY_CHARS + "OMITTED")
        self.assertIn('{article_data}', prompt)
        self.assertIn('A \\"title\\"', prompt)
        self.assertIn('"body_truncated": true', prompt)
        self.assertNotIn("OMITTED", prompt)
        self.assertLessEqual(len(prompt), MAX_PROMPT_CHARS)

    def test_invalid_input_or_exhausted_budget_never_calls_the_model(self):
        for title, body, budget in (
            (TITLE, " ", RequestBudget(1)),
            ("x" * MAX_PROMPT_CHARS, BODY, RequestBudget(1)),
            (TITLE, BODY, RequestBudget(0)),
        ):
            with self.subTest(title_length=len(title), limit=budget.max_requests):
                client = Mock()
                with self.assertRaises(ValueError):
                    classify_article(client, 60, title, body, budget=budget)
                self.assertEqual(budget.used, 0)
                client.models.generate_content.assert_not_called()

    def test_sdk_caps_parsing_and_usage(self):
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps({"article_type": "standard", "reason": "A council proposal is reported."})}]},
                    "finishReason": "STOP",
                }],
                "usageMetadata": {"promptTokenCount": 200, "candidatesTokenCount": 20, "totalTokenCount": 220},
            })

        result = self.call_with_transport(handle)
        self.assertEqual(len(requests), 1)
        self.assertEqual(result.article_type, "standard")
        self.assertEqual(result.model, MODEL)
        self.assertEqual(result.prompt_version, "classify_v2")
        self.assertEqual(result.requests, 1)
        self.assertEqual(result.token_usage["total_token_count"], 220)
        self.assertFalse(result.body_truncated)
        config = json.loads(requests[0].content)["generationConfig"]
        self.assertEqual(config["maxOutputTokens"], MAX_OUTPUT_TOKENS)
        reason_schema = config["responseSchema"]["properties"]["reason"]
        self.assertEqual(reason_schema.get("maxLength", reason_schema.get("max_length")), MAX_REASON_CHARS)
        thinking = config["thinkingConfig"]
        self.assertEqual(thinking.get("thinkingLevel", thinking.get("thinking_level")), "MINIMAL")

    def test_truncation_metadata_and_missing_usage_are_preserved(self):
        client = Mock()
        client.models.generate_content.return_value = types.GenerateContentResponse(
            parsed=ClassificationResponse(article_type="long_form", reason="Several perspectives are developed."),
        )
        result = classify_article(client, 60, TITLE, "A" * (MAX_BODY_CHARS + 1))
        self.assertTrue(result.body_truncated)
        self.assertEqual(result.body_chars_supplied, MAX_BODY_CHARS)
        self.assertTrue(all(value is None for value in result.token_usage.values()))

    def test_errors_do_not_retry_or_substitute_standard(self):
        for status in (429, 503, 504):
            requests = []

            def handle(request, *, record_request=requests.append, status=status):
                record_request(request)
                return httpx.Response(status, json={"error": {"code": status, "message": "Test failure"}})

            with self.subTest(status=status), self.assertRaises(errors.APIError):
                self.call_with_transport(handle)
            self.assertEqual(len(requests), 1)

    def test_timeout_uses_one_attempt(self):
        requests = []

        def handle(request):
            requests.append(request)
            raise httpx.ReadTimeout("Test timeout", request=request)

        with self.assertRaises(httpx.ReadTimeout):
            self.call_with_transport(handle)
        self.assertEqual(len(requests), 1)

    def test_invalid_empty_or_truncated_responses_do_not_regenerate(self):
        responses = [types.GenerateContentResponse()]
        for finish in ("MAX_TOKENS", "SAFETY"):
            responses.append(types.GenerateContentResponse(candidates=[types.Candidate(finish_reason=finish)]))
        for text in ('{', '{"article_type": "unknown", "reason": "Test"}'):
            responses.append(types.GenerateContentResponse(candidates=[types.Candidate(
                content=types.Content(parts=[types.Part(text=text)]), finish_reason="STOP",
            )]))
        for response in responses:
            with self.subTest(response=response):
                client = Mock()
                client.models.generate_content.return_value = response
                with self.assertRaises(ValueError):
                    classify_article(client, 60, TITLE, BODY)
                client.models.generate_content.assert_called_once()

    def test_invalid_sdk_response_preserves_usage_and_safe_field_errors(self):
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={
                "candidates": [{
                    "content": {"parts": [{"text": json.dumps({
                        "article_type": "private-key-value", "reason": "x" * (MAX_REASON_CHARS + 1),
                    })}]},
                    "finishReason": "STOP",
                }],
                "usageMetadata": {"promptTokenCount": 200, "candidatesTokenCount": 20, "totalTokenCount": 220},
            })

        with self.assertRaises(ClassificationError) as caught:
            self.call_with_transport(handle)
        failure = caught.exception.failure
        self.assertEqual(len(requests), 1)
        self.assertEqual(failure.phase, "response_validation")
        self.assertEqual(failure.finish_reason, "STOP")
        self.assertEqual(failure.token_usage["total_token_count"], 220)
        self.assertEqual(failure.reason_chars, MAX_REASON_CHARS + 1)
        self.assertEqual([(issue.field, issue.code) for issue in failure.issues], [
            ("article_type", "literal_error"), ("reason", "string_too_long"),
        ])
        self.assertNotIn("private-key-value", failure.model_dump_json())

    def test_169_character_reason_regression_and_new_limit(self):
        # The live v1 failure had a valid type and a 169-character reason.
        # Use synthetic text of that length; the original response was not saved.
        for length in (169, MAX_REASON_CHARS):
            requests = []
            reason = "A routine council report. " + "x" * (length - len("A routine council report. "))

            def handle(request, *, reason=reason, record_request=requests.append):
                record_request(request)
                return httpx.Response(200, json={
                    "candidates": [{"content": {"parts": [{"text": json.dumps({
                        "article_type": "standard", "reason": reason,
                    })}]}, "finishReason": "STOP"}],
                })

            with self.subTest(length=length):
                result = self.call_with_transport(handle)
                self.assertEqual(result.article_type, "standard")
                self.assertEqual(result.reason, reason)
                self.assertEqual(len(result.reason), length)
                self.assertEqual(len(requests), 1)

    def test_diagnostics_never_include_invalid_values_or_exception_context(self):
        for text in (
            "malformed-json-with-private-key-value",
            json.dumps({"article_type": "standard", "reason": {"DATABASE_URL": "private-key-value"}}),
            json.dumps({"private-key-value": "private-key-value"}),
        ):
            with self.subTest(text=text):
                client = Mock()
                client.models.generate_content.return_value = types.GenerateContentResponse(candidates=[types.Candidate(
                    content=types.Content(parts=[types.Part(text=text)]), finish_reason="STOP",
                )])
                with self.assertRaises(ClassificationError) as caught:
                    classify_article(client, 60, TITLE, BODY)
                failure = caught.exception.failure
                self.assertNotIn("private-key-value", failure.model_dump_json())
                self.assertNotIn("DATABASE_URL", str(caught.exception))
                self.assertEqual(failure.response_chars, len(text))
                self.assertTrue(failure.issues)
                client.models.generate_content.assert_called_once()

    def test_truncated_output_retains_returned_usage(self):
        client = Mock()
        client.models.generate_content.return_value = types.GenerateContentResponse(
            candidates=[types.Candidate(
                content=types.Content(parts=[types.Part(text='{"article_type":')]), finish_reason="MAX_TOKENS",
            )],
            usage_metadata=types.GenerateContentResponseUsageMetadata(total_token_count=256),
        )
        with self.assertRaises(ClassificationError) as caught:
            classify_article(client, 60, TITLE, BODY)
        self.assertEqual(caught.exception.failure.token_usage["total_token_count"], 256)
        self.assertEqual(caught.exception.failure.finish_reason, "MAX_TOKENS")
        self.assertEqual(caught.exception.failure.response_shape, "invalid_json")
        client.models.generate_content.assert_called_once()

    def test_sdk_validation_error_is_distinguished_from_invalid_model_json(self):
        try:
            ClassificationResponse(article_type="private-key-value", reason="A reason.")
        except ValidationError as error:
            client = Mock()
            client.models.generate_content.side_effect = error
        with self.assertRaises(ClassificationError) as caught:
            classify_article(client, 60, TITLE, BODY)
        failure = caught.exception.failure
        self.assertEqual(failure.phase, "sdk_response")
        self.assertEqual(failure.response_shape, "unavailable")
        self.assertTrue(all(value is None for value in failure.token_usage.values()))
        self.assertNotIn("private-key-value", failure.model_dump_json())
        client.models.generate_content.assert_called_once()

    def test_cli_saves_failed_classification_diagnostics_and_exits_nonzero(self):
        client = Mock()
        client.models.generate_content.return_value = types.GenerateContentResponse(candidates=[types.Candidate(
            content=types.Content(parts=[types.Part(text='{"article_type":"private-key-value","reason":"A reason."}')]),
            finish_reason="STOP",
        )], usage_metadata=types.GenerateContentResponseUsageMetadata(total_token_count=220))
        with self.assertRaises(ClassificationError) as caught:
            classify_article(client, 60, TITLE, BODY)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "classification.json"
            with (
                patch("sys.argv", ["classify.py", "60", "--output", str(path)]),
                patch("classify.load_dotenv"),
                patch.dict("os.environ", DATABASE_URL="test", GEMINI_API_KEY="test"),
                patch("classify.psycopg.connect"),
                patch("classify.genai.Client"),
                patch("classify.classify_article", side_effect=caught.exception) as classify,
                patch("sys.stdout", new_callable=StringIO) as output,
                self.assertRaises(SystemExit) as stopped,
            ):
                main()
            self.assertEqual(stopped.exception.code, 1)
            saved = ClassificationFailure.model_validate_json(path.read_text())
            self.assertEqual(saved.token_usage["total_token_count"], 220)
            self.assertEqual(saved.status, "incomplete")
            self.assertIn("article_type (literal_error)", output.getvalue())
            self.assertNotIn("private-key-value", output.getvalue())
            self.assertNotIn("private-key-value", path.read_text())
            classify.assert_called_once()


if __name__ == "__main__":
    unittest.main()
