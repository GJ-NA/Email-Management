"""Gunicorn production configuration with access-log token redaction."""

from __future__ import annotations

import os
import re
try:
    from gunicorn.glogging import Logger as GunicornLogger
except ImportError:  # pragma: no cover - allows importing helper on Windows without gunicorn
    class GunicornLogger:  # type: ignore[no-redef]
        def atoms(self, resp, req, environ, request_time):
            return {}


_SENSITIVE_QUERY_RE = re.compile(
    r"(?i)((?:^|[?&])(?:api_key|apikey|verify_token|token|password|secret)=)([^&#\s]+)"
)
_SENSITIVE_PATH_RE = re.compile(
    r"(/(?:api/)?share/email/|/extension-login/|/api/accounts/refresh-(?:selected-)?stream/)([^/?#\s]+)"
)


def redact_access_log_target(value: str) -> str:
    text = str(value or "")
    text = _SENSITIVE_PATH_RE.sub(r"\1[REDACTED]", text)
    text = _SENSITIVE_QUERY_RE.sub(r"\1[REDACTED]", text)
    return text


class RedactingAccessLogger(GunicornLogger):
    """Mask bearer tokens, share links, and query secrets before writing access logs."""

    def atoms(self, resp, req, environ, request_time):
        atoms = super().atoms(resp, req, environ, request_time)
        for key in ("r", "U", "q", "f"):
            if key in atoms and isinstance(atoms[key], str):
                atoms[key] = redact_access_log_target(atoms[key])
        return atoms


bind = f"0.0.0.0:{os.getenv('PORT', '5000')}"
worker_class = "gthread"
workers = 1
threads = int(os.getenv("GUNICORN_THREADS", "4") or "4")
timeout = int(os.getenv("GUNICORN_TIMEOUT", "300") or "300")
graceful_timeout = 30
accesslog = "-"
errorlog = "-"
capture_output = True
logger_class = RedactingAccessLogger
