"""Optional real-Postgres tests; never use the application's DATABASE_URL.

DISCOVER_TEST_DATABASE_URL must name an isolated localhost database called
discover_agent_task10. The suite applies migrations to that disposable database.
"""

import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict

from persistence import (
    EditorDecisionInput, PersistenceError, check_storage, decision_history,
    load_run, persist_run, record_editor_decision,
)
from test_persistence import saved_state


TEST_DSN = os.getenv("DISCOVER_TEST_DATABASE_URL")


@unittest.skipUnless(TEST_DSN, "Set DISCOVER_TEST_DATABASE_URL for the isolated Postgres tests")
class PostgresPersistenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        settings = conninfo_to_dict(TEST_DSN)
        if settings.get("host") not in {"127.0.0.1", "localhost", "::1"} or settings.get("dbname") != "discover_agent_task10":
            raise RuntimeError("Integration tests require the isolated localhost discover_agent_task10 database.")
        cls.root = Path(__file__).resolve().parents[1]
        with psycopg.connect(TEST_DSN, connect_timeout=5, autocommit=True) as conn:
            for name in ("001_create_articles.sql", "002_add_embeddings.sql"):
                conn.execute((cls.root / "sql" / name).read_text(), prepare=False)
            if conn.execute("select to_regclass('public.agent_runs')").fetchone()[0] is None:
                conn.execute((cls.root / "sql" / "003_persist_runs_and_decisions.sql").read_text(), prepare=False)
            check_storage(conn)
            conn.execute("insert into public.articles (id, url, title, body) values (60, 'https://example.test/60', 'Winter proposal', 'Proposal evidence') on conflict (id) do nothing")

    def setUp(self):
        self.conn = psycopg.connect(TEST_DSN, connect_timeout=5)
        # Helpers use savepoints inside this transaction; each test rolls back.
        self.conn.execute("select 1")

    def tearDown(self):
        self.conn.rollback()
        self.conn.close()

    def test_complete_and_incomplete_snapshot_roundtrip_preserves_usage(self):
        for status in ("complete", "incomplete"):
            with self.subTest(status=status):
                state = saved_state(status)
                self.assertTrue(persist_run(self.conn, state))
                self.assertEqual(load_run(self.conn, state.run_id), state)
                row = self.conn.execute(
                    "select article_id, status, reported_token_usage, token_usage_complete from public.agent_runs where run_id = %s",
                    (state.run_id,),
                ).fetchone()
                self.assertEqual(row[:2], (60, status))
                self.assertEqual(row[2]["total_token_count"], 123)
                self.assertEqual(row[3]["total_token_count"], status == "complete")

    def test_all_versions_reasons_and_current_flags_are_stored(self):
        state = saved_state()
        persist_run(self.conn, state)
        rows = self.conn.execute(
            "select version_id, parent_id, suggestion, review_status, reasons, is_current, is_final_accepted from public.agent_suggestions where run_id = %s",
            (state.run_id,),
        ).fetchall()
        by_id = {row[0]: row[1:] for row in rows}
        self.assertEqual(len(rows), 5)
        self.assertEqual(by_id["headline-1-v0"][2], "rejected")
        self.assertEqual(by_id["headline-1-v1"][0], "headline-1-v0")
        self.assertEqual(by_id["headline-1-v1"][-2:], (True, True))
        self.assertIsNone(by_id["tag-2-v1"][1])
        self.assertEqual(by_id["tag-2-v1"][2], "withdrawn")
        self.assertEqual(by_id["tag-2-v0"][3], ["Not in the controlled vocabulary."])

    def test_same_run_is_idempotent_and_conflicting_run_rolls_back(self):
        state = saved_state()
        self.assertTrue(persist_run(self.conn, state))
        self.assertFalse(persist_run(self.conn, state))
        changed = state.model_copy(deep=True)
        changed.requests += 1
        with self.assertRaises(PersistenceError):
            persist_run(self.conn, changed)
        self.assertEqual(load_run(self.conn, state.run_id), state)
        self.assertEqual(self.conn.execute("select count(*) from public.agent_suggestions where run_id = %s", (state.run_id,)).fetchone()[0], 5)

    def test_failure_after_first_version_rolls_back_run_and_all_suggestions(self):
        conn = self.conn

        class FailingConnection:
            count = 0

            def transaction(self):
                return conn.transaction()

            def execute(self, query, params):
                if "insert into public.agent_suggestions" in query:
                    self.count += 1
                    if self.count == 2:
                        raise psycopg.errors.CheckViolation("Injected failure after a real suggestion insert")
                return conn.execute(query, params)

        state = saved_state()
        with self.assertRaises(psycopg.Error):
            persist_run(FailingConnection(), state)
        self.assertEqual(self.conn.execute("select count(*) from public.agent_runs where run_id = %s", (state.run_id,)).fetchone()[0], 0)
        self.assertEqual(self.conn.execute("select count(*) from public.agent_suggestions where run_id = %s", (state.run_id,)).fetchone()[0], 0)

    def test_missing_article_run_keeps_requested_id_without_a_dangling_foreign_key(self):
        state = saved_state("incomplete")
        state.article_id = 999999
        state.source = None
        state.suggestion_history = []
        state.current_suggestion_ids = []
        state.final_accepted_ids = []
        persist_run(self.conn, state)
        self.assertEqual(self.conn.execute("select requested_article_id, article_id from public.agent_runs where run_id = %s", (state.run_id,)).fetchone(), (999999, None))

    def test_parent_fk_allows_arbitrary_history_order_but_not_an_unknown_parent(self):
        state = saved_state()
        state.suggestion_history.reverse()
        persist_run(self.conn, state)
        with self.assertRaises(psycopg.errors.ForeignKeyViolation), self.conn.transaction():
            self.conn.execute("update public.agent_suggestions set parent_id = 'missing' where run_id = %s and version_id = 'headline-1-v1'", (state.run_id,))
            self.conn.execute("set constraints all immediate")

    def test_editor_changes_append_and_never_change_machine_verdicts(self):
        state = saved_state()
        persist_run(self.conn, state)
        accept = EditorDecisionInput(run_id=state.run_id, version_id="tag-1-v0", decision="accept", editor_id="owner")
        reject = EditorDecisionInput(run_id=state.run_id, version_id="tag-1-v0", decision="reject", editor_id="owner", note="Changed judgment.")
        self.assertTrue(record_editor_decision(self.conn, accept))
        self.assertFalse(record_editor_decision(self.conn, accept))
        self.assertTrue(record_editor_decision(self.conn, reject))
        history = decision_history(self.conn, state.run_id)
        self.assertEqual([item["decision"] for item in history], ["accept", "reject"])
        self.assertLess(history[0]["event_no"], history[1]["event_no"])
        self.assertIsNotNone(history[0]["decided_at"])
        self.assertEqual(load_run(self.conn, state.run_id), state)
        self.assertEqual(self.conn.execute("select review_status from public.agent_suggestions where run_id = %s and version_id = 'tag-1-v0'", (state.run_id,)).fetchone()[0], "unreviewed")

    def test_conflicting_decision_id_does_not_overwrite_history(self):
        state = saved_state()
        persist_run(self.conn, state)
        first = EditorDecisionInput(run_id=state.run_id, version_id="headline-1-v1", decision="accept", editor_id="owner")
        record_editor_decision(self.conn, first)
        changed = first.model_copy(update={"decision": "reject"})
        with self.assertRaises(PersistenceError):
            record_editor_decision(self.conn, changed)
        self.assertEqual([item["decision"] for item in decision_history(self.conn, state.run_id)], ["accept"])

    def test_database_rejects_updates_and_deletes_to_editor_history(self):
        state = saved_state()
        persist_run(self.conn, state)
        decision = EditorDecisionInput(run_id=state.run_id, version_id="headline-1-v1", decision="accept", editor_id="owner")
        record_editor_decision(self.conn, decision)
        for query in ("update public.editor_decisions set decision = 'reject' where decision_id = %s",
                      "delete from public.editor_decisions where decision_id = %s"):
            with self.subTest(query=query), self.assertRaises(psycopg.errors.ObjectNotInPrerequisiteState), self.conn.transaction():
                self.conn.execute(query, (decision.decision_id,))
        self.assertEqual(len(decision_history(self.conn, state.run_id)), 1)

    def test_decision_fk_cannot_point_to_a_version_from_another_run(self):
        state = saved_state()
        persist_run(self.conn, state)
        decision = EditorDecisionInput(run_id="unknown-run", version_id="headline-1-v1", decision="accept", editor_id="owner")
        with self.assertRaises(psycopg.errors.ForeignKeyViolation), self.conn.transaction():
            self.conn.execute("insert into public.editor_decisions (decision_id, run_id, version_id, decision, editor_id) values (%s, %s, %s, %s, %s)",
                              (decision.decision_id, decision.run_id, decision.version_id, decision.decision, decision.editor_id))

    def test_sql_constraints_reject_multiple_current_versions(self):
        state = saved_state()
        persist_run(self.conn, state)
        with self.assertRaises(psycopg.errors.UniqueViolation), self.conn.transaction():
            self.conn.execute("update public.agent_suggestions set is_current = true where run_id = %s and version_id = 'headline-1-v0'", (state.run_id,))

    def test_row_security_is_enabled_without_browser_policies(self):
        rows = self.conn.execute("select relname, relrowsecurity from pg_class where oid in ('public.agent_runs'::regclass, 'public.agent_suggestions'::regclass, 'public.editor_decisions'::regclass)").fetchall()
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row[1] for row in rows))
        self.assertEqual(self.conn.execute("select count(*) from pg_policies where schemaname = 'public' and tablename in ('agent_runs', 'agent_suggestions', 'editor_decisions')").fetchone()[0], 0)

    def test_concurrent_run_imports_commit_one_complete_snapshot(self):
        state = saved_state()
        barrier = threading.Barrier(2, timeout=5)

        def save():
            with psycopg.connect(TEST_DSN, autocommit=True, connect_timeout=5) as conn:
                barrier.wait()
                return persist_run(conn, state)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: save(), range(2)))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(self.conn.execute("select count(*) from public.agent_suggestions where run_id = %s", (state.run_id,)).fetchone()[0], 5)
        self.assertEqual(load_run(self.conn, state.run_id), state)

    def test_concurrent_delivery_of_same_editor_event_is_recorded_once(self):
        state = saved_state()
        with psycopg.connect(TEST_DSN, autocommit=True) as conn:
            persist_run(conn, state)
        decision = EditorDecisionInput(run_id=state.run_id, version_id="headline-1-v1", decision="accept", editor_id="owner")
        barrier = threading.Barrier(2, timeout=5)

        def record():
            with psycopg.connect(TEST_DSN, autocommit=True, connect_timeout=5) as conn:
                barrier.wait()
                return record_editor_decision(conn, decision)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: record(), range(2)))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(len(decision_history(self.conn, state.run_id)), 1)


if __name__ == "__main__":
    unittest.main()
