import logging
import re
import telegramify_markdown

logger = logging.getLogger(__name__)

# Full Telegram MarkdownV2 reserved characters:
# _ * [ ] ( ) ~ ` > # + - = | { } . ! \
_V2_SPECIALS = re.compile(r"([_*\[\]()~`>#+\-=|{}.!\\])")


def _escape_v2(text: str) -> str:
    """Manually escape the full Telegram MarkdownV2 reserved character set."""
    return _V2_SPECIALS.sub(r"\\\1", text)


def _render(text: str) -> str:
    """Render CommonMark text as Telegram MarkdownV2."""
    return telegramify_markdown.markdownify(text)


def to_markdown_v2(text: str | None) -> str:
    """Normalize CommonMark (incl. broken/LLM output) into valid Telegram MarkdownV2.

    Fail-safe: on any library error, return a fully V2-escaped version of the raw text.
    Falsy or non-string input returns "".
    """
    if not isinstance(text, str) or not text:
        return ""
    try:
        return _render(text)
    except Exception as exc:
        logger.debug("tg_markdown render failed, falling back to raw escape: %s", exc)
        return _escape_v2(text)
