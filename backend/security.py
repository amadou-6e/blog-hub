"""BlogHub's shared diagnostic redaction and logging installation."""

from __future__ import annotations

import logging

from anvil_safe_errors.compat import redact_secrets
from anvil_safe_errors.logging import SecretRedactionFilter
from anvil_safe_errors.redaction import redact_payload, redact_text

__all__ = ["SecretRedactionFilter", "install_secret_redaction", "redact_secrets"]


def install_secret_redaction() -> None:
    """Sanitize each record before it reaches logging handlers."""
    _install_extra_redaction()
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


def _install_extra_redaction() -> None:
    """Sanitize extra values after logging validates and adds the fields."""
    make_record = logging.Logger.makeRecord
    if getattr(make_record, "_bloghub_redacts_extras", False):
        return

    def redacting_make_record(
        self, name, level, fn, lno, msg, args, exc_info, func=None, extra=None, sinfo=None,
    ):
        record = make_record(self, name, level, fn, lno, msg, args, exc_info, func, extra, sinfo)
        # Keep caller-provided field names for formatters. The factory still
        # owns message formatting, including Uvicorn's positional access args.
        if extra is not None:
            for key in extra:
                if key in record.__dict__:
                    field_name = key if isinstance(key, str) else None
                    record.__dict__[key] = redact_payload(record.__dict__[key], key=field_name)
        return record

    redacting_make_record._bloghub_redacts_extras = True
    logging.Logger.makeRecord = redacting_make_record
