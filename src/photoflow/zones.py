"""Offline geographic zones, from tzfpy's bundled 2026e boundary database.

Boundaries describe present geography, not historical boundary changes.
The lite polygons are simplified; GPS and border precision are not guarantees.
Ocean zones follow the database's nautical Etc/GMT polygons. The exact poles
have no unique civil zone and deliberately retain the configured fallback.
"""
from __future__ import annotations

import math
from zoneinfo import ZoneInfo

from tzfpy import get_tz


def zone_at(latitude: float, longitude: float) -> ZoneInfo | None:
    """Return an IANA zone for a valid position, without any network access."""
    if not (math.isfinite(latitude) and math.isfinite(longitude)):
        return None
    if not (-90 < latitude < 90 and -180 <= longitude <= 180):
        return None
    # Both spellings of the date line are the same geographic point.
    name = get_tz(-180.0 if longitude == 180 else longitude, latitude)
    return ZoneInfo(name) if name else None
