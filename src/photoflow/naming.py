"""The library file-name template: `[library] name_format`.

A name format is a template of `{token}` placeholders and literal text. The
file's extension is not part of it: the staged file's own, lower-cased, is
always appended. The default, `{stem}-{id}`, is the rule slice 5 shipped
(`IMG_4821-3fa91c2e.heic`), so an install that never sets a format sees no
change.

Tokens (dates are the chosen date read in `[period] timezone`, the same
reading that picks the year and month folder):

    {year} {month} {day} {hour} {minute} {second}   zero-padded parts
    {date}   YYYYMMDD
    {time}   HHMMSS
    {stem}   the original filename's stem
    {source} the source's name
    {id}     the first eight hex digits of the file's sha256 (a Live
             Photo's video half takes its still's)

The result is sanitised to `[0-9A-Za-z._-]`. A format may not contain a
path separator, an unknown token or unbalanced braces, and must yield a
non-empty name. A name over 200 characters is cut and ends on `-<id>`; a
Windows device name (`CON`, `NUL`, `COM1`, ...) gets a trailing `_`. The `{id}` is the tie-breaker: when a format leaves it out
and two different files would share a name in one folder, `-<id>` is
appended to the later one, then `-2`, `-3`, ...; a format that carries it
steps straight to `-2`, `-3`, ..., as before.
"""

from __future__ import annotations

import re
from datetime import datetime

__all__ = [
    "DEFAULT_NAME_FORMAT",
    "NAME_PRESETS",
    "NameFormatError",
    "TOKENS",
    "has_id",
    "ordinal_name",
    "render_name",
    "validate_name_format",
]

DEFAULT_NAME_FORMAT = "{stem}-{id}"

#: `(label, format)` for the Settings choices; the first is the default.
NAME_PRESETS: tuple[tuple[str, str], ...] = (
    ("Original name and ID", DEFAULT_NAME_FORMAT),
    ("Date, time and original name", "{date}_{time}_{stem}"),
    ("Date and time only", "{date}_{time}"),
)

TOKENS = ("year", "month", "day", "hour", "minute", "second", "date", "time", "stem", "source", "id")

_TOKEN = re.compile(r"\{([^{}]*)\}")
_UNSAFE = re.compile(r"[^0-9A-Za-z._-]")
_MAX_FORMAT = 120
#: The longest rendered name before its extension. A filesystem component
#: holds 255; this leaves room for the extension, `.partial` and the
#: `-<id>-<n>` tie-breakers, so a long stem repeated by the template can
#: never make placement (or its rollback) fail.
MAX_BASE = 200
#: Windows device names, reserved with any extension.
_DEVICE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?=\.|$)", re.IGNORECASE)


class NameFormatError(ValueError):
    """The name format cannot be used."""


def validate_name_format(text: str) -> str:
    """The format, or `NameFormatError` saying what is wrong with it."""
    if not isinstance(text, str) or not text.strip():
        raise NameFormatError("the file name format is empty")
    if len(text) > _MAX_FORMAT:
        raise NameFormatError(f"the file name format is longer than {_MAX_FORMAT} characters")
    if "/" in text or "\\" in text:
        raise NameFormatError("the file name format cannot contain a path separator (/ or \\)")
    if "\x00" in text or any(ord(c) < 32 for c in text):
        raise NameFormatError("the file name format cannot contain control characters")
    names = _TOKEN.findall(text)
    for name in names:
        if name not in TOKENS:
            raise NameFormatError(f"unknown name token {{{name}}}; use {', '.join('{' + t + '}' for t in TOKENS)}")
    if "{" in _TOKEN.sub("", text) or "}" in _TOKEN.sub("", text):
        raise NameFormatError("the file name format has an unmatched brace")
    if not names:
        raise NameFormatError("the file name format needs at least one token, such as {date} or {id}")
    sample = render_name(
        text, stem="IMG_0001", source="source", fingerprint="0123abcd", moment=datetime(2025, 1, 2, 3, 4, 5)
    )
    if not sample:
        raise NameFormatError("the file name format gives an empty name")
    return text


def has_id(text: str) -> bool:
    """True when the format carries the `{id}` token itself."""
    return "{id}" in text


def render_name(text: str, *, stem: str, source: str, fingerprint: str, moment: datetime) -> str:
    """The sanitised file name (no extension) for one file under `text`.

    `moment` is the chosen date already read in the configured zone.
    """
    values = {
        "year": f"{moment.year:04d}",
        "month": f"{moment.month:02d}",
        "day": f"{moment.day:02d}",
        "hour": f"{moment.hour:02d}",
        "minute": f"{moment.minute:02d}",
        "second": f"{moment.second:02d}",
        "date": f"{moment.year:04d}{moment.month:02d}{moment.day:02d}",
        "time": f"{moment.hour:02d}{moment.minute:02d}{moment.second:02d}",
        "stem": stem,
        "source": source,
        "id": fingerprint,
    }
    rendered = _TOKEN.sub(lambda match: values.get(match.group(1), ""), text)
    name = _UNSAFE.sub("_", rendered).strip("._")
    if len(name) > MAX_BASE:
        # Truncate the variable part and end on the identifier, so the
        # shortened name is unique to the file and the same on every rerun.
        keep = MAX_BASE - len(fingerprint) - 1
        name = f"{name[:keep].rstrip('._')}-{fingerprint}"
    # A device name stays reserved whatever its extension (CON.2025.jpg),
    # so the first dotted part gets a trailing underscore.
    return _DEVICE.sub(lambda match: f"{match.group(0)}_", name)


def ordinal_name(base: str, fingerprint: str, suffix: str, ordinal: int, *, with_id: bool) -> str:
    """The `ordinal`-th candidate name for `base`: the name, then its tie-breakers.

    A format with `{id}` goes `base`, `base-2`, `base-3`. One without goes
    `base`, `base-<id>`, `base-<id>-2`, `base-<id>-3`.
    """
    if ordinal <= 1:
        return f"{base}{suffix}"
    if with_id:
        return f"{base}-{ordinal}{suffix}"
    if ordinal == 2:
        return f"{base}-{fingerprint}{suffix}"
    return f"{base}-{fingerprint}-{ordinal - 1}{suffix}"
