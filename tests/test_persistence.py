import unittest
from contextlib import nullcontext
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
from pydantic import ValidationError

import persistence
from orchestrate import main as orchestrate_main, new_run
from persistence import EditorDecisionInput, PersistenceError, persist_run, prepare_snapshot, record_editor_decision
from rerank import RequestBudget
from reviewer import ArticleEvidence
from shared_state import RunState, SuggestionVersion


def saved_state(status="complete"):
    state = new_run(60, "test-model", RequestBudget(max_requests=5, interval_seconds=0))
    state.status = status
    state.source = ArticleEvidence(id=60, title="Winter support proposal", body="The council proposes winter support.")
    state.requests = 2
    state.output_tokens_reserved = 768
    state.reported_token_usage["total_token_count"] = 123
    state.token_usage_complete["total_token_count"] = status == "complete"
    state.suggestion_history = [
        SuggestionVersion(version_id="headline-1-v0", lineage_id="headline-1", kind="headline", agent="headlines",
                          attempt=0, suggestion="Council approves winter aid", status="rejected", reviewed_by="model",
                          reasons=["The evidence describes a proposal."]),
        SuggestionVersion(version_id="headline-1-v1", lineage_id="headline-1", parent_id="headline-1-v0",
                          kind="headline", agent="headlines", attempt=1, suggestion="Council proposes winter aid",
                          status="accepted", reviewed_by="model", reasons=["Preserves uncertainty."]),
        SuggestionVersion(version_id="tag-1-v0", lineage_id="tag-1", kind="tag", agent="tags",
                          attempt=0, suggestion="public-policy", status="unreviewed"),
        SuggestionVersion(version_id="tag-2-v0", lineage_id="tag-2", kind="tag", agent="tags",
                          attempt=0, suggestion="sports", status="rejected", reviewed_by="code",
                          reasons=["Not in the controlled vocabulary."]),
        SuggestionVersion(version_id="tag-2-v1", lineage_id="tag-2", parent_id="tag-2-v0", kind="tag", agent="tags",
                          attempt=1, suggestion=None, status="withdrawn", reviewed_by="model",
                          reasons=["No supported replacement."], retryable=False),
    ]
    state.current_suggestion_ids = ["headline-1-v1", "tag-1-v0", "tag-2-v1"]
    state.final_accepted_ids = ["headline-1-v1"]
    return state


def connection():
    conn = Mock()
    conn.transaction.side_effect = lambda: nullcontext()
    return conn


class SnapshotTests(unittest.TestCase):
    def test_replacements_and_withdrawals_roundtrip_without_mutating_input(self):
        state = saved_state()
        original = state.model_dump_json()
        snapshot = prepare_snapshot(state)
        self.assertEqual(snapshot, state)
        self.assertEqual(state.model_dump_json(), original)
        self.assertEqual(RunState.model_validate_json(snapshot.model_dump_json()), state)

    def test_plans_and_running_states_are_not_persisted(self):
        for status in ("planned", "running"):
            state = saved_state()
            state.status = status
            conn = connection()
            with self.subTest(status=status), self.assertRaises(PersistenceError):
                persist_run(conn, state)
            conn.execute.assert_not_called()

    def test_invalid_history_is_rejected_before_database_access(self):
        def duplicate(state):
            state.suggestion_history.append(state.suggestion_history[0].model_copy())

        changes = [
            duplicate,
            lambda s: setattr(s.suggestion_history[1], "parent_id", "tag-1-v0"),
            lambda s: setattr(s.suggestion_history[1], "parent_id", "missing"),
            lambda s: setattr(s.suggestion_history[0], "parent_id", "tag-1-v0"),
            lambda s: setattr(s.suggestion_history[0], "agent", "tags"),
            lambda s: setattr(s.suggestion_history[0], "version_id", "other-id"),
            lambda s: setattr(s.suggestion_history[0], "suggestion", None),
            lambda s: setattr(s.suggestion_history[0], "reviewed_by", None),
            lambda s: setattr(s.suggestion_history[-1], "suggestion", "not withdrawn"),
            lambda s: setattr(s, "current_suggestion_ids", ["headline-1-v0"]),
            lambda s: setattr(s, "final_accepted_ids", ["tag-1-v0"]),
            lambda s: s.current_suggestion_ids.append(s.current_suggestion_ids[0]),
            lambda s: setattr(s.source, "id", 999),
        ]
        for change in changes:
            state = saved_state()
            change(state)
            conn = connection()
            with self.subTest(change=change), self.assertRaises(PersistenceError):
                persist_run(conn, state)
            conn.execute.assert_not_called()

    def test_old_run_without_history_is_normalized_locally(self):
        from test_orchestrate import PipelineTests

        state, *_ = PipelineTests().run_flow()
        state.suggestion_history = []
        state.current_suggestion_ids = []
        state.final_accepted_ids = []
        expected = len(state.review.items) + len(state.headlines.rejected) + len(state.tags.rejected)
        snapshot = prepare_snapshot(state)
        self.assertEqual(len(snapshot.suggestion_history), expected)
        self.assertTrue(any(item.reviewed_by == "code" for item in snapshot.suggestion_history))
        self.assertEqual(snapshot.reported_token_usage, state.reported_token_usage)
        self.assertEqual(state.suggestion_history, [])

    def test_failure_before_generation_does_not_invent_review_input(self):
        state = new_run(60, "test-model", RequestBudget(max_requests=5))
        state.status = "incomplete"
        state.error = "Load failed."
        self.assertIsNone(state.review_input)
        self.assertEqual(prepare_snapshot(state), state)

    def test_write_keeps_unknown_usage_and_all_version_flags(self):
        state = saved_state("incomplete")
        conn = connection()
        conn.execute.return_value.fetchone.return_value = (state.run_id,)
        self.assertTrue(persist_run(conn, state))
        conn.transaction.assert_called_once()
        calls = conn.execute.call_args_list
        self.assertEqual(len(calls), 1 + len(state.suggestion_history))
        run_values = calls[0].args[1]
        self.assertFalse(run_values[8].obj["total_token_count"])
        self.assertEqual(run_values[7].obj["total_token_count"], 123)
        by_id = {call.args[1][1]: call.args[1] for call in calls[1:]}
        self.assertEqual(by_id["headline-1-v1"][-2:], (True, True))
        self.assertEqual(by_id["headline-1-v0"][-2:], (False, False))
        self.assertEqual(by_id["tag-1-v0"][-2:], (True, False))
        self.assertIsNone(by_id["tag-2-v1"][7].obj)

    def test_identical_resave_is_noop_and_conflicting_content_cannot_overwrite(self):
        state = saved_state()
        for identical in (True, False):
            conn = connection()
            original = state.model_dump(mode="json")
            if not identical:
                original["requested_model"] = "different-model"
            conn.execute.side_effect = [Mock(fetchone=Mock(return_value=None)), Mock(fetchone=Mock(return_value=(original,)))]
            with self.subTest(identical=identical):
                if identical:
                    self.assertFalse(persist_run(conn, state))
                else:
                    with self.assertRaises(PersistenceError):
                        persist_run(conn, state)
                self.assertEqual(conn.execute.call_count, 2)


class EditorDecisionTests(unittest.TestCase):
    def test_editor_action_is_separate_from_machine_status(self):
        for machine_status in ("accepted", "rejected", "unreviewed"):
            conn = connection()
            decision = EditorDecisionInput(run_id="run", version_id="headline-1-v0", decision="reject", editor_id="owner")
            conn.execute.side_effect = [Mock(fetchone=Mock(return_value=(machine_status,))), Mock(fetchone=Mock(return_value=(decision.decision_id,)))]
            with self.subTest(status=machine_status):
                self.assertTrue(record_editor_decision(conn, decision))
                self.assertEqual(conn.execute.call_count, 2)
                self.assertTrue(conn.execute.call_args.args[0].lstrip().startswith("insert into public.editor_decisions"))

    def test_missing_or_withdrawn_version_cannot_receive_decision(self):
        for target in (None, ("withdrawn",)):
            conn = connection()
            conn.execute.return_value.fetchone.return_value = target
            with self.subTest(target=target), self.assertRaises(PersistenceError):
                record_editor_decision(conn, EditorDecisionInput(run_id="run", version_id="tag-1-v1", decision="accept", editor_id="owner"))
            self.assertEqual(conn.execute.call_count, 1)

    def test_delivery_id_is_idempotent_but_cannot_be_reused_for_changed_judgment(self):
        decision = EditorDecisionInput(run_id="run", version_id="headline-1-v0", decision="accept", editor_id="owner", note="Supported.")
        for previous in ("accept", "reject"):
            conn = connection()
            conn.execute.side_effect = [
                Mock(fetchone=Mock(return_value=("unreviewed",))),
                Mock(fetchone=Mock(return_value=None)),
                Mock(fetchone=Mock(return_value=("run", "headline-1-v0", previous, "owner", "Supported."))),
            ]
            with self.subTest(previous=previous):
                if previous == "accept":
                    self.assertFalse(record_editor_decision(conn, decision))
                else:
                    with self.assertRaises(PersistenceError):
                        record_editor_decision(conn, decision)

    def test_editor_input_is_validated_and_sql_uses_bound_parameters(self):
        for changes in ({"editor_id": "  "}, {"decision": "publish"}, {"note": "x" * 2001}, {"decision_id": "bad"}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                EditorDecisionInput(**{"run_id": "run", "version_id": "headline-1-v0", "decision": "accept", "editor_id": "owner", **changes})
        conn = connection()
        conn.execute.return_value.fetchone.return_value = ("unreviewed",)
        note = "'); delete from editor_decisions; --"
        record_editor_decision(conn, EditorDecisionInput(run_id="run", version_id="headline-1-v0", decision="accept", editor_id="owner", note=note))
        sql, params = conn.execute.call_args.args
        self.assertNotIn(note, sql)
        self.assertEqual(params[-1], note)


class PersistenceCliTests(unittest.TestCase):
    def test_import_reads_json_without_api_key_and_prints_safe_result(self):
        state = saved_state("incomplete")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "run.json"
            path.write_text(state.model_dump_json())
            with (
                patch("sys.argv", ["persistence.py", "save", str(path)]),
                patch("persistence.load_dotenv"),
                patch.dict("os.environ", {"DATABASE_URL": "test"}, clear=True),
                patch("persistence.psycopg.connect"),
                patch("persistence.persist_run", return_value=True) as save,
                patch("sys.stdout", new_callable=StringIO) as output,
            ):
                persistence.main()
            self.assertEqual(save.call_args.args[1].status, "incomplete")
            self.assertIn(state.run_id, output.getvalue())

    def test_bad_import_is_rejected_before_database_connection(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "run.json"
            path.write_text('{"private-input": "invalid-state"}')
            with (
                patch("sys.argv", ["persistence.py", "save", str(path)]),
                patch("persistence.load_dotenv"), patch.dict("os.environ", DATABASE_URL="test"),
                patch("persistence.psycopg.connect") as connect,
                patch("sys.stderr", new_callable=StringIO) as error,
                self.assertRaises(SystemExit),
            ):
                persistence.main()
            connect.assert_not_called()
            self.assertNotIn("private-input", error.getvalue())

    def test_decision_prints_retry_id_before_connection_failure_and_suppresses_details(self):
        decision_id = uuid4()
        with (
            patch("sys.argv", ["persistence.py", "decide", "run", "headline-1-v0", "accept", "--editor", "owner", "--decision-id", str(decision_id)]),
            patch("persistence.load_dotenv"), patch.dict("os.environ", DATABASE_URL="test"),
            patch("persistence.psycopg.connect", side_effect=psycopg.OperationalError("private-connection-detail")),
            patch("sys.stdout", new_callable=StringIO) as output,
            patch("sys.stderr", new_callable=StringIO) as error,
            self.assertRaises(SystemExit),
        ):
            persistence.main()
        self.assertIn(str(decision_id), output.getvalue())
        self.assertNotIn("private-connection-detail", output.getvalue() + error.getvalue())


class OrchestratorPersistenceTests(unittest.TestCase):
    def test_schema_preflight_stops_before_model_creation(self):
        with (
            patch("sys.argv", ["orchestrate.py", "60", "--persist"]),
            patch("orchestrate.load_dotenv"), patch.dict("os.environ", DATABASE_URL="test", GEMINI_API_KEY="test"),
            patch("orchestrate.psycopg.connect"),
            patch("orchestrate.check_storage", side_effect=psycopg.errors.UndefinedTable("private-schema-detail")),
            patch("orchestrate.genai.Client") as client,
            patch("orchestrate.run_pipeline") as run,
            patch("sys.stderr", new_callable=StringIO) as error,
            self.assertRaises(SystemExit),
        ):
            orchestrate_main()
        client.assert_not_called()
        run.assert_not_called()
        self.assertIn("003_persist_runs_and_decisions.sql", error.getvalue())
        self.assertNotIn("private-schema-detail", error.getvalue())

    def test_dry_run_rejects_persistence_without_connecting(self):
        with (
            patch("sys.argv", ["orchestrate.py", "60", "--persist", "--dry-run"]),
            patch("orchestrate.psycopg.connect") as connect,
            patch("sys.stderr", new_callable=StringIO), self.assertRaises(SystemExit),
        ):
            orchestrate_main()
        connect.assert_not_called()

    def invoke_save(self, executor, state, output, *, database_error=False, file_error=False):
        def persist(conn, actual):
            self.assertEqual(actual, state)
            if not file_error:
                self.assertEqual(RunState.model_validate_json(output.read_text()), state)
            if database_error:
                raise psycopg.OperationalError("private-write-detail")
            return True

        with (
            patch("sys.argv", ["orchestrate.py", "60", "--executor", executor, "--persist", "--output", str(output)]),
            patch("orchestrate.load_dotenv"), patch.dict("os.environ", DATABASE_URL="test", GEMINI_API_KEY="test"),
            patch("orchestrate.psycopg.connect"), patch("orchestrate.check_storage"), patch("orchestrate.genai.Client"),
            patch("orchestrate.run_pipeline", return_value=state),
            patch("graph_pipeline.run_graph_pipeline", return_value=state),
            patch("orchestrate.persist_run", side_effect=persist) as save,
            patch("sys.stdout", new_callable=StringIO) as stdout,
            patch("sys.stderr", new_callable=StringIO) as stderr,
        ):
            if file_error:
                with patch("orchestrate.save_run", side_effect=OSError("private-file-detail")), self.assertRaises(SystemExit):
                    orchestrate_main()
            elif database_error or state.status == "incomplete":
                with self.assertRaises(SystemExit) as stopped:
                    orchestrate_main()
                self.assertEqual(stopped.exception.code, 1)
            else:
                orchestrate_main()
            save.assert_called_once()
        return stdout.getvalue() + stderr.getvalue()

    def test_both_executors_save_complete_and_incomplete_runs_after_json(self):
        for executor in ("sequential", "graph"):
            for status in ("complete", "incomplete"):
                with self.subTest(executor=executor, status=status), TemporaryDirectory() as directory:
                    state = saved_state(status)
                    text = self.invoke_save(executor, state, Path(directory) / "run.json")
                    self.assertIn("Persisted", text)

    def test_database_failure_preserves_json_without_changing_generation_result(self):
        with TemporaryDirectory() as directory:
            state = saved_state()
            path = Path(directory) / "run.json"
            text = self.invoke_save("graph", state, path, database_error=True)
            self.assertEqual(RunState.model_validate_json(path.read_text()).status, "complete")
            self.assertIn("without regenerating", text)
            self.assertNotIn("private-write-detail", text)

    def test_file_failure_still_attempts_database_save(self):
        with TemporaryDirectory() as directory:
            text = self.invoke_save("sequential", saved_state(), Path(directory) / "run.json", file_error=True)
            self.assertIn("Persisted", text)
            self.assertNotIn("private-file-detail", text)


if __name__ == "__main__":
    unittest.main()
