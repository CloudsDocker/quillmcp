"""The per-PR pipeline as a LangGraph graph (design §14).

One thread per PR. Every pause is an `interrupt()` in a dedicated *wait* node that
does nothing else, so a resume value always lands on the interrupt it was meant
for; the *check* nodes after it do the GitHub reads and pick the next stage. Each
interrupt names the commands it accepts; `pipeline.act` refuses any other.

Nodes write the projection as they transition (§14.3). `interrupt()` is a pause,
not an authorization: the merge node still spends a single-use token (§14.5).
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from github import PROMOTIONS, blocking_reason, is_ready

logger = logging.getLogger(__name__)

NO_RUN_GRACE = timedelta(minutes=30)

ACCEPTS: dict[str, list[str]] = {
    "awaiting_review": ["tick", "nudge", "mark_ready", "abandon"],
    "ready_to_merge": ["tick", "merge", "nudge", "abandon"],
    "deploying": ["tick", "abandon"],
    "deploy_failed": ["tick", "rerun", "abandon"],
    "awaiting_manual_test": ["tick", "test_passed", "test_failed", "abandon"],
}


class Deps(Protocol):
    def status(self, repo: str, number: int) -> dict: ...
    def runs(self, repo: str, sha: str) -> dict: ...
    def branch_tip(self, repo: str, branch: str) -> str | None: ...
    def merge(self, tid: str, token: str, repo: str, number: int) -> None: ...
    def rerun(self, repo: str, run_ids: list[int]) -> None: ...
    def mark_ready(self, repo: str, number: int) -> None: ...
    def promote(self, repo: str, head: str, base: str, title: str, body: str) -> int: ...
    def adopt_promoted(self, repo: str, number: int, account: str, promoted_from: str) -> None: ...
    def project(self, tid: str, **fields) -> None: ...
    def bump_attempts(self, tid: str) -> None: ...
    def ntfy(self, event: str, repo: str, number: int, title: str | None = None) -> None: ...
    def email(self, pr: dict, account: str) -> None: ...


class PRState(TypedDict, total=False):
    thread_id: str
    repo: str
    number: int
    account: str
    stage: str
    cmd: dict
    pr: dict                 # title, url, head_ref, base_ref, head_sha from the last fetch
    deploy_sha: str | None   # the commit whose runs decide the deploy (§10.4)
    fix_after_sha: str | None
    deploy_wait_since: str | None
    failed_run_ids: list[int]
    note: str | None         # last action error, returned to the caller


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _wait(stage: str):
    def node(state: PRState) -> dict:
        return {"cmd": interrupt({"stage": stage, "accepts": ACCEPTS[stage]})}
    node.__name__ = f"wait_{stage}"
    return node


def _route_cmd(routes: dict[str, str], fallback: str):
    def route(state: PRState) -> str:
        return routes.get((state.get("cmd") or {}).get("action"), fallback)
    return route


def build_graph(deps: Deps, checkpointer: Any):
    def review_check(state: PRState) -> dict:
        tid, repo, number = state["thread_id"], state["repo"], state["number"]
        previous = state.get("stage")
        s = deps.status(repo, number)
        pr = {"title": s["title"], "url": s["url"], "head_ref": s["headRefName"],
              "base_ref": s["baseRefName"], "head_sha": s["headRefOid"]}
        github = dict(
            title=s["title"], url=s["url"], head_ref=s["headRefName"], base_ref=s["baseRefName"],
            mergeable=s.get("mergeable"), merge_state_status=s.get("mergeStateStatus"),
            review_decision=s.get("reviewDecision"), checks=s["checks"],
            last_checked_at=s["fetched_at"],
        )
        if s["state"] == "MERGED":
            deps.project(tid, state="deploying", merge_sha=s["mergeCommit"],
                         deploy_sha=s["mergeCommit"], blocking_reason=None, **github)
            return {"stage": "deploying", "pr": pr, "deploy_sha": s["mergeCommit"],
                    "deploy_wait_since": _now().isoformat()}
        if s["state"] == "CLOSED":
            deps.project(tid, state="abandoned", blocking_reason="closed on GitHub", **github)
            return {"stage": "abandoned", "pr": pr}
        if is_ready(s):
            deps.project(tid, state="ready_to_merge", blocking_reason=None, **github)
            # The last required approval just landed (reviewDecision only flips to
            # APPROVED once branch protection is satisfied), so this is "it is yours
            # to merge now". A PR on a branch that needs no review reports an empty
            # reviewDecision: it is ready, but nothing was approved and there was
            # never anything to wait for, so it surfaces on the board without a push.
            if previous != "ready_to_merge" and s.get("reviewDecision") == "APPROVED":
                _safe_ntfy("review_approved", repo, number, title=s["title"])
            return {"stage": "ready_to_merge", "pr": pr}
        deps.project(tid, state="awaiting_review", blocking_reason=blocking_reason(s), **github)
        return {"stage": "awaiting_review", "pr": pr}

    def merge(state: PRState) -> dict:
        tid = state["thread_id"]
        deps.project(tid, state="merging")
        try:
            deps.merge(tid, state["cmd"].get("token", ""), state["repo"], state["number"])
        except Exception as exc:  # noqa: BLE001 - reported to the caller; review_check re-derives state
            logger.warning("merge refused for %s: %s", tid, exc)
            return {"note": f"merge not done: {exc}"}
        return {}

    def nudge(state: PRState) -> dict:
        tid = state["thread_id"]
        deps.email({**state["pr"], "repo": state["repo"], "number": state["number"]}, state["account"])
        deps.project(tid, nudged_at=_now())
        return {}

    def mark_ready(state: PRState) -> dict:
        deps.mark_ready(state["repo"], state["number"])
        return {}

    def deploy_check(state: PRState) -> dict:
        tid, repo, number = state["thread_id"], state["repo"], state["number"]
        previous = state.get("stage")
        sha = state.get("deploy_sha")
        since = state.get("deploy_wait_since") or _now().isoformat()
        if not sha:
            head_ref = state["pr"]["head_ref"]
            tip = deps.branch_tip(repo, head_ref)
            if not tip or tip == state.get("fix_after_sha"):
                reason = (f"waiting for a fix commit on {head_ref}" if tip
                          else f"branch {head_ref} not found — push the fix there")
                deps.project(tid, state="deploying", blocking_reason=reason, last_checked_at=_now())
                return {"stage": "deploying", "deploy_wait_since": since}
            sha = tip
        r = deps.runs(repo, sha)
        run = dict(deploy_sha=sha, run_id=r["run_id"], run_url=r["run_url"],
                   run_status=r["status"], last_checked_at=r["fetched_at"])
        out = {"deploy_sha": sha, "deploy_wait_since": since, "failed_run_ids": r["failed_run_ids"]}
        if r["status"] in ("none", "running"):
            if r["status"] == "running":
                reason = "deploy running"
            elif _now() - datetime.fromisoformat(since) > NO_RUN_GRACE:
                reason = f"no deploy run found for {sha[:7]}"
            else:
                reason = "waiting for deploy run to start"
            deps.project(tid, state="deploying", blocking_reason=reason, **run)
            return {**out, "stage": "deploying"}
        if r["status"] == "success":
            deps.project(tid, state="awaiting_manual_test", blocking_reason="manual test outstanding", **run)
            if previous != "awaiting_manual_test":
                _safe_ntfy("deploy_succeeded", repo, number)
            return {**out, "stage": "awaiting_manual_test"}
        deps.project(tid, state="deploy_failed", blocking_reason=f"run {r['run_id']} failed", **run)
        if previous != "deploy_failed":
            _safe_ntfy("deploy_failed", repo, number)
        return {**out, "stage": "deploy_failed"}

    def rerun(state: PRState) -> dict:
        try:
            deps.rerun(state["repo"], state.get("failed_run_ids") or [])
        except Exception as exc:  # noqa: BLE001
            return {"note": f"rerun not done: {exc}"}
        # The rerun reuses the run ids, so the same sha is watched again. The stage
        # stays deploy_failed so a not-yet-restarted run does not notify twice.
        return {}

    def test_failed(state: PRState) -> dict:
        tid = state["thread_id"]
        deps.bump_attempts(tid)
        # The fix lands on the same branch (§10.6); its new tip is the next deploy.
        return {"stage": "deploying", "fix_after_sha": state.get("deploy_sha"),
                "deploy_sha": None, "deploy_wait_since": _now().isoformat()}

    def promote(state: PRState) -> dict:
        tid, repo, pr = state["thread_id"], state["repo"], state["pr"]
        deps.project(tid, state="promoting", test_passed_at=_now(), blocking_reason=None)
        target = PROMOTIONS.get(pr["base_ref"])
        if target is None:
            deps.project(tid, state="done")
            return {"stage": "done"}
        number = deps.promote(
            repo, pr["base_ref"], target,
            f"Promote {pr['base_ref']} → {target}: {pr['title']}",
            f"Promotes {pr['url']} after a passed manual test in the lower environment.",
        )
        deps.adopt_promoted(repo, number, state["account"], tid)
        deps.project(tid, state="done", promoted_pr=number)
        return {"stage": "done"}

    def abandon(state: PRState) -> dict:
        deps.project(state["thread_id"], state="abandoned", dismissed_at=_now(),
                     blocking_reason="dismissed")
        return {"stage": "abandoned"}

    def _safe_ntfy(event: str, repo: str, number: int, title: str | None = None) -> None:
        # A notification failure must never block a state transition.
        try:
            deps.ntfy(event, repo, number, title=title)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ntfy %s failed: %s", event, type(exc).__name__)

    g = StateGraph(PRState)
    for name, fn in [
        ("review_check", review_check), ("merge", merge), ("nudge", nudge),
        ("mark_ready", mark_ready), ("deploy_check", deploy_check), ("rerun", rerun),
        ("test_failed", test_failed), ("promote", promote), ("abandon", abandon),
    ]:
        g.add_node(name, fn)
    for stage in ACCEPTS:
        g.add_node(f"wait_{stage}", _wait(stage))

    g.add_edge(START, "review_check")
    g.add_conditional_edges("review_check", lambda s: {
        "deploying": "deploy_check", "abandoned": END,
    }.get(s["stage"], f"wait_{s['stage']}"))
    g.add_conditional_edges("deploy_check", lambda s: f"wait_{s['stage']}")

    g.add_conditional_edges("wait_awaiting_review", _route_cmd(
        {"tick": "review_check", "nudge": "nudge", "mark_ready": "mark_ready", "abandon": "abandon"},
        "wait_awaiting_review"))
    g.add_conditional_edges("wait_ready_to_merge", _route_cmd(
        {"tick": "review_check", "merge": "merge", "nudge": "nudge", "abandon": "abandon"},
        "wait_ready_to_merge"))
    g.add_conditional_edges("wait_deploying", _route_cmd(
        {"tick": "deploy_check", "abandon": "abandon"}, "wait_deploying"))
    g.add_conditional_edges("wait_deploy_failed", _route_cmd(
        {"tick": "deploy_check", "rerun": "rerun", "abandon": "abandon"}, "wait_deploy_failed"))
    g.add_conditional_edges("wait_awaiting_manual_test", _route_cmd(
        {"test_passed": "promote", "test_failed": "test_failed", "abandon": "abandon"},
        "wait_awaiting_manual_test"))

    for name in ("merge", "nudge", "mark_ready"):
        g.add_edge(name, "review_check")
    g.add_edge("rerun", "deploy_check")
    g.add_edge("test_failed", "deploy_check")
    g.add_edge("promote", END)
    g.add_edge("abandon", END)
    return g.compile(checkpointer=checkpointer)
