"""``quillmcp`` command line: list the bundled MCP servers and launch one over stdio."""

from __future__ import annotations

import argparse
import difflib
import os
import shutil
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from quillmcp.registry import list_servers, server_dir

_ENTRY_CANDIDATES = ("mcp_server.py", "server.py")


def entry_point(name: str) -> str:
    """Return the script that starts server ``name`` (raises KeyError if unknown)."""
    directory = server_dir(name)
    for candidate in _ENTRY_CANDIDATES:
        if (directory / candidate).is_file():
            return candidate
    raise FileNotFoundError(f"No entry script ({', '.join(_ENTRY_CANDIDATES)}) in {Path(directory)}")


def _workdir(directory: Path) -> Path:
    """Where to run ``directory`` from.

    A server shipped inside the installed wheel lives under ``_kit/``, which for
    ``uvx`` is inside uv's own cache, and ``uv run`` refuses to run a project from
    there. So copy the kit (servers plus the shared libs they path-depend on) to a
    per-version folder the user owns. A source checkout runs in place.
    """
    kit = directory.parent.parent
    if kit.name != "_kit":
        return directory
    try:
        ver = version("quillmcp-ai")
    except PackageNotFoundError:
        ver = "dev"
    home = Path(os.environ.get("QUILLMCP_HOME") or Path.home() / ".quillmcp")
    target = home / f"kit-{ver}"
    if not target.is_dir():
        shutil.copytree(kit, target, ignore=shutil.ignore_patterns(".venv", "__pycache__"))
    return target / "servers" / directory.name


def _suggest(name: str) -> str:
    close = difflib.get_close_matches(name, list_servers(), n=1, cutoff=0.4)
    close = close or [s for s in list_servers() if name and name in s][:1]
    return f". Did you mean {close[0]!r}?" if close else ""


def _run(name: str) -> int:
    uv = shutil.which("uv")
    if uv is None:
        print("quillmcp: `uv` is required to run servers. Install it from https://docs.astral.sh/uv/", file=sys.stderr)
        return 127
    try:
        directory = _workdir(server_dir(name))
        entry = entry_point(name)
    except (KeyError, FileNotFoundError) as exc:
        print(f"quillmcp: {exc.args[0]}{_suggest(name)}", file=sys.stderr)
        return 2
    # Replace this process so the MCP client talks to the server's stdio directly.
    os.execv(uv, [uv, "run", "--quiet", "--directory", str(directory), entry])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="quillmcp", description="Run QuillMCP servers.")
    try:
        ver = version("quillmcp-ai")
    except PackageNotFoundError:
        ver = "unknown"
    parser.add_argument("--version", action="version", version=f"quillmcp {ver}")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list bundled MCP servers")
    run = sub.add_parser("run", help="run a server over stdio")
    run.add_argument("server", metavar="server", help="one of: " + ", ".join(list_servers()))
    args = parser.parse_args(argv)

    if args.command == "list":
        print("\n".join(list_servers()))
        return 0
    return _run(args.server)


if __name__ == "__main__":
    raise SystemExit(main())
