"""Runs the per-PR graphs against Neon: adopt, tick, act, merge preview, remind.

Every MCP call is its own short-lived process, so each entry point opens its own
connections, works, and closes them. Durable state is all in Postgres.
"""

import logging
from contextlib import contextmanager
from datetime import datetime, timezone

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command
from psycopg.rows import dict_row

import github
import morning
import notify
import store
from accounts import WORK_ACCOUNTS, AccountError, account_for_repo, resolve_account
from graph import build_graph

logger = logging.getLogger(__name__)


class LiveDeps:
    """The graph's side effects, for real. Projection writes commit at once so the
    portal sees a transition even if a later node in the same run fails."""

    def __init__(self, conn):
        self.conn = conn

    def status(self, repo, number):
        return github.pr_status(repo, number)

    def runs(self, repo, sha):
        return github.runs_for_sha(repo, sha)

    def branch_tip(self, repo, branch):
        return github.branch_tip(repo, branch)

    def merge(self, tid, token, repo, number):
        grant = store.consume_merge_token(self.conn, token, tid)
        if grant["account"] != account_for_repo(repo):
            raise AccountError(f"token was minted for {grant['account']}, {repo} needs {account_for_repo(repo)}")
        github.merge_squash(repo, number, grant["head_sha"])

    def rerun(self, repo, run_ids):
        github.rerun_failed(repo, run_ids)

    def mark_ready(self, repo, number):
        github.mark_ready(repo, number)

    def promote(self, repo, head, base, title, body):
        return github.create_promotion_pr(repo, head, base, title, body)

    def adopt_promoted(self, repo, number, account, promoted_from):
        store.adopt(self.conn, repo, number, account, promoted_from=promoted_from)
        self.conn.commit()

    def project(self, tid, **fields):
        store.project(self.conn, tid, **fields)
        self.conn.commit()

    def bump_attempts(self, tid):
        store.bump_test_attempts(self.conn, tid)
        self.conn.commit()

    def ntfy(self, event, repo, number, title=None):
        notify.notify_ntfy(event, repo, number, title=title)

    def email(self, pr, account):
        notify.send_email(*notify.approval_email(pr, account))


@contextmanager
def engine(dsn: str | None = None, deps_factory=LiveDeps):
    """(conn, graph) with migrations and checkpoint tables in place.

    PostgresSaver.setup() keeps its own `checkpoint_migrations` bookkeeping, and our
    migrations use `pr_pipeline_migrations`, so the two coexist in one database.
    """
    url = dsn or store.database_url()
    with store.connect(url) as conn, psycopg.connect(
        url, autocommit=True, prepare_threshold=None, row_factory=dict_row
    ) as saver_conn:
        store.run_migrations(conn)
        conn.commit()
        saver = PostgresSaver(saver_conn)
        saver.setup()
        yield conn, build_graph(deps_factory(conn), saver), url


@contextmanager
def thread_lock(url: str, tid: str):
    """Transaction-scoped advisory lock (session locks are unsafe behind pgBouncer).
    Yields False if another process is already driving this thread."""
    with psycopg.connect(url, prepare_threshold=None) as lock_conn:
        got = lock_conn.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s))", (tid,)).fetchone()[0]
        try:
            yield got
        finally:
            lock_conn.rollback()


def _config(tid: str) -> dict:
    return {"configurable": {"thread_id": tid}}


def pending(graph, tid: str) -> dict | None:
    """The interrupt the thread is paused on: {stage, accepts}, or None."""
    snap = graph.get_state(_config(tid))
    if snap.next and not snap.interrupts:
        try:
            graph.invoke(None, _config(tid))
            snap = graph.get_state(_config(tid))
        except Exception as exc:
            logger.warning("failed to advance pending nodes on %s: %s", tid, exc)
    return snap.interrupts[0].value if snap.interrupts else None


def _start_or_resume(graph, row: dict, cmd: dict) -> None:
    tid = row["thread_id"]
    snap = graph.get_state(_config(tid))
    if not snap.values:
        graph.invoke({"thread_id": tid, "repo": row["repo"], "number": row["number"],
                      "account": row["account"]}, _config(tid))
    elif snap.next and not snap.interrupts:
        graph.invoke(None, _config(tid))
        snap = graph.get_state(_config(tid))
        if snap.interrupts:
            graph.invoke(Command(resume=cmd, update={"note": None}), _config(tid))
    elif snap.interrupts:
        graph.invoke(Command(resume=cmd, update={"note": None}), _config(tid))


def reconcile(conn, graph, row: dict) -> None:
    """Where checkpoint and projection disagree on the state, the checkpoint wins
    (§14.4). Only `state` is corrected; human-authored columns are never touched."""
    stage = graph.get_state(_config(row["thread_id"])).values.get("stage")
    if stage and stage != row["state"]:
        logger.warning("projection drift on %s: %s -> %s", row["thread_id"], row["state"], stage)
        store.project(conn, row["thread_id"], state=stage)
        conn.commit()


def _jsonable(row: dict) -> dict:
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in row.items()}


def list_pipeline(state: str | None = None, dsn: str | None = None) -> list[dict]:
    with store.connect(dsn) as conn:
        store.run_migrations(conn)
        rows = store.list_rows(conn, (state,) if state else None)
    return [_jsonable(r) for r in rows]


def _tick_rows(conn, graph, url, rows) -> list[str]:
    errors = []
    for row in rows:
        with thread_lock(url, row["thread_id"]) as got:
            if not got:
                continue
            try:
                reconcile(conn, graph, row)
                _start_or_resume(graph, row, {"action": "tick"})
            except Exception as exc:  # noqa: BLE001 - one bad row must not stop the rest
                conn.rollback()
                errors.append(f"{row['thread_id']}: {exc}")
    return errors


def sync(dsn: str | None = None, deps_factory=LiveDeps, open_prs=github.open_prs,
         account: str | None = None) -> dict:
    """Adopt open @me PRs on work accounts (§10.7), then tick live rows.
    account: optional work account or alias (see GH_ACCOUNT_ALIASES) to scope adoption & ticking."""
    errors: list[str] = []
    adopted = 0
    target_accounts = WORK_ACCOUNTS
    if account and account != "any":
        try:
            target_accounts = (resolve_account(account),)
        except AccountError as exc:
            errors.append(str(exc))
            target_accounts = ()
    with engine(dsn, deps_factory) as (conn, graph, url):
        for acc in target_accounts:
            try:
                prs = open_prs(acc)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{acc}: {exc}")
                continue
            for pr in prs:
                try:
                    owner_account = account_for_repo(pr["repo"])
                except AccountError as exc:
                    errors.append(f"{pr['repo']}#{pr['number']}: {exc}")
                    continue
                if owner_account != acc:
                    errors.append(f"{pr['repo']}#{pr['number']}: authored as {acc}, "
                                  f"repo maps to {owner_account}; skipped")
                    continue
                adopted += store.adopt(conn, pr["repo"], pr["number"], acc)
        conn.commit()
        filter_acc = target_accounts[0] if len(target_accounts) == 1 else None
        errors += _tick_rows(conn, graph, url, store.list_rows(conn, store.LIVE_STATES, filter_acc))
        rows = store.list_rows(conn)
    return {"adopted": adopted, "rows": [_jsonable(r) for r in rows], "errors": errors,
            "synced_at": github.now_iso()}


def tick(state: str, dsn: str | None = None, deps_factory=LiveDeps,
         account: str | None = None) -> dict:
    """Re-check only rows in one state; the page polls `deploying` with this (§10.2),
    and a scheduled job polls `awaiting_review` so the approval push arrives without
    anyone opening the board. `account` scopes it to one work identity."""
    with engine(dsn, deps_factory) as (conn, graph, url):
        errors = _tick_rows(conn, graph, url, store.list_rows(conn, (state,), account))
        rows = store.list_rows(conn, (state,), account)
    return {"rows": [_jsonable(r) for r in rows], "errors": errors}


def resolve_target(conn, target: str, number: int | None = None) -> dict:
    """A live row by thread id, or by a repo-name fragment (+ optional PR number).
    Zero or several matches is an error, never a guess."""
    rows = store.list_rows(conn, store.LIVE_STATES)
    exact = [r for r in rows if r["thread_id"] == target]
    if exact:
        return exact[0]
    needle = target.lower()
    hits = [r for r in rows if needle in r["repo"].lower() and (number is None or r["number"] == number)]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise LookupError(f"no live pipeline row matches {target!r}" + (f" #{number}" if number else ""))
    raise LookupError(f"{target!r} is ambiguous: " + ", ".join(r["thread_id"] for r in hits))


def act(target: str, action: str, *, number: int | None = None, token: str | None = None,
        dsn: str | None = None, deps_factory=LiveDeps) -> dict:
    """Apply one command to one row, only if its paused stage accepts it."""
    with engine(dsn, deps_factory) as (conn, graph, url):
        row = resolve_target(conn, target, number)
        tid = row["thread_id"]
        with thread_lock(url, tid) as got:
            if not got:
                raise RuntimeError(f"{tid} is being updated by another process; try again")
            reconcile(conn, graph, row)
            waiting = pending(graph, tid)
            reconcile(conn, graph, row)
            if waiting is None:
                latest_row = store.get_row(conn, tid)
                if action == "tick" and latest_row and latest_row.get("state") in store.TERMINAL_STATES:
                    return {"row": _jsonable(latest_row), "note": f"{tid} is {latest_row['state']}"}
                raise RuntimeError(f"{tid} is not paused at a stage that takes commands")
            if action not in waiting["accepts"]:
                raise ValueError(f"{tid} is {waiting['stage']}; it accepts: {', '.join(waiting['accepts'])}")
            cmd = {"action": action}
            if token:
                cmd["token"] = token
            graph.invoke(Command(resume=cmd, update={"note": None}), _config(tid))
            note = graph.get_state(_config(tid)).values.get("note")
        result = store.get_row(conn, tid)
    return {"row": _jsonable(result), "note": note}


def merge_preview(target: str, *, number: int | None = None, dsn: str | None = None,
                  deps_factory=LiveDeps) -> dict:
    """Phase one of the merge gate (§10.1): the exact action, the identity it runs
    as, and a 5-minute single-use token bound to the head commit shown."""
    with engine(dsn, deps_factory) as (conn, graph, url):
        row = resolve_target(conn, target, number)
        tid = row["thread_id"]
        waiting = pending(graph, tid)
        if not waiting or waiting["stage"] != "ready_to_merge":
            raise ValueError(f"{tid} is {row['state']}, not ready_to_merge")
        status = deps_factory(conn).status(row["repo"], row["number"])
        if not github.is_ready(status):
            raise ValueError(f"{tid} is no longer ready: {github.blocking_reason(status)}")
        account = account_for_repo(row["repo"])
        if account != row["account"]:
            raise AccountError(f"{tid} is stored as {row['account']} but {row['repo']} maps to {account}")
        token, expires = store.mint_merge_token(conn, tid, account, status["headRefOid"])
    return {
        "action": "squash-merge", "thread_id": tid, "repo": row["repo"], "number": row["number"],
        "title": status["title"], "url": status["url"], "head_ref": status["headRefName"],
        "base_ref": status["baseRefName"], "head_sha": status["headRefOid"], "account": account,
        "token": token, "expires_at": expires.isoformat(), "fetched_at": status["fetched_at"],
    }


# --- morning approval queue (design 2026-10-29) -----------------------------
# Queuing arms a reminder; the dawn sweep notifies. Neither merges. The merge is
# always the user's own pr_merge_preview + pr_merge (§0), which is why nothing below
# touches `graph`, `mint_merge_token` or `github.merge_squash`.


def queue_morning_merge(target: str, *, number: int | None = None, dsn: str | None = None,
                        deps_factory=LiveDeps, now: datetime | None = None) -> dict:
    """Queue a ready PR for a morning approval nudge (§4). Refuses a PR that is not
    ready right now, so nothing is ever queued hopefully."""
    with store.connect(dsn) as conn:
        store.run_migrations(conn)
        row = resolve_target(conn, target, number)
        tid = row["thread_id"]
        if row["state"] != "ready_to_merge":
            raise ValueError(f"{tid} is {row['state']}, not ready_to_merge")
        status = deps_factory(conn).status(row["repo"], row["number"])
        if not github.is_ready(status):
            raise ValueError(f"{tid} is no longer ready: {github.blocking_reason(status)}")
        slot = morning.next_morning_slot(now or datetime.now().astimezone())
        store.queue_morning_merge(conn, tid, slot, status["headRefOid"])
    return {"thread_id": tid, "queued_for": slot.isoformat(), "head_sha": status["headRefOid"]}


def cancel_morning_merge(target: str, *, number: int | None = None, dsn: str | None = None) -> dict:
    with store.connect(dsn) as conn:
        row = resolve_target(conn, target, number)
        store.clear_morning_merge(conn, row["thread_id"])
    return {"thread_id": row["thread_id"], "queued_for": None}


def morning_nudge(dsn: str | None = None, deps_factory=LiveDeps, account: str | None = None) -> dict:
    """The morning job's entry point: notify about every queued PR whose slot has
    arrived, and drop the ones that stopped being ready overnight.

    It NEVER merges (§0). A PR still ready is surfaced and left exactly as it was,
    waiting for the user to approve it through the normal gate.

    `account` scopes the run to one work identity, so the scheduled job in one
    contractor's folder never reaches the other's PRs.
    """
    nudged: list[str] = []
    cleared: list[str] = []
    errors: list[str] = []
    with store.connect(dsn) as conn:
        # This runs unattended from a scheduled job, so it may well be the first
        # thing to touch the database after a schema change.
        store.run_migrations(conn)
        deps = deps_factory(conn)
        for row in store.due_morning_merges(conn, account):
            tid = row["thread_id"]
            try:
                status = deps.status(row["repo"], row["number"])
                if github.is_ready(status):
                    event = ("morning_merge_due" if status["headRefOid"] == row["merge_queued_sha"]
                             else "morning_merge_head_changed")
                    deps.ntfy(event, row["repo"], row["number"])
                    store.mark_morning_nudged(conn, tid)
                    nudged.append(tid)
                else:
                    # Not ready any more: stop nagging, say so, merge nothing.
                    store.clear_morning_merge(conn, tid)
                    deps.ntfy("morning_merge_cleared", row["repo"], row["number"])
                    cleared.append(tid)
            except Exception as exc:  # noqa: BLE001 - one bad row must not stop the rest
                errors.append(f"{tid}: {exc}")
    return {"nudged": nudged, "cleared": cleared, "errors": errors}


def remind(tid: str, dsn: str | None = None) -> str:
    """The daily reminder job's entry point. Sends only while the row is still
    awaiting its manual test, so a reminder left behind cannot nag after a pass."""
    with store.connect(dsn) as conn:
        row = store.get_row(conn, tid)
    if row is None or row["state"] != "awaiting_manual_test":
        return f"{tid}: {row['state'] if row else 'untracked'}; no reminder sent"
    day = (datetime.now(timezone.utc) - row["state_since"]).days + 1
    # Escalate to high priority after day 3 (design §7.3, left to the builder).
    notify.notify_ntfy("manual_test_due", row["repo"], row["number"], day=day, priority=3 if day <= 3 else 4)
    return f"{tid}: reminder sent (day {day})"

