"""Evidence-bound replacement prompts and one-attempt model calls for task 9."""

import json
from pathlib import Path

from google.genai import types
from pydantic import BaseModel, ConfigDict, Field, field_validator

import headlines
import rerank
import reviewer
import tagger


PROMPTS = Path(__file__).parent / "prompts"
PROMPT_PATHS = {
    "headlines": PROMPTS / "headline_regenerate_v1.txt",
    "tags": PROMPTS / "tagger_regenerate_v1.txt",
    "links": PROMPTS / "link_regenerate_v1.txt",
    "review": PROMPTS / "reviewer_replacements_v1.txt",
}
OUTPUT_CAPS = {
    "headlines": headlines.MAX_OUTPUT_TOKENS, "tags": tagger.MAX_OUTPUT_TOKENS,
    "links": rerank.MAX_OUTPUT_TOKENS, "review": reviewer.MAX_OUTPUT_TOKENS,
}


class ReplacementDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    replaces_id: str = Field(strict=True, min_length=1)
    reason: str = Field(strict=True, min_length=1, max_length=240)

    @field_validator("reason")
    @classmethod
    def nonblank_reason(cls, value):
        if not value.strip():
            raise ValueError("A replacement or withdrawal needs a reason.")
        return value


class HeadlineReplacement(ReplacementDecision):
    replacement: headlines.HeadlineDraft | None


class TagReplacement(ReplacementDecision):
    replacement: str | None = Field(strict=True)


class ReplacementLink(reviewer.ReviewLink):
    # Gemini's response-schema converter supports minimum, not exclusiveMinimum.
    id: int = Field(strict=True, ge=1)


class LinkReplacement(ReplacementDecision):
    replacement: ReplacementLink | None


class HeadlineRegeneration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decisions: list[HeadlineReplacement] = Field(min_length=1, max_length=3)


class TagRegeneration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decisions: list[TagReplacement] = Field(min_length=1, max_length=3)


class LinkRegeneration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decisions: list[LinkReplacement] = Field(min_length=1, max_length=3)


SCHEMAS = {"headlines": HeadlineRegeneration, "tags": TagRegeneration, "links": LinkRegeneration}


def item_data(item):
    return {
        "suggestion_id": item.version_id,
        "value": item.suggestion.model_dump() if isinstance(item.suggestion, reviewer.ReviewLink) else item.suggestion,
    }


def build_prompt(state, agent, rejected, accepted):
    limit = {"headlines": headlines.MAX_BODY_CHARS, "tags": tagger.MAX_BODY_CHARS, "links": 1500}[agent]
    data = {
        "source": reviewer.article_excerpt(state.source, limit),
        "rejected": [{**item_data(item), "reasons": item.reasons} for item in rejected],
        "accepted_context": [item_data(item) for item in accepted if item.agent == agent],
    }
    if agent == "tags":
        data["vocabulary"] = tagger.load_vocabulary()
    if agent == "links":
        data["candidates"] = [
            {"id": item.id, "title": item.title, "body_excerpt": item.body[:400],
             "body_truncated": len(item.body) > 400}
            for item in state.link_candidates
        ]
        data["minimum_usefulness"] = {
            "same_story": rerank.MIN_USEFULNESS_SAME_STORY,
            "related_or_explainer": rerank.MIN_USEFULNESS_OTHER,
        }
    prompt = PROMPT_PATHS[agent].read_text(encoding="utf-8").format(
        regeneration_data=json.dumps(data, ensure_ascii=False),
    )
    if len(prompt) > rerank.MAX_PROMPT_CHARS:
        raise ValueError("Regeneration prompt exceeds the input character limit.")
    return prompt


def generate(client, model, prompt, schema, budget, output_token_cap):
    rerank.reserve_request(budget, prompt, output_token_cap)
    response = client.models.generate_content(
        model=model, contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0, max_output_tokens=output_token_cap,
            thinking_config=(types.ThinkingConfig(thinking_level="MINIMAL")
                             if model in (rerank.MODEL, rerank.FALLBACK_MODEL) else None),
            response_mime_type="application/json", response_schema=schema,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            http_options=types.HttpOptions(timeout=60000, retry_options=types.HttpRetryOptions(attempts=1)),
        ),
    )
    rerank.record_response_usage(budget, response)
    if response.candidates and response.candidates[0].finish_reason not in (None, types.FinishReason.STOP):
        raise ValueError("Model response did not finish normally.")
    if isinstance(response.parsed, schema):
        return response.parsed
    if response.text:
        return schema.model_validate_json(response.text)
    raise ValueError("Model returned no response.")


def validate_replacements(response, rejected):
    expected = {item.version_id for item in rejected}
    received = [item.replaces_id for item in response.decisions]
    if len(received) != len(set(received)) or set(received) != expected:
        raise ValueError("Every rejected identifier must receive exactly one decision.")
