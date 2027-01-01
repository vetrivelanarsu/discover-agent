"""Bounded ingestion followed by embedding, suitable for a daily scheduler."""

import argparse
import json
import logging
import os
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx

import embed
import ingest
from refresh_support import ROOT, JobAlreadyRunning, job_database, positive_int, safe_error


def run_refresh(*, max_new_articles=10, max_articles=10, max_requests=1, max_input_chars=20000):
    for limit in (max_new_articles, max_articles, max_requests, max_input_chars):
        positive_int(limit)
    result = {"status": "running", "started_at": datetime.now(timezone.utc).isoformat(),
              "ingestion": None, "embedding": None, "error": None}
    try:
        with job_database() as (conn, check_lock):
            with httpx.Client(headers={"User-Agent": ingest.USER_AGENT},
                              follow_redirects=True, timeout=30.0) as client:
                ingestion = ingest.ingest_articles(
                    conn, client, max_articles=max_new_articles, check_lock=check_lock,
                )
                result["ingestion"] = ingestion
            if ingestion["failed"]:
                result.update(status="failed", error="Ingestion had failures; embedding was not started.")
            else:
                embedding = embed.embed_articles(
                    conn, max_articles=max_articles, max_requests=max_requests,
                    max_input_chars=max_input_chars, check_lock=check_lock,
                )
                result["embedding"] = embedding
                result["status"] = embedding["status"]
                if result["status"] == "complete" and ingestion["limited"]:
                    result["status"] = "limited"
    except JobAlreadyRunning:
        result.update(status="skipped", error="Another ingestion or embedding job holds the lock.")
    except Exception as exc:  # pylint: disable=broad-exception-caught  # Keep persisted failure reports safe.
        result.update(status="failed", error=safe_error(exc))
    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    return result


def write_report(result, directory):
    directory.mkdir(parents=True, exist_ok=True)
    data = json.dumps(result, indent=2) + "\n"
    # A skipped overlapping job must not replace the active job's report.
    if result["status"] != "skipped":
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(data)
            os.replace(temporary, directory / "latest.json")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    # Writes happen after the DB lock is released. Logging uses an OS file lock
    # so overlapping invocations cannot rotate the same file concurrently.
    import fcntl
    with (directory / ".log.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        handler = RotatingFileHandler(directory / "refresh.log", maxBytes=1_000_000,
                                      backupCount=3, encoding="utf-8")
        try:
            handler.emit(logging.LogRecord("refresh", logging.INFO, "", 0,
                                           json.dumps(result), (), None))
        finally:
            handler.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-new-articles", type=positive_int, default=10)
    embed.add_limits(parser)
    parser.add_argument("--dry-run", action="store_true", help="Show limits offline; no database, HTTP or model calls")
    parser.add_argument("--report-dir", type=Path, default=ROOT / "var" / "refresh")
    args = parser.parse_args(argv)
    limits = {key: getattr(args, key) for key in ("max_new_articles", "max_articles", "max_requests", "max_input_chars")}
    if args.dry_run:
        print(json.dumps({"status": "planned", "limits": limits,
                          "max_embedding_articles": min(args.max_articles, args.max_requests * embed.BATCH_SIZE),
                          "batch_size": embed.BATCH_SIZE, "max_chars_per_article": embed.MAX_TEXT_CHARS,
                          "automatic_retries": 0, "note": "Character guards are not token counts. No external calls made."}, indent=2))
        return 0
    # Verify local reporting before starting external work.
    try:
        args.report_dir.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=args.report_dir):
            pass
    except OSError:
        print("Cannot write the refresh report directory; no work started.")
        return 1
    result = run_refresh(**limits)
    try:
        write_report(result, args.report_dir)
    except OSError:
        print("Could not save the local refresh report; completed database writes remain saved.")
        print(json.dumps(result))
        return 1
    print(json.dumps(result, indent=2))
    return 1 if result["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
