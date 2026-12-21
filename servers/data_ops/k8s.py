import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import config


def _progress(msg: str) -> None:
    print(f"[data_ops] {msg}", file=sys.stderr, flush=True)


def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    _progress("kubectl: " + " ".join(cmd))
    return subprocess.run(cmd, capture_output=True, text=True, check=True, **kwargs)

_LOG_LINE_RE = re.compile(
    r"\[(?P<ts>[^\]]+)\] \{[^}]+\} "
    r"\[request_id=(?P<req_id>[^\s]+) correlation_id=(?P<corr_id>[^\]]+)\]"
    r".*?- (?P<msg>.+)"
)
_COMPLETE_RE = re.compile(r"║\s+(?:✅|❌)\s+REQUEST COMPLETE:\s+(?P<endpoint>/\S+)")
_RESULT_RE = re.compile(r"║\s+Result:\s+(?:✅\s+)?(?:❌\s+)?(?P<result>.+)")
_BULK_DONE_RE = re.compile(
    r"Bulk load completed for (?P<object>\S+) "
    r"\(job (?P<job_id>\S+)\): (?P<processed>\d+) processed, (?P<failed>\d+) failed"
)

_SF_ERROR_RE = re.compile(r"FIELD_INTEGRITY_EXCEPTION|INVALID_FIELD|sf__Error|DML_EXCEPTION", re.IGNORECASE)


def _first_pod(namespace: str) -> str:
    result = _run(
        [
            "kubectl", "get", "pods",
            "--context", config.K8S_CONTEXT,
            "-n", namespace,
            "-o", "jsonpath={.items[0].metadata.name}",
        ],
    )
    return result.stdout.strip()


def get_pod_status(env: str = config.DEFAULT_ENV, namespace: str | None = None) -> list[dict]:
    clean_env = (env or "").strip().lower()
    services = [
        (config.SF_NAMESPACE, "s-salesforce"),
        (config.P_NAMESPACE, "p-domestic"),
    ]
    if clean_env in ("all", "both"):
        services.append((config.ENVIRONMENTS["primary"]["namespace"], "airflow (primary/dev06)"))
        services.append((config.ENVIRONMENTS["uat1"]["namespace"], "airflow (uat1/dev01)"))
    else:
        env_name, ns = config.resolve_env(env=env, namespace=namespace)
        services.append((ns, f"airflow ({env_name})"))

    _progress("Checking pod health for " + " / ".join(lbl for _, lbl in services) + "…")
    out = []
    for ns, label in services:
        try:
            result = _run(
                ["kubectl", "get", "pods", "--context", config.K8S_CONTEXT, "-n", ns, "-o", "json"],
            )
            pods = json.loads(result.stdout).get("items", [])
            for pod in pods:
                meta = pod["metadata"]
                status = pod["status"]
                containers = status.get("containerStatuses", [{}])
                c = containers[0] if containers else {}
                out.append({
                    "service": label,
                    "namespace": ns,
                    "pod": meta["name"],
                    "ready": c.get("ready", False),
                    "restarts": c.get("restartCount", 0),
                    "phase": status.get("phase"),
                    "start_time": status.get("startTime"),
                })
        except Exception as exc:
            out.append({"service": label, "namespace": ns, "error": str(exc)})
    return out


def _parse_logs(raw: str, n: int, correlation_id: str | None, keyword: str | None = None) -> list[dict]:
    lines = raw.splitlines()
    groups: dict[str, dict] = {}

    for line in lines:
        m = _LOG_LINE_RE.match(line)
        if not m:
            continue
        corr = m.group("corr_id").strip()
        if corr == "-":
            continue
        if corr not in groups:
            groups[corr] = {
                "correlation_id": corr,
                "request_id": m.group("req_id"),
                "timestamp": m.group("ts"),
                "endpoint": None,
                "result": None,
                "http_status": None,
                "sf_object": None,
                "job_id": None,
                "records_processed": None,
                "records_failed": None,
            }
        bm = _BULK_DONE_RE.search(m.group("msg"))
        if bm:
            groups[corr].update(
                sf_object=bm.group("object"),
                job_id=bm.group("job_id"),
                records_processed=int(bm.group("processed")),
                records_failed=int(bm.group("failed")),
            )

    # Resolve endpoint + result from ╔ REQUEST COMPLETE blocks
    for i, line in enumerate(lines):
        ep_m = _COMPLETE_RE.search(line)
        if not ep_m:
            continue
        for j in range(i - 1, max(i - 6, -1), -1):
            lm = _LOG_LINE_RE.match(lines[j])
            if not lm:
                continue
            corr = lm.group("corr_id").strip()
            if corr not in groups:
                break
            groups[corr]["endpoint"] = ep_m.group("endpoint")
            for k in range(i + 1, min(i + 4, len(lines))):
                rm = _RESULT_RE.search(lines[k])
                if rm:
                    result_str = rm.group("result").strip()
                    groups[corr]["result"] = result_str
                    sc = re.search(r"\((\d{3})\)", result_str)
                    if sc:
                        groups[corr]["http_status"] = int(sc.group(1))
                    break
            break

    entries = list(groups.values())
    if correlation_id:
        entries = [e for e in entries if e["correlation_id"] == correlation_id]
    if keyword:
        needle = keyword.lower()
        entries = [
            e for e in entries
            if any(needle in str(v).lower() for v in e.values() if v is not None)
        ]
    entries.sort(key=lambda e: e["timestamp"], reverse=True)
    return entries[:n]


def get_sf_bulk_logs(n: int = 30, correlation_id: str | None = None, keyword: str | None = None) -> list[dict]:
    _progress(f"Fetching Salesforce bulk logs (n={n}, correlation_id={correlation_id!r}, keyword={keyword!r})…")
    pod = _first_pod(config.SF_NAMESPACE)
    tail = max(n * 60, 600)
    cmd = [
        "kubectl", "logs",
        "--context", config.K8S_CONTEXT,
        "-n", config.SF_NAMESPACE,
        pod,
        f"--tail={tail}",
    ]
    result = _run(cmd)
    entries = _parse_logs(result.stdout, n, correlation_id, keyword)
    _progress(f"Parsed {len(entries)} bulk-log entries from pod `{pod}`")
    return entries
