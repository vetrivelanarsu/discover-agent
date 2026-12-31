import argparse
import json
import os
from pathlib import Path
from typing import Literal

import httpx
import psycopg
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field, ValidationError, field_validator

from rerank import FALLBACK_MODEL, MAX_PROMPT_CHARS, MODEL, RequestBudget, api_error_message
from rerank import record_response_usage, reserve_request


PROMPT_PATH = Path(__file__).parent / "prompts" / "classify_v2.txt"
MAX_BODY_CHARS = 6000
MAX_OUTPUT_TOKENS = 256
MAX_REASON_CHARS = 240
ArticleType = Literal["breaking", "explainer", "long_form", "standard"]
TOKEN_FIELDS = (
    "prompt_token_count", "candidates_token_count", "thoughts_token_count", "total_token_count",
)
VALIDATION_CODES = {
    "json_invalid", "literal_error", "missing", "string_type", "string_too_short",
    "string_too_long", "value_error", "model_type",
}
FINISH_REASONS = {
    "STOP", "MAX_TOKENS", "SAFETY", "RECITATION", "OTHER", "BLOCKLIST",
    "PROHIBITED_CONTENT", "SPII", "MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL",
    "FINISH_REASON_UNSPECIFIED",
}


class ClassificationResponse(BaseModel):
    article_type: ArticleType
    reason: str = Field(
        strict=True, min_length=1, max_length=MAX_REASON_CHARS,
        description="One concise sentence explaining the format; aim for 80–120 characters.",
    )

    @field_validator("reason")
    @classmethod
    def reason_must_have_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Classification reasons must contain text.")
        return value


class ClassificationResult(ClassificationResponse):
    article_id: int
    source_title: str
    model: str
    prompt_version: str
    body_chars_supplied: int
    body_truncated: bool
    requests: int
    token_usage: dict[str, int | None]


class ClassificationIssue(BaseModel):
    field: Literal["article_type", "reason", "response"]
    code: str


class ClassificationFailure(BaseModel):
    status: Literal["incomplete"] = "incomplete"
    article_id: int
    model: str
    prompt_version: str
    phase: Literal["sdk_response", "response_validation"]
    error: str
    requests: int = 1
    token_usage: dict[str, int | None]
    finish_reason: str | None
    response_chars: int | None
    response_shape: str
    reason_chars: int | None
    issues: list[ClassificationIssue]


class ClassificationError(ValueError):
    """Carry safe diagnostics and usage without retaining raw model output."""

    def __init__(self, failure: ClassificationFailure):
        self.failure = failure
        super().__init__(failure.error)


def classification_failure(
    article_id: int, model: str, message: str,
    response: types.GenerateContentResponse | None = None,
    validation_error: ValidationError | None = None,
) -> ClassificationError:
    issues = []
    if validation_error is not None:
        for error in validation_error.errors(include_url=False, include_context=False, include_input=False):
            location = error["loc"][0] if error["loc"] else "response"
            issue = ClassificationIssue(
                field=location if location in {"article_type", "reason"} else "response",
                code=error["type"] if error["type"] in VALIDATION_CODES else "invalid",
            )
            if issue not in issues:
                issues.append(issue)
        details = ", ".join(f"{issue.field} ({issue.code})" for issue in issues)
        message = f"Classification validation failed: {details}. Stopped without retrying."
    text = response.text if response is not None else None
    shape = "unavailable" if response is None else "empty"
    reason_chars = None
    if text:
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            shape = "invalid_json"
        else:
            shape = type(data).__name__
            if isinstance(data, dict) and isinstance(data.get("reason"), str):
                reason_chars = len(data["reason"])
    finish = response.candidates[0].finish_reason if response is not None and response.candidates else None
    finish_name = finish.value if isinstance(finish, types.FinishReason) else None
    # Only fixed field names/codes, lengths and usage leave this function.
    # Validation messages, input values and exception context may contain secrets.
    return ClassificationError(ClassificationFailure(
        article_id=article_id, model=model, prompt_version=PROMPT_PATH.stem,
        phase="sdk_response" if response is None else "response_validation",
        error=message, token_usage={
            name: getattr(getattr(response, "usage_metadata", None), name, None) for name in TOKEN_FIELDS
        },
        finish_reason=finish_name if finish_name in FINISH_REASONS else "OTHER" if finish is not None else None,
        response_chars=len(text) if text is not None else None,
        response_shape=shape, reason_chars=reason_chars, issues=issues,
    ))


def build_prompt(source_title: str, source_body: str) -> str:
    if not source_body[:MAX_BODY_CHARS].strip():
        raise ValueError("Article excerpt is empty. Classification needs article evidence.")
    data = {
        "title": source_title,
        "body_excerpt": source_body[:MAX_BODY_CHARS],
        "body_chars_total": len(source_body),
        "body_truncated": len(source_body) > MAX_BODY_CHARS,
    }
    prompt = PROMPT_PATH.read_text(encoding="utf-8").format(
        max_reason_chars=MAX_REASON_CHARS, article_data=json.dumps(data, ensure_ascii=False),
    )
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"Prompt exceeds the {MAX_PROMPT_CHARS}-character input limit.")
    return prompt


def classify_article(
    client: genai.Client, article_id: int, source_title: str, source_body: str,
    model: str = MODEL, budget: RequestBudget | None = None,
) -> ClassificationResult:
    prompt = build_prompt(source_title, source_body)
    if budget is None:
        budget = RequestBudget(max_requests=1)
    reserve_request(budget, prompt, MAX_OUTPUT_TOKENS)
    config = types.GenerateContentConfig(
        temperature=0, max_output_tokens=MAX_OUTPUT_TOKENS,
        thinking_config=(
            types.ThinkingConfig(thinking_level="MINIMAL")
            if model in (MODEL, FALLBACK_MODEL) else None
        ),
        response_mime_type="application/json", response_schema=ClassificationResponse,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        http_options=types.HttpOptions(
            timeout=60000, retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    try:
        response = client.models.generate_content(model=model, contents=prompt, config=config)
    except ValidationError as exc:
        raise classification_failure(
            article_id, model, "SDK response validation failed.", validation_error=exc,
        ) from None
    record_response_usage(budget, response)
    if response.candidates:
        finish = response.candidates[0].finish_reason
        if finish == types.FinishReason.MAX_TOKENS:
            raise classification_failure(
                article_id, model, "Gemini reached the output token cap. Stopped without retrying.", response,
            ) from None
        if finish is not None and finish != types.FinishReason.STOP:
            raise classification_failure(
                article_id, model, "Gemini did not finish classification. Stopped without retrying.", response,
            ) from None
    try:
        if isinstance(response.parsed, ClassificationResponse):
            parsed = response.parsed
        elif response.text:
            parsed = ClassificationResponse.model_validate_json(response.text)
        else:
            raise classification_failure(article_id, model, "Gemini returned no classification response.", response)
    except ValidationError as exc:
        raise classification_failure(
            article_id, model, "Classification validation failed.", response, exc,
        ) from None
    return ClassificationResult(
        **parsed.model_dump(), article_id=article_id, source_title=source_title,
        model=model, prompt_version=PROMPT_PATH.stem,
        body_chars_supplied=min(len(source_body), MAX_BODY_CHARS),
        body_truncated=len(source_body) > MAX_BODY_CHARS, requests=1,
        token_usage={
            name: getattr(response.usage_metadata, name, None)
            for name in TOKEN_FIELDS
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Classify a news article's format with one model request")
    parser.add_argument("article_id", type=int)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--output", type=Path, help="Save classification or safe failure diagnostics and token usage")
    args = parser.parse_args()
    load_dotenv()
    if not os.getenv("DATABASE_URL") or not os.getenv("GEMINI_API_KEY"):
        parser.exit(1, "Set DATABASE_URL and GEMINI_API_KEY in .env.\n")
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10) as conn:
            row = conn.execute("select title, body from articles where id = %s", (args.article_id,)).fetchone()
        if row is None:
            parser.exit(1, f"No article with id {args.article_id}.\n")
        with genai.Client(api_key=os.environ["GEMINI_API_KEY"]) as client:
            result = classify_article(client, args.article_id, row[0], row[1] or "", model=args.model)
    except ClassificationError as exc:
        failure = exc.failure
        print(failure.error)
        print(f"Returned token usage {json.dumps(failure.token_usage)}")
        print(f"Diagnostic details {failure.model_dump_json(exclude={'error', 'token_usage'})}")
        if args.output:
            try:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(failure.model_dump_json(indent=2) + "\n", encoding="utf-8")
            except OSError:
                parser.exit(1, "Could not save diagnostics. Details and usage are printed above.\n")
            print(f"Saved {args.output}")
        parser.exit(1)
    except errors.APIError as exc:
        parser.exit(1, api_error_message(exc) + "\n")
    except httpx.HTTPError:
        parser.exit(1, "Gemini connection failed. Stopped without retrying.\n")
    except psycopg.Error:
        parser.exit(1, "Database connection or query failed. Connection details suppressed.\n")
    except ValidationError:
        parser.exit(1, "Gemini returned an invalid classification. Stopped without retrying.\n")
    except ValueError as exc:
        parser.exit(1, str(exc) + "\n")
    except OSError:
        parser.exit(1, "Could not read the classifier prompt file.\n")
    print(f"Article type {result.article_type}: {result.reason}")
    print(f"Model {result.model}, prompt {result.prompt_version}, requests {result.requests}")
    print(f"Returned token usage {json.dumps(result.token_usage)}")
    if result.body_truncated:
        print(f"Article body was truncated to {result.body_chars_supplied} characters.")
    if args.output:
        try:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
        except OSError:
            parser.exit(1, "Could not save classification. Result and usage are printed above; no retry was made.\n")
        print(f"Saved {args.output}")


if __name__ == "__main__":
    main()
