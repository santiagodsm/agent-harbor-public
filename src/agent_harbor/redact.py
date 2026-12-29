"""Log redaction: secrets never reach a log file, not even inside a traceback.

A logging.Filter only sees record.msg/args; the traceback text is produced later by the
Formatter, so a secret inside an exception message (e.g. a Telegram URL with the bot token in
an httpx error) slipped through. RedactingFormatter redacts the FINAL formatted string, which
includes the message, exc_text and stack_info.
"""

from __future__ import annotations

import logging
import re

REDACTED = "[REDACTED]"
# Telegram bot tokens look like <digits>:<35 url-safe chars>; redact them even if not configured.
_TELEGRAM_TOKEN = re.compile(r"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{30,}")


class RedactingFormatter(logging.Formatter):
    def __init__(self, secrets: list[str], fmt: str | None = None, datefmt: str | None = None):
        super().__init__(fmt, datefmt)
        # longest first so a secret that contains another is replaced whole
        self.secrets = sorted({s for s in secrets if s and len(s) >= 8}, key=len, reverse=True)

    def redact(self, text: str) -> str:
        for s in self.secrets:
            if s in text:
                text = text.replace(s, REDACTED)
        return _TELEGRAM_TOKEN.sub(REDACTED, text)

    def format(self, record: logging.LogRecord) -> str:
        return self.redact(super().format(record))


DEFAULT_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
