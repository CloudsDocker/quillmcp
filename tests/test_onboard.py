"""Tests for discovery, doctor, client config and the setup wizard (no real gh/uv/clients)."""

from __future__ import annotations

import json
import subprocess

import pytest

from quillmcp import cli, onboard


def test_jira_profiles_report_what_is_missing():
    env = {
        "ACME_JIRA_URL": "https://acme.atlassian.net",
        "ACME_JIRA_USERNAME": "a@b.c",
        "BETA_JIRA_URL": "https://beta.atlassian.net",
        "BETA_JIRA_USERNAME": "a@b.c",
        "BETA_JIRA_API_TOKEN": "t",
    }
    assert onboard.jira_profiles(env) == {"ACME": ["ACME_JIRA_API_TOKEN"], "BETA": []}


def test_ics_calendars_ignore_empty_values():
    assert onboard.ics_calendars({"TODAY_ICS_WORK": "u", "TODAY_ICS_X": "", "OTHER": "1"}) == ["TODAY_ICS_WORK"]


@pytest.mark.parametrize(
    ("url", "prefix"),
    [("https://acme.atlassian.net", "ACME"), ("my-team.atlassian.net", "MY_TEAM"), ("", "JIRA")],
)
def test_jira_prefix_from_url(url, prefix):
    assert onboard.jira_prefix_from_url(url) == prefix


def test_gh_logins_keeps_only_successful_github_com_logins(monkeypatch):
    payload = '{"hosts":{"github.com":[{"state":"success","login":"a"},{"state":"error","login":"b"}],"ghe.x":[{"state":"success","login":"c"}]}}'
    monkeypatch.setattr(onboard.shutil, "which", lambda _: "/usr/bin/gh")
    monkeypatch.setattr(onboard.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, payload, ""))
    assert onboard.gh_logins() == ["a"]


def test_gh_logins_empty_without_gh(monkeypatch):
    monkeypatch.setattr(onboard.shutil, "which", lambda _: None)
    assert onboard.gh_logins() == []


def test_client_snippets():
    assert json.loads(onboard.client_snippet("github_assistant", "cursor"))["mcpServers"]["github"]["args"] == [
        "quillmcp-ai", "run", "github_assistant",
    ]
    assert onboard.client_snippet("github_assistant", "claude-code") == "claude mcp add github -- uvx quillmcp-ai run github_assistant"
    with_env = onboard.client_snippet("jira_assistant", "claude-code", env={"ACME_JIRA_URL": "https://x y"})
    assert "-e 'ACME_JIRA_URL=https://x y'" in with_env
    vscode = onboard.client_snippet("jira_assistant", "vscode")
    assert '"type": "stdio"' in vscode and "insiders.vscode.dev/redirect/mcp/install?name=jira&config=" in vscode
    with pytest.raises(ValueError):
        onboard.client_snippet("jira_assistant", "nope")


def test_add_to_config_merges_backs_up_and_never_overwrites(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"mcpServers": {"keep": {"command": "x"}}, "theme": "dark"}))
    spec = onboard.server_spec("github_assistant")
    assert onboard.add_to_config(cfg, "github", spec) == "added"
    data = json.loads(cfg.read_text())
    assert data["theme"] == "dark" and "keep" in data["mcpServers"] and data["mcpServers"]["github"] == spec
    assert (tmp_path / "c.json.quillmcp.bak").is_file()
    assert onboard.add_to_config(cfg, "github", {"command": "other"}) == "exists"
    assert json.loads(cfg.read_text())["mcpServers"]["github"] == spec


def test_add_to_config_creates_a_missing_file(tmp_path):
    cfg = tmp_path / "new" / "mcp.json"
    assert onboard.add_to_config(cfg, "jira", onboard.server_spec("jira_assistant")) == "added"
    assert json.loads(cfg.read_text())["mcpServers"]["jira"]["command"] == "uvx"


def test_doctor_flags_a_missing_login_and_an_incomplete_jira_profile(monkeypatch):
    monkeypatch.setattr(onboard.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(onboard, "gh_logins", list)
    checks = onboard.run_checks({"ACME_JIRA_URL": "u"})
    failed = {c.label: c.hint for c in checks if c.status == "fail"}
    assert failed["gh is installed but not logged in"] == "run: gh auth login"
    assert "ACME_JIRA_USERNAME" in failed["Jira profile ACME is incomplete"]


def test_doctor_exit_code(monkeypatch, capsys):
    monkeypatch.setattr(onboard, "run_checks", lambda env=None: [onboard.Check("ok", "fine")])
    assert onboard.doctor() == 0
    monkeypatch.setattr(onboard, "run_checks", lambda env=None: [onboard.Check("fail", "bad", "fix it")])
    assert onboard.doctor() == 1
    assert "fix it" in capsys.readouterr().out


def test_doctor_does_not_copy_the_bundled_kit(tmp_path, monkeypatch):
    kit = tmp_path / "site" / "_kit"
    (kit / "servers" / "demo").mkdir(parents=True)
    monkeypatch.setenv("QUILLMCP_HOME", str(tmp_path / "home"))
    cli._workdir(kit / "servers" / "demo", create=False)
    assert not (tmp_path / "home").exists()


def test_setup_assume_yes_configures_github_and_is_idempotent(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg.json"
    monkeypatch.setattr(onboard.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(onboard, "gh_logins", lambda: ["solo"])
    monkeypatch.setattr(onboard, "warmup", lambda names: 0)
    assert onboard.setup(assume_yes=True, client="cursor", config_file=cfg, env={}) == 0
    assert "github" in json.loads(cfg.read_text())["mcpServers"]
    assert onboard.setup(assume_yes=True, client="cursor", config_file=cfg, env={}) == 0
    assert list(json.loads(cfg.read_text())["mcpServers"]) == ["github"]


def test_setup_takes_complete_jira_profiles_from_the_environment(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg.json"
    env = {"ACME_JIRA_URL": "u", "ACME_JIRA_USERNAME": "me", "ACME_JIRA_API_TOKEN": "t", "UNRELATED": "x"}
    monkeypatch.setattr(onboard.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(onboard, "gh_logins", list)
    monkeypatch.setattr(onboard, "warmup", lambda names: 0)
    assert onboard.setup(assume_yes=True, client="cursor", config_file=cfg, env=env) == 0
    jira_env = json.loads(cfg.read_text())["mcpServers"]["jira"]["env"]
    assert jira_env == {"ACME_JIRA_URL": "u", "ACME_JIRA_USERNAME": "me", "ACME_JIRA_API_TOKEN": "t"}


def test_setup_with_nothing_found_does_not_write_anything(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "cfg.json"
    monkeypatch.setattr(onboard.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(onboard, "gh_logins", list)
    assert onboard.setup(assume_yes=True, client="cursor", config_file=cfg, env={}) == 1
    assert not cfg.exists() and "quillmcp doctor" in capsys.readouterr().out


def test_config_subcommand_rejects_unknown_server(capsys):
    assert cli.main(["config", "nope"]) == 2
    assert "Unknown QuillMCP server" in capsys.readouterr().err
