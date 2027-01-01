import argparse
import os
from contextlib import nullcontext
from pathlib import Path

import httpx
import psycopg
from dotenv import load_dotenv
from google import genai
from google.genai import errors
from pgvector.psycopg import register_vector

import classify
import headlines
import rerank
import reviewer
import tagger
from graph_budget import SequentialRunBudget
from persistence import check_storage, persist_run, storage_error
from run_metrics import DEFAULT_PRICING, RunTimer, load_pricing, print_metrics, resolve_pricing
from shared_state import ModelAttempt, RunState, StageName, StageRecord, StageStatus, TOKEN_FIELDS, TraceEvent


STAGES = ("classify", "headlines", "tags", "links", "review")
AGENTS = {
    "classify": classify, "headlines": headlines, "tags": tagger,
    "links": rerank, "review": reviewer,
}
DEFAULT_MAX_REQUESTS = 5


def new_run(article_id: int, model: str, budget) -> RunState:
    return RunState(
        article_id=article_id, requested_model=model, request_limit=budget.max_requests,
        budget_used_before_run=budget.used, request_interval_seconds=budget.interval_seconds,
        output_token_limit=getattr(budget, "max_output_tokens", 4096),
        stages={
            "load": StageRecord(),
            **{
                name: StageRecord(prompt_version=agent.PROMPT_PATH.stem, output_token_cap=agent.MAX_OUTPUT_TOKENS)
                for name, agent in AGENTS.items()
            },
        },
    )


def set_stage(
    state: RunState, name: StageName, status: StageStatus,
    detail: str | None = None, requests: int = 0, usage: dict | None = None,
) -> None:
    record = state.stages[name]
    record.status = status
    record.detail = detail
    record.requests = requests
    record.model = state.requested_model if requests else None
    record.token_usage = usage if usage is not None else dict.fromkeys(TOKEN_FIELDS) if requests else {}
    state.trace.append(TraceEvent(stage=name, status=status, detail=detail, requests=requests))


def refresh_usage(state: RunState) -> None:
    totals = dict.fromkeys(TOKEN_FIELDS, 0)
    complete = dict.fromkeys(TOKEN_FIELDS, True)
    records = state.model_attempts or list(state.stages.values())
    state.requests = sum(stage.requests for stage in records)
    state.output_tokens_reserved = sum(attempt.requests * attempt.output_token_cap for attempt in state.model_attempts)
    for stage in records:
        if not stage.requests:
            continue
        for name in TOKEN_FIELDS:
            value = stage.token_usage.get(name)
            if value is not None:
                totals[name] += value
            if value is None or stage.requests != 1:
                complete[name] = False
    state.reported_token_usage = totals
    state.token_usage_complete = complete


def record_attempt(state, name, round_number, local_budget, status, usage=None, error=None, prompt_version=None):
    attempt = ModelAttempt(
        attempt_id=f"round-{round_number}:{name}", stage=name, round=round_number,
        prompt_version=prompt_version or state.stages[name].prompt_version,
        status=status, requests=local_budget.used, input_chars=local_budget.input_chars,
        output_token_cap=local_budget.output_token_cap,
        token_usage=usage if usage is not None else local_budget.token_usage,
        error=error,
    )
    state.model_attempts.append(attempt)
    return attempt


def make_review_input(state: RunState) -> reviewer.ReviewInput:
    return reviewer.ReviewInput(
        article_id=state.article_id,
        headlines=state.headlines.ready_for_review if state.headlines else [],
        tags=state.tags.ready_for_review if state.tags else [],
        links=[reviewer.ReviewLink(**item.model_dump()) for item in state.links.chosen] if state.links else [],
    )


def stop_run(state: RunState, message: str) -> RunState:
    state.status = "incomplete"
    state.error = message
    for name, record in state.stages.items():
        if record.status == "pending":
            set_stage(state, name, "skipped", "Run stopped before this stage.")
    if any(result is not None for result in (state.headlines, state.tags, state.links)):
        state.review_input = make_review_input(state)
    refresh_usage(state)
    return state


def safe_error(exc: Exception) -> str:
    if isinstance(exc, classify.ClassificationError):
        return exc.failure.error
    if isinstance(exc, errors.APIError):
        return rerank.api_error_message(exc)
    if isinstance(exc, httpx.HTTPError):
        return "Gemini connection failed. Stopped without retrying."
    if isinstance(exc, psycopg.Error):
        return "Database connection or query failed. Connection details suppressed."
    if isinstance(exc, OSError):
        return "Could not read an agent prompt or configuration file."
    return "Agent input or response was invalid. Stopped without retrying."


def load_source(conn: psycopg.Connection, article_id: int):
    register_vector(conn)
    row = conn.execute(
        "select id, title, body, embedding from articles where id = %s", (article_id,),
    ).fetchone()
    if row is None:
        raise ValueError("Source article was not found.")
    return reviewer.ArticleEvidence(id=row[0], title=row[1], body=row[2] or ""), row[3]


def retrieve_links(conn: psycopg.Connection, article_id: int, embedding) -> list[rerank.RetrievedCandidate]:
    rows = conn.execute(
        rerank.CANDIDATE_QUERY, (embedding, article_id, embedding, rerank.CANDIDATE_LIMIT),
    ).fetchall()
    return [
        rerank.RetrievedCandidate(id=row[0], title=row[1], body=row[2] or "", similarity=float(row[3]))
        for row in rows
    ]


def execute_stage(
    name: StageName, conn: psycopg.Connection, client: genai.Client,
    state: RunState, embedding, budget: rerank.RequestBudget,
):
    source = state.source
    if name == "classify":
        state.classification = classify.classify_article(
            client, source.id, source.title, source.body, model=state.requested_model, budget=budget,
        )
        return state.classification
    if name == "headlines":
        state.headlines = headlines.generate_headlines(
            client, source.id, source.title, source.body, model=state.requested_model, budget=budget,
        )
        return state.headlines
    if name == "tags":
        state.tags = tagger.generate_tags(
            client, source.id, source.title, source.body, model=state.requested_model, budget=budget,
        )
        return state.tags
    if name == "links":
        candidates = retrieve_links(conn, source.id, embedding)
        state.link_candidates = candidates
        state.links = rerank.rerank_candidates(
            client, source.title, source.body, candidates, model=state.requested_model,
            budget=budget, allow_fallback=False,
        )
        by_id = {candidate.id: candidate for candidate in candidates}
        state.link_evidence = {
            link.id: reviewer.ArticleEvidence(
                id=link.id, title=by_id[link.id].title, body=by_id[link.id].body,
            )
            for link in state.links.chosen
        }
        return state.links
    if name == "review":
        state.review_input = make_review_input(state)
        state.review = reviewer.review_suggestions(
            client, state.review_input, source, state.link_evidence,
            model=state.requested_model, budget=budget,
        )
        return state.review
    raise ValueError("Unknown pipeline stage.")


def _run_initial_pipeline(
    conn: psycopg.Connection, client: genai.Client | None, article_id: int,
    model: str, budget: SequentialRunBudget, dry_run: bool,
) -> RunState:
    state = new_run(article_id, model, budget)
    set_stage(state, "load", "running")
    try:
        state.source, embedding = load_source(conn, article_id)
    except (psycopg.Error, ValueError) as exc:
        message = safe_error(exc)
        set_stage(state, "load", "failed", message)
        return stop_run(state, message)
    if state.source.id != article_id or not state.source.body[:classify.MAX_BODY_CHARS].strip():
        message = "Source article id must match and its opening excerpt must contain body evidence."
        set_stage(state, "load", "failed", message)
        return stop_run(state, message)
    state.has_embedding = embedding is not None
    set_stage(state, "load", "completed")
    state.planned_stages = [name for name in STAGES if name != "links" or state.has_embedding]
    state.planned_requests = len(state.planned_stages)
    state.output_token_ceiling = sum(state.stages[name].output_token_cap for name in state.planned_stages)
    remaining = budget.max_requests - budget.used
    if remaining < state.planned_requests:
        return stop_run(
            state, f"Budget has {remaining} requests available; planned stages need up to {state.planned_requests}.",
        )
    if budget.max_output_tokens - budget.output_tokens_used < state.output_token_ceiling:
        return stop_run(state, "Output-token allowance is too small for the planned initial stages.")
    if dry_run:
        if not state.has_embedding:
            set_stage(state, "links", "skipped", "Source article has no embedding. Link research is unavailable.")
        state.status = "planned"
        return state
    if client is None:
        return stop_run(state, "A Gemini client is required for generation.")

    for name in STAGES:
        if name == "links" and not state.has_embedding:
            set_stage(state, name, "skipped", "Source article has no embedding. Link research is unavailable.")
            continue
        set_stage(state, name, "running")
        local_budget = budget.for_stage(f"{state.run_id}:0:{name}", AGENTS[name].MAX_OUTPUT_TOKENS)
        try:
            result = execute_stage(name, conn, client, state, embedding, local_budget)
        except (errors.APIError, httpx.HTTPError, psycopg.Error, ValueError, OSError) as exc:
            message = safe_error(exc)
            usage = local_budget.token_usage
            if isinstance(exc, classify.ClassificationError):
                state.classification_failure = exc.failure
                usage = exc.failure.token_usage
            budget.stop()
            record_attempt(state, name, 0, local_budget, "failed", usage, message)
            set_stage(state, name, "failed", message, requests=local_budget.used, usage=usage)
            return stop_run(state, message)
        if name == "review" and result.status == "incomplete":
            message = result.error or "Reviewer left suggestions unreviewed."
            budget.stop()
            record_attempt(state, name, 0, local_budget, "failed", result.token_usage, message)
            set_stage(
                state, name, "failed", message, requests=local_budget.used, usage=result.token_usage,
            )
            return stop_run(state, message)
        record_attempt(state, name, 0, local_budget, "completed", result.token_usage)
        set_stage(state, name, "completed", requests=local_budget.used, usage=result.token_usage)

    refresh_usage(state)
    if any(stage.status != "completed" for stage in state.stages.values()):
        return stop_run(state, "Some required work was skipped. See the stage details.")
    state.status = "complete"
    return state


def run_pipeline(
    conn, client, article_id: int, model: str = rerank.MODEL,
    budget: rerank.RequestBudget | None = None, dry_run: bool = False,
    max_regenerations: int = 0, max_output_tokens: int = 4096,
    pricing=None, billing_tier="unknown",
) -> RunState:
    from review_loop import finish_pipeline, validate_round_limit

    validate_round_limit(max_regenerations)
    pricing = resolve_pricing(pricing, billing_tier)
    timer = RunTimer()
    request_budget = budget if budget is not None else rerank.RequestBudget(max_requests=DEFAULT_MAX_REQUESTS)
    run_budget = SequentialRunBudget(request_budget, max_output_tokens)
    state = _run_initial_pipeline(conn, client, article_id, model, run_budget, dry_run)
    state = finish_pipeline(state, lambda: nullcontext(client), run_budget, max_regenerations, dry_run)
    return timer.finish(state, pricing, billing_tier, dry_run)


def save_run(state: RunState, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(state.model_dump_json(indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run article classification, suggestions and review")
    parser.add_argument("article_id", type=int)
    parser.add_argument("--model", default=rerank.MODEL)
    parser.add_argument("--executor", choices=("sequential", "graph"), default="sequential", help="Execution mode (default: sequential)")
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS)
    parser.add_argument("--max-regenerations", type=int, choices=(0, 1, 2), default=0,
                        help="Extra editorial regeneration rounds (default: 0; never retries API errors)")
    parser.add_argument("--max-output-tokens", type=int, default=4096,
                        help="Run-wide configured output allowance, including all rounds (default: 4096)")
    parser.add_argument("--dry-run", action="store_true", help="Read the article and show the plan without model calls")
    parser.add_argument("--output", type=Path, help="Save state here (live default: eval/runs/run-<id>-<run-id>.json)")
    parser.add_argument("--persist", action="store_true", help="Also save the terminal run and suggestion history to Postgres (requires migration 003)")
    parser.add_argument("--billing-tier", choices=("unknown", "free", "paid"), default="unknown",
                        help="Your billing-tier declaration for cost estimates (default: unknown)")
    parser.add_argument("--pricing", type=Path, default=DEFAULT_PRICING, help="Versioned standard text price snapshot")
    args = parser.parse_args()
    if args.article_id <= 0 or args.max_requests < 0 or args.max_output_tokens < 0:
        parser.error("article_id must be positive and budgets cannot be negative.")
    if args.persist and args.dry_run:
        parser.error("--persist cannot be combined with --dry-run; plans make no database writes.")
    try:
        pricing = load_pricing(args.pricing)
    except (OSError, ValueError):
        parser.exit(1, "Could not load valid pricing configuration. No model requests were made.\n")
    load_dotenv()
    if not os.getenv("DATABASE_URL"):
        parser.exit(1, "Set DATABASE_URL in .env.\n")
    if not args.dry_run and not os.getenv("GEMINI_API_KEY"):
        parser.exit(1, "Set GEMINI_API_KEY in .env.\n")
    if args.executor == "graph":
        from graph_budget import GraphRequestBudget
        from graph_pipeline import run_graph_pipeline

        budget = GraphRequestBudget(max_requests=args.max_requests, max_output_tokens=args.max_output_tokens)
    else:
        budget = rerank.RequestBudget(max_requests=args.max_requests)
    state = None
    connection_timer = RunTimer()
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10, autocommit=True) as conn:
            if args.persist:
                try:
                    check_storage(conn)
                except psycopg.Error as exc:
                    parser.exit(1, storage_error(exc) + " No model requests were made.\n")
            if args.executor == "graph":
                factory = None if args.dry_run else lambda: genai.Client(api_key=os.environ["GEMINI_API_KEY"])
                state = run_graph_pipeline(conn, factory, args.article_id, model=args.model, budget=budget,
                                           dry_run=args.dry_run, max_regenerations=args.max_regenerations,
                                           pricing=pricing, billing_tier=args.billing_tier)
            elif args.dry_run:
                state = run_pipeline(conn, None, args.article_id, model=args.model, budget=budget, dry_run=True,
                                     max_regenerations=args.max_regenerations, max_output_tokens=args.max_output_tokens,
                                     pricing=pricing, billing_tier=args.billing_tier)
            else:
                with genai.Client(api_key=os.environ["GEMINI_API_KEY"]) as client:
                    state = run_pipeline(conn, client, args.article_id, model=args.model, budget=budget,
                                         max_regenerations=args.max_regenerations, max_output_tokens=args.max_output_tokens,
                                         pricing=pricing, billing_tier=args.billing_tier)
    except psycopg.Error as exc:
        message = safe_error(exc)
        if state is None:
            state = new_run(args.article_id, args.model, budget)
            state.executor = args.executor
            state.output_token_limit = args.max_output_tokens
            state.max_regenerations = args.max_regenerations
            state.loop_stop_reason = "failure"
            set_stage(state, "load", "failed", message)
        stop_run(state, message)
        if state.metrics is None:
            connection_timer.finish(state, pricing, args.billing_tier, args.dry_run, scope="connection_setup")

    article_type = state.classification.article_type if state.classification else "unclassified"
    print(f"Run {state.run_id} {state.status}, executor {state.executor}, article {state.article_id}, type {article_type}")
    print(f"Requests {state.requests}, limit {state.request_limit}, planned maximum {state.planned_requests}")
    print(f"Initial configured output-token ceiling {state.output_token_ceiling}; input tokens are additional.")
    print(f"Run output allowance {state.output_tokens_reserved}/{state.output_token_limit} reserved; failed calls also consume allowance.")
    print(f"Regeneration rounds {len(state.regeneration_rounds)}/{state.max_regenerations}; stop: {state.loop_stop_reason or 'pending'}")
    if args.dry_run and state.max_regenerations:
        calls_per_round = 4 if state.has_embedding else 3
        print(f"Regeneration could add up to {calls_per_round * state.max_regenerations} requests, subject to the shared budgets.")
        print("Rejections and regeneration routes remain unresolved during a dry run.")
    print(f"Reported total tokens {state.reported_token_usage['total_token_count']}")
    print_metrics(state.metrics)
    if not state.token_usage_complete["total_token_count"]:
        print("Total-token accounting is incomplete. Unknown usage is not zero.")
    for name, stage in state.stages.items():
        print(f"- {name}: {stage.status}, requests {stage.requests}")
        if stage.detail:
            print(f"  {stage.detail}")
    if args.dry_run and state.executor == "graph":
        print("Graph nodes: " + ", ".join(state.graph_nodes))
        for edge in state.graph_edges:
            print(f"  {edge.source} -> {edge.target}: {edge.state} ({edge.condition})")
        print("Routes depending on classification and branch results remain unresolved during a dry run.")
    if state.error:
        print(state.error)
    if state.review:
        counts = {status: sum(item.status == status for item in state.review.items) for status in ("accepted", "rejected", "unreviewed")}
        print(f"Initial review decisions {counts}")
    if state.suggestion_history:
        print(f"Final accepted suggestions {len(state.final_accepted_ids)}; item versions retained {len(state.suggestion_history)}")
    file_failed = False
    if args.output or not args.dry_run:
        output = args.output or Path("eval/runs") / f"run-{state.article_id}-{state.run_id}.json"
        try:
            save_run(state, output)
        except OSError:
            if not args.persist:
                parser.exit(1, "Could not save run state. No automatic retry was made.\n")
            file_failed = True
            print("Could not save the local run file. Attempting the requested database save.")
        else:
            print(f"Saved {output}")
    if args.persist:
        try:
            with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10, autocommit=True) as conn:
                created = persist_run(conn, state)
        except (psycopg.Error, ValueError) as exc:
            if not file_failed:
                print(f"The local run is preserved at {output}; import it with persistence.py save without regenerating.")
            parser.exit(1, storage_error(exc) + " No model requests were retried.\n")
        print(f"{'Persisted' if created else 'Already persisted'} run {state.run_id} to Postgres.")
    if state.status == "incomplete" or file_failed:
        parser.exit(1)


if __name__ == "__main__":
    main()
