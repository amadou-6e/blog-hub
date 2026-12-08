"""BlogHub's shared diagnostic redaction and logging installation."""

from __future__ import annotations

import logging

from anvil_safe_errors.compat import redact_secrets
from anvil_safe_errors.logging import SecretRedactionFilter
from anvil_safe_errors.redaction import redact_text

__all__ = ["SecretRedactionFilter", "install_secret_redaction", "redact_secrets"]


def install_secret_redaction() -> None:
    """Sanitize log message templates and arguments before records reach handlers."""
    current_factory = logging.getLogRecordFactory()
    if getattr(current_factory, "_bloghub_redacts_secrets", False):
        return

    redactor = SecretRedactionFilter()

    def redacting_factory(*args, **kwargs):
        record = current_factory(*args, **kwargs)
        if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
            # Uvicorn's AccessFormatter reads these arguments by position.
            client, method, target, version, status = record.args
            path, separator, _query = target.partition("?")
            safe_target = redact_text(path) + ("?[REDACTED]" if separator else "")
            record.args = (client, method, safe_target, version, status)
        else:
            redactor.filter(record)
        return record

    redacting_factory._bloghub_redacts_secrets = True
    logging.setLogRecordFactory(redacting_factory)
