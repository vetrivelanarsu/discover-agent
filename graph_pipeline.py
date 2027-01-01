from dataclasses import dataclass, field

import classify
import headlines
import orchestrate as sequential
import rerank
import reviewer
import tagger
from graph_budget import BudgetStopped, GraphRequestBudget
from graph_executor import Edge, Node, NodeOutcome, execute_graph, run_node, validate_graph
from shared_state import GraphEdgeInfo, GraphTraceEvent
from run_metrics import RunTimer, resolve_pricing


@dataclass(frozen=True)
class LoadedEvidence:
    source: reviewer.ArticleEvidence
    has_embedding: bool
    candidates: list[rerank.RetrievedCandidate] = field(default_factory=list)


@dataclass(frozen=True)
class JoinedReview:
    submission: reviewer.ReviewInput
    route: str


def _run_initial_graph(
    conn, client_factory, article_id: int, model: str = rerank.MODEL,
    budget: GraphRequestBudget | None = None, dry_run: bool = False,
):
    if budget is None:
        budget = GraphRequestBudget()
    state = sequential.new_run(article_id, model, budget)
    state.executor = "graph"
    stage_budgets = {
        name: budget.for_stage(f"{state.run_id}:0:{name}", sequential.AGENTS[name].MAX_OUTPUT_TOKENS)
        for name in sequential.STAGES
    }

    def load(_):
        source, embedding = sequential.load_source(conn, article_id)
        loaded = LoadedEvidence(source, embedding is not None)
        if source.id != article_id or not source.body[:classify.MAX_BODY_CHARS].strip():
            return NodeOutcome("failed", value=loaded, detail="Source id must match and its opening excerpt must contain body evidence.")
        planned = 5 if loaded.has_embedding else 4
        remaining = budget.max_requests - budget.used
        if budget.stopped or remaining < planned:
            message = "Request gate is already stopped." if budget.stopped else f"Budget has {remaining} requests available; planned stages need up to {planned}."
            return NodeOutcome("failed", value=loaded, detail=message)
        output_needed = 4096 if loaded.has_embedding else 2048
        if budget.max_output_tokens - budget.output_tokens_used < output_needed:
            return NodeOutcome("failed", value=loaded, detail="Output-token allowance is too small for the planned initial stages.")
        if dry_run or not loaded.has_embedding:
            return loaded
        try:
            candidates = sequential.retrieve_links(conn, source.id, embedding)
        except Exception as exc:  # pylint: disable=broad-exception-caught  # Preserve safe failure reporting.
            return NodeOutcome("failed", value=loaded, error=exc)
        return LoadedEvidence(source, True, candidates)

    def agent(name, outcomes):
        loaded = outcomes["load"].value
        source = loaded.source.model_copy(deep=True)
        local_budget = stage_budgets[name]
        result = None
        try:
            if name == "links" and not loaded.candidates:
                return rerank.rerank_candidates(
                    None, source.title, source.body, [], model=model, budget=local_budget, allow_fallback=False,
                )
            if client_factory is None:
                raise ValueError("Model execution needs a client factory.")
            with client_factory() as client:
                if name == "classify":
                    result = classify.classify_article(client, source.id, source.title, source.body, model=model, budget=local_budget)
                elif name == "headlines":
                    result = headlines.generate_headlines(client, source.id, source.title, source.body, model=model, budget=local_budget)
                elif name == "tags":
                    result = tagger.generate_tags(client, source.id, source.title, source.body, model=model, budget=local_budget)
                elif name == "links":
                    result = rerank.rerank_candidates(
                        client, source.title, source.body,
                        [candidate.model_copy(deep=True) for candidate in loaded.candidates],
                        model=model, budget=local_budget, allow_fallback=False,
                    )
                elif name == "review":
                    result = reviewer.review_suggestions(
                        client, outcomes["join"].value.submission, source, state.link_evidence,
                        model=model, budget=local_budget,
                    )
                else:
                    raise ValueError("Unknown model node.")
            if name == "review" and result.status == "incomplete":
                budget.stop()
                return NodeOutcome("failed", value=result, detail=result.error or "Reviewer left suggestions unreviewed.")
            return result
        except BudgetStopped:
            return NodeOutcome("skipped", detail="Request cancelled before starting because the run stopped.")
        except Exception as exc:  # pylint: disable=broad-exception-caught  # Preserve safe failure reporting.
            # Close the gate in the worker immediately, before the controller
            # collects this future. Already admitted requests are allowed to finish.
            budget.stop()
            return NodeOutcome("failed", value=result, error=exc)

    def join(outcomes):
        state.review_input = sequential.make_review_input(state)
        usable = (
            outcomes["classify"].status == "completed"
            and outcomes["headlines"].status == "completed"
            and outcomes["tags"].status == "completed"
            and (outcomes["links"].status == "completed" or outcomes["skip_links"].status == "completed")
            and not budget.stopped
        )
        if not usable:
            route = "unreviewed"
        elif state.review_input.headlines or state.review_input.tags or state.review_input.links:
            route = "review"
        else:
            route = "empty_review"
        # Freeze the chosen route. A later Reviewer error must not activate a
        # different outgoing branch and overwrite its failure or token usage.
        return JoinedReview(state.review_input, route)

    def empty_review(outcomes):
        return reviewer.review_suggestions(
            None, outcomes["join"].value.submission, state.source, {},
            model=model, budget=stage_budgets["review"],
        )

    def finish(_):
        for name, record in state.stages.items():
            if record.status == "pending":
                sequential.set_stage(state, name, "skipped", "Graph route did not execute this stage.")
        sequential.refresh_usage(state)
        if all(stage.status == "completed" for stage in state.stages.values()):
            state.status = "complete"
        else:
            sequential.stop_run(state, state.error or "Some required work was skipped. See the stage details.")

    def classified(outcomes):
        return outcomes["classify"].status == "completed"

    def route_is(outcomes, route):
        joined = outcomes["join"]
        if joined.status != "completed":
            return route == "unreviewed"
        return joined.value.route == route

    nodes = [
        Node("load", load),
        Node("classify", lambda outcomes: agent("classify", outcomes)),
        Node("headlines", lambda outcomes: agent("headlines", outcomes), background=True),
        Node("tags", lambda outcomes: agent("tags", outcomes), background=True),
        Node("links", lambda outcomes: agent("links", outcomes), background=True),
        Node("skip_links", lambda _: None),
        Node("join", join),
        Node("review", lambda outcomes: agent("review", outcomes)),
        Node("empty_review", empty_review),
        Node("unreviewed", lambda _: None),
        Node("finish", finish),
    ]
    edges = [
        Edge("load", "classify"),
        Edge("classify", "headlines"),
        Edge("classify", "tags"),
        Edge("classify", "links", lambda outcomes: classified(outcomes) and outcomes["load"].value.has_embedding,
             "classification completed and embedding available"),
        Edge("classify", "skip_links", lambda outcomes: classified(outcomes) and not outcomes["load"].value.has_embedding,
             "classification completed and no embedding"),
        *[Edge(name, "join", lambda _: True, "branch settled") for name in ("headlines", "tags", "links", "skip_links")],
        Edge("join", "review", lambda outcomes: route_is(outcomes, "review"), "branches usable and eligible items exist"),
        Edge("join", "empty_review", lambda outcomes: route_is(outcomes, "empty_review"), "branches usable and no eligible items"),
        Edge("join", "unreviewed", lambda outcomes: route_is(outcomes, "unreviewed"), "required work failed or was cancelled"),
        *[Edge(name, "finish", lambda _: True, "review route settled") for name in ("review", "empty_review", "unreviewed")],
    ]
    validate_graph(nodes, edges)
    state.graph_nodes = {node.name: "pending" for node in nodes}
    state.graph_edges = [GraphEdgeInfo(source=edge.source, target=edge.target, condition=edge.label) for edge in edges]
    edge_records = {(edge.source, edge.target): edge for edge in state.graph_edges}
    loaded_evidence = None

    def on_start(name):
        state.graph_nodes[name] = "running"
        state.graph_trace.append(GraphTraceEvent(node=name, status="running"))
        if name in state.stages:
            sequential.set_stage(state, name, "running")
        elif name == "empty_review":
            sequential.set_stage(state, "review", "running")

    def on_result(name, outcome):
        nonlocal loaded_evidence
        started = state.graph_nodes[name] == "running"
        detail = sequential.safe_error(outcome.error) if outcome.error is not None else outcome.detail
        local_budget = stage_budgets.get("review" if name == "empty_review" else name)
        requests = local_budget.used if local_budget and started else 0
        value = outcome.value
        usage = getattr(value, "token_usage", None)
        if usage is None and local_budget is not None:
            usage = local_budget.token_usage
        if isinstance(outcome.error, classify.ClassificationError):
            state.classification_failure = outcome.error.failure
            usage = outcome.error.failure.token_usage
        if outcome.status == "failed":
            budget.stop()
            if state.error is None:
                state.error = detail or "Graph node failed."
        if name == "load" and isinstance(value, LoadedEvidence):
            loaded_evidence = value
            state.source = value.source
            state.link_candidates = value.candidates
            state.has_embedding = value.has_embedding
            state.planned_stages = [stage for stage in sequential.STAGES if stage != "links" or value.has_embedding]
            state.planned_requests = len(state.planned_stages)
            state.output_token_ceiling = sum(state.stages[stage].output_token_cap for stage in state.planned_stages)
        elif name == "classify" and value is not None:
            state.classification = value
        elif name == "headlines" and value is not None:
            state.headlines = value
        elif name == "tags" and value is not None:
            state.tags = value
        elif name == "links" and value is not None:
            state.links = value
            by_id = {candidate.id: candidate for candidate in loaded_evidence.candidates}
            state.link_evidence = {
                link.id: reviewer.ArticleEvidence(id=link.id, title=by_id[link.id].title, body=by_id[link.id].body)
                for link in value.chosen
            }
        elif name in {"review", "empty_review"} and value is not None:
            state.review = value

        if started and local_budget is not None:
            sequential.record_attempt(state, "review" if name == "empty_review" else name, 0,
                                      local_budget, outcome.status, usage, detail if outcome.status == "failed" else None)

        if name in state.stages and (started or name != "review" or outcome.status == "failed"):
            if name == "links" and not started and state.has_embedding is False:
                detail = "Source article has no embedding. Link research is unavailable."
            sequential.set_stage(state, name, outcome.status, detail, requests=requests, usage=usage)
        elif name == "empty_review" and started:
            sequential.set_stage(state, "review", outcome.status, detail, requests=requests, usage=usage)
        elif name == "unreviewed" and started:
            sequential.set_stage(state, "review", "skipped", "Required work did not complete; suggestions remain unreviewed.")
        state.graph_nodes[name] = outcome.status
        state.graph_trace.append(GraphTraceEvent(node=name, status=outcome.status, requests=requests, detail=detail))

    def on_edge(edge, enabled):
        edge_records[(edge.source, edge.target)].state = "enabled" if enabled else "disabled"

    if dry_run:
        on_start("load")
        outcome = run_node(nodes[0], {})
        on_result("load", outcome)
        on_edge(edges[0], outcome.status == "completed")
        if outcome.status == "failed":
            return sequential.stop_run(state, state.error or "Graph preparation failed.")
        if not state.has_embedding:
            sequential.set_stage(state, "links", "skipped", "Source article has no embedding. Link research is unavailable.")
        state.status = "planned"
        return state

    outcomes = execute_graph(nodes, edges, on_start=on_start, on_result=on_result, on_edge=on_edge)
    if state.status not in {"complete", "incomplete"} or any(outcome.status == "failed" for outcome in outcomes.values()):
        return sequential.stop_run(state, state.error or "Graph did not complete successfully.")
    return state


def run_graph_pipeline(
    conn, client_factory, article_id: int, model: str = rerank.MODEL,
    budget: GraphRequestBudget | None = None, dry_run: bool = False, max_regenerations: int = 0,
    pricing=None, billing_tier="unknown",
):
    from review_loop import finish_pipeline, validate_round_limit

    validate_round_limit(max_regenerations)
    pricing = resolve_pricing(pricing, billing_tier)
    timer = RunTimer()
    budget = budget if budget is not None else GraphRequestBudget()
    state = _run_initial_graph(conn, client_factory, article_id, model, budget, dry_run)
    state = finish_pipeline(state, client_factory, budget, max_regenerations, dry_run)
    return timer.finish(state, pricing, billing_tier, dry_run)
