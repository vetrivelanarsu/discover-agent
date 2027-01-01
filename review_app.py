"""Local, single-editor review UI. Reads saved runs; never generates suggestions."""

import argparse
import json
import mimetypes
import os
import secrets
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID

import psycopg
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from persistence import (
    EditorDecisionInput, PersistenceError, check_storage, decision_history,
    load_run, record_editor_decision,
)


DIST_DIR = Path(__file__).parent / "web" / "dist"
MAX_REQUEST_BYTES = 8192


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision_id: UUID
    version_id: str = Field(strict=True, min_length=1, max_length=120)
    decision: str = Field(pattern=r"^(accept|reject)$", strict=True)
    note: str | None = Field(default=None, strict=True, max_length=2000)


def list_runs(conn, limit=20, offset=0):
    rows = conn.execute(
        """select run_id, requested_article_id, state->'source'->>'title', status,
                  executor, persisted_at
           from public.agent_runs order by persisted_at desc, run_id desc
           limit %s offset %s""", (limit + 1, offset),
    ).fetchall()
    return {
        "runs": [dict(zip(("run_id", "article_id", "title", "status", "executor", "persisted_at"), row, strict=True))
                 for row in rows[:limit]],
        "next_offset": offset + limit if len(rows) > limit else None,
    }


def run_detail(conn, run_id):
    state = load_run(conn, run_id)
    saved = conn.execute("select persisted_at from public.agent_runs where run_id = %s", (run_id,)).fetchone()
    target_ids = {item.suggestion.id for item in state.suggestion_history if item.kind == "link" and item.suggestion is not None}
    targets = {
        item.id: {"id": item.id, "title": item.title, "body": item.body}
        for item in state.link_candidates if item.id in target_ids
    }
    targets.update({key: value.model_dump() for key, value in state.link_evidence.items() if key in target_ids})
    return {
        "state": state.model_dump(mode="json", exclude={"link_candidates"}),
        "link_targets": targets,
        "decisions": decision_history(conn, run_id),
        "persisted_at": saved[0] if saved else None,
    }


def save_decision(conn, run_id, request, editor):
    decision = EditorDecisionInput(run_id=run_id, editor_id=editor, **request.model_dump())
    created = record_editor_decision(conn, decision)
    return {"created": created, "decisions": decision_history(conn, run_id)}


def connect_database():
    return psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10, autocommit=True,
                           options="-c statement_timeout=10000")


def json_value(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    raise TypeError("Unsupported response value")


class ReviewServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, editor, connect=connect_database, dist_dir=DIST_DIR):
        super().__init__(("127.0.0.1", port), ReviewHandler)
        self.editor = editor
        self.connect = connect
        self.dist_dir = Path(dist_dir).resolve()
        self.csrf_token = secrets.token_urlsafe(32)

    def handle_error(self, request, client_address):
        # The standard server prints raw exception tracebacks; DB errors may
        # contain connection details. Responses below provide safe messages.
        print("A review request could not be completed.")


class ReviewHandler(BaseHTTPRequestHandler):
    server_version = "DiscoverReview"
    sys_version = ""

    def log_message(self, format, *args):
        # Do not log article text, notes, session tokens or request URLs.
        pass

    def respond(self, status, body, content_type="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False, default=json_value).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def error(self, status, message):
        self.respond(status, {"error": message})

    def allowed_request(self):
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if len(self.headers.get_all("Host", [])) != 1 or self.headers.get("Host") not in hosts:
            self.error(403, "Open the review app using its local address.")
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{self.headers['Host']}":
            self.error(403, "Requests must come from this review app.")
            return False
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            self.error(403, "Requests must come from this review app.")
            return False
        return True

    def do_GET(self):
        self.handle_request("GET")

    def do_POST(self):
        self.handle_request("POST")

    def do_OPTIONS(self):
        self.error(405, "Cross-origin access is not enabled.")

    def handle_request(self, method):
        if not self.allowed_request():
            return
        try:
            url = urlsplit(self.path)
            path = unquote(url.path)
            if method == "GET" and path == "/api/session":
                self.respond(200, {"editor": self.server.editor, "csrf_token": self.server.csrf_token})
            elif method == "GET" and path == "/api/runs":
                query = parse_qs(url.query, strict_parsing=True, keep_blank_values=True)
                if set(query) - {"limit", "offset"} or any(len(values) != 1 for values in query.values()):
                    raise ValueError("Invalid pagination")
                limit, offset = int(query.get("limit", [20])[0]), int(query.get("offset", [0])[0])
                if not 1 <= limit <= 100 or not 0 <= offset <= 100000:
                    raise ValueError("Invalid pagination")
                with self.server.connect() as conn:
                    result = list_runs(conn, limit, offset)
                self.respond(200, result)
            elif path.startswith("/api/runs/"):
                parts = path.split("/")
                if len(parts) not in (4, 5) or not parts[3] or len(parts[3]) > 128 or url.query:
                    self.error(404, "Review resource was not found.")
                    return
                run_id = parts[3]
                if method == "GET" and len(parts) == 4:
                    with self.server.connect() as conn:
                        result = run_detail(conn, run_id)
                    self.respond(200, result)
                elif method == "POST" and len(parts) == 5 and parts[4] == "decisions":
                    self.post_decision(run_id)
                else:
                    self.error(404, "Review resource was not found.")
            elif method == "GET" and not path.startswith("/api/"):
                self.serve_asset(path)
            else:
                self.error(404, "Review resource was not found.")
        except (ValidationError, ValueError) as exc:
            if isinstance(exc, PersistenceError):
                if str(exc) in {"Run was not found.", "The requested run/suggestion version has not been persisted."}:
                    self.error(404, str(exc))
                else:
                    self.error(409, str(exc))
            else:
                self.error(400, "Check the request fields, decision identifier and note length.")
        except psycopg.Error:
            self.error(503, "The saved runs database is unavailable. Please try again.")
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception:  # pylint: disable=broad-exception-caught  # Preserve safe failure reporting.
            self.error(500, "This review request could not be completed.")

    def post_decision(self, run_id):
        token = self.headers.get("X-Review-CSRF", "")
        if not secrets.compare_digest(token, self.server.csrf_token):
            self.error(403, "Your review session has changed. Reload the page before retrying.")
            return
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != "application/json":
            self.error(415, "Decisions must be sent as JSON.")
            return
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
            self.error(400, "A single content length is required.")
            return
        length = int(self.headers["Content-Length"])
        if not 0 < length <= MAX_REQUEST_BYTES:
            self.error(413, "The decision is too large.")
            return
        self.connection.settimeout(10)
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("Incomplete request")
        request = DecisionRequest.model_validate_json(body)
        with self.server.connect() as conn:
            result = save_decision(conn, run_id, request, self.server.editor)
        self.respond(201 if result["created"] else 200, result)

    def serve_asset(self, path):
        if path in ("/", "/index.html"):
            relative = "index.html"
        elif path == "/favicon.svg" or path.startswith("/assets/"):
            relative = path.lstrip("/")
        else:
            self.error(404, "Page was not found.")
            return
        asset = (self.server.dist_dir / relative).resolve()
        if not asset.is_relative_to(self.server.dist_dir) or not asset.is_file():
            self.error(404, "Page was not found.")
            return
        self.respond(200, asset.read_bytes(), mimetypes.guess_type(asset.name)[0] or "application/octet-stream")


def main():
    parser = argparse.ArgumentParser(description="Review persisted article suggestions in a local browser")
    parser.add_argument("--editor", required=True, help="Editor label assigned to decisions by this local server")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if not args.editor.strip() or len(args.editor) > 120 or not 1 <= args.port <= 65535:
        parser.error("Provide a nonblank editor name of at most 120 characters and a valid port.")
    if not (DIST_DIR / "index.html").is_file():
        parser.exit(1, "Build the UI first: npm --prefix web ci, then npm --prefix web run build.\n")
    load_dotenv()
    if not os.getenv("DATABASE_URL"):
        parser.exit(1, "Set DATABASE_URL in .env.\n")
    try:
        with connect_database() as conn:
            check_storage(conn)
        with ReviewServer(args.port, args.editor) as server:
            print(f"Review app: http://127.0.0.1:{args.port}", flush=True)
            print("Serving saved runs. Press Ctrl+C to stop.", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except psycopg.Error:
        parser.exit(1, "Could not open review storage. Check DATABASE_URL and apply migration 003. Connection details suppressed.\n")
    except OSError:
        parser.exit(1, "Could not start the local review server. Check that the port is available.\n")


if __name__ == "__main__":
    main()
