import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from graph_budget import BudgetStopped, GraphRequestBudget
from graph_executor import Edge, Node, NodeOutcome, execute_graph


class ExecutorTests(unittest.TestCase):
    def test_invalid_graphs_fail_before_any_node_runs(self):
        run = Mock()
        examples = [
            ([], []),
            ([Node("a", run), Node("a", run)], []),
            ([Node("Bad node", run)], []),
            ([Node("a", run)], [Edge("a", "missing")]),
            ([Node("a", run)], [Edge("a", "a")]),
            ([Node("a", run), Node("b", run)], [Edge("a", "b"), Edge("b", "a")]),
            ([Node("a", run), Node("b", run)], [Edge("a", "b"), Edge("a", "b")]),
            ([Node("a", None)], []),
            ([Node("a", run), Node("b", run)], [Edge("a", "b", condition=True)]),
        ]
        for nodes, edges in examples:
            with self.subTest(nodes=nodes), self.assertRaises(ValueError):
                execute_graph(nodes, edges)
        run.assert_not_called()

    def test_parallel_nodes_overlap_and_join_runs_once_on_controller(self):
        barrier = threading.Barrier(3, timeout=3)
        controller = threading.get_ident()
        worker_ids, callback_ids, joins = [], [], []

        def worker(name):
            def run(_):
                worker_ids.append(threading.get_ident())
                barrier.wait()
                return name
            return run

        def join(outcomes):
            joins.append(threading.get_ident())
            self.assertTrue(all(outcomes[name].status == "completed" for name in ("a", "b", "c")))
            return tuple(outcomes[name].value for name in ("a", "b", "c"))

        outcomes = execute_graph(
            [Node(name, worker(name), background=True) for name in ("a", "b", "c")] + [Node("join", join)],
            [Edge(name, "join") for name in ("a", "b", "c")],
            on_start=lambda _: callback_ids.append(threading.get_ident()),
            on_result=lambda *_: callback_ids.append(threading.get_ident()),
        )
        self.assertEqual(outcomes["join"].value, ("a", "b", "c"))
        self.assertEqual(len(set(worker_ids)), 3)
        self.assertNotIn(controller, worker_ids)
        self.assertEqual(set(callback_ids), {controller})
        self.assertEqual(joins, [controller])

    def test_inactive_branch_is_terminal_and_does_not_block_join(self):
        skipped = Mock()
        join = Mock(return_value="joined")
        outcomes = execute_graph(
            [Node("start", lambda _: True), Node("active", lambda _: "value"),
             Node("inactive", skipped), Node("join", join)],
            [Edge("start", "active"), Edge("start", "inactive", lambda _: False),
             Edge("active", "join"), Edge("inactive", "join")],
        )
        skipped.assert_not_called()
        join.assert_called_once()
        self.assertEqual(outcomes["inactive"].status, "skipped")
        self.assertEqual(outcomes["join"].value, "joined")

    def test_failed_parent_blocks_normal_edge_and_explicit_cleanup_still_runs(self):
        blocked = Mock()

        def fail(_):
            raise ValueError("internal error")

        outcomes = execute_graph(
            [Node("source", fail), Node("blocked", blocked), Node("cleanup", lambda _: "saved")],
            [Edge("source", "blocked"), Edge("source", "cleanup", lambda _: True)],
        )
        blocked.assert_not_called()
        self.assertEqual(outcomes["source"].status, "failed")
        self.assertEqual(outcomes["cleanup"].value, "saved")

    def test_bad_condition_becomes_a_failed_node_without_running_it(self):
        target = Mock()
        outcomes = execute_graph(
            [Node("source", lambda _: None), Node("target", target)],
            [Edge("source", "target", lambda _: "yes")],
        )
        target.assert_not_called()
        self.assertEqual(outcomes["target"].status, "failed")

    def test_partial_result_can_accompany_failure(self):
        outcome = NodeOutcome("failed", value={"kept": True}, detail="Safe failure")
        results = execute_graph([Node("partial", lambda _: outcome)], [])
        self.assertEqual(results["partial"], outcome)


class ConcurrentBudgetTests(unittest.TestCase):
    def test_concurrent_reservations_cannot_exceed_total_limit(self):
        budget = GraphRequestBudget(max_requests=3, interval_seconds=0)
        barrier = threading.Barrier(8, timeout=3)

        def reserve(index):
            stage = budget.for_stage(str(index))
            barrier.wait()
            try:
                stage.reserve()
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(max_workers=8) as pool:
            admitted = list(pool.map(reserve, range(8)))
        self.assertEqual(sum(admitted), 3)
        self.assertEqual(budget.used, 3)

    def test_each_stage_has_one_attempt_and_its_own_count(self):
        budget = GraphRequestBudget(max_requests=5, interval_seconds=0)
        a, b = budget.for_stage("a"), budget.for_stage("b")
        self.assertIs(a, budget.for_stage("a"))
        a.reserve()
        b.reserve()
        self.assertEqual((a.used, b.used, budget.used), (1, 1, 2))
        with self.assertRaisesRegex(ValueError, "one request"):
            a.reserve()
        self.assertEqual(budget.used, 2)

    def test_pacing_waits_for_remaining_interval_and_rechecks_clock(self):
        now = [0.0]
        budget = GraphRequestBudget(max_requests=2, interval_seconds=20, clock=lambda: now[0])
        budget.for_stage("a").reserve()
        now[0] = 5

        def advance(timeout):
            now[0] += timeout

        with patch.object(budget._condition, "wait", side_effect=advance) as wait:  # pylint: disable=protected-access  # Coordinated budget internals.
            budget.for_stage("b").reserve()
        wait.assert_called_once_with(timeout=15)
        self.assertEqual(budget.last_request_at, 20)
        self.assertEqual(budget.used, 2)

    def test_cancellation_wakes_waiting_request_without_spending_it(self):
        budget = GraphRequestBudget(max_requests=2, interval_seconds=20)
        first, second = budget.for_stage("first"), budget.for_stage("second")
        first.reserve()
        waiting = threading.Event()
        original_wait = budget._condition.wait  # pylint: disable=protected-access  # Coordinated budget internals.

        def wait(timeout):
            waiting.set()
            return original_wait(timeout)

        with patch.object(budget._condition, "wait", side_effect=wait), ThreadPoolExecutor(max_workers=1) as pool:  # pylint: disable=protected-access  # Coordinated budget internals.
            pending = pool.submit(second.reserve)
            try:
                self.assertTrue(waiting.wait(2))
            finally:
                budget.stop()
            with self.assertRaises(BudgetStopped):
                pending.result(timeout=2)
        self.assertEqual((first.used, second.used, budget.used), (1, 0, 1))
        self.assertTrue(budget.stopped)


if __name__ == "__main__":
    unittest.main()
