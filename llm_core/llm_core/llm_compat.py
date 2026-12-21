"""Provider quirks that cannot be predicted from a model name.

Newer OpenAI reasoning models reject a custom sampling temperature outright:

    400 - {'error': {'message': "Unsupported value: 'temperature' does not support 0.9 with
    this model. Only the default (1) value is supported.", 'param': 'temperature',
    'code': 'unsupported_value'}}

Which models behave this way is not derivable from the name and changes with every release,
so this module deliberately keeps no list of them. It sends the parameter; if the provider
objects, it remembers that model and retries without it. The rejection is a 400 raised before
any generation happens, so a probe burns no tokens, and the approach works for models that do
not exist yet.

What is learned is written to the same cache file the TUI keeps its model listings in, so the
probe is paid once per model rather than once per run — and it expires (see QUIRK_TTL), so a
model that later gains temperature support is not pinned to the default forever.
"""
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

# The same file blogs_client.py caches model listings in, found the same way: this runs in the
# MCP server process, which the client spawns with its own environment, so agreeing on the env
# var and the default path is enough to land on one file without threading a path through the
# protocol. Quirks live under their own top-level key, so neither writer disturbs the other.
QUIRK_CACHE_PATH = Path(
    os.environ.get("BLOG_MODEL_CACHE") or Path.home() / ".cache" / "blogs-client" / "models.json"
)
_QUIRK_KEY = "_quirks"

# Learned quirks are remembered, but not forever: if a provider later allows a custom
# temperature on a model, an eternal note would silently keep the blog pinned to the default
# temperature — losing the 0.85-for-drafting / 0.2-for-review control with nothing to show for
# it. Re-probing costs one rejected 400 per model per month.
QUIRK_TTL = timedelta(days=30)

_REJECTS_TEMPERATURE: set[str] = set()
_LOADED = False


def _is_temperature_rejection(exc: Exception) -> bool:
    """True only when the provider refused the temperature parameter specifically.

    Anything else — a bad key, a missing model, no credits, a rate limit — must keep
    propagating, or retrying strips a parameter to 'fix' an unrelated failure and reports a
    misleading error."""
    if getattr(exc, "param", None) == "temperature":
        return True
    body = getattr(exc, "body", None)
    if isinstance(body, dict) and body.get("param") == "temperature":
        return True
    # The raw-HTTP fallback path raises an untyped error, so the message is all there is.
    text = str(exc)
    return "'temperature'" in text and "does not support" in text


def _load_quirks() -> None:
    """Read remembered rejections once per process. A missing, unreadable or half-written
    file just means nothing is known yet — never a startup failure."""
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    try:
        learned = json.loads(QUIRK_CACHE_PATH.read_text(encoding="utf-8"))[_QUIRK_KEY]["rejects_temperature"]
        cutoff = datetime.now() - QUIRK_TTL
        _REJECTS_TEMPERATURE.update(
            model for model, learned_at in learned.items()
            if datetime.fromisoformat(learned_at) > cutoff
        )
        if _REJECTS_TEMPERATURE:
            logger.info(f"models known to reject a custom temperature: {sorted(_REJECTS_TEMPERATURE)}")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        logger.debug(f"no usable temperature quirks on disk: {e}")


def _save_quirk(model: str) -> None:
    """Merge one learned rejection into the shared cache file, without disturbing the model
    listings the client keeps in the same file. Never fatal — the in-memory set already works
    for this process, persistence is only an optimisation for the next one."""
    try:
        cache = {}
        if QUIRK_CACHE_PATH.is_file():
            try:
                cache = json.loads(QUIRK_CACHE_PATH.read_text(encoding="utf-8"))
            except ValueError:
                cache = {}
        quirks = cache.setdefault(_QUIRK_KEY, {}).setdefault("rejects_temperature", {})
        quirks[model] = datetime.now().isoformat(timespec="seconds")

        # Two processes write this file, so swap it in atomically: os.replace() is atomic on
        # POSIX, meaning a reader sees either the whole old file or the whole new one, and an
        # interrupted write here can never shred the client's cached model listings.
        QUIRK_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = QUIRK_CACHE_PATH.with_name(f"{QUIRK_CACHE_PATH.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, QUIRK_CACHE_PATH)
    except OSError as e:
        logger.debug(f"could not persist temperature quirk for {model}: {e}")


def rejects_temperature(model: str) -> bool:
    """Whether `model` is known — from this process or a previous one — to refuse a custom
    temperature."""
    _load_quirks()
    return model in _REJECTS_TEMPERATURE


def note_temperature_rejection(model: str) -> None:
    _load_quirks()
    _REJECTS_TEMPERATURE.add(model)
    _save_quirk(model)
    logger.info(f"{model} only supports its default temperature; omitting it from now on.")


def chat_completion(client, **kwargs):
    """`client.chat.completions.create(**kwargs)`, dropping `temperature` if the model
    refuses it — pre-emptively once learned, otherwise on the first rejection."""
    model = kwargs.get("model", "")
    if rejects_temperature(model):
        kwargs.pop("temperature", None)

    try:
        return client.chat.completions.create(**kwargs)
    except Exception as exc:
        msg = str(exc).lower()
        if "reasoning_effort" in kwargs and "reasoning_effort" in msg:
            kwargs.pop("reasoning_effort")
            return chat_completion(client, **kwargs)
        if "temperature" not in kwargs or not _is_temperature_rejection(exc):
            raise
        note_temperature_rejection(model)
        kwargs.pop("temperature")
        return client.chat.completions.create(**kwargs)
