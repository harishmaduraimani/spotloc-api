from __future__ import annotations

import contextvars
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

request_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
job_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar("job_id", default=None)
user_id_ctx: contextvars.ContextVar[str | None] = contextvars.ContextVar("user_id", default=None)

_REDACT_PATTERNS = [
    re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/-]+=*", re.IGNORECASE),
    re.compile(r"(x-goog-api-key[\"':=\s]+)[^\s,\"'}]+", re.IGNORECASE),
    re.compile(r"(apify_api_[A-Za-z0-9_-]+)", re.IGNORECASE),
    re.compile(r"(AIza[0-9A-Za-z\-_]{20,})"),
    re.compile(r"((?:password|token|secret|api_key|refresh_token)[\"']?\s*[:=]\s*[\"']?)([^\"'\s,}]+)", re.IGNORECASE),
]


def redact_secrets(text: str) -> str:
    """Scrub tokens, API keys, and credentials before writing to logs."""
    result = text
    for idx, pattern in enumerate(_REDACT_PATTERNS):
        if idx in (2, 3):
            result = pattern.sub("[REDACTED]", result)
        else:
            result = pattern.sub(r"\1[REDACTED]", result)
    return result


class JsonLogFormatter(logging.Formatter):
    """Structured JSON log formatter with correlation IDs and secret redaction."""

    def format(self, record: logging.LogRecord) -> str:
        message = redact_secrets(record.getMessage())
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": message,
        }
        req_id = request_id_ctx.get()
        if req_id:
            payload["request_id"] = req_id
        j_id = job_id_ctx.get()
        if j_id:
            payload["job_id"] = j_id
        u_id = user_id_ctx.get()
        if u_id:
            payload["user_id"] = u_id

        extra_fields = getattr(record, "extra_fields", None)
        if isinstance(extra_fields, dict):
            for k, v in extra_fields.items():
                payload[k] = redact_secrets(v) if isinstance(v, str) else v

        if record.exc_info:
            payload["exception"] = redact_secrets(self.formatException(record.exc_info))

        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    root.setLevel(level)
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter())
    root.handlers = [handler]
    # Keep third-party noisy loggers calm
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
