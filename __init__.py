"""Hermes plugin: kb_lessons — mirror background_review lessons into the KB.

Rides the built-in ``background_review`` (and any foreground skill/memory write)
via two public plugin hooks, and mirrors what was actually written as a KB
PROPOSAL (never auto-committed). No model call, no synthesis: it copies exactly
what the review wrote and nothing else.

Install: symlink (or copy) this directory to ``~/.hermes/plugins/kb_lessons``
and add ``kb_lessons`` to ``plugins.enabled`` in ``~/.hermes/config.yaml``.
"""


def register(ctx):
    """Plugin entry point called by the Hermes plugin system."""
    from . import mirror  # type: ignore[attr-defined]

    mirror.register(ctx)  # type: ignore[attr-defined]
