"""Offline coordinate-to-zone lookup over the bundled tables in `data/`.

`[period] timezone` is the configured zone: the clock the owner reads. A photo
whose EXIF carries a GPS position and a zoneless wall clock has better evidence
than that: the position says which zone the clock was showing, and that is the
one whose date and day are right for the file. This module is that fallback,
with no network call.

Three tables, each with a `#` comment line first, all read from the package by
`importlib.resources`.

`data/zones_geometry.csv` is the bounds table, one row per prefix: the prefix,
how many numbered zones that prefix carries, then west, south, east and north
in degrees. Prefixes are `E` for the world band and `P` and `N` for the north
and south polar caps, and that is the order the rows are tried in, so a latitude
of exactly 66.5 belongs to a cap.

`data/zones_numbered.csv` is the offset table for those numbered zones: the
name, its standard UTC offset in minutes and its standard abbreviation at a
January noon, then the same pair as a July sample. The suffix in a name is the
row's place in its own box's ladder, smallest offset first: the world's 27
bands are -12 through +14 (`E01` and `E27`), and each cap's two rows are the
two hours its own stations keep. A whole hour is 15 degrees of longitude, which
is the rate the ladder runs at, and each cap's pair is its own two hours read
off its rows: the north cap -11 and -10, the south cap +00 and +01.

`data/zones.csv` is the regional table: one row per named zone, its name, its
standard UTC offset in minutes and its standard abbreviation, then the same
pair as a July sample.

So `zone_at` answers a name (`E13` on the equator, `P01` at the North Pole) by
finding the row whose box holds the position and the ladder row of the
longitude's hour, and `offset_for` gives the pair that name carries. The whole
pass is a walk over ninety-odd tuples; nothing here contacts a provider.
"""

from __future__ import annotations

import csv
from functools import lru_cache
from importlib.resources import files

__all__ = ["offset_for", "zone_at"]

#: The month each table's second pair is sampled in: a July noon.
_SUMMER_MONTH = 7


@lru_cache(maxsize=1)
def _regional() -> dict[str, tuple[int, str, int, str]]:
    """`{name: (standard minutes, standard abbreviation, daylight minutes, daylight abbreviation)}`."""
    path = files("photoflow").joinpath("data/zones.csv")
    with path.open(encoding="utf-8", newline="") as stream:
        return {
            row[0]: (int(row[1]), row[2], int(row[3]), row[4])
            for row in csv.reader(stream)
            if row and not row[0].startswith("#")
        }


@lru_cache(maxsize=1)
def _numbered() -> dict[str, tuple[int, str, int, str]]:
    """`{name: (standard minutes, standard abbreviation, daylight minutes, daylight abbreviation)}`."""
    path = files("photoflow").joinpath("data/zones_numbered.csv")
    with path.open(encoding="utf-8", newline="") as stream:
        return {
            row[0]: (int(row[1]), row[2], int(row[3]), row[4])
            for row in csv.reader(stream)
            if row and not row[0].startswith("#")
        }


@lru_cache(maxsize=1)
def _boxes() -> tuple[tuple[str, int, float, float, float, float], ...]:
    """`(prefix, numbered zones it carries, west, south, east, north)` per row, in table order."""
    path = files("photoflow").joinpath("data/zones_geometry.csv")
    with path.open(encoding="utf-8", newline="") as stream:
        return tuple(
            (row[0], int(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5]))
            for row in csv.reader(stream)
            if row and not row[0].startswith("#")
        )


@lru_cache(maxsize=4)
def _ladder(prefix: str) -> tuple[int, ...]:
    """One prefix's standard offsets in minutes, by row number: the world's ladder or a cap's pair."""
    width = len(prefix)
    return tuple(
        minutes
        for name, (minutes, _standard, _daylight_minutes, _daylight) in sorted(
            (name, row) for name, row in _numbered().items() if name.startswith(prefix)
        )
        for _in_order in (int(name[width:]),)
    )


def zone_at(latitude: float, longitude: float) -> str | None:
    """The numbered zone whose box holds one position: `E13`, `P01`, `N02`, or None.

    The first row whose box holds the point decides the prefix, so the geometry
    table is the only statement of the bounds; its caps are listed before the
    world band, so a latitude of exactly 66.5 belongs to a cap. The suffix is
    that box's own row for the longitude's hour: the whole-hour index within the
    world's ladder, or the nearer of a cap's two hours, both read off the rows
    that prefix carries. A position outside every box, or one that is not a
    valid pair, answers None.
    """
    if not (-90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0):
        return None
    wanted = _hour_minutes(longitude)
    for prefix, count, west, south, east, north in _boxes():
        if not (west <= longitude <= east and south <= latitude <= north):
            continue
        return f"{prefix}{min(_row_for(prefix, wanted), count):02d}"
    return None


def offset_for(name: str, moment: str = "2026-01-02T12:00:00+00:00") -> tuple[int, str] | None:
    """`(offset minutes, abbreviation)` for one bundled name at one instant, or None.

    `name` is a name from either table, numbered (`E13`, `P01`, `N02`) or
    regional (`America/Chicago`). For both, before July the standard pair
    applies and from July the daylight one; that is what the tables' columns
    say. None when no table lists the name.
    """
    summer = _month(moment) >= _SUMMER_MONTH
    row = _numbered().get(name)
    if row is None:
        row = _regional().get(name)
    if row is None:
        return None
    return (row[2], row[3]) if summer else (row[0], row[1])


def _row_for(prefix: str, wanted: int) -> int:
    """The 1-based row of one box whose offset is nearest `wanted`, ties to the earlier row."""
    ladder = _ladder(prefix)
    return min(range(len(ladder)), key=lambda i: (abs(ladder[i] - wanted), i)) + 1


def _hour_minutes(longitude: float) -> int:
    """The whole-hour offset of a longitude, in minutes: 15 degrees is one hour."""
    return round(longitude / 15.0) * 60


def _month(moment: str) -> int:
    """The month number in an ISO date's first position; 1 when it cannot be read."""
    try:
        return int(moment[5:7])
    except (ValueError, IndexError):
        return 1
