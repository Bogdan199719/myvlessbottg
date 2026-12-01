"""Logging redaction for URL credentials and subscription material."""

from __future__ import annotations

import logging
import re


_HTTP_URL = re.compile(
    r"(?P<scheme>https?://)(?:[^/\s'\"<>?#]*@)?"
    r"(?P<authority>[^/\s'\"<>?#@]+)(?P<tail>[/#?][^\s'\"<>]*)?",
    re.IGNORECASE,
)
_PRIVATE_PATH = re.compile(
    r"(?P<route>/(?:sub|happ|incy|cryptobot-webhook)/)[^\s'\"<>]+",
    re.IGNORECASE,
)
_RELATIVE_HTTP_URL = re.compile(
    r"(?P<label>\bwith url:\s*)/[^\s'\"<>]+", re.IGNORECASE,
)
_TELEGRAM_BOT_TOKEN = re.compile(r"\b[0-9]{5,}:[a-zA-Z0-9_-]{20,}\b")
_PRIVATE_SCHEME = re.compile(
    r"(?P<scheme>\b(?:vless|vmess|trojan|ss|ssr|happ|incy|tg)://)[^\s'\"<>]+",
    re.IGNORECASE,
)


def _redact_http_url(match: re.Match[str]) -> str:
    origin = match["scheme"] + match["authority"]
    return origin + "/<redacted>" if match["tail"] or origin != match[0] else origin


def redact_log_text(text: str) -> str:
    text = _PRIVATE_SCHEME.sub(r"\g<scheme><redacted>", text)
    text = _HTTP_URL.sub(_redact_http_url, text)
    text = _RELATIVE_HTTP_URL.sub(r"\g<label>/<redacted>", text)
    text = _PRIVATE_PATH.sub(r"\g<route><redacted>", text)
    return _TELEGRAM_BOT_TOKEN.sub("<redacted>", text)


class SensitiveUrlFilter(logging.Filter):
    """Hide URL secrets in the message before passing it on."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = redact_log_text(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


class SensitiveUrlFormatter(logging.Formatter):
    """Also redact exception and stack text appended by logging.Formatter."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_log_text(super().format(record))


def configure_private_logging() -> None:
    logging.basicConfig(level=logging.INFO)
    formatter = SensitiveUrlFormatter(
        "%(asctime)s - [%(levelname)s] - %(name)s - "
        "(%(filename)s).%(funcName)s(%(lineno)d) - %(message)s"
    )
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
