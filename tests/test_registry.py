"""Unit tests for :mod:`quillmcp.registry` server discovery."""

from __future__ import annotations

import pytest

from quillmcp import list_servers, server_dir


def test_list_and_resolve_bundled_servers():
    servers = list_servers()
    assert servers == [
        "airflow-snowflake",
        "calendar_assistant",
        "data_ops",
        "github_assistant",
        "jira_assistant",
    ]
    for name in servers:
        path = server_dir(name)
        assert (path / "pyproject.toml").is_file()


def test_unknown_server_raises_key_error():
    with pytest.raises(KeyError, match="Unknown QuillMCP server"):
        server_dir("does-not-exist")
