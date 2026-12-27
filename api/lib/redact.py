"""Secret redaction: keep DATABASE_URL, API keys and tokens out of logs and
settings-validation errors."""
from __future__ import annotations

import logging
import os
import re

_SECRET_NAME = re.compile(r"(SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY|SERVICE_KEY|DATABASE_URL|PRIVATE_KEY|CREDENTIAL)", re.I)
_PATTERNS = [
    (re.compile(r"([a-z][a-z0-9+.\-]*://)([^/\s:@]+):([^@\s/]+)@", re.I), r"\1\2:***@"),   # scheme://user:pass@
    (re.compile(r"((?:input_value|value)\s*=\s*)(['\"]).*?\2", re.I), r"\1'***'"),            # pydantic input_value='...'
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}"), "***JWT***"),
    (re.compile(r"\b(sk|pk|rk|ghp|gho|github_pat|xox[abp]|re|key)[-_][A-Za-z0-9_\-]{16,}"), "***KEY***"),
]


def _secret_values() -> list[str]:
    vals = [v for k, v in os.environ.items() if _SECRET_NAME.search(k) and v and len(v) >= 8]
    return sorted(set(vals), key=len, reverse=True)


def redact(text) -> str:
    s = str(text)
    for v in _secret_values():
        s = s.replace(v, "***")
    for rx, rep in _PATTERNS:
        s = rx.sub(rep, s)
    return s


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = redact(record.getMessage())
            record.args = ()
        except Exception:
            pass
        return True


def install_log_redaction() -> None:
    f = RedactingFilter()
    for h in logging.getLogger().handlers:
        h.addFilter(f)
