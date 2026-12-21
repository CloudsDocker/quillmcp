"""airflow-snowflake MCP server.

Lean, read-only Snowflake access by piping SQL through ``kubectl exec`` into
the Airflow scheduler pod of a configured environment. No local Snowflake
driver or credentials are required on the host — the scheduler pod's own
connection is reused. Tools: ``snowflake_query``, ``snowflake_describe``.
See ``./README.md`` for the full env-var contract.
"""

import sys

import fastmcp

import config
import snowflake_query as snowflake_query_module

mcp = fastmcp.FastMCP("airflow-snowflake")


def _progress(msg: str) -> None:
    print(f"[airflow-snowflake] {msg}", file=sys.stderr, flush=True)


@mcp.tool()
def snowflake_probe(conn_id: str = config.DEFAULT_CONN_ID) -> dict:
    """Check Snowflake reachability via your configured Airflow scheduler pod.
    Uses the Airflow connection id from env var AIRFLOW_SNOWFLAKE_CONN_ID
    (default `snowflake_default`). Returns session identity."""
    _progress(f"tool snowflake_probe(conn_id={conn_id!r})")
    return snowflake_query_module.probe(conn_id=conn_id)


@mcp.tool()
def snowflake_query(
    sql: str,
    conn_id: str = config.DEFAULT_CONN_ID,
    max_rows: int = config.DEFAULT_MAX_ROWS,
    out_dir: str | None = None,
    stem: str | None = None,
) -> dict:
    """Run a read-only Snowflake SQL statement via the Airflow scheduler pod.

    Allowed: SELECT, WITH, DESCRIBE, SHOW, EXPLAIN. Single statement only.
    Writes a local CSV + zip, returns query stats (rows, wall_ms, bytes_scanned,
    warehouse, query_id) and a small preview. Laptop does not need Snowflake VPN.
    """
    _progress(f"tool snowflake_query(conn_id={conn_id!r}, max_rows={max_rows})")
    return snowflake_query_module.run_sql(
        sql,
        conn_id=conn_id,
        max_rows=max_rows,
        out_dir=out_dir,
        stem=stem,
    )


@mcp.tool()
def snowflake_dump_table(
    table: str,
    where: str | None = None,
    conn_id: str = config.DEFAULT_CONN_ID,
    max_rows: int = config.DEFAULT_MAX_ROWS,
    out_dir: str | None = None,
) -> dict:
    """Dump a Snowflake table (e.g. DB.SCHEMA.TABLE) to local CSV+zip.

    Runs SELECT * FROM <table> [WHERE ...] LIMIT max_rows on the Airflow pod.
    Returns stats, csv_path, zip_path, and a 25-row preview.
    """
    _progress(f"tool snowflake_dump_table(table={table!r}, max_rows={max_rows})")
    return snowflake_query_module.dump_table(
        table,
        where=where,
        conn_id=conn_id,
        max_rows=max_rows,
        out_dir=out_dir,
    )


@mcp.tool()
def snowflake_describe(table: str, conn_id: str = config.DEFAULT_CONN_ID) -> dict:
    """DESCRIBE TABLE via the Airflow scheduler pod. Writes CSV+zip of column metadata."""
    _progress(f"tool snowflake_describe(table={table!r})")
    return snowflake_query_module.describe_table(table, conn_id=conn_id)


if __name__ == "__main__":
    mcp.run()
