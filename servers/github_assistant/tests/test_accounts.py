import subprocess

import pytest

import accounts
from accounts import AccountError


@pytest.fixture
def gh_root(tmp_path, monkeypatch):
    for user in accounts.WORK_ACCOUNTS:
        (tmp_path / user).mkdir()
        (tmp_path / user / "hosts.yml").write_text("github.com: {}\n")
    monkeypatch.setattr(accounts, "GH_CONFIG_ROOT", tmp_path)
    monkeypatch.setattr(accounts, "_verified", set())
    return tmp_path


def fake_runner(calls, login_for):
    def run(args, env):
        calls.append((args, env))
        account = env["GH_CONFIG_DIR"].rsplit("/", 1)[-1]
        out = login_for.get(account, account) + "\n" if args[1:3] == ["api", "user"] else "ok"
        return subprocess.CompletedProcess(args, 0, out, "")
    return run


def test_known_owners_resolve():
    assert accounts.account_for_repo("alpha-corp/widget-service") == "alice"
    assert accounts.account_for_repo("beta-group/dags") == "bob"
    assert accounts.account_for_repo("bob/scratch") == "bob"
    assert accounts.account_for_repo("Alpha-Corp/x") == "alice"


def test_short_owner_aliases_normalize_and_resolve():
    assert accounts.normalize_repo_name("alpha/widget-service") == "alpha-corp/widget-service"
    assert accounts.normalize_repo_name("beta/airflow") == "beta-group/airflow"
    assert accounts.account_for_repo("alpha/widget-service") == "alice"
    assert accounts.account_for_repo("beta/airflow") == "bob"


def test_unknown_owner_fails_closed():
    with pytest.raises(AccountError, match="no account mapping for someone-else"):
        accounts.account_for_repo("someone-else/x")


def test_personal_owner_resolves_with_githubs_own_casing():
    """A personal account keeps its exact GitHub casing, because
    assert_identity string-compares it to the logged-in login."""
    assert accounts.account_for_repo("personal-user/notes") == "personal-user"
    assert accounts.account_for_repo("Personal-User/x") == "personal-user"


def test_resolve_account_aliases():
    assert accounts.resolve_account("Alpha") == "alice"
    assert accounts.resolve_account("b") == "bob"
    assert accounts.resolve_account("personal-user") == "personal-user"
    assert accounts.resolve_account("personal") == "personal-user"
    with pytest.raises(AccountError):
        accounts.resolve_account("nobody")


def test_gh_as_uses_own_config_dir_and_strips_pat(gh_root, monkeypatch):
    calls = []
    monkeypatch.setattr(accounts, "_run", fake_runner(calls, {}))
    monkeypatch.setenv("GITHUB_TOKEN", "pat")
    monkeypatch.setenv("GH_TOKEN", "pat")
    accounts.gh_as("alice", "pr", "list")
    args, env = calls[0]
    assert env["GH_CONFIG_DIR"] == str(gh_root / "alice")
    assert "GITHUB_TOKEN" not in env and "GH_TOKEN" not in env


def test_gh_for_repo_refuses_wrong_account_before_running(gh_root, monkeypatch):
    calls = []
    monkeypatch.setattr(accounts, "_run", fake_runner(calls, {}))
    with pytest.raises(AccountError, match="belongs to alice"):
        accounts.gh_for_repo("alpha-corp/x", "bob", "pr", "merge", "1")
    assert calls == []


def test_identity_mismatch_is_a_hard_error(gh_root, monkeypatch):
    calls = []
    # The alice config dir is (wrongly) logged in as bob.
    monkeypatch.setattr(accounts, "_run", fake_runner(calls, {"alice": "bob"}))
    with pytest.raises(AccountError, match="logged in as 'bob'"):
        accounts.gh_for_repo("alpha-corp/x", "alice", "pr", "merge", "1")
    assert all(c[0][1:3] == ["api", "user"] for c in calls)  # the merge never ran


def test_never_switches_globally(gh_root, monkeypatch):
    calls = []
    monkeypatch.setattr(accounts, "_run", fake_runner(calls, {}))
    accounts.gh_for_repo("alpha-corp/x", "alice", "pr", "view", "1")
    accounts.gh_for_repo("beta-group/y", "bob", "pr", "view", "2")
    assert not any("switch" in c[0] for c in calls)


def test_missing_login_names_the_fix(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "GH_CONFIG_ROOT", tmp_path)
    with pytest.raises(AccountError, match="gh auth login"):
        accounts.config_dir("alice")


@pytest.fixture
def empty_root(tmp_path, monkeypatch):
    """No isolated config dirs: the accounts exist only in the default gh login."""
    monkeypatch.setattr(accounts, "GH_CONFIG_ROOT", tmp_path)
    monkeypatch.setattr(accounts, "_verified", set())
    return tmp_path


def token_runner(calls, tokens, login_for=None):
    """Fake `gh`: answers `auth token --user X` and `api user`, records every call."""
    login_for = login_for or {}

    def run(args, env):
        calls.append((args, env))
        if args[1:3] == ["auth", "token"]:
            user = args[args.index("--user") + 1]
            if user in tokens:
                return subprocess.CompletedProcess(args, 0, tokens[user] + "\n", "")
            return subprocess.CompletedProcess(args, 1, "", "no token found")
        if args[1:3] == ["api", "user"]:
            by_token = {v: k for k, v in tokens.items()}
            who = login_for.get(env.get("GH_TOKEN", ""), by_token.get(env.get("GH_TOKEN", ""), ""))
            return subprocess.CompletedProcess(args, 0, who + "\n", "")
        return subprocess.CompletedProcess(args, 0, "ok", "")

    return run


def test_falls_back_to_default_gh_token_without_switching(empty_root, monkeypatch):
    calls = []
    monkeypatch.setattr(accounts, "_run", token_runner(calls, {"alice": "tok-alice"}))
    monkeypatch.setenv("GH_TOKEN", "ambient-pat")
    accounts.gh_as("alice", "pr", "list")
    pr_args, pr_env = calls[-1]
    assert pr_args == ["gh", "pr", "list"]
    assert pr_env["GH_TOKEN"] == "tok-alice"
    assert "GH_CONFIG_DIR" not in pr_env
    assert not any("switch" in c[0] for c in calls)


def test_isolated_dir_wins_over_default_login(gh_root, monkeypatch):
    calls = []
    monkeypatch.setattr(accounts, "_run", fake_runner(calls, {}))
    accounts.gh_as("alice", "pr", "list")
    assert all(c[0][1:3] != ["auth", "token"] for c in calls)
    assert calls[0][1]["GH_CONFIG_DIR"] == str(gh_root / "alice")


def test_fallback_token_is_identity_checked(empty_root, monkeypatch):
    calls = []
    # The default login's "alice" token actually belongs to bob.
    monkeypatch.setattr(
        accounts, "_run", token_runner(calls, {"alice": "tok-alice"}, login_for={"tok-alice": "bob"})
    )
    with pytest.raises(AccountError, match="logged in as 'bob'"):
        accounts.gh_for_repo("alpha-corp/x", "alice", "pr", "merge", "1")
    assert not any(c[0][1:3] == ["pr", "merge"] for c in calls)


def test_missing_everywhere_names_both_fixes(empty_root, monkeypatch):
    calls = []
    monkeypatch.setattr(accounts, "_run", token_runner(calls, {}))
    with pytest.raises(AccountError) as exc:
        accounts.gh_as("alice", "pr", "list")
    msg = str(exc.value)
    assert "gh auth login" in msg
    assert "tok" not in msg


def test_fallback_token_never_leaks_into_errors(empty_root, monkeypatch):
    def run(args, env):
        if args[1:3] == ["auth", "token"]:
            return subprocess.CompletedProcess(args, 0, "SECRET-TOKEN\n", "")
        return subprocess.CompletedProcess(args, 1, "", "boom SECRET-TOKEN")

    monkeypatch.setattr(accounts, "_run", run)
    with pytest.raises(RuntimeError) as exc:
        accounts.gh_as("alice", "pr", "list")
    assert "SECRET-TOKEN" not in str(exc.value)
