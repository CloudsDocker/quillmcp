"""Airflow / Kubernetes helpers for the Data Ops MCP server.

Provides thin wrappers over ``kubectl`` and the Airflow API/CLI to list DAG
runs, inspect task instances, tail task logs, and report pod health across
any configured environment. All target clusters, namespaces, and pod label
selectors come from env vars (see :mod:`config`) so the module is tenant-
and org-agnostic.
"""

import ast
import base64
import json
import re
import socket
import subprocess
import sys
import time
from contextlib import contextmanager

import httpx

import config

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_ERROR_LINE_RE = re.compile(
    r"(?i)\b(error|exception|traceback|failed|variable_not_found|airflowruntimeerror)\b"
)


def _progress(msg: str) -> None:
    print(f"[data_ops] {msg}", file=sys.stderr, flush=True)


def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    _progress("kubectl: " + " ".join(cmd))
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=True, **kwargs)
    except subprocess.CalledProcessError as e:
        _progress(f"kubectl failed (exit {e.returncode}): {e.stderr.strip()}")
        raise


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def _local_run(cmd: list[str], timeout: float = 60, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    _progress("kubectl: " + " ".join(cmd))
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, check=check, timeout=timeout, **kwargs
        )
    except subprocess.CalledProcessError as e:
        _progress(f"kubectl failed (exit {e.returncode}): {e.stderr.strip()}")
        raise


def _wait_for_port(port: int, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.25)
    raise RuntimeError(f"port-forward on localhost:{port} not ready within {timeout}s")


def _get_airflow_admin_password(namespace: str | None = None, env: str | None = None) -> str:
    _, ns = config.resolve_env(env=env, namespace=namespace)
    result = _run(
        [
            "kubectl", "get", "secret", "airflow-secret",
            "--context", config.K8S_CONTEXT,
            "-n", ns,
            "-o", "jsonpath={.data.airflow_admin_password}",
        ],
    )
    return base64.b64decode(result.stdout.strip()).decode()


_ui_proc: subprocess.Popen | None = None
_ui_url: str | None = None


def open_ui_port_forward(namespace: str | None = None, local_port: int | None = None, env: str | None = None) -> str:
    global _ui_proc, _ui_url
    if _ui_proc is not None and _ui_proc.poll() is None:
        return _ui_url

    _, ns = config.resolve_env(env=env, namespace=namespace)
    if not local_port:
        s = socket.socket()
        s.bind(("", 0))
        local_port = s.getsockname()[1]
        s.close()

    cmd = [
        "kubectl", "port-forward",
        "--context", config.K8S_CONTEXT,
        "-n", ns,
        f"svc/{config.AIRFLOW_SVC}",
        f"{local_port}:{config.AIRFLOW_PORT}",
    ]
    _progress("kubectl: " + " ".join(cmd))
    _ui_proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _wait_for_port(local_port)
    _ui_url = f"http://localhost:{local_port}"
    _progress(f"Airflow UI port-forward ready at {_ui_url}")
    return _ui_url


def close_ui_port_forward() -> None:
    global _ui_proc, _ui_url
    if _ui_proc is not None:
        _ui_proc.terminate()
        _ui_proc.wait()
    _ui_proc = None
    _ui_url = None


@contextmanager
def _port_forward(namespace: str | None = None, env: str | None = None):
    _, ns = config.resolve_env(env=env, namespace=namespace)
    s = socket.socket()
    s.bind(("", 0))
    local_port = s.getsockname()[1]
    s.close()

    cmd = [
        "kubectl", "port-forward",
        "--context", config.K8S_CONTEXT,
        "-n", ns,
        f"svc/{config.AIRFLOW_SVC}",
        f"{local_port}:{config.AIRFLOW_PORT}",
    ]
    _progress("kubectl: " + " ".join(cmd) + " (ephemeral API tunnel)")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for_port(local_port)
        yield f"http://localhost:{local_port}"
    finally:
        proc.terminate()
        proc.wait()


def _get_jwt(base_url: str, password: str) -> str:
    resp = httpx.post(
        f"{base_url}/auth/token",
        json={"username": "admin", "password": password},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def get_dag_runs(dag_id: str = config.DEFAULT_DAG_ID, n: int = 5, env: str = config.DEFAULT_ENV, namespace: str | None = None) -> list[dict]:
    env_name, ns = config.resolve_env(env=env, namespace=namespace)
    _progress(f"Fetching last {n} DAG runs for `{dag_id}` in {env_name} ({ns})…")
    password = _get_airflow_admin_password(namespace=ns)
    with _port_forward(namespace=ns) as base_url:
        _progress(f"Airflow API GET /api/v2/dags/{dag_id}/dagRuns")
        token = _get_jwt(base_url, password)
        resp = httpx.get(
            f"{base_url}/api/v2/dags/{dag_id}/dagRuns",
            params={"limit": n, "order_by": "-start_date"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

    runs = [
        {
            "dag_run_id": r["dag_run_id"],
            "state": r["state"],
            "start_date": r.get("start_date"),
            "end_date": r.get("end_date"),
            "duration_seconds": r.get("duration"),
            "run_type": r["run_type"],
            "conf": r.get("conf", {}),
            "triggered_by": r.get("triggering_user_name"),
            "env": env_name,
            "namespace": ns,
        }
        for r in data.get("dag_runs", [])
    ]
    _progress(f"Got {len(runs)} DAG run(s)")
    return runs


def get_task_instances(dag_run_id: str, dag_id: str = config.DEFAULT_DAG_ID, env: str = config.DEFAULT_ENV, namespace: str | None = None) -> list[dict]:
    env_name, ns = config.resolve_env(env=env, namespace=namespace)
    _progress(f"Fetching task instances for run `{dag_run_id}` in {env_name} ({ns})…")
    password = _get_airflow_admin_password(namespace=ns)
    with _port_forward(namespace=ns) as base_url:
        _progress(f"Airflow API GET …/dagRuns/{dag_run_id}/taskInstances")
        token = _get_jwt(base_url, password)
        resp = httpx.get(
            f"{base_url}/api/v2/dags/{dag_id}/dagRuns/{dag_run_id}/taskInstances",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

    tasks = [
        {
            "task_id": ti["task_id"],
            "state": ti.get("state"),
            "start_date": ti.get("start_date"),
            "end_date": ti.get("end_date"),
            "duration": ti.get("duration"),
            "try_number": ti.get("try_number"),
            "env": env_name,
            "namespace": ns,
        }
        for ti in data.get("task_instances", [])
    ]
    tasks = sorted(tasks, key=lambda t: t.get("start_date") or "")
    _progress(f"Got {len(tasks)} task instance(s)")
    return tasks


def get_task_log(
    dag_id: str = config.DEFAULT_DAG_ID,
    dag_run_id: str = "latest",
    task_id: str = "",
    attempt: int = 1,
    grep: str | None = None,
    tail: int = 100,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Fetch task execution logs directly from the scheduler PVC ($K8S_CONTEXT).

    Supports multiple environments ('primary' / 'dev06', 'uat1' / 'dev01') or direct namespace.
    """
    if not task_id:
        raise ValueError("task_id is required")

    env_name, ns = config.resolve_env(env=env, namespace=namespace)

    if dag_run_id == "latest":
        runs = get_dag_runs(dag_id, n=1, env=env_name, namespace=ns)
        if not runs:
            raise RuntimeError(f"No runs found for DAG `{dag_id}` in {env_name} ({ns})")
        dag_run_id = runs[0]["dag_run_id"]

    run_dir = dag_run_id if dag_run_id.startswith("run_id=") else f"run_id={dag_run_id}"
    log_file_path = f"/airflow-logs/logs/dag_id={dag_id}/{run_dir}/task_id={task_id}/attempt={attempt}.log"

    _progress(f"Fetching task log from scheduler PVC ({env_name}: {ns}): {log_file_path}")

    cmd = [
        "kubectl", "exec",
        "-n", ns,
        "--context", config.K8S_CONTEXT,
        "deploy/airflow-scheduler-deployment", "--",
        "sh", "-c",
        f'if [ -f "{log_file_path}" ]; then cat "{log_file_path}"; else echo "LOG_FILE_NOT_FOUND: {log_file_path}"; fi'
    ]

    res = _local_run(cmd, timeout=45, check=False)
    raw_stdout = _strip_ansi(res.stdout or "")

    if "LOG_FILE_NOT_FOUND:" in raw_stdout:
        return {
            "dag_id": dag_id,
            "dag_run_id": dag_run_id,
            "task_id": task_id,
            "attempt": attempt,
            "log_path": log_file_path,
            "exists": False,
            "message": f"Log file not found at {log_file_path}",
            "bulk_summary": {},
            "matching_lines": [],
            "log_tail": [],
        }

    lines = raw_stdout.splitlines()
    bulk_summary = {}

    for line in lines:
        try:
            data = json.loads(line)
            evt = data.get("event", "")
        except Exception:
            evt = line

        if "Salesforce Object:" in evt:
            m = re.search(r"Salesforce Object:\s*([^\n\r]+)", evt)
            if m:
                bulk_summary["salesforce_object"] = m.group(1).strip()
        if "Snowflake Table:" in evt:
            m = re.search(r"Snowflake Table:\s*([^\n\r]+)", evt)
            if m:
                bulk_summary["snowflake_table"] = m.group(1).strip()
        if "ExternalId Field Name:" in evt:
            m = re.search(r"ExternalId Field Name:\s*([^\n\r]+)", evt)
            if m:
                bulk_summary["external_id_field"] = m.group(1).strip()
        if "Job ID:" in evt:
            m = re.search(r"Job ID:\s*([a-zA-Z0-9]+)", evt)
            if m:
                bulk_summary["job_id"] = m.group(1).strip()
        if "Successful Records:" in evt:
            m = re.search(r"Successful Records:\s*([0-9]+)", evt)
            if m:
                bulk_summary["processed_records"] = int(m.group(1).strip())
        if "Failed Records:" in evt:
            m = re.search(r"Failed Records:\s*([0-9]+)", evt)
            if m:
                bulk_summary["failed_records"] = int(m.group(1).strip())
        if "Returned value was:" in evt and "processed_records" not in bulk_summary:
            m = re.search(r"Returned value was:\s*(\{.*\})", evt)
            if m:
                try:
                    payload = ast.literal_eval(m.group(1))
                except (SyntaxError, ValueError):
                    payload = None
                if isinstance(payload, dict) and "extracted" in payload:
                    bulk_summary["extracted"] = int(payload.get("extracted") or 0)
                    bulk_summary["processed_records"] = int(payload.get("upserted") or 0)
                    bulk_summary["failed_records"] = int(payload.get("failed") or 0)

    if "processed_records" in bulk_summary and "failed_records" in bulk_summary:
        bulk_summary["succeeded_records"] = bulk_summary["processed_records"] - bulk_summary["failed_records"]

    matching_lines = []
    if grep:
        pattern = re.compile(grep, re.IGNORECASE)
        matching_lines = [l for l in lines if pattern.search(l)]
    else:
        matching_lines = [l for l in lines if _ERROR_LINE_RE.search(l)]

    log_tail = lines[-tail:] if tail > 0 else lines

    return {
        "dag_id": dag_id,
        "dag_run_id": dag_run_id,
        "task_id": task_id,
        "attempt": attempt,
        "env": env_name,
        "namespace": ns,
        "log_path": log_file_path,
        "exists": True,
        "total_lines": len(lines),
        "bulk_summary": bulk_summary,
        "matching_lines": matching_lines[:50],
        "log_tail": log_tail,
    }


def trigger_dag(dag_id: str, conf: dict, env: str = config.DEFAULT_ENV, namespace: str | None = None) -> dict:
    env_name, ns = config.resolve_env(env=env, namespace=namespace)
    _progress(f"Triggering DAG `{dag_id}` in {env_name} ({ns}) conf={conf!r}")
    password = _get_airflow_admin_password(namespace=ns)
    with _port_forward(namespace=ns) as base_url:
        _progress(f"Airflow API POST /api/v2/dags/{dag_id}/dagRuns")
        token = _get_jwt(base_url, password)
        resp = httpx.post(
            f"{base_url}/api/v2/dags/{dag_id}/dagRuns",
            json={"conf": conf, "logical_date": None},
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

    out = {
        "dag_id": dag_id,
        "dag_run_id": data["dag_run_id"],
        "state": data["state"],
        "env": env_name,
        "namespace": ns,
    }
    _progress(f"Triggered: {out}")
    return out


def rerun_last_dag(dag_id: str = config.DEFAULT_DAG_ID, env: str = config.DEFAULT_ENV, namespace: str | None = None) -> dict:
    """Trigger a new run using the same conf as the most recent DAG run."""
    env_name, ns = config.resolve_env(env=env, namespace=namespace)
    runs = get_dag_runs(dag_id, n=1, env=env_name, namespace=ns)
    if not runs:
        raise RuntimeError(f"No prior runs found for DAG `{dag_id}` in {env_name} ({ns}) — nothing to rerun")
    last = runs[0]
    conf = last.get("conf") or {}
    _progress(
        f"Rerunning `{dag_id}` in {env_name} ({ns}) with conf from `{last['dag_run_id']}` "
        f"(state={last.get('state')}) conf={conf!r}"
    )
    triggered = trigger_dag(dag_id, conf, env=env_name, namespace=ns)
    return {
        **triggered,
        "conf": conf,
        "source_dag_run_id": last["dag_run_id"],
        "source_state": last.get("state"),
    }


def trigger_local_dag(dag_id: str, conf: dict | None = None) -> dict:
    """Submit a Kubernetes Job that triggers a DAG on local minikube Airflow.

    Local minikube's airflow-secret has no admin password and the REST API is often
    too slow/unreliable from the Mac. The Job reuses the scheduler's pod config and
    runs independently because Airflow 3's CLI can remain open for several minutes.
    """
    conf = conf or {}
    run_id = f"data_ops__{time.time_ns()}"
    job_name = f"data_ops-dag-trigger-{time.time_ns()}"

    deployment = _run([
        "kubectl", "get",
        "--context", config.LOCAL_K8S_CONTEXT,
        "-n", config.LOCAL_AIRFLOW_NAMESPACE,
        f"deploy/{config.LOCAL_AIRFLOW_SCHEDULER_DEPLOY}",
        "-o", "json",
    ])
    pod_spec = json.loads(deployment.stdout)["spec"]["template"]["spec"]
    pod_spec["restartPolicy"] = "Never"
    container = pod_spec["containers"][0]
    container["command"] = [
        "airflow", "dags", "trigger", dag_id, "--run-id", run_id,
    ]
    container.pop("args", None)
    for field in ("livenessProbe", "readinessProbe", "startupProbe", "ports"):
        container.pop(field, None)
    if conf:
        container["command"].extend(["--conf", json.dumps(conf)])

    manifest = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name,
            "namespace": config.LOCAL_AIRFLOW_NAMESPACE,
        },
        "spec": {
            "activeDeadlineSeconds": 600,
            "backoffLimit": 0,
            "ttlSecondsAfterFinished": 120,
            "template": {
                "metadata": {"labels": {"app": "data_ops-dag-trigger"}},
                "spec": pod_spec,
            },
        },
    }
    _progress(f"Submitting local trigger job `{job_name}` for `{dag_id}` conf={conf!r}")
    _run(
        ["kubectl", "create", "--context", config.LOCAL_K8S_CONTEXT, "-f", "-"],
        input=json.dumps(manifest),
    )
    out = {
        "dag_id": dag_id,
        "dag_run_id": run_id,
        "state": "trigger_job_submitted",
        "conf": conf,
        "context": config.LOCAL_K8S_CONTEXT,
        "namespace": config.LOCAL_AIRFLOW_NAMESPACE,
        "job_name": job_name,
        "logs_command": (
            f"kubectl --context {config.LOCAL_K8S_CONTEXT} "
            f"-n {config.LOCAL_AIRFLOW_NAMESPACE} logs job/{job_name}"
        ),
    }
    _progress(f"Local trigger job submitted for `{dag_id}` as `{run_id}`")
    return out


def trigger_airflow_configs_import(conf: dict | None = None) -> dict:
    """Trigger `airflow_configs_import` on local minikube Airflow."""
    return trigger_local_dag(config.LOCAL_CONFIGS_IMPORT_DAG_ID, conf)


def _local_psql(sql: str) -> str:
    result = _local_run(
        [
            "kubectl", "exec",
            "--context", config.LOCAL_K8S_CONTEXT,
            "-n", config.LOCAL_AIRFLOW_NAMESPACE,
            "postgres-0", "--",
            "psql", "-U", "airflow", "-d", "airflow", "-At", "-F", "\t", "-c", sql,
        ],
        timeout=90,
    )
    return result.stdout.strip()


def _errorish_lines(text: str, limit: int = 40) -> list[str]:
    lines = [_strip_ansi(line) for line in (text or "").splitlines()]
    hits = [line for line in lines if _ERROR_LINE_RE.search(line)]
    return hits[-limit:]


def local_dag_error_logs(
    dag_id: str = config.LOCAL_CONFIGS_IMPORT_DAG_ID,
    n: int = 5,
    tail: int = 120,
) -> dict:
    """Collect failure details for a DAG on local minikube Airflow.

    Pulls recent dag_run / task_instance rows from Postgres, worker pod status +
    kubectl logs, scheduler error lines mentioning the DAG, and any task log
    files under /airflow-logs.
    """
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", dag_id or ""):
        raise ValueError(f"invalid dag_id: {dag_id!r}")
    _progress(f"Collecting local error details for `{dag_id}`…")
    ctx = config.LOCAL_K8S_CONTEXT
    ns = config.LOCAL_AIRFLOW_NAMESPACE

    runs_raw = _local_psql(
        "SELECT run_id, state, queued_at, start_date, end_date "
        f"FROM dag_run WHERE dag_id='{dag_id}' "
        "ORDER BY queued_at DESC NULLS LAST "
        f"LIMIT {int(n)};"
    )
    dag_runs = []
    for line in runs_raw.splitlines():
        parts = line.split("\t")
        if len(parts) >= 5:
            dag_runs.append({
                "run_id": parts[0],
                "state": parts[1],
                "queued_at": parts[2] or None,
                "start_date": parts[3] or None,
                "end_date": parts[4] or None,
            })

    ti_raw = _local_psql(
        "SELECT run_id, task_id, state, try_number, start_date, end_date "
        f"FROM task_instance WHERE dag_id='{dag_id}' "
        "AND state IN ('failed','up_for_retry','queued','running','up_for_reschedule') "
        "ORDER BY start_date DESC NULLS LAST "
        f"LIMIT {int(n) * 4};"
    )
    task_instances = []
    for line in ti_raw.splitlines():
        parts = line.split("\t")
        if len(parts) >= 6:
            task_instances.append({
                "run_id": parts[0],
                "task_id": parts[1],
                "state": parts[2],
                "try_number": int(parts[3]) if parts[3].isdigit() else parts[3],
                "start_date": parts[4] or None,
                "end_date": parts[5] or None,
            })

    pods_result = _local_run(
        [
            "kubectl", "get", "pods",
            "--context", ctx, "-n", ns,
            "-l", f"dag_id={dag_id}",
            "-o", "json",
        ],
        timeout=30,
        check=False,
    )
    pods = []
    pod_logs = []
    if pods_result.returncode == 0 and pods_result.stdout.strip():
        items = json.loads(pods_result.stdout).get("items", [])
        # newest first
        items = sorted(
            items,
            key=lambda p: p.get("metadata", {}).get("creationTimestamp") or "",
            reverse=True,
        )[: max(n, 1)]
        for pod in items:
            name = pod["metadata"]["name"]
            status = pod.get("status", {})
            cstats = status.get("containerStatuses") or [{}]
            c0 = cstats[0] if cstats else {}
            pods.append({
                "pod": name,
                "phase": status.get("phase"),
                "ready": (c0.get("ready") if c0 else False),
                "restarts": (c0.get("restartCount") if c0 else 0),
                "started_at": ((c0.get("state") or {}).get("running") or {}).get("startedAt"),
                "waiting": ((c0.get("state") or {}).get("waiting") or {}).get("reason"),
                "task_id": (pod.get("metadata", {}).get("labels") or {}).get("task_id"),
                "run_id": (pod.get("metadata", {}).get("labels") or {}).get("run_id"),
            })
            log_result = _local_run(
                [
                    "kubectl", "logs",
                    "--context", ctx, "-n", ns, name,
                    f"--tail={int(tail)}",
                ],
                timeout=45,
                check=False,
            )
            text = _strip_ansi(log_result.stdout or log_result.stderr or "")
            pod_logs.append({
                "pod": name,
                "errors": _errorish_lines(text),
                "tail": "\n".join(text.splitlines()[-min(40, tail):]),
            })

    sched_result = _local_run(
        [
            "kubectl", "logs",
            "--context", ctx, "-n", ns,
            f"deploy/{config.LOCAL_AIRFLOW_SCHEDULER_DEPLOY}",
            f"--tail={max(int(tail) * 4, 400)}",
        ],
        timeout=45,
        check=False,
    )
    sched_text = _strip_ansi(sched_result.stdout or "")
    scheduler_errors = [
        line for line in sched_text.splitlines()
        if dag_id.replace("_", "-") in line or dag_id in line
    ]
    scheduler_errors = [
        line for line in scheduler_errors
        if _ERROR_LINE_RE.search(line) or "stuck in queued" in line.lower()
    ][-40:]

    task_log_files: list[dict] = []
    find_result = _local_run(
        [
            "kubectl", "exec",
            "--context", ctx, "-n", ns,
            f"deploy/{config.LOCAL_AIRFLOW_SCHEDULER_DEPLOY}", "--",
            "sh", "-c",
            f'find /airflow-logs/dag_id={dag_id} -type f 2>/dev/null | head -20',
        ],
        timeout=90,
        check=False,
    )
    for path in [p for p in find_result.stdout.splitlines() if p.strip()][:10]:
        cat_result = _local_run(
            [
                "kubectl", "exec",
                "--context", ctx, "-n", ns,
                f"deploy/{config.LOCAL_AIRFLOW_SCHEDULER_DEPLOY}", "--",
                "sh", "-c", f'tail -n {int(tail)} "{path}" 2>/dev/null',
            ],
            timeout=90,
            check=False,
        )
        content = _strip_ansi(cat_result.stdout or "")
        task_log_files.append({
            "path": path,
            "errors": _errorish_lines(content),
            "tail": "\n".join(content.splitlines()[-min(40, tail):]),
            "empty": not bool(content.strip()),
        })

    summary_bits = []
    failed_runs = [r for r in dag_runs if r["state"] == "failed"]
    running_runs = [r for r in dag_runs if r["state"] == "running"]
    failed_tis = [t for t in task_instances if t["state"] == "failed"]
    queued_tis = [t for t in task_instances if t["state"] == "queued"]
    if failed_runs:
        summary_bits.append(f"{len(failed_runs)} failed dag_run(s)")
    if running_runs:
        summary_bits.append(f"{len(running_runs)} still running")
    if failed_tis:
        summary_bits.append(
            "failed tasks: "
            + ", ".join(f"{t['task_id']}@{t['run_id']}" for t in failed_tis[:5])
        )
    if queued_tis and not failed_tis:
        summary_bits.append(
            f"{len(queued_tis)} task(s) stuck queued (scheduler may be revoking/requeueing pods)"
        )
    if scheduler_errors and "stuck in queued" in "\n".join(scheduler_errors).lower():
        summary_bits.append("scheduler reports tasks stuck in queued")

    out = {
        "dag_id": dag_id,
        "context": ctx,
        "namespace": ns,
        "summary": "; ".join(summary_bits) or "no obvious failures in recent window",
        "dag_runs": dag_runs,
        "task_instances": task_instances,
        "pods": pods,
        "pod_logs": pod_logs,
        "scheduler_errors": scheduler_errors,
        "task_log_files": task_log_files,
    }
    _progress(f"Local error details ready: {out['summary']}")
    return out
