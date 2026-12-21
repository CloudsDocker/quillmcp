"""Sentence -> structured intent (design §6.4). The model never decides a transition:
it only names one, and `pipeline.act` checks it against the stage the PR is paused
at. Anything that does not validate becomes `unknown` and does nothing (§9)."""

import json
import logging
import os

from llm_core import FallbackProvider, get_provider, structured_config_from_env

logger = logging.getLogger(__name__)

KINDS = ["search", "worklist", "action", "refresh", "unknown"]
ACTIONS = ["test_passed", "test_failed", "abandon", "nudge", "merge", "rerun", "mark_ready",
           "queue_morning_merge", "cancel_morning_merge"]
STATES = ["awaiting_review", "ready_to_merge", "merging", "deploying", "deploy_failed",
          "awaiting_manual_test", "promoting", "done", "abandoned"]

# Build account enum dynamically from the accounts registry so it stays in sync.
try:
    from accounts import ACCOUNT_ALIASES
    _account_enum = sorted(set(ACCOUNT_ALIASES.keys()) | {"any"})
except ImportError:
    _account_enum = ["any"]

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", "account", "pr_state", "base", "created_days_ago", "created_within_days",
                 "repo_contains", "repo_ends_with", "worklist_state", "action", "target",
                 "target_number"],
    "properties": {
        "kind": {"type": "string", "enum": KINDS},
        "account": {"type": "string", "enum": _account_enum},
        "pr_state": {"type": "string", "enum": ["open", "closed", "merged", "any"]},
        "base": {"type": ["string", "null"]},
        "created_days_ago": {"type": "array", "items": {"type": "integer"}},
        "created_within_days": {"type": ["integer", "null"]},
        "repo_contains": {"type": "array", "items": {"type": "string"}},
        "repo_ends_with": {"type": "array", "items": {"type": "string"}},
        "worklist_state": {"type": ["string", "null"], "enum": STATES + [None]},
        "action": {"type": ["string", "null"], "enum": ACTIONS + [None]},
        "target": {"type": ["string", "null"]},
        "target_number": {"type": ["integer", "null"]},
    },
}

SYSTEM = """You turn one sentence about GitHub pull requests into JSON. Do not invent values.

kind:
- "search": find PRs on GitHub ("list my PRs created today merged to master ...").
- "worklist": ask about the tracked pipeline ("what's waiting on me?", "which PRs are in manual test?").
- "action": change one tracked PR ("manual test passed for my repo", "merge X", "email me the approval message for Y", "drop Z").
- "refresh": re-sync everything or scoped PRs ("refresh", "sync", "refresh my prs", "refresh PRs from one account not all").
- "unknown": anything else, or if unsure.

account: one of the configured account aliases (or "any" when no account is mentioned in the sentence).
pr_state: "merged" for merged PRs, "open"/"closed" if said, else "any".
  Negations matter: "not merged", "unmerged", "still open", "not yet merged" all mean "open".
  "not closed" means "open". Only use "merged" when the user wants PRs that ARE merged.
base: target branch if named ("merged to master" -> "master"), else null.
created_days_ago: one integer per day named, 0 = today ("today and 2 days ago" -> [0, 2]). Else [].
created_within_days: for "in the last N days" -> N ("this week" -> 7). Else null.
repo_contains / repo_ends_with: repo-name fragments ("contains encoding" -> repo_contains ["encoding"];
  "ends with dags" -> repo_ends_with ["dags"]). Else [].
worklist_state: for a worklist question about one state, that state, else null.
action: test_passed | test_failed | abandon | nudge (email me the approval message / ask the team)
  | merge | rerun (rerun the failed deploy) | mark_ready (mark the draft ready for review)
  | queue_morning_merge (remind me to merge it in the morning / "merge X in the morning",
    "merge it tomorrow morning" — this only queues a reminder, it does not merge)
  | cancel_morning_merge ("cancel the morning merge for X"). Else null.
A plain "merge X" with no mention of the morning is always "merge", never queue_morning_merge.
target: the repo name or fragment the action is about, else null. target_number: a PR number if given, else null."""


class IntentError(ValueError):
    pass


def _provider():
    cfg = structured_config_from_env()
    # LM Studio first, Ollama as the fallback: the pattern git_checkin_e.sh already uses.
    return FallbackProvider([get_provider("lmstudio", cfg), get_provider("ollama", cfg)])


def validate(data: dict) -> dict:
    if not isinstance(data, dict):
        raise IntentError("not an object")
    missing = [k for k in SCHEMA["required"] if k not in data]
    if missing:
        raise IntentError(f"missing {missing}")
    out = {k: data[k] for k in SCHEMA["required"]}
    for key, spec in SCHEMA["properties"].items():
        value = out[key]
        if "enum" in spec and value not in spec["enum"]:
            raise IntentError(f"{key}={value!r} not allowed")
        if spec["type"] == "array":
            item = int if spec["items"]["type"] == "integer" else str
            if not isinstance(value, list) or not all(isinstance(v, item) and not isinstance(v, bool) for v in value):
                raise IntentError(f"{key} must be a list of {item.__name__}")
        elif key in ("created_within_days", "target_number"):
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                raise IntentError(f"{key} must be a non-negative integer or null")
        elif key in ("base", "target") and value is not None and not isinstance(value, str):
            raise IntentError(f"{key} must be a string or null")
    if any(d < 0 for d in out["created_days_ago"]):
        raise IntentError("created_days_ago must be non-negative")
    if out["kind"] == "action" and (not out["action"] or not out["target"]):
        raise IntentError("an action needs both action and target")
    return out


_tracer = None
_tracer_provider = None


def _get_tracer():
    global _tracer, _tracer_provider
    if _tracer is not None:
        return _tracer
    service_name = os.environ.get("OTEL_SERVICE_NAME") or "portal-api"
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "http://127.0.0.1:4318/v1/traces"
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TraceProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
        _tracer_provider = provider
        _tracer = provider.get_tracer("github_assistant")
    except Exception as exc:  # noqa: BLE001 - observability must fail open
        logger.debug("OTel telemetry unavailable: %s", exc)
        try:
            from opentelemetry import trace
            _tracer = trace.get_tracer("github_assistant")
        except Exception:
            _tracer = None
    return _tracer


def parse_intent(text: str, provider=None) -> dict:
    """Always returns a dict. On any failure: {"kind": "unknown", "reason": ...}."""
    tracer = _get_tracer()
    span_cm = None
    if tracer is not None:
        try:
            from opentelemetry import trace
            span_cm = tracer.start_as_current_span("parse_intent", kind=trace.SpanKind.SERVER)
        except Exception:
            span_cm = None

    if span_cm is not None:
        with span_cm as span:
            span.set_attribute("openinference.span.kind", "LLM")
            span.set_attribute("input.value", text)
            span.set_attribute("gen_ai.prompt", SYSTEM)
            span.set_attribute("gen_ai.schema", json.dumps(SCHEMA))
            model_name = getattr(provider or _provider(), "model", "unknown")
            span.set_attribute("gen_ai.model", model_name)
            try:
                data, usage = (provider or _provider()).complete_json(SYSTEM, text, SCHEMA, temperature=0)
                res = validate(data)
                span.set_attribute("output.value", json.dumps(res))
                tokens = (usage.get("tokens_in") or 0) + (usage.get("tokens_out") or 0)
                span.set_attribute("llm.usage.total_tokens", tokens)
                return res
            except Exception as exc:  # noqa: BLE001 - fail closed: an unparsed sentence does nothing
                logger.warning("intent parse failed: %s", exc)
                span.record_exception(exc)
                err_dict = {"kind": "unknown", "reason": f"could not understand that ({type(exc).__name__}: {exc})"}
                span.set_attribute("output.value", json.dumps(err_dict))
                return err_dict
            finally:
                if _tracer_provider is not None:
                    try:
                        _tracer_provider.force_flush(timeout_millis=1000)
                    except Exception:
                        pass
    else:
        try:
            data, _usage = (provider or _provider()).complete_json(SYSTEM, text, SCHEMA, temperature=0)
            return validate(data)
        except Exception as exc:  # noqa: BLE001 - fail closed: an unparsed sentence does nothing
            logger.warning("intent parse failed: %s", exc)
            return {"kind": "unknown", "reason": f"could not understand that ({type(exc).__name__}: {exc})"}
