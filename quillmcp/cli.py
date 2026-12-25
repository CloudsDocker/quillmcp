"""``quillmcp`` command line: list the bundled MCP servers and launch one over stdio."""

from __future__ import annotations

import argparse
import difflib
import os
import shutil
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from quillmcp import onboard, ui
from quillmcp.registry import list_servers, server_dir

_ENTRY_CANDIDATES = ("mcp_server.py", "server.py")


def entry_point(name: str) -> str:
    """Return the script that starts server ``name`` (raises KeyError if unknown)."""
    directory = server_dir(name)
    for candidate in _ENTRY_CANDIDATES:
        if (directory / candidate).is_file():
            return candidate
    raise FileNotFoundError(f"No entry script ({', '.join(_ENTRY_CANDIDATES)}) in {Path(directory)}")


def _workdir(directory: Path, create: bool = True) -> Path:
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
    if create and not target.is_dir():
        shutil.copytree(kit, target, ignore=shutil.ignore_patterns(".venv", "__pycache__"))
    return target / "servers" / directory.name


def _suggest(name: str) -> str:
    close = difflib.get_close_matches(name, list_servers(), n=1, cutoff=0.4)
    close = close or [s for s in list_servers() if name and name in s][:1]
    return f". Did you mean {close[0]!r}?" if close else ""


class _Parser(argparse.ArgumentParser):
    """Top-level parser whose help is a styled command menu on a terminal."""

    def print_help(self, file=None) -> None:
        stream = file or sys.stdout
        if not ui.fancy(stream):
            super().print_help(file)
            return
        bar = ui.paint("│", "cyan", stream=stream)
        out = [f"{ui.paint('╭─ quillmcp', 'bold', 'cyan', stream=stream)}  {ui.paint(self.description, 'dim', stream=stream)}", bar]
        commands = next(a for a in self._actions if isinstance(a, argparse._SubParsersAction))
        for action in commands._choices_actions:
            out.append(f"{bar}  {ui.paint(f'{action.dest:<8}', 'bold', 'green', stream=stream)} {action.help}")
        hint = "quillmcp <command> -h for options · quillmcp setup to get started"
        out += [bar, f"{ui.paint('╰─', 'cyan', stream=stream)} {ui.paint(hint, 'dim', stream=stream)}"]
        print("\n".join(out), file=stream)


def _list() -> int:
    names = list_servers()
    if not ui.fancy():
        print("\n".join(names))
        return 0
    ui.title("MCP servers", f"{len(names)} bundled")
    for name in names:
        ui.line(f"{ui.paint('●', 'green')} {name}")
    ui.end(ui.paint("quillmcp run <server>", "dim"))
    return 0


def _run(name: str) -> int:
    uv = shutil.which("uv")
    if uv is None:
        ui.error("`uv` is required to run servers. Install it from https://docs.astral.sh/uv/")
        return 127
    try:
        directory = _workdir(server_dir(name))
        entry = entry_point(name)
    except (KeyError, FileNotFoundError) as exc:
        ui.error(f"{exc.args[0]}{_suggest(name)}")
        return 2
    # Replace this process so the MCP client talks to the server's stdio directly.
    os.execv(uv, [uv, "run", "--quiet", "--directory", str(directory), entry])


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="quillmcp", description="Run QuillMCP servers.")
    try:
        ver = version("quillmcp-ai")
    except PackageNotFoundError:
        ver = "unknown"
    parser.add_argument("--version", action="version", version=f"quillmcp {ver}")
    sub = parser.add_subparsers(dest="command", parser_class=argparse.ArgumentParser)
    sub.add_parser("list", help="list bundled MCP servers")
    setup = sub.add_parser("setup", help="guided first-run setup (finds what it can, asks for the rest)")
    setup.add_argument("--yes", "-y", action="store_true", help="accept every default, ask nothing")
    setup.add_argument("--client", choices=onboard.CLIENTS, help="MCP client to configure")
    setup.add_argument("--config-file", type=Path, help="write to this client config file instead of the default")
    sub.add_parser("doctor", help="check that uv, gh and your config are ready")
    warm = sub.add_parser("warmup", help="download dependencies now so the first launch is fast")
    warm.add_argument("servers", nargs="*", metavar="server", help="default: github_assistant, jira_assistant, calendar_assistant")
    conf = sub.add_parser("config", help="print a ready-to-paste client config for a server")
    conf.add_argument("server", metavar="server", help="one of: " + ", ".join(list_servers()))
    conf.add_argument("--client", choices=onboard.CLIENTS, default="claude-desktop")
    conf.add_argument("--name", help="name shown in the client (default: derived from the server)")
    run = sub.add_parser("run", help="run a server over stdio")
    run.add_argument("server", metavar="server", help="one of: " + ", ".join(list_servers()))
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help(sys.stderr)
        return 2
    if args.command == "list":
        return _list()
    if args.command == "doctor":
        return onboard.doctor()
    if args.command == "warmup":
        ui.title("quillmcp warmup")
        code = onboard.warmup(args.servers or [s for s in onboard.WIZARD_SERVERS if s in list_servers()])
        ui.end(ui.paint("failed", "red") if code else ui.paint("ready", "green"))
        return code
    if args.command == "setup":
        return onboard.setup(assume_yes=args.yes, client=args.client, config_file=args.config_file)
    if args.command == "config":
        if args.server not in list_servers():
            ui.error(f"Unknown QuillMCP server {args.server!r}. Available: {', '.join(list_servers())}{_suggest(args.server)}")
            return 2
        print(onboard.client_snippet(args.server, args.client, args.name))
        return 0
    return _run(args.server)


if __name__ == "__main__":
    raise SystemExit(main())
