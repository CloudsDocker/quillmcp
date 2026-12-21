"""Neon connection, migrations, the pr_pipeline projection, and merge tokens.

Logging goes to stderr only: stdout is MCP's JSON-RPC channel.
"""

import logging
import os
import secrets
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from llm_core import load_env

load_env()
logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
TOKEN_TTL = timedelta(minutes=5)

LIVE_STATES = (
    "awaiting_review", "ready_to_merge", "merging", "deploying",
    "deploy_failed", "awaiting_manual_test", "promoting",
)
TERMINAL_STATES = ("done", "abandoned")

PROJECTED_COLUMNS = {
    "state", "title", "url", "head_ref", "base_ref", "mergeable", "merge_state_status",
    "review_decision", "checks", "merge_sha", "deploy_sha", "run_id", "run_url",
    "run_status", "blocking_reason", "last_checked_at", "promoted_pr",
    "nudged_at", "test_passed_at", "dismissed_at",
}


def database_url() -> str:
    url = os.getenv("PR_PIPELINE_DATABASE_URL")
    if not url:
        raise RuntimeError(
            "PR_PIPELINE_DATABASE_URL is not set. Put the Neon POOLED (pgBouncer) "
            "connection string in ai/mcp/.env."
        )
    return url


def thread_id(repo: str, number: int) -> str:
    return f"{repo}#{number}"


@contextmanager
def connect(dsn: str | None = None):
    """One connection, retrying acquisition once for Neon's cold start.

    prepare_threshold=None: pgBouncer in transaction mode cannot hold prepared
    statements across transactions.
    """
    target = dsn or database_url()
    try:
        conn = psycopg.connect(target, row_factory=dict_row, prepare_threshold=None)
    except psycopg.OperationalError as exc:
        logger.warning("connect failed (%s); retrying once after cold-start backoff", exc)
        time.sleep(2.0)
        conn = psycopg.connect(target, row_factory=dict_row, prepare_threshold=None)
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def run_migrations(conn) -> list[str]:
    """Apply unapplied migration files in filename order. Uses its own bookkeeping
    table so it cannot collide with job_tracker's or PostgresSaver's."""
    with conn.cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS pr_pipeline_migrations ("
            " filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        cur.execute("SELECT filename FROM pr_pipeline_migrations")
        done = {r["filename"] for r in cur.fetchall()}
    applied = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if path.name in done:
            continue
        logger.info("applying migration %s", path.name)
        with conn.cursor() as cur:
            cur.execute(path.read_text())
            cur.execute("INSERT INTO pr_pipeline_migrations (filename) VALUES (%s)", (path.name,))
        applied.append(path.name)
    return applied


# --- projection -------------------------------------------------------------

def adopt(conn, repo: str, number: int, account: str, promoted_from: str | None = None) -> bool:
    """Track a PR. An existing row is left alone, so a dismissed PR stays dismissed (§10.7)."""
    tid = thread_id(repo, number)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO pr_pipeline (thread_id, repo, number, account, state, promoted_from)"
            " VALUES (%s, %s, %s, %s, 'awaiting_review', %s) ON CONFLICT (thread_id) DO NOTHING",
            (tid, repo, number, account, promoted_from),
        )
        created = cur.rowcount == 1
        if promoted_from and not created:
            cur.execute(
                "UPDATE pr_pipeline SET promoted_from = %s WHERE thread_id = %s AND promoted_from IS NULL",
                (promoted_from, tid),
            )
    return created


def project(conn, tid: str, **fields) -> None:
    """Write projection columns for one row; `state_since` moves only on a state change."""
    unknown = set(fields) - PROJECTED_COLUMNS
    if unknown:
        raise ValueError(f"not projection columns: {sorted(unknown)}")
    if not fields:
        return
    sets = [sql.SQL("{} = {}").format(sql.Identifier(k), sql.Placeholder(k)) for k in fields]
    if "state" in fields:
        sets.append(sql.SQL(
            "state_since = CASE WHEN state IS DISTINCT FROM %(state)s THEN now() ELSE state_since END"
        ))
    sets.append(sql.SQL("updated_at = now()"))
    query = sql.SQL("UPDATE pr_pipeline SET {} WHERE thread_id = %(tid)s").format(sql.SQL(", ").join(sets))
    with conn.cursor() as cur:
        cur.execute(query, {**fields, "tid": tid})


def bump_test_attempts(conn, tid: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE pr_pipeline SET test_attempts = test_attempts + 1, updated_at = now() WHERE thread_id = %s",
            (tid,),
        )


def get_row(conn, tid: str) -> dict | None:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM pr_pipeline WHERE thread_id = %s", (tid,))
        return cur.fetchone()


def list_rows(conn, states: tuple[str, ...] | None = None, account: str | None = None) -> list[dict]:
    """`account` scopes the read to one work identity, so a scheduled job running in
    one contractor's folder never reaches the other's PRs."""
    clauses, params = [], []
    if states:
        clauses.append("state = ANY(%s)")
        params.append(list(states))
    if account:
        clauses.append("account = %s")
        params.append(account)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    with conn.cursor() as cur:
        cur.execute(f"SELECT * FROM pr_pipeline{where} ORDER BY state_since", params)
        return cur.fetchall()


# --- morning approval queue (design 2026-10-29 §3) --------------------------
# These arm a reminder and nothing else. No function here mints or spends a
# token, so queuing a PR can never merge it (§0).

def queue_morning_merge(conn, tid: str, when: datetime, head_sha: str | None) -> None:
    """Ask to be nudged about this PR at `when`. `head_sha` is advisory: it only
    lets the nudge say "head changed since you queued it"; it gates nothing."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE pr_pipeline SET merge_queued_at = %s, merge_queued_sha = %s,"
            " updated_at = now() WHERE thread_id = %s",
            (when, head_sha, tid),
        )


def clear_morning_merge(conn, tid: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE pr_pipeline SET merge_queued_at = NULL, merge_queued_sha = NULL,"
            " merge_nudged_at = NULL, updated_at = now() WHERE thread_id = %s",
            (tid,),
        )


def mark_morning_nudged(conn, tid: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE pr_pipeline SET merge_nudged_at = now(), updated_at = now()"
            " WHERE thread_id = %s",
            (tid,),
        )


def due_morning_merges(conn, account: str | None = None) -> list[dict]:
    """Queued rows whose slot has arrived and that have not been nudged yet today.

    Only `ready_to_merge` qualifies, so a PR that moved on overnight is simply not
    due. The sweep repeats across the window, hence the not-nudged-today clause;
    tomorrow's run nudges again, which is the intended persistent reminder.

    `account` scopes the sweep to one work identity, so one contractor's scheduled
    job never touches the other's PRs.
    """
    clauses = [
        "state = 'ready_to_merge'",
        "merge_queued_at IS NOT NULL",
        "merge_queued_at <= now()",
        "(merge_nudged_at IS NULL OR merge_nudged_at < date_trunc('day', now()))",
    ]
    params: list[object] = []
    if account:
        clauses.append("account = %s")
        params.append(account)
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT * FROM pr_pipeline WHERE {' AND '.join(clauses)} ORDER BY merge_queued_at",
            params,
        )
        return cur.fetchall()


# --- merge tokens (§10.1) ---------------------------------------------------

def mint_merge_token(conn, tid: str, account: str, head_sha: str) -> tuple[str, datetime]:
    token = secrets.token_urlsafe(24)
    expires = datetime.now(timezone.utc) + TOKEN_TTL
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO pr_merge_tokens (token, thread_id, account, head_sha, expires_at)"
            " VALUES (%s, %s, %s, %s, %s)",
            (token, tid, account, head_sha, expires),
        )
    return token, expires


def consume_merge_token(conn, token: str, tid: str) -> dict:
    """Spend a token atomically. Returns {account, head_sha}; raises if it is unknown,
    for another PR, expired, or already used. Committed at once, so a merge that then
    fails still leaves the token spent — a retry needs a fresh human confirmation."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE pr_merge_tokens SET used_at = now()"
            " WHERE token = %s AND thread_id = %s AND used_at IS NULL AND expires_at > now()"
            " RETURNING account, head_sha",
            (token, tid),
        )
        row = cur.fetchone()
    conn.commit()
    if row is None:
        raise PermissionError(f"merge token for {tid} is invalid, expired or already used")
    return row
