"""Direct Snowflake adapter — no pod / kubectl bridge.

Compliance path: connect from the user's own machine over VPN using the
standard Snowflake Python connector. Credentials come from env vars; the
default authenticator is `externalbrowser`, so each session uses SSO + MFA
and nothing long-lived lives on disk.

Required env vars:
    SNOWFLAKE_ACCOUNT               e.g. "abc12345.ap-southeast-2"
    SNOWFLAKE_USER                  the user's login

Optional:
    SNOWFLAKE_AUTHENTICATOR         default "externalbrowser"
    SNOWFLAKE_WAREHOUSE
    SNOWFLAKE_DATABASE
    SNOWFLAKE_SCHEMA
    SNOWFLAKE_ROLE
    SNOWFLAKE_QUERY_TAG             default "data_ops-snowflake-direct"
    SNOWFLAKE_OUT_DIR               default "~/Downloads/snowflake-direct"

Same safety contract as the pod bridge:
  - Read-only (SELECT / WITH / DESCRIBE / SHOW / EXPLAIN only)
  - Single statement
"""
from __future__ import annotations

import csv
import os
import re
import zipfile
from datetime import date, datetime, timezone
from datetime import time as dtime
from decimal import Decimal
from pathlib import Path
from typing import Any

import snowflake.connector

import config

_FORBIDDEN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|COPY|PUT|GET|CREATE|DROP|ALTER|GRANT|REVOKE|"
    r"TRUNCATE|CALL|UNDROP|REMOVE|BEGIN|COMMIT|ROLLBACK)\b",
    re.IGNORECASE,
)
_ALLOWED_START = re.compile(
    r"^\s*(WITH|SELECT|DESCRIBE|DESC|SHOW|EXPLAIN)\b",
    re.IGNORECASE,
)
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,2}$")


class DirectAuthError(RuntimeError):
    pass


_ENV_HINTS: dict[str, str] = {
    "SNOWFLAKE_ACCOUNT": 'e.g. "abc12345.ap-southeast-2" (find it in Snowflake → Admin → Accounts)',
    "SNOWFLAKE_USER": "your Snowflake login email or username",
}


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        hint = _ENV_HINTS.get(name, "")
        raise DirectAuthError(
            f"{name} is not set. "
            f"Fix: add `{name}=<value>` to your `.env` file or run `export {name}=<value>`. "
            f"{hint}"
        )
    return value


def _load_private_key(path: str) -> bytes:
    from cryptography.hazmat.primitives import serialization
    p = Path(path).expanduser()
    if not p.exists():
        raise DirectAuthError(f"Private key file not found: {p}")
    private_key = serialization.load_pem_private_key(p.read_bytes(), password=None)
    return private_key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _connect():
    account = _require_env("SNOWFLAKE_ACCOUNT")
    user = _require_env("SNOWFLAKE_USER")
    authenticator = os.environ.get("SNOWFLAKE_AUTHENTICATOR", "externalbrowser").strip()
    kwargs: dict[str, Any] = {
        "account": account,
        "user": user,
        "client_session_keep_alive": False,
    }
    pk_path = os.environ.get("SNOWFLAKE_PRIVATE_KEY_PATH", "").strip()
    if authenticator == "snowflake_jwt" and pk_path:
        kwargs["private_key"] = _load_private_key(pk_path)
    else:
        kwargs["authenticator"] = authenticator
    for optional in ("WAREHOUSE", "DATABASE", "SCHEMA", "ROLE"):
        val = os.environ.get(f"SNOWFLAKE_{optional}", "").strip()
        if val:
            kwargs[optional.lower()] = val
    return snowflake.connector.connect(**kwargs)


def _cell(v: Any) -> Any:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.isoformat(sep=" ", timespec="seconds")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, dtime):
        return v.isoformat()
    if isinstance(v, Decimal):
        return format(v, "f")
    return v


def _out_dir(out_dir: str | None) -> Path:
    base = out_dir or os.environ.get("SNOWFLAKE_OUT_DIR") or str(
        Path.home() / "Downloads" / "snowflake-direct"
    )
    p = Path(base).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p


def _assert_read_only(sql: str) -> None:
    if not _ALLOWED_START.match(sql):
        raise ValueError(
            "Only read-only SQL is accepted (SELECT / WITH / DESCRIBE / SHOW / EXPLAIN)."
        )
    if _FORBIDDEN.search(sql):
        raise ValueError("SQL contains a forbidden write/DDL keyword.")
    if ";" in sql.rstrip(" ;\n\t"):
        raise ValueError("Only a single statement is accepted.")


def _query_tag() -> str:
    return os.environ.get("SNOWFLAKE_QUERY_TAG", "data_ops-snowflake-direct")


def _execute(cur, sql: str, max_rows: int, stem: str, out_dir: str | None) -> dict:
    t0 = datetime.now(timezone.utc)
    cur.execute(f"ALTER SESSION SET QUERY_TAG = %s", (_query_tag(),))
    cur.execute(sql)
    headers = [c[0] for c in cur.description or []]
    rows: list[list[Any]] = []
    preview_cap = config.PREVIEW_ROWS if hasattr(config, "PREVIEW_ROWS") else 25
    while True:
        batch = cur.fetchmany(10_000)
        if not batch:
            break
        for row in batch:
            rows.append([_cell(v) for v in row])
            if len(rows) >= max_rows:
                break
        if len(rows) >= max_rows:
            break

    out = _out_dir(out_dir)
    csv_path = out / f"{stem}.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if headers:
            w.writerow(headers)
        w.writerows(rows)
    zip_path = out / f"{stem}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(csv_path, arcname=csv_path.name)

    t1 = datetime.now(timezone.utc)
    return {
        "headers": headers,
        "preview": rows[:preview_cap],
        "csv_path": str(csv_path),
        "zip_path": str(zip_path),
        "stats": {
            "rows_written": len(rows),
            "wall_ms": int((t1 - t0).total_seconds() * 1000),
            "query_id": cur.sfqid,
            "truncated": len(rows) >= max_rows,
        },
    }


def _default_max_rows() -> int:
    return getattr(config, "DEFAULT_MAX_ROWS", 200_000)


def probe(conn_id: str = "", env: str = None, namespace: str | None = None, **_: Any) -> dict:
    """Prove connectivity + return session identity."""
    env_name, _ = config.resolve_env(env=env or config.DEFAULT_ENV, namespace=namespace)
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT CURRENT_ACCOUNT(), CURRENT_USER(), CURRENT_ROLE(), "
                "CURRENT_WAREHOUSE(), CURRENT_DATABASE(), CURRENT_SCHEMA()"
            )
            account, user, role, wh, db, schema = cur.fetchone()
    return {
        "mode": "direct",
        "env": env_name,
        "stats": {
            "account": account,
            "user": user,
            "role": role,
            "warehouse": wh,
            "database": db,
            "schema": schema,
        },
    }


def run_sql(
    sql: str,
    conn_id: str = "",
    max_rows: int | None = None,
    out_dir: str | None = None,
    stem: str | None = None,
    env: str = None,
    namespace: str | None = None,
    **_: Any,
) -> dict:
    """Run read-only SQL; write CSV + zip; return stats + preview."""
    _assert_read_only(sql)
    env_name, _ = config.resolve_env(env=env or config.DEFAULT_ENV, namespace=namespace)
    stem = stem or f"query_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    with _connect() as conn:
        with conn.cursor() as cur:
            res = _execute(cur, sql, max_rows or _default_max_rows(), stem, out_dir)
    res["env"] = env_name
    res["mode"] = "direct"
    return res


def dump_table(
    table: str,
    where: str | None = None,
    conn_id: str = "",
    max_rows: int | None = None,
    out_dir: str | None = None,
    env: str = None,
    namespace: str | None = None,
    **_: Any,
) -> dict:
    """Dump a fully-qualified table (DB.SCHEMA.TABLE)."""
    if not _IDENT.match(table):
        raise ValueError(f"table must look like DB.SCHEMA.TABLE, got {table!r}")
    env_name, _ = config.resolve_env(env=env or config.DEFAULT_ENV, namespace=namespace)
    cap = max_rows or _default_max_rows()
    sql = f"SELECT * FROM {table}"
    if where:
        sql += f" WHERE {where}"
    sql += f" LIMIT {cap}"
    _assert_read_only(sql)
    stem = f"dump_{table.replace('.', '_')}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    with _connect() as conn:
        with conn.cursor() as cur:
            res = _execute(cur, sql, cap, stem, out_dir)
    res["env"] = env_name
    res["mode"] = "direct"
    res["table"] = table
    return res


def describe_table(
    table: str,
    env: str = None,
    namespace: str | None = None,
    **_: Any,
) -> dict:
    """DESCRIBE TABLE DB.SCHEMA.TABLE."""
    if not _IDENT.match(table):
        raise ValueError(f"table must look like DB.SCHEMA.TABLE, got {table!r}")
    env_name, _ = config.resolve_env(env=env or config.DEFAULT_ENV, namespace=namespace)
    stem = f"describe_{table.replace('.', '_')}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    with _connect() as conn:
        with conn.cursor() as cur:
            res = _execute(cur, f"DESCRIBE TABLE {table}", _default_max_rows(), stem, None)
    res["env"] = env_name
    res["mode"] = "direct"
    res["table"] = table
    return res
