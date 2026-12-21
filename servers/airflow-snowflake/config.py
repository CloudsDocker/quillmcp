"""Defaults for querying Snowflake through the Airflow scheduler pod.

Override every value below via env vars at deploy time — nothing is
hardcoded to a specific cluster.
"""
import os

K8S_CONTEXT = os.environ.get("AIRFLOW_SNOWFLAKE_K8S_CONTEXT", "")
AIRFLOW_NAMESPACE = os.environ.get("AIRFLOW_SNOWFLAKE_NAMESPACE", "airflow")
SCHEDULER_POD_PREFIX = os.environ.get(
    "AIRFLOW_SNOWFLAKE_SCHEDULER_POD_PREFIX", "airflow-scheduler-deployment"
)

DEFAULT_CONN_ID = os.environ.get("AIRFLOW_SNOWFLAKE_CONN_ID", "snowflake_default")

# Client-side fetch cap. dump_table also injects LIMIT into SQL.
DEFAULT_MAX_ROWS = int(os.environ.get("AIRFLOW_SNOWFLAKE_DEFAULT_MAX_ROWS", "200000"))
HARD_MAX_ROWS = int(os.environ.get("AIRFLOW_SNOWFLAKE_HARD_MAX_ROWS", "500000"))
PREVIEW_ROWS = int(os.environ.get("AIRFLOW_SNOWFLAKE_PREVIEW_ROWS", "25"))

QUERY_TAG = os.environ.get("AIRFLOW_SNOWFLAKE_QUERY_TAG", "airflow-snowflake-mcp")
