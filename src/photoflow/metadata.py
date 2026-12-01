"""Metadata reader with date confidence (roadmap slice 4, Milestone 1).

Two halves, both pure functions with no network and no third-party
dependency (the Windows onefile build in `release.yml` ships only the
standard library plus the vendored iCloud closure, and nothing here needs
more than `struct` and `datetime`):

1. **Reading.** `read_metadata(data, filename=...)` takes the bytes of a
   staged file and returns a `FileMetadata`: the EXIF date tags
   (DateTimeOriginal, CreateDate, DateTime and their OffsetTime companions),
   the QuickTime dates (`com.apple.quicktime.creationdate`, `©day`, and the
   `mvhd` creation time), and the Apple Content Identifier that pairs a
   Live Photo still with its video half (EXIF MakerNote tag 0x0011 in the
   still, `com.apple.quicktime.content.identifier` in the MOV). JPEG, HEIC
   (and the other ISO BMFF stills Apple writes) and QuickTime/MP4 containers
   are understood. Anything else, and anything corrupt, truncated or
   unexpected inside a known container, yields fewer tags rather than an
   exception: spec section 5.1 says extraction must tolerate bad files
   without aborting an import, so every parser here stops at the first
   thing it does not understand and keeps what it has.

2. **Deciding.** `decide_date(candidates, tolerance)` turns every date
   candidate seen for one file into one `DateDecision`: the chosen moment,
   its source, a confidence, and every candidate, so the Needs Review page
   can lay them side by side. The rules (spec section 5.2, and the owner's
   decision of 2026-10-23 that disagreeing dates are flagged and never
   resolved by rewriting the original):

   * Sources `exif`, `quicktime` and `icloud_asset_date` are trustworthy.
     `filesystem` and `filename` are not: a modification time is when the
     file was last written, which after a download is the download.
   * `high`: two trustworthy sources agree within the tolerance.
   * `medium`: exactly one trustworthy source.
   * `low`: only a filename or filesystem date. Filename first, because a
     camera-written name carries the capture time and a download's mtime
     does not.
   * `conflict`: two trustworthy sources disagree beyond the tolerance.
     Nothing is chosen; the candidates are the record, and a person decides.
   * `none`: no candidate at all. Never produced for a staged file (its
     mtime is always a candidate) but the function is total.

   Within one source only its primary key is compared (DateTimeOriginal
   before CreateDate; creationdate before the `mvhd` time), so a scan whose
   CreateDate is the scan date does not conflict with itself.

   A candidate without an offset (EXIF before 2.31 has none) is a wall
   clock in an unknown zone, and comparing it with an instant takes
   evidence, not a guess. The rule is `compare`: the wall clock is read in
   the GPS-derived IANA zone when available, otherwise the configured
   `[period] timezone` (DST included); if it then agrees within the
   tolerance, the two agree. If it does not, but some UTC offset between
   -12:00 and +14:00 would bring them within the tolerance, the pair is
   `ambiguous`: the zone could explain the gap, so it is not a conflict,
   but nothing has shown that it does, so it is not agreement either and
   never certifies `high`. Beyond every plausible offset the pair is a
   conflict whatever the zone. An ambiguous pair leaves the decision
   `medium` with a note naming the gap. Without GPS the chosen value stays
   exactly as the source carried it. With GPS and no recorded civil zone,
   an instant becomes a capture-local wall clock; the original candidate
   and inferred IANA zone remain in the evidence and note.

`pair_live_photo` applies the Live Photo rule: when the still and its video
half carry the same Content Identifier, the pair shares the still's
decision, and a pair whose halves disagree beyond the tolerance is a
`conflict` on both.
"""

from __future__ import annotations

import json
import re
import struct
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo

__all__ = [
    "CONFIDENCES",
    "AMBIGUOUS_ZONE_NOTE",
    "CONFIDENCE_CONFLICT",
    "CONFIDENCE_HIGH",
    "CONFIDENCE_LOW",
    "CONFIDENCE_MEDIUM",
    "CONFIDENCE_NONE",
    "DEFAULT_TOLERANCE",
    "AGREE",
    "AMBIGUOUS",
    "DISAGREE",
    "compare",
    "SOURCE_EXIF",
    "SOURCE_FILENAME",
    "SOURCE_FILESYSTEM",
    "SOURCE_ICLOUD",
    "SOURCE_OWNER",
    "SOURCE_QUICKTIME",
    "SOURCES",
    "TRUSTED_SOURCES",
    "DateCandidate",
    "DateDecision",
    "FileMetadata",
    "candidates_from_metadata",
    "decide_date",
    "filename_candidate",
    "is_ambiguous_zone",
    "pair_live_photo",
    "camera_facts_of",
    "read_metadata",
]

# ----------------------------------------------------------------------
# Vocabulary
# ----------------------------------------------------------------------

SOURCE_EXIF = "exif"
SOURCE_QUICKTIME = "quicktime"
SOURCE_ICLOUD = "icloud_asset_date"
SOURCE_FILESYSTEM = "filesystem"
SOURCE_FILENAME = "filename"
#: The owner's own word (slice 12): a date corrected from the inspector or
#: `photoflow review set|accept` on a placed file. Not a reader's source,
#: so not in `SOURCES`; `decide_date` never produces it, and a `dates`
#: pass never overwrites it.
SOURCE_OWNER = "owner"
#: Every source, in trust order. The position decides which agreeing
#: candidate is chosen, and nothing else.
SOURCES = (SOURCE_EXIF, SOURCE_QUICKTIME, SOURCE_ICLOUD, SOURCE_FILENAME, SOURCE_FILESYSTEM)
TRUSTED_SOURCES = frozenset({SOURCE_EXIF, SOURCE_QUICKTIME, SOURCE_ICLOUD})

CONFIDENCE_HIGH = "high"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_LOW = "low"
CONFIDENCE_CONFLICT = "conflict"
CONFIDENCE_NONE = "none"
CONFIDENCES = (
    CONFIDENCE_HIGH,
    CONFIDENCE_MEDIUM,
    CONFIDENCE_LOW,
    CONFIDENCE_CONFLICT,
    CONFIDENCE_NONE,
)

#: Two trustworthy sources that disagree by less than this agree. Two
#: minutes covers the drift between a camera clock and the moment iCloud
#: stamped the asset, and the 1.5 second lead of a Live Photo's video. The
#: config key `[dates] tolerance_seconds` overrides it.
DEFAULT_TOLERANCE = timedelta(seconds=120)

#: UTC offsets a naive wall clock could plausibly have been written in,
#: -12:00 to +14:00 in quarter hours. They decide only whether a gap is a
#: conflict or merely ambiguous; they never make two candidates agree.
_PLAUSIBLE_OFFSETS = tuple(
    timedelta(minutes=minutes) for minutes in range(-12 * 60, 14 * 60 + 1, 15)
)

#: The three answers `compare` gives for two candidates.
AGREE = "agree"
AMBIGUOUS = "ambiguous"
DISAGREE = "disagree"

#: The phrase `decide_date` writes into the note of a `medium` decision whose
#: trustworthy sources agree only under some UTC offset other than the
#: configured zone. `is_ambiguous_zone` reads it back, so the placement pass
#: (slice 5) can hold that case for review without a second vocabulary word.
AMBIGUOUS_ZONE_NOTE = "agree only under an offset other than the configured timezone"


def is_ambiguous_zone(confidence: str, note: str | None) -> bool:
    """Whether a decision is the ambiguous case: `medium` only because some other zone would fit."""
    return confidence == CONFIDENCE_MEDIUM and bool(note) and AMBIGUOUS_ZONE_NOTE in (note or "")


# ----------------------------------------------------------------------
# Data
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class DateCandidate:
    """One date one source offered for one file.

    `value` is ISO 8601 as the source carried it: with an offset when the
    source had one, a naive wall clock when it did not. `key` names where
    inside the source it came from (`DateTimeOriginal`, `creationdate`,
    `mvhd`, `asset_date`, `mtime`, or the filename pattern), so the review
    page can say exactly which tag it is showing.
    """

    source: str
    key: str
    value: str

    @property
    def moment(self) -> datetime:
        return datetime.fromisoformat(self.value)

    @property
    def offset_known(self) -> bool:
        return self.moment.tzinfo is not None

    def to_json(self) -> dict[str, object]:
        return {"source": self.source, "key": self.key, "value": self.value}

    @classmethod
    def from_json(cls, raw: Mapping[str, object]) -> "DateCandidate":
        return cls(source=str(raw["source"]), key=str(raw["key"]), value=str(raw["value"]))


@dataclass(frozen=True)
class DateDecision:
    """The one answer per file, with everything it was decided from.

    `chosen` and `source` are None for `conflict` and `none`: there is no
    honest value to write. `candidates` always holds every candidate seen,
    in source order. `content_identifier` is the Apple Content Identifier
    when the file carried one. `paired_with` is the `files.id` of the Live
    Photo still whose decision this (video half) shares. `note` is one
    sentence of why, for the review page and the audit line.
    """

    confidence: str
    chosen: str | None = None
    source: str | None = None
    candidates: tuple[DateCandidate, ...] = ()
    content_identifier: str | None = None
    paired_with: int | None = None
    note: str = ""

    @property
    def is_conflict(self) -> bool:
        return self.confidence == CONFIDENCE_CONFLICT

    @property
    def chosen_candidate(self) -> DateCandidate | None:
        if self.chosen is None:
            return None
        for candidate in self.candidates:
            if candidate.source == self.source and candidate.value == self.chosen:
                return candidate
        return DateCandidate(self.source or "", "chosen", self.chosen)

    def candidates_json(self) -> str:
        return json.dumps([c.to_json() for c in self.candidates])

    @staticmethod
    def candidates_from_json(raw: str | None) -> tuple[DateCandidate, ...]:
        if not raw:
            return ()
        try:
            items = json.loads(raw)
        except ValueError:
            return ()
        out: list[DateCandidate] = []
        for item in items if isinstance(items, list) else []:
            if isinstance(item, Mapping) and {"source", "key", "value"} <= set(item):
                out.append(DateCandidate.from_json(item))
        return tuple(out)


@dataclass(frozen=True)
class FileMetadata:
    """What the bytes of one file said, before any judgement.

    `container` is `jpeg`, `heif`, `quicktime` or `unknown`. `exif` and
    `quicktime` map tag names to their raw string values exactly as found;
    `defects` lists what could not be read, in words, for the audit line.
    """

    container: str
    exif: dict[str, str] = field(default_factory=dict)
    quicktime: dict[str, str] = field(default_factory=dict)
    content_identifier: str | None = None
    defects: tuple[str, ...] = ()
    #: Slice 13 (`photoflow.classify`): what the EXIF says about the device
    #: that wrote the file. `camera_make` and `camera_model` are IFD0's
    #: Make and Model as written (None when absent); `has_maker_note` says
    #: the EXIF IFD carries a MakerNote of any make, `has_gps` that the GPS
    #: IFD exists and names a latitude and a longitude. A screenshot or a
    #: scan has none of these; a camera file has most of them.
    camera_make: str | None = None
    camera_model: str | None = None
    has_maker_note: bool = False
    has_gps: bool = False
    latitude: float | None = None
    longitude: float | None = None

    @property
    def has_camera_facts(self) -> bool:
        """Whether any of the four camera facts is present."""
        return bool(self.camera_make or self.camera_model or self.has_maker_note or self.has_gps)


# ----------------------------------------------------------------------
# Reading: entry point
# ----------------------------------------------------------------------


def read_metadata(data: bytes, *, filename: str | None = None) -> FileMetadata:
    """Every date tag and the Content Identifier the bytes carry.

    The container is detected from the bytes, never from `filename`; the
    name is only used to pick the order of attempts when the bytes are
    ambiguous (they never are for the formats here, but the cost is nil).
    Nothing raises: a parser failure becomes a `defects` entry.
    """
    container = _detect_container(data)
    defects: list[str] = []
    exif: dict[str, str] = {}
    quicktime: dict[str, str] = {}
    content_identifier: str | None = None
    camera = CameraFacts()
    try:
        if container == "jpeg":
            tiff = _jpeg_exif_segment(data)
            if tiff is not None:
                exif, content_identifier = _parse_tiff(tiff)
                camera = camera_facts(tiff)
            else:
                defects.append("no EXIF segment")
        elif container == "heif":
            tiff = _heif_exif_item(data)
            if tiff is not None:
                exif, content_identifier = _parse_tiff(tiff)
                camera = camera_facts(tiff)
            else:
                defects.append("no EXIF item")
        elif container == "quicktime":
            quicktime, content_identifier = _parse_quicktime(data)
            if not any(key in quicktime for key in ("mvhd", "creationdate", "day")):
                defects.append("no QuickTime date atoms")
        else:
            defects.append("unrecognised container")
    except Exception as exc:  # noqa: BLE001 - the contract is "never raise"
        defects.append(f"{type(exc).__name__} while reading {container}")
    position = (
        _quicktime_position(quicktime.get("location"))
        if container == "quicktime" else (camera.latitude, camera.longitude)
    )
    return FileMetadata(
        container=container,
        exif=exif,
        quicktime=quicktime,
        content_identifier=content_identifier,
        defects=tuple(defects),
        camera_make=camera.make,
        camera_model=camera.model,
        has_maker_note=camera.has_maker_note,
        has_gps=camera.has_gps or all(v is not None for v in position),
        latitude=position[0],
        longitude=position[1],
    )


def camera_facts_of(data: bytes) -> CameraFacts:
    """The camera facts (slice 13) of one file's bytes: a JPEG's APP1, a HEIC's Exif item or a PNG's `eXIf` chunk.

    Separate from `read_metadata` so the PNG container, which the dates pass
    does not read, still yields what it says about the device. Never
    raises; a container with no EXIF, or one not read here, is all absent.
    """
    try:
        container = _detect_container(data)
        if container == "jpeg":
            tiff = _jpeg_exif_segment(data)
        elif container == "heif":
            tiff = _heif_exif_item(data)
        elif data[:8] == _PNG_SIGNATURE:
            tiff = _png_exif_chunk(data)
        else:
            tiff = None
    except Exception:  # noqa: BLE001 - the contract is "never raise"
        return CameraFacts()
    return camera_facts(tiff) if tiff is not None else CameraFacts()


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png_exif_chunk(data: bytes) -> bytes | None:
    """The TIFF bytes of a PNG's `eXIf` chunk (PNG 1.5, what Pillow and the screenshot tools that keep EXIF write), or None.

    Stops at `IDAT`: the chunk, when present, precedes the image data. A
    chunk written with the JPEG-style `Exif\0\0` prefix is accepted too.
    """
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        start, end = pos + 8, pos + 8 + length
        if kind == b"eXIf":
            payload = data[start:end]
            return payload[6:] if payload[:6] == b"Exif\x00\x00" else payload
        if kind in (b"IDAT", b"IEND"):
            return None
        pos = end + 4
    return None


def _detect_container(data: bytes) -> str:
    if data[:2] == b"\xff\xd8":
        return "jpeg"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        compatible = data[16:min(len(data), 64)]
        if brand in _HEIF_BRANDS or any(b in compatible for b in _HEIF_BRANDS):
            return "heif"
        return "quicktime"
    if len(data) >= 8 and data[4:8] in (b"moov", b"mdat", b"wide", b"free", b"skip"):
        # A QuickTime file with no ftyp (older cameras, some exporters).
        return "quicktime"
    return "unknown"


_HEIF_BRANDS = (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis", b"avif")


# ----------------------------------------------------------------------
# Reading: ISO BMFF boxes (HEIF and QuickTime share the walk)
# ----------------------------------------------------------------------


def _boxes(data: bytes, start: int, end: int) -> Iterable[tuple[bytes, int, int]]:
    """Yield `(type, payload_start, payload_end)` for each box in a range.

    Stops silently at the first malformed header, which is how a truncated
    file yields the tags before the cut rather than an exception.
    """
    pos = start
    while pos + 8 <= end:
        size = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        header = 8
        if size == 1:
            if pos + 16 > end:
                return
            size = struct.unpack(">Q", data[pos + 8:pos + 16])[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            return
        yield kind, pos + header, pos + size
        pos += size


def _find_box(data: bytes, start: int, end: int, kind: bytes) -> tuple[int, int] | None:
    for found, s, e in _boxes(data, start, end):
        if found == kind:
            return s, e
    return None


def _heif_exif_item(data: bytes) -> bytes | None:
    """The TIFF bytes of a HEIF file's `Exif` item, or None.

    `meta` is a full box; `iinf` says which item id is the EXIF one; `iloc`
    says where its bytes are (an absolute file offset, or an offset inside
    `idat`); the item payload starts with a 4-byte count of bytes to skip
    before the TIFF header.
    """
    meta = _find_box(data, 0, len(data), b"meta")
    if meta is None:
        return None
    meta_start, meta_end = meta[0] + 4, meta[1]  # skip version and flags
    iinf = _find_box(data, meta_start, meta_end, b"iinf")
    iloc = _find_box(data, meta_start, meta_end, b"iloc")
    if iinf is None or iloc is None:
        return None
    exif_id = _heif_exif_item_id(data, *iinf)
    if exif_id is None:
        return None
    extents = _heif_item_extents(data, *iloc, exif_id)
    if not extents:
        return None
    payload = bytearray()
    for method, offset, length in extents:
        if method == 0:
            s = offset
        elif method == 1:
            idat = _find_box(data, meta_start, meta_end, b"idat")
            if idat is None:
                return None
            s = idat[0] + offset
        else:
            return None
        if s < 0 or s + length > len(data):
            return None
        payload += data[s:s + length]
    if len(payload) < 4:
        return None
    skip = struct.unpack(">I", payload[:4])[0]
    tiff_start = 4 + skip
    if tiff_start >= len(payload):
        return None
    return bytes(payload[tiff_start:])


def _heif_exif_item_id(data: bytes, start: int, end: int) -> int | None:
    version = data[start]
    pos = start + 4
    if version == 0:
        pos += 2
    else:
        pos += 4
    for kind, s, e in _boxes(data, pos, end):
        if kind != b"infe" or e - s < 8:
            continue
        infe_version = data[s]
        p = s + 4
        if infe_version >= 2:
            if infe_version == 2:
                item_id = struct.unpack(">H", data[p:p + 2])[0]
                p += 2
            else:
                item_id = struct.unpack(">I", data[p:p + 4])[0]
                p += 4
            p += 2  # item_protection_index
            item_type = data[p:p + 4]
            if item_type == b"Exif":
                return item_id
    return None


def _heif_item_extents(
    data: bytes, start: int, end: int, wanted: int
) -> list[tuple[int, int, int]]:
    version = data[start]
    pos = start + 4
    sizes = data[pos]
    offset_size, length_size = sizes >> 4, sizes & 0xF
    base_offset_size = data[pos + 1] >> 4
    index_size = (data[pos + 1] & 0xF) if version in (1, 2) else 0
    pos += 2
    if version < 2:
        count = struct.unpack(">H", data[pos:pos + 2])[0]
        pos += 2
    else:
        count = struct.unpack(">I", data[pos:pos + 4])[0]
        pos += 4

    def read(n: int) -> int:
        nonlocal pos
        if n == 0:
            return 0
        value = int.from_bytes(data[pos:pos + n], "big")
        pos += n
        return value

    for _ in range(count):
        if pos >= end:
            break  # a count the data cannot hold: stop, do not spin
        if version < 2:
            item_id = read(2)
        else:
            item_id = read(4)
        method = 0
        if version in (1, 2):
            method = read(2) & 0xF
        read(2)  # data_reference_index
        base = read(base_offset_size)
        extent_count = read(2)
        extents: list[tuple[int, int, int]] = []
        for _ in range(extent_count):
            if index_size:
                read(index_size)
            offset = read(offset_size)
            length = read(length_size)
            extents.append((method, base + offset, length))
        if item_id == wanted:
            return extents
    return []


# ----------------------------------------------------------------------
# Reading: JPEG and TIFF/EXIF
# ----------------------------------------------------------------------


def _jpeg_exif_segment(data: bytes) -> bytes | None:
    """The TIFF bytes inside the first APP1 Exif segment, or None."""
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            return None
        marker = data[pos + 1]
        if marker == 0xD8 or 0xD0 <= marker <= 0xD7 or marker == 0x01 or marker == 0xFF:
            pos += 2 if marker != 0xFF else 1
            continue
        if marker in (0xDA, 0xD9):  # start of scan, end of image
            return None
        length = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        seg_start, seg_end = pos + 4, pos + 2 + length
        if marker == 0xE1 and data[seg_start:seg_start + 6] == b"Exif\x00\x00":
            return data[seg_start + 6:seg_end]
        pos = seg_end
    return None


_EXIF_TAGS_IFD0 = {0x0132: "DateTime", 0x9010: "OffsetTime"}
_EXIF_TAGS_EXIF = {
    0x9003: "DateTimeOriginal",
    0x9004: "CreateDate",
    0x9010: "OffsetTime",
    0x9011: "OffsetTimeOriginal",
    0x9012: "OffsetTimeDigitized",
    0x9290: "SubSecTime",
    0x9291: "SubSecTimeOriginal",
    0x9292: "SubSecTimeDigitized",
}
_TAG_EXIF_IFD = 0x8769
_TAG_MAKER_NOTE = 0x927C
_TAG_MAKE = 0x010F
_TAG_MODEL = 0x0110
_TAG_GPS_IFD = 0x8825
_TAG_GPS_LATITUDE_REF = 0x0001
_TAG_GPS_LATITUDE = 0x0002
_TAG_GPS_LONGITUDE_REF = 0x0003
_TAG_GPS_LONGITUDE = 0x0004
_APPLE_MAKER_NOTE_TAG_CONTENT_ID = 0x0011
_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8}


def _parse_tiff(tiff: bytes) -> tuple[dict[str, str], str | None]:
    """IFD0 and the EXIF sub-IFD: the date tags, and the Apple Content Identifier."""
    if len(tiff) < 8:
        return {}, None
    order = {b"II": "<", b"MM": ">"}.get(tiff[:2])
    if order is None:
        return {}, None
    ifd0_offset = struct.unpack(order + "I", tiff[4:8])[0]
    tags: dict[str, str] = {}
    ifd0 = _parse_ifd(tiff, 0, ifd0_offset, order)
    for tag, name in _EXIF_TAGS_IFD0.items():
        value = _ascii(ifd0.get(tag))
        if value:
            tags.setdefault(name, value)
    content_identifier: str | None = None
    pointer = ifd0.get(_TAG_EXIF_IFD)
    if pointer is not None and pointer[0] in (3, 4):
        exif_ifd = _parse_ifd(tiff, 0, _first_int(pointer, order), order)
        for tag, name in _EXIF_TAGS_EXIF.items():
            value = _ascii(exif_ifd.get(tag))
            if value:
                tags[name] = value
        maker = exif_ifd.get(_TAG_MAKER_NOTE)
        if maker is not None:
            content_identifier = _apple_maker_note_content_id(maker[2])
    return tags, content_identifier


@dataclass(frozen=True)
class CameraFacts:
    """What IFD0, the EXIF IFD and the GPS IFD say about the device (slice 13). See `FileMetadata`.

    Slice 20 adds the position itself: `latitude` and `longitude` in
    decimal degrees (south and west negative) when the GPS IFD carries
    both with their references; None otherwise. `has_gps` stays what it
    was, the tags' presence, so the classify rule reads as before.
    """

    make: str | None = None
    model: str | None = None
    has_maker_note: bool = False
    has_gps: bool = False
    latitude: float | None = None
    longitude: float | None = None


def camera_facts(tiff: bytes) -> CameraFacts:
    """The camera facts of one TIFF blob (the EXIF payload). Never raises; absent is False or None."""
    try:
        if len(tiff) < 8:
            return CameraFacts()
        order = {b"II": "<", b"MM": ">"}.get(tiff[:2])
        if order is None:
            return CameraFacts()
        ifd0 = _parse_ifd(tiff, 0, struct.unpack(order + "I", tiff[4:8])[0], order)
        make = _ascii(ifd0.get(_TAG_MAKE))
        model = _ascii(ifd0.get(_TAG_MODEL))
        has_maker_note = False
        pointer = ifd0.get(_TAG_EXIF_IFD)
        if pointer is not None and pointer[0] in (3, 4):
            exif_ifd = _parse_ifd(tiff, 0, _first_int(pointer, order), order)
            maker = exif_ifd.get(_TAG_MAKER_NOTE)
            has_maker_note = maker is not None and len(maker[2]) > 0
        has_gps = False
        latitude = longitude = None
        gps_pointer = ifd0.get(_TAG_GPS_IFD)
        if gps_pointer is not None and gps_pointer[0] in (3, 4):
            gps_ifd = _parse_ifd(tiff, 0, _first_int(gps_pointer, order), order)
            has_gps = _TAG_GPS_LATITUDE in gps_ifd and _TAG_GPS_LONGITUDE in gps_ifd
            if has_gps:
                latitude = _gps_degrees(gps_ifd.get(_TAG_GPS_LATITUDE), gps_ifd.get(_TAG_GPS_LATITUDE_REF), order, "S")
                longitude = _gps_degrees(gps_ifd.get(_TAG_GPS_LONGITUDE), gps_ifd.get(_TAG_GPS_LONGITUDE_REF), order, "W")
                if latitude is None or longitude is None or not (-90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0):
                    latitude = longitude = None
        return CameraFacts(make=make, model=model, has_maker_note=has_maker_note, has_gps=has_gps, latitude=latitude, longitude=longitude)
    except Exception:  # noqa: BLE001 - the contract is "never raise"
        return CameraFacts()


def _gps_degrees(
    entry: tuple[int, int, bytes] | None, ref: tuple[int, int, bytes] | None, order: str, negative_ref: str
) -> float | None:
    """Three RATIONALs (degrees, minutes, seconds) and their reference letter as signed decimal degrees; None when malformed."""
    if entry is None or entry[0] != 5 or entry[1] < 3 or len(entry[2]) < 24:
        return None
    parts: list[float] = []
    for i in range(3):
        numerator, denominator = struct.unpack(order + "II", entry[2][i * 8 : i * 8 + 8])
        if denominator == 0:
            if numerator == 0:
                parts.append(0.0)
                continue
            return None
        parts.append(numerator / denominator)
    value = parts[0] + parts[1] / 60.0 + parts[2] / 3600.0
    letter = (_ascii(ref) or "").upper()[:1]
    return -value if letter == negative_ref else value


def _parse_ifd(
    data: bytes, base: int, offset: int, order: str
) -> dict[int, tuple[int, int, bytes]]:
    """One IFD as `{tag: (type, count, raw bytes)}`; offsets are relative to `base`."""
    out: dict[int, tuple[int, int, bytes]] = {}
    pos = base + offset
    if pos < 0 or pos + 2 > len(data):
        return out
    count = struct.unpack(order + "H", data[pos:pos + 2])[0]
    pos += 2
    for _ in range(count):
        if pos + 12 > len(data):
            break
        tag, kind, n = struct.unpack(order + "HHI", data[pos:pos + 8])
        size = _TYPE_SIZES.get(kind, 1) * n
        if size <= 4:
            raw = data[pos + 8:pos + 8 + size]
        else:
            value_offset = struct.unpack(order + "I", data[pos + 8:pos + 12])[0]
            start = base + value_offset
            raw = data[start:start + size] if 0 <= start <= len(data) else b""
        out[tag] = (kind, n, raw)
        pos += 12
    return out


def _first_int(entry: tuple[int, int, bytes], order: str) -> int:
    kind, _, raw = entry
    if kind == 3 and len(raw) >= 2:
        return struct.unpack(order + "H", raw[:2])[0]
    if len(raw) >= 4:
        return struct.unpack(order + "I", raw[:4])[0]
    return 0


def _ascii(entry: tuple[int, int, bytes] | None) -> str | None:
    if entry is None:
        return None
    raw = entry[2].split(b"\x00", 1)[0]
    try:
        return raw.decode("ascii").strip() or None
    except UnicodeDecodeError:
        return raw.decode("latin-1").strip() or None


def _apple_maker_note_content_id(note: bytes) -> str | None:
    """The Content Identifier in an Apple MakerNote, or None for any other make."""
    if not note.startswith(b"Apple iOS\x00"):
        return None
    order = {b"II": "<", b"MM": ">"}.get(note[12:14])
    if order is None:
        return None
    entries = _parse_ifd(note, 0, 14, order)
    return _ascii(entries.get(_APPLE_MAKER_NOTE_TAG_CONTENT_ID))


# ----------------------------------------------------------------------
# Reading: QuickTime and MP4
# ----------------------------------------------------------------------

_QT_EPOCH = datetime(1904, 1, 1, tzinfo=UTC)
_QT_KEY_CREATION_DATE = "com.apple.quicktime.creationdate"
_QT_KEY_CONTENT_ID = "com.apple.quicktime.content.identifier"
_QT_KEY_LOCATION = "com.apple.quicktime.location.ISO6709"


def _parse_quicktime(data: bytes) -> tuple[dict[str, str], str | None]:
    tags: dict[str, str] = {}
    content_identifier: str | None = None
    moov = _find_box(data, 0, len(data), b"moov")
    if moov is None:
        return tags, None
    for kind, s, e in _boxes(data, *moov):
        if kind == b"mvhd":
            created = _mvhd_creation_time(data, s, e)
            if created is not None:
                tags["mvhd"] = created
        elif kind == b"meta":
            found = _qt_meta_items(data, s, e)
            content_identifier = found.pop(_QT_KEY_CONTENT_ID, content_identifier)
            if _QT_KEY_LOCATION in found:
                tags.setdefault("location", found[_QT_KEY_LOCATION])
            if _QT_KEY_CREATION_DATE in found:
                tags["creationdate"] = found[_QT_KEY_CREATION_DATE]
            if "©day" in found:
                tags.setdefault("day", found["©day"])
        elif kind == b"udta":
            for ukind, us, ue in _boxes(data, s, e):
                if ukind == b"\xa9day":
                    text = _udta_text(data, us, ue)
                    if text:
                        tags.setdefault("day", text)
                elif ukind == b"meta":
                    found = _qt_meta_items(data, us, ue)
                    content_identifier = found.pop(_QT_KEY_CONTENT_ID, content_identifier)
                    if _QT_KEY_LOCATION in found:
                        tags.setdefault("location", found[_QT_KEY_LOCATION])
                    if _QT_KEY_CREATION_DATE in found:
                        tags.setdefault("creationdate", found[_QT_KEY_CREATION_DATE])
                    if "©day" in found:
                        tags.setdefault("day", found["©day"])
    return tags, content_identifier


def _quicktime_position(raw: str | None) -> tuple[float | None, float | None]:
    """Apple's signed decimal-degree ISO 6709 location, optionally with altitude."""
    if raw is None:
        return None, None
    match = re.fullmatch(
        r"([+-]\d{2}(?:\.\d+)?)([+-]\d{3}(?:\.\d+)?)(?:[+-]\d+(?:\.\d+)?)?/", raw
    )
    if match is None:
        return None, None
    lat, lon = map(float, match.groups())
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else (None, None)


def _mvhd_creation_time(data: bytes, start: int, end: int) -> str | None:
    if end - start < 20:
        return None
    version = data[start]
    if version == 1:
        if end - start < 28:
            return None
        seconds = struct.unpack(">Q", data[start + 4:start + 12])[0]
    else:
        seconds = struct.unpack(">I", data[start + 4:start + 8])[0]
    if seconds == 0:
        return None
    try:
        moment = _QT_EPOCH + timedelta(seconds=seconds)
    except OverflowError:
        return None
    return moment.isoformat()


def _qt_meta_items(data: bytes, start: int, end: int) -> dict[str, str]:
    """The `keys` and `ilst` of a `meta` atom, as `{key name: text}`.

    A QuickTime `meta` under `moov` is a plain atom whose first child is
    `hdlr`; an MP4 `meta` is a full box with four bytes of version and flags
    first. Told apart by looking at what the first eight bytes claim to be.
    """
    if end - start >= 12 and data[start + 4:start + 8] in (b"hdlr", b"keys", b"ilst", b"mhdr"):
        body_start = start
    else:
        body_start = start + 4
    keys: list[str] = []
    items: dict[str, str] = {}
    ilst: tuple[int, int] | None = None
    for kind, s, e in _boxes(data, body_start, end):
        if kind == b"keys":
            keys = _qt_keys(data, s, e)
        elif kind == b"ilst":
            ilst = (s, e)
    if ilst is None:
        return items
    for kind, s, e in _boxes(data, *ilst):
        index = struct.unpack(">I", kind)[0]
        if 1 <= index <= len(keys):
            name = keys[index - 1]
        else:
            name = kind.decode("latin-1").replace("\xa9", "©")
        value = _first_data_text(data, s, e)
        if value is not None:
            items.setdefault(name, value)
    return items


def _qt_keys(data: bytes, start: int, end: int) -> list[str]:
    if end - start < 8:
        return []
    count = struct.unpack(">I", data[start + 4:start + 8])[0]
    out: list[str] = []
    pos = start + 8
    for _ in range(count):
        if pos + 8 > end:
            break
        size = struct.unpack(">I", data[pos:pos + 4])[0]
        if size < 8 or pos + size > end:
            break
        namespace = data[pos + 4:pos + 8]
        name = data[pos + 8:pos + size].decode("utf-8", "replace")
        out.append(name if namespace == b"mdta" else f"{namespace.decode('latin-1')}:{name}")
        pos += size
    return out


def _first_data_text(data: bytes, start: int, end: int) -> str | None:
    for kind, s, e in _boxes(data, start, end):
        if kind == b"data" and e - s >= 8:
            type_indicator = struct.unpack(">I", data[s:s + 4])[0] & 0xFFFFFF
            payload = data[s + 8:e]
            if type_indicator in (0, 1):  # implicit/UTF-8
                return payload.decode("utf-8", "replace").strip("\x00 ") or None
            if type_indicator == 2:  # UTF-16
                return payload.decode("utf-16-be", "replace").strip("\x00 ") or None
            return None
    return None


def _udta_text(data: bytes, start: int, end: int) -> str | None:
    """A classic `©xxx` user-data atom: a 16-bit size, a 16-bit language, text."""
    if end - start < 4:
        return None
    size = struct.unpack(">H", data[start:start + 2])[0]
    text = data[start + 4:start + 4 + size] if size else data[start + 4:end]
    return text.decode("utf-8", "replace").strip("\x00 ") or None


# ----------------------------------------------------------------------
# Candidates
# ----------------------------------------------------------------------

_EXIF_DATE = re.compile(r"^(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})")
_OFFSET = re.compile(r"([+-])(\d{2}):?(\d{2})$")


def candidates_from_metadata(meta: FileMetadata) -> list[DateCandidate]:
    """The trustworthy candidates one file's own bytes offer, in priority order.

    EXIF: DateTimeOriginal, then CreateDate (DateTimeDigitized), then
    DateTime, each joined with its own OffsetTime tag when present.
    QuickTime: `creationdate` (Apple's key, with offset), then `©day`, then
    the `mvhd` time (UTC, and zero in files that never set it).
    """
    out: list[DateCandidate] = []
    for name, offset_name in (
        ("DateTimeOriginal", "OffsetTimeOriginal"),
        ("CreateDate", "OffsetTimeDigitized"),
        ("DateTime", "OffsetTime"),
    ):
        raw = meta.exif.get(name)
        if raw:
            value = _parse_exif_date(raw, meta.exif.get(offset_name))
            if value is not None:
                out.append(DateCandidate(SOURCE_EXIF, name, value))
    for name in ("creationdate", "day", "mvhd"):
        raw = meta.quicktime.get(name)
        if raw:
            value = _parse_iso_date(raw)
            if value is not None:
                out.append(DateCandidate(SOURCE_QUICKTIME, name, value))
    return out


def _parse_exif_date(raw: str, offset: str | None) -> str | None:
    match = _EXIF_DATE.match(raw.strip())
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(g) for g in match.groups())
    if year == 0 or month == 0 or day == 0:
        return None  # the "0000:00:00 00:00:00" sentinel
    try:
        moment = datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None
    zone = _parse_offset(offset) if offset else None
    if zone is not None:
        moment = moment.replace(tzinfo=zone)
    return moment.isoformat()


def _parse_offset(raw: str) -> timezone | None:
    text = raw.strip()
    if text.upper() == "Z":
        return UTC  # iOS writes the single letter "Z" for Greenwich time
    match = _OFFSET.search(text)
    if match is None:
        return None
    sign, hours, minutes = match.groups()
    delta = timedelta(hours=int(hours), minutes=int(minutes))
    if delta > timedelta(hours=14):
        return None
    return timezone(-delta if sign == "-" else delta)


def _parse_iso_date(raw: str) -> str | None:
    text = raw.strip()
    if text.endswith("z"):
        text = text[:-1] + "Z"
    if _EXIF_DATE.match(text):
        return _parse_exif_date(text, text[19:] if len(text) > 19 else None)
    # Apple writes "2025-04-12T14:03:22-0500"; fromisoformat on 3.12 reads
    # that, and the regex normalises the offset forms it does not.
    match = _OFFSET.search(text)
    if match is not None and ":" not in text[match.start():]:
        text = text[:match.start()] + f"{match.group(1)}{match.group(2)}:{match.group(3)}"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.year < 1900:
        return None
    return moment.isoformat()


_FILENAME_DATE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})[-_.:]?(\d{2})[-_.:]?(\d{2})"
    # A time may follow after up to four non-digits (" at ", "_", "T"), and
    # may itself be followed by more digits (milliseconds); a date alone
    # must not be the front of a longer run of digits.
    r"(?:\D{0,4}(\d{2})[-_.:]?(\d{2})[-_.:]?(\d{2})\d*|(?!\d))"
)


def filename_candidate(name: str | None) -> DateCandidate | None:
    """A date written into the filename (`IMG_20250412_140322`, `2025-04-12 14.03.22`), or None.

    A date alone is accepted at midnight; a time needs a full date before
    it. Impossible dates (month 13) and dates before 1990 are rejected
    rather than reported, because a run of digits that happens to look like
    a date is more likely a counter than a clock.
    """
    if not name:
        return None
    for match in _FILENAME_DATE.finditer(name):
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if year < 1990:
            continue
        try:
            if match.group(4) is not None:
                moment = datetime(
                    year, month, day,
                    int(match.group(4)), int(match.group(5)), int(match.group(6)),
                )
            else:
                moment = datetime(year, month, day)
        except ValueError:
            continue
        return DateCandidate(SOURCE_FILENAME, match.group(0), moment.isoformat())
    return None


# ----------------------------------------------------------------------
# Deciding
# ----------------------------------------------------------------------


def _position_zone(
    candidates: Sequence[DateCandidate], position: tuple[float, float] | None
) -> tzinfo | None:
    """The zone at `position`, only when no source recorded its own offset.

    mvhd UTC encodes an instant, not a civil zone, so it does not count.
    """
    if position is None:
        return None
    for candidate in candidates:
        if candidate.source in (SOURCE_EXIF, SOURCE_QUICKTIME) and candidate.key != "mvhd":
            try:
                if candidate.offset_known:
                    return None
            except ValueError:
                continue
    from photoflow.zones import zone_at
    return zone_at(*position)


def capture_zone(
    candidates: Sequence[DateCandidate],
    position: tuple[float, float] | None,
    *,
    tolerance: timedelta = DEFAULT_TOLERANCE,
    zone: tzinfo | None = None,
) -> tuple[tzinfo | None, str]:
    """The zone that reads a file's offsetless wall clock, and why.

    Returns (located, why). `located` is the zone from the position when it
    is the one in use, None when the configured `zone` is (or when there is
    no usable position). `why` is empty without a usable position.

    When an independent instant lets the pair be checked, the position's zone
    and the configured zone are both tried; if exactly one makes the pair
    agree that one is used (a camera left on home time, with a geotagger).
    Otherwise the position's zone is used.
    """
    gps = _position_zone(candidates, position)
    if gps is None:
        return None, ""
    by_gps = _decide_date(candidates, tolerance=tolerance, zone=gps).confidence == CONFIDENCE_HIGH
    if by_gps and zone is None:
        return gps, f"GPS timezone {gps} agrees with the instant"
    if zone is None:
        return gps, f"GPS timezone {gps}; no instant agrees under it"
    by_configured = (
        _decide_date(candidates, tolerance=tolerance, zone=zone).confidence == CONFIDENCE_HIGH
    )
    if by_gps and by_configured:
        return gps, f"GPS timezone {gps}; the configured zone {zone} agrees too"
    if by_gps:
        return gps, f"GPS timezone {gps} agrees with the instant; configured zone {zone} does not"
    if by_configured:
        return None, (
            f"configured timezone {zone} agrees with the instant; GPS timezone {gps} does not"
        )
    return gps, f"GPS timezone {gps}; no instant agrees under it or the configured zone {zone}"


def decide_date(
    candidates: Sequence[DateCandidate],
    *,
    tolerance: timedelta = DEFAULT_TOLERANCE,
    content_identifier: str | None = None,
    zone: tzinfo | None = None,
    position: tuple[float, float] | None = None,
) -> DateDecision:
    """Decide using the recorded zone, else the position's zone, else the configured one.

    For an offsetless file with a position, `capture_zone` picks between the
    position's zone and the configured zone; the note says which and why. A
    position never lowers confidence by itself. A choice made under the
    position's zone is stored as the capture-local wall clock, the same
    representation as an offsetless camera tag, so every filing/day consumer
    sees the local date. Original instant candidates stay intact for review.
    Recorded offsets and files without a position keep their existing behavior.
    """
    located, why = capture_zone(candidates, position, tolerance=tolerance, zone=zone)
    decision = _decide_date(
        candidates, tolerance=tolerance,
        content_identifier=content_identifier, zone=located or zone,
    )
    if why:
        note = f"{decision.note}; {why}" if decision.note else why
        decision = replace(decision, note=note)
    if located is not None and decision.chosen is not None:
        moment = datetime.fromisoformat(decision.chosen)
        if moment.tzinfo is not None:
            moment = moment.astimezone(located).replace(tzinfo=None)
        decision = replace(decision, chosen=moment.isoformat())
    return decision


def _decide_date(
    candidates: Sequence[DateCandidate],
    *,
    tolerance: timedelta = DEFAULT_TOLERANCE,
    content_identifier: str | None = None,
    zone: tzinfo | None = None,
) -> DateDecision:
    """One decision from every candidate seen. See the module docstring.

    `zone` is the GPS civil zone when available, otherwise the configured
    `[period] timezone`, used to read an offsetless wall clock. None means no such evidence: a
    naive candidate can then conflict with an instant but never agree
    with one.
    """
    ordered = _ordered(candidates)
    primaries = _primaries(ordered)
    trusted = [c for c in primaries if c.source in TRUSTED_SOURCES]

    agreeing: dict[int, list[DateCandidate]] = {}
    ambiguous: list[tuple[DateCandidate, DateCandidate]] = []
    for i, a in enumerate(trusted):
        for b in trusted[i + 1:]:
            verdict = compare(a, b, tolerance, zone=zone)
            if verdict == DISAGREE:
                return DateDecision(
                    confidence=CONFIDENCE_CONFLICT,
                    candidates=ordered,
                    content_identifier=content_identifier,
                    note=(
                        f"{a.source} {a.key} {a.value} and {b.source} {b.key} {b.value} "
                        f"disagree by more than {_seconds(tolerance)} seconds"
                    ),
                )
            if verdict == AGREE:
                agreeing.setdefault(i, []).append(b)
                agreeing.setdefault(trusted.index(b), []).append(a)
            else:
                ambiguous.append((a, b))

    if agreeing:
        # The best-ranked candidate that some other source confirms.
        index = min(agreeing)
        chosen = trusted[index]
        others = ", ".join(f"{c.source} {c.key}" for c in agreeing[index])
        return DateDecision(
            confidence=CONFIDENCE_HIGH,
            chosen=chosen.value,
            source=chosen.source,
            candidates=ordered,
            content_identifier=content_identifier,
            note=f"{chosen.source} {chosen.key} agrees with {others}",
        )
    if len(trusted) >= 2:
        # Every pair is ambiguous: a wall clock with no offset that only a
        # zone other than the configured one would reconcile with the
        # instant. Not a conflict, not agreement. One source's word.
        chosen = trusted[0]
        a, b = ambiguous[0]
        return DateDecision(
            confidence=CONFIDENCE_MEDIUM,
            chosen=chosen.value,
            source=chosen.source,
            candidates=ordered,
            content_identifier=content_identifier,
            note=(
                f"{chosen.source} {chosen.key} has no timezone; "
                f"{a.source} {a.key} {a.value} and {b.source} {b.key} {b.value} "
                f"{AMBIGUOUS_ZONE_NOTE}"
            ),
        )
    if len(trusted) == 1:
        chosen = trusted[0]
        return DateDecision(
            confidence=CONFIDENCE_MEDIUM,
            chosen=chosen.value,
            source=chosen.source,
            candidates=ordered,
            content_identifier=content_identifier,
            note=f"{chosen.source} {chosen.key} is the only trustworthy source",
        )
    weak = [c for c in primaries if c.source in (SOURCE_FILENAME, SOURCE_FILESYSTEM)]
    if weak:
        chosen = weak[0]
        what = "the filename" if chosen.source == SOURCE_FILENAME else "the file's modification time"
        return DateDecision(
            confidence=CONFIDENCE_LOW,
            chosen=chosen.value,
            source=chosen.source,
            candidates=ordered,
            content_identifier=content_identifier,
            note=f"no metadata date; {what} is the only evidence",
        )
    return DateDecision(
        confidence=CONFIDENCE_NONE,
        candidates=ordered,
        content_identifier=content_identifier,
        note="no date evidence at all",
    )


def pair_live_photo(
    still: DateDecision,
    video: DateDecision,
    *,
    still_file_id: int | None,
    tolerance: timedelta = DEFAULT_TOLERANCE,
    zone: tzinfo | None = None,
) -> tuple[DateDecision, DateDecision]:
    """Apply the Live Photo rule to a still and its video half.

    Only when both carry the same Content Identifier. Then the video takes
    the still's decision (chosen, source, confidence), keeping its own
    candidates and naming the still in `paired_with`. If the still has a
    chosen date and the video's own trustworthy primaries disagree with it
    beyond the tolerance, both halves are `conflict`. A still already in
    conflict puts its video half in conflict with it.

    Disagreement is `compare` saying `disagree`, and also `ambiguous` when
    the still is `high`: a high still's wall clock was confirmed in the
    supplied capture zone, so that zone is its zone, and a video instant that
    only some other offset would reconcile with it disagrees. For a still
    whose zone is not confirmed (`medium`), an ambiguous video is not a
    disagreement and shares the still's unpromoted decision.
    """
    if (
        still.content_identifier is None
        or video.content_identifier is None
        or still.content_identifier != video.content_identifier
    ):
        return still, video
    video_trusted = [
        c for c in _primaries(video.candidates) if c.source in TRUSTED_SOURCES
    ]
    chosen = still.chosen_candidate
    # Only a trustworthy still date can be contradicted: a still decided
    # from its filename or mtime has no date worth a conflict, and the
    # video half shares it as the spec says, low confidence and all.
    if chosen is not None and chosen.source in TRUSTED_SOURCES:
        for candidate in video_trusted:
            verdict = compare(chosen, candidate, tolerance, zone=zone)
            if verdict == DISAGREE or (verdict == AMBIGUOUS and still.confidence == CONFIDENCE_HIGH):
                note = (
                    f"Live Photo halves disagree: still {chosen.source} {chosen.key} "
                    f"{chosen.value}, video {candidate.source} {candidate.key} {candidate.value}"
                )
                return (
                    replace(still, confidence=CONFIDENCE_CONFLICT, chosen=None, source=None, note=note),
                    replace(
                        video,
                        confidence=CONFIDENCE_CONFLICT,
                        chosen=None,
                        source=None,
                        paired_with=still_file_id,
                        note=note,
                    ),
                )
    shared = replace(
        video,
        confidence=still.confidence,
        chosen=still.chosen,
        source=still.source,
        paired_with=still_file_id,
        note=_shared_note(still),
    )
    return still, shared


def _shared_note(still: DateDecision) -> str:
    """The video half's note when it shares the still's decision.

    A still held for a reason the note carries (a conflict, or the
    ambiguous-zone medium that `is_ambiguous_zone` finds by its marker)
    passes that reason on, so the video half is judged exactly as its
    still is and the pair is never split between staging and the library.
    """
    if still.is_conflict:
        return f"Live Photo still is in conflict: {still.note}"
    if is_ambiguous_zone(still.confidence, still.note):
        return f"Live Photo video half shares the still's decision: {still.note}"
    return "Live Photo video half shares the still's decision"


def _ordered(candidates: Sequence[DateCandidate]) -> tuple[DateCandidate, ...]:
    rank = {source: i for i, source in enumerate(SOURCES)}
    # A stable sort: within one source the caller's order (its priority) holds.
    return tuple(sorted(candidates, key=lambda c: rank.get(c.source, len(SOURCES))))


def _primaries(candidates: Sequence[DateCandidate]) -> list[DateCandidate]:
    """The first candidate of each source, in source order."""
    seen: set[str] = set()
    out: list[DateCandidate] = []
    for candidate in _ordered(candidates):
        if candidate.source in seen:
            continue
        seen.add(candidate.source)
        out.append(candidate)
    return out


def compare(
    a: DateCandidate, b: DateCandidate, tolerance: timedelta, *, zone: tzinfo | None = None
) -> str:
    """`AGREE`, `AMBIGUOUS` or `DISAGREE` for two candidates. See the module docstring.

    Two instants, or two wall clocks, are compared directly. A wall clock
    against an instant is read in `zone` first; only that reading can
    agree. Failing that, the pair is ambiguous if some plausible UTC
    offset would reconcile them and a disagreement otherwise. An
    unparseable value is a disagreement, never a crash.
    """
    try:
        x, y = a.moment, b.moment
    except ValueError:
        return DISAGREE
    if (x.tzinfo is None) == (y.tzinfo is None):
        return AGREE if abs(x - y) <= tolerance else DISAGREE
    naive, aware = (x, y) if x.tzinfo is None else (y, x)
    if zone is not None:
        try:
            located = naive.replace(tzinfo=zone)
            if abs(located - aware) <= tolerance:
                return AGREE
        except (ValueError, OverflowError):
            pass
    utc_wall = aware.astimezone(UTC).replace(tzinfo=None)
    if any(abs(naive - (utc_wall + offset)) <= tolerance for offset in _PLAUSIBLE_OFFSETS):
        return AMBIGUOUS
    return DISAGREE


def _seconds(delta: timedelta) -> int:
    return int(delta.total_seconds())
