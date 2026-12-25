"""First-run helpers: discovery, warmup, doctor, client config and the setup wizard.

Standard library only, so ``uvx quillmcp-ai`` stays dependency-free and starts fast.
"""

from __future__ import annotations

import getpass
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlparse

from quillmcp import ui
from quillmcp.registry import list_servers, server_dir

CLIENTS = ("claude-desktop", "claude-code", "cursor", "vscode")
# Servers the wizard knows how to configure. The rest still work via `quillmcp config`.
WIZARD_SERVERS = ("github_assistant", "jira_assistant", "calendar_assistant")
_JIRA_URL = re.compile(r"^(?P<prefix>[A-Z0-9_]+)_JIRA_URL$")


# --------------------------------------------------------------------------- discovery

def gh_logins() -> list[str]:
    """github.com logins the local ``gh`` is logged in as (empty if gh is missing)."""
    if shutil.which("gh") is None:
        return []
    try:
        out = subprocess.run(
            ["gh", "auth", "status", "--json", "hosts"], capture_output=True, text=True, timeout=20, check=False
        ).stdout
        hosts = json.loads(out or "{}").get("hosts", {})
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    return [a["login"] for a in hosts.get("github.com", []) if a.get("state") == "success"]


def jira_profiles(env: dict[str, str]) -> dict[str, list[str]]:
    """Jira profiles found in ``env`` mapped to the variables each one is still missing."""
    found = {}
    for key in env:
        match = _JIRA_URL.match(key)
        if match:
            prefix = match["prefix"]
            found[prefix] = [
                f"{prefix}_JIRA_{suffix}"
                for suffix in ("USERNAME", "API_TOKEN")
                if not env.get(f"{prefix}_JIRA_{suffix}")
            ]
    return found


def ics_calendars(env: dict[str, str]) -> list[str]:
    return sorted(k for k, v in env.items() if k.startswith("TODAY_ICS_") and v)


def jira_prefix_from_url(url: str) -> str:
    """https://acme.atlassian.net -> ACME"""
    host = urlparse(url if "//" in url else f"//{url}").hostname or "JIRA"
    return re.sub(r"[^A-Z0-9]", "_", host.split(".")[0].upper()) or "JIRA"


# --------------------------------------------------------------------------- warmup

def warmup(names: list[str]) -> int:
    """Install each server's dependencies now, so the first launch from a client is fast."""
    from quillmcp.cli import _workdir

    uv = shutil.which("uv")
    if uv is None:
        ui.error("`uv` is required. Install it from https://docs.astral.sh/uv/")
        return 127
    status = 0
    for name in names:
        try:
            directory = _workdir(server_dir(name))
        except KeyError as exc:
            ui.error(exc.args[0])
            return 2
        ui.say(f"Preparing {ui.paint(name, 'bold')} (the first time can take a minute or two) ...")
        started = time.monotonic()
        if subprocess.run([uv, "sync", "--quiet", "--compile-bytecode", "--directory", str(directory)], check=False).returncode:
            print(ui.paint(f"  failed: {name}", "red", stream=sys.stderr), file=sys.stderr)
            status = 1
        else:
            ui.say(ui.paint(f"ready in {time.monotonic() - started:.0f}s", "green"), "  ")
    return status


# --------------------------------------------------------------------------- doctor

@dataclass
class Check:
    status: str  # "ok" | "fail" | "skip"
    label: str
    hint: str = ""


def run_checks(env: dict[str, str] | None = None) -> list[Check]:
    from quillmcp.cli import _workdir

    env = dict(os.environ) if env is None else env
    checks: list[Check] = []

    if shutil.which("uv"):
        checks.append(Check("ok", "uv is installed"))
    else:
        checks.append(Check("fail", "uv is not installed", "install it: https://docs.astral.sh/uv/"))

    if shutil.which("gh") is None:
        checks.append(Check("skip", "GitHub CLI (gh) not found", "needed for github_assistant: https://cli.github.com"))
    else:
        logins = gh_logins()
        if logins:
            checks.append(Check("ok", f"gh is logged in as: {', '.join(logins)}"))
        else:
            checks.append(Check("fail", "gh is installed but not logged in", "run: gh auth login"))

    profiles = jira_profiles(env)
    if not profiles:
        checks.append(Check("skip", "no Jira profile in this shell", "optional; set <NAME>_JIRA_URL, _JIRA_USERNAME, _JIRA_API_TOKEN"))
    for prefix, missing in profiles.items():
        if missing:
            checks.append(Check("fail", f"Jira profile {prefix} is incomplete", f"also set: {', '.join(missing)}"))
        else:
            checks.append(Check("ok", f"Jira profile {prefix} is complete"))

    calendars = ics_calendars(env)
    if calendars:
        checks.append(Check("ok", f"calendars: {', '.join(calendars)}"))
    else:
        checks.append(Check("skip", "no calendar in this shell", "optional; set TODAY_ICS_<NAME> to an .ics URL or path"))

    for name in (s for s in WIZARD_SERVERS if s in list_servers()):
        if (_workdir(server_dir(name), create=False) / ".venv").is_dir():
            checks.append(Check("ok", f"{name} is prepared"))
        else:
            checks.append(Check("skip", f"{name} is not prepared yet", f"run: quillmcp warmup {name}"))
    return checks


def doctor() -> int:
    checks = run_checks()
    note = "Note: only this shell's environment is checked, not variables set inside your MCP client's config."
    code = 1 if any(c.status == "fail" for c in checks) else 0
    if not ui.fancy():
        for c in checks:
            print(f" {ui.MARKS[c.status][0]} {c.label}" + (f"\n     {c.hint}" if c.hint else ""))
        print(f"\n{note}")
        return code
    ui.title("quillmcp doctor")
    for c in checks:
        ui.status(c.status, c.label, c.hint)
    counts = {kind: sum(c.status == kind for c in checks) for kind in ui.MARKS}
    summary = " · ".join(
        ui.paint(f"{counts[kind]} {word}", ui.MARKS[kind][1])
        for kind, word in (("ok", "ok"), ("fail", "failed"), ("skip", "skipped"))
    )
    ui.end(summary)
    print(ui.paint(note, "dim"))
    return code


# --------------------------------------------------------------------------- client config

def short_name(server: str) -> str:
    return server.removesuffix("_assistant")


def server_spec(server: str, env: dict[str, str] | None = None) -> dict:
    spec: dict = {"command": "uvx", "args": ["quillmcp-ai", "run", server]}
    if env:
        spec["env"] = env
    return spec


def client_snippet(server: str, client: str, name: str | None = None, env: dict[str, str] | None = None) -> str:
    name = name or short_name(server)
    spec = server_spec(server, env)
    if client == "claude-code":
        flags = "".join(f" -e {shlex.quote(f'{k}={v}')}" for k, v in (env or {}).items())
        return f"claude mcp add {name}{flags} -- uvx quillmcp-ai run {server}"
    if client == "vscode":
        link = (
            f"https://insiders.vscode.dev/redirect/mcp/install?name={quote(name)}"
            f"&config={quote(json.dumps(spec, separators=(',', ':')))}"
        )
        body = json.dumps({"servers": {name: {"type": "stdio", **spec}}}, indent=2)
        return f"{body}\n\nOne-click install: {link}"
    if client in ("claude-desktop", "cursor"):
        return json.dumps({"mcpServers": {name: spec}}, indent=2)
    raise ValueError(f"unknown client {client!r}; choose one of: {', '.join(CLIENTS)}")


def config_path(client: str) -> Path | None:
    home = Path.home()
    if client == "cursor":
        return home / ".cursor" / "mcp.json"
    if client == "claude-desktop":
        system = platform.system()
        if system == "Darwin":
            return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        if system == "Windows":
            return Path(os.environ.get("APPDATA", home)) / "Claude" / "claude_desktop_config.json"
        return home / ".config" / "Claude" / "claude_desktop_config.json"
    return None


def detect_clients() -> list[str]:
    found = [c for c in ("claude-desktop", "cursor") if (p := config_path(c)) and p.parent.is_dir()]
    if shutil.which("claude"):
        found.insert(0, "claude-code")
    return found


def add_to_config(path: Path, name: str, spec: dict) -> str:
    """Merge one server into a client's JSON config. Keeps a backup; never overwrites an entry."""
    data = json.loads(path.read_text()) if path.is_file() else {}
    servers = data.setdefault("mcpServers", {})
    if name in servers:
        return "exists"
    servers[name] = spec
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        shutil.copy2(path, path.with_name(path.name + ".quillmcp.bak"))
    path.write_text(json.dumps(data, indent=2) + "\n")
    return "added"


# --------------------------------------------------------------------------- wizard

def _q(prompt: str) -> str:
    if not ui.fancy():
        return prompt
    return f"{ui.paint('│', 'cyan')}  {ui.paint('?', 'cyan', 'bold')} {prompt.strip()}"


def _ask(prompt: str, default: str, assume_yes: bool) -> str:
    if assume_yes:
        return default
    answer = input(f"{_q(prompt)} [{default}] " if default else f"{_q(prompt)} ").strip()
    return answer or default


def _yes(prompt: str, default: bool, assume_yes: bool) -> bool:
    if assume_yes:
        return default
    suffix = "[Y/n]" if default else "[y/N]"
    answer = input(f"{_q(prompt)} {suffix} ").strip().lower()
    return default if not answer else answer.startswith("y")


def setup(assume_yes: bool = False, client: str | None = None, config_file: Path | None = None, env: dict[str, str] | None = None) -> int:
    env = dict(os.environ) if env is None else env
    if shutil.which("uv") is None:
        ui.error("`uv` is required. Install it from https://docs.astral.sh/uv/")
        return 127

    logins = gh_logins()
    profiles = jira_profiles(env)
    calendars = ics_calendars(env)
    ui.title("quillmcp setup", "guided first-run setup")
    ui.say(ui.paint("Looking around ...", "bold"))
    ui.say(f"GitHub: {'logged in as ' + ', '.join(logins) if logins else 'no gh login found'}", "  ")
    ui.say(f"Jira:   {'profiles ' + ', '.join(profiles) if profiles else 'none in this shell'}", "  ")
    ui.say(f"Calendar: {', '.join(calendars) if calendars else 'none in this shell'}", "  ")
    ui.say()

    plan: dict[str, dict[str, str]] = {}  # server -> env for the client config
    if logins and _yes("Set up github_assistant?", True, assume_yes):
        plan["github_assistant"] = {}
    elif not logins:
        ui.say("(skipping GitHub: run `gh auth login` first, then run setup again)", "  ")

    complete = {p: {k: env[k] for k in env if k.startswith(f"{p}_JIRA_")} for p, miss in profiles.items() if not miss}
    if complete and _yes("Set up jira_assistant with the profile(s) found?", True, assume_yes):
        plan["jira_assistant"] = {k: v for vars_ in complete.values() for k, v in vars_.items()}
    elif not profiles and not assume_yes and _yes("Add Jira?", False, assume_yes):
        url = _ask("  Jira site URL (e.g. https://acme.atlassian.net):", "", assume_yes)
        if url:
            prefix = jira_prefix_from_url(url)
            user = _ask("  Account email:", "", assume_yes)
            token = getpass.getpass(_q("  API token (input hidden): ") + (" " if ui.fancy() else "")).strip()
            if user and token:
                plan["jira_assistant"] = {
                    f"{prefix}_JIRA_URL": url, f"{prefix}_JIRA_USERNAME": user, f"{prefix}_JIRA_API_TOKEN": token,
                }

    if calendars and _yes("Set up calendar_assistant with the calendar(s) found?", True, assume_yes):
        plan["calendar_assistant"] = {k: env[k] for k in calendars}
    elif not calendars and not assume_yes and _yes("Add a calendar?", False, assume_yes):
        source = _ask("  .ics URL or file path:", "", assume_yes)
        if source:
            plan["calendar_assistant"] = {"TODAY_ICS_MAIN": source}

    if not plan:
        ui.say()
        ui.say("Nothing to set up. Run `quillmcp doctor` to see what is missing.")
        ui.end(ui.paint("nothing changed", "yellow"))
        return 1

    if not assume_yes:
        ui.say()  # separates the questions above from the install log
    status = warmup(list(plan))
    if status:
        ui.end(ui.paint("setup stopped: a server could not be prepared", "red"))
        return status

    detected = detect_clients()
    chosen = client or (detected[0] if detected else "claude-desktop")
    if not assume_yes and not client:
        chosen = _ask(f"\nWhich client? ({', '.join(CLIENTS)})", chosen, assume_yes)
    path = config_file or config_path(chosen)

    ui.say()
    for server, server_env in plan.items():
        name = short_name(server)
        if path is not None and _yes(f"Add {name} to {path}? (a backup is kept)", True, assume_yes):
            result = add_to_config(path, name, server_spec(server, server_env or None))
            ui.say(f"{name}: {'added' if result == 'added' else 'already there, left unchanged'}", "  ")
        else:
            ui.say(f"{name}:", "  ")
            print(f"{client_snippet(server, chosen, env=server_env or None)}\n")
    restart = f"Restart {chosen} and try: \"list my open pull requests\"."
    if ui.fancy():
        ui.end(f"{ui.paint('✓ Done.', 'green', 'bold')} {restart}")
    else:
        print(f"\nDone. {restart}")
    return 0
