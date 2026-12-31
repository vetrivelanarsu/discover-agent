import argparse
import json
import os
import re
import unicodedata
from pathlib import Path

import httpx
import psycopg
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field, ValidationError

from rerank import FALLBACK_MODEL, MAX_PROMPT_CHARS, MODEL, RequestBudget, api_error_message
from rerank import record_response_usage, reserve_request


PROMPT_PATH = Path(__file__).parent / "prompts" / "headline_v1.txt"
HEADLINE_COUNT = 3
MAX_HEADLINE_CHARS = 90
MAX_BODY_CHARS = 12000
MAX_OUTPUT_TOKENS = 512
EMOJI_PATTERN = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u20E3\uFE0F]")
CLICKBAIT_PHRASES = (
    "you won't believe", "what happens next", "this one trick",
    "the shocking truth", "will shock you", "jaw-dropping", "mind-blowing",
)


class HeadlineDraft(BaseModel):
    # Length and style failures are reported per item after structural parsing.
    text: str = Field(strict=True, description="A neutral headline of at most 90 characters")


class HeadlineResponse(BaseModel):
    headlines: list[HeadlineDraft] = Field(min_length=HEADLINE_COUNT, max_length=HEADLINE_COUNT)


class RejectedHeadline(BaseModel):
    text: str
    reasons: list[str]


class HeadlineResult(BaseModel):
    article_id: int
    source_title: str
    model: str
    prompt_version: str
    body_chars_supplied: int
    body_truncated: bool
    requests: int
    token_usage: dict[str, int | None]
    ready_for_review: list[HeadlineDraft]
    rejected: list[RejectedHeadline]


def comparison_text(text: str) -> str:
    """Normalise typography for duplicate and phrase checks without rewriting output."""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = text.translate(str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'}))
    return " ".join(text.split())


def check_headline(text: str) -> list[str]:
    reasons = []
    if not text.strip():
        reasons.append("Headline must not be empty.")
    if len(text) > MAX_HEADLINE_CHARS:
        reasons.append(f"Headline exceeds {MAX_HEADLINE_CHARS} characters ({len(text)}).")
    if text != " ".join(text.split()):
        reasons.append("Use a single line with single spaces and no surrounding whitespace.")
    if any(unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} for char in text):
        reasons.append("Control characters and invisible formatting are not allowed.")
    normalised = comparison_text(text)
    if "!" in normalised:
        reasons.append("Exclamation marks are not allowed.")
    if EMOJI_PATTERN.search(text):
        reasons.append("Emoji are not allowed.")
    if text.isupper():
        reasons.append("Use sentence case instead of an all-capitals headline.")
    if re.match(r"\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|>|```)", text) or "**" in text:
        reasons.append("Return plain text without Markdown or list numbering.")
    if any(phrase in normalised for phrase in CLICKBAIT_PHRASES):
        reasons.append("Remove the clickbait phrase.")
    return reasons


def check_response(response: HeadlineResponse) -> tuple[list[HeadlineDraft], list[RejectedHeadline]]:
    ready = []
    rejected = []
    seen = set()
    for draft in response.headlines:
        reasons = check_headline(draft.text)
        key = comparison_text(draft.text).rstrip(".!?…")
        if key in seen:
            reasons.append("Duplicate of an earlier headline after normalising case and punctuation.")
        if reasons:
            rejected.append(RejectedHeadline(text=draft.text, reasons=reasons))
        else:
            ready.append(draft)
            seen.add(key)
    return ready, rejected


def build_prompt(source_title: str, source_body: str) -> str:
    if not source_body.strip():
        raise ValueError("Article body is empty. Headline generation needs article evidence.")
    article_data = {
        "original_title": source_title,
        "body_excerpt": source_body[:MAX_BODY_CHARS],
        "body_truncated": len(source_body) > MAX_BODY_CHARS,
    }
    prompt = PROMPT_PATH.read_text(encoding="utf-8").format(
        max_headline_chars=MAX_HEADLINE_CHARS,
        article_data=json.dumps(article_data, ensure_ascii=False),
    )
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"Prompt exceeds the {MAX_PROMPT_CHARS}-character input limit.")
    return prompt


def generate_headlines(
    client: genai.Client,
    article_id: int,
    source_title: str,
    source_body: str,
    model: str = MODEL,
    budget: RequestBudget | None = None,
) -> HeadlineResult:
    prompt = build_prompt(source_title, source_body)
    if budget is None:
        budget = RequestBudget(max_requests=1)
    reserve_request(budget, prompt, MAX_OUTPUT_TOKENS)
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0,
            max_output_tokens=MAX_OUTPUT_TOKENS,
            thinking_config=(
                types.ThinkingConfig(thinking_level="MINIMAL")
                if model in (MODEL, FALLBACK_MODEL) else None
            ),
            response_mime_type="application/json",
            response_schema=HeadlineResponse,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            http_options=types.HttpOptions(
                timeout=60000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        ),
    )
    record_response_usage(budget, response)
    if (
        response.candidates
        and response.candidates[0].finish_reason == types.FinishReason.MAX_TOKENS
    ):
        raise ValueError("Gemini reached the output token cap. Stopped without retrying.")
    if isinstance(response.parsed, HeadlineResponse):
        parsed = response.parsed
    elif response.text:
        parsed = HeadlineResponse.model_validate_json(response.text)
    else:
        raise ValueError("Gemini returned no headline response.")
    ready, rejected = check_response(parsed)
    return HeadlineResult(
        article_id=article_id,
        source_title=source_title,
        model=model,
        prompt_version=PROMPT_PATH.stem,
        body_chars_supplied=min(len(source_body), MAX_BODY_CHARS),
        body_truncated=len(source_body) > MAX_BODY_CHARS,
        requests=1,
        token_usage={
            name: getattr(response.usage_metadata, name, None)
            for name in (
                "prompt_token_count", "candidates_token_count",
                "thoughts_token_count", "total_token_count",
            )
        },
        ready_for_review=ready,
        rejected=rejected,
    )


def headline_article(
    conn: psycopg.Connection, client: genai.Client, article_id: int, model: str = MODEL,
) -> HeadlineResult:
    row = conn.execute(
        "select title, body from articles where id = %s", (article_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"No article with id {article_id}.")
    title, body = row
    return generate_headlines(client, article_id, title, body or "", model=model)


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Generate and check three alternative headlines")
    parser.add_argument("article_id", type=int)
    parser.add_argument("--model", default=MODEL, help=f"Gemini model (default: {MODEL})")
    parser.add_argument("--output", type=Path, help="Save checked suggestions and token usage as JSON")
    args = parser.parse_args()

    if not os.getenv("DATABASE_URL") or not os.getenv("GEMINI_API_KEY"):
        parser.exit(1, "Set DATABASE_URL and GEMINI_API_KEY in .env.\n")
    try:
        with (
            psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10) as conn,
            genai.Client(api_key=os.environ["GEMINI_API_KEY"]) as client,
        ):
            result = headline_article(conn, client, args.article_id, model=args.model)
    except ValidationError:
        parser.exit(1, "Gemini returned an invalid headline response. Stopped without retrying.\n")
    except errors.APIError as exc:
        parser.exit(1, api_error_message(exc) + "\n")
    except httpx.HTTPError:
        parser.exit(1, "Gemini connection failed. Stopped without retrying.\n")
    except psycopg.Error:
        parser.exit(1, "Database connection or query failed. Connection details suppressed.\n")
    except ValueError as exc:
        parser.exit(1, str(exc) + "\n")

    print(f"Model {result.model}, prompt {result.prompt_version}, requests {result.requests}")
    print(f"Returned token usage {json.dumps(result.token_usage)}")
    if result.body_truncated:
        print(f"Article body was truncated to {result.body_chars_supplied} characters.")
    print("\nHeadlines awaiting editorial review")
    for draft in result.ready_for_review:
        print(f"[{len(draft.text)}/{MAX_HEADLINE_CHARS}] {draft.text}")
    if not result.ready_for_review:
        print("No headline passed the code checks.")
    for rejected in result.rejected:
        print(f"\nRejected {rejected.text!r}")
        for reason in rejected.reasons:
            print(f"- {reason}")
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
        print(f"\nSaved {args.output}")


if __name__ == "__main__":
    main()
