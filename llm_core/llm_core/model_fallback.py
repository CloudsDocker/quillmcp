"""Shared model-not-found detection and chat-capable fallback selection.

Single source of truth used by both ``llm_core.structured`` (sync JSON calls)
and ``portal_api.llm.providers`` (async streaming chat calls).
"""
from __future__ import annotations

from collections.abc import Sequence

NON_CHAT_MODEL_MARKERS: tuple[str, ...] = (
    "embed",
    "rerank",
    "bge-",
    "text-embedding",
    "nomic-embed",
)

MODEL_NOT_FOUND_NEEDLES: tuple[str, ...] = (
    "model_not_found",
    "model not found",
    "no such model",
    "could not find model",
    "failed to load model",
    "invalid model identifier",
    "specify a valid downloaded model",
)


def is_model_not_found_error(err: Exception | str) -> bool:
    """Return True if an exception or error string indicates a missing/unknown model."""
    msg = str(err).lower()
    if any(needle in msg for needle in MODEL_NOT_FOUND_NEEDLES):
        return True
    return "model" in msg and ("404" in msg or "not found" in msg or "does not exist" in msg)


def is_chat_capable_model(
    model_name: str,
    *,
    non_chat_markers: Sequence[str] = NON_CHAT_MODEL_MARKERS,
) -> bool:
    """Return True if ``model_name`` looks like a chat-capable model rather than embedding/rerank."""
    low = (model_name or "").strip().lower()
    if not low:
        return False
    return not any(marker in low for marker in non_chat_markers)


def select_fallback_model(
    requested: str,
    available: Sequence[str],
    preferred: Sequence[str] = (),
    *,
    non_chat_markers: Sequence[str] = NON_CHAT_MODEL_MARKERS,
) -> str | None:
    """Purely select an available chat-capable fallback model when ``requested`` is missing.

    Selection order:
    1. Exact (case-insensitive) match against ``preferred`` entries in order.
    2. Substring (case-insensitive) match against ``preferred`` entries in order.
    3. First deduplicated chat-capable model in ``available`` (excluding ``requested``).
    """
    req_norm = (requested or "").strip().lower()
    seen: set[str] = set()
    chat_candidates: list[str] = []
    for raw in available:
        name = (raw or "").strip()
        if not name:
            continue
        low = name.lower()
        if low == req_norm or low in seen:
            continue
        seen.add(low)
        if not is_chat_capable_model(name, non_chat_markers=non_chat_markers):
            continue
        chat_candidates.append(name)

    if not chat_candidates:
        return None

    for pref in preferred:
        pref_norm = (pref or "").strip().lower()
        if not pref_norm or pref_norm == req_norm:
            continue
        for cand in chat_candidates:
            if cand.lower() == pref_norm:
                return cand
        for cand in chat_candidates:
            if pref_norm in cand.lower():
                return cand

    return chat_candidates[0]
