"""Transactional run snapshots and append-only human editorial decisions."""

import argparse
import json
import os
import re
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import psycopg
from dotenv import load_dotenv
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from review_loop import AGENT_FOR_KIND, seed_history, update_final_selection
from reviewer import ReviewInput, ReviewLink
from shared_state import RunState


MIGRATION_PATH = Path(__file__).parent / "sql" / "003_persist_runs_and_decisions.sql"


class PersistenceError(ValueError):
    """A safe, user-facing persistence validation or conflict message."""


class EditorDecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision_id: UUID = Field(default_factory=uuid4)
    run_id: str = Field(strict=True, min_length=1)
    version_id: str = Field(strict=True, min_length=1)
    decision: Literal["accept", "reject"]
    editor_id: str = Field(strict=True, min_length=1, max_length=120)
    note: str | None = Field(default=None, strict=True, max_length=2000)

    @field_validator("run_id", "version_id", "editor_id")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Identifiers must contain text.")
        return value


def prepare_snapshot(state: RunState) -> RunState:
    """Validate lineage and normalize older run_v1 files without model calls."""
    snapshot = RunState.model_validate(state.model_dump(mode="json"))
    if snapshot.status not in {"complete", "incomplete"}:
        raise PersistenceError("Only complete or incomplete runs can be persisted; dry-run plans are not runs.")
    if not snapshot.run_id.strip():
        raise PersistenceError("Run id must contain text.")
    if snapshot.source is not None and snapshot.source.id != snapshot.article_id:
        raise PersistenceError("Source evidence does not match the requested article.")
    if not snapshot.suggestion_history:
        if snapshot.current_suggestion_ids or snapshot.final_accepted_ids:
            raise PersistenceError("Suggestion identifiers have no matching history.")
        if snapshot.review_input is None and any(result is not None for result in (snapshot.headlines, snapshot.tags, snapshot.links)):
            snapshot.review_input = ReviewInput(
                article_id=snapshot.article_id,
                headlines=snapshot.headlines.ready_for_review if snapshot.headlines else [],
                tags=snapshot.tags.ready_for_review if snapshot.tags else [],
                links=[ReviewLink(**item.model_dump()) for item in snapshot.links.chosen] if snapshot.links else [],
            )
        seed_history(snapshot)
        update_final_selection(snapshot)
    by_id = {item.version_id: item for item in snapshot.suggestion_history}
    if len(by_id) != len(snapshot.suggestion_history):
        raise PersistenceError("Suggestion version ids must be unique within a run.")
    lineages = {}
    for item in snapshot.suggestion_history:
        if (item.agent != AGENT_FOR_KIND[item.kind]
                or not re.fullmatch(rf"{item.kind}-[1-9][0-9]*", item.lineage_id)
                or item.version_id != f"{item.lineage_id}-v{item.attempt}"):
            raise PersistenceError("Suggestion identity or originating agent is inconsistent.")
        if item.attempt == 0:
            if item.parent_id is not None:
                raise PersistenceError("An initial suggestion cannot have a parent.")
        else:
            parent = by_id.get(item.parent_id)
            if parent is None or parent.lineage_id != item.lineage_id or parent.attempt != item.attempt - 1:
                raise PersistenceError("A replacement must reference the preceding version of its own lineage.")
        if item.status == "withdrawn":
            valid_value = item.suggestion is None
        else:
            valid_value = isinstance(item.suggestion, ReviewLink) if item.kind == "link" else isinstance(item.suggestion, str)
        if not valid_value:
            raise PersistenceError("Suggestion value does not match its kind and status.")
        if item.status in {"accepted", "rejected"} and item.reviewed_by is None:
            raise PersistenceError("A machine verdict must identify its reviewer.")
        latest = lineages.get(item.lineage_id)
        if latest is None or item.attempt > latest.attempt:
            lineages[item.lineage_id] = item
    expected_current = {item.version_id for item in lineages.values()}
    expected_accepted = {item.version_id for item in lineages.values() if item.status == "accepted"}
    for actual, expected in ((snapshot.current_suggestion_ids, expected_current),
                             (snapshot.final_accepted_ids, expected_accepted)):
        if len(actual) != len(set(actual)) or set(actual) != expected:
            raise PersistenceError("Current and accepted identifiers must match the latest suggestion versions.")
    return snapshot


def check_storage(conn):
    """Check the migration before an opt-in run can spend any model tokens."""
    conn.execute("""select run_id, requested_article_id, article_id, status, executor, requested_model,
                    requests, reported_token_usage, token_usage_complete, output_tokens_reserved,
                    output_token_limit, state, persisted_at from public.agent_runs where false""")
    conn.execute("""select run_id, version_id, lineage_id, parent_id, kind, agent, attempt, suggestion,
                    review_status, reviewed_by, reasons, generation_reason, retryable, is_current,
                    is_final_accepted from public.agent_suggestions where false""")
    conn.execute("""select decision_id, event_no, run_id, version_id, decision, editor_id, note,
                    decided_at from public.editor_decisions where false""")


def persist_run(conn, state: RunState) -> bool:
    """Atomically insert a terminal snapshot and all versions; identical saves are no-ops."""
    snapshot = prepare_snapshot(state)
    data = snapshot.model_dump(mode="json")
    with conn.transaction():
        inserted = conn.execute(
            """insert into public.agent_runs
               (run_id, requested_article_id, article_id, status, executor, requested_model,
                requests, reported_token_usage, token_usage_complete, output_tokens_reserved,
                output_token_limit, state)
               values (%s, %s, (select id from public.articles where id = %s), %s, %s, %s,
                       %s, %s, %s, %s, %s, %s)
               on conflict (run_id) do nothing returning run_id""",
            (snapshot.run_id, snapshot.article_id, snapshot.article_id, snapshot.status,
             snapshot.executor, snapshot.requested_model, snapshot.requests,
             Jsonb(snapshot.reported_token_usage), Jsonb(snapshot.token_usage_complete),
             snapshot.output_tokens_reserved, snapshot.output_token_limit, Jsonb(data)),
        ).fetchone()
        if inserted is None:
            existing = conn.execute("select state from public.agent_runs where run_id = %s", (snapshot.run_id,)).fetchone()
            previous = dict(existing[0]) if existing is not None else None
            # This optional field was absent in older immutable run_v1 snapshots.
            # Normalize only its missing/null form; never discard other differences.
            if previous is not None:
                previous.setdefault("metrics", None)
            if previous != data:
                raise PersistenceError("Run id already exists with different content; stored runs cannot be overwritten.")
            return False
        current = set(snapshot.current_suggestion_ids)
        accepted = set(snapshot.final_accepted_ids)
        for item in snapshot.suggestion_history:
            value = item.suggestion.model_dump(mode="json") if isinstance(item.suggestion, ReviewLink) else item.suggestion
            conn.execute(
                """insert into public.agent_suggestions
                   (run_id, version_id, lineage_id, parent_id, kind, agent, attempt, suggestion,
                    review_status, reviewed_by, reasons, generation_reason, retryable, is_current, is_final_accepted)
                   values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (snapshot.run_id, item.version_id, item.lineage_id, item.parent_id, item.kind,
                 item.agent, item.attempt, Jsonb(value), item.status, item.reviewed_by,
                 Jsonb(item.reasons), item.generation_reason, item.retryable,
                 item.version_id in current, item.version_id in accepted),
            )
    return True


def record_editor_decision(conn, decision: EditorDecisionInput) -> bool:
    """Record an explicit human action without changing any machine verdict."""
    payload = (decision.run_id, decision.version_id, decision.decision, decision.editor_id, decision.note)
    with conn.transaction():
        target = conn.execute(
            "select review_status from public.agent_suggestions where run_id = %s and version_id = %s",
            (decision.run_id, decision.version_id),
        ).fetchone()
        if target is None:
            raise PersistenceError("The requested run/suggestion version has not been persisted.")
        if target[0] == "withdrawn":
            raise PersistenceError("A withdrawn version has no suggestion to decide on; select a version with content.")
        inserted = conn.execute(
            """insert into public.editor_decisions (decision_id, run_id, version_id, decision, editor_id, note)
               values (%s, %s, %s, %s, %s, %s)
               on conflict (decision_id) do nothing returning decision_id""",
            (decision.decision_id, *payload),
        ).fetchone()
        if inserted is None:
            existing = conn.execute(
                "select run_id, version_id, decision, editor_id, note from public.editor_decisions where decision_id = %s",
                (decision.decision_id,),
            ).fetchone()
            if existing is None or tuple(existing) != payload:
                raise PersistenceError("Decision id already exists with different content; use a new id for a new judgment.")
            return False
    return True


def load_run(conn, run_id: str) -> RunState:
    row = conn.execute("select state from public.agent_runs where run_id = %s", (run_id,)).fetchone()
    if row is None:
        raise PersistenceError("Run was not found.")
    return RunState.model_validate(row[0])


def decision_history(conn, run_id: str) -> list[dict]:
    rows = conn.execute(
        """select decision_id, event_no, version_id, decision, editor_id, note, decided_at
           from public.editor_decisions where run_id = %s order by event_no""", (run_id,),
    ).fetchall()
    keys = ("decision_id", "event_no", "version_id", "decision", "editor_id", "note", "decided_at")
    return [dict(zip(keys, row, strict=True)) for row in rows]


def storage_error(exc: Exception) -> str:
    if isinstance(exc, PersistenceError):
        return str(exc)
    if isinstance(exc, (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn)):
        return "Persistence schema is missing or incompatible. Apply sql/003_persist_runs_and_decisions.sql first."
    if isinstance(exc, psycopg.errors.DuplicateTable):
        return "Persistence tables already exist. Migration 003 is applied once; check the existing schema."
    if isinstance(exc, psycopg.Error):
        return "Database persistence failed. Connection and query details suppressed."
    if isinstance(exc, OSError):
        return "Could not read or write the local run file."
    return "Run state or editor decision is invalid. Validation details suppressed."


def main():
    parser = argparse.ArgumentParser(description="Persist saved runs and record human editor decisions without model calls")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="Apply migration 003 once, after 001 and 002")
    save = commands.add_parser("save", help="Import a complete or incomplete run JSON without regenerating it")
    save.add_argument("path", type=Path)
    show = commands.add_parser("show", help="Show current suggestions and the latest human decision for each version")
    show.add_argument("run_id")
    show.add_argument("--output", type=Path, help="Export the original run state as JSON")
    decide = commands.add_parser("decide", help="Append an explicit human accept/reject event")
    decide.add_argument("run_id")
    decide.add_argument("version_id")
    decide.add_argument("decision", choices=("accept", "reject"))
    decide.add_argument("--editor", required=True, help="Your editor label; this CLI label is not authentication")
    decide.add_argument("--note")
    decide.add_argument("--decision-id", type=UUID, help="Reuse this UUID only when retrying the same saved decision")
    args = parser.parse_args()
    load_dotenv()
    if not os.getenv("DATABASE_URL"):
        parser.exit(1, "Set DATABASE_URL in .env.\n")
    try:
        # Validate local input before opening a connection.
        state = prepare_snapshot(RunState.model_validate_json(args.path.read_text(encoding="utf-8"))) if args.command == "save" else None
        decision = None
        if args.command == "decide":
            decision = EditorDecisionInput(
                decision_id=args.decision_id or uuid4(), run_id=args.run_id, version_id=args.version_id,
                decision=args.decision, editor_id=args.editor, note=args.note,
            )
            # Print the delivery id before writing, so an ambiguous connection
            # failure can be retried with the same id instead of duplicating it.
            print(f"Decision request {decision.decision_id}", flush=True)
        with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10, autocommit=True) as conn:
            if args.command == "migrate":
                conn.execute(MIGRATION_PATH.read_text(encoding="utf-8"), prepare=False)
                message = "Applied sql/003_persist_runs_and_decisions.sql."
            elif args.command == "save":
                created = persist_run(conn, state)
                message = f"{'Saved' if created else 'Already saved'} run {state.run_id} with {len(state.suggestion_history)} suggestion versions."
            elif args.command == "decide":
                created = record_editor_decision(conn, decision)
                message = f"{'Recorded' if created else 'Already recorded'} decision {decision.decision_id}."
            else:
                state = load_run(conn, args.run_id)
                history = decision_history(conn, args.run_id)
                message = f"Run {state.run_id}, {state.status}; {len(history)} editor decisions."
        print(message)
        if args.command == "show":
            latest = {item["version_id"]: item for item in history}
            for item in state.suggestion_history:
                if item.version_id not in state.current_suggestion_ids:
                    continue
                human = latest.get(item.version_id)
                value = item.suggestion.model_dump(mode="json") if isinstance(item.suggestion, ReviewLink) else item.suggestion
                print(f"{item.version_id}: machine {item.status}; editor {human['decision'] if human else 'undecided'}; {json.dumps(value, ensure_ascii=False)}")
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(state.model_dump_json(indent=2) + "\n", encoding="utf-8")
                print(f"Saved {args.output}")
    except (psycopg.Error, OSError, ValueError, ValidationError) as exc:
        parser.exit(1, storage_error(exc) + "\n")


if __name__ == "__main__":
    main()
