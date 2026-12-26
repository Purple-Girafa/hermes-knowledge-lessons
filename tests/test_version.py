"""The plugin manifest version must equal the package version.

The v0.1.1 tag shipped with plugin.yaml still at 0.1.0 (the manifest was never
bumped with the tag), so a tag could disagree with the manifest. Pin them
together so a future bump can't slip through.
"""

from __future__ import annotations

import pathlib
import re

_ROOT = pathlib.Path(__file__).resolve().parent.parent

_TOML_VERSION = re.compile(r'^version\s*=\s*"([^"]+)"', re.MULTILINE)
_YAML_VERSION = re.compile(r'^version:\s*"?([^"\s]+)"?', re.MULTILINE)
_CLIENT_INFO_VERSION = re.compile(r'^_transport\.CLIENT_VERSION\s*=\s*"([^"]+)"', re.MULTILINE)


def _package_version() -> str:
    text = (_ROOT / "pyproject.toml").read_text()
    match = _TOML_VERSION.search(text)
    assert match, "pyproject.toml has no project version"
    return match.group(1)


def _manifest_version() -> str:
    text = (_ROOT / "plugin.yaml").read_text()
    match = _YAML_VERSION.search(text)
    assert match, "plugin.yaml has no version"
    return match.group(1)


def _client_info_version() -> str:
    # The MCP initialize clientInfo version is set on the shared transport via
    # ``_transport.CLIENT_VERSION`` in kb_mcp.py (the transport itself is vendored
    # byte-identical, so the plugin pins its version here).
    text = (_ROOT / "kb_mcp.py").read_text()
    match = _CLIENT_INFO_VERSION.search(text)
    assert match, "kb_mcp.py has no CLIENT_VERSION"
    return match.group(1)


def test_manifest_version_matches_package_version() -> None:
    assert _manifest_version() == _package_version()


def test_client_info_version_matches_package_version() -> None:
    assert _client_info_version() == _package_version()
