"""Secret scrubbing for kb_lessons: reuse Hermes's egress redactor + a vendored set.

The PRIMARY scrubber is Hermes's own ``agent.redact.redact_for_egress``
(agent/redact.py:1784), the same scrub applied to text leaving the process. The
plugin is fail-closed on it: if it cannot be imported, the plugin registers
NOTHING (see mirror.register), so no content can leave the host scrubbed only by
the thin vendored set below.

The vendored set is defense-in-depth: it masks the credential shapes the host
scrubber could miss, and its substitution count feeds the ``scrubbed`` counter.
"""

from __future__ import annotations

import re
from collections.abc import Callable

# Vendored credential shapes. One entry per family so a test pins each.
# ORDER MATTERS: the PEM block runs FIRST, so no other pattern can rewrite part
# of a block before it is consumed whole. Everything from BEGIN to END is masked
# whatever it contains (encryption headers, escaped newlines); with no END line
# the rest of the text is masked, because it may all be key material. The PEM
# match is case-insensitive so lowercase headers are masked too.
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pem_private_key",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
            r".*?"
            r"(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)",
            re.DOTALL | re.IGNORECASE,
        ),
    ),
    # PuTTY PPK files: mask from the 'PuTTY-User-Key-File-' header through the
    # 'Private-MAC:' line; with no such line the rest of the text is masked,
    # because it may all be key material.
    (
        "putty_ppk",
        re.compile(
            r"PuTTY-User-Key-File-.*?(?:\nPrivate-MAC:[^\n]*\n?|\Z)",
            re.DOTALL,
        ),
    ),
    ("gitlab_pat", re.compile(r"glpat-[A-Za-z0-9_\-]{20,}")),
    ("github_pat", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}")),
    ("slack_token", re.compile(r"xox[baprs]-[0-9A-Za-z\-]{10,}")),
    ("openai_key", re.compile(r"sk-[A-Za-z0-9_\-]{20,}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "aws_secret_key",
        re.compile(
            r"(?i)\baws[_\-]?secret[_\-]?(access[_\-]?)?key\b\s*[:=]\s*[A-Za-z0-9/+=]{40,}"
        ),
    ),
    ("jwt", re.compile(r"eyJ[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}")),
    (
        "authorization_bearer",
        re.compile(r"(?i)\bauthorization\b\s*[:=]\s*bearer\s+[A-Za-z0-9._~+/=\-]{12,}"),
    ),
    # A DSN such as postgres:// with user and password before the at-sign,
    # and any other scheme carrying URL userinfo.
    ("url_userinfo", re.compile(r"\b[a-z][a-z0-9+.\-]*://[^/\s:@]+:[^/\s:@]+@")),
    (
        "label_assignment",
        re.compile(
            r"(?i)\b(password|passwd|token|secret|api_?key|access_token|refresh_token)\b"
            r"\s*[:=]\s*\S{1,}"
        ),
    ),
)

MASK = "[REDACTED]"


def load_redactor() -> Callable[[str], str] | None:
    """Return Hermes's egress redactor, or None when it cannot be imported."""
    try:
        from agent.redact import redact_for_egress  # type: ignore

        return redact_for_egress
    except Exception:
        return None


def scrub(text: str, redactor: Callable[[str], str] | None = None) -> tuple[str, int]:
    """Scrub ``text`` and return ``(scrubbed, num_redactions)``.

    Applies the host egress redactor first (when provided), then the vendored
    patterns. ``num_redactions`` counts vendored-pattern substitutions (the host
    redactor's own removals are not counted).
    """
    if redactor is not None:
        text = redactor(text)
    scrubbed = text
    count = 0
    for _name, pat in _PATTERNS:
        scrubbed, n = pat.subn(MASK, scrubbed)
        count += n
    return scrubbed, count
