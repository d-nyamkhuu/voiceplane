"""Redact credentials that appear in request URLs before uvicorn logs them (S7).

Carrier WebSocket and webhook URLs carry ``?token=...``. Uvicorn writes the path with its query
string to ``uvicorn.access`` (HTTP) and ``uvicorn.error`` (WebSocket ``[accepted]`` lines), so
the filter rewrites those records in place.
"""

from __future__ import annotations

import logging
import re
from typing import Any

_SECRET_QUERY_PARAMS = re.compile(
    r"(?i)([?&](?:token|access_token|api_key|apikey|key|secret|signature)=)[^&\s\"']*"
)
_REDACTED = r"\1[REDACTED]"


def redact_url_secrets(text: str) -> str:
    return _SECRET_QUERY_PARAMS.sub(_REDACTED, text)


def _redact_arg(arg: Any) -> Any:
    return redact_url_secrets(arg) if isinstance(arg, str) else arg


class QueryStringSecretFilter(logging.Filter):
    """Logging filter that redacts secret-bearing query parameters in msg and args."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_url_secrets(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_arg(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _redact_arg(v) for k, v in record.args.items()}
        return True


_LOGGERS = ("uvicorn.access", "uvicorn.error")


def install_query_string_redaction() -> None:
    """Attach the filter to uvicorn's loggers once (idempotent)."""
    for name in _LOGGERS:
        log = logging.getLogger(name)
        if not any(isinstance(f, QueryStringSecretFilter) for f in log.filters):
            log.addFilter(QueryStringSecretFilter())
