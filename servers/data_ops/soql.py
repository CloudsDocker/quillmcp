"""Salesforce SOQL query executor for data_ops MCP server.

Executes arbitrary SOQL queries safely:
- 'salesforce': runs on the configured s-salesforce pod (set via DATA_OPS_SF_NAMESPACE) using SalesforceJWTClient.
- 'airflow': runs on an active Airflow worker or api-server pod (config.AIRFLOW_NAMESPACE),
  using simple_salesforce via Airflow Connection. Strictly avoids scheduler deployment.
"""
from __future__ import annotations

from datetime import datetime
import os
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import config


def _progress(msg: str) -> None:
    print(f"[data_ops:soql] {msg}", file=sys.stderr, flush=True)


def _record_soql_query(query: str, org: str, target: str, success: bool) -> None:
    """Persist SOQL queries automatically in JSONL format for reuse in TUI fuzzy search."""
    try:
        store_dir = Path.home() / ".data_ops"
        store_dir.mkdir(parents=True, exist_ok=True)
        store_path = store_dir / "saved_soql_queries.jsonl"
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry = {
            "query": query.strip(),
            "timestamp": now_str,
            "org": org,
            "target": target,
            "success": success,
        }
        with store_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        _progress(f"Failed to record SOQL query: {e}")


def _run(cmd: list[str], input_data: str | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    _progress("kubectl: " + " ".join(cmd[:6]) + (" …" if len(cmd) > 6 else ""))
    return subprocess.run(
        cmd,
        input=input_data,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )


def _clean_record(rec: Any) -> Any:
    if isinstance(rec, list):
        return [_clean_record(x) for x in rec]
    if isinstance(rec, dict):
        out = {}
        for k, v in rec.items():
            if k == "attributes":
                continue
            out[k] = _clean_record(v)
        return out
    return rec


def _find_active_airflow_worker(namespace: str | None = None) -> str | None:
    """Find any currently running worker pod in the Airflow namespace."""
    ns = namespace or config.AIRFLOW_NAMESPACE
    try:
        res = subprocess.run(
            [
                "kubectl", "get", "pods",
                "--context", config.K8S_CONTEXT,
                "-n", ns,
                "-l", "app=airflow,component=worker",
                "--field-selector", "status.phase=Running",
                "-o", "jsonpath={.items[0].metadata.name}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        pod = res.stdout.strip()
        return pod if pod else None
    except Exception:
        return None


def _run_soql_salesforce(query: str, org: str) -> dict:
    """Execute SOQL via s-salesforce pod using SalesforceJWTClient."""
    target_deploy = os.environ.get("DATA_OPS_SF_DEPLOY", "deploy/salesforce-service")
    remote_script = """
import sys, json, asyncio, re
from _logging import correlation_id_var
correlation_id_var.set("data_ops-soql")
from app.clients.jwt_client import SalesforceJWTClient
from app.core.config import settings

def parse_sf_error(err):
    details = getattr(err, "details", "") or ""
    msg = str(err)
    error_code = getattr(err, "error_code", None)
    # Check if details has embedded JSON list of errors
    m = re.search(r'(\\[.*?\\])', details, re.DOTALL)
    if m:
        try:
            parsed = json.loads(m.group(1))
            if isinstance(parsed, list) and len(parsed) > 0 and isinstance(parsed[0], dict):
                first = parsed[0]
                return first.get("message", msg), first.get("errorCode", error_code)
        except Exception:
            pass
    return details or msg, error_code

async def main():
    query = sys.argv[1]
    org = sys.argv[2] if len(sys.argv) > 2 else "sandbox"
    cfg = settings.salesforce.get(org)
    if not cfg:
        print("OUTPUT_JSON:" + json.dumps({
            "success": False,
            "error": f"Unknown org '{org}'. Configured orgs: {list(settings.salesforce.keys())}",
            "errorCode": "INVALID_ORG"
        }))
        return

    client = SalesforceJWTClient(cfg)
    try:
        res = await client.query(query)
        records = res.get("records", [])
        total_size = res.get("totalSize", len(records))
        print("OUTPUT_JSON:" + json.dumps({
            "success": True,
            "totalSize": total_size,
            "records": records,
        }, default=str))
    except Exception as e:
        err_msg, err_code = parse_sf_error(e)
        print("OUTPUT_JSON:" + json.dumps({
            "success": False,
            "error": err_msg,
            "errorCode": err_code,
        }))

asyncio.run(main())
"""
    cmd = [
        "kubectl", "--context", config.K8S_CONTEXT,
        "exec", "-i",
        "-n", config.SF_NAMESPACE,
        target_deploy,
        "--", "sh", "-c",
        "cd /code && PYTHONPATH=/code uv run python - \"$1\" \"$2\"",
        "--", query, org,
    ]

    proc = _run(cmd, input_data=remote_script, timeout=180)
    stdout = proc.stdout
    for line in stdout.splitlines():
        if line.startswith("OUTPUT_JSON:"):
            return json.loads(line[len("OUTPUT_JSON:"):])
    raise RuntimeError(f"Unexpected output from s-salesforce pod: {stdout[:500]}")


def _run_soql_airflow(query: str, conn_id: str = "salesforce_university_ec_bulk_api_conn_id", namespace: str | None = None) -> dict:
    """Execute SOQL via Airflow worker (or api-server if no worker active). Avoids scheduler."""
    worker_pod = _find_active_airflow_worker(namespace)
    if worker_pod:
        target_ref = worker_pod
        _progress(f"Using active Airflow worker pod: {worker_pod}")
    else:
        target_ref = "deploy/airflow-api-server-deployment"
        _progress(f"No active worker found; using Airflow api-server pod ({target_ref})")

    remote_script = """
import sys, json
from airflow.models import Connection
from airflow.utils.session import create_session
from simple_salesforce import Salesforce

query = sys.argv[1]
conn_id = sys.argv[2] if len(sys.argv) > 2 else "salesforce_university_ec_bulk_api_conn_id"

try:
    with create_session() as s:
        c = s.query(Connection).filter(Connection.conn_id == conn_id).one_or_none()
    if not c:
        print("OUTPUT_JSON:" + json.dumps({
            "success": False,
            "error": f"Airflow connection '{conn_id}' not found.",
            "errorCode": "CONN_NOT_FOUND"
        }))
        sys.exit(0)

    e = c.extra_dejson
    sf = Salesforce(
        username=c.login,
        consumer_key=e.get("consumer_key"),
        privatekey_file=e.get("private_key_file_path"),
        domain=e.get("domain") or "login",
    )
    r = sf.query(query)
    records = r.get("records", [])
    total_size = r.get("totalSize", len(records))
    print("OUTPUT_JSON:" + json.dumps({
        "success": True,
        "totalSize": total_size,
        "records": records,
    }, default=str))
except Exception as exc:
    msg = str(exc)
    err_code = "AIRFLOW_SF_ERROR"
    # simple_salesforce error contents
    content = getattr(exc, "content", None)
    if isinstance(content, list) and len(content) > 0 and isinstance(content[0], dict):
        msg = content[0].get("message", msg)
        err_code = content[0].get("errorCode", err_code)
    print("OUTPUT_JSON:" + json.dumps({
        "success": False,
        "error": msg,
        "errorCode": err_code,
    }))
"""
    cmd = [
        "kubectl", "--context", config.K8S_CONTEXT,
        "exec", "-i",
        "-n", namespace or config.AIRFLOW_NAMESPACE,
        target_ref,
        "--", "python3", "-",
        query, conn_id,
    ]

    proc = _run(cmd, input_data=remote_script, timeout=180)
    stdout = proc.stdout
    for line in stdout.splitlines():
        if line.startswith("OUTPUT_JSON:"):
            return json.loads(line[len("OUTPUT_JSON:"):])
    raise RuntimeError(f"Unexpected output from Airflow pod: {stdout[:500]}")


def run_sf_soql(
    query: str,
    org: str = "sandbox",
    target: str = "salesforce",
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Run a SOQL query against Salesforce.

    Args:
        query: SOQL query string.
        org: Salesforce org (default "sandbox", options: "sandbox", "s360sit", "s360sttest", "p360dev", "medev").
        target: "salesforce" (default, runs on s-salesforce pod) or "airflow" (runs on Airflow worker/api-server, avoids scheduler).
        env: Target environment ('primary' / 'dev06', 'uat1' / 'dev01'. Default: 'primary').
        namespace: Airflow namespace for the "airflow" target (default config.AIRFLOW_NAMESPACE = dev06; use dev01 for UAT).
    """
    env_name, ns = config.resolve_env(env=env, namespace=namespace)
    clean_query = query.strip().rstrip(";")
    _progress(f"Running SOQL query ({target=}, {org=}, {env_name=}, namespace={ns}): {clean_query[:80]}…")

    target_norm = (target or "salesforce").lower().strip()
    if target_norm not in ("salesforce", "airflow"):
        raise ValueError(f"Invalid target '{target}'. Allowed: 'salesforce', 'airflow'")

    if target_norm == "salesforce":
        raw = _run_soql_salesforce(clean_query, org)
        pod_used = f"{config.SF_NAMESPACE}/s-salesforce"
    else:
        raw = _run_soql_airflow(clean_query, namespace=ns)
        worker = _find_active_airflow_worker(ns)
        pod_used = f"{ns}/" + (worker if worker else "api-server")

    success = raw.get("success", False)
    raw_records = raw.get("records") or []
    cleaned_records = [_clean_record(r) for r in raw_records]

    # Extract field column names
    fields: list[str] = []
    if cleaned_records:
        for k in cleaned_records[0].keys():
            if k not in fields:
                fields.append(k)

    _record_soql_query(clean_query, org=org, target=target_norm, success=success)

    return {
        "success": success,
        "query": clean_query,
        "org": org,
        "target": target_norm,
        "env": env_name,
        "namespace": ns,
        "pod": pod_used,
        "total_size": raw.get("totalSize", len(cleaned_records)),
        "records": cleaned_records,
        "fields": fields,
        "error": raw.get("error") if not success else None,
        "error_code": raw.get("errorCode") if not success else None,
    }
