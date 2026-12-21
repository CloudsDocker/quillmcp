# data_ops MCP Server

MCP server exposing live access to Airflow (K8s-hosted), Snowflake, and Salesforce
tooling for a data pipeline. Nothing is hardwired
to a specific tenant — all cluster contexts, namespaces, and share paths are
configured through environment variables.

## Install / register

```bash
claude mcp add data_ops --scope user -- uv run --directory <absolute-path-to-this-dir> python server.py
```

Then restart Claude Code and verify with `/mcp` or `claude mcp list`.

## Environments

The server targets any number of Airflow environments on a single Kubernetes cluster
via the `env` parameter (or `namespace` for a direct override). Configure them with
these env vars:

| Variable | Purpose | Default |
|---|---|---|
| `DATA_OPS_K8S_CONTEXT` | kubectl context for the remote Airflow cluster | *(required)* |
| `DATA_OPS_LOCAL_K8S_CONTEXT` | kubectl context for a local minikube Airflow | `minikube` |
| `DATA_OPS_AIRFLOW_NAMESPACE` | default namespace | `airflow3-dev06` |
| `DATA_OPS_UAT1_AIRFLOW_NAMESPACE` | secondary UAT namespace | `airflow3-dev03` |
| `DATA_OPS_AIRFLOW_SVC` | Airflow API service name | `airflow-api-server-cluster-ip-service` |
| `DATA_OPS_AIRFLOW_PORT` | Airflow API port | `8080` |
| `DATA_OPS_DEFAULT_ENV` | default env name | `360uat1` |
| `DATA_OPS_ENVIRONMENTS` | JSON overriding the whole env map | *(built from the above)* |

## Snowflake: two paths

| Tool | Path | When to use |
|---|---|---|
| `snowflake_probe`, `snowflake_query`, `snowflake_dump_table`, `snowflake_describe` | **Compliance** — direct from the laptop to Snowflake over VPN, standard Snowflake connector, per-user SSO | Default. Required where data-privacy policy disallows routing credentials through a shared pod. |
| `snowflake_probe_via_pod`, `snowflake_query_via_pod`, `snowflake_dump_table_via_pod`, `snowflake_describe_via_pod` | **Legacy** — `kubectl exec` into an Airflow scheduler/worker pod and run Snowflake there using Airflow's stored connection | Personal / dev-cluster use where PrivateLink makes direct connections impractical. Carries the same credential through a shared surface, so prefer the compliance path. |

Both paths share the same read-only guard (SELECT / WITH / DESCRIBE / SHOW / EXPLAIN only, single statement).

### Compliance path env vars

| Variable | Purpose | Default |
|---|---|---|
| `SNOWFLAKE_ACCOUNT` | Snowflake account identifier | *(required)* |
| `SNOWFLAKE_USER` | user login | *(required)* |
| `SNOWFLAKE_AUTHENTICATOR` | auth method | `externalbrowser` (SSO) |
| `SNOWFLAKE_WAREHOUSE` | default warehouse | — |
| `SNOWFLAKE_DATABASE` | default database | — |
| `SNOWFLAKE_SCHEMA` | default schema | — |
| `SNOWFLAKE_ROLE` | default role | — |
| `SNOWFLAKE_QUERY_TAG` | tag for Snowflake query history | `data_ops-snowflake-direct` |
| `SNOWFLAKE_OUT_DIR` | CSV/zip output dir | `~/Downloads/snowflake-direct` |

VPN must be up before calling these tools.

## Other tools

- `dag_runs`, `dag_task_instances`, `dag_task_log` — Airflow run + task introspection.
- `trigger_dag`, `rerun_last_dag`, `trigger_local_dag`, `trigger_airflow_configs_import`.
- `pod_status`, `sf_bulk_logs` — K8s pod + Salesforce bulk-job inspection.
- `sf_soql` — run SOQL against a Salesforce org.

Local cache lives under `~/.data_ops/`.

## Local trigger

```bash
./run.sh   # cd into this directory, uv run python server.py
```
