"""Configuration and profile management for Jira Assistant.

Multi-tenant / multi-profile setup is fully data-driven: each profile key
maps to environment variables ``{PREFIX}_JIRA_URL``, ``{PREFIX}_JIRA_USERNAME``,
``{PREFIX}_JIRA_API_TOKEN``, and ``{PREFIX}_JIRA_DEFAULT_PROJECT``.

Aliases, URL matching, and issue-key prefix detection are configurable through
``JIRA_PROFILE_ALIASES`` (JSON), ``JIRA_URL_MAPPING`` (JSON), and
``JIRA_KEY_PREFIX_PROFILES`` (JSON) env vars. If these are absent, no
org-specific defaults are applied — the assistant is truly tenant-agnostic.

Loads credentials from environment variables or ~/.config/jira-creds.sh.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class JiraProfileConfig:
    name: str
    display_name: str
    url: str
    username: str
    api_token: str
    default_project: str = ""
    for_you_url: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.url and self.username and self.api_token)

    @property
    def browse_url_prefix(self) -> str:
        return f"{self.url.rstrip('/')}/browse/"

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "url": self.url,
            "username": self.username,
            "is_configured": self.is_configured,
            "has_token": bool(self.api_token),
            "token_masked": (
                f"{self.api_token[:3]}...{self.api_token[-3:]}"
                if len(self.api_token) >= 6
                else ("***" if self.api_token else "")
            ),
            "default_project": self.default_project,
            "for_you_url": self.for_you_url,
        }


def _load_env_from_file(path: Path) -> dict[str, str]:
    """Parse shell export lines or key=value lines from a file."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
        for line in content.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" in line:
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip("\"'")
                values[key] = val
    except Exception:
        pass
    return values


def _get_combined_env() -> dict[str, str]:
    """Combine os.environ with fallback config files."""
    env = dict(os.environ)

    # Potential config files in priority order
    candidate_paths = [
        Path.home() / ".config" / "jira-creds.sh",
        Path.home() / ".jira-creds.sh",
        Path(__file__).resolve().parent.parent.parent / ".env",
    ]

    for p in candidate_paths:
        file_vars = _load_env_from_file(p)
        for k, v in file_vars.items():
            if k not in env or not env[k]:
                env[k] = v

    return env


from pydantic import TypeAdapter

# Single typed JSON parser reused by every mapping getter. Raises on malformed
# input — a misconfigured mapping silently returning empty used to produce
# "unknown profile" errors far from the actual cause.
_STR_STR_DICT = TypeAdapter(dict[str, str])


def _load_json_mapping(env: dict[str, str], key: str) -> dict[str, str]:
    raw = (env.get(key) or "").strip()
    if not raw:
        return {}
    return _STR_STR_DICT.validate_json(raw)


def _profile_aliases(env: dict[str, str]) -> dict[str, str]:
    """Alias -> canonical profile key. Loaded from JIRA_PROFILE_ALIASES JSON env var."""
    return _load_json_mapping(env, "JIRA_PROFILE_ALIASES")


def _url_mapping(env: dict[str, str]) -> dict[str, str]:
    """URL substring -> canonical profile key. Loaded from JIRA_URL_MAPPING JSON env var."""
    return _load_json_mapping(env, "JIRA_URL_MAPPING")


def _key_prefix_profiles(env: dict[str, str]) -> dict[str, str]:
    """Issue key lowercase prefix -> canonical profile key. Loaded from JIRA_KEY_PREFIX_PROFILES JSON env var."""
    return _load_json_mapping(env, "JIRA_KEY_PREFIX_PROFILES")


def _known_profile_keys(env: dict[str, str]) -> set[str]:
    """Discover profile keys from env vars: any {PREFIX}_JIRA_URL env var."""
    keys: set[str] = set()
    for name in env:
        match = re.match(r"^([A-Z0-9]+)_JIRA_URL$", name)
        if match:
            keys.add(match.group(1).lower())
    # Also collect from aliases' values and url_mapping values
    keys.update(_profile_aliases(env).values())
    keys.update(_url_mapping(env).values())
    keys.update(_key_prefix_profiles(env).values())
    return keys


def resolve_profile_name(target: str | None = None) -> str:
    """Resolve a profile name, alias, or URL to a canonical profile key.

    The default profile comes from the ``DEFAULT_JIRA_PROFILE`` env var.
    """
    combined = _get_combined_env()
    default_p = combined.get("DEFAULT_JIRA_PROFILE", "").strip().lower()

    if not target or not target.strip():
        return default_p

    target_str = target.strip().lower()

    # URL matching (customizable via JIRA_URL_MAPPING)
    url_map = _url_mapping(combined)
    for url_fragment, profile_key in url_map.items():
        if url_fragment.lower() in target_str:
            return profile_key.lower()

    # Alias matching (customizable via JIRA_PROFILE_ALIASES)
    aliases = _profile_aliases(combined)
    if target_str in aliases:
        return aliases[target_str].lower()

    # Issue key prefix detection (customizable via JIRA_KEY_PREFIX_PROFILES)
    if "-" in target_str:
        prefix = target_str.split("-", 1)[0].lower()
        prefix_map = _key_prefix_profiles(combined)
        if prefix in prefix_map:
            return prefix_map[prefix].lower()

    # Pure numeric ID or unknown issue key -> fallback to default profile
    if target_str.isdigit() or target_str.startswith("#") or "-" in target_str:
        return default_p

    return target_str


def get_profile(name_or_url: str | None = None) -> JiraProfileConfig:
    """Retrieve JiraProfileConfig for the specified profile name or Jira URL.

    All profile config is driven from ``{PREFIX}_JIRA_*`` environment variables.
    There are no hardcoded tenant-specific defaults.
    """
    canonical = resolve_profile_name(name_or_url)
    env = _get_combined_env()

    prefix = canonical.upper()
    url = env.get(f"{prefix}_JIRA_URL", "").rstrip("/")
    username = env.get(f"{prefix}_JIRA_USERNAME", "")
    token = env.get(f"{prefix}_JIRA_API_TOKEN", "")
    default_proj = env.get(f"{prefix}_JIRA_DEFAULT_PROJECT", "")
    for_you = f"{url}/jira/for-you" if url else ""

    # Display name: prefer explicit env, else capitalize the key
    display_name = env.get(f"{prefix}_JIRA_DISPLAY_NAME") or canonical.capitalize()

    return JiraProfileConfig(
        name=canonical,
        display_name=display_name,
        url=url,
        username=username,
        api_token=token,
        default_project=default_proj,
        for_you_url=for_you,
    )


def list_configured_profiles() -> list[dict[str, Any]]:
    """List all discovered profiles (from env vars and alias/url mappings)."""
    env = _get_combined_env()
    keys = sorted(_known_profile_keys(env))
    results = []
    for p in keys:
        cfg = get_profile(p)
        results.append(cfg.to_safe_dict())
    return results
