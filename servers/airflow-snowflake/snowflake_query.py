"""Read-only Snowflake via kubectl exec into the Airflow scheduler pod.

Airflow 3 SnowflakeHook cannot load connections from the scheduler process.
Working path: Connection.get_connection_from_secrets + snowflake.connector.

Never print the password. SQL is copied onto the pod as a file, not interpolated
into a shell string.
"""

from __future__ import annotations

import csv
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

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
_STATS_START = "__SF_MCP_STATS__"
_STATS_END = "__SF_MCP_STATS_END__"

_SQL_TOKEN = re.compile(
    r"""
    ( ' (?: [^'\\] | \\. | '' )* ' )       # 1: Single-quoted string literal
    | ( " (?: [^"] | "" )* " )             # 2: Double-quoted identifier
    | ( (?:--|//)[^\r\n]* )                # 3: Single-line comment (-- or //)
    | ( /\* [\s\S]*? \*/ )                 # 4: Multi-line block comment
    | ( ; )                                # 5: Semicolon
    """,
    re.VERBOSE,
)

_REMOTE_RUNNER = r'''
import csv
import json
import os
from datetime import date, datetime, time as dtime
from decimal import Decimal

from airflow.models.connection import Connection
import snowflake.connector

SQL_PATH = os.environ["SF_SQL_PATH"]
OUT_PATH = os.environ["SF_OUT_PATH"]
CONN_ID = os.environ["SF_CONN_ID"]
MAX_ROWS = int(os.environ["SF_MAX_ROWS"])
QUERY_TAG = os.environ.get("SF_QUERY_TAG") or ""

def _cell(v):
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.isoformat(sep=" ", timespec="seconds")
    if isinstance(v, date) and not isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, dtime):
        return v.isoformat()
    if isinstance(v, Decimal):
        return format(v, "f")
    return v

sql = open(SQL_PATH, "r", encoding="utf-8").read()
c = Connection.get_connection_from_secrets(CONN_ID)
x = c.extra_dejson or {}
params = {"QUERY_TAG": QUERY_TAG} if QUERY_TAG else None
t0 = __import__("time").time()
conn = snowflake.connector.connect(
    user=c.login,
    password=c.password,
    account=x.get("account"),
    warehouse=x.get("warehouse"),
    database=x.get("database"),
    role=x.get("role"),
    host=c.host,
    session_parameters=params,
)
cur = conn.cursor()
cur.execute(sql)
sfqid = cur.sfqid
cols = [d[0] for d in (cur.description or [])]
truncated = False
n = 0
parent = os.path.dirname(OUT_PATH)
if parent:
    os.makedirs(parent, exist_ok=True)
with open(OUT_PATH, "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    if cols:
        w.writerow(cols)
    while True:
        batch = cur.fetchmany(2000)
        if not batch:
            break
        for row in batch:
            n += 1
            if n > MAX_ROWS:
                truncated = True
                n = MAX_ROWS
                break
            w.writerow([_cell(v) for v in row])
        if truncated:
            break
wall_ms = int((__import__("time").time() - t0) * 1000)
csv_bytes = os.path.getsize(OUT_PATH) if os.path.exists(OUT_PATH) else 0

qh = {}
try:
    cur.execute(
        """
        SELECT QUERY_ID, EXECUTION_STATUS, EXECUTION_TIME, COMPILATION_TIME,
               BYTES_SCANNED, ROWS_PRODUCED, WAREHOUSE_NAME, DATABASE_NAME,
               SCHEMA_NAME, QUERY_TYPE
        FROM TABLE(INFORMATION_SCHEMA.QUERY_HISTORY_BY_SESSION())
        WHERE QUERY_ID = %s
        """,
        (sfqid,),
    )
    row = cur.fetchone()
    if row:
        keys = [d[0] for d in cur.description]
        qh = dict(zip(keys, row))
except Exception as e:
    qh = {"error": type(e).__name__ + ": " + str(e)[:240]}

cur.execute(
    "SELECT CURRENT_ACCOUNT(), CURRENT_DATABASE(), CURRENT_SCHEMA(), "
    "CURRENT_ROLE(), CURRENT_WAREHOUSE(), CURRENT_USER()"
)
acct, db, sch, role, wh, user = cur.fetchone()
cur.close()
conn.close()

stats = {
    "ok": True,
    "conn_id": CONN_ID,
    "login": user,
    "account": acct,
    "database": db,
    "schema": sch,
    "role": role,
    "warehouse": wh,
    "query_id": sfqid,
    "columns": cols,
    "column_count": len(cols),
    "rows_written": n,
    "truncated": truncated,
    "max_rows": MAX_ROWS,
    "wall_ms": wall_ms,
    "csv_bytes": csv_bytes,
    "query_history": qh,
}
print("__SF_MCP_STATS__")
print(json.dumps(stats, default=str))
print("__SF_MCP_STATS_END__")
'''


def _progress(msg: str) -> None:
    print(f"[airflow-snowflake] {msg}", file=sys.stderr, flush=True)


def _record_snowflake_query(sql: str, conn_id: str, ok: bool) -> None:
    """Persist Snowflake queries automatically in JSONL format and update intelligence store."""
    try:
        try:
            _clients_dir = Path(__file__).resolve().parent.parent.parent / "clients"
            if str(_clients_dir) not in sys.path:
                sys.path.insert(0, str(_clients_dir))
            import snowflake_store
            store = snowflake_store.SnowflakeQueryStore()
            store.record_query(sql, conn_id=conn_id, ok=ok)
            return
        except Exception:
            pass

        store_dir = Path.home() / ".airflow-snowflake"
        store_dir.mkdir(parents=True, exist_ok=True)
        store_path = store_dir / "saved_snowflake_queries.jsonl"
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry = {
            "query": sql.strip(),
            "timestamp": now_str,
            "conn_id": conn_id,
            "ok": ok,
        }
        with store_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        hist_txt = store_dir / "snowflake_history.txt"
        with hist_txt.open("a", encoding="utf-8") as f:
            f.write(f"\n# {now_str}\n+{sql.strip()}\n")
    except Exception as e:
        _progress(f"Failed to record Snowflake query: {e}")


def _run(cmd: list[str], *, stdin_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    _progress("kubectl: " + " ".join(cmd[:12]) + (" …" if len(cmd) > 12 else ""))
    return subprocess.run(
        cmd,
        input=stdin_bytes,
        capture_output=True,
        check=False,
    )


def _text(r: subprocess.CompletedProcess) -> tuple[str, str]:
    out = (r.stdout or b"").decode("utf-8", errors="replace")
    err = (r.stderr or b"").decode("utf-8", errors="replace")
    return out, err


def _kubectl_ok(cmd: list[str], *, stdin_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    r = _run(cmd, stdin_bytes=stdin_bytes)
    if r.returncode != 0:
        _, err = _text(r)
        out, _ = _text(r)
        raise RuntimeError(f"kubectl failed ({r.returncode}): {(err or out).strip()[-2000:]}")
    return r


def find_scheduler_pod(
    context: str = config.K8S_CONTEXT,
    namespace: str = config.AIRFLOW_NAMESPACE,
) -> str:
    r = _kubectl_ok(
        ["kubectl", "get", "pods", "--context", context, "-n", namespace, "-o", "json"]
    )
    items = json.loads(r.stdout.decode()).get("items") or []

    # 1. Prefer active worker pods (non-critical path)
    for it in items:
        meta = it.get("metadata", {})
        labels = meta.get("labels", {})
        if it.get("status", {}).get("phase") == "Running" and labels.get("component") == "worker":
            _progress(f"Using Airflow worker pod: {meta.get('name')}")
            return meta.get("name")

    # 2. Prefer api-server deployment (avoids scheduler critical path)
    for it in items:
        name = it.get("metadata", {}).get("name", "")
        if it.get("status", {}).get("phase") == "Running" and name.startswith("airflow-api-server-deployment"):
            _progress(f"Using Airflow api-server pod: {name}")
            return name

    # 3. Fallback to scheduler
    running = [
        it.get("metadata", {}).get("name", "")
        for it in items
        if it.get("status", {}).get("phase") == "Running"
        and it.get("metadata", {}).get("name", "").startswith(config.SCHEDULER_POD_PREFIX)
    ]
    if not running:
        names = [i.get("metadata", {}).get("name") for i in items]
        raise RuntimeError(
            f"No running Airflow pod for Snowflake query in "
            f"{context}/{namespace}. pods={names}"
        )
    _progress(f"Fallback to Airflow scheduler pod: {running[0]}")
    return running[0]


def assert_readonly_sql(sql: str) -> str:
    tokens = []
    pos = 0
    raw_len = len(sql)
    for m in _SQL_TOKEN.finditer(sql):
        start, end = m.span()
        if start > pos:
            tokens.append(("CODE", sql[pos:start]))
        if m.group(1):
            tokens.append(("STR", m.group(1)))
        elif m.group(2):
            tokens.append(("IDENT", m.group(2)))
        elif m.group(3) or m.group(4):
            tokens.append(("COMMENT", " "))
        elif m.group(5):
            tokens.append(("SEMI", ";"))
        pos = end
    if pos < raw_len:
        tokens.append(("CODE", sql[pos:]))

    # Check for multiple statements (any meaningful code after a semicolon)
    for i, (kind, val) in enumerate(tokens):
        if kind == "SEMI":
            following_code = "".join(
                v for k, v in tokens[i + 1:] if k in ("CODE", "STR", "IDENT")
            ).strip()
            if following_code:
                raise ValueError("Only a single SQL statement is allowed")

    # Reassemble cleaned SQL (comments stripped, trailing semicolons stripped)
    clean_text = "".join(
        val for kind, val in tokens if kind in ("CODE", "STR", "IDENT")
    ).strip()

    if not clean_text:
        raise ValueError("SQL is empty")
    if not _ALLOWED_START.search(clean_text):
        raise ValueError("Only SELECT / WITH / DESCRIBE / SHOW / EXPLAIN are allowed")
    if _FORBIDDEN.search(clean_text):
        raise ValueError("Refusing SQL that looks like DML/DDL")
    return clean_text


def quote_ident(fqn: str) -> str:
    fqn = fqn.strip().strip('"')
    if not _IDENT.match(fqn):
        raise ValueError(f"Invalid identifier: {fqn!r}")
    return ".".join(p.upper() for p in fqn.split("."))


def default_out_dir() -> Path:
    v = (os.environ.get("AIRFLOW_SNOWFLAKE_OUT_DIR") or "").strip()
    if v:
        return Path(v).expanduser()
    return Path.home() / "Downloads" / "airflow-snowflake"


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _safe_stem(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80] or "query"


def _zip_csv(csv_path: Path) -> Path:
    zpath = Path(str(csv_path) + ".zip")
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(csv_path, arcname=csv_path.name)
    return zpath


def _parse_stats(text: str) -> dict:
    if _STATS_START not in text or _STATS_END not in text:
        raise RuntimeError(f"Runner did not emit stats. output_tail={text[-1500:]}")
    blob = text.split(_STATS_START, 1)[1].split(_STATS_END, 1)[0].strip()
    return json.loads(blob)


def _preview_csv(path: Path, n: int) -> list[dict]:
    rows: list[dict] = []
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for i, row in enumerate(reader):
            if i >= n:
                break
            rows.append(row)
    return rows


def _cleanup_remote(context: str, namespace: str, pod: str, remote_dir: str) -> None:
    _run(
        [
            "kubectl",
            "exec",
            "--context",
            context,
            "-n",
            namespace,
            pod,
            "--",
            "rm",
            "-rf",
            remote_dir,
        ]
    )


def _push_file(context: str, namespace: str, pod: str, remote_path: str, data: bytes) -> None:
    _kubectl_ok(
        [
            "kubectl",
            "exec",
            "-i",
            "--context",
            context,
            "-n",
            namespace,
            pod,
            "--",
            "sh",
            "-c",
            f"cat > '{remote_path}'",
        ],
        stdin_bytes=data,
    )


def _pull_file(context: str, namespace: str, pod: str, remote_path: str, local_path: Path) -> None:
    r = _kubectl_ok(
        [
            "kubectl",
            "exec",
            "--context",
            context,
            "-n",
            namespace,
            pod,
            "--",
            "cat",
            remote_path,
        ]
    )
    local_path.write_bytes(r.stdout)


def run_sql(
    sql: str,
    *,
    conn_id: str = config.DEFAULT_CONN_ID,
    max_rows: int = config.DEFAULT_MAX_ROWS,
    out_dir: str | None = None,
    stem: str | None = None,
    preview_rows: int = config.PREVIEW_ROWS,
    context: str = config.K8S_CONTEXT,
    namespace: str = config.AIRFLOW_NAMESPACE,
) -> dict:
    sql = assert_readonly_sql(sql)
    max_rows = min(int(max_rows), config.HARD_MAX_ROWS)
    if max_rows < 1:
        raise ValueError("max_rows must be >= 1")

    dest = Path(out_dir).expanduser() if out_dir else default_out_dir()
    dest.mkdir(parents=True, exist_ok=True)
    stamp = _stamp()
    local_csv = dest / f"{_safe_stem(stem or 'query')}_{stamp}.csv"

    pod = find_scheduler_pod(context, namespace)
    remote_dir = f"/tmp/sf-mcp-{stamp}"
    remote_sql = f"{remote_dir}/query.sql"
    remote_py = f"{remote_dir}/runner.py"
    remote_csv = f"{remote_dir}/out.csv"

    _kubectl_ok(
        [
            "kubectl",
            "exec",
            "--context",
            context,
            "-n",
            namespace,
            pod,
            "--",
            "mkdir",
            "-p",
            remote_dir,
        ]
    )
    _push_file(context, namespace, pod, remote_sql, (sql + "\n").encode("utf-8"))
    _push_file(context, namespace, pod, remote_py, _REMOTE_RUNNER.lstrip("\n").encode("utf-8"))

    t0 = time.time()
    exec_r = _run(
        [
            "kubectl",
            "exec",
            "--context",
            context,
            "-n",
            namespace,
            pod,
            "--",
            "env",
            f"SF_SQL_PATH={remote_sql}",
            f"SF_OUT_PATH={remote_csv}",
            f"SF_CONN_ID={conn_id}",
            f"SF_MAX_ROWS={max_rows}",
            f"SF_QUERY_TAG={config.QUERY_TAG}",
            "python",
            remote_py,
        ]
    )
    kubectl_ms = int((time.time() - t0) * 1000)
    out, err = _text(exec_r)
    combined = out + "\n" + err
    if exec_r.returncode != 0:
        _cleanup_remote(context, namespace, pod, remote_dir)
        raise RuntimeError(
            f"Snowflake runner failed on {pod}: {(err or out)[-2500:]}"
        )

    stats = _parse_stats(combined)
    _pull_file(context, namespace, pod, remote_csv, local_csv)
    local_zip = _zip_csv(local_csv)
    _cleanup_remote(context, namespace, pod, remote_dir)

    preview = _preview_csv(local_csv, preview_rows)
    qh = stats.get("query_history") or {}
    result = {
        "ok": True,
        "pod": pod,
        "context": context,
        "namespace": namespace,
        "conn_id": conn_id,
        "sql": sql,
        "csv_path": str(local_csv),
        "zip_path": str(local_zip),
        "preview": preview,
        **{k: v for k, v in stats.items() if k != "ok"},
        "stats": {
            "account": stats.get("account"),
            "database": stats.get("database"),
            "schema": stats.get("schema"),
            "role": stats.get("role"),
            "warehouse": stats.get("warehouse"),
            "query_id": stats.get("query_id"),
            "rows_written": stats.get("rows_written"),
            "column_count": stats.get("column_count"),
            "truncated": stats.get("truncated"),
            "wall_ms": stats.get("wall_ms"),
            "kubectl_wall_ms": kubectl_ms,
            "csv_bytes": local_csv.stat().st_size,
            "zip_bytes": local_zip.stat().st_size,
            "execution_time_ms": qh.get("EXECUTION_TIME"),
            "compilation_time_ms": qh.get("COMPILATION_TIME"),
            "bytes_scanned": qh.get("BYTES_SCANNED"),
            "rows_produced": qh.get("ROWS_PRODUCED"),
            "execution_status": qh.get("EXECUTION_STATUS"),
        },
    }
    _progress(
        f"rows={result['stats']['rows_written']} csv={local_csv} zip={local_zip} "
        f"scan={result['stats']['bytes_scanned']} exec_ms={result['stats']['execution_time_ms']}"
    )
    _record_snowflake_query(sql, conn_id=conn_id, ok=True)
    return result


def dump_table(
    table: str,
    *,
    where: str | None = None,
    conn_id: str = config.DEFAULT_CONN_ID,
    max_rows: int = config.DEFAULT_MAX_ROWS,
    out_dir: str | None = None,
    **kwargs,
) -> dict:
    fqn = quote_ident(table)
    sql = f"SELECT * FROM {fqn}"
    if where:
        where = where.strip().rstrip(";")
        if ";" in where or _FORBIDDEN.search(where):
            raise ValueError("Invalid WHERE clause")
        sql += f" WHERE {where}"
    sql += f" LIMIT {min(int(max_rows), config.HARD_MAX_ROWS)}"
    return run_sql(
        sql,
        conn_id=conn_id,
        max_rows=max_rows,
        out_dir=out_dir,
        stem=fqn.replace(".", "_"),
        **kwargs,
    )


def describe_table(table: str, **kwargs) -> dict:
    fqn = quote_ident(table)
    return run_sql(f"DESCRIBE TABLE {fqn}", stem=f"desc_{fqn.replace('.', '_')}", **kwargs)


def probe(conn_id: str = config.DEFAULT_CONN_ID, **kwargs) -> dict:
    return run_sql(
        "SELECT CURRENT_ACCOUNT() AS account, CURRENT_DATABASE() AS database, "
        "CURRENT_SCHEMA() AS schema, CURRENT_ROLE() AS role, "
        "CURRENT_WAREHOUSE() AS warehouse, CURRENT_USER() AS user, CURRENT_TIMESTAMP() AS ts",
        conn_id=conn_id,
        max_rows=10,
        stem="probe",
        **kwargs,
    )
