import argparse
import calendar
import json
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

import feedparser
import httpx
import psycopg
import trafilatura

from refresh_support import JobAlreadyRunning, job_database, positive_int, safe_error


FEED_URL = "https://feeds.bbci.co.uk/news/business/rss.xml"
USER_AGENT = "discover-agent/0.1 (personal learning project)"
SKIPPED_PATHS = ("/videos/", "/live/", "/sounds/", "/programmes/")
MIN_BODY_LENGTH = 500
FOOTER_MARKERS = ("Get in touch", "Related topics")
DEFAULT_MAX_ARTICLES = 10
MAX_FEED_ENTRIES = 200


def clean_url(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def remove_callouts(lines: list[str]) -> list[str]:
    cleaned = []
    skip_next = False
    for i, line in enumerate(lines):
        if skip_next:
            skip_next = False
            continue
        if line.strip() == "Get in touch":
            next_line = lines[i + 1].strip() if i + 1 < len(lines) else ""
            if next_line.endswith("?"):
                skip_next = True
            continue
        cleaned.append(line)
    return cleaned


def clean_body(body: str) -> str:
    lines = body.splitlines()
    for i, line in enumerate(lines):
        if line.strip() in FOOTER_MARKERS and i > len(lines) * 0.6:
            lines = lines[:i]
            break
    return "\n".join(remove_callouts(lines)).strip()


def published_at(entry: feedparser.FeedParserDict) -> datetime | None:
    parsed = entry.get("published_parsed")
    if parsed is None:
        return None
    return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)


def ingest_articles(conn, client, *, max_articles=DEFAULT_MAX_ARTICLES,
                    check_lock=lambda: None, sleep=time.sleep, monotonic=time.monotonic):
    positive_int(max_articles)
    result = {"inserted": 0, "skipped": 0, "too_short": 0, "failed": 0,
              "article_requests": 0, "feed_requests": 0, "limited": False, "error": None}
    try:
        check_lock()
        result["feed_requests"] = 1
        feed_response = client.get(FEED_URL)
        feed_response.raise_for_status()
        feed = feedparser.parse(feed_response.content)
        if not feed.get("version"):
            raise ValueError("Source did not return a feed.")
        last_request_at = monotonic()
        seen = set()
        result["limited"] = len(feed.entries) > MAX_FEED_ENTRIES
        for entry in feed.entries[:MAX_FEED_ENTRIES]:
            if result["article_requests"] >= max_articles:
                result["limited"] = True
                break
            raw_url = entry.get("link")
            if not raw_url:
                result["failed"] += 1
                continue
            url = clean_url(raw_url)
            parts = urlsplit(url)
            if (parts.scheme not in {"https", "http"}
                    or parts.hostname not in {"www.bbc.co.uk", "www.bbc.com", "bbc.co.uk", "bbc.com"}
                    or parts.username or parts.password
                    or any(path in parts.path.lower() for path in SKIPPED_PATHS)
                    or url in seen):
                result["skipped"] += 1
                continue
            seen.add(url)
            if conn.execute("SELECT 1 FROM articles WHERE url = %s", (url,)).fetchone():
                result["skipped"] += 1
                continue
            wait = 1.0 - (monotonic() - last_request_at)
            if wait > 0:
                sleep(wait)
            check_lock()
            result["article_requests"] += 1
            try:
                response = client.get(url)
                response.raise_for_status()
                body = trafilatura.extract(response.text)
                body = clean_body(body) if body else ""
                if len(body) < MIN_BODY_LENGTH:
                    result["too_short"] += 1
                    continue
                metadata = trafilatura.extract_metadata(response.text)
                check_lock()
                inserted = conn.execute(
                    """INSERT INTO articles (url, title, section, author, published_at, body)
                       VALUES (%s, %s, %s, %s, %s, %s)
                       ON CONFLICT (url) DO NOTHING RETURNING id""",
                    (url, entry.get("title", "Untitled article"), "Business",
                     metadata.author if metadata else None, published_at(entry), body),
                ).fetchone()
                result["inserted" if inserted else "skipped"] += 1
            except psycopg.Error:
                raise
            except Exception as exc:  # pylint: disable=broad-exception-caught  # Preserve safe failure reporting.
                result["failed"] += 1
                result["error"] = safe_error(exc)
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                    break
            finally:
                last_request_at = monotonic()
    except Exception as exc:  # pylint: disable=broad-exception-caught  # Preserve safe failure reporting.
        result["failed"] += 1
        result["error"] = safe_error(exc)
    return result


def main():
    parser = argparse.ArgumentParser(description="Fetch a bounded set of new BBC Business articles")
    parser.add_argument("--max-articles", type=positive_int, default=DEFAULT_MAX_ARTICLES,
                        help="Maximum article download attempts, including failed downloads (default: 10)")
    args = parser.parse_args()
    try:
        with job_database() as (conn, check_lock), httpx.Client(
            headers={"User-Agent": USER_AGENT}, follow_redirects=True, timeout=30.0,
        ) as client:
            result = ingest_articles(conn, client, max_articles=args.max_articles, check_lock=check_lock)
        print(json.dumps(result))
        return 1 if result["failed"] else 0
    except JobAlreadyRunning:
        print("Skipped: another ingestion or embedding job is running.")
        return 0
    except Exception as exc:  # pylint: disable=broad-exception-caught  # Preserve safe failure reporting.
        print(safe_error(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
