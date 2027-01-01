import json
import unittest
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
import psycopg
from google import genai
from google.genai import errors, types
from pydantic import ValidationError

from rerank import MAX_PROMPT_CHARS, MODEL, RequestBudget
from tagger import (
    MAX_BODY_CHARS, MAX_OUTPUT_TOKENS, TagResponse, build_prompt, check_response,
    generate_tags, load_vocabulary, main, tag_article,
)


TITLE = "Tandridge plans winter support"
BODY = (
    "Tandridge District Council proposes a £150,000 winter support scheme. "
    "Eligible families could receive up to £250. Councillors will vote on Thursday."
)
TAGS = ["public-policy", "personal-finance"]


def client_returning(tags):
    client = Mock()
    client.models.generate_content.return_value = types.GenerateContentResponse(
        parsed=TagResponse(tags=tags),
    )
    return client


class TagChecksTests(unittest.TestCase):
    def test_vocabulary_has_the_approved_keys_and_definitions(self):
        vocabulary = load_vocabulary()
        self.assertEqual(set(vocabulary), {
            "economy", "energy", "transport", "technology", "ai", "personal-finance",
            "pensions", "housing", "employment", "consumer-rights", "health",
            "environment", "agriculture", "retail", "media", "trade", "companies",
            "public-policy",
        })
        self.assertTrue(all(definition.strip() for definition in vocabulary.values()))

    def test_schema_allows_zero_to_three_strings(self):
        for tags in ([], ["energy"], TAGS, TAGS + ["pensions"]):
            with self.subTest(tags=tags):
                self.assertEqual(TagResponse(tags=tags).tags, tags)

    def test_schema_rejects_wrong_shape_type_and_excess_tags(self):
        for payload in (
            {}, {"tags": None}, {"tags": "energy"}, {"tags": [123]},
            {"tags": [True]}, {"tags": [None]}, {"tags": [{"tag": "energy"}]},
            {"tags": ["energy", "transport", "economy", "companies"]},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                TagResponse.model_validate(payload)

    def test_valid_order_is_preserved_and_duplicates_have_reasons(self):
        ready, rejected = check_response(TagResponse(tags=TAGS + [TAGS[0]]), load_vocabulary())
        self.assertEqual(ready, TAGS)
        self.assertEqual(rejected[0].tag, TAGS[0])
        self.assertIn("Duplicate", rejected[0].reasons[0])

    def test_unknown_and_misspelled_tags_are_rejected_without_rewriting(self):
        for tag in ("sports", "Energy", "energy ", "", "personal_finance", "AI"):
            with self.subTest(tag=tag):
                ready, rejected = check_response(
                    TagResponse(tags=[tag, "energy"]), load_vocabulary(),
                )
                self.assertEqual(ready, ["energy"])
                self.assertEqual(rejected[0].tag, tag)
                self.assertIn("exact key", rejected[0].reasons[0])

    def test_no_tags_and_all_rejected_are_distinguishable_without_padding(self):
        vocabulary = load_vocabulary()
        self.assertEqual(check_response(TagResponse(tags=[]), vocabulary), ([], []))
        ready, rejected = check_response(TagResponse(tags=["sports", "politics"]), vocabulary)
        self.assertEqual(ready, [])
        self.assertEqual(len(rejected), 2)


class TagInputTests(unittest.TestCase):
    def test_prompt_contains_the_same_vocabulary_used_for_validation(self):
        vocabulary = load_vocabulary()
        prompt = build_prompt(TITLE, BODY, vocabulary)
        self.assertIn(json.dumps(vocabulary, ensure_ascii=False), prompt)
        self.assertIn('"body_truncated": false', prompt)

    def test_source_is_json_encoded_without_interpreting_template_braces(self):
        prompt = build_prompt('A "quoted" title', '{max_tags} is article text', load_vocabulary())
        self.assertIn('{max_tags} is article text', prompt)
        self.assertIn('A \\"quoted\\" title', prompt)

    def test_long_body_is_explicitly_truncated_in_prompt_and_result(self):
        body = "A" * MAX_BODY_CHARS + "OMITTED"
        prompt = build_prompt(TITLE, body, load_vocabulary())
        self.assertLessEqual(len(prompt), MAX_PROMPT_CHARS)
        self.assertIn('"body_truncated": true', prompt)
        self.assertNotIn("OMITTED", prompt)
        result = generate_tags(client_returning(TAGS), 60, TITLE, body)
        self.assertTrue(result.body_truncated)
        self.assertEqual(result.body_chars_supplied, MAX_BODY_CHARS)

    def test_blank_body_and_oversized_rendered_prompt_use_no_request(self):
        for title, body in ((TITLE, " \n"), ("x" * MAX_PROMPT_CHARS, BODY), (TITLE, "\n" * MAX_BODY_CHARS + "x")):
            with self.subTest(title_length=len(title), body_length=len(body)):
                client = Mock()
                budget = RequestBudget(max_requests=1)
                with self.assertRaises(ValueError):
                    generate_tags(client, 60, title, body, budget=budget)
                self.assertEqual(budget.used, 0)
                client.models.generate_content.assert_not_called()

    def test_invalid_vocabulary_fails_before_reserving_a_request(self):
        for vocabulary in ([], {}, {"Energy": "Fuel"}, {"energy": " "}, {"energy": 123}):
            with TemporaryDirectory() as directory, self.subTest(vocabulary=vocabulary):
                path = Path(directory) / "invalid.json"
                path.write_text(json.dumps(vocabulary), encoding="utf-8")
                client = Mock()
                budget = RequestBudget(max_requests=1)
                with patch("tagger.VOCABULARY_PATH", path), self.assertRaises(ValueError):
                    generate_tags(client, 60, TITLE, BODY, budget=budget)
                self.assertEqual(budget.used, 0)
                client.models.generate_content.assert_not_called()

    def test_parameterised_lookup_needs_no_embedding_and_forwards_model(self):
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = (TITLE, BODY)
        client = Mock()
        with patch("tagger.generate_tags") as generate:
            tag_article(conn, client, 60, model="explicit-model")
        conn.execute.assert_called_once_with("select title, body from articles where id = %s", (60,))
        generate.assert_called_once_with(client, 60, TITLE, BODY, model="explicit-model")

    def test_missing_article_or_null_body_does_not_generate(self):
        for row in (None, (TITLE, None)):
            with self.subTest(row=row):
                conn, client = Mock(), Mock()
                conn.execute.return_value.fetchone.return_value = row
                with self.assertRaises(ValueError):
                    tag_article(conn, client, 999)
                client.models.generate_content.assert_not_called()


class TagGenerationTests(unittest.TestCase):
    def call_with_transport(self, handler):
        with genai.Client(api_key="test-key", http_options=types.HttpOptions(
            client_args={"transport": httpx.MockTransport(handler)},
            retry_options=types.HttpRetryOptions(attempts=5),
        )) as client:
            return generate_tags(client, 60, TITLE, BODY)

    def test_sdk_request_caps_parsing_and_usage(self):
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={
                "candidates": [{
                    "content": {"role": "model", "parts": [{"text": json.dumps({"tags": TAGS})}]},
                    "finishReason": "STOP",
                }],
                "usageMetadata": {"promptTokenCount": 800, "candidatesTokenCount": 20, "totalTokenCount": 820},
            })

        result = self.call_with_transport(handle)
        self.assertEqual(len(requests), 1)
        payload = json.loads(requests[0].content)
        config = payload["generationConfig"]
        self.assertEqual(config["maxOutputTokens"], MAX_OUTPUT_TOKENS)
        self.assertEqual(config["responseMimeType"], "application/json")
        tag_schema = config["responseSchema"]["properties"]["tags"]
        self.assertEqual(tag_schema.get("maxItems", tag_schema.get("max_items")), 3)
        thinking = config["thinkingConfig"]
        self.assertEqual(thinking.get("thinkingLevel", thinking.get("thinking_level")), "MINIMAL")
        self.assertEqual(result.ready_for_review, TAGS)
        self.assertEqual(result.rejected, [])
        self.assertEqual(result.requests, 1)
        self.assertEqual(result.model, MODEL)
        self.assertEqual(result.prompt_version, "tagger_v1")
        self.assertEqual(result.vocabulary_version, "tag_vocabulary_v1")
        self.assertEqual(result.token_usage["total_token_count"], 820)
        self.assertIsNone(result.token_usage["thoughts_token_count"])
        self.assertFalse(result.body_truncated)

    def test_quota_and_service_failures_never_retry_or_fallback(self):
        for status in (429, 503, 504):
            requests = []

            def handle(request, *, record_request=requests.append, status=status):
                record_request(request)
                return httpx.Response(status, json={"error": {"code": status, "message": "Test error"}})

            with self.subTest(status=status), self.assertRaises(errors.APIError):
                self.call_with_transport(handle)
            self.assertEqual(len(requests), 1)

    def test_timeout_uses_one_request(self):
        requests = []

        def handle(request):
            requests.append(request)
            raise httpx.ReadTimeout("Test timeout", request=request)

        with self.assertRaises(httpx.ReadTimeout):
            self.call_with_transport(handle)
        self.assertEqual(len(requests), 1)

    def test_invalid_and_truncated_outputs_are_not_regenerated(self):
        responses = [
            types.GenerateContentResponse(),
            types.GenerateContentResponse(candidates=[types.Candidate(finish_reason="MAX_TOKENS")]),
        ]
        for text in ('{', '{"tags": [123]}', '{"tags": ["energy", "ai", "media", "trade"]}'):
            responses.append(types.GenerateContentResponse(candidates=[types.Candidate(
                content=types.Content(parts=[types.Part(text=text)]),
            )]))
        for response in responses:
            with self.subTest(response=response):
                client = Mock()
                client.models.generate_content.return_value = response
                with self.assertRaises(ValueError):
                    generate_tags(client, 60, TITLE, BODY)
                client.models.generate_content.assert_called_once()

    def test_rejections_and_empty_selection_never_trigger_extra_requests(self):
        for tags, expected in (([], []), (["sports", "energy", "energy"], ["energy"])):
            with self.subTest(tags=tags):
                client = client_returning(tags)
                result = generate_tags(client, 60, TITLE, BODY)
                self.assertEqual(result.ready_for_review, expected)
                self.assertEqual(len(result.rejected), len(tags) - len(expected))
                self.assertTrue(all(value is None for value in result.token_usage.values()))
                client.models.generate_content.assert_called_once()

    def test_exhausted_shared_budget_prevents_generation(self):
        client = Mock()
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            generate_tags(client, 60, TITLE, BODY, budget=RequestBudget(max_requests=1, used=1))
        client.models.generate_content.assert_not_called()


class TagCliTests(unittest.TestCase):
    def test_cli_saves_checked_tags_and_versions(self):
        result = generate_tags(client_returning(["energy", "sports", "energy"]), 60, TITLE, BODY)
        with TemporaryDirectory() as directory:
            output_path = Path(directory) / "nested" / "tags.json"
            with (
                patch("sys.argv", ["tagger.py", "60", "--output", str(output_path)]),
                patch("tagger.load_dotenv"),
                patch.dict("os.environ", DATABASE_URL="test", GEMINI_API_KEY="test"),
                patch("tagger.psycopg.connect"),
                patch("tagger.genai.Client"),
                patch("tagger.tag_article", return_value=result) as generate,
                patch("sys.stdout", new_callable=StringIO) as output,
            ):
                main()
            saved = json.loads(output_path.read_text())
            self.assertEqual(saved["ready_for_review"], ["energy"])
            self.assertEqual(len(saved["rejected"]), 2)
            self.assertEqual(saved["vocabulary_version"], "tag_vocabulary_v1")
            self.assertIn("awaiting editorial review", output.getvalue())
            generate.assert_called_once()

    def test_connection_errors_suppress_details(self):
        for exception in (
            psycopg.OperationalError("private-connection-detail"),
            httpx.ReadTimeout("private-connection-detail"),
        ):
            with (
                self.subTest(exception=type(exception).__name__),
                patch("sys.argv", ["tagger.py", "60"]),
                patch("tagger.load_dotenv"),
                patch.dict("os.environ", DATABASE_URL="test", GEMINI_API_KEY="test"),
                patch("tagger.psycopg.connect"),
                patch("tagger.genai.Client"),
                patch("tagger.tag_article", side_effect=exception) as generate,
                patch("sys.stderr", new_callable=StringIO) as output,
                self.assertRaises(SystemExit) as stopped,
            ):
                main()
            self.assertEqual(stopped.exception.code, 1)
            self.assertNotIn("private-connection-detail", output.getvalue())
            generate.assert_called_once()


if __name__ == "__main__":
    unittest.main()
