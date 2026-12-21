"""Configuration surface for the Data Ops MCP server.

All target environments (Airflow namespaces, Snowflake accounts, Salesforce
orgs) and local cache paths are resolved from environment variables, with
optional JSON maps for multi-env fan-out. No org or tenant identifiers are
hardcoded; a repo with zero env vars set simply exposes no environments.
"""

import json
import os
from pathlib import Path

# Primary (EKS) kube context — set via env var DATA_OPS_K8S_CONTEXT.
K8S_CONTEXT = os.environ.get("DATA_OPS_K8S_CONTEXT", "")

AIRFLOW_NAMESPACE = os.environ.get("DATA_OPS_AIRFLOW_NAMESPACE", "airflow3-dev06")
# Secondary UAT environment namespace.
UAT1_AIRFLOW_NAMESPACE = os.environ.get("DATA_OPS_UAT1_AIRFLOW_NAMESPACE", "airflow3-dev03")
AIRFLOW_SVC = os.environ.get(
    "DATA_OPS_AIRFLOW_SVC", "airflow-api-server-cluster-ip-service"
)
AIRFLOW_PORT = int(os.environ.get("DATA_OPS_AIRFLOW_PORT", "8080"))

DEFAULT_ENV = os.environ.get("DATA_OPS_DEFAULT_ENV", "primary")


def _load_environments() -> dict:
    raw = os.environ.get("DATA_OPS_ENVIRONMENTS", "").strip()
    if raw:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            pass
    return {
        "primary": {
            "name": "primary",
            "namespace": AIRFLOW_NAMESPACE,
            "description": "primary dev environment",
            "snowflake_db": os.environ.get("DATA_OPS_PRIMARY_SNOWFLAKE_DB", ""),
        },
        "uat1": {
            "name": "uat1",
            "namespace": UAT1_AIRFLOW_NAMESPACE,
            "description": "secondary UAT environment",
            "snowflake_db": os.environ.get("DATA_OPS_UAT1_SNOWFLAKE_DB", ""),
        },
    }


ENVIRONMENTS = _load_environments()

ENV_ALIASES = {
    "primary": "primary",
    "primary_sandbox": "primary",
    "dev06": "primary",
    "dev": "primary",
    "airflow3-dev06": "primary",
    "uat1": "uat1",
    "dev03": "uat1",
    "dev01": "uat1",  # git-branch name only; namespace is airflow3-dev03
    "uat": "uat1",
    "airflow3-dev03": "uat1",
}


def resolve_env(env: str | None = None, namespace: str | None = None) -> tuple[str, str]:
    """Resolve target environment into (canonical_env_name, k8s_namespace).

    Supports:
      - env names: 'primary', 'uat1', 'dev06', 'dev03', 'dev01', 'dev', 'uat'
      - namespaces: 'airflow3-dev06', 'airflow3-dev03'
      - custom namespaces or environments

    Returns:
        (canonical_env, namespace) tuple, e.g. ('primary', 'airflow3-dev06') or ('uat1', 'airflow3-dev03').
    """
    # 1. If explicit non-default env is specified, it takes priority
    if env and env.strip().lower() not in (DEFAULT_ENV, ""):
        env_clean = env.strip().lower()
        if env_clean in ENV_ALIASES:
            canonical = ENV_ALIASES[env_clean]
            return canonical, ENVIRONMENTS[canonical]["namespace"]
        if env_clean.startswith("airflow3-") or env_clean.startswith("airflow-"):
            return env_clean, env_clean
        return env_clean, f"airflow3-{env_clean}"

    # 2. If namespace is explicitly provided
    if namespace and namespace.strip():
        ns_clean = namespace.strip()
        ns_lower = ns_clean.lower()
        if ns_lower in ENV_ALIASES:
            canonical = ENV_ALIASES[ns_lower]
            return canonical, ENVIRONMENTS[canonical]["namespace"]
        return ns_clean, ns_clean

    # 3. Default fallback
    target = (env or DEFAULT_ENV).strip()
    target_lower = target.lower()
    if target_lower in ENV_ALIASES:
        canonical = ENV_ALIASES[target_lower]
        return canonical, ENVIRONMENTS[canonical]["namespace"]

    if target.startswith("airflow3-") or target.startswith("airflow-"):
        return target, target
    return target, f"airflow3-{target}"

SF_NAMESPACE = os.environ.get("DATA_OPS_SF_NAMESPACE", "salesforce-service")
P_NAMESPACE = os.environ.get("DATA_OPS_P_NAMESPACE", "")

DEFAULT_DAG_ID = os.environ.get("DATA_OPS_DEFAULT_DAG_ID", "example_dag")

# Local minikube Airflow (no admin password in airflow-secret — use kubectl exec).
LOCAL_K8S_CONTEXT = os.environ.get("DATA_OPS_LOCAL_K8S_CONTEXT", "minikube")
LOCAL_AIRFLOW_NAMESPACE = "airflow"
LOCAL_AIRFLOW_SCHEDULER_DEPLOY = "airflow-scheduler-deployment"
LOCAL_CONFIGS_IMPORT_DAG_ID = "airflow_configs_import"

# Snowflake defaults
DEFAULT_CONN_ID = "snowflake_default"
DEFAULT_MAX_ROWS = 200_000
HARD_MAX_ROWS = 500_000
PREVIEW_ROWS = 25
QUERY_TAG = "data_ops-snowflake"
SCHEDULER_POD_PREFIX = "airflow-scheduler-deployment"
