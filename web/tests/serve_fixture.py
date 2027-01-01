"""Browser-test server with in-memory fixtures. Never reads .env or calls a DB/model."""

import sys
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import review_app
from orchestrate import new_run
from persistence import PersistenceError
from rerank import RequestBudget
from run_metrics import Pricing, RunMetrics, estimate_cost
from reviewer import ArticleEvidence, ReviewLink
from shared_state import GraphEdgeInfo, GraphTraceEvent, ModelAttempt, SuggestionVersion


def fixtures():
    state = new_run(60, "gemini-test-model", RequestBudget(max_requests=9, interval_seconds=0))
    state.run_id = "partial-run"
    state.executor = "graph"
    state.status = "incomplete"
    state.source = ArticleEvidence(
        id=60, title="Council considers renewing winter support scheme",
        body=("Tandridge District Council is considering a £150,000 fund to help residents with essential costs this winter.\n\n"
              "Councillors will consider the proposal this week. The scheme has not yet been approved.\n\n"
              "The proposed support would prioritise residents facing financial hardship, including households with children, disabled people, pensioners and carers.\n\n"
              "If approved, applications would open in November. Awards would depend on household circumstances and eligibility.\n\n"
              "This is a synthetic article fixture for testing the review interface. It is not a live news update."),
    )
    state.requests = 4
    state.output_tokens_reserved = 3072
    state.output_token_limit = 7936
    state.max_regenerations = 1
    state.loop_stop_reason = "failure"
    state.error = "Gemini request failed (HTTP 503)."
    state.reported_token_usage["total_token_count"] = 2512
    state.token_usage_complete["total_token_count"] = False
    for name, stage in state.stages.items():
        stage.status = "failed" if name == "links" else "skipped" if name == "review" else "completed"
        stage.requests = 0 if name in {"load", "review"} else 1
        if name == "links":
            stage.detail = state.error
        elif name == "review":
            stage.detail = "Required work did not complete; suggestions remain unreviewed."
        state.graph_trace.append(GraphTraceEvent(node=name, status=stage.status, requests=stage.requests, detail=stage.detail))
        if name not in {"load", "review"}:
            state.model_attempts.append(ModelAttempt(attempt_id=f"round-0:{name}", stage=name, round=0,
                prompt_version=f"{name}_v1", status=stage.status, requests=1, input_chars=3000,
                output_token_cap=stage.output_token_cap, token_usage={} if name == "links" else {"total_token_count": 700}))
    state.graph_edges = [GraphEdgeInfo(source="load", target="classify", condition="source completed", state="enabled"),
                         GraphEdgeInfo(source="join", target="review", condition="branches usable", state="disabled"),
                         GraphEdgeInfo(source="join", target="unreviewed", condition="required work failed", state="enabled")]
    for kind, agent, values in (
        ("headline", "headlines", ["Tandridge council considers £150,000 winter support scheme", "Proposed winter fund would help vulnerable Tandridge residents", "Councillors to review plans for winter financial aid"]),
        ("tag", "tags", ["personal-finance", "public-policy"]),
    ):
        for index, value in enumerate(values, start=1):
            lineage = f"{kind}-{index}"
            state.suggestion_history.append(SuggestionVersion(version_id=f"{lineage}-v0", lineage_id=lineage, kind=kind,
                agent=agent, attempt=0, suggestion=value, status="unreviewed"))
    state.current_suggestion_ids = [item.version_id for item in state.suggestion_history]

    complete = state.model_copy(deep=True)
    complete.run_id = "complete-run"
    complete.status = "complete"
    complete.executor = "sequential"
    complete.error = None
    complete.source.title = "A completed run with replacement history"
    complete.token_usage_complete["total_token_count"] = True
    for stage in complete.stages.values():
        stage.status, stage.detail = "completed", None
    complete.suggestion_history = [
        SuggestionVersion(version_id="headline-1-v0", lineage_id="headline-1", kind="headline", agent="headlines", attempt=0,
            suggestion="Council approves winter fund", status="rejected", reviewed_by="model", reasons=["The council has not approved the proposal."]),
        SuggestionVersion(version_id="headline-1-v1", lineage_id="headline-1", parent_id="headline-1-v0", kind="headline", agent="headlines", attempt=1,
            suggestion="Council considers winter support proposal", status="accepted", reviewed_by="model", reasons=["Preserves the source uncertainty."]),
        SuggestionVersion(version_id="tag-1-v0", lineage_id="tag-1", kind="tag", agent="tags", attempt=0,
            suggestion="sports", status="rejected", reviewed_by="code", reasons=["Not in the vocabulary."]),
        SuggestionVersion(version_id="tag-1-v1", lineage_id="tag-1", parent_id="tag-1-v0", kind="tag", agent="tags", attempt=1,
            suggestion=None, status="withdrawn", reviewed_by="model", reasons=["No supported replacement."], retryable=False),
        SuggestionVersion(version_id="link-1-v0", lineage_id="link-1", kind="link", agent="links", attempt=0,
            suggestion=ReviewLink(id=42, classification="related", usefulness=4), status="accepted", reviewed_by="model", reasons=["Useful support information."]),
    ]
    complete.current_suggestion_ids = ["headline-1-v1", "tag-1-v1", "link-1-v0"]
    complete.final_accepted_ids = ["headline-1-v1", "link-1-v0"]
    missing = new_run(99, "test-model", RequestBudget())
    missing.run_id, missing.status, missing.error = "missing-source", "incomplete", "Source article was not found."
    measured = state.model_copy(deep=True)
    measured.run_id = "measured-run"
    for attempt in measured.model_attempts:
        if attempt.stage != "links":
            attempt.token_usage = {"prompt_token_count": 600, "candidates_token_count": 100, "total_token_count": 700}
    pricing = Pricing(schema_version="pricing_v1", as_of="2027-01-01", currency="USD", basis="standard_uncached_text",
                      source="Synthetic browser-test rates", models={"gemini-test-model": {
                          "input_per_million": "1", "output_per_million": "2", "free_tier_available": True}})
    measured.metrics = RunMetrics(started_at="2027-01-01T09:00:00Z", finished_at="2027-01-01T09:00:12.500Z",
                                  elapsed_seconds=12.5, timing_scope="pipeline", cost=estimate_cost(measured, pricing, "paid"))
    free = measured.model_copy(deep=True)
    free.run_id = "free-run"
    free.model_attempts[-1].token_usage = {"prompt_token_count": 600, "candidates_token_count": 100, "total_token_count": 700}
    free.metrics.cost = estimate_cost(free, pricing, "free")
    return {item.run_id: {
        "state": item.model_dump(mode="json"), "decisions": [], "persisted_at": "2027-01-01T09:30:00Z",
        "link_targets": {"42": {"id": 42, "title": "Healthy Start support for eligible families", "body": "Saved linked article evidence about help with food costs."}},
    } for item in (state, complete, missing, measured, free)}


DATA = fixtures()
WRITES = []


def list_runs(_conn, limit=20, offset=0):
    rows = [{"run_id": key, "article_id": value["state"]["article_id"], "title": (value["state"]["source"] or {}).get("title"),
             "status": value["state"]["status"], "executor": value["state"]["executor"], "persisted_at": value["persisted_at"]}
            for key, value in DATA.items()]
    return {"runs": rows[offset:offset + limit], "next_offset": offset + limit if len(rows) > offset + limit else None}


def detail(_conn, run_id):
    if run_id not in DATA:
        raise PersistenceError("Run was not found.")
    return deepcopy(DATA[run_id])


def save(_conn, run_id, request, editor):
    if run_id not in DATA:
        raise PersistenceError("Run was not found.")
    versions = {item["version_id"]: item for item in DATA[run_id]["state"]["suggestion_history"]}
    if request.version_id not in versions or versions[request.version_id]["status"] == "withdrawn":
        raise PersistenceError("The requested run/suggestion version has not been persisted.")
    payload = {**request.model_dump(mode="json"), "run_id": run_id, "editor_id": editor}
    WRITES.append(payload)
    decisions = DATA[run_id]["decisions"]
    existing = next((item for item in decisions if item["decision_id"] == payload["decision_id"]), None)
    if existing:
        if any(existing[key] != value for key, value in payload.items()):
            raise PersistenceError("Decision id already exists with different content; use a new id for a new judgment.")
    else:
        decisions.append({**payload, "event_no": len(decisions) + 1, "decided_at": "2027-01-01T10:00:00Z"})
    return {"created": existing is None, "decisions": deepcopy(decisions)}


class FixtureHandler(review_app.ReviewHandler):
    def do_POST(self):
        if self.path == "/test/reset":
            DATA.clear()
            DATA.update(fixtures())
            WRITES.clear()
            self.respond(200, {"reset": True})
        else:
            super().do_POST()

    def do_GET(self):
        if self.path == "/test/writes":
            self.respond(200, {"writes": WRITES})
        else:
            super().do_GET()


review_app.list_runs = list_runs
review_app.run_detail = detail
review_app.save_decision = save
with review_app.ReviewServer(8173, "Test editor", connect=lambda: nullcontext(None)) as server:
    server.RequestHandlerClass = FixtureHandler
    server.serve_forever()
