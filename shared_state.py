from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from classify import ClassificationFailure, ClassificationResult
from headlines import HeadlineResult
from rerank import RerankResult, RetrievedCandidate
from reviewer import ArticleEvidence, ReviewInput, ReviewLink, ReviewResult
from tagger import TagResult
from run_metrics import RunMetrics


StageName = Literal["load", "classify", "headlines", "tags", "links", "review"]
StageStatus = Literal["pending", "running", "completed", "failed", "skipped"]
TOKEN_FIELDS = (
    "prompt_token_count", "candidates_token_count", "thoughts_token_count", "total_token_count",
)


class StageRecord(BaseModel):
    status: StageStatus = "pending"
    prompt_version: str | None = None
    output_token_cap: int = 0
    requests: int = 0
    model: str | None = None
    token_usage: dict[str, int | None] = Field(default_factory=dict)
    detail: str | None = None


class TraceEvent(BaseModel):
    stage: StageName
    status: StageStatus
    requests: int = 0
    detail: str | None = None


class GraphTraceEvent(BaseModel):
    node: str
    status: StageStatus
    requests: int = 0
    detail: str | None = None


class GraphEdgeInfo(BaseModel):
    source: str
    target: str
    condition: str
    state: Literal["enabled", "disabled", "unresolved"] = "unresolved"


class ModelAttempt(BaseModel):
    attempt_id: str
    stage: StageName
    round: int = Field(ge=0, le=2)
    prompt_version: str
    status: StageStatus
    requests: int = Field(ge=0, le=1)
    input_chars: int | None = None
    output_token_cap: int
    token_usage: dict[str, int | None] = Field(default_factory=dict)
    error: str | None = None


class SuggestionVersion(BaseModel):
    version_id: str
    lineage_id: str
    parent_id: str | None = None
    initial_review_id: str | None = None
    kind: Literal["headline", "tag", "link"]
    agent: Literal["headlines", "tags", "links"]
    attempt: int = Field(ge=0, le=2)
    suggestion: str | ReviewLink | None
    status: Literal["accepted", "rejected", "unreviewed", "withdrawn"]
    reviewed_by: Literal["code", "model"] | None = None
    reasons: list[str] = Field(default_factory=list)
    generation_reason: str | None = None
    retryable: bool = True


class RegenerationRound(BaseModel):
    number: int = Field(ge=1, le=2)
    status: Literal["running", "completed", "failed"] = "running"
    rejected_ids: list[str]
    replacement_ids: list[str] = Field(default_factory=list)
    attempt_ids: list[str] = Field(default_factory=list)
    error: str | None = None


class RunState(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    schema_version: Literal["run_v1"] = "run_v1"
    run_id: str = Field(default_factory=lambda: uuid4().hex)
    article_id: int = Field(gt=0)
    requested_model: str
    executor: Literal["sequential", "graph"] = "sequential"
    status: Literal["running", "planned", "complete", "incomplete"] = "running"
    source: ArticleEvidence | None = None
    has_embedding: bool | None = None
    classification: ClassificationResult | None = None
    classification_failure: ClassificationFailure | None = None
    headlines: HeadlineResult | None = None
    tags: TagResult | None = None
    links: RerankResult | None = None
    link_evidence: dict[int, ArticleEvidence] = Field(default_factory=dict)
    link_candidates: list[RetrievedCandidate] = Field(default_factory=list)
    review_input: ReviewInput | None = None
    review: ReviewResult | None = None
    stages: dict[StageName, StageRecord]
    trace: list[TraceEvent] = Field(default_factory=list)
    graph_nodes: dict[str, StageStatus] = Field(default_factory=dict)
    graph_edges: list[GraphEdgeInfo] = Field(default_factory=list)
    graph_trace: list[GraphTraceEvent] = Field(default_factory=list)
    planned_stages: list[StageName] = Field(default_factory=list)
    planned_requests: int = 0
    output_token_ceiling: int = 0
    request_limit: int = Field(ge=0)
    budget_used_before_run: int = 0
    request_interval_seconds: float = Field(ge=0)
    requests: int = 0
    reported_token_usage: dict[str, int] = Field(default_factory=lambda: dict.fromkeys(TOKEN_FIELDS, 0))
    token_usage_complete: dict[str, bool] = Field(default_factory=lambda: dict.fromkeys(TOKEN_FIELDS, True))
    error: str | None = None
    metrics: RunMetrics | None = None
    output_token_limit: int = Field(default=4096, ge=0)
    output_tokens_reserved: int = 0
    model_attempts: list[ModelAttempt] = Field(default_factory=list)
    max_regenerations: int = Field(default=0, ge=0, le=2)
    regeneration_rounds: list[RegenerationRound] = Field(default_factory=list)
    loop_stop_reason: str | None = None
    suggestion_history: list[SuggestionVersion] = Field(default_factory=list)
    current_suggestion_ids: list[str] = Field(default_factory=list)
    final_accepted_ids: list[str] = Field(default_factory=list)
