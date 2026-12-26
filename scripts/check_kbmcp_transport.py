"""CI gate: the vendored transport must match the pinned sha256.

Both plugins vendor a byte-identical ``kbmcp_transport.py``. This check fails
CI when the file drifts from the pinned hex, so any change to the transport has
to be an intentional, mirrored re-pin in both repos rather than an accidental
one-sided edit.
"""

from __future__ import annotations

import hashlib
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
TRANSPORT = ROOT / "kbmcp_transport.py"
PIN_FILE = ROOT / "kbmcp_transport.sha256"


def _read_pin() -> str:
    return PIN_FILE.read_text(encoding="utf-8").strip().lower()


def main() -> int:
    if not TRANSPORT.is_file():
        print(f"missing {TRANSPORT}", file=sys.stderr)
        return 1
    if not PIN_FILE.is_file():
        print(f"missing {PIN_FILE}", file=sys.stderr)
        return 1
    digest = hashlib.sha256(TRANSPORT.read_bytes()).hexdigest()
    pinned = _read_pin()
    if not pinned:
        print(f"{PIN_FILE} is empty", file=sys.stderr)
        return 1
    if digest != pinned:
        print(
            f"kbmcp_transport.py sha256 mismatch: expected {pinned}, got {digest}",
            file=sys.stderr,
        )
        return 1
    print(f"kbmcp_transport.py sha256 OK ({digest})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
