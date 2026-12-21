"""Data Ops MCP server.

Unified read/debug surface over the three systems a data pipeline usually
spans: **Airflow** (DAG runs, task instances, task logs, Kubernetes pod
health), **Snowflake** (ad-hoc queries, schema probing, table dumps), and
**Salesforce** (SOQL, Bulk API job logs).

Every environment — dev, sit, stg, prd — is discovered from env vars; no
org-specific names, pod labels, or namespaces are hardcoded. See
:mod:`config` for the full env-var contract. Additional docs live in
``README.md`` next to this file.
"""

import sys

import fastmcp

import airflow
import config
import k8s
import snowflake_pod                 # legacy: pod bridge (kubectl exec)
import snowflake_direct          # compliance: direct over VPN
import soql

mcp = fastmcp.FastMCP("data_ops")


def _progress(msg: str) -> None:
    print(f"[data_ops] {msg}", file=sys.stderr, flush=True)


@mcp.tool()
def environments() -> dict:
    """List available environments (e.g. 'primary' on dev06, 'uat1' on airflow3-dev03) and their aliases."""
    return {
        "default_env": config.DEFAULT_ENV,
        "environments": config.ENVIRONMENTS,
        "aliases": config.ENV_ALIASES,
    }


@mcp.tool()
def dag_runs(
    dag_id: str = config.DEFAULT_DAG_ID,
    n: int = 5,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> list[dict]:
    """Last N runs of a DAG — state, duration, conf, triggered_by.

    env: Target environment ('primary' / 'dev06' for DEV; 'uat1' / 'dev01' for UAT. Default: 'primary').
    namespace: Optional direct Airflow k8s namespace override (e.g. 'airflow3-dev06', 'airflow3-dev03').
    """
    _progress(f"tool dag_runs(dag_id={dag_id!r}, n={n}, env={env!r}, namespace={namespace!r})")
    return airflow.get_dag_runs(dag_id, n, env=env, namespace=namespace)


@mcp.tool()
def dag_task_instances(
    dag_run_id: str,
    dag_id: str = config.DEFAULT_DAG_ID,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> list[dict]:
    """Task-by-task status breakdown for a specific DAG run.

    env: Target environment ('primary' / 'dev06' for DEV; 'uat1' / 'dev01' for UAT. Default: 'primary').
    namespace: Optional direct Airflow k8s namespace override (e.g. 'airflow3-dev06', 'airflow3-dev03').
    """
    _progress(f"tool dag_task_instances(dag_run_id={dag_run_id!r}, dag_id={dag_id!r}, env={env!r}, namespace={namespace!r})")
    return airflow.get_task_instances(dag_run_id, dag_id, env=env, namespace=namespace)


@mcp.tool()
def dag_task_log(
    task_id: str,
    dag_run_id: str = "latest",
    dag_id: str = config.DEFAULT_DAG_ID,
    attempt: int = 1,
    grep: str | None = None,
    tail: int = 100,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Fetch log for a specific task attempt from the Airflow scheduler PVC on $K8S_CONTEXT.

    Automatically parses Salesforce Bulk v2 metrics (Job ID, Object, records count) and extracts errors/grep matches.

    env: Target environment ('primary' / 'dev06' for DEV; 'uat1' / 'dev01' for UAT. Default: 'primary').
    namespace: Optional direct Airflow k8s namespace override (e.g. 'airflow3-dev06', 'airflow3-dev03').
    """
    _progress(f"tool dag_task_log(dag_id={dag_id!r}, dag_run_id={dag_run_id!r}, task_id={task_id!r}, attempt={attempt}, env={env!r}, namespace={namespace!r})")
    return airflow.get_task_log(dag_id, dag_run_id, task_id, attempt, grep, tail, env=env, namespace=namespace)


@mcp.tool()
def sf_bulk_logs(n: int = 30, correlation_id: str | None = None, keyword: str | None = None) -> list[dict]:
    """Last N parsed s-salesforce bulk job entries. Filter by correlation_id or keyword if given."""
    _progress(f"tool sf_bulk_logs(n={n}, correlation_id={correlation_id!r}, keyword={keyword!r})")
    return k8s.get_sf_bulk_logs(n, correlation_id, keyword)


@mcp.tool()
def pod_status(env: str = config.DEFAULT_ENV, namespace: str | None = None) -> list[dict]:
    """Pod health for the Salesforce and domain services plus Airflow.

    env: Target environment ('primary' / 'dev06', 'uat1' / 'dev01', or 'all' to check both. Default: 'primary').
    namespace: Optional direct Airflow namespace override.
    """
    _progress(f"tool pod_status(env={env!r}, namespace={namespace!r})")
    return k8s.get_pod_status(env=env, namespace=namespace)


@mcp.tool()
def trigger_dag(
    dag_id: str,
    conf: dict,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Trigger a DAG run. Pass entdate_from/entdate_to in conf to bypass circuit breaker.

    env: Target environment ('primary' / 'dev06' for DEV; 'uat1' / 'dev01' for UAT. Default: 'primary').
    namespace: Optional direct Airflow k8s namespace override (e.g. 'airflow3-dev06', 'airflow3-dev03').
    """
    _progress(f"tool trigger_dag(dag_id={dag_id!r}, conf={conf!r}, env={env!r}, namespace={namespace!r})")
    return airflow.trigger_dag(dag_id, conf, env=env, namespace=namespace)


@mcp.tool()
def rerun_last_dag(
    dag_id: str = config.DEFAULT_DAG_ID,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Rerun the DAG using the same conf as its most recent run (no new conf needed).

    env: Target environment ('primary' / 'dev06' for DEV; 'uat1' / 'dev01' for UAT. Default: 'primary').
    namespace: Optional direct Airflow k8s namespace override (e.g. 'airflow3-dev06', 'airflow3-dev03').
    """
    _progress(f"tool rerun_last_dag(dag_id={dag_id!r}, env={env!r}, namespace={namespace!r})")
    return airflow.rerun_last_dag(dag_id, env=env, namespace=namespace)


@mcp.tool()
def trigger_airflow_configs_import(conf: dict | None = None) -> dict:
    """Trigger DAG airflow_configs_import on local minikube Airflow (context $LOCAL_K8S_CONTEXT, ns airflow).
    Submits a Kubernetes trigger Job — not the EKS REST path. Optional conf dict."""
    _progress(f"tool trigger_airflow_configs_import(conf={conf!r})")
    return airflow.trigger_airflow_configs_import(conf)


@mcp.tool()
def trigger_local_dag(dag_id: str, conf: dict | None = None) -> dict:
    """Trigger any DAG on local minikube Airflow via a Kubernetes Job."""
    _progress(f"tool trigger_local_dag(dag_id={dag_id!r}, conf={conf!r})")
    return airflow.trigger_local_dag(dag_id, conf)


@mcp.tool()
def local_dag_error_logs(
    dag_id: str = config.LOCAL_CONFIGS_IMPORT_DAG_ID,
    n: int = 5,
    tail: int = 120,
) -> dict:
    """Error/status details for a local minikube DAG (default airflow_configs_import).
    Returns recent dag_runs, task_instances, worker pod logs, scheduler errors, and task log files."""
    _progress(f"tool local_dag_error_logs(dag_id={dag_id!r}, n={n}, tail={tail})")
    return airflow.local_dag_error_logs(dag_id, n, tail)


@mcp.tool()
def open_airflow_ui_locally(
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
    local_port: int | None = None,
) -> dict:
    """
    To use kubectl port forward so that Airflow GUI can be opened via forward local port number.

    env: Target environment ('primary' / 'dev06' for DEV; 'uat1' / 'dev01' for UAT. Default: 'primary').
    namespace: Optional direct Airflow namespace override.
    """
    env_name, ns = config.resolve_env(env=env, namespace=namespace)
    # get the admin password first
    admin_pwd = airflow._get_airflow_admin_password(env=env_name, namespace=ns)
    print(f" the login is admin/{admin_pwd}")
    url = airflow.open_ui_port_forward(namespace=ns, local_port=local_port, env=env_name)
    return {
        "status": "ok",
        "url": url,
        "admin_user": "admin",
        "admin_password": admin_pwd,
        "env": env_name,
        "namespace": ns,
    }


@mcp.tool()
def close_airflow_ui_locally():
    """Stop the kubectl port-forward started by open_airflow_ui_locally."""
    airflow.close_ui_port_forward()


@mcp.tool()
def sf_soql(
    query: str,
    org: str = "sandbox",
    target: str = "salesforce",
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Run a SOQL query against Salesforce via s-salesforce pod or Airflow worker (avoiding scheduler).

    Args:
        query: The SOQL query string (e.g. "SELECT QualifiedApiName, DataType, Length FROM FieldDefinition WHERE EntityDefinition.QualifiedApiName = 'Account' AND QualifiedApiName = 'SourceSystemIdentifier'").
        org: Salesforce org (default 'sandbox'; options: 'sandbox', 's360sit', 's360sttest', 'p360dev', 'medev').
        target: 'salesforce' (default, runs on s-salesforce pod) or 'airflow' (runs on Airflow worker or api-server, strictly avoids scheduler).
        env: Target environment ('primary' / 'dev06' for DEV; 'uat1' / 'dev01' for UAT. Default: 'primary').
        namespace: Airflow namespace for the 'airflow' target (default dev06; dev01 for UAT).

    Returns:
        dict with success, query, org, target, env, namespace, pod, total_size, records, fields, and error details if failed.
    """
    _progress(f"tool sf_soql(query={query[:50]!r}…, org={org!r}, target={target!r}, env={env!r}, namespace={namespace!r})")
    return soql.run_sf_soql(query=query, org=org, target=target, env=env, namespace=namespace)


@mcp.tool()
def snowflake_probe(
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Default path: Snowflake via the Airflow scheduler / worker pod (kubectl exec).

    Delegates to snowflake_query inside an Airflow pod. Returns session identity.
    For the direct-from-laptop VPN path, use snowflake_probe_via_direct.
    """
    _progress(f"tool snowflake_probe(env={env!r})")
    return snowflake_pod.probe(env=env, namespace=namespace)


@mcp.tool()
def snowflake_query(
    sql: str,
    max_rows: int = 200_000,
    out_dir: str | None = None,
    stem: str | None = None,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Default path: run read-only Snowflake SQL via the Airflow scheduler / worker pod.

    Allowed: SELECT, WITH, DESCRIBE, SHOW, EXPLAIN. Single statement only.
    Writes a local CSV + zip and returns stats plus a preview. For the
    direct-from-laptop VPN path, use snowflake_query_via_direct.
    """
    _progress(f"tool snowflake_query(max_rows={max_rows}, env={env!r})")
    return snowflake_pod.run_sql(
        sql, max_rows=max_rows, out_dir=out_dir, stem=stem, env=env, namespace=namespace,
    )


@mcp.tool()
def snowflake_probe_via_direct(
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Direct path: prove connectivity to Snowflake directly from the laptop over VPN.

    Uses the standard Snowflake connector with externalbrowser SSO (override via
    SNOWFLAKE_AUTHENTICATOR). Reads SNOWFLAKE_ACCOUNT / SNOWFLAKE_USER
    (required) and SNOWFLAKE_WAREHOUSE / _DATABASE / _SCHEMA / _ROLE (optional)
    from env. Returns session identity.
    """
    _progress(f"tool snowflake_probe_via_direct(env={env!r}, namespace={namespace!r})")
    return snowflake_direct.probe(env=env, namespace=namespace)


@mcp.tool()
def snowflake_query_via_direct(
    sql: str,
    max_rows: int = 200_000,
    out_dir: str | None = None,
    stem: str | None = None,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Direct path: run read-only Snowflake SQL directly from the laptop over VPN.

    No pod / kubectl bridge; uses the standard Snowflake connector with
    externalbrowser SSO. Same safety contract (read-only, single statement).
    """
    _progress(f"tool snowflake_query_via_direct(max_rows={max_rows}, env={env!r}, namespace={namespace!r})")
    return snowflake_direct.run_sql(sql, max_rows=max_rows, out_dir=out_dir, stem=stem, env=env, namespace=namespace)


@mcp.tool()
def snowflake_dump_table(
    table: str,
    where: str | None = None,
    max_rows: int = 200_000,
    out_dir: str | None = None,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Default path: dump a Snowflake table (DB.SCHEMA.TABLE) to local CSV+zip via Airflow pod.

    Runs SELECT * FROM <table> [WHERE ...] LIMIT max_rows. Returns stats, csv_path, zip_path, preview.
    For the direct-from-laptop VPN path, use snowflake_dump_table_via_direct.
    """
    _progress(f"tool snowflake_dump_table(table={table!r}, max_rows={max_rows}, env={env!r})")
    return snowflake_pod.dump_table(
        table, where=where, max_rows=max_rows, out_dir=out_dir, env=env, namespace=namespace,
    )


@mcp.tool()
def snowflake_describe(
    table: str,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Default path: DESCRIBE TABLE via Airflow pod. Use snowflake_describe_via_direct for VPN direct."""
    _progress(f"tool snowflake_describe(table={table!r}, env={env!r})")
    return snowflake_pod.describe_table(table, env=env, namespace=namespace)


@mcp.tool()
def snowflake_dump_table_via_direct(
    table: str,
    where: str | None = None,
    max_rows: int = 200_000,
    out_dir: str | None = None,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Direct path: dump via VPN directly from the laptop. Prefer snowflake_dump_table."""
    _progress(f"tool snowflake_dump_table_via_direct(table={table!r}, max_rows={max_rows}, env={env!r}, namespace={namespace!r})")
    return snowflake_direct.dump_table(table, where=where, max_rows=max_rows, out_dir=out_dir, env=env, namespace=namespace)


@mcp.tool()
def snowflake_describe_via_direct(
    table: str,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
) -> dict:
    """Direct path: DESCRIBE TABLE directly from the laptop over VPN."""
    _progress(f"tool snowflake_describe_via_direct(table={table!r}, env={env!r}, namespace={namespace!r})")
    return snowflake_direct.describe_table(table, env=env, namespace=namespace)


if __name__ == "__main__":
    mcp.run()
