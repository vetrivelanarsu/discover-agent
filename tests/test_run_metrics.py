"""Cost and timing tests use synthetic usage and mocked model transports."""

import json
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import psycopg
from pydantic import ValidationError

import test_graph_pipeline as graph_tests
import test_orchestrate as pipeline_tests
import test_review_loop as loop_tests
from graph_pipeline import run_graph_pipeline
from orchestrate import new_run, run_pipeline
from persistence import PersistenceError, persist_run, prepare_snapshot
from rerank import MODEL, RequestBudget
from run_metrics import (
    ModelRate, Pricing, RunMetrics, RunTimer, estimate_cost, load_pricing, main,
    token_counts,
)
from shared_state import ModelAttempt, RunState
from test_persistence import connection, saved_state


def price(model=MODEL):
    return Pricing(schema_version="pricing_v1", as_of="2027-01-01", currency="USD",
                   basis="standard_uncached_text", source="Synthetic test rates",
                   models={model: ModelRate(input_per_million="1", output_per_million="2", free_tier_available=True)})


def usage(prompt=100, candidates=10, thoughts=None, total=110):
    return dict(zip(("prompt_token_count", "candidates_token_count", "thoughts_token_count", "total_token_count"),
                    (prompt, candidates, thoughts, total), strict=True))


def sample(usages=None):
    state = new_run(60, MODEL, RequestBudget(max_requests=5, interval_seconds=0))
    state.status = "complete"
    for index, tokens in enumerate(usages if usages is not None else [usage()]):
        state.model_attempts.append(ModelAttempt(attempt_id=f"attempt-{index}", stage="headlines", round=0,
                                                prompt_version="headline_v1", status="completed", requests=1,
                                                output_token_cap=512, token_usage=tokens))
    state.requests = len(state.model_attempts)
    return state


class CostTests(unittest.TestCase):
    def test_versioned_default_prices_match_checked_standard_text_rates(self):
        rates = load_pricing()
        self.assertEqual(str(rates.as_of), "2027-01-01")
        self.assertEqual(rates.models["gemini-3.5-flash-lite"].input_per_million, Decimal("0.30"))
        self.assertEqual(rates.models["gemini-3.6-flash"].output_per_million, Decimal("7.50"))

    def test_thinking_output_is_included_once_and_missing_thoughts_can_use_total(self):
        for tokens in (usage(thoughts=20, total=130), usage(thoughts=None, total=130), usage(thoughts=20, total=None)):
            with self.subTest(tokens=tokens):
                result = estimate_cost(sample([tokens]), price(), "paid")
                self.assertEqual(result.estimated_cost_usd, Decimal("0.000160"))
                self.assertEqual(result.attempts[0].output_tokens_including_thinking, 30)
                self.assertTrue(result.complete)

    def test_missing_or_inconsistent_tokens_never_become_zero_cost(self):
        cases = [{}, usage(prompt=None), usage(total=None), usage(total=90), usage(total=105),
                 usage(thoughts=50), usage(thoughts=20, total=110), usage(prompt=True), usage(candidates=-1)]
        for tokens in cases:
            with self.subTest(tokens=tokens):
                self.assertIsNone(token_counts(tokens))
                state = sample()
                state.model_attempts[0].token_usage = tokens
                result = estimate_cost(state, price(), "paid")
                self.assertIsNone(result.estimated_cost_usd)
                self.assertEqual(result.unknown_requests, 1)
                self.assertFalse(result.complete)

    def test_explicit_zero_tokens_is_distinct_from_missing_tokens(self):
        result = estimate_cost(sample([usage(0, 0, 0, 0)]), price(), "paid")
        self.assertEqual(result.estimated_cost_usd, Decimal(0))
        self.assertTrue(result.complete)

    def test_failed_calls_with_unknown_usage_preserve_only_priced_subtotal(self):
        state = sample([usage(), {}])
        state.model_attempts[1].status = "failed"
        result = estimate_cost(state, price(), "paid")
        self.assertEqual(result.known_cost_usd, Decimal("0.000120"))
        self.assertEqual((result.priced_requests, result.unknown_requests), (1, 1))
        self.assertIsNone(result.estimated_cost_usd)
        self.assertIsNone(result.paid_reference_usd)

    def test_invalid_response_can_still_have_billable_reported_usage(self):
        state = sample()
        state.model_attempts[0].status = "failed"
        self.assertEqual(estimate_cost(state, price(), "paid").estimated_cost_usd, Decimal("0.000120"))

    def test_billing_tier_is_explicit_and_free_does_not_hide_unknown_requests(self):
        state = sample()
        unknown = estimate_cost(state, price())
        self.assertIsNone(unknown.estimated_cost_usd)
        self.assertEqual(unknown.paid_reference_usd, Decimal("0.000120"))
        free = estimate_cost(state, price(), "free")
        self.assertEqual(free.estimated_cost_usd, Decimal(0))
        self.assertEqual(free.paid_reference_usd, Decimal("0.000120"))
        self.assertIsNone(estimate_cost(sample([{}]), price(), "free").estimated_cost_usd)

    def test_unknown_model_and_unsupported_free_tier_remain_unknown(self):
        state = sample()
        state.requested_model = "future-model"
        self.assertIsNone(estimate_cost(state, price(), "paid").estimated_cost_usd)
        rates = price("future-model")
        rates.models["future-model"].free_tier_available = False
        self.assertIsNone(estimate_cost(state, rates, "free").estimated_cost_usd)
        state.requested_model = "models/" + MODEL
        self.assertEqual(estimate_cost(state, price(), "paid").priced_requests, 1)

    def test_no_requests_cost_zero_even_without_model_rates(self):
        state = sample([])
        state.requested_model = "future-model"
        result = estimate_cost(state, price())
        self.assertTrue(result.complete)
        self.assertEqual(result.estimated_cost_usd, 0)

    def test_inconsistent_ledger_and_aggregated_calls_cannot_look_complete(self):
        state = sample()
        state.requests = 2
        result = estimate_cost(state, price(), "paid")
        self.assertIsNone(result.estimated_cost_usd)
        self.assertEqual(result.priced_requests, 0)
        state.model_attempts = []
        state.stages["headlines"].requests = 2
        state.stages["headlines"].token_usage = usage()
        result = estimate_cost(state, price(), "paid")
        self.assertEqual(result.unknown_requests, 2)
        self.assertIsNone(result.estimated_cost_usd)

    def test_price_validation_rejects_nonfinite_and_negative_rates(self):
        for value in ("NaN", "Infinity", "-1"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                ModelRate(input_per_million=value, output_per_million="1", free_tier_available=True)
        data = price().model_dump(mode="json")
        data["currency"] = "EUR"
        with self.assertRaises(ValidationError):
            Pricing.model_validate(data)


class TimingTests(unittest.TestCase):
    def test_elapsed_uses_monotonic_clock_when_wall_clock_moves_back(self):
        start = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
        end = datetime(2027, 1, 1, 11, tzinfo=timezone.utc)
        with patch("run_metrics.time") as clock, patch("run_metrics.datetime") as dates:
            clock.perf_counter.side_effect = [100, 104.75]
            dates.now.side_effect = [start, end]
            state = RunTimer().finish(sample(), price(), "paid")
        self.assertEqual(state.metrics.elapsed_seconds, 4.75)
        self.assertEqual(state.metrics.started_at, start)
        self.assertEqual(state.metrics.finished_at, end)

    def test_both_executors_measure_whole_pipeline_and_preserve_failure_costs(self):
        for runner in (pipeline_tests.PipelineTests(), graph_tests.GraphPipelineTests()):
            with self.subTest(runner=type(runner).__name__), patch("run_metrics.time") as clock:
                clock.perf_counter.side_effect = [100, 112.5]
                state, *_ = runner.run_flow()
                self.assertEqual(state.metrics.elapsed_seconds, 12.5)
                self.assertEqual(state.metrics.cost.priced_requests, 5)
                self.assertEqual(state.metrics.cost.paid_reference_usd, Decimal("0.000275"))
                self.assertIsNone(state.metrics.cost.estimated_cost_usd)
        failed, *_ = pipeline_tests.PipelineTests().run_flow(fail_schema="HeadlineResponse")
        self.assertGreaterEqual(failed.metrics.elapsed_seconds, 0)
        self.assertEqual(failed.metrics.cost.unknown_requests, 1)
        self.assertEqual(failed.metrics.cost.priced_requests, 1)

    def test_regeneration_time_and_cost_are_inside_the_same_run(self):
        for executor in ("sequential", "graph"):
            with self.subTest(executor=executor), patch("run_metrics.time") as clock:
                clock.perf_counter.side_effect = [10, 40]
                state, calls, *_ = loop_tests.ReviewLoopTests().run_flow(executor, max_requests=7, output_tokens=5632)
                self.assertEqual(state.metrics.elapsed_seconds, 30)
                self.assertEqual(len(calls), 7)
                self.assertEqual(state.metrics.cost.priced_requests, 7)
                self.assertEqual(state.metrics.cost.paid_reference_usd, Decimal("0.000385"))

    def test_dry_run_records_preparation_time_and_zero_requests(self):
        for executor in (run_pipeline, run_graph_pipeline):
            conn = pipeline_tests.database()
            with self.subTest(executor=executor.__name__), patch("orchestrate.register_vector"), patch("run_metrics.time") as clock:
                clock.perf_counter.side_effect = [1, 1.25]
                state = executor(conn, None, 60, dry_run=True, billing_tier="free")
                self.assertEqual(state.status, "planned")
                self.assertEqual(state.metrics.elapsed_seconds, 0.25)
                self.assertTrue(state.metrics.dry_run)
                self.assertEqual(state.metrics.cost.estimated_cost_usd, 0)
                self.assertEqual(state.requests, 0)

    def test_invalid_tier_stops_before_database_or_model_work(self):
        conn = Mock()
        for executor in (run_pipeline, run_graph_pipeline):
            with self.subTest(executor=executor.__name__), self.assertRaises(ValueError):
                executor(conn, None, 60, billing_tier="invented")
        conn.execute.assert_not_called()


class SavedMetricsTests(unittest.TestCase):
    def test_connection_failure_records_setup_time_without_claiming_pipeline_execution(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "failed.json"
            with patch("sys.argv", ["orchestrate.py", "60", "--output", str(path)]), \
                 patch("orchestrate.load_dotenv"), patch.dict("os.environ", {"DATABASE_URL": "test-db", "GEMINI_API_KEY": "test-key"}), \
                 patch("orchestrate.psycopg.connect", side_effect=psycopg.OperationalError("private detail")), \
                 patch("run_metrics.time") as clock, patch("sys.stdout", new_callable=StringIO) as stdout, self.assertRaises(SystemExit):
                clock.perf_counter.side_effect = [10, 13]
                pipeline_tests.main()
            saved = RunState.model_validate_json(path.read_text())
            self.assertEqual(saved.metrics.elapsed_seconds, 3)
            self.assertEqual(saved.metrics.timing_scope, "connection_setup")
            self.assertEqual(saved.metrics.cost.estimated_cost_usd, 0)
            self.assertNotIn("private detail", stdout.getvalue())

    def test_metrics_roundtrip_and_legacy_null_metrics_are_compatible(self):
        state = saved_state()
        data = state.model_dump(mode="json")
        data.pop("metrics")
        legacy = RunState.model_validate(data)
        self.assertIsNone(legacy.metrics)
        conn = connection()
        conn.execute.side_effect = [Mock(fetchone=Mock(return_value=None)), Mock(fetchone=Mock(return_value=(data,)))]
        self.assertFalse(persist_run(conn, legacy))
        state.metrics = RunMetrics(cost=estimate_cost(state, price(), "paid"))
        self.assertEqual(prepare_snapshot(state).metrics, state.metrics)
        self.assertEqual(RunState.model_validate_json(state.model_dump_json()).metrics, state.metrics)
        conn = connection()
        conn.execute.side_effect = [Mock(fetchone=Mock(return_value=None)), Mock(fetchone=Mock(return_value=(data,)))]
        with self.assertRaises(PersistenceError):
            persist_run(conn, state)

    def test_replay_uses_saved_rates_unless_explicitly_repriced_and_preserves_input(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            state = sample()
            state.metrics = RunMetrics(cost=estimate_cost(state, price(), "unknown"))
            source = folder / "run.json"
            source.write_text(state.model_dump_json())
            before = source.read_bytes()
            output = folder / "metrics.json"
            with patch("run_metrics.load_pricing", side_effect=AssertionError("Use saved rates")), patch("builtins.print"):
                self.assertEqual(main([str(source), "--billing-tier", "paid", "--output", str(output)]), 0)
            data = json.loads(output.read_text())["metrics"]
            self.assertEqual(data["cost"]["estimated_cost_usd"], "0.00012")
            self.assertIsNone(data["elapsed_seconds"])
            self.assertEqual(source.read_bytes(), before)
            with patch("builtins.print"):
                self.assertEqual(main([str(source), "--output", str(output)]), 1)
            self.assertEqual(source.read_bytes(), before)

    def test_old_saved_run_replay_reports_unknown_time_and_partial_cost_without_network(self):
        with TemporaryDirectory() as directory:
            source, output = Path(directory) / "run.json", Path(directory) / "report.json"
            state = sample([usage(), {}])
            data = state.model_dump(mode="json")
            data.pop("metrics")
            source.write_text(json.dumps(data))
            with patch("google.genai.Client", side_effect=AssertionError("No model calls")), \
                 patch("psycopg.connect", side_effect=AssertionError("No DB")), patch("sys.stdout", new_callable=StringIO) as stdout:
                self.assertEqual(main([str(source), "--billing-tier", "paid", "--output", str(output)]), 0)
            self.assertIn("Elapsed time not recorded", stdout.getvalue())
            metrics = json.loads(output.read_text())["metrics"]
            self.assertIsNone(metrics["elapsed_seconds"])
            self.assertIsNone(metrics["cost"]["estimated_cost_usd"])
            self.assertEqual(metrics["cost"]["unknown_requests"], 1)

    def test_invalid_pricing_cli_fails_before_any_external_work(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "bad.json"
            data = deepcopy(price().model_dump(mode="json"))
            data["models"][MODEL]["input_per_million"] = "-1"
            path.write_text(json.dumps(data))
            with patch("sys.argv", ["orchestrate.py", "60", "--pricing", str(path)]), \
                 patch("orchestrate.psycopg.connect") as connect, patch("orchestrate.load_dotenv") as environment, \
                 patch("sys.stderr", new_callable=StringIO), self.assertRaises(SystemExit):
                pipeline_tests.main()
            connect.assert_not_called()
            environment.assert_not_called()


if __name__ == "__main__":
    unittest.main()
