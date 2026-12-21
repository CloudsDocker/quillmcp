"""Snowflake SQL executor adapter for data_ops MCP server.

Delegates execution to airflow-snowflake/snowflake_query via Airflow pod.
"""
from __future__ import annotations

import sys
from pathlib import Path

_sf_dir = Path(__file__).resolve().parent.parent / "airflow-snowflake"
if str(_sf_dir) not in sys.path:
    sys.path.insert(0, str(_sf_dir))

import config


def _snowflake_query():
    """Lazy import so callers that never touch Snowflake can load this module
    even when the external `snowflake_query` package isn't installed."""
    import snowflake_query  # type: ignore[import-not-found]
    return snowflake_query


def probe(conn_id: str = "snowflake_default", env: str = config.DEFAULT_ENV, namespace: str | None = None, **kwargs) -> dict:
    env_name, ns = config.resolve_env(env=env, namespace=namespace)
    res = _snowflake_query().probe(conn_id=conn_id, namespace=ns, **kwargs)
    if isinstance(res, dict):
        res["env"] = env_name
    return res


def run_sql(
    sql: str,
    conn_id: str = "snowflake_default",
    max_rows: int = 200_000,
    out_dir: str | None = None,
    stem: str | None = None,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
    **kwargs,
) -> dict:
    env_name, ns = config.resolve_env(env=env, namespace=namespace)
    res = _snowflake_query().run_sql(
        sql,
        conn_id=conn_id,
        max_rows=max_rows,
        out_dir=out_dir,
        stem=stem,
        namespace=ns,
        **kwargs,
    )
    if isinstance(res, dict):
        res["env"] = env_name
    return res


def dump_table(
    table: str,
    where: str | None = None,
    conn_id: str = "snowflake_default",
    max_rows: int = 200_000,
    out_dir: str | None = None,
    env: str = config.DEFAULT_ENV,
    namespace: str | None = None,
    **kwargs,
) -> dict:
    env_name, ns = config.resolve_env(env=env, namespace=namespace)
    res = _snowflake_query().dump_table(
        table,
        where=where,
        conn_id=conn_id,
        max_rows=max_rows,
        out_dir=out_dir,
        namespace=ns,
        **kwargs,
    )
    if isinstance(res, dict):
        res["env"] = env_name
    return res


def describe_table(table: str, env: str = config.DEFAULT_ENV, namespace: str | None = None, **kwargs) -> dict:
    env_name, ns = config.resolve_env(env=env, namespace=namespace)
    res = _snowflake_query().describe_table(table, namespace=ns, **kwargs)
    if isinstance(res, dict):
        res["env"] = env_name
    return res
