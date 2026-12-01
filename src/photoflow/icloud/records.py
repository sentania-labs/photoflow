"Projection from Apple's raw CloudKit records into photoflow's own record."

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Mapping

__all__ = ["AssetObservation", "VideoComplement", "project_asset"]

#: The version keys photoflow reads. ORIGINAL is what Phase 1a downloads.
#:
#: The video-complement key is the Live Photo's MOV half, and it is projected
#: in full rather than probed for presence. Presence alone was a defensible
#: read of SPEC section 5's "how reliable is Live Photo pairing" question and a
#: wrong one: a boolean lets Phase 1b count how many stills *claim* a
#: complement, but Phase 1b's actual job is measuring Content Identifier
#: pairing and orphan rates against files that exist on disk. A corpus with
#: every sidecar missing cannot answer that, and the miss would only surface
#: after a live two-account download had already been spent. Upstream fetches
#: this version as a second file (the Live Photo `resOriginalVidCompl` version in `icloudpd/base.py`); so do we.
_ORIGINAL_PREFIX = "resOriginal"
_VIDEO_COMPLEMENT_PREFIX = "resOriginalVidCompl"


@dataclass(frozen=True)
class VideoComplement:
    """The MOV half of a Live Photo, as photoflow read it.

    Constructed whenever the master carries the version key at all, even when
    the URL is unreadable. That keeps the Phase 1b presence measurement honest:
    a still that claims a complement photoflow could not fetch is a different
    finding from a still that never had one, and collapsing the two would hide
    exactly the orphan case the pairing analysis is looking for.
    """

    #: Credential-bearing, like `AssetObservation.original_url`. Never logged.
    url: str | None = None
    byte_size: int | None = None
    checksum: str | None = None
    file_type: str | None = None

    @property
    def is_downloadable(self) -> bool:
        return bool(self.url)

    def audit_fields(self) -> dict[str, object]:
        """The allowlisted view. `url` is excluded, by construction."""
        return {
            "complement_byte_size": self.byte_size,
            "complement_checksum": self.checksum,
            "complement_file_type": self.file_type,
        }


@dataclass(frozen=True)
class AssetObservation:
    """What iCloud said about one asset, as photoflow read it."""

    asset_id: str
    filename: str | None
    item_type: str | None
    byte_size: int | None
    asset_date_utc: datetime | None
    added_date_utc: datetime | None

    #: How the asset date was obtained: "assetDate", "missing", or
    #: "unreadable". Never inferred, never defaulted to an epoch.
    asset_date_source: str

    #: The Live Photo's video half when the master record carries one, so the
    #: download path can stage it as a second file. None means Apple offered no
    #: video complement for this asset.
    video_complement: VideoComplement | None = None

    #: Credential-bearing. Excluded from `audit_fields` and never logged: a
    #: CloudKit download URL is a signed, fetchable capability for the asset.
    original_url: str | None = None

    #: Apple's own checksum for the original. Not a sha256 and never treated
    #: as one; recorded so a future phase can compare Apple's opinion with
    #: ours.
    original_checksum: str | None = None

    #: Field paths photoflow expected and could not read.
    defects: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_downloadable(self) -> bool:
        return bool(self.original_url)

    @property
    def has_video_complement(self) -> bool:
        """The Phase 1b pairing signal, unchanged in meaning from when it was
        a stored field: does the master record claim a video complement."""
        return self.video_complement is not None

    def content_version(self, role: str) -> str | None:
        """What identifies the bytes of one role as iCloud shows them now, or None.

        Apple's checksum for the still (`original`) or for the video half
        (`complement`). A record that carries no checksum is identified by its
        size and the asset's dates instead, so bytes hashed once stay current
        until one of those moves. With neither a checksum nor a size there is
        nothing to identify the bytes by, and None says so.
        """
        if role == "complement":
            half = self.video_complement
            if half is None:
                return None
            checksum, size = half.checksum, half.byte_size
        else:
            checksum, size = self.original_checksum, self.byte_size
        if checksum:
            return checksum
        if size is None:
            return None
        return f"no-checksum:{size}:{_iso_or_none(self.asset_date_utc)}:{_iso_or_none(self.added_date_utc)}"

    def audit_fields(self) -> dict[str, object]:
        """The allowlisted view that may reach a log line.

        Allowlist at the sink, not at the caller: the adapter emits *this*,
        never the observation, so a field added to the record does not become
        a field in the log by default. `original_url` and any future
        credential-bearing field stay out by construction.
        """
        return {
            "asset_id": self.asset_id,
            "filename": self.filename,
            "item_type": self.item_type,
            "byte_size": self.byte_size,
            "asset_date_utc": _iso_or_none(self.asset_date_utc),
            "added_date_utc": _iso_or_none(self.added_date_utc),
            "asset_date_source": self.asset_date_source,
            "has_video_complement": self.has_video_complement,
            "original_checksum": self.original_checksum,
            "defects": list(self.defects),
            **(self.video_complement.audit_fields() if self.video_complement else {}),
        }


def project_asset(
    master_record: Mapping[str, Any],
    asset_record: Mapping[str, Any],
) -> AssetObservation:
    """Read one CloudKit master/asset record pair. Total; never raises."""
    defects: list[str] = []

    asset_id = _string(master_record.get("recordName"))
    if asset_id is None:
        asset_id = _string(asset_record.get("recordName")) or "<unknown>"
        defects.append("master.recordName")

    master_fields = _fields(master_record)
    asset_fields = _fields(asset_record)

    filename = _decode_filename(master_fields.get("filenameEnc"), defects)
    item_type = _string(_value(master_fields.get("itemType")))
    if item_type is None:
        defects.append("master.itemType")

    original = _value(master_fields.get(f"{_ORIGINAL_PREFIX}Res"))
    if not isinstance(original, Mapping):
        original = _value(asset_fields.get(f"{_ORIGINAL_PREFIX}Res"))
    byte_size: int | None = None
    original_url: str | None = None
    original_checksum: str | None = None
    if isinstance(original, Mapping):
        byte_size = _integer(original.get("size"))
        original_url = _string(original.get("downloadURL"))
        original_checksum = _string(original.get("fileChecksum"))
        if original_checksum is None:
            defects.append("master.resOriginalRes.fileChecksum")
        if byte_size is None:
            defects.append("master.resOriginalRes.size")
        if original_url is None:
            defects.append("master.resOriginalRes.downloadURL")
    else:
        defects.append("master.resOriginalRes")

    asset_date_utc, asset_date_source = _millis_to_utc(asset_fields.get("assetDate"))
    if asset_date_source != "assetDate":
        defects.append(f"asset.assetDate ({asset_date_source})")
    added_date_utc, _ = _millis_to_utc(asset_fields.get("addedDate"))

    complement = _project_complement(master_fields, asset_fields, defects)

    return AssetObservation(
        asset_id=asset_id,
        filename=filename,
        item_type=item_type,
        byte_size=byte_size,
        asset_date_utc=asset_date_utc,
        added_date_utc=added_date_utc,
        asset_date_source=asset_date_source,
        video_complement=complement,
        original_url=original_url,
        original_checksum=original_checksum,
        defects=tuple(defects),
    )


def _project_complement(
    master_fields: Mapping[str, Any],
    asset_fields: Mapping[str, Any],
    defects: list[str],
) -> VideoComplement | None:
    """Read the Live Photo video half, if the record carries one.

    Absence is not a defect: most assets are not Live Photos, and recording a
    defect for every ordinary photo would drown the signal Phase 1b wants. A
    complement that is present but unreadable *is* a defect, because that is a
    sidecar photoflow will not be able to stage.
    """
    key = f"{_VIDEO_COMPLEMENT_PREFIX}Res"
    if key not in master_fields and key not in asset_fields:
        return None

    entry = _value(master_fields.get(key))
    if not isinstance(entry, Mapping):
        entry = _value(asset_fields.get(key))
    file_type = _string(
        _value(master_fields.get(f"{_VIDEO_COMPLEMENT_PREFIX}FileType"))
        or _value(asset_fields.get(f"{_VIDEO_COMPLEMENT_PREFIX}FileType"))
    )
    if not isinstance(entry, Mapping):
        defects.append(f"master.{key}")
        return VideoComplement(file_type=file_type)

    url = _string(entry.get("downloadURL"))
    if url is None:
        defects.append(f"master.{key}.downloadURL")
    checksum = _string(entry.get("fileChecksum"))
    if checksum is None:
        defects.append(f"master.{key}.fileChecksum")
    return VideoComplement(
        url=url,
        byte_size=_integer(entry.get("size")),
        checksum=checksum,
        file_type=file_type,
    )


def _fields(record: Mapping[str, Any]) -> Mapping[str, Any]:
    fields = record.get("fields")
    return fields if isinstance(fields, Mapping) else {}


def _value(entry: Any) -> Any:
    if isinstance(entry, Mapping):
        return entry.get("value")
    return None


def _string(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _decode_filename(entry: Any, defects: list[str]) -> str | None:
    """Decode `filenameEnc`, which arrives base64-encoded in practice.

    Upstream dispatches on the declared `type` (the filename
    parser in `PhotoAsset`) and raises on anything it does not know. Phase 1a would rather record the
    asset with no filename than lose it, so an undecodable name is a defect on
    a kept observation. Downstream can still place the asset by id.
    """
    if not isinstance(entry, Mapping):
        defects.append("master.filenameEnc")
        return None
    raw = entry.get("value")
    declared = entry.get("type")
    if not isinstance(raw, str) or not raw:
        defects.append("master.filenameEnc.value")
        return None
    if declared == "STRING":
        return raw
    try:
        return base64.b64decode(raw, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        defects.append(f"master.filenameEnc ({declared!r} undecodable)")
        return None


def _millis_to_utc(entry: Any) -> tuple[datetime | None, str]:
    """Apple's epoch-milliseconds field to an aware UTC datetime.

    Returns `(None, reason)` rather than an epoch datetime when the value is
    absent or unusable. This is the deliberate divergence from the pinned
    accessor's `datetime.fromtimestamp(0)` fallback: a naive epoch cannot
    participate in an aware comparison, and treating it as a real date files
    a dateless photo under 1970.
    """
    if entry is None:
        return None, "missing"
    raw = _value(entry)
    if raw is None:
        return None, "missing"
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None, "unreadable"
    try:
        return datetime.fromtimestamp(raw / 1000.0, tz=UTC), "assetDate"
    except (OverflowError, OSError, ValueError):
        return None, "unreadable"


def _iso_or_none(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None
