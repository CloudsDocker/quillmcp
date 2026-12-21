"""One .env for every MCP server and client, plus the per-process endpoint
resolution a single static value cannot express.

Each server used to ship its own .env, so the same credential lived in several
files and drifted between them. Worse, `OPENAI_MODEL` meant two different things
depending on who read it: a chat model in job_tracker and output-learn-agent, an
embedding model in gdocs_extract. Everything now lives in `ai/mcp/.env`, read
through `load_env()`, and the embedding model has its own `OPENAI_EMBED_MODEL`.

`structured_config_from_env()` replaces the three hand-copied `_config()`
builders that each mapped the same variables onto a `StructuredConfig`.
"""
from __future__ import annotations

import functools
import http.client
import os
import socket
import struct
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

from dotenv import load_dotenv

from .structured import DEFAULT_LMSTUDIO_MODEL, StructuredConfig

__all__ = [
    "ENV_PATH",
    "MCP_ROOT",
    "load_env",
    "ollama_base_url",
    "resolve_lmstudio_base_url",
    "structured_config_from_env",
]

# llm_core/llm_core/env.py -> llm_core/llm_core -> llm_core -> ai/mcp
MCP_ROOT = Path(__file__).resolve().parents[2]
ENV_PATH = MCP_ROOT / ".env"

# LM Studio sits at a different address depending on where the caller runs: the
# Windows host as seen from WSL, a Tailscale peer, or the local machine. Probed
# in order, cheapest-to-reach first. Setting LMSTUDIO_BASE_URL skips the probe.
DEFAULT_LMSTUDIO_CANDIDATES = (
    "http://localhost:1234/v1",
    "http://172.25.64.1:1234/v1",
    "http://192.0.2.10:1234/v1",
)
_PROBE_TIMEOUT = 1.0
_PROC_NET_ROUTE = "/proc/net/route"

_loaded = False


def load_env(override: bool = True) -> Path | None:
    """Load the shared `ai/mcp/.env` once per process; return it, or None if absent.

    `override=True` matches what gdocs_extract and output-learn-agent already did:
    the file is the source of truth, so a stale shell or machine-level variable
    cannot quietly win over it.
    """
    global _loaded
    if _loaded:
        return ENV_PATH if ENV_PATH.is_file() else None
    _loaded = True
    if not ENV_PATH.is_file():
        return None
    load_dotenv(dotenv_path=ENV_PATH, override=override)
    return ENV_PATH


def _wsl_host_gateway() -> str | None:
    """The default route's gateway: the Windows host when running under WSL2."""
    try:
        with open(_PROC_NET_ROUTE) as table:
            next(table)  # header row
            for line in table:
                fields = line.split()
                if fields[1] == "00000000":
                    # Gateway is a little-endian hex IPv4 address.
                    return socket.inet_ntoa(struct.pack("<I", int(fields[2], 16)))
    except Exception:
        return None
    return None


def _probe_status(url: str) -> int | None:
    """HTTP status of GET {url}/models, or None if no HTTP answer came back.

    Never raises. A candidate is a guess - under mirrored networking the
    dynamic gateway is the home router, and whatever answers on that port may
    not speak HTTP at all. http.client raises BadStatusLine for that, which is
    not an OSError, so it needs naming explicitly: letting it out would turn a
    bad guess into a crash in every consumer of this library.
    """
    # Bypass HTTP(S)_PROXY: LAN and Tailscale addresses must be probed directly.
    opener = urlrequest.build_opener(urlrequest.ProxyHandler({}))
    try:
        with opener.open(f"{url.rstrip('/')}/models", timeout=_PROBE_TIMEOUT) as response:
            return response.status
    except urlerror.HTTPError as exc:
        return exc.code
    except (OSError, ValueError, http.client.HTTPException):
        return None


def _reachable(url: str) -> bool:
    # 401/403: auth-protected LM Studio answers that way, which still proves it is there.
    return _probe_status(url) in (200, 401, 403)


def _default_candidates() -> tuple[str, ...]:
    gateway = _wsl_host_gateway()
    dynamic = (f"http://{gateway}:1234/v1",) if gateway else ()
    return (DEFAULT_LMSTUDIO_CANDIDATES[0], *dynamic, *DEFAULT_LMSTUDIO_CANDIDATES[1:])


@functools.lru_cache(maxsize=1)
def resolve_lmstudio_base_url() -> str:
    """The first LM Studio endpoint that accepts a connection.

    An explicit LMSTUDIO_BASE_URL wins outright. Otherwise walk the candidates
    (LMSTUDIO_BASE_URL_CANDIDATES, comma-separated, else the built-in list) and
    take the first that answers. If none do, return the first candidate anyway so
    the failure surfaces from the real call, with a real error, rather than here.
    """
    explicit = os.environ.get("LMSTUDIO_BASE_URL")
    if explicit:
        return explicit
    raw = os.environ.get("LMSTUDIO_BASE_URL_CANDIDATES", "")
    candidates = [c.strip() for c in raw.split(",") if c.strip()] or list(
        _default_candidates()
    )
    for url in candidates:
        if _reachable(url):
            return url
    return candidates[0]


def ollama_base_url() -> str:
    """OLLAMA_BASE_URL, falling back to the OLLAMA_HOST name the Ollama CLI uses."""
    return (
        os.environ.get("OLLAMA_BASE_URL")
        or os.environ.get("OLLAMA_HOST")
        or "http://localhost:11434"
    )


def structured_config_from_env(**overrides) -> StructuredConfig:
    """Build a StructuredConfig from the shared .env.

    Keyword overrides are applied last, for the few places that need a different
    value than the environment carries (post_publisher's longer drafting timeout,
    or a per-call model chosen by an MCP tool argument).
    """
    load_env()
    config = StructuredConfig(
        gemini_api_key=os.environ.get("GEMINI_API_KEY"),
        openai_api_key=os.environ.get("OPENAI_API_KEY"),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY"),
        openai_base_url=os.environ.get("OPENAI_BASE_URL"),
        lm_studio_base_url=resolve_lmstudio_base_url(),
        lm_studio_api_key=os.environ.get("LMSTUDIO_API_KEY", "lm-studio"),
        ollama_base_url=ollama_base_url(),
        ollama_num_ctx=int(os.environ.get("OLLAMA_NUM_CTX", "32768")),
        timeout=float(os.environ.get("LLM_TIMEOUT", "180.0")),
        gemini_model=os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"),
        openai_model=os.environ.get("OPENAI_MODEL", "gpt-4o"),
        anthropic_model=os.environ.get("ANTHROPIC_MODEL"),
        ollama_model=os.environ.get("OLLAMA_MODEL"),
        lm_studio_model=os.environ.get("LMSTUDIO_MODEL", DEFAULT_LMSTUDIO_MODEL),
    )
    for name, value in overrides.items():
        if not hasattr(config, name):
            raise TypeError(f"StructuredConfig has no field {name!r}")
        setattr(config, name, value)
    return config
