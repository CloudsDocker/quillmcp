"""Terminal styling for the CLI, standard library only.

Styling applies only to an interactive terminal; piped and captured output stays plain.
"""

from __future__ import annotations

import os
import sys
from typing import TextIO

_CODES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "cyan": "36"}
MARKS = {"ok": ("✓", "green"), "fail": ("✗", "red"), "skip": ("–", "yellow")}


def fancy(stream: TextIO | None = None) -> bool:
    stream = stream or sys.stdout
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb" or not stream.isatty():
        return False
    if os.name == "nt":
        os.system("")  # turns on ANSI handling in the Windows console
    return True


def paint(text: str, *styles: str, stream: TextIO | None = None) -> str:
    if not fancy(stream):
        return text
    return f"\033[{';'.join(_CODES[s] for s in styles)}m{text}\033[0m"


def title(text: str, subtitle: str = "") -> None:
    if not fancy():
        return
    sub = f"  {paint(subtitle, 'dim')}" if subtitle else ""
    print(f"{paint('╭─', 'cyan')} {paint(text, 'bold', 'cyan')}{sub}\n{paint('│', 'cyan')}")


def line(text: str = "") -> None:
    print(f"{paint('│', 'cyan')}  {text}".rstrip())


def say(text: str = "", indent: str = "") -> None:
    """Print inside the rail on a terminal, otherwise as plain ``indent + text``."""
    if not fancy():
        print(f"{indent}{text}", flush=True)
        return
    for part in text.split("\n"):
        line(part)
    sys.stdout.flush()


def end(text: str) -> None:
    if not fancy():
        return
    print(f"{paint('│', 'cyan')}\n{paint('╰─', 'cyan')} {text}")


def status(kind: str, label: str, hint: str = "") -> None:
    mark, color = MARKS[kind]
    line(f"{paint(mark, color, 'bold')} {label}")
    if hint:
        line(f"  {paint('↳ ' + hint, 'dim')}")


def error(message: str) -> None:
    """Print ``quillmcp: message`` to stderr, in red on a terminal."""
    print(paint(f"quillmcp: {message}", "red", stream=sys.stderr), file=sys.stderr)
