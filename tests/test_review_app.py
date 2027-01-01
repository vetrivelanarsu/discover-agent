import http.client
import json
import threading
import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg

import review_app
from persistence import PersistenceError
from test_persistence import saved_state


class ReviewDataTests(unittest.TestCase):
    def test_run_list_has_bounded_pagination_and_parameterized_queries(self):
        conn = Mock()
        when = datetime(2027, 1, 1, tzinfo=timezone.utc)
        conn.execute.return_value.fetchall.return_value = [("a", 60, "Title", "incomplete", "graph", when), ("b", 61, None, "complete", "sequential", when)]
        result = review_app.list_runs(conn, limit=1, offset=20)
        self.assertEqual(result["next_offset"], 21)
        self.assertEqual(result["runs"][0]["run_id"], "a")
        self.assertEqual(conn.execute.call_args.args[1], (2, 20))

    def test_detail_uses_saved_source_and_includes_only_relevant_link_evidence(self):
        from rerank import RetrievedCandidate
        from reviewer import ReviewLink

        state = saved_state()
        state.suggestion_history[0].kind = "link"
        state.suggestion_history[0].suggestion = ReviewLink(id=42, classification="related", usefulness=4)
        state.link_candidates = [RetrievedCandidate(id=index, title=f"Article {index}", body=f"Evidence {index}", similarity=.8) for index in (42, 43)]
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = (datetime.now(timezone.utc),)
        with patch("review_app.load_run", return_value=state), patch("review_app.decision_history", return_value=[]):
            result = review_app.run_detail(conn, state.run_id)
        self.assertEqual(set(result["link_targets"]), {42})
        self.assertEqual(result["state"]["source"]["body"], state.source.body)
        self.assertNotIn("link_candidates", result["state"])

    def test_decision_identity_comes_from_server_and_preserves_delivery_id(self):
        decision_id = uuid4()
        request = review_app.DecisionRequest(decision_id=decision_id, version_id="headline-1-v0", decision="accept", note="My judgment.")
        with patch("review_app.record_editor_decision", return_value=False) as record, patch("review_app.decision_history", return_value=[{"event_no": 1}]):
            result = review_app.save_decision(Mock(), "run-id", request, "Server editor")
        stored = record.call_args.args[1]
        self.assertEqual(stored.editor_id, "Server editor")
        self.assertEqual(stored.decision_id, decision_id)
        self.assertEqual(stored.run_id, "run-id")
        self.assertFalse(result["created"])


class ReviewHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory()
        dist = Path(cls.directory.name) / "dist"
        dist.mkdir()
        (dist / "index.html").write_text("<html>Review app</html>")
        (dist / "assets").mkdir()
        (dist / "assets" / "app.js").write_text("console.log('local asset')")
        (Path(cls.directory.name) / ".env").write_text("private-env-sentinel")
        cls.connect = Mock(side_effect=lambda: nullcontext(Mock()))
        cls.server = review_app.ReviewServer(0, "Owner", connect=cls.connect, dist_dir=dist)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        cls.directory.cleanup()

    def setUp(self):
        self.connect.reset_mock()

    def send(self, method, path, payload=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        body = json.dumps(payload) if payload is not None else None
        outgoing = {"Content-Type": "application/json"} if payload is not None else {}
        outgoing.update(headers or {})
        conn.request(method, path, body=body, headers=outgoing)
        response = conn.getresponse()
        status, response_headers, data = response.status, dict(response.getheaders()), response.read().decode()
        conn.close()
        return status, response_headers, data

    def payload(self):
        return {"decision_id": str(uuid4()), "version_id": "headline-1-v0", "decision": "accept", "note": None}

    def headers(self):
        return {"Origin": f"http://127.0.0.1:{self.port}", "X-Review-CSRF": self.server.csrf_token}

    def test_session_and_static_assets_require_no_database_or_model(self):
        status, headers, body = self.send("GET", "/api/session")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["editor"], "Owner")
        self.assertIn("csrf_token", json.loads(body))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertEqual(self.send("GET", "/")[0], 200)
        self.assertEqual(self.send("GET", "/assets/app.js")[0], 200)
        self.connect.assert_not_called()

    def test_safe_headers_and_no_source_or_environment_file_exposure(self):
        for path in ("/.env", "/review_app.py", "/assets/../../.env", "/assets/%2e%2e/%2e%2e/.env"):
            with self.subTest(path=path):
                status, headers, body = self.send("GET", path)
                self.assertEqual(status, 404)
                self.assertNotIn("private-env-sentinel", body)
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])

    def test_foreign_origins_hosts_and_cross_site_requests_are_blocked(self):
        for headers in ({"Origin": "https://other.example"}, {"Host": f"other.example:{self.port}"}, {"Sec-Fetch-Site": "cross-site"}, {"Origin": "null"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.send("GET", "/api/session", headers=headers)[0], 403)
                self.assertEqual(self.send("POST", "/api/runs/run/decisions", self.payload(), {**self.headers(), **headers})[0], 403)
        self.connect.assert_not_called()

    def test_decision_requires_current_csrf_token(self):
        for token in (None, "wrong-token"):
            with self.subTest(token=token):
                headers = {} if token is None else {"X-Review-CSRF": token}
                self.assertEqual(self.send("POST", "/api/runs/run/decisions", self.payload(), headers)[0], 403)
        self.connect.assert_not_called()

    def test_invalid_decisions_never_reach_persistence(self):
        for changes in ({"editor_id": "Impersonated"}, {"decision_id": "invalid"}, {"decision": "publish"}, {"note": "x" * 2001}, {"version_id": ""}):
            with self.subTest(changes=changes), patch("review_app.save_decision") as save:
                status, _, body = self.send("POST", "/api/runs/run/decisions", {**self.payload(), **changes}, self.headers())
                self.assertEqual(status, 400)
                self.assertNotIn("Impersonated", body)
                save.assert_not_called()

    def test_media_type_and_body_limit_are_enforced(self):
        self.assertEqual(self.send("POST", "/api/runs/run/decisions", self.payload(), {**self.headers(), "Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.send("POST", "/api/runs/run/decisions", {**self.payload(), "note": "x" * 9000}, self.headers())[0], 413)
        self.connect.assert_not_called()

    def test_success_and_idempotent_delivery_statuses_preserve_server_editor(self):
        for created in (True, False):
            with self.subTest(created=created), patch("review_app.save_decision", return_value={"created": created, "decisions": []}) as save:
                status, _, body = self.send("POST", "/api/runs/run/decisions", self.payload(), self.headers())
                self.assertEqual(status, 201 if created else 200)
                self.assertEqual(save.call_args.args[1], "run")
                self.assertEqual(save.call_args.args[3], "Owner")
                self.assertEqual(json.loads(body)["created"], created)

    def test_reads_and_post_failures_hide_connection_details(self):
        for route, method, target in (("/api/runs", "GET", "list_runs"), ("/api/runs/run", "GET", "run_detail"), ("/api/runs/run/decisions", "POST", "save_decision")):
            with self.subTest(route=route), patch(f"review_app.{target}", side_effect=psycopg.OperationalError("private-database-secret")):
                status, _, body = self.send(method, route, self.payload() if method == "POST" else None, self.headers())
                self.assertEqual(status, 503)
                self.assertNotIn("private-database-secret", body)

    def test_missing_runs_and_conflicts_have_distinct_statuses(self):
        with patch("review_app.run_detail", side_effect=PersistenceError("Run was not found.")):
            self.assertEqual(self.send("GET", "/api/runs/missing")[0], 404)
        with patch("review_app.save_decision", side_effect=PersistenceError("Decision id already exists with different content; use a new id for a new judgment.")):
            self.assertEqual(self.send("POST", "/api/runs/run/decisions", self.payload(), self.headers())[0], 409)

    def test_invalid_pagination_is_rejected_before_database_access(self):
        for query in ("limit=0", "limit=101", "offset=-1", "offset=100001", "offset=", "limit=ten", "unknown=1", "limit=1&limit=2"):
            with self.subTest(query=query):
                self.assertEqual(self.send("GET", f"/api/runs?{query}")[0], 400)
        self.connect.assert_not_called()

    def test_serialization_of_database_timestamps_and_decision_identifiers(self):
        value = {"runs": [{"persisted_at": datetime(2027, 1, 1, tzinfo=timezone.utc)}], "next_offset": None}
        with patch("review_app.list_runs", return_value=value):
            status, _, body = self.send("GET", "/api/runs?limit=1&offset=2")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["runs"][0]["persisted_at"], "2027-01-01T00:00:00+00:00")


if __name__ == "__main__":
    unittest.main()
