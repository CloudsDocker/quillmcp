"""Dynamic discovery of bundled MCP server directories."""

from __future__ import annotations

import os
from pathlib import Path

_PKG_DIR = Path(__file__).resolve().parent
# Servers (plus their shared `llm_core` / `tg_markdown` path-deps) are shipped
# inside the wheel under `quillmcp/_kit/` so a plain `pip install quillmcp`
# is enough — no sibling checkout required.
_BUNDLED_KIT = _PKG_DIR / "_kit"


def _source_root() -> Path | None:
    """If quillmcp-ai was installed from a local path, return that repo root."""
    try:
        from importlib.metadata import distribution
        dist = distribution("quillmcp-ai")
        url_json = dist.read_text("direct_url.json")
        if url_json:
            import json
            info = json.loads(url_json)
            url = info.get("url", "")
            if url.startswith("file:///"):
                candidate = Path(url[7:])
                if (candidate / "servers").is_dir():
                    return candidate
    except Exception:
        pass
    return None


def _default_kit_root() -> Path:
    """Directory that contains `servers/`. Local source checkout wins over bundled wheel copy."""
    src = _source_root()
    if src is not None:
        return src
    if (_BUNDLED_KIT / "servers").is_dir():
        return _BUNDLED_KIT
    return _PKG_DIR.parent


def _effective_root() -> Path:
    custom = os.environ.get("QUILLMCP_DIR", "").strip()
    if custom:
        cand = Path(custom).expanduser().resolve()
        return cand / "servers" if (cand / "servers").is_dir() else cand
    return _default_kit_root() / "servers"


ROOT = _default_kit_root()
SERVERS_DIR = ROOT / "servers"


def list_servers() -> list[str]:
    """Return the sorted names of every bundled MCP server.

    A directory under ``servers/`` is considered a server iff it contains a
    top-level ``pyproject.toml``. Returns an empty list if the servers
    directory is missing (e.g. a non-standard install location).
    """
    base = _effective_root()
    if not base.is_dir():
        return []
    return sorted(d.name for d in base.iterdir() if d.is_dir() and (d / "pyproject.toml").is_file())


def server_dir(name: str) -> Path:
    """Resolve ``name`` to the on-disk directory of a bundled MCP server.

    Raises:
        KeyError: if no server by that name is bundled. The error message
            lists every currently available server name.
    """
    base = _effective_root()
    target = base / name
    if not target.is_dir() or not (target / "pyproject.toml").is_file():
        raise KeyError(f"Unknown QuillMCP server {name!r}. Available: {', '.join(list_servers()) or 'none'}")
    return target
