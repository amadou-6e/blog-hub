"""Compatibility for persisted SQLite tool, job, and effect identities."""

import re

# This transformation is part of the persisted lookup identity. Changing it
# would strand existing rows or merge otherwise distinct calls.
_LEGACY_IDENTITY_PATTERNS = (
    re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s,;]+"),
    re.compile(r"(?i)((?:cookie|api[-_]?key|access[-_]?token|refresh[-_]?token|client[-_]?secret|token)\s*[:=]\s*)[^\s,;]+"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"\b(?:sk[-_]|ghp_|github_pat_)[A-Za-z0-9_-]{8,}\b"),
)


def stored_lookup_key(value: str) -> str:
    """Return the exact historical SQLite lookup key for a tool call."""
    for pattern in _LEGACY_IDENTITY_PATTERNS:
        replacement = r"\1[REDACTED]" if pattern.groups else "[REDACTED]"
        value = pattern.sub(replacement, value)
    return value
