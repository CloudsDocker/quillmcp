"""Tests for the ``quillmcp`` launcher."""

from __future__ import annotations

import pytest

from quillmcp import cli, list_servers


def test_every_bundled_server_has_an_entry_script():
    for name in list_servers():
        assert cli.entry_point(name) in ("mcp_server.py", "server.py")


def test_list_prints_servers(capsys):
    assert cli.main(["list"]) == 0
    assert capsys.readouterr().out.split() == list_servers()


def test_run_unknown_server_fails_cleanly(capsys):
    assert cli.main(["run", "nope"]) == 2
    assert "Unknown QuillMCP server" in capsys.readouterr().err


def test_run_execs_uv_in_server_dir(monkeypatch):
    calls = []
    monkeypatch.setattr(cli.shutil, "which", lambda _: "/usr/bin/uv")
    monkeypatch.setattr(cli.os, "execv", lambda path, argv: calls.append((path, argv)))
    cli.main(["run", "jira_assistant"])
    path, argv = calls[0]
    assert path == "/usr/bin/uv"
    assert argv[:4] == ["/usr/bin/uv", "run", "--quiet", "--directory"]
    assert argv[4].endswith("jira_assistant") and argv[5] == "server.py"


def test_run_without_uv_reports_error(monkeypatch, capsys):
    monkeypatch.setattr(cli.shutil, "which", lambda _: None)
    assert cli.main(["run", "jira_assistant"]) == 127
    assert "uv" in capsys.readouterr().err


def test_bundled_kit_is_copied_out_of_the_package(tmp_path, monkeypatch):
    kit = tmp_path / "site" / "_kit"
    (kit / "servers" / "demo").mkdir(parents=True)
    (kit / "servers" / "demo" / "pyproject.toml").write_text("")
    (kit / "llm_core").mkdir()
    monkeypatch.setenv("QUILLMCP_HOME", str(tmp_path / "home"))
    out = cli._workdir(kit / "servers" / "demo")
    assert out.parent.parent.parent == tmp_path / "home"
    assert (out / "pyproject.toml").is_file()
    assert (out.parent.parent / "llm_core").is_dir()


def test_source_checkout_runs_in_place(tmp_path):
    d = tmp_path / "repo" / "servers" / "demo"
    d.mkdir(parents=True)
    assert cli._workdir(d) == d


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.startswith("quillmcp ")


def test_run_help_lists_servers(capsys):
    with pytest.raises(SystemExit):
        cli.main(["run", "--help"])
    out = capsys.readouterr().out
    for name in list_servers():
        assert name in out


def test_unknown_server_suggests_closest(capsys):
    assert cli.main(["run", "jira"]) == 2
    assert "Did you mean 'jira_assistant'?" in capsys.readouterr().err


def test_no_command_prints_full_help(capsys):
    assert cli.main([]) == 2
    err = capsys.readouterr().err
    assert "guided first-run setup" in err and "run a server over stdio" in err


def test_terminal_output_is_styled(monkeypatch, capsys):
    monkeypatch.setattr(cli.ui, "fancy", lambda stream=None: True)
    assert cli.main(["list"]) == 0
    assert "╭─" in capsys.readouterr().out
    assert cli.main([]) == 2
    assert "quillmcp setup to get started" in capsys.readouterr().err
