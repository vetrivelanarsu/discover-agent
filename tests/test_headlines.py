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

from headlines import (
    MAX_BODY_CHARS, MAX_HEADLINE_CHARS, MAX_OUTPUT_TOKENS,
    HeadlineDraft, HeadlineResponse, build_prompt, check_headline, check_response,
    generate_headlines, headline_article, main,
)
from rerank import MAX_PROMPT_CHARS, RequestBudget


TITLE = "Tandridge plans winter support"
BODY = (
    "Tandridge District Council proposes a £150,000 winter support scheme. "
    "Eligible families could receive up to £250. Councillors will vote on Thursday."
)
HEADLINES = [
    "Tandridge council proposes £150,000 winter support scheme",
    "Winter grants of up to £250 proposed for Tandridge families",
    "Councillors to consider winter support for Tandridge households",
]


def response_for(texts):
    return HeadlineResponse(headlines=[HeadlineDraft(text=text) for text in texts])


class HeadlineChecksTests(unittest.TestCase):
    def test_schema_requires_three_string_headlines(self):
        for values in (HEADLINES[:2], HEADLINES + ["Another headline"], [None, 123, True]):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                HeadlineResponse.model_validate({"headlines": [{"text": v} for v in values]})

    def test_length_boundary_includes_spaces_and_punctuation(self):
        text = "A " + "b" * (MAX_HEADLINE_CHARS - 3) + "?"
        self.assertEqual(len(text), MAX_HEADLINE_CHARS)
        self.assertEqual(check_headline(text), [])
        self.assertTrue(any("90 characters" in r for r in check_headline(text + "x")))

    def test_plain_news_style_keeps_proper_names_currency_and_quotes(self):
        for text in (
            "NHS launches £250 support scheme in London",
            "iPhone sales rise as Apple reports results",
            "Council leader calls funding gap ‘a serious concern’",
            "Why are gas prices rising?",
        ):
            with self.subTest(text=text):
                self.assertEqual(check_headline(text), [])

    def test_rejects_formatting_emoji_and_obvious_clickbait(self):
        examples = {
            "": "empty",
            "  ": "empty",
            " Council votes": "whitespace",
            "Council  votes": "whitespace",
            "Council\nvotes": "single line",
            "Council\u200b votes": "invisible",
            "Council votes!": "Exclamation",
            "Council votes！": "Exclamation",
            "Council votes 🚨": "Emoji",
            "Council votes 🇬🇧": "Emoji",
            "Council votes 1️⃣": "Emoji",
            "COUNCIL VOTES ON FUNDING": "sentence case",
            "1. Council votes": "plain text",
            "# Council votes": "plain text",
            "**Council votes**": "plain text",
            "You won’t believe the council's decision": "clickbait",
        }
        for text, expected in examples.items():
            with self.subTest(text=text):
                self.assertTrue(any(expected in reason for reason in check_headline(text)))

    def test_invalid_items_are_separated_with_reasons(self):
        proposed = response_for([HEADLINES[0], "x" * 91, "Council funding announced!"])
        ready, rejected = check_response(proposed)
        self.assertEqual([item.text for item in ready], [HEADLINES[0]])
        self.assertEqual(len(rejected), 2)
        self.assertTrue(all(item.reasons for item in rejected))
        self.assertEqual(rejected[0].text, "x" * 91)

    def test_duplicates_ignore_case_typography_and_terminal_punctuation(self):
        proposed = response_for([
            "Council's proposal awaits vote",
            "Council’s proposal awaits vote.",
            "Council's proposal Awaits vote?",
        ])
        ready, rejected = check_response(proposed)
        self.assertEqual(len(ready), 1)
        self.assertEqual(len(rejected), 2)
        self.assertTrue(all(any("Duplicate" in r for r in item.reasons) for item in rejected))

    def test_rejected_format_does_not_block_a_valid_alternative(self):
        ready, rejected = check_response(response_for([
            "Council votes!", "Council votes", HEADLINES[0],
        ]))
        self.assertEqual([item.text for item in ready], ["Council votes", HEADLINES[0]])
        self.assertEqual(len(rejected), 1)

    def test_all_items_can_be_rejected_without_padding(self):
        ready, rejected = check_response(response_for(["", " ", "x" * 91]))
        self.assertEqual(ready, [])
        self.assertEqual(len(rejected), 3)


class HeadlineInputTests(unittest.TestCase):
    def test_long_body_is_explicitly_truncated_in_prompt_and_result(self):
        body = "A" * MAX_BODY_CHARS + "OMITTED"
        prompt = build_prompt(TITLE, body)
        self.assertIn('"body_truncated": true', prompt)
        self.assertNotIn("OMITTED", prompt)
        client = Mock()
        client.models.generate_content.return_value = types.GenerateContentResponse(
            parsed=response_for(HEADLINES),
        )
        result = generate_headlines(client, 60, TITLE, body)
        self.assertTrue(result.body_truncated)
        self.assertEqual(result.body_chars_supplied, MAX_BODY_CHARS)

    def test_blank_body_and_oversized_prompt_use_no_request(self):
        for title, body in ((TITLE, " \n"), ("x" * MAX_PROMPT_CHARS, BODY)):
            with self.subTest(title_length=len(title)):
                client = Mock()
                budget = RequestBudget(max_requests=1)
                with self.assertRaises(ValueError):
                    generate_headlines(client, 60, title, body, budget=budget)
                self.assertEqual(budget.used, 0)
                client.models.generate_content.assert_not_called()

    def test_source_braces_are_preserved_as_data(self):
        prompt = build_prompt('A "quoted" title', '{max_headline_chars} is article text')
        self.assertIn('{max_headline_chars} is article text', prompt)
        self.assertIn('A \\"quoted\\" title', prompt)

    def test_database_lookup_needs_no_embedding(self):
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = (TITLE, BODY)
        with patch("headlines.generate_headlines") as generate:
            headline_article(conn, Mock(), 60)
        conn.execute.assert_called_once_with("select title, body from articles where id = %s", (60,))
        self.assertEqual(generate.call_args.args[1:4], (60, TITLE, BODY))

    def test_missing_article_does_not_generate(self):
        conn, client = Mock(), Mock()
        conn.execute.return_value.fetchone.return_value = None
        with self.assertRaisesRegex(ValueError, "No article"):
            headline_article(conn, client, 999)
        client.models.generate_content.assert_not_called()


class HeadlineGenerationTests(unittest.TestCase):
    def call_with_transport(self, handler):
        with genai.Client(api_key="test-key", http_options=types.HttpOptions(
            client_args={"transport": httpx.MockTransport(handler)},
            retry_options=types.HttpRetryOptions(attempts=5),
        )) as client:
            return generate_headlines(client, 60, TITLE, BODY)

    def test_sdk_request_is_capped_and_usage_is_retained(self):
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={
                "candidates": [{
                    "content": {"role": "model", "parts": [{"text": response_for(HEADLINES).model_dump_json()}]},
                    "finishReason": "STOP",
                }],
                "usageMetadata": {"promptTokenCount": 300, "candidatesTokenCount": 80, "totalTokenCount": 380},
            })

        result = self.call_with_transport(handle)
        self.assertEqual(len(requests), 1)
        config = json.loads(requests[0].content)["generationConfig"]
        self.assertEqual(config["maxOutputTokens"], MAX_OUTPUT_TOKENS)
        thinking = config["thinkingConfig"]
        self.assertEqual(thinking.get("thinkingLevel", thinking.get("thinking_level")), "MINIMAL")
        self.assertEqual(len(result.ready_for_review), 3)
        self.assertEqual(result.rejected, [])
        self.assertEqual(result.requests, 1)
        self.assertEqual(result.token_usage["total_token_count"], 380)
        self.assertEqual(result.prompt_version, "headline_v1")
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

    def test_invalid_or_truncated_responses_do_not_generate_again(self):
        responses = [
            types.GenerateContentResponse(),
            types.GenerateContentResponse(candidates=[types.Candidate(finish_reason="MAX_TOKENS")]),
            types.GenerateContentResponse(candidates=[types.Candidate(content=types.Content(parts=[types.Part(text='{"headlines": []}')]))]),
        ]
        for response in responses:
            with self.subTest(response=response):
                client = Mock()
                client.models.generate_content.return_value = response
                with self.assertRaises(ValueError):
                    generate_headlines(client, 60, TITLE, BODY)
                client.models.generate_content.assert_called_once()

    def test_exhausted_shared_budget_prevents_generation(self):
        client = Mock()
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            generate_headlines(client, 60, TITLE, BODY, budget=RequestBudget(max_requests=1, used=1))
        client.models.generate_content.assert_not_called()

    def test_cli_saves_valid_and_rejected_suggestions_without_regeneration(self):
        client = Mock()
        client.models.generate_content.return_value = types.GenerateContentResponse(
            parsed=response_for([HEADLINES[0], HEADLINES[1], "An amazing announcement!"]),
        )
        result = generate_headlines(client, 60, TITLE, BODY)
        with TemporaryDirectory() as directory:
            output_path = Path(directory) / "headlines.json"
            with (
                patch("sys.argv", ["headlines.py", "60", "--output", str(output_path)]),
                patch("headlines.load_dotenv"),
                patch.dict("os.environ", DATABASE_URL="test", GEMINI_API_KEY="test"),
                patch("headlines.psycopg.connect"),
                patch("headlines.genai.Client"),
                patch("headlines.headline_article", return_value=result) as generate,
                patch("sys.stdout", new_callable=StringIO) as output,
            ):
                main()
            saved = json.loads(output_path.read_text())
            self.assertEqual(len(saved["ready_for_review"]), 2)
            self.assertEqual(len(saved["rejected"]), 1)
            self.assertIn("awaiting editorial review", output.getvalue())
            generate.assert_called_once()


if __name__ == "__main__":
    unittest.main()
