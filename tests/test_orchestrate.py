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

from orchestrate import main, run_pipeline, save_run
from rerank import CANDIDATE_QUERY, MODEL, RequestBudget
from shared_state import RunState


TITLE = "Council considers winter support"
BODY = "The council proposes a £150,000 winter support scheme. Councillors will vote this week."
TARGET_TITLE = "Support with food costs"
TARGET_BODY = "A separate scheme helps eligible families pay for food."
HEADLINE = "Council proposes winter support"
SCHEMAS = ["ClassificationResponse", "HeadlineResponse", "TagResponse", "RerankResponse", "ReviewResponse"]


def database(embedding=True, candidates=True, missing_source=False):
    conn = Mock()

    def execute(query, _params):
        cursor = Mock()
        if query == "select id, title, body, embedding from articles where id = %s":
            cursor.fetchone.return_value = None if missing_source else (60, TITLE, BODY, [0.1] if embedding else None)
        elif query == CANDIDATE_QUERY:
            cursor.fetchall.return_value = [(42, TARGET_TITLE, TARGET_BODY, 0.8)] if candidates else []
        else:
            raise AssertionError("Unexpected database query")
        return cursor

    conn.execute.side_effect = execute
    return conn


def success_payload(schema, prompt):
    if schema == "ClassificationResponse":
        return {"article_type": "standard", "reason": "A council proposal is reported."}
    if schema == "HeadlineResponse":
        return {"headlines": [
            {"text": HEADLINE}, {"text": "Council agrees winter support"},
            {"text": "Council funding announced!"},
        ]}
    if schema == "TagResponse":
        return {"tags": ["public-policy", "sports", "public-policy"]}
    if schema == "RerankResponse":
        return {"assessments": [{"id": 42, "classification": "related", "usefulness": 4, "reason": "Useful support information."}]}
    data = json.loads(prompt.split("Article evidence and suggestions:\n", 1)[1])
    return {"decisions": [
        {"suggestion_id": item["suggestion_id"],
         "verdict": "reject" if item["suggestion_id"] == "headline-2" else "accept",
         "reason": "Unsupported agreement claim." if item["suggestion_id"] == "headline-2" else "Supported by the supplied evidence."}
        for item in data["suggestions"]
    ]}


class PipelineTests(unittest.TestCase):
    def run_flow(self, *, fail_schema=None, failure=429, invalid=False, embedding=True,
                 candidates=True, max_requests=5, payload_override=None, budget=None, conn=None):
        requests, schemas = [], []
        conn = conn if conn is not None else database(embedding=embedding, candidates=candidates)
        budget = budget if budget is not None else RequestBudget(max_requests=max_requests, interval_seconds=0)

        def handle(request):
            requests.append(request)
            body = json.loads(request.content)
            schema = body["generationConfig"]["responseSchema"]["title"]
            schemas.append(schema)
            if schema == fail_schema and not invalid:
                if failure == "timeout":
                    raise httpx.ReadTimeout("private-connection-detail", request=request)
                return httpx.Response(failure, json={"error": {"code": failure, "message": "private-api-detail"}})
            prompt = body["contents"][0]["parts"][0]["text"]
            response = success_payload(schema, prompt)
            if payload_override:
                response = payload_override(schema, response)
            text = "{" if schema == fail_schema and invalid else json.dumps(response)
            return httpx.Response(200, json={
                "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 10, "totalTokenCount": 110},
            })

        with (
            genai.Client(api_key="test-key", http_options=types.HttpOptions(
                client_args={"transport": httpx.MockTransport(handle)},
                retry_options=types.HttpRetryOptions(attempts=5),
            )) as client,
            patch("orchestrate.register_vector"),
        ):
            state = run_pipeline(conn, client, 60, budget=budget)
        return state, requests, schemas, conn, budget

    def test_full_flow_uses_five_requests_and_one_evidence_snapshot(self):
        state, requests, schemas, conn, budget = self.run_flow()
        self.assertEqual(schemas, SCHEMAS)
        self.assertEqual(state.status, "complete")
        self.assertEqual(state.requests, 5)
        self.assertEqual(budget.used, 5)
        self.assertEqual(state.planned_requests, 5)
        self.assertEqual(state.output_token_ceiling, 4096)
        self.assertEqual([json.loads(r.content)["generationConfig"]["maxOutputTokens"] for r in requests], [256, 512, 256, 2048, 1024])
        self.assertEqual(conn.execute.call_count, 2)
        self.assertEqual(conn.execute.call_args_list[0].args[1], (60,))
        self.assertEqual(state.source.body, BODY)
        self.assertEqual(state.link_evidence[42].body, TARGET_BODY)
        self.assertEqual(state.classification.article_type, "standard")
        self.assertTrue(all(stage.status == "completed" for stage in state.stages.values()))
        completed = [event.stage for event in state.trace if event.status == "completed"]
        self.assertEqual(completed, ["load", "classify", "headlines", "tags", "links", "review"])

    def test_review_receives_only_eligible_items_and_keeps_earlier_rejections(self):
        state, requests, _, _, _ = self.run_flow()
        self.assertEqual(len(state.headlines.rejected), 1)
        self.assertEqual(len(state.tags.rejected), 2)
        self.assertEqual([item.text for item in state.review_input.headlines], [HEADLINE, "Council agrees winter support"])
        self.assertEqual(state.review_input.tags, ["public-policy"])
        self.assertEqual([link.id for link in state.review_input.links], [42])
        self.assertEqual([item.status for item in state.review.items], ["accepted", "rejected", "accepted", "accepted"])
        self.assertEqual(len(requests), 5)
        for request in requests:
            self.assertIn(TITLE, request.content.decode())

    def test_usage_totals_distinguish_unreported_thinking_from_reported_total(self):
        state, _, _, _, _ = self.run_flow()
        self.assertEqual(state.reported_token_usage["total_token_count"], 550)
        self.assertTrue(state.token_usage_complete["total_token_count"])
        self.assertEqual(state.reported_token_usage["thoughts_token_count"], 0)
        self.assertFalse(state.token_usage_complete["thoughts_token_count"])

    def test_shared_budget_paces_all_five_stages(self):
        budget = RequestBudget(max_requests=5)
        with patch("rerank.time.sleep") as sleep:
            state, _, _, _, _ = self.run_flow(budget=budget)
        self.assertEqual(state.status, "complete")
        self.assertEqual(sleep.call_count, 4)
        self.assertTrue(all(0 < call.args[0] <= 20 for call in sleep.call_args_list))

    def test_budget_preflight_prevents_partial_spending(self):
        state, requests, _, _, budget = self.run_flow(max_requests=4)
        self.assertEqual(requests, [])
        self.assertEqual(budget.used, 0)
        self.assertEqual(state.status, "incomplete")
        self.assertIn("planned stages need up to 5", state.error)
        self.assertTrue(all(state.stages[name].status == "skipped" for name in ("classify", "headlines", "tags", "links", "review")))

    def test_previously_used_budget_is_checked_and_not_counted_as_run_usage(self):
        budget = RequestBudget(max_requests=5, used=1, interval_seconds=0)
        state, requests, _, _, _ = self.run_flow(budget=budget)
        self.assertEqual(requests, [])
        self.assertEqual(state.requests, 0)
        self.assertEqual(state.budget_used_before_run, 1)
        budget = RequestBudget(max_requests=6, used=1, interval_seconds=0)
        state, _, _, _, _ = self.run_flow(budget=budget)
        self.assertEqual(state.requests, 5)
        self.assertEqual(budget.used, 6)

    def test_each_stage_failure_stops_following_generation_and_preserves_work(self):
        for index, schema in enumerate(SCHEMAS):
            with self.subTest(schema=schema):
                state, requests, schemas, _, _ = self.run_flow(fail_schema=schema)
                self.assertEqual(len(requests), index + 1)
                self.assertEqual(schemas, SCHEMAS[:index + 1])
                self.assertEqual(state.requests, index + 1)
                self.assertEqual(state.status, "incomplete")
                self.assertEqual(state.reported_token_usage["total_token_count"], index * 110)
                self.assertFalse(state.token_usage_complete["total_token_count"])
                self.assertNotIn("private-api-detail", state.model_dump_json())
                if index > 0:
                    self.assertIsNotNone(state.classification)
                else:
                    self.assertIsNone(state.classification)
                if index > 1:
                    self.assertIsNotNone(state.headlines)
                    self.assertIsNotNone(state.review_input)

    def test_link_service_failure_cannot_use_standalone_fallback(self):
        for failure in (503, 504, "timeout"):
            with self.subTest(failure=failure):
                state, requests, schemas, _, _ = self.run_flow(fail_schema="RerankResponse", failure=failure)
                self.assertEqual(len(requests), 4)
                self.assertEqual(schemas, SCHEMAS[:4])
                self.assertTrue(all(MODEL in request.url.path for request in requests))
                self.assertEqual(state.stages["review"].status, "skipped")
                self.assertEqual(state.stages["links"].requests, 1)
                self.assertNotIn("private-connection-detail", state.model_dump_json())

    def test_invalid_model_output_halts_instead_of_using_a_default(self):
        state, requests, _, _, _ = self.run_flow(fail_schema="ClassificationResponse", invalid=True)
        self.assertEqual(len(requests), 1)
        self.assertIsNone(state.classification)
        self.assertEqual(state.status, "incomplete")
        self.assertEqual(state.stages["headlines"].status, "skipped")
        self.assertEqual(state.reported_token_usage["total_token_count"], 110)
        self.assertTrue(state.token_usage_complete["total_token_count"])
        self.assertEqual(state.classification_failure.issues[0].code, "json_invalid")
        self.assertEqual(state.stages["classify"].token_usage["total_token_count"], 110)
        self.assertEqual(RunState.model_validate_json(state.model_dump_json()), state)

    def test_incomplete_reviewer_result_and_its_reported_usage_are_saved(self):
        state, requests, _, _, _ = self.run_flow(fail_schema="ReviewResponse", invalid=True)
        self.assertEqual(len(requests), 5)
        self.assertEqual(state.status, "incomplete")
        self.assertEqual(state.review.status, "incomplete")
        self.assertTrue(all(item.status == "unreviewed" for item in state.review.items))
        self.assertEqual(state.stages["review"].status, "failed")
        self.assertEqual(state.reported_token_usage["total_token_count"], 550)
        self.assertTrue(state.token_usage_complete["total_token_count"])

    def test_missing_embedding_skips_only_links_and_reviews_remaining_suggestions(self):
        state, requests, schemas, conn, _ = self.run_flow(embedding=False, max_requests=4)
        self.assertEqual(len(requests), 4)
        self.assertNotIn("RerankResponse", schemas)
        self.assertEqual(conn.execute.call_count, 1)
        self.assertEqual(state.planned_requests, 4)
        self.assertEqual(state.output_token_ceiling, 2048)
        self.assertEqual(state.stages["links"].status, "skipped")
        self.assertEqual(state.stages["review"].status, "completed")
        self.assertEqual(state.status, "incomplete")
        self.assertEqual(state.review_input.links, [])

    def test_no_candidates_is_successful_empty_selection_with_no_link_request(self):
        state, requests, schemas, _, _ = self.run_flow(candidates=False)
        self.assertEqual(len(requests), 4)
        self.assertNotIn("RerankResponse", schemas)
        self.assertEqual(state.status, "complete")
        self.assertEqual(state.links.chosen, [])
        self.assertEqual(state.stages["links"].requests, 0)

    def test_no_eligible_suggestions_skips_review_generation(self):
        def replace(schema, response):
            if schema == "HeadlineResponse":
                return {"headlines": [{"text": ""}, {"text": "!"}, {"text": "ALL CAPS"}]}
            if schema == "TagResponse":
                return {"tags": []}
            return response

        state, requests, schemas, _, _ = self.run_flow(candidates=False, payload_override=replace)
        self.assertEqual(len(requests), 3)
        self.assertEqual(schemas, SCHEMAS[:3])
        self.assertEqual(state.status, "complete")
        self.assertEqual(state.review.items, [])
        self.assertEqual(state.stages["review"].requests, 0)

    def test_database_failure_after_generation_preserves_prior_results(self):
        conn = database()
        execute = conn.execute.side_effect

        def fail_candidates(query, params):
            if query == CANDIDATE_QUERY:
                raise psycopg.OperationalError("private-database-detail")
            return execute(query, params)

        conn.execute.side_effect = fail_candidates
        state, requests, _, _, _ = self.run_flow(conn=conn)
        self.assertEqual(len(requests), 3)
        self.assertIsNotNone(state.headlines)
        self.assertIsNotNone(state.tags)
        self.assertEqual(state.stages["links"].requests, 0)
        self.assertEqual(state.stages["review"].status, "skipped")
        self.assertNotIn("private-database-detail", state.model_dump_json())
        self.assertTrue(state.token_usage_complete["total_token_count"])

    def test_missing_source_and_dry_run_make_no_generation_calls(self):
        state, requests, _, _, _ = self.run_flow(conn=database(missing_source=True))
        self.assertEqual(requests, [])
        self.assertEqual(state.status, "incomplete")
        with patch("orchestrate.register_vector"):
            state = run_pipeline(database(), None, 60, dry_run=True)
        self.assertEqual(state.status, "planned")
        self.assertEqual(state.requests, 0)
        self.assertEqual(state.planned_requests, 5)
        self.assertEqual(state.output_token_ceiling, 4096)
        self.assertIsNone(state.classification)

    def test_state_roundtrip_preserves_results_and_excludes_embedding_vectors(self):
        state, _, _, _, _ = self.run_flow()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "run.json"
            save_run(state, path)
            saved = RunState.model_validate_json(path.read_text())
        self.assertEqual(saved, state)
        self.assertEqual(saved.schema_version, "run_v1")
        self.assertNotIn("embedding", saved.source.model_dump())
        self.assertEqual(saved.review.items[0].suggestion, HEADLINE)


class PipelineCliTests(unittest.TestCase):
    def test_dry_run_does_not_need_or_open_a_gemini_client(self):
        with (
            patch("sys.argv", ["orchestrate.py", "60", "--dry-run"]),
            patch("orchestrate.load_dotenv"),
            patch.dict("os.environ", {"DATABASE_URL": "test"}, clear=True),
            patch("orchestrate.psycopg.connect") as connect,
            patch("orchestrate.register_vector"),
            patch("orchestrate.genai.Client") as client,
            patch("sys.stdout", new_callable=StringIO) as output,
        ):
            connect.return_value.__enter__.return_value = database()
            main()
        client.assert_not_called()
        self.assertIn("planned", output.getvalue())
        self.assertIn("Requests 0", output.getvalue())

    def test_incomplete_run_is_saved_and_exits_nonzero(self):
        state, _, _, _, _ = PipelineTests().run_flow(fail_schema="HeadlineResponse")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "run.json"
            with (
                patch("sys.argv", ["orchestrate.py", "60", "--output", str(path)]),
                patch("orchestrate.load_dotenv"),
                patch.dict("os.environ", DATABASE_URL="test", GEMINI_API_KEY="test"),
                patch("orchestrate.psycopg.connect"),
                patch("orchestrate.genai.Client"),
                patch("orchestrate.run_pipeline", return_value=state) as run,
                patch("sys.stdout", new_callable=StringIO),
                self.assertRaises(SystemExit) as stopped,
            ):
                main()
            self.assertEqual(stopped.exception.code, 1)
            saved = RunState.model_validate_json(path.read_text())
            self.assertIsNotNone(saved.classification)
            self.assertEqual(saved.requests, 2)
            self.assertEqual(saved.stages["review"].status, "skipped")
            self.assertFalse(saved.token_usage_complete["total_token_count"])
            run.assert_called_once()

    def test_database_context_exit_failure_does_not_discard_completed_work(self):
        state, _, _, _, _ = PipelineTests().run_flow()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "run.json"
            with (
                patch("sys.argv", ["orchestrate.py", "60", "--output", str(path)]),
                patch("orchestrate.load_dotenv"),
                patch.dict("os.environ", DATABASE_URL="test", GEMINI_API_KEY="test"),
                patch("orchestrate.psycopg.connect") as connect,
                patch("orchestrate.genai.Client"),
                patch("orchestrate.run_pipeline", return_value=state),
                patch("sys.stdout", new_callable=StringIO),
                self.assertRaises(SystemExit),
            ):
                connect.return_value.__exit__.side_effect = psycopg.OperationalError("private-close-detail")
                main()
            saved = RunState.model_validate_json(path.read_text())
            self.assertEqual(saved.status, "incomplete")
            self.assertEqual(saved.requests, 5)
            self.assertIsNotNone(saved.review)
            self.assertNotIn("private-close-detail", path.read_text())


if __name__ == "__main__":
    unittest.main()
