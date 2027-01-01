import argparse
import json
import math
import os
import time

from google import genai
from google.genai import types
from pgvector.psycopg import register_vector

from refresh_support import JobAlreadyRunning, job_database, positive_int, safe_error


MODEL = "gemini-embedding-001"
BATCH_SIZE = 10
BATCH_SLEEP_SECONDS = 20
OUTPUT_DIMENSIONALITY = 768
MAX_TEXT_CHARS = 2000
DEFAULT_MAX_ARTICLES = 10
DEFAULT_MAX_REQUESTS = 1
DEFAULT_MAX_INPUT_CHARS = 20000


def build_embedding_text(title: str, body: str | None) -> str:
    # Preserve the representation used by existing vectors.
    return f"{title}\n\n{(body or '')[:1500]}"


def normalize(vector: list[float]) -> list[float]:
    if not all(math.isfinite(value) for value in vector):
        raise ValueError("Gemini returned a non-finite embedding")
    magnitude = math.hypot(*vector)
    if not math.isfinite(magnitude) or magnitude == 0:
        raise ValueError("Gemini returned an invalid embedding")
    return [value / magnitude for value in vector]


def embed_batch(client, texts):
    if not 1 <= len(texts) <= BATCH_SIZE or any(len(text) > MAX_TEXT_CHARS for text in texts):
        raise ValueError("Embedding batch exceeds input limits")
    response = client.models.embed_content(
        model=MODEL, contents=texts,
        config=types.EmbedContentConfig(
            task_type="SEMANTIC_SIMILARITY", output_dimensionality=OUTPUT_DIMENSIONALITY,
            http_options=types.HttpOptions(timeout=60000, retry_options=types.HttpRetryOptions(attempts=1)),
        ),
    )
    if response.embeddings is None or len(response.embeddings) != len(texts):
        raise ValueError("Gemini returned an unexpected number of embeddings")
    vectors = []
    for embedding in response.embeddings:
        if embedding.values is None or len(embedding.values) != OUTPUT_DIMENSIONALITY:
            raise ValueError("Gemini returned an embedding with the wrong dimensions")
        vectors.append(normalize(embedding.values))
    return vectors


def new_client():
    return genai.Client(api_key=os.environ["GEMINI_API_KEY"], vertexai=False,
                        http_options=types.HttpOptions(timeout=60000,
                            retry_options=types.HttpRetryOptions(attempts=1)))


def embed_articles(conn, *, max_articles=DEFAULT_MAX_ARTICLES, max_requests=DEFAULT_MAX_REQUESTS,
                   max_input_chars=DEFAULT_MAX_INPUT_CHARS, check_lock=lambda: None,
                   client_factory=new_client, sleep=time.sleep):
    for limit in (max_articles, max_requests, max_input_chars):
        positive_int(limit)
    result = {"selected": 0, "embedded": 0, "requests": 0, "input_chars": 0,
              "remaining_at_least": 0, "status": "complete", "error": None}
    try:
        register_vector(conn)
        capacity = min(max_articles, max_requests * BATCH_SIZE)
        rows = conn.execute(
            """SELECT id, title, body FROM articles WHERE embedding IS NULL
               ORDER BY id LIMIT %s""", (capacity + 1,),
        ).fetchall()
        articles = rows[:capacity]
        result["selected"] = len(articles)
        result["remaining_at_least"] = len(rows)
        if not articles:
            return result
        prepared = [(row, build_embedding_text(row[1], row[2])) for row in articles]
        if any(len(text) > MAX_TEXT_CHARS for _, text in prepared):
            result.update(status="failed", error="An article exceeds the 2,000-character embedding input guard.")
            return result
        with client_factory() as client:
            for start in range(0, len(prepared), BATCH_SIZE):
                batch = prepared[start:start + BATCH_SIZE]
                chars = sum(len(text) for _, text in batch)
                if result["input_chars"] + chars > max_input_chars:
                    result["status"] = "limited"
                    break
                if result["requests"]:
                    sleep(BATCH_SLEEP_SECONDS)
                check_lock()
                result["requests"] += 1  # Failed attempts consume the allowance too.
                result["input_chars"] += chars
                vectors = embed_batch(client, [text for _, text in batch])
                check_lock()
                with conn.transaction():
                    for ((article_id, title, body), _), vector in zip(batch, vectors, strict=True):
                        updated = conn.execute(
                            """UPDATE articles SET embedding = %s, embedded_at = now()
                               WHERE id = %s AND embedding IS NULL
                               AND title = %s AND body IS NOT DISTINCT FROM %s RETURNING id""",
                            (vector, article_id, title, body),
                        ).fetchone()
                        if not updated:
                            raise ValueError("Article changed while embedding; batch not saved")
                result["embedded"] += len(batch)
        result["remaining_at_least"] -= result["embedded"]
        if result["remaining_at_least"]:
            result["status"] = "limited"
    except Exception as exc:  # pylint: disable=broad-exception-caught  # Preserve safe failure reporting.
        result.update(status="failed", error=safe_error(exc))
        result["remaining_at_least"] -= result["embedded"]
    return result


def add_limits(parser):
    parser.add_argument("--max-articles", type=positive_int, default=DEFAULT_MAX_ARTICLES)
    parser.add_argument("--max-requests", type=positive_int, default=DEFAULT_MAX_REQUESTS)
    parser.add_argument("--max-input-chars", type=positive_int, default=DEFAULT_MAX_INPUT_CHARS)


def main():
    parser = argparse.ArgumentParser(description="Embed a bounded backlog without retries")
    add_limits(parser)
    args = parser.parse_args()
    try:
        with job_database() as (conn, check_lock):
            result = embed_articles(conn, max_articles=args.max_articles, max_requests=args.max_requests,
                                    max_input_chars=args.max_input_chars, check_lock=check_lock)
        print(json.dumps(result))
        return 1 if result["status"] == "failed" else 0
    except JobAlreadyRunning:
        print("Skipped: another ingestion or embedding job is running.")
        return 0
    except Exception as exc:  # pylint: disable=broad-exception-caught  # Preserve safe failure reporting.
        print(safe_error(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
