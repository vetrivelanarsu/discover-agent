import argparse
import json
import os
from pathlib import Path
from typing import Annotated, Literal

import httpx
import psycopg
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from headlines import (
    HEADLINE_COUNT, MAX_HEADLINE_CHARS, HeadlineDraft, check_headline, comparison_text,
)
from rerank import (
    FALLBACK_MODEL, MAX_LINKS, MAX_PROMPT_CHARS, MIN_USEFULNESS_OTHER,
    MIN_USEFULNESS_SAME_STORY, MODEL, LinkType, RequestBudget, api_error_message,
    record_response_usage, reserve_request,
)
from tagger import MAX_TAGS, VOCABULARY_PATH, load_vocabulary


PROMPT_PATH = Path(__file__).parent / "prompts" / "reviewer_v1.txt"
MAX_SOURCE_CHARS = 6000
MAX_LINK_CHARS = 1000
MAX_OUTPUT_TOKENS = 1024
MAX_REASON_CHARS = 240
MAX_ITEMS = HEADLINE_COUNT + MAX_TAGS + MAX_LINKS
TOKEN_FIELDS = (
    "prompt_token_count", "candidates_token_count", "thoughts_token_count", "total_token_count",
)


class ReviewLink(BaseModel):
    id: int = Field(strict=True, gt=0)
    classification: LinkType
    usefulness: int = Field(strict=True, ge=1, le=5)


class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    article_id: int = Field(strict=True, gt=0)
    headlines: list[HeadlineDraft] = Field(default_factory=list, max_length=HEADLINE_COUNT)
    tags: list[Annotated[str, Field(strict=True)]] = Field(default_factory=list, max_length=MAX_TAGS)
    links: list[ReviewLink] = Field(default_factory=list, max_length=MAX_LINKS)


class ArticleEvidence(BaseModel):
    id: int = Field(strict=True, gt=0)
    title: str
    body: str


class ReviewDecision(BaseModel):
    suggestion_id: str = Field(strict=True, min_length=1)
    verdict: Literal["accept", "reject"]
    reason: str = Field(strict=True, min_length=1, max_length=MAX_REASON_CHARS)

    @field_validator("reason")
    @classmethod
    def reason_must_have_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Review reasons must contain text.")
        return value


class ReviewResponse(BaseModel):
    decisions: list[ReviewDecision] = Field(max_length=MAX_ITEMS)


class ReviewedItem(BaseModel):
    suggestion_id: str
    kind: Literal["headline", "tag", "link"]
    suggestion: str | ReviewLink
    status: Literal["accepted", "rejected", "unreviewed"] = "unreviewed"
    reviewed_by: Literal["code", "model"] | None = None
    reasons: list[str] = Field(default_factory=list)


class ExcerptInfo(BaseModel):
    article_id: int
    body_chars: int
    body_truncated: bool


class ReviewResult(BaseModel):
    article_id: int
    source_title: str
    requested_model: str
    model: str | None = None
    prompt_version: str
    vocabulary_version: str
    status: Literal["complete", "incomplete"]
    requests: int = 0
    token_usage: dict[str, int | None] = Field(default_factory=dict)
    source_excerpt: ExcerptInfo
    link_excerpts: list[ExcerptInfo] = Field(default_factory=list)
    items: list[ReviewedItem]
    error: str | None = None


def check_suggestions(
    submission: ReviewInput, targets: dict[int, ArticleEvidence], vocabulary: dict[str, str],
) -> list[ReviewedItem]:
    items = []
    seen_headlines, seen_tags, seen_links = set(), set(), set()
    same_story_count = other_count = 0

    def add_item(kind, index, suggestion, reasons):
        items.append(ReviewedItem(
            suggestion_id=f"{kind}-{index + 1}", kind=kind, suggestion=suggestion,
            status="rejected" if reasons else "unreviewed",
            reviewed_by="code" if reasons else None, reasons=reasons,
        ))

    for index, headline in enumerate(submission.headlines):
        reasons = check_headline(headline.text)
        key = comparison_text(headline.text).rstrip(".!?…")
        if key in seen_headlines:
            reasons.append("Duplicate of an earlier headline after normalising case and punctuation.")
        if not reasons:
            seen_headlines.add(key)
        add_item("headline", index, headline.text, reasons)

    for index, tag in enumerate(submission.tags):
        reasons = []
        if tag not in vocabulary:
            reasons.append("Tag is not an exact key in the controlled vocabulary.")
        if tag in seen_tags:
            reasons.append("Duplicate of an earlier tag.")
        seen_tags.add(tag)
        add_item("tag", index, tag, reasons)

    for index, link in enumerate(submission.links):
        reasons = []
        if link.id == submission.article_id:
            reasons.append("An article cannot link to itself.")
        if link.id in seen_links:
            reasons.append("Duplicate of an earlier link.")
        seen_links.add(link.id)
        target = targets.get(link.id)
        if target is None or target.id != link.id:
            reasons.append("Linked article evidence is missing.")
        elif not target.body[:MAX_LINK_CHARS].strip():
            reasons.append("Linked article excerpt contains no body evidence.")
        if link.classification == "not_useful":
            reasons.append("The link is classified as not useful.")
        floor = MIN_USEFULNESS_SAME_STORY if link.classification == "same_story" else MIN_USEFULNESS_OTHER
        if link.usefulness < floor:
            reasons.append(f"Link usefulness is below the existing selection floor of {floor}.")
        if not reasons:
            if link.classification == "same_story":
                same_story_count += 1
                if same_story_count > 2:
                    reasons.append("At most two same-story links may be selected.")
            else:
                other_count += 1
                if other_count > 1:
                    reasons.append("At most one related or explainer link may be selected.")
        add_item("link", index, link, reasons)
    return items


def excerpt_info(article: ArticleEvidence, limit: int) -> ExcerptInfo:
    return ExcerptInfo(
        article_id=article.id, body_chars=min(len(article.body), limit),
        body_truncated=len(article.body) > limit,
    )


def article_excerpt(article: ArticleEvidence, limit: int) -> dict:
    return {
        "id": article.id, "title": article.title, "body_excerpt": article.body[:limit],
        "body_truncated": len(article.body) > limit,
    }


def build_prompt(
    source: ArticleEvidence, pending: list[ReviewedItem],
    targets: dict[int, ArticleEvidence], vocabulary: dict[str, str],
    *, accepted_context: list[ReviewedItem] | None = None, prompt_path: Path | None = None,
) -> str:
    if not source.body[:MAX_SOURCE_CHARS].strip():
        raise ValueError("Source article excerpt contains no body evidence.")
    data = {
        "source": article_excerpt(source, MAX_SOURCE_CHARS),
        "linked_articles": [
            article_excerpt(targets[item.suggestion.id], MAX_LINK_CHARS)
            for item in pending if item.kind == "link"
        ],
        "suggestions": [
            {"suggestion_id": item.suggestion_id, "kind": item.kind,
             "value": item.suggestion.model_dump() if item.kind == "link" else item.suggestion}
            for item in pending
        ],
    }
    if accepted_context is not None:
        data["accepted_context"] = [
            {"suggestion_id": item.suggestion_id, "kind": item.kind,
             "value": item.suggestion.model_dump() if item.kind == "link" else item.suggestion}
            for item in accepted_context
        ]
        seen_targets = {article["id"] for article in data["linked_articles"]}
        for item in accepted_context:
            if item.kind == "link" and item.suggestion.id not in seen_targets:
                data["linked_articles"].append(article_excerpt(targets[item.suggestion.id], MAX_LINK_CHARS))
                seen_targets.add(item.suggestion.id)
    prompt = (prompt_path or PROMPT_PATH).read_text(encoding="utf-8").format(
        max_reason_chars=MAX_REASON_CHARS, max_headline_chars=MAX_HEADLINE_CHARS,
        vocabulary_data=json.dumps(
            vocabulary if any(item.kind == "tag" for item in pending) else {}, ensure_ascii=False,
        ),
        review_data=json.dumps(data, ensure_ascii=False),
    )
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"Prompt exceeds the {MAX_PROMPT_CHARS}-character input limit.")
    return prompt


def validate_decisions(response: ReviewResponse, pending: list[ReviewedItem]) -> None:
    expected = {item.suggestion_id for item in pending}
    received = [decision.suggestion_id for decision in response.decisions]
    if len(received) != len(set(received)) or set(received) != expected:
        raise ValueError("Gemini must review every eligible suggestion exactly once, with no extra identifiers.")


def incomplete_result(result: ReviewResult, error: str) -> ReviewResult:
    result.status = "incomplete"
    result.error = error
    for item in result.items:
        if item.status == "unreviewed":
            item.reasons = ["No valid model review is available for this suggestion."]
    return result


def review_suggestions(
    client: genai.Client, submission: ReviewInput, source: ArticleEvidence,
    targets: dict[int, ArticleEvidence], model: str = MODEL, budget: RequestBudget | None = None,
) -> ReviewResult:
    if source.id != submission.article_id:
        raise ValueError("Source evidence does not match the submitted article id.")
    vocabulary = load_vocabulary()
    items = check_suggestions(submission, targets, vocabulary)
    pending = [item for item in items if item.status == "unreviewed"]
    result = ReviewResult(
        article_id=source.id, source_title=source.title, requested_model=model,
        prompt_version=PROMPT_PATH.stem, vocabulary_version=VOCABULARY_PATH.stem,
        status="incomplete" if pending else "complete", items=items,
        source_excerpt=excerpt_info(source, MAX_SOURCE_CHARS),
        link_excerpts=[
            excerpt_info(targets[item.suggestion.id], MAX_LINK_CHARS)
            for item in pending if item.kind == "link"
        ],
    )
    if not pending:
        return result
    try:
        prompt = build_prompt(source, pending, targets, vocabulary)
    except OSError:
        return incomplete_result(result, "Could not read the Reviewer prompt file.")
    except ValueError as exc:
        return incomplete_result(result, str(exc))

    if budget is None:
        budget = RequestBudget(max_requests=1)
    try:
        reserve_request(budget, prompt, MAX_OUTPUT_TOKENS)
    except ValueError as exc:
        return incomplete_result(result, str(exc))
    result.requests = 1
    result.model = model
    result.token_usage = dict.fromkeys(TOKEN_FIELDS)
    try:
        response = client.models.generate_content(
            model=model, contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0, max_output_tokens=MAX_OUTPUT_TOKENS,
                thinking_config=(
                    types.ThinkingConfig(thinking_level="MINIMAL")
                    if model in (MODEL, FALLBACK_MODEL) else None
                ),
                response_mime_type="application/json", response_schema=ReviewResponse,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                http_options=types.HttpOptions(
                    timeout=60000, retry_options=types.HttpRetryOptions(attempts=1),
                ),
            ),
        )
    except errors.APIError as exc:
        return incomplete_result(result, api_error_message(exc))
    except httpx.HTTPError:
        return incomplete_result(result, "Gemini connection failed. Stopped without retrying.")

    result.token_usage = record_response_usage(budget, response)
    try:
        if response.candidates:
            finish = response.candidates[0].finish_reason
            if finish == types.FinishReason.MAX_TOKENS:
                return incomplete_result(result, "Gemini reached the output token cap. Stopped without retrying.")
            if finish is not None and finish != types.FinishReason.STOP:
                return incomplete_result(result, "Gemini did not finish the review. Stopped without retrying.")
        if isinstance(response.parsed, ReviewResponse):
            parsed = response.parsed
        elif response.text:
            parsed = ReviewResponse.model_validate_json(response.text)
        else:
            return incomplete_result(result, "Gemini returned no review decisions.")
        validate_decisions(parsed, pending)
    except ValidationError:
        return incomplete_result(result, "Gemini returned invalid review decisions. Stopped without retrying.")
    except ValueError as exc:
        return incomplete_result(result, str(exc))

    decisions = {decision.suggestion_id: decision for decision in parsed.decisions}
    for item in result.items:
        if item.status == "unreviewed":
            decision = decisions[item.suggestion_id]
            item.status = "accepted" if decision.verdict == "accept" else "rejected"
            item.reviewed_by = "model"
            item.reasons = [decision.reason]
    result.status = "complete"
    return result


def review_article(
    conn: psycopg.Connection, client: genai.Client, submission: ReviewInput, model: str = MODEL,
) -> ReviewResult:
    row = conn.execute(
        "select id, title, body from articles where id = %s", (submission.article_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"No article with id {submission.article_id}.")
    source = ArticleEvidence(id=row[0], title=row[1], body=row[2] or "")
    target_ids = sorted({link.id for link in submission.links} - {submission.article_id})
    targets = {}
    if target_ids:
        rows = conn.execute(
            "select id, title, body from articles where id = any(%s)", (target_ids,),
        ).fetchall()
        targets = {
            row[0]: ArticleEvidence(id=row[0], title=row[1], body=row[2] or "") for row in rows
        }
    return review_suggestions(client, submission, source, targets, model=model)


def main() -> None:
    parser = argparse.ArgumentParser(description="Review existing headline, tag and internal-link suggestions")
    parser.add_argument("input", type=Path, help="JSON with article_id, headlines, tags and links")
    parser.add_argument("--model", default=MODEL, help=f"Gemini model (default: {MODEL})")
    parser.add_argument("--output", type=Path, help="Save complete or incomplete review results as JSON")
    args = parser.parse_args()
    try:
        submission = ReviewInput.model_validate_json(args.input.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        parser.exit(1, "Could not read valid review input. Check the file and input schema.\n")

    load_dotenv()
    if not os.getenv("DATABASE_URL") or not os.getenv("GEMINI_API_KEY"):
        parser.exit(1, "Set DATABASE_URL and GEMINI_API_KEY in .env.\n")
    try:
        with (
            psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10) as conn,
            genai.Client(api_key=os.environ["GEMINI_API_KEY"]) as client,
        ):
            result = review_article(conn, client, submission, model=args.model)
    except psycopg.Error:
        parser.exit(1, "Database connection or query failed. Connection details suppressed.\n")
    except ValidationError:
        parser.exit(1, "Invalid article evidence or review configuration.\n")
    except OSError:
        parser.exit(1, "Could not read the tag vocabulary.\n")
    except ValueError:
        parser.exit(1, "Could not prepare the review. Check the article id and vocabulary configuration.\n")

    print(f"Review {result.status}, model {result.model}, requests {result.requests}")
    print(f"Prompt {result.prompt_version}, vocabulary {result.vocabulary_version}")
    print(f"Returned token usage {json.dumps(result.token_usage)}")
    if result.source_excerpt.body_truncated or any(item.body_truncated for item in result.link_excerpts):
        print("Review evidence uses truncated excerpts. See the JSON result for lengths.")
    for item in result.items:
        print(f"\n{item.suggestion_id} {item.status} ({item.reviewed_by or 'no decision'})")
        print(item.suggestion.model_dump_json() if item.kind == "link" else repr(item.suggestion))
        for reason in item.reasons:
            print(f"- {reason}")
    if not result.items:
        print("No suggestions to review.")
    if result.error:
        print(f"\n{result.error}")
    if args.output:
        try:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
        except OSError:
            parser.exit(1, "Could not save the result. Review and usage are printed above; no retry was made.\n")
        print(f"\nSaved {args.output}")
    if result.status == "incomplete":
        parser.exit(1)


if __name__ == "__main__":
    main()
