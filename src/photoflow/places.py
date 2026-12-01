"""Offline approximate town names from Natural Earth populated places."""

from __future__ import annotations

import csv
import math
from functools import lru_cache
from importlib.resources import files


@lru_cache(maxsize=1)
def _towns() -> tuple[tuple[float, float, str], ...]:
    path = files("photoflow").joinpath("data/towns.csv")
    with path.open(encoding="utf-8", newline="") as stream:
        return tuple(
            (float(lat), float(lon), name)
            for lat, lon, name, _region, _country in csv.reader(stream)
        )


@lru_cache(maxsize=4096)
def nearby_town(
    latitude: float, longitude: float, *, max_km: float = 25.0
) -> str | None:
    """Return a nearby named place, or None when the nearest is too far away.

    A populated-place point is an approximation, not a boundary lookup.
    """
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    lat1 = math.radians(latitude)
    nearest = (float("inf"), "")
    for lat, lon, name in _towns():
        if abs(lat - latitude) > max_km / 111.0 + 0.01:
            continue
        dlat = math.radians(lat - latitude)
        dlon = math.radians(lon - longitude)
        h = (
            math.sin(dlat / 2) ** 2
            + math.cos(lat1) * math.cos(math.radians(lat)) * math.sin(dlon / 2) ** 2
        )
        distance = 12742.0176 * math.asin(math.sqrt(min(1.0, h)))
        if distance < nearest[0]:
            nearest = distance, name
    return nearest[1] if nearest[0] <= max_km else None
