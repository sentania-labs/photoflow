"""photoflow: iCloud to OneDrive photo pipeline.

Phase 1a is authentication, period-scoped enumeration, and download to a
staging tree, with a per-asset audit trail and a hash index that makes a
re-run safe.
"""

__all__ = ["__version__"]

from photoflow._version import __version__
