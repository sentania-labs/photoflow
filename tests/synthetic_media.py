"""Synthetic JPEG, HEIC and QuickTime files with crafted tags, built in the test.

Nothing here is a real photo: every byte is written by these functions so
the fixtures can carry exactly the tags a test needs and nothing else. The
containers are minimal but structurally honest (a real parser walks them
the same way `photoflow.metadata` does), which is what makes the tests
evidence about the reader rather than about the fixture.
"""

from __future__ import annotations

import struct

#: EXIF tag numbers used by the builders.
TAG_DATETIME = 0x0132
TAG_EXIF_IFD = 0x8769
TAG_DATETIME_ORIGINAL = 0x9003
TAG_CREATE_DATE = 0x9004
TAG_OFFSET_TIME = 0x9010
TAG_OFFSET_TIME_ORIGINAL = 0x9011
TAG_OFFSET_TIME_DIGITIZED = 0x9012
TAG_MAKER_NOTE = 0x927C
TAG_MAKE = 0x010F
TAG_MODEL = 0x0110
TAG_GPS_IFD = 0x8825
TAG_GPS_LATITUDE_REF = 0x0001
TAG_GPS_LATITUDE = 0x0002
TAG_GPS_LONGITUDE_REF = 0x0003
TAG_GPS_LONGITUDE = 0x0004

ASCII = 2
LONG = 4
RATIONAL = 5
UNDEFINED = 7


def _rational_triplet(degrees: int, minutes: int, seconds: int, order: str) -> bytes:
    """Three RATIONALs (degrees, minutes, seconds) as one EXIF value."""
    return struct.pack(order + "IIIIII", degrees, 1, minutes, 1, seconds, 1)


def _gps_entries(order: str) -> list[tuple[int, int, bytes]]:
    """A GPS sub-IFD at 41°52′03″ N, 41°52′03″ W, as `camera_facts` reads it."""
    degrees = _rational_triplet(41, 52, 3, order)
    return [
        (TAG_GPS_LATITUDE_REF, ASCII, b"N\x00"),
        (TAG_GPS_LATITUDE, RATIONAL, degrees),
        (TAG_GPS_LONGITUDE_REF, ASCII, b"W\x00"),
        (TAG_GPS_LONGITUDE, RATIONAL, degrees),
    ]


def _ifd(entries: list[tuple[int, int, bytes]], ifd_offset: int, order: str) -> bytes:
    """One IFD at `ifd_offset` (relative to the TIFF start), values appended after it."""
    entries = sorted(entries)
    data_offset = ifd_offset + 2 + 12 * len(entries) + 4
    table = struct.pack(order + "H", len(entries))
    tail = b""
    for tag, kind, raw in entries:
        unit = {LONG: 4, RATIONAL: 8}.get(kind, 1)
        count = len(raw) // unit
        if len(raw) <= 4:
            table += struct.pack(order + "HHI", tag, kind, count) + raw.ljust(4, b"\x00")
        else:
            table += struct.pack(order + "HHII", tag, kind, count, data_offset + len(tail))
            tail += raw
    return table + struct.pack(order + "I", 0) + tail


def tiff_bytes(
    *,
    datetime_original: str | None = None,
    create_date: str | None = None,
    datetime: str | None = None,
    offset_original: str | None = None,
    offset_digitized: str | None = None,
    offset: str | None = None,
    content_identifier: str | None = None,
    maker_note: bytes | None = None,
    make: str | None = None,
    model: str | None = None,
    gps: bool = False,
    order: str = ">",
) -> bytes:
    """A TIFF header, IFD0 and an EXIF sub-IFD carrying the given tags.

    `make` and `model` go in IFD0; `gps` adds a GPS sub-IFD with a latitude
    and a longitude (slice 13's camera facts).
    """
    exif_entries: list[tuple[int, int, bytes]] = []
    for tag, value in (
        (TAG_DATETIME_ORIGINAL, datetime_original),
        (TAG_CREATE_DATE, create_date),
        (TAG_OFFSET_TIME_ORIGINAL, offset_original),
        (TAG_OFFSET_TIME_DIGITIZED, offset_digitized),
    ):
        if value is not None:
            exif_entries.append((tag, ASCII, value.encode("ascii") + b"\x00"))
    if content_identifier is not None and maker_note is None:
        maker_note = apple_maker_note(content_identifier)
    if maker_note is not None:
        exif_entries.append((TAG_MAKER_NOTE, UNDEFINED, maker_note))

    ifd0_entries: list[tuple[int, int, bytes]] = []
    if datetime is not None:
        ifd0_entries.append((TAG_DATETIME, ASCII, datetime.encode("ascii") + b"\x00"))
    if offset is not None:
        ifd0_entries.append((TAG_OFFSET_TIME, ASCII, offset.encode("ascii") + b"\x00"))
    if make is not None:
        ifd0_entries.append((TAG_MAKE, ASCII, make.encode("ascii") + b"\x00"))
    if model is not None:
        ifd0_entries.append((TAG_MODEL, ASCII, model.encode("ascii") + b"\x00"))
    gps_entries: list[tuple[int, int, bytes]] = []
    if gps:
        degrees = struct.pack(order + "IIIIII", 41, 1, 52, 1, 3000, 100)
        gps_entries = [
            (TAG_GPS_LATITUDE_REF, ASCII, b"N\x00"),
            (TAG_GPS_LATITUDE, RATIONAL, degrees),
            (TAG_GPS_LONGITUDE_REF, ASCII, b"W\x00"),
            (TAG_GPS_LONGITUDE, RATIONAL, degrees),
        ]

    header = (b"II" if order == "<" else b"MM") + struct.pack(order + "HI", 42, 8)
    pointers: list[tuple[int, int, bytes]] = []
    if exif_entries:
        pointers.append((TAG_EXIF_IFD, LONG, struct.pack(order + "I", 0)))
    if gps_entries:
        pointers.append((TAG_GPS_IFD, LONG, struct.pack(order + "I", 0)))
    if not pointers:
        return header + _ifd(ifd0_entries, 8, order)
    # IFD0 holds the pointers; its size is known once its entry count is.
    ifd0_size = len(_ifd(ifd0_entries + pointers, 8, order))
    next_offset = 8 + ifd0_size
    resolved: list[tuple[int, int, bytes]] = []
    tail = b""
    if exif_entries:
        exif_ifd = _ifd(exif_entries, next_offset, order)
        resolved.append((TAG_EXIF_IFD, LONG, struct.pack(order + "I", next_offset)))
        next_offset += len(exif_ifd)
        tail += exif_ifd
    if gps_entries:
        gps_ifd = _ifd(gps_entries, next_offset, order)
        resolved.append((TAG_GPS_IFD, LONG, struct.pack(order + "I", next_offset)))
        tail += gps_ifd
    return header + _ifd(ifd0_entries + resolved, 8, order) + tail


def apple_maker_note(content_identifier: str, *, order: str = ">") -> bytes:
    """An Apple MakerNote with tag 0x0011 (ContentIdentifier), offsets relative to its start."""
    head = b"Apple iOS\x00" + b"\x00\x01" + (b"II" if order == "<" else b"MM")
    entries = [(0x0011, ASCII, content_identifier.encode("ascii") + b"\x00")]
    return head + _ifd(entries, len(head), order)


def jpeg_bytes(tiff: bytes | None, *, extra_segments: bytes = b"") -> bytes:
    """A JPEG with an APP1 Exif segment holding `tiff` (none if None), then a tiny scan."""
    out = b"\xff\xd8"
    out += b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    if tiff is not None:
        payload = b"Exif\x00\x00" + tiff
        out += b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    out += extra_segments
    out += b"\xff\xda" + struct.pack(">H", 8) + b"\x01\x01\x00\x00\x3f\x00"
    out += b"\x12\x34\x56"
    out += b"\xff\xd9"
    return out


def box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def fullbox(kind: bytes, payload: bytes, version: int = 0, flags: int = 0) -> bytes:
    return box(kind, struct.pack(">I", (version << 24) | flags) + payload)


def heic_bytes(tiff: bytes | None, *, brand: bytes = b"heic") -> bytes:
    """A HEIF container whose `meta` names an `Exif` item stored in `mdat`."""
    ftyp = box(b"ftyp", brand + struct.pack(">I", 0) + b"mif1" + brand)
    hdlr = fullbox(b"hdlr", b"\x00" * 4 + b"pict" + b"\x00" * 12 + b"\x00")
    pitm = fullbox(b"pitm", struct.pack(">H", 1))
    infe_image = fullbox(b"infe", struct.pack(">HH", 1, 0) + b"hvc1" + b"\x00", version=2)
    items = [infe_image]
    exif_payload = b""
    if tiff is not None:
        items.append(fullbox(b"infe", struct.pack(">HH", 2, 0) + b"Exif" + b"\x00", version=2))
        exif_payload = struct.pack(">I", 6) + b"Exif\x00\x00" + tiff
    iinf = fullbox(b"iinf", struct.pack(">H", len(items)) + b"".join(items))
    image_payload = b"\x00\x01\x02\x03"

    def build_iloc(exif_offset: int, image_offset: int) -> bytes:
        # version 0: offset_size 4, length_size 4, base_offset_size 0.
        body = bytes([0x44, 0x00])
        entries = [(1, image_offset, len(image_payload))]
        if tiff is not None:
            entries.append((2, exif_offset, len(exif_payload)))
        body += struct.pack(">H", len(entries))
        for item_id, offset, length in entries:
            body += struct.pack(">HHH", item_id, 0, 1) + struct.pack(">II", offset, length)
        return fullbox(b"iloc", body)

    def build_meta(exif_offset: int, image_offset: int) -> bytes:
        return fullbox(b"meta", hdlr + pitm + iinf + build_iloc(exif_offset, image_offset))

    meta_size = len(build_meta(0, 0))
    mdat_payload_start = len(ftyp) + meta_size + 8
    image_offset = mdat_payload_start
    exif_offset = image_offset + len(image_payload)
    meta = build_meta(exif_offset, image_offset)
    mdat = box(b"mdat", image_payload + exif_payload)
    return ftyp + meta + mdat


def _data_atom(text: str) -> bytes:
    return box(b"data", struct.pack(">II", 1, 0) + text.encode("utf-8"))


def mov_bytes(
    *,
    creationdate: str | None = None,
    content_identifier: str | None = None,
    mvhd_seconds: int | None = None,
    day: str | None = None,
    mp4_style_meta: bool = False,
    brand: bytes = b"qt  ",
) -> bytes:
    """A QuickTime/MP4 container with the Apple `mdta` keys and an optional `©day`.

    `mvhd_seconds` is the `mvhd` creation time in seconds since 1904 (0 or
    None leaves it unset, as files that never set it do). With
    `mp4_style_meta` the `meta` atom is a full box, as MP4 writers emit.
    """
    ftyp = box(b"ftyp", brand + struct.pack(">I", 0) + brand)
    created = mvhd_seconds or 0
    mvhd = fullbox(
        b"mvhd",
        struct.pack(">IIII", created, created, 600, 600)
        + struct.pack(">IH", 0x00010000, 0x0100)
        + b"\x00" * 10
        + b"\x00" * 36
        + b"\x00" * 24
        + struct.pack(">I", 2),
    )
    keys: list[str] = []
    values: list[str] = []
    if creationdate is not None:
        keys.append("com.apple.quicktime.creationdate")
        values.append(creationdate)
    if content_identifier is not None:
        keys.append("com.apple.quicktime.content.identifier")
        values.append(content_identifier)
    children = b""
    if keys:
        hdlr = fullbox(b"hdlr", b"\x00" * 4 + b"mdta" + b"\x00" * 12 + b"\x00")
        key_entries = b"".join(box(b"mdta", k.encode("ascii")) for k in keys)
        keys_atom = fullbox(b"keys", struct.pack(">I", len(keys)) + key_entries)
        ilst = box(
            b"ilst",
            b"".join(box(struct.pack(">I", i + 1), _data_atom(v)) for i, v in enumerate(values)),
        )
        meta_payload = hdlr + keys_atom + ilst
        children += fullbox(b"meta", meta_payload) if mp4_style_meta else box(b"meta", meta_payload)
    if day is not None:
        text = day.encode("utf-8")
        children += box(b"udta", box(b"\xa9day", struct.pack(">HH", len(text), 0) + text))
    moov = box(b"moov", mvhd + children)
    return ftyp + moov + box(b"mdat", b"\x00\x00\x00\x01\x09\xf0")
