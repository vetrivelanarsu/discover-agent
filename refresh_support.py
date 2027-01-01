"""Shared limits, database locking and safe errors for corpus maintenance."""

import os
from contextlib import contextmanager
from pathlib import Path

import httpx
import psycopg
from dotenv import load_dotenv
from google.genai import errors


ROOT = Path(__file__).resolve().parent
LOCK_NAMESPACE = 1146307407  # Stable across processes.
LOCK_ID = 12


class JobAlreadyRunning(Exception):
    pass


def positive_int(value):
    number = int(value)
    if number < 1:
        raise ValueError("Limits must be positive integers.")
    return number


def safe_error(exc):
    # Never interpolate remote response bodies, connection strings or API keys.
    if isinstance(exc, errors.APIError):
        return f"Gemini request failed (HTTP {exc.code}); no retry."
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Source request failed (HTTP {exc.response.status_code})."
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "Request timed out; no retry."
    if isinstance(exc, psycopg.Error):
        return "Database operation failed; connection details suppressed."
    return "Operation failed; exception details suppressed."


def connect_database():
    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True,
                           connect_timeout=10, options="-c statement_timeout=30000")


@contextmanager
def job_database():
    """Hold a transaction advisory lock on its own connection.

    This works with transaction pooling and lets completed article/batch writes
    commit independently. Closing the transaction releases the lock on failure.
    """
    load_dotenv(ROOT / ".env")
    if not os.getenv("DATABASE_URL"):
        raise ValueError("DATABASE_URL is required.")
    with connect_database() as lock_conn, lock_conn.transaction():
        acquired = lock_conn.execute(
            "SELECT pg_try_advisory_xact_lock(%s, %s)", (LOCK_NAMESPACE, LOCK_ID),
        ).fetchone()[0]
        if not acquired:
            raise JobAlreadyRunning()
        with connect_database() as conn:
            def check_lock():
                lock_conn.execute("SELECT 1").fetchone()
            yield conn, check_lock
