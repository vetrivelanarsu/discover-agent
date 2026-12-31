import argparse
import json
import os
import re
from pathlib import Path
from typing import Annotated

import httpx
import psycopg
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field, ValidationError

from rerank import FALLBACK_MODEL, MAX_PROMPT_CHARS, MODEL, RequestBudget, api_error_message
from rerank import record_response_usage, reserve_request


PROMPT_PATH = Path(__file__).parent / "prompts" / "tagger_v1.txt"
VOCABULARY_PATH = Path(__file__).parent / "prompts" / "tag_vocabulary_v1.json"
MAX_TAGS = 3
MAX_BODY_CHARS = 12000
MAX_OUTPUT_TOKENS = 256


class TagResponse(BaseModel):
    # Membership and duplicates are checked per item to retain rejection reasons.
    tags: list[Annotated[str, Field(strict=True)]] = Field(
        max_length=MAX_TAGS, description="Zero to three exact controlled vocabulary keys",
    )


class RejectedTag(BaseModel):
    tag: str
    reasons: list[str]


class TagResult(BaseModel):
    article_id: int
    source_title: str
    model: str
    prompt_version: str
    vocabulary_version: str
    body_chars_supplied: int
    body_truncated: bool
    requests: int
    token_usage: dict[str, int | None]
    ready_for_review: list[str]
    rejected: list[RejectedTag]


def load_vocabulary() -> dict[str, str]:
    vocabulary = json.loads(VOCABULARY_PATH.read_text(encoding="utf-8"))
    if not isinstance(vocabulary, dict) or not vocabulary:
        raise ValueError("Tag vocabulary must be a nonempty object of keys and definitions.")
    for tag, definition in vocabulary.items():
        if not re.fullmatch(r"[a-z]+(?:-[a-z]+)*", tag):
            raise ValueError("Tag vocabulary keys must use lowercase words joined by hyphens.")
        if not isinstance(definition, str) or not definition.strip():
            raise ValueError("Every vocabulary tag needs a nonempty text definition.")
    return vocabulary


def check_response(
    response: TagResponse, vocabulary: dict[str, str],
) -> tuple[list[str], list[RejectedTag]]:
    ready = []
    rejected = []
    seen = set()
    for tag in response.tags:
        reasons = []
        if tag not in vocabulary:
            reasons.append("Tag is not an exact key in the controlled vocabulary.")
        if tag in seen:
            reasons.append("Duplicate of an earlier tag.")
        seen.add(tag)
        if reasons:
            rejected.append(RejectedTag(tag=tag, reasons=reasons))
        else:
            ready.append(tag)
    return ready, rejected


def build_prompt(source_title: str, source_body: str, vocabulary: dict[str, str]) -> str:
    if not source_body.strip():
        raise ValueError("Article body is empty. Tagging needs article evidence.")
    article_data = {
        "original_title": source_title,
        "body_excerpt": source_body[:MAX_BODY_CHARS],
        "body_truncated": len(source_body) > MAX_BODY_CHARS,
    }
    prompt = PROMPT_PATH.read_text(encoding="utf-8").format(
        max_tags=MAX_TAGS,
        vocabulary_data=json.dumps(vocabulary, ensure_ascii=False),
        article_data=json.dumps(article_data, ensure_ascii=False),
    )
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"Prompt exceeds the {MAX_PROMPT_CHARS}-character input limit.")
    return prompt


def generate_tags(
    client: genai.Client,
    article_id: int,
    source_title: str,
    source_body: str,
    model: str = MODEL,
    budget: RequestBudget | None = None,
) -> TagResult:
    vocabulary = load_vocabulary()
    prompt = build_prompt(source_title, source_body, vocabulary)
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
            response_schema=TagResponse,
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
    if isinstance(response.parsed, TagResponse):
        parsed = response.parsed
    elif response.text:
        parsed = TagResponse.model_validate_json(response.text)
    else:
        raise ValueError("Gemini returned no tag response.")
    ready, rejected = check_response(parsed, vocabulary)
    return TagResult(
        article_id=article_id,
        source_title=source_title,
        model=model,
        prompt_version=PROMPT_PATH.stem,
        vocabulary_version=VOCABULARY_PATH.stem,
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


def tag_article(
    conn: psycopg.Connection, client: genai.Client, article_id: int, model: str = MODEL,
) -> TagResult:
    row = conn.execute(
        "select title, body from articles where id = %s", (article_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"No article with id {article_id}.")
    title, body = row
    return generate_tags(client, article_id, title, body or "", model=model)


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Suggest up to three controlled vocabulary tags")
    parser.add_argument("article_id", type=int)
    parser.add_argument("--model", default=MODEL, help=f"Gemini model (default: {MODEL})")
    parser.add_argument("--output", type=Path, help="Save checked tags and token usage as JSON")
    args = parser.parse_args()

    if not os.getenv("DATABASE_URL") or not os.getenv("GEMINI_API_KEY"):
        parser.exit(1, "Set DATABASE_URL and GEMINI_API_KEY in .env.\n")
    try:
        with (
            psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10) as conn,
            genai.Client(api_key=os.environ["GEMINI_API_KEY"]) as client,
        ):
            result = tag_article(conn, client, args.article_id, model=args.model)
    except ValidationError:
        parser.exit(1, "Gemini returned an invalid tag response. Stopped without retrying.\n")
    except errors.APIError as exc:
        parser.exit(1, api_error_message(exc) + "\n")
    except httpx.HTTPError:
        parser.exit(1, "Gemini connection failed. Stopped without retrying.\n")
    except psycopg.Error:
        parser.exit(1, "Database connection or query failed. Connection details suppressed.\n")
    except ValueError as exc:
        parser.exit(1, str(exc) + "\n")
    except OSError:
        parser.exit(1, "Could not read the tag vocabulary or prompt file.\n")

    print(f"Model {result.model}, prompt {result.prompt_version}, requests {result.requests}")
    print(f"Vocabulary {result.vocabulary_version}")
    print(f"Returned token usage {json.dumps(result.token_usage)}")
    if result.body_truncated:
        print(f"Article body was truncated to {result.body_chars_supplied} characters.")
    print("\nTags awaiting editorial review")
    for tag in result.ready_for_review:
        print(f"- {tag}")
    if not result.ready_for_review:
        print("No tag passed the code checks." if result.rejected else "The model suggested no tags.")
    for rejected in result.rejected:
        print(f"\nRejected {rejected.tag!r}")
        for reason in rejected.reasons:
            print(f"- {reason}")
    if args.output:
        try:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
        except OSError:
            parser.exit(1, "Could not save the result. Tags and usage are printed above; no retry was made.\n")
        print(f"\nSaved {args.output}")


if __name__ == "__main__":
    main()
