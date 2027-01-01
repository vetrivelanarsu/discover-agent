import argparse
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx
import psycopg
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from pgvector.psycopg import register_vector
from pydantic import BaseModel, Field


MODEL = "gemini-3.5-flash-lite"
FALLBACK_MODEL = "gemini-3.6-flash"
PROMPT_PATH = Path(__file__).parent / "prompts" / "rerank_v3.txt"
CANDIDATE_LIMIT = 15
MAX_LINKS = 3
MAX_OUTPUT_TOKENS = 2048
MAX_PROMPT_CHARS = 16000
REQUEST_INTERVAL_SECONDS = 20
MIN_USEFULNESS_SAME_STORY = 3
MIN_USEFULNESS_OTHER = 3

CANDIDATE_QUERY = """
    select id, title, body, 1 - (embedding <=> %s) as similarity
    from articles
    where id != %s
      and embedding is not null
    order by embedding <=> %s
    limit %s
"""

LinkType = Literal["same_story", "related", "explainer", "not_useful"]


class CandidateAssessment(BaseModel):
    id: int
    classification: LinkType
    usefulness: int = Field(
        ge=1,
        le=5,
        description="Usefulness to a reader of the source article, from 1 to 5",
    )
    reason: str = Field(min_length=1, description="A concise one-sentence reason")


class RerankResponse(BaseModel):
    assessments: list[CandidateAssessment]


class RetrievedCandidate(BaseModel):
    id: int
    title: str
    body: str
    similarity: float


class SuggestedLink(BaseModel):
    id: int
    title: str
    similarity: float
    classification: LinkType
    usefulness: int = Field(ge=1, le=5)
    reason: str


class RerankResult(BaseModel):
    requested_model: str
    model: str | None
    candidates: list[SuggestedLink]
    chosen: list[SuggestedLink]
    requests: int = 0
    token_usage: dict[str, int | None] = Field(default_factory=dict)


@dataclass
class RequestBudget:
    """Count every generation attempt and pace requests within one process."""

    max_requests: int = 2
    interval_seconds: float = REQUEST_INTERVAL_SECONDS
    used: int = 0
    last_request_at: float | None = None

    def reserve(self) -> None:
        if self.used >= self.max_requests:
            raise ValueError(f"Generation request budget exhausted ({self.max_requests}).")
        if self.last_request_at is not None:
            delay = self.interval_seconds - (time.monotonic() - self.last_request_at)
            if delay > 0:
                time.sleep(delay)
        self.used += 1
        self.last_request_at = time.monotonic()


def reserve_request(budget, prompt: str, output_token_cap: int) -> None:
    """Keep standalone budgets simple and record orchestrated request allowances."""
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"Prompt exceeds the {MAX_PROMPT_CHARS}-character input limit.")
    if hasattr(budget, "prepare"):
        budget.prepare(prompt, output_token_cap)
    budget.reserve()


def record_response_usage(budget, response) -> dict[str, int | None]:
    usage = {
        name: getattr(response.usage_metadata, name, None)
        for name in ("prompt_token_count", "candidates_token_count", "thoughts_token_count", "total_token_count")
    }
    if hasattr(budget, "record_usage"):
        budget.record_usage(usage)
    return usage


def retrieve_candidates(
    conn: psycopg.Connection, article_id: int
) -> tuple[str, str, list[RetrievedCandidate]]:
    source = conn.execute(
        "select title, body, embedding from articles where id = %s",
        (article_id,),
    ).fetchone()
    if source is None:
        raise ValueError(f"No article with id {article_id}")

    title, body, embedding = source
    if embedding is None:
        raise ValueError(f"Article {article_id} has no embedding. Run embed.py first.")

    rows = conn.execute(
        CANDIDATE_QUERY,
        (embedding, article_id, embedding, CANDIDATE_LIMIT),
    ).fetchall()
    candidates = [
        RetrievedCandidate(
            id=candidate_id,
            title=candidate_title,
            body=candidate_body or "",
            similarity=float(similarity),
        )
        for candidate_id, candidate_title, candidate_body, similarity in rows
    ]
    return title, body or "", candidates


def build_prompt(
    source_title: str, source_body: str, candidates: list[RetrievedCandidate]
) -> str:
    article_data = {
        "source": {
            "title": source_title,
            "body_excerpt": source_body[:1500],
        },
        "candidates": [
            {
                "id": candidate.id,
                "title": candidate.title,
                "body_excerpt": candidate.body[:400],
            }
            for candidate in candidates
        ],
    }
    template = PROMPT_PATH.read_text(encoding="utf-8")
    return template.format(
        article_data=json.dumps(article_data, ensure_ascii=False, indent=2)
    )


def validate_response(
    response: RerankResponse, candidates: list[RetrievedCandidate]
) -> None:
    candidate_ids = {candidate.id for candidate in candidates}
    assessment_ids = [assessment.id for assessment in response.assessments]

    if len(assessment_ids) != len(set(assessment_ids)):
        raise ValueError("Gemini returned a candidate assessment more than once")
    if not set(assessment_ids).issubset(candidate_ids):
        raise ValueError("Gemini assessed an id outside the retrieved candidates")
    if set(assessment_ids) != candidate_ids:
        raise ValueError("Gemini did not assess every retrieved candidate")


def select_links(classified: list[SuggestedLink]) -> list[SuggestedLink]:
    def usefulness_floor(candidate: SuggestedLink) -> int:
        if candidate.classification == "same_story":
            return MIN_USEFULNESS_SAME_STORY
        return MIN_USEFULNESS_OTHER

    useful = [
        candidate
        for candidate in classified
        if candidate.classification != "not_useful"
        and candidate.usefulness >= usefulness_floor(candidate)
    ]

    def ranking(candidate: SuggestedLink) -> tuple[int, float, int]:
        return (-candidate.usefulness, -candidate.similarity, candidate.id)

    same_story = sorted(
        (
            candidate
            for candidate in useful
            if candidate.classification == "same_story"
        ),
        key=ranking,
    )
    related_or_explainer = sorted(
        (
            candidate
            for candidate in useful
            if candidate.classification in ("related", "explainer")
        ),
        key=ranking,
    )

    selected = same_story[:2]
    if related_or_explainer:
        selected.append(related_or_explainer[0])
    return selected[:MAX_LINKS]


def generate_response(
    client: genai.Client,
    model: str,
    prompt: str,
    budget: RequestBudget | None = None,
) -> types.GenerateContentResponse:
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"Prompt exceeds the {MAX_PROMPT_CHARS}-character input limit.")
    if budget is not None:
        reserve_request(budget, prompt, MAX_OUTPUT_TOKENS)
    # Both defaults support minimal thinking. Explicit model overrides retain
    # their own thinking defaults to avoid sending unsupported settings.
    thinking = (
        types.ThinkingConfig(thinking_level="MINIMAL")
        if model in (MODEL, FALLBACK_MODEL) else None
    )
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0,
            max_output_tokens=MAX_OUTPUT_TOKENS,
            thinking_config=thinking,
            http_options=types.HttpOptions(
                timeout=60000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
            response_mime_type="application/json",
            response_schema=RerankResponse,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(
                disable=True
            ),
        ),
    )
    record_response_usage(budget, response)
    return response


def rerank_candidates(
    client: genai.Client,
    source_title: str,
    source_body: str,
    candidates: list[RetrievedCandidate],
    model: str = MODEL,
    budget: RequestBudget | None = None,
    allow_fallback: bool = True,
) -> RerankResult:
    if budget is None:
        budget = RequestBudget()
    initial_requests = budget.used
    if not candidates:
        return RerankResult(
            requested_model=model,
            model=None,
            candidates=[],
            chosen=[],
        )

    prompt = build_prompt(source_title, source_body, candidates)
    try:
        response = generate_response(client, model, prompt, budget)
        result_model = model
    except errors.APIError as exc:
        if (
            not allow_fallback
            or exc.code not in (503, 504)
            or model == FALLBACK_MODEL
        ):
            raise
        print(
            f"{model} returned {exc.code}, "
            f"trying fallback {FALLBACK_MODEL} once",
            flush=True,
        )
        response = generate_response(client, FALLBACK_MODEL, prompt, budget)
        result_model = FALLBACK_MODEL

    if (
        response.candidates
        and response.candidates[0].finish_reason == types.FinishReason.MAX_TOKENS
    ):
        raise ValueError("Gemini reached the output token cap. Stopped without retrying.")
    if isinstance(response.parsed, RerankResponse):
        parsed = response.parsed
    elif response.text:
        parsed = RerankResponse.model_validate_json(response.text)
    else:
        raise ValueError("Gemini returned no reranking response")

    validate_response(parsed, candidates)

    assessments = {assessment.id: assessment for assessment in parsed.assessments}
    classified = [
        SuggestedLink(
            id=candidate.id,
            title=candidate.title,
            similarity=candidate.similarity,
            classification=assessments[candidate.id].classification,
            usefulness=assessments[candidate.id].usefulness,
            reason=assessments[candidate.id].reason,
        )
        for candidate in candidates
    ]
    return RerankResult(
        requested_model=model,
        model=result_model,
        candidates=classified,
        chosen=select_links(classified),
        requests=budget.used - initial_requests,
        token_usage={
            name: getattr(response.usage_metadata, name, None)
            for name in (
                "prompt_token_count", "candidates_token_count",
                "thoughts_token_count", "total_token_count",
            )
        },
    )


def rerank_article(
    conn: psycopg.Connection,
    client: genai.Client,
    article_id: int,
    model: str = MODEL,
    budget: RequestBudget | None = None,
    allow_fallback: bool = True,
) -> RerankResult:
    source_title, source_body, candidates = retrieve_candidates(conn, article_id)
    return rerank_candidates(
        client, source_title, source_body, candidates, model=model,
        budget=budget, allow_fallback=allow_fallback,
    )


def api_error_message(exc: errors.APIError) -> str:
    if exc.code == 429:
        return "Gemini quota exhausted (429). Stopped with no retry after the quota error."
    return f"Gemini request failed (HTTP {exc.code})."


def suggest_links(
    conn: psycopg.Connection,
    client: genai.Client,
    article_id: int,
    model: str = MODEL,
) -> list[SuggestedLink]:
    chosen = rerank_article(conn, client, article_id, model=model).chosen
    if not chosen:
        print("No suitable links found")
    return chosen


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Suggest internal article links")
    parser.add_argument("article_id", type=int)
    parser.add_argument(
        "--model",
        default=MODEL,
        help=f"Gemini model to use (default: {MODEL})",
    )
    args = parser.parse_args()

    with (
        psycopg.connect(os.environ["DATABASE_URL"]) as conn,
        genai.Client(api_key=os.environ["GEMINI_API_KEY"]) as client,
    ):
        register_vector(conn)
        try:
            result = rerank_article(conn, client, args.article_id, model=args.model)
        except ValueError as exc:
            print(exc)
            raise SystemExit(1) from None
        except errors.APIError as exc:
            print(api_error_message(exc))
            raise SystemExit(1) from None
        except httpx.HTTPError:
            print("Gemini connection failed. Stopped without retrying.")
            raise SystemExit(1) from None

    actual_model = result.model or "none (no candidates)"
    fallback_label = (
        " (FALLBACK)"
        if result.model is not None and result.model != result.requested_model
        else ""
    )
    print(f"\nRequested model: {result.requested_model}")
    print(f"Actual model: {actual_model}{fallback_label}")
    print(f"Generation requests: {result.requests}")
    print(f"Returned token usage: {json.dumps(result.token_usage)}")

    print("\nCandidate classifications:")
    for candidate in result.candidates:
        print(
            f"{candidate.similarity:.3f}  [{candidate.id}] {candidate.title} - "
            f"{candidate.classification}, usefulness {candidate.usefulness}: "
            f"{candidate.reason}"
        )

    print("\nChosen links:")
    if not result.chosen:
        print("No suitable links found")
    for index, link in enumerate(result.chosen, start=1):
        print(
            f"{index}. [{link.id}] {link.title} "
            f"({link.classification}, usefulness {link.usefulness}) - {link.reason}"
        )


if __name__ == "__main__":
    main()
