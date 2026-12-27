"""Single-line encoding shared by external feeds and role-specific intel."""

import json


def external_evidence_json(value) -> str:
    """Keep feed text on one line while preserving verbatim quotes on JSON decode."""
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    # JSON already escapes ASCII controls. Also escape Unicode line separators
    # recognized by splitlines() and some message renderers.
    return encoded.replace("\x85", "\\u0085").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
