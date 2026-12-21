# airflow-snowflake MCP

Query Snowflake **through your Airflow scheduler pod** so the laptop does not
need PrivateLink / VPN. Uses an Airflow connection (default `snowflake_default`).
Writes a local CSV and a zip for easy transmit, and returns query statistics.

---

## Why this exists

Many Snowflake accounts are reachable only via PrivateLink
(`*.privatelink.snowflakecomputing.com`). Airflow already has credentials and a
network path. Airflow 3's task-SDK `SnowflakeHook.get_connection` does **not**
work from the scheduler process; this server uses
`Connection.get_connection_from_secrets` + `snowflake.connector` instead.

Set `AIRFLOW_SNOWFLAKE_K8S_CONTEXT` and `AIRFLOW_SNOWFLAKE_NAMESPACE` to point
at your cluster; the server does not auto-discover.

---

## Configuration

| Env var | Purpose | Default |
|---|---|---|
| `AIRFLOW_SNOWFLAKE_K8S_CONTEXT` | kubectl context for the Airflow cluster | *(required)* |
| `AIRFLOW_SNOWFLAKE_NAMESPACE` | Airflow namespace | `airflow` |
| `AIRFLOW_SNOWFLAKE_SCHEDULER_POD_PREFIX` | scheduler pod-name prefix | `airflow-scheduler-deployment` |
| `AIRFLOW_SNOWFLAKE_CONN_ID` | default Airflow Snowflake connection id | `snowflake_default` |
| `AIRFLOW_SNOWFLAKE_DEFAULT_MAX_ROWS` | per-query client fetch cap | `200000` |
| `AIRFLOW_SNOWFLAKE_HARD_MAX_ROWS` | hard cap | `500000` |
| `AIRFLOW_SNOWFLAKE_PREVIEW_ROWS` | rows returned inline in the result | `25` |
| `AIRFLOW_SNOWFLAKE_OUT_DIR` | output directory for CSV/zip | `~/Downloads/airflow-snowflake` |
| `AIRFLOW_SNOWFLAKE_QUERY_TAG` | Snowflake query tag | `airflow-snowflake-mcp` |

---

## Tools

| Tool | Use |
|------|-----|
| `snowflake_probe` | Session identity (account/db/role/warehouse) |
| `snowflake_query` | Read-only SQL (`SELECT` / `WITH` / `DESCRIBE` / `SHOW` / `EXPLAIN`) |
| `snowflake_dump_table` | `SELECT * FROM <table> [WHERE …] LIMIT n` → CSV + zip |
| `snowflake_describe` | `DESCRIBE TABLE` → CSV + zip |

Each result includes `stats` (`rows_written`, `wall_ms`, `bytes_scanned`,
`execution_time_ms`, `warehouse`, `query_id`, `truncated`) plus `csv_path` /
`zip_path` and a preview (`AIRFLOW_SNOWFLAKE_PREVIEW_ROWS` rows).

Read-only: DML/DDL is rejected. Single statement only. Query tagged via
`AIRFLOW_SNOWFLAKE_QUERY_TAG`.

---

## Registration

Add to `~/.cursor/mcp.json` or `~/.claude.json`:

```json
"airflow-snowflake": {
  "command": "uv",
  "args": [
    "run",
    "--directory",
    "<absolute-path-to-this-dir>",
    "python",
    "server.py"
  ]
}
```

Local smoke:

```bash
cd <absolute-path-to-this-dir>
uv run python -c "import snowflake_query; print(snowflake_query.probe()['stats'])"
```
