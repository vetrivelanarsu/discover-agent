import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from io import StringIO
from unittest.mock import patch

import httpx
from google import genai
from google.genai import types

from graph_budget import GraphRequestBudget
from graph_pipeline import run_graph_pipeline
from orchestrate import main, run_pipeline
from rerank import RequestBudget
from review_loop import current_items
from shared_state import RunState
from test_orchestrate import BODY, database, success_payload


GOOD_HEADLINES = [
    "Council proposes winter support",
    "Councillors to vote on winter assistance",
    "Winter support proposal goes before council",
]
REPAIR_SCHEMAS = {"HeadlineRegeneration", "TagRegeneration", "LinkRegeneration"}
EXECUTORS = ("sequential", "graph")


def payload_for(schema, prompt, rejected, reject_replacements):
    if schema in REPAIR_SCHEMAS:
        data = json.loads(prompt.split("Regeneration data:\n", 1)[1])
        decisions = []
        for index, item in enumerate(data["rejected"]):
            first = item["suggestion_id"].endswith("v0")
            if schema == "HeadlineRegeneration":
                texts = (["Council weighs winter help", "Winter funding awaits a council vote", "Council outlines proposed winter aid"]
                         if first else ["Winter aid plan awaits a council decision", "Council to debate help this winter", "Councillors weigh proposed support"])
                value = {"text": texts[index]}
            elif schema == "TagRegeneration":
                value = "personal-finance" if first else "economy"
            else:
                value = {"id": 42, "classification": "explainer", "usefulness": 4 if first else 5}
            decisions.append({"replaces_id": item["suggestion_id"], "replacement": value, "reason": "Addresses the supplied rejection."})
        return {"decisions": decisions}
    if schema == "ReviewResponse":
        data = json.loads(prompt.split("Article evidence and suggestions:\n", 1)[1])
        is_replacement = "accepted_context" in data
        return {"decisions": [
            {"suggestion_id": item["suggestion_id"],
             "verdict": "reject" if (reject_replacements if is_replacement else item["suggestion_id"] in rejected) else "accept",
             "reason": "Specific evidence is missing." if (reject_replacements if is_replacement else item["suggestion_id"] in rejected) else "Supported by the evidence."}
            for item in data["suggestions"]
        ]}
    if schema == "HeadlineResponse":
        return {"headlines": [{"text": text} for text in GOOD_HEADLINES]}
    if schema == "TagResponse":
        return {"tags": ["public-policy"]}
    return success_payload(schema, prompt)


class ReviewLoopTests(unittest.TestCase):
    def run_flow(self, executor="sequential", *, rejected=("headline-1",), reject_replacements=False,
                 rounds=2, max_requests=13, output_tokens=11776, override=None, usage_override=None,
                 candidates=True, embedding=True, conn=None, interval_seconds=0):
        calls = []
        conn = conn if conn is not None else database(candidates=candidates, embedding=embedding)

        def handle(request):
            body = json.loads(request.content)
            schema = body["generationConfig"]["responseSchema"]["title"]
            prompt = body["contents"][0]["parts"][0]["text"]
            calls.append({"schema": schema, "prompt": prompt, "config": body["generationConfig"], "thread": threading.get_ident()})
            payload = payload_for(schema, prompt, rejected, reject_replacements)
            if override:
                payload = override(schema, prompt, payload)
            if isinstance(payload, httpx.Response):
                return payload
            usage = {"promptTokenCount": 100, "candidatesTokenCount": 10, "totalTokenCount": 110}
            if usage_override:
                usage = usage_override(schema, prompt, usage)
            return httpx.Response(200, json={
                "candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}, "finishReason": "STOP"}],
                "usageMetadata": usage,
            })

        @contextmanager
        def factory():
            with genai.Client(api_key="test-key", http_options=types.HttpOptions(
                client_args={"transport": httpx.MockTransport(handle)},
                retry_options=types.HttpRetryOptions(attempts=5),
            )) as client:
                yield client

        with patch("orchestrate.register_vector"):
            if executor == "graph":
                budget = GraphRequestBudget(max_requests=max_requests, interval_seconds=interval_seconds, max_output_tokens=output_tokens)
                state = run_graph_pipeline(conn, factory, 60, budget=budget, max_regenerations=rounds)
            else:
                budget = RequestBudget(max_requests=max_requests, interval_seconds=interval_seconds)
                with factory() as client:
                    state = run_pipeline(conn, client, 60, budget=budget, max_regenerations=rounds, max_output_tokens=output_tokens)
        return state, calls, conn, budget

    def test_opt_in_keeps_default_behavior_and_initial_code_history(self):
        for executor in EXECUTORS:
            with self.subTest(executor=executor):
                state, calls, *_ = self.run_flow(executor, rounds=0)
                self.assertEqual(len(calls), 5)
                self.assertEqual(state.loop_stop_reason, "disabled")
                self.assertEqual(state.regeneration_rounds, [])
                self.assertEqual(len(state.suggestion_history), 5)
                self.assertEqual(len(state.final_accepted_ids), 4)

    def test_only_rejected_agent_runs_and_accepted_versions_are_immutable(self):
        for executor in EXECUTORS:
            with self.subTest(executor=executor):
                state, calls, conn, budget = self.run_flow(executor, max_requests=7, output_tokens=5632)
                self.assertEqual((state.status, state.loop_stop_reason), ("complete", "no_rejections"))
                self.assertEqual((state.requests, budget.used, len(calls)), (7, 7, 7))
                self.assertEqual([call["schema"] for call in calls[5:]], ["HeadlineRegeneration", "ReviewResponse"])
                self.assertEqual(state.output_tokens_reserved, 5632)
                self.assertEqual(state.reported_token_usage["total_token_count"], 770)
                self.assertTrue(state.token_usage_complete["total_token_count"])
                self.assertFalse(state.token_usage_complete["thoughts_token_count"])
                self.assertEqual(conn.execute.call_count, 2)
                initial = next(item for item in state.suggestion_history if item.version_id == "headline-1-v0")
                self.assertEqual((initial.status, initial.suggestion), ("rejected", GOOD_HEADLINES[0]))
                self.assertEqual(state.review.items[0].status, "rejected")
                self.assertIn("headline-1-v1", state.final_accepted_ids)
                self.assertIn("headline-2-v0", state.final_accepted_ids)
                self.assertNotIn("headline-2-v1", [item.version_id for item in state.suggestion_history])
                data = json.loads(calls[5]["prompt"].split("Regeneration data:\n", 1)[1])
                self.assertEqual(data["rejected"][0]["reasons"], ["Specific evidence is missing."])
                self.assertEqual(data["source"]["body_excerpt"], BODY)
                self.assertEqual(len(data["accepted_context"]), 2)
                self.assertTrue(all(attempt.input_chars > 0 for attempt in state.model_attempts))
                self.assertEqual(sum(attempt.requests for attempt in state.model_attempts), 7)
                self.assertEqual(RunState.model_validate_json(state.model_dump_json()), state)

    def test_all_three_agents_are_batched_sequentially_then_reviewed_once(self):
        for executor in EXECUTORS:
            with self.subTest(executor=executor):
                state, calls, *_ = self.run_flow(executor, rejected=("headline-1", "tag-1", "link-1"))
                self.assertEqual([call["schema"] for call in calls[5:]],
                                 ["HeadlineRegeneration", "TagRegeneration", "LinkRegeneration", "ReviewResponse"])
                self.assertEqual({call["thread"] for call in calls[5:]}, {threading.get_ident()})
                self.assertEqual(state.requests, 9)
                self.assertEqual(state.output_tokens_reserved, 7936)
                self.assertEqual(len(state.final_accepted_ids), 5)

    def test_code_rejections_are_sent_with_their_reasons(self):
        def override(schema, _prompt, payload):
            if schema == "HeadlineResponse":
                payload["headlines"][2]["text"] = "Unsupported!"
            if schema == "TagResponse":
                payload["tags"] = ["public-policy", "sports"]
            return payload

        for executor in EXECUTORS:
            with self.subTest(executor=executor):
                state, calls, *_ = self.run_flow(executor, rejected=(), override=override)
                repairs = [call for call in calls if call["schema"] in REPAIR_SCHEMAS]
                self.assertEqual([call["schema"] for call in repairs], ["HeadlineRegeneration", "TagRegeneration"])
                self.assertIn("Exclamation marks are not allowed.", repairs[0]["prompt"])
                self.assertIn("not an exact key", repairs[1]["prompt"])
                self.assertEqual(state.loop_stop_reason, "no_rejections")
                self.assertEqual(state.suggestion_history[2].reviewed_by, "code")

    def test_retry_limit_counts_lineage_and_never_starts_a_third_round(self):
        for executor in EXECUTORS:
            for limit in (1, 2):
                with self.subTest(executor=executor, limit=limit):
                    state, calls, *_ = self.run_flow(executor, reject_replacements=True, rounds=limit)
                    self.assertEqual(state.loop_stop_reason, "iteration_limit")
                    self.assertEqual(len(state.regeneration_rounds), limit)
                    self.assertEqual(len(calls), 5 + limit * 2)
                    item = next(item for item in current_items(state) if item.kind == "headline" and item.status == "rejected")
                    self.assertEqual(item.attempt, limit)
                    self.assertEqual(item.lineage_id, "headline-1")
                    self.assertEqual(item.parent_id, f"headline-1-v{limit - 1}")
                    self.assertEqual(state.status, "complete")

    def test_withdrawal_needs_no_review_and_does_not_refill_slots(self):
        def override(schema, _prompt, payload):
            if schema in REPAIR_SCHEMAS:
                for decision in payload["decisions"]:
                    decision["replacement"] = None
            return payload

        for executor in EXECUTORS:
            with self.subTest(executor=executor):
                state, calls, *_ = self.run_flow(executor, rejected=("headline-1", "tag-1", "link-1"), override=override)
                self.assertEqual(len(calls), 8)
                self.assertEqual(state.loop_stop_reason, "withdrawn_or_unchanged")
                self.assertEqual(sum(item.status == "withdrawn" for item in current_items(state)), 3)
                self.assertEqual(len(state.final_accepted_ids), 2)
                self.assertEqual(state.output_tokens_reserved, 6912)

    def test_unchanged_replacement_stops_its_lineage_without_model_review(self):
        def override(schema, _prompt, payload):
            if schema == "HeadlineRegeneration":
                payload["decisions"][0]["replacement"] = {"text": GOOD_HEADLINES[0].upper() + "."}
            return payload

        state, calls, *_ = self.run_flow(override=override)
        self.assertEqual(len(calls), 6)
        self.assertEqual(state.loop_stop_reason, "withdrawn_or_unchanged")
        self.assertFalse(next(item for item in current_items(state) if item.status == "rejected").retryable)

    def test_code_rejected_replacement_gets_one_more_attempt_without_wasted_review(self):
        def override(schema, _prompt, payload):
            if schema == "HeadlineRegeneration" and payload["decisions"][0]["replaces_id"].endswith("v0"):
                payload["decisions"][0]["replacement"] = {"text": "Council weighs aid!"}
            return payload

        state, calls, *_ = self.run_flow(override=override)
        self.assertEqual(len(calls), 8)
        self.assertEqual([call["schema"] for call in calls[5:]], ["HeadlineRegeneration", "HeadlineRegeneration", "ReviewResponse"])
        self.assertIn("Exclamation marks", calls[6]["prompt"])
        self.assertEqual(state.loop_stop_reason, "no_rejections")

    def test_reordered_responses_are_matched_by_version_id(self):
        def override(schema, _prompt, payload):
            if schema in REPAIR_SCHEMAS or schema == "ReviewResponse":
                payload["decisions"].reverse()
            return payload

        state, *_ = self.run_flow(rejected=("headline-1", "headline-2"), override=override)
        values = {item.version_id: item.suggestion for item in current_items(state)}
        self.assertEqual(values["headline-1-v1"], "Council weighs winter help")
        self.assertEqual(values["headline-2-v1"], "Winter funding awaits a council vote")
        self.assertEqual(values["headline-3-v0"], GOOD_HEADLINES[2])

    def test_full_round_budget_preflight_prevents_partial_spending_and_refunds(self):
        for executor in EXECUTORS:
            for max_requests, output_tokens in ((6, 11776), (13, 5631), (13, 4096)):
                with self.subTest(executor=executor, requests=max_requests, output=output_tokens):
                    state, calls, *_ = self.run_flow(executor, max_requests=max_requests, output_tokens=output_tokens)
                    self.assertEqual(len(calls), 5)
                    self.assertEqual(state.regeneration_rounds, [])
                    self.assertEqual(state.loop_stop_reason, "budget_limit")
                    self.assertEqual(state.output_tokens_reserved, 4096)
                    self.assertEqual(state.reported_token_usage["total_token_count"], 550)

    def test_initial_output_preflight_makes_no_calls(self):
        for executor in EXECUTORS:
            with self.subTest(executor=executor):
                state, calls, *_ = self.run_flow(executor, output_tokens=4095)
                self.assertEqual(calls, [])
                self.assertEqual(state.status, "incomplete")
                self.assertIn("Output-token allowance", state.error)

    def test_no_rejections_needs_no_regeneration_even_when_enabled(self):
        for executor in EXECUTORS:
            with self.subTest(executor=executor):
                state, calls, *_ = self.run_flow(executor, rejected=())
                self.assertEqual(len(calls), 5)
                self.assertEqual(state.loop_stop_reason, "no_rejections")

    def test_unknown_initial_total_usage_stops_regeneration_not_counted_as_zero(self):
        def usage(schema, _prompt, data):
            if schema == "ClassificationResponse":
                data.pop("totalTokenCount")
            return data

        for executor in EXECUTORS:
            with self.subTest(executor=executor):
                state, calls, *_ = self.run_flow(executor, usage_override=usage)
                self.assertEqual(len(calls), 5)
                self.assertEqual(state.loop_stop_reason, "unknown_total_usage")
                self.assertEqual(state.reported_token_usage["total_token_count"], 440)
                self.assertFalse(state.token_usage_complete["total_token_count"])

    def test_unknown_regeneration_total_usage_stops_a_later_round(self):
        def usage(schema, _prompt, data):
            if schema == "HeadlineRegeneration":
                data.pop("totalTokenCount")
            return data

        state, calls, *_ = self.run_flow(usage_override=usage, reject_replacements=True)
        self.assertEqual(len(calls), 7)
        self.assertEqual(state.loop_stop_reason, "unknown_total_usage")
        self.assertEqual(state.reported_token_usage["total_token_count"], 660)

    def test_api_failures_and_timeouts_never_retry_or_erase_accepted_items(self):
        for executor in EXECUTORS:
            for failing_stage in ("HeadlineRegeneration", "replacement_review"):
                for failure in (429, 503, 504, "timeout"):
                    def override(schema, prompt, payload, *, failing_stage=failing_stage, failure=failure):
                        fail = schema == failing_stage or (failing_stage == "replacement_review" and schema == "ReviewResponse" and '"accepted_context"' in prompt)
                        if fail:
                            if failure == "timeout":
                                raise httpx.ReadTimeout("private-network-detail")
                            return httpx.Response(failure, json={"error": {"code": failure, "message": "private-api-detail"}})
                        return payload

                    with self.subTest(executor=executor, stage=failing_stage, failure=failure):
                        state, calls, *_ = self.run_flow(executor, override=override)
                        expected = 6 if failing_stage == "HeadlineRegeneration" else 7
                        self.assertEqual(len(calls), expected)
                        self.assertEqual(state.requests, expected)
                        self.assertEqual(state.status, "incomplete")
                        self.assertEqual(state.loop_stop_reason, "failure")
                        self.assertEqual(len(state.final_accepted_ids), 4)
                        self.assertEqual(state.model_attempts[-1].status, "failed")
                        self.assertEqual(state.model_attempts[-1].requests, 1)
                        self.assertFalse(state.token_usage_complete["total_token_count"])
                        self.assertEqual(state.output_tokens_reserved, 4608 if expected == 6 else 5632)
                        self.assertNotIn("private-", state.model_dump_json())
                        if failing_stage == "replacement_review":
                            self.assertEqual(next(item for item in current_items(state) if item.version_id == "headline-1-v1").status, "unreviewed")

    def test_bad_generation_id_coverage_is_atomic_and_stops_without_review(self):
        for mode in ("duplicate", "foreign", "missing", "blank_reason"):
            def override(schema, _prompt, payload, *, mode=mode):
                if schema == "HeadlineRegeneration":
                    if mode == "duplicate":
                        payload["decisions"] *= 2
                    elif mode == "foreign":
                        payload["decisions"][0]["replaces_id"] = "headline-2-v0"
                    elif mode == "missing":
                        payload["decisions"] = []
                    else:
                        payload["decisions"][0]["reason"] = "  "
                return payload

            with self.subTest(mode=mode):
                state, calls, *_ = self.run_flow(override=override)
                self.assertEqual(len(calls), 6)
                self.assertEqual(state.status, "incomplete")
                self.assertIn("headline-1-v0", state.current_suggestion_ids)
                self.assertNotIn("headline-1-v1", state.current_suggestion_ids)
                self.assertEqual(state.reported_token_usage["total_token_count"], 660)

    def test_bad_review_coverage_cannot_change_accepted_context_or_accept_partial_output(self):
        def override(schema, prompt, payload):
            if schema == "ReviewResponse" and '"accepted_context"' in prompt:
                payload["decisions"].append({"suggestion_id": "headline-2-v0", "verdict": "reject", "reason": "Attempt to change context."})
            return payload

        state, calls, *_ = self.run_flow(override=override)
        self.assertEqual(len(calls), 7)
        self.assertEqual(state.status, "incomplete")
        self.assertIn("headline-2-v0", state.final_accepted_ids)
        replacement = next(item for item in current_items(state) if item.version_id == "headline-1-v1")
        self.assertEqual(replacement.status, "unreviewed")
        self.assertEqual(state.reported_token_usage["total_token_count"], 770)

    def test_later_generator_failure_preserves_earlier_unreviewed_replacement(self):
        def override(schema, _prompt, payload):
            if schema == "TagRegeneration":
                return httpx.Response(503, json={"error": {"code": 503, "message": "private-service-detail"}})
            return payload

        for executor in EXECUTORS:
            with self.subTest(executor=executor):
                state, calls, *_ = self.run_flow(executor, rejected=("headline-1", "tag-1"), override=override)
                self.assertEqual(len(calls), 7)
                self.assertEqual(state.status, "incomplete")
                self.assertIn("tag-1-v0", state.current_suggestion_ids)
                self.assertIn("headline-1-v1", state.current_suggestion_ids)
                self.assertNotIn("headline-1-v1", state.final_accepted_ids)
                self.assertEqual(state.reported_token_usage["total_token_count"], 660)

    def test_replacements_are_checked_against_accepted_headlines_and_tags(self):
        for kind in ("headline", "tag"):
            def override(schema, _prompt, payload, *, kind=kind):
                if kind == "tag" and schema == "TagResponse":
                    payload["tags"] = ["public-policy", "sports"]
                if schema == "HeadlineRegeneration":
                    payload["decisions"][0]["replacement"] = {"text": GOOD_HEADLINES[1]}
                if schema == "TagRegeneration":
                    payload["decisions"][0]["replacement"] = "public-policy"
                return payload

            with self.subTest(kind=kind):
                state, calls, *_ = self.run_flow(rejected=("headline-1",) if kind == "headline" else (), override=override, rounds=1)
                self.assertEqual(len(calls), 6)
                rejected = [item for item in current_items(state) if item.status == "rejected"]
                self.assertEqual(rejected[0].reviewed_by, "code")
                self.assertTrue(any("Duplicate" in reason for reason in rejected[0].reasons))

    def test_link_replacements_need_membership_evidence_and_selection_floors(self):
        for target_id, category, score, reason in (
            (999, "related", 4, "evidence is missing"),
            (60, "related", 4, "cannot link to itself"),
            (42, "explainer", 2, "below the existing selection floor"),
            (42, "not_useful", 4, "not useful"),
        ):
            def override(schema, _prompt, payload, *, category=category, score=score, target_id=target_id):
                if schema == "LinkRegeneration":
                    payload["decisions"][0]["replacement"] = {"id": target_id, "classification": category, "usefulness": score}
                return payload

            with self.subTest(target=target_id, category=category, score=score):
                state, calls, *_ = self.run_flow(rejected=("link-1",), override=override, rounds=1)
                self.assertEqual(len(calls), 6)
                item = next(item for item in current_items(state) if item.kind == "link")
                self.assertEqual(item.status, "rejected")
                self.assertTrue(any(reason in item_reason for item_reason in item.reasons))

    def test_accepted_links_keep_their_quota_and_targets_cannot_be_duplicated(self):
        for replacement_id, expected_reason in ((42, "Duplicate"), (43, "At most one")):
            conn = database()
            original_execute = conn.execute.side_effect

            def execute(query, params, *, original_execute=original_execute):
                cursor = original_execute(query, params)
                if "order by embedding" in query:
                    cursor.fetchall.return_value = [(42, "Food help", "Food support evidence", 0.8), (43, "Winter plan", BODY, 0.7)]
                return cursor

            conn.execute.side_effect = execute

            def override(schema, _prompt, payload, *, replacement_id=replacement_id):
                if schema == "RerankResponse":
                    payload["assessments"].append({"id": 43, "classification": "same_story", "usefulness": 4, "reason": "Same proposal."})
                if schema == "LinkRegeneration":
                    payload["decisions"][0]["replacement"] = {"id": replacement_id, "classification": "related", "usefulness": 4}
                return payload

            # Selection order is same_story first, then related.
            with self.subTest(replacement_id=replacement_id):
                state, calls, *_ = self.run_flow(conn=conn, rejected=("link-1",), override=override, rounds=1)
                self.assertEqual(len(calls), 6)
                rejected = [item for item in current_items(state) if item.status == "rejected"]
                self.assertEqual(rejected[0].reviewed_by, "code")
                self.assertTrue(any(expected_reason in reason for reason in rejected[0].reasons))

    def test_empty_initial_review_can_regenerate_code_rejections(self):
        def override(schema, _prompt, payload):
            if schema == "HeadlineResponse":
                payload["headlines"] = [{"text": ""}, {"text": "!"}, {"text": "ALL CAPS"}]
            if schema == "TagResponse":
                payload["tags"] = []
            return payload

        for executor in EXECUTORS:
            with self.subTest(executor=executor):
                state, calls, *_ = self.run_flow(executor, candidates=False, rejected=(), override=override)
                self.assertEqual(state.stages["review"].requests, 0)
                self.assertEqual(len(calls), 5)
                self.assertEqual(len(state.final_accepted_ids), 3)

    def test_incomplete_initial_pipeline_never_starts_regeneration(self):
        for executor in EXECUTORS:
            with self.subTest(executor=executor):
                state, calls, *_ = self.run_flow(executor, embedding=False)
                self.assertEqual(len(calls), 4)
                self.assertEqual(state.loop_stop_reason, "failure")
                self.assertEqual(state.regeneration_rounds, [])

    def test_oversized_feedback_stops_before_spending_on_a_round(self):
        def override(schema, _prompt, payload):
            if schema == "HeadlineResponse":
                payload["headlines"][0]["text"] = "x" * 17000
            return payload

        state, calls, *_ = self.run_flow(rejected=(), override=override)
        self.assertEqual(len(calls), 5)
        self.assertEqual(state.status, "incomplete")
        self.assertEqual(state.regeneration_rounds[0].attempt_ids, [])
        self.assertEqual(state.output_tokens_reserved, 4096)

    def test_old_state_can_be_loaded_without_loop_fields(self):
        state, *_ = self.run_flow(rounds=0)
        data = state.model_dump()
        for field in ("link_candidates", "output_token_limit", "output_tokens_reserved", "model_attempts",
                      "max_regenerations", "regeneration_rounds", "loop_stop_reason", "suggestion_history",
                      "current_suggestion_ids", "final_accepted_ids"):
            data.pop(field)
        restored = RunState.model_validate(data)
        self.assertEqual(restored.schema_version, "run_v1")
        self.assertEqual(restored.max_regenerations, 0)
        self.assertEqual(restored.requests, 5)

    def test_pacing_is_shared_between_initial_work_and_regeneration_rounds(self):
        with patch("rerank.time.sleep") as sleep:
            state, calls, *_ = self.run_flow(interval_seconds=20, reject_replacements=True)
        self.assertEqual(len(calls), 9)
        self.assertEqual(sleep.call_count, 8)
        self.assertTrue(all(0 < call.args[0] <= 20 for call in sleep.call_args_list))
        self.assertEqual(state.output_tokens_reserved, 7168)

    def test_unfinished_generation_is_not_applied_or_retried_and_retains_usage(self):
        for finish in ("MAX_TOKENS", "SAFETY"):
            def override(schema, _prompt, payload, *, finish=finish):
                if schema == "HeadlineRegeneration":
                    return httpx.Response(200, json={
                        "candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}, "finishReason": finish}],
                        "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 10, "totalTokenCount": 110},
                    })
                return payload

            with self.subTest(finish=finish):
                state, calls, *_ = self.run_flow(override=override)
                self.assertEqual(len(calls), 6)
                self.assertEqual(state.status, "incomplete")
                self.assertEqual(state.reported_token_usage["total_token_count"], 660)
                self.assertTrue(state.token_usage_complete["total_token_count"])
                self.assertIn("headline-1-v0", state.current_suggestion_ids)

    def test_unchanged_link_with_new_reason_is_not_a_repair(self):
        def override(schema, _prompt, payload):
            if schema == "LinkRegeneration":
                payload["decisions"][0]["replacement"] = {"id": 42, "classification": "related", "usefulness": 4}
            return payload

        state, calls, *_ = self.run_flow(rejected=("link-1",), override=override)
        self.assertEqual(len(calls), 6)
        self.assertEqual(state.loop_stop_reason, "withdrawn_or_unchanged")
        self.assertFalse(next(item for item in current_items(state) if item.kind == "link").retryable)


class LoopBudgetAndCliTests(unittest.TestCase):
    def test_atomic_output_reservation_in_parallel(self):
        budget = GraphRequestBudget(max_requests=4, max_output_tokens=1024, interval_seconds=0)
        barrier = threading.Barrier(4, timeout=3)

        def reserve(index):
            stage = budget.for_stage(str(index), 512)
            barrier.wait()
            try:
                stage.reserve()
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(max_workers=4) as pool:
            admitted = list(pool.map(reserve, range(4)))
        self.assertEqual(sum(admitted), 2)
        self.assertEqual((budget.used, budget.output_tokens_used), (2, 1024))

    def test_dry_run_shows_loop_limits_without_clients_or_api_key(self):
        for executor in EXECUTORS:
            with (
                self.subTest(executor=executor),
                patch("sys.argv", ["orchestrate.py", "60", "--executor", executor, "--dry-run",
                                   "--max-regenerations", "1", "--max-requests", "9", "--max-output-tokens", "7936"]),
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
                self.assertIn("Requests 0, limit 9", output.getvalue())
                self.assertIn("0/7936 reserved", output.getvalue())
                self.assertIn("Regeneration rounds 0/1", output.getvalue())
                self.assertIn("up to 4 requests", output.getvalue())
                self.assertIn("regeneration routes remain unresolved", output.getvalue())

    def test_invalid_round_limits_are_rejected_before_database_access(self):
        for executor in EXECUTORS:
            for limit in (-1, 3, True, 1.5):
                conn = database()
                with self.subTest(executor=executor, limit=limit), self.assertRaises(ValueError):
                    if executor == "graph":
                        run_graph_pipeline(conn, None, 60, max_regenerations=limit)
                    else:
                        run_pipeline(conn, None, 60, max_regenerations=limit)
                conn.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
