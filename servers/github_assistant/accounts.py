"""Repo owner -> GitHub account, and running gh as exactly that account.

All owner/account mapping is loaded from environment variables so no tenant
or personal identity is hardcoded. An owner without a mapping is rejected,
never defaulted. Each account has its own GH_CONFIG_DIR, so nothing
machine-wide is switched and concurrent calls cannot interfere. When an account
has no isolated config dir yet, its token is read from the default gh login
(`gh auth token --user`) and passed to that one call as GH_TOKEN, which still
switches nothing.

Configuration env vars (all JSON):

    GH_OWNER_ACCOUNTS       {"<owner-lower>": "<gh-login>", ...}
    GH_ACCOUNT_ALIASES      {"<alias-lower>": "<gh-login>", ...}
    GH_OWNER_NORMALIZE      {"<short-owner-lower>": "<canonical-owner>", ...}
    GH_CHAT_FOR_ACCOUNT     {"<gh-login>": "<chat label>", ...}

Example:

    export GH_OWNER_ACCOUNTS='{"example-org": "alice", "acme-corp": "alice-work"}'
    export GH_ACCOUNT_ALIASES='{"example": "alice", "acme": "alice-work"}'
    export GH_OWNER_NORMALIZE='{"example": "example-org", "acme": "acme-corp"}'
"""

import json
import os
import subprocess
from pathlib import Path

from pydantic import Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AccountError(RuntimeError):
    pass


class _AccountsSettings(BaseSettings):
    """Account mapping loaded from env JSON.

    `pydantic-settings` parses each dict field from a JSON string in the matching
    env var, and raises on malformed input — replaces the hand-rolled
    _load_json_env + json.JSONDecodeError handling. All keys are lowercased
    because callers always look them up by `name.lower()`.
    """

    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    # Keys lowercased owners; values are the gh login exactly as GitHub spells
    # it — assert_identity compares to `gh api user --jq .login` and the value
    # also names the account's own GH_CONFIG_DIR.
    owner_accounts: dict[str, str] = Field(default_factory=dict, validation_alias="GH_OWNER_ACCOUNTS")
    # Alias (short name) -> work-account login.
    account_aliases: dict[str, str] = Field(default_factory=dict, validation_alias="GH_ACCOUNT_ALIASES")
    # Short owner name -> canonical owner (e.g. 'example' -> 'example-org').
    owner_normalize: dict[str, str] = Field(default_factory=dict, validation_alias="GH_OWNER_NORMALIZE")
    # Account login -> chat label used by the approval message flow.
    chat_for_account: dict[str, str] = Field(default_factory=dict, validation_alias="GH_CHAT_FOR_ACCOUNT")

    @field_validator("owner_accounts", "account_aliases", "owner_normalize", "chat_for_account", mode="before")
    @classmethod
    def _lowercase_keys(cls, value):
        if isinstance(value, dict):
            return {str(k).lower(): str(v) for k, v in value.items()}
        return value


try:
    _settings = _AccountsSettings()
except ValidationError as exc:
    raise AccountError(f"invalid GH_* env JSON: {exc}") from exc

OWNER_ACCOUNTS: dict[str, str] = _settings.owner_accounts
ACCOUNT_ALIASES: dict[str, str] = _settings.account_aliases
OWNER_NORMALIZE: dict[str, str] = _settings.owner_normalize
CHAT_FOR_ACCOUNT: dict[str, str] = _settings.chat_for_account

# The work accounts pipeline auto-adopt runs over: whatever the table maps to.
WORK_ACCOUNTS: tuple[str, ...] = tuple(sorted(set(OWNER_ACCOUNTS.values())))

GH_CONFIG_ROOT = Path(
    os.environ.get("GH_ASSISTANT_CONFIG_ROOT", Path.home() / ".github_assistant" / "gh")
)

_verified: set[str] = set()


def normalize_repo_name(repo: str) -> str:
    """Normalize common short owner aliases via GH_OWNER_NORMALIZE."""
    if "/" in repo:
        owner, rest = repo.split("/", 1)
        canonical = OWNER_NORMALIZE.get(owner.lower())
        if canonical:
            return f"{canonical}/{rest}"
    return repo


_discovered: list[str] | None = None


def discovered_logins() -> list[str]:
    """github.com logins that `gh` is already logged in as (cached; empty if gh is missing)."""
    global _discovered
    if _discovered is None:
        try:
            result = _run(["gh", "auth", "status", "--json", "hosts"], _ambient_env())
            hosts = json.loads(result.stdout or "{}").get("hosts", {})
            _discovered = [a["login"] for a in hosts.get("github.com", []) if a.get("state") == "success"]
        except (OSError, ValueError, subprocess.SubprocessError):
            _discovered = []
    return _discovered


def _discover_for_owner(owner: str) -> str | None:
    """Zero-config fallback. Only when unambiguous: one login, or a login that is the owner."""
    logins = discovered_logins()
    if len(logins) == 1:
        return logins[0]
    return next((login for login in logins if login.lower() == owner.lower()), None)


def _no_mapping_message(owner: str) -> str:
    logins = discovered_logins()
    if not logins:
        return f"no account mapping for {owner}, and gh is not logged in. Run: gh auth login"
    return (
        f"no account mapping for {owner}. gh is logged in as: {', '.join(logins)}. "
        f"Pick one with: export GH_OWNER_ACCOUNTS='{json.dumps({owner.lower(): logins[0]})}'"
    )


def account_for_repo(repo: str) -> str:
    repo_norm = normalize_repo_name(repo)
    owner = repo_norm.split("/", 1)[0]
    account = OWNER_ACCOUNTS.get(owner.lower()) or ACCOUNT_ALIASES.get(owner.lower()) or _discover_for_owner(owner)
    if account is None:
        raise AccountError(_no_mapping_message(owner))
    return account


def resolve_account(name: str) -> str:
    """An alias or a login -> a work account login."""
    key = name.strip().lower()
    account = ACCOUNT_ALIASES.get(key, key)
    if account in WORK_ACCOUNTS:
        return account
    known = {login.lower(): login for login in discovered_logins()}
    if account in known:
        return known[account]
    raise AccountError(f"unknown account {name!r}; use one of {', '.join(WORK_ACCOUNTS or tuple(known.values()))}")


def _isolated_login(account: str) -> Path | None:
    """The account's own config dir, or None when it has never been logged in there."""
    path = GH_CONFIG_ROOT / account
    return path if (path / "hosts.yml").exists() else None


def _is_known(account: str) -> bool:
    return account in WORK_ACCOUNTS or account in discovered_logins()


def config_dir(account: str) -> Path:
    if not _is_known(account):
        raise AccountError(f"{account} is not a pipeline account")
    path = _isolated_login(account)
    if path is None:
        raise AccountError(
            f"gh is not logged in for {account}; run once: "
            f"GH_CONFIG_DIR={GH_CONFIG_ROOT / account} gh auth login"
        )
    return path


def _run(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, env=env, timeout=120)


def _ambient_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}


def _default_login_token(account: str) -> str | None:
    """Token for `account` from the default gh login, without switching the active account."""
    result = _run(["gh", "auth", "token", "--hostname", "github.com", "--user", account], _ambient_env())
    token = result.stdout.strip()
    return token if result.returncode == 0 and token else None


def gh_as(account: str, *args: str) -> str:
    """Run gh as `account`: its isolated config dir if present, else its default-login token. Never a global switch."""
    env = _ambient_env()
    token = None
    if _is_known(account) and _isolated_login(account) is None:
        token = _default_login_token(account)
    if token:
        env["GH_TOKEN"] = token
    else:
        env["GH_CONFIG_DIR"] = str(config_dir(account))
    result = _run(["gh", *args], env)
    if result.returncode != 0:
        detail = result.stderr.strip()
        if token:
            detail = detail.replace(token, "***")
        raise RuntimeError(f"gh {' '.join(args)} failed: {detail}")
    return result.stdout


def assert_identity(account: str) -> None:
    """The config dir really is logged in as `account`. Checked once per process."""
    if account in _verified:
        return
    login = gh_as(account, "api", "user", "--jq", ".login").strip()
    if login != account:
        raise AccountError(f"config dir for {account} is logged in as {login!r}")
    _verified.add(account)


def gh_for_repo(repo: str, account: str, *args: str) -> str:
    """gh against `repo` as `account`; a repo/account mismatch is a hard error."""
    expected = account_for_repo(repo)
    if expected != account:
        raise AccountError(f"{repo} belongs to {expected}, refusing to run as {account}")
    assert_identity(account)
    return gh_as(account, *args)
