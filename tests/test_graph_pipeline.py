import json
import threading
import unittest
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from google import genai
from google.genai import types

from graph_budget import GraphRequestBudget
from graph_pipeline import run_graph_pipeline
from orchestrate import main, save_run
from shared_state import RunState
from test_orchestrate import BODY, database, success_payload


BRANCHES = {"HeadlineResponse", "TagResponse", "RerankResponse"}


class GraphPipelineTests(unittest.TestCase):
    def run_flow(self, *, embedding=True, candidates=True, fail_schemas=(), failure=429,
                 invalid_schema=None, hook=None, override=None, budget=None, conn=None):
        conn = conn if conn is not None else database(embedding=embedding, candidates=candidates)
        budget = budget if budget is not None else GraphRequestBudget(interval_seconds=0)
        requests, clients, closed, mutations, db_threads = [], [], [], [], []
        lock = threading.Lock()
        original_execute = conn.execute.side_effect

        def execute(query, params):
            db_threads.append(threading.get_ident())
            return original_execute(query, params)

        conn.execute.side_effect = execute

        @contextmanager
        def factory():
            token = object()

            def handle(request):
                body = json.loads(request.content)
                schema = body["generationConfig"]["responseSchema"]["title"]
                with lock:
                    requests.append((schema, request, token, threading.get_ident()))
                if hook:
                    hook(schema)
                if schema in fail_schemas:
                    if failure == "timeout":
                        raise httpx.ReadTimeout("private-connection-detail", request=request)
                    return httpx.Response(failure, json={"error": {"code": failure, "message": "private-api-detail"}})
                prompt = body["contents"][0]["parts"][0]["text"]
                payload = success_payload(schema, prompt)
                if override:
                    payload = override(schema, payload)
                text = "{" if schema == invalid_schema else json.dumps(payload)
                return httpx.Response(200, json={
                    "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 10, "totalTokenCount": 110},
                })

            with genai.Client(api_key="test-key", http_options=types.HttpOptions(
                client_args={"transport": httpx.MockTransport(handle)},
                retry_options=types.HttpRetryOptions(attempts=5),
            )) as client:
                with lock:
                    clients.append(token)
                try:
                    yield client
                finally:
                    with lock:
                        closed.append(token)

        from orchestrate import set_stage

        def update(*args, **kwargs):
            mutations.append(threading.get_ident())
            return set_stage(*args, **kwargs)

        with patch("orchestrate.register_vector"), patch("orchestrate.set_stage", side_effect=update):
            state = run_graph_pipeline(conn, factory, 60, budget=budget)
        return state, requests, budget, clients, closed, mutations, db_threads

    def test_parallel_http_branches_join_once_before_review(self):
        barrier = threading.Barrier(3, timeout=4)
        controller = threading.get_ident()

        def hook(schema):
            if schema in BRANCHES:
                barrier.wait()

        state, requests, budget, clients, closed, mutations, db_threads = self.run_flow(hook=hook)
        self.assertEqual(state.status, "complete")
        self.assertEqual(state.executor, "graph")
        self.assertEqual(requests[0][0], "ClassificationResponse")
        self.assertEqual(requests[-1][0], "ReviewResponse")
        self.assertEqual({item[0] for item in requests[1:-1]}, BRANCHES)
        self.assertEqual(len({item[3] for item in requests if item[0] in BRANCHES}), 3)
        self.assertEqual(set(mutations), {controller})
        self.assertEqual(db_threads, [controller, controller])
        self.assertEqual(len(clients), 5)
        self.assertEqual(set(clients), set(closed))
        self.assertEqual(len({item[2] for item in requests}), 5)
        self.assertEqual(state.requests, 5)
        self.assertEqual(budget.used, 5)
        self.assertEqual(state.output_token_ceiling, 4096)
        self.assertTrue(all(state.stages[name].requests == 1 for name in ("classify", "headlines", "tags", "links", "review")))
        events = [(event.node, event.status) for event in state.graph_trace]
        self.assertEqual(events.count(("join", "completed")), 1)
        for name in ("headlines", "tags", "links"):
            self.assertLess(events.index((name, "completed")), events.index(("join", "running")))
        self.assertLess(events.index(("join", "completed")), events.index(("review", "running")))
        self.assertEqual(sum(event.requests for event in state.graph_trace), 5)
        self.assertEqual(state.source.body, BODY)
        self.assertEqual(state.review_input.tags, ["public-policy"])
        self.assertEqual([link.id for link in state.review_input.links], [42])
        self.assertEqual(len(state.headlines.rejected), 1)
        self.assertEqual(len(state.tags.rejected), 2)
        self.assertEqual(state.reported_token_usage["total_token_count"], 550)
        self.assertTrue(state.token_usage_complete["total_token_count"])
        self.assertFalse(state.token_usage_complete["thoughts_token_count"])
        self.assertEqual(RunState.model_validate_json(state.model_dump_json()), state)

    def test_database_evidence_is_loaded_before_any_model_call(self):
        conn = database()

        def hook(_):
            self.assertEqual(conn.execute.call_count, 2)

        state, *_ = self.run_flow(conn=conn, hook=hook)
        self.assertEqual(state.status, "complete")

    def test_missing_embedding_selects_skip_route_and_reviews_available_items(self):
        state, requests, _, _, _, _, db_threads = self.run_flow(embedding=False)
        self.assertEqual(len(requests), 4)
        self.assertNotIn("RerankResponse", [item[0] for item in requests])
        self.assertEqual(state.stages["links"].status, "skipped")
        self.assertEqual(state.graph_nodes["skip_links"], "completed")
        self.assertEqual(state.stages["review"].status, "completed")
        self.assertEqual(state.status, "incomplete")
        self.assertEqual(state.output_token_ceiling, 2048)
        self.assertEqual(len(db_threads), 1)
        routes = {(edge.source, edge.target): edge.state for edge in state.graph_edges}
        self.assertEqual(routes["classify", "links"], "disabled")
        self.assertEqual(routes["classify", "skip_links"], "enabled")

    def test_empty_retrieval_is_successful_and_uses_no_link_client(self):
        state, requests, _, clients, closed, *_ = self.run_flow(candidates=False)
        self.assertEqual(state.status, "complete")
        self.assertEqual(len(requests), 4)
        self.assertEqual(len(clients), 4)
        self.assertEqual(set(clients), set(closed))
        self.assertEqual(state.links.chosen, [])
        self.assertEqual(state.stages["links"].requests, 0)

    def test_empty_review_route_completes_locally_without_model_client(self):
        def override(schema, payload):
            if schema == "HeadlineResponse":
                return {"headlines": [{"text": ""}, {"text": "!"}, {"text": "ALL CAPS"}]}
            if schema == "TagResponse":
                return {"tags": []}
            return payload

        state, requests, _, clients, _, *_ = self.run_flow(candidates=False, override=override)
        self.assertEqual(len(requests), 3)
        self.assertEqual(len(clients), 3)
        self.assertEqual(state.status, "complete")
        self.assertEqual(state.graph_nodes["review"], "skipped")
        self.assertEqual(state.graph_nodes["empty_review"], "completed")
        self.assertEqual(state.stages["review"].status, "completed")
        self.assertEqual(state.stages["review"].requests, 0)
        self.assertEqual(state.review.items, [])

    def test_admitted_branches_finish_and_usage_survives_another_branch_failure(self):
        barrier = threading.Barrier(3, timeout=4)
        state, requests, budget, clients, closed, *_ = self.run_flow(
            fail_schemas={"HeadlineResponse"},
            hook=lambda schema: barrier.wait() if schema in BRANCHES else None,
        )
        self.assertEqual(len(requests), 4)
        self.assertEqual(budget.used, 4)
        self.assertTrue(budget.stopped)
        self.assertEqual(state.status, "incomplete")
        self.assertEqual(state.stages["headlines"].status, "failed")
        self.assertEqual(state.stages["tags"].status, "completed")
        self.assertEqual(state.stages["links"].status, "completed")
        self.assertEqual(state.stages["review"].status, "skipped")
        self.assertIsNone(state.review)
        self.assertIsNotNone(state.tags)
        self.assertIsNotNone(state.links)
        self.assertEqual(state.review_input.tags, ["public-policy"])
        self.assertEqual(state.graph_nodes["unreviewed"], "completed")
        self.assertEqual(state.reported_token_usage["total_token_count"], 330)
        self.assertFalse(state.token_usage_complete["total_token_count"])
        self.assertNotIn("private-api-detail", state.model_dump_json())
        self.assertEqual(set(clients), set(closed))

    def test_failure_cancels_two_workers_waiting_for_paced_slots(self):
        now = [0.0]
        budget = GraphRequestBudget(interval_seconds=20, clock=lambda: now[0])
        waiting_threads = set()
        both_waiting = threading.Event()
        original_wait = budget._condition.wait  # pylint: disable=protected-access  # Coordinated budget internals.

        def wait(timeout):
            waiting_threads.add(threading.get_ident())
            if len(waiting_threads) == 2:
                both_waiting.set()
            return original_wait(timeout)

        def hook(schema):
            if schema == "ClassificationResponse":
                now[0] = 20.0
            else:
                self.assertTrue(both_waiting.wait(3))

        with patch.object(budget._condition, "wait", side_effect=wait):  # pylint: disable=protected-access  # Coordinated budget internals.
            state, requests, *_ = self.run_flow(budget=budget, hook=hook, fail_schemas=BRANCHES)
        self.assertEqual(len(requests), 2)
        self.assertEqual(budget.used, 2)
        self.assertEqual(state.requests, 2)
        branch_statuses = [state.stages[name].status for name in ("headlines", "tags", "links")]
        self.assertEqual(branch_statuses.count("failed"), 1)
        self.assertEqual(branch_statuses.count("skipped"), 2)
        self.assertEqual(state.stages["review"].status, "skipped")
        self.assertEqual(sum(state.stages[name].requests for name in ("headlines", "tags", "links")), 1)

    def test_link_service_errors_and_timeouts_never_fallback_or_review(self):
        for failure in (503, 504, "timeout"):
            barrier = threading.Barrier(3, timeout=4)
            with self.subTest(failure=failure):
                state, requests, *_ = self.run_flow(
                    fail_schemas={"RerankResponse"}, failure=failure,
                    hook=lambda schema, barrier=barrier: barrier.wait() if schema in BRANCHES else None,
                )
                self.assertEqual(len(requests), 4)
                self.assertEqual([item[0] for item in requests].count("RerankResponse"), 1)
                self.assertEqual(state.stages["review"].status, "skipped")
                self.assertNotIn("private-connection-detail", state.model_dump_json())

    def test_classifier_diagnostics_and_usage_survive_without_starting_branches(self):
        state, requests, _, clients, *_ = self.run_flow(invalid_schema="ClassificationResponse")
        self.assertEqual(len(requests), 1)
        self.assertEqual(len(clients), 1)
        self.assertEqual(state.status, "incomplete")
        self.assertIsNone(state.classification)
        self.assertEqual(state.classification_failure.issues[0].code, "json_invalid")
        self.assertEqual(state.reported_token_usage["total_token_count"], 110)
        self.assertTrue(state.token_usage_complete["total_token_count"])
        self.assertTrue(all(state.stages[name].status == "skipped" for name in ("headlines", "tags", "links", "review")))

    def test_failed_review_route_cannot_be_overwritten_by_empty_or_unreviewed_route(self):
        state, requests, *_ = self.run_flow(invalid_schema="ReviewResponse")
        self.assertEqual(len(requests), 5)
        self.assertEqual(state.status, "incomplete")
        self.assertEqual(state.stages["review"].status, "failed")
        self.assertEqual(state.graph_nodes["review"], "failed")
        self.assertEqual(state.graph_nodes["empty_review"], "skipped")
        self.assertEqual(state.graph_nodes["unreviewed"], "skipped")
        self.assertEqual(state.review.status, "incomplete")
        self.assertEqual(state.reported_token_usage["total_token_count"], 550)
        self.assertEqual(sum(event.requests for event in state.graph_trace), 5)

    def test_preflight_refuses_small_budget_before_clients_or_retrieval(self):
        conn = database()
        state, requests, budget, clients, *_ = self.run_flow(conn=conn, budget=GraphRequestBudget(max_requests=4, interval_seconds=0))
        self.assertEqual(requests, [])
        self.assertEqual(clients, [])
        self.assertEqual(budget.used, 0)
        self.assertEqual(conn.execute.call_count, 1)
        self.assertEqual(state.status, "incomplete")
        self.assertIn("planned stages need up to 5", state.error)

    def test_run_accounting_excludes_earlier_use_of_the_shared_budget(self):
        budget = GraphRequestBudget(max_requests=6, interval_seconds=0)
        budget.for_stage("earlier-work").reserve()
        state, requests, *_ = self.run_flow(budget=budget)
        self.assertEqual(state.status, "complete")
        self.assertEqual(state.budget_used_before_run, 1)
        self.assertEqual(state.requests, 5)
        self.assertEqual(len(requests), 5)
        self.assertEqual(budget.used, 6)

    def test_missing_source_preserves_safe_failure_and_zero_requests(self):
        state, requests, _, clients, *_ = self.run_flow(conn=database(missing_source=True))
        self.assertEqual(requests, [])
        self.assertEqual(clients, [])
        self.assertEqual(state.status, "incomplete")
        self.assertEqual(state.stages["load"].status, "failed")

    def test_partial_graph_state_can_be_saved_and_loaded(self):
        state, *_ = self.run_flow(invalid_schema="ReviewResponse")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "partial.json"
            save_run(state, path)
            restored = RunState.model_validate_json(path.read_text())
        self.assertEqual(restored, state)
        self.assertEqual(restored.executor, "graph")
        self.assertIsNotNone(restored.headlines)

    def test_failed_finish_node_keeps_outputs_and_returns_incomplete(self):
        from orchestrate import refresh_usage

        attempts = []

        def fail_once(state):
            attempts.append(True)
            if len(attempts) == 1:
                raise ValueError("private-finalize-detail")
            return refresh_usage(state)

        with patch("orchestrate.refresh_usage", side_effect=fail_once):
            state, requests, *_ = self.run_flow()
        self.assertEqual(state.status, "incomplete")
        self.assertEqual(state.graph_nodes["finish"], "failed")
        self.assertEqual(state.requests, 5)
        self.assertEqual(len(requests), 5)
        self.assertIsNotNone(state.review)
        self.assertNotIn("private-finalize-detail", state.model_dump_json())


class GraphCliTests(unittest.TestCase):
    def test_graph_dry_run_needs_no_model_key_or_client_and_lists_unresolved_routes(self):
        conn = database()
        with (
            patch("sys.argv", ["orchestrate.py", "60", "--executor", "graph", "--dry-run"]),
            patch("orchestrate.load_dotenv"),
            patch.dict("os.environ", {"DATABASE_URL": "test"}, clear=True),
            patch("orchestrate.psycopg.connect") as connect,
            patch("orchestrate.register_vector"),
            patch("orchestrate.genai.Client") as client,
            patch("sys.stdout", new_callable=StringIO) as output,
        ):
            connect.return_value.__enter__.return_value = conn
            main()
        client.assert_not_called()
        self.assertEqual(conn.execute.call_count, 1)
        self.assertIn("executor graph", output.getvalue())
        self.assertIn("planned", output.getvalue())
        self.assertIn("Requests 0", output.getvalue())
        self.assertIn("unresolved", output.getvalue())
        self.assertIn("join -> review", output.getvalue())


if __name__ == "__main__":
    unittest.main()
