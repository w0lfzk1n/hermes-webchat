"""Hermes plugin entry point for the `webchat` platform.

Directory plugins are imported as a package (`hermes_plugins.<slug>`), so the
adapter and the HTTP layer live in sibling modules and are pulled in here.
`register` is the hook the plugin loader looks for.
"""

from .adapter import register  # noqa: F401

__all__ = ["register"]
