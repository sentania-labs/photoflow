"""The thumbnail cache and `photoflow thumbnails`: JPEG previews beside the catalog. No Qt.

Roadmap slice 9, steering spec section 6.2 ("thumbnail generation and
caching should not block imports or require AI inference") and the
`Thumbnails/` folder of the section 2 layout. The Browser grid paints only
what this cache holds, so a scroll through a hundred thousand files costs
file reads of small JPEGs and never a decode of an original.

The cache is a folder, `thumbnails_root_for(config)` (`[paths]
thumbnails_root`, default a `Thumbnails` folder beside the catalog file),
with one subfolder per size: `grid/` (long edge 256) and `preview/` (long
edge 1280), both JPEG. An entry is keyed by the `files.id` and the first
sixteen hex digits of the file's SHA-256, `<id>-<h16>.jpg`, so a file
whose bytes change (a repair, a re-stage) simply misses the cache and the
old entry is deleted by `invalidate` on the next pass. Nothing in the
catalog records the cache: the catalog says what the bytes are, the folder
says whether a thumbnail of those bytes exists, and the two cannot
disagree by construction.

A file that cannot be decoded gets a placeholder: a `<id>-<h16>.placeholder`
marker under `grid/` naming the reason (`unreadable` for bytes Pillow
rejects, `unsupported` for a HEIC when the HEIF decoder is not available,
`video` for a QuickTime or MP4 file, which gets a generic poster in the
grid and its own frame later). A marker is a settled outcome: the pass does
not try again until the bytes change. A file that is not on disk, or whose
bytes are not the catalog's, gets no entry and is reported `missing` with
the reason, so `photoflow verify` can say why, and the run is `incomplete`
rather than done.

Generation reads the whole file once, hashes the bytes it read (a thumbnail
is attributed to the bytes it was made from, never to the catalog's word
for them), writes the facts sidecar (`facts/<id>-<h16>.json`, slice 13:
the container, the pixel size and the EXIF camera facts of those bytes,
PNG `eXIf` included, so the classify pass reads the cache and never an
original; an entry made before the sidecar existed gets one on the next
pass without rendering again), decodes with Pillow (`pi_heif` registered when it imports,
which is the only HEIC path), honours the EXIF orientation, writes the
preview, derives the grid size from the preview, and installs each file
through a `.partial` rename so a crash leaves no half-written JPEG. Two
processes generating the same entry write the same bytes and the last
rename wins.

Two entry points. `run_thumbnails` is the pass `photoflow thumbnails` and
`sync` (last step) run: every recorded file of one source, one
`thumbnails.item` audit line per file with its outcome, one run row of
kind `thumbnails`, resumable because a present entry is skipped in a stat.
`thumbnail_batch` is what the window's engine runs at its lowest priority
between other jobs: at most `limit` generations, for named files (the
cells scrolled into view) or for whatever is still missing after a cursor
(`after_id`, the last row the previous batch visited, so a chain of
batches walks the catalog once and a row whose file is missing is tried
once per chain, not once per batch), with an audit line for every file
worked on, none for a row already present, and no run row; it returns
how much is left and where it stopped so the engine can queue the next
batch behind anything more urgent.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import threading
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TextIO

from photoflow import __version__
from photoflow.catalog import (
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_THUMBNAILS,
    RUN_STOPPED,
    Catalog,
    CopyRecord,
)
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.icloud.ports import AuditSink
from photoflow.metadata import camera_facts_of
from photoflow.pool import SERIAL, Pool, SerialPool
from photoflow.stop import stop_requested

__all__ = [
    "GRID_EDGE",
    "HEIC_SUPPORTED",
    "JPEG_QUALITY",
    "KIND_HEIF",
    "KIND_IMAGE",
    "KIND_UNKNOWN",
    "KIND_VIDEO",
    "OUTCOME_GENERATED",
    "OUTCOME_MISSING",
    "OUTCOME_PLACEHOLDER",
    "OUTCOME_PRESENT",
    "PLACEHOLDER_UNREADABLE",
    "PLACEHOLDER_UNSUPPORTED",
    "PLACEHOLDER_VIDEO",
    "PREVIEW_EDGE",
    "SIZE_GRID",
    "SIZE_PREVIEW",
    "SIZES",
    "THUMBNAILS_DIR",
    "THUMBNAILS_SCOPE",
    "BatchReport",
    "CacheView",
    "Lookup",
    "Outcome",
    "CachedFacts",
    "FACTS_FOLDER",
    "FACTS_SUFFIX",
    "ThumbnailCache",
    "ThumbnailError",
    "ThumbnailsReport",
    "cache_key",
    "container_of",
    "media_kind",
    "next_pending",
    "pending",
    "prepare_page",
    "read_facts",
    "render_thumbnails",
    "run_thumbnails",
    "thumbnail_batch",
    "thumbnails_root_for",
]

#: The two sizes, by long edge in pixels. The grid cell paints `grid`; the
#: preview page paints `preview`. Neither is ever upscaled: a small original
#: gets a thumbnail its own size.
GRID_EDGE = 256
PREVIEW_EDGE = 1280
SIZE_GRID = "grid"
SIZE_PREVIEW = "preview"
SIZES = {SIZE_GRID: GRID_EDGE, SIZE_PREVIEW: PREVIEW_EDGE}
JPEG_QUALITY = 85

#: The default cache folder, beside the catalog file (spec section 2).
THUMBNAILS_DIR = "Thumbnails"
PLACEHOLDER_SUFFIX = ".placeholder"
ENTRY_SUFFIX = ".jpg"
#: The facts sidecar (slice 13): `facts/<id>-<h16>.json`, written from the
#: same bytes the entry was made from, so the classify pass never opens an
#: original. Present for every picture entry and every non-video placeholder.
FACTS_FOLDER = "facts"
FACTS_SUFFIX = ".json"
FACTS_VERSION = 1

#: The `runs.period` text for a thumbnails pass.
THUMBNAILS_SCOPE = "every recorded file"

#: What a file's name says it is. The decoder decides the rest: a `.jpg`
#: that is not a JPEG is `unreadable`, not a video.
KIND_IMAGE = "image"
KIND_HEIF = "heif"
KIND_VIDEO = "video"
KIND_UNKNOWN = "unknown"
IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".jpe", ".png", ".gif", ".tif", ".tiff", ".bmp", ".webp", ".dng"})
HEIF_SUFFIXES = frozenset({".heic", ".heif", ".hif", ".avif"})
VIDEO_SUFFIXES = frozenset({".mov", ".mp4", ".m4v", ".3gp", ".avi", ".mkv", ".mts", ".m2ts", ".wmv"})

#: Why an entry is a placeholder rather than a picture.
PLACEHOLDER_UNREADABLE = "unreadable"
PLACEHOLDER_UNSUPPORTED = "unsupported"
PLACEHOLDER_VIDEO = "video"
PLACEHOLDER_REASONS = frozenset({PLACEHOLDER_UNREADABLE, PLACEHOLDER_UNSUPPORTED, PLACEHOLDER_VIDEO})

#: What one item came to. `present` is an entry already there (the resume
#: path); `generated` a new pair of JPEGs; `placeholder` a marker written
#: (reason in `Outcome.reason`); `missing` nothing written because the
#: bytes were not there to read (`file_missing`, `hash_mismatch`,
#: `read_failed`).
OUTCOME_GENERATED = "generated"
OUTCOME_PRESENT = "present"
OUTCOME_PLACEHOLDER = "placeholder"
OUTCOME_MISSING = "missing"
MISSING_FILE = "file_missing"
MISSING_HASH = "hash_mismatch"
MISSING_READ = "read_failed"
MISSING_WRITE = "write_failed"

#: What a lookup found: a JPEG to paint, a placeholder to draw, or nothing yet.
LOOKUP_READY = "ready"
LOOKUP_PLACEHOLDER = "placeholder"
LOOKUP_ABSENT = "absent"


def _register_heif() -> bool:
    """Teach Pillow HEIC if `pi_heif` is importable here. False otherwise.

    Import-time rather than per call, because registration is global to
    Pillow and cheap, and because the answer is a fact about this build
    that the self-test reports (`heic_decoder`).
    """
    try:
        import pi_heif
    except Exception:  # noqa: BLE001 - any failure means "no HEIC here"
        return False
    try:
        pi_heif.register_heif_opener()
    except Exception:  # noqa: BLE001
        return False
    return True


HEIC_SUPPORTED: bool = _register_heif()


class ThumbnailError(Exception):
    """The bytes could not be decoded into a picture."""


def thumbnails_root_for(config) -> Path:
    """`[paths] thumbnails_root`, or the documented default beside the catalog."""
    root = getattr(config, "thumbnails_root", None)
    if root is not None:
        return Path(root)
    return Path(config.catalog_path).parent / THUMBNAILS_DIR


def cache_key(file_id: int, sha256: str) -> str:
    """`<id>-<h16>`: the entry name for one file's current bytes."""
    return f"{int(file_id)}-{sha256[:16]}"


def media_kind(path: str | Path) -> str:
    suffix = Path(path).suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        return KIND_IMAGE
    if suffix in HEIF_SUFFIXES:
        return KIND_HEIF
    if suffix in VIDEO_SUFFIXES:
        return KIND_VIDEO
    return KIND_UNKNOWN


_CONTAINER_SUFFIXES = {
    ".png": "png",
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".jpe": "jpeg",
    ".heic": "heif",
    ".heif": "heif",
    ".hif": "heif",
    ".avif": "heif",
    ".gif": "gif",
    ".webp": "webp",
    ".bmp": "bmp",
    ".tif": "tiff",
    ".tiff": "tiff",
    ".mov": "quicktime",
    ".mp4": "quicktime",
    ".m4v": "quicktime",
}


def container_of(prefix: bytes, name: str) -> str:
    """The container from the first bytes, else from the suffix: `png`, `jpeg`, `heif`, ... or `unknown`."""
    if prefix[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if prefix[:2] == b"\xff\xd8":
        return "jpeg"
    if len(prefix) >= 12 and prefix[4:8] == b"ftyp":
        return "heif"
    if prefix[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if prefix[:4] == b"RIFF" and prefix[8:12] == b"WEBP":
        return "webp"
    if prefix[:2] == b"BM":
        return "bmp"
    if prefix[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    return _CONTAINER_SUFFIXES.get(Path(name).suffix.lower(), "unknown")


@dataclass(frozen=True)
class CachedFacts:
    """What the thumbnail pass learned about a file's bytes, kept beside the entry for the classify rules (slice 13).

    The container from the bytes, the pixel size as stored (None when
    Pillow could not read the header), and the four camera facts from the
    EXIF (`metadata.camera_facts_of`: a JPEG's APP1, a HEIC's Exif item, a
    PNG's `eXIf` chunk). Absent facts are None or False, so a PNG with no
    `eXIf` chunk reads as a PNG with no camera facts, and one with a chunk
    reads what it says.
    """

    container: str = "unknown"
    width: int | None = None
    height: int | None = None
    camera_make: str | None = None
    camera_model: str | None = None
    has_maker_note: bool = False
    has_gps: bool = False
    #: Slice 20: the GPS position in decimal degrees when the EXIF carries
    #: one, for the event clustering. `gps_read` says this sidecar was
    #: written by a build that reads the position, so a sidecar from before
    #: (both None, `gps_read` False) can be told from a file with no GPS.
    latitude: float | None = None
    longitude: float | None = None
    gps_read: bool = True

    def to_json(self) -> str:
        return json.dumps({"version": FACTS_VERSION, **asdict(self)}, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "CachedFacts":
        """Raises `ValueError` for anything that is not a sidecar this build wrote."""
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"not JSON: {exc}") from exc
        if not isinstance(raw, dict) or raw.get("version") != FACTS_VERSION:
            raise ValueError("not a facts sidecar of this version")
        try:
            return cls(
                container=str(raw.get("container") or "unknown"),
                width=int(raw["width"]) if raw.get("width") is not None else None,
                height=int(raw["height"]) if raw.get("height") is not None else None,
                camera_make=str(raw["camera_make"]) if raw.get("camera_make") else None,
                camera_model=str(raw["camera_model"]) if raw.get("camera_model") else None,
                has_maker_note=bool(raw.get("has_maker_note")),
                has_gps=bool(raw.get("has_gps")),
                latitude=float(raw["latitude"]) if raw.get("latitude") is not None else None,
                longitude=float(raw["longitude"]) if raw.get("longitude") is not None else None,
                gps_read=bool(raw.get("gps_read", False)),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"malformed facts sidecar: {exc}") from exc


def read_facts(data: bytes, name: str) -> CachedFacts:
    """The facts of one file's bytes. Pure; never raises.

    The pixel size comes from Pillow's lazy open of the bytes already in
    memory (the header only, no decode); a HEIC with no decoder or bytes
    Pillow rejects leave it None and the rules say "unknown".
    """
    camera = camera_facts_of(data)
    width = height = None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            width, height = (int(image.size[0]), int(image.size[1]))
    except Exception:  # noqa: BLE001 - any failure is "unknown"
        width = height = None
    return CachedFacts(
        container=container_of(data[:16], name),
        width=width,
        height=height,
        camera_make=camera.make,
        camera_model=camera.model,
        has_maker_note=camera.has_maker_note,
        has_gps=camera.has_gps,
        latitude=camera.latitude,
        longitude=camera.longitude,
    )


def render_thumbnails(data: bytes) -> tuple[bytes, bytes]:
    """Decode `data` once and return `(preview_jpeg, grid_jpeg)`. Pure.

    Raises `ThumbnailError` when Pillow cannot read the bytes. The preview
    is the orientation-corrected image fitted inside `PREVIEW_EDGE`; the
    grid entry is derived from the preview rather than decoded again.
    """
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(data)) as image:
            # A JPEG decodes at a reduced scale when asked, which is most of
            # the cost of a 12 megapixel original. Harmless for other formats.
            try:
                image.draft("RGB", (PREVIEW_EDGE * 2, PREVIEW_EDGE * 2))
            except Exception:  # noqa: BLE001 - draft is an optimisation only
                pass
            image.load()
            oriented = ImageOps.exif_transpose(image) or image
            preview = oriented.convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError, TypeError, SyntaxError, EOFError) as exc:
        raise ThumbnailError(f"{type(exc).__name__}: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - a decoder plugin's own exception class
        raise ThumbnailError(f"{type(exc).__name__}: {exc}") from exc

    preview.thumbnail((PREVIEW_EDGE, PREVIEW_EDGE), Image.Resampling.LANCZOS)
    grid = preview.copy()
    grid.thumbnail((GRID_EDGE, GRID_EDGE), Image.Resampling.LANCZOS)
    return _jpeg(preview), _jpeg(grid)


def _jpeg(image) -> bytes:
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    return out.getvalue()


@dataclass(frozen=True)
class Lookup:
    """What the cache holds for one file at one size."""

    status: str
    path: Path | None = None
    reason: str | None = None

    @property
    def ready(self) -> bool:
        return self.status == LOOKUP_READY


@dataclass(frozen=True)
class Outcome:
    """What generating one file came to: the audit line's `outcome` and `reason`."""

    outcome: str
    reason: str = ""
    message: str = ""


class ThumbnailCache:
    """The folder of JPEG entries and placeholder markers. See the module docstring."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    # -- paths -------------------------------------------------------------

    def folder(self, size: str) -> Path:
        if size not in SIZES:
            raise ValueError(f"unknown thumbnail size {size!r}; expected one of {sorted(SIZES)}")
        return self.root / size

    def path_for(self, file_id: int, sha256: str, size: str) -> Path:
        return self.folder(size) / (cache_key(file_id, sha256) + ENTRY_SUFFIX)

    def placeholder_path(self, file_id: int, sha256: str) -> Path:
        return self.folder(SIZE_GRID) / (cache_key(file_id, sha256) + PLACEHOLDER_SUFFIX)

    def facts_path(self, file_id: int, sha256: str) -> Path:
        return self.root / FACTS_FOLDER / (cache_key(file_id, sha256) + FACTS_SUFFIX)

    # -- reads -------------------------------------------------------------

    def lookup(self, file_id: int, sha256: str, size: str = SIZE_GRID) -> Lookup:
        """A JPEG to paint, a placeholder reason, or `absent` (generate on demand)."""
        path = self.path_for(file_id, sha256, size)
        if path.is_file():
            return Lookup(LOOKUP_READY, path=path)
        marker = self.placeholder_path(file_id, sha256)
        if marker.is_file():
            reason = self.placeholder_reason(marker)
            if reason == PLACEHOLDER_UNSUPPORTED and HEIC_SUPPORTED:
                # Written by a build with no HEIF decoder; this one has
                # one, so the entry can be made now.
                return Lookup(LOOKUP_ABSENT)
            return Lookup(LOOKUP_PLACEHOLDER, reason=reason)
        return Lookup(LOOKUP_ABSENT)

    def placeholder_reason(self, marker: Path) -> str:
        try:
            reason = marker.read_text(encoding="utf-8").strip()
        except OSError:
            return PLACEHOLDER_UNREADABLE
        return reason if reason in PLACEHOLDER_REASONS else PLACEHOLDER_UNREADABLE

    def facts(self, file_id: int, sha256: str) -> CachedFacts | None:
        """The facts sidecar of one entry, or None when there is none (or it cannot be read)."""
        try:
            return CachedFacts.from_json(self.facts_path(file_id, sha256).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def has(self, file_id: int, sha256: str) -> bool:
        """Pictures and facts present, or a placeholder this build cannot improve on: nothing for a pass to do.

        A video's marker needs no facts. Any other entry needs its facts
        sidecar too, so a cache made before slice 13 is completed by the
        next pass (the facts are written without rendering again).
        """
        marker = self.placeholder_path(file_id, sha256)
        if marker.is_file():
            reason = self.placeholder_reason(marker)
            if HEIC_SUPPORTED and reason == PLACEHOLDER_UNSUPPORTED:
                return False
            return reason == PLACEHOLDER_VIDEO or self.facts_path(file_id, sha256).is_file()
        return self._pictures_present(file_id, sha256) and self.facts_path(file_id, sha256).is_file()

    def _pictures_present(self, file_id: int, sha256: str) -> bool:
        return all(self.path_for(file_id, sha256, size).is_file() for size in SIZES)

    def _settled_marker(self, file_id: int, sha256: str) -> bool:
        marker = self.placeholder_path(file_id, sha256)
        if not marker.is_file():
            return False
        return not (HEIC_SUPPORTED and self.placeholder_reason(marker) == PLACEHOLDER_UNSUPPORTED)

    def index(self) -> dict[int, set[str]]:
        """Every file id with an entry, and the hash prefixes it has entries for.

        One directory listing of `grid/` (a placeholder lives there too),
        so a pass over a hundred thousand rows learns what is already done
        without a hundred thousand stats, and `invalidate` learns which
        entries belong to bytes the catalog no longer has.
        """
        found: dict[int, set[str]] = {}
        folder = self.folder(SIZE_GRID)
        if not folder.is_dir():
            return found
        with os.scandir(folder) as entries:
            for entry in entries:
                name = entry.name
                if name.endswith(ENTRY_SUFFIX):
                    stem = name[: -len(ENTRY_SUFFIX)]
                elif name.endswith(PLACEHOLDER_SUFFIX):
                    stem = name[: -len(PLACEHOLDER_SUFFIX)]
                else:
                    continue
                file_id, dash, prefix = stem.partition("-")
                if not dash or not file_id.isdigit() or len(prefix) != 16:
                    continue
                found.setdefault(int(file_id), set()).add(prefix)
        return found

    # -- writes ------------------------------------------------------------

    def generate(self, file_id: int, sha256: str, source: Path | str) -> Outcome:
        """Make both entries for one file from its bytes, or a placeholder, or nothing.

        The bytes read are hashed and must be the catalog's: an entry is
        never filed under a hash it was not made from.
        """
        if self.has(file_id, sha256):
            return Outcome(OUTCOME_PRESENT)
        path = Path(source)
        kind = media_kind(path)
        if kind == KIND_VIDEO:
            # Exists on disk or not, a video is a placeholder today; the
            # pass reports a missing video through verify like any file,
            # but the grid's poster does not depend on reading it.
            if not path.is_file():
                return Outcome(OUTCOME_MISSING, MISSING_FILE, f"{path} is not a file")
            return self._placeholder(file_id, sha256, PLACEHOLDER_VIDEO)
        try:
            if not path.is_file():
                return Outcome(OUTCOME_MISSING, MISSING_FILE, f"{path} is not a file")
            data = path.read_bytes()
        except OSError as exc:
            return Outcome(OUTCOME_MISSING, MISSING_READ, f"{type(exc).__name__}: {exc}")
        actual = hashlib.sha256(data).hexdigest()
        if actual != sha256:
            return Outcome(
                OUTCOME_MISSING,
                MISSING_HASH,
                f"bytes on disk hash to {actual[:12]}, the catalog says {sha256[:12]}",
            )
        # The facts first, from the bytes just read: the classify pass
        # reads these and the grid entry, never the original.
        try:
            self.write_facts(file_id, sha256, read_facts(data, path.name))
        except OSError as exc:
            return Outcome(OUTCOME_MISSING, MISSING_WRITE, f"{type(exc).__name__}: {exc}")
        if self._pictures_present(file_id, sha256) or self._settled_marker(file_id, sha256):
            # An entry from before the sidecar existed: now complete.
            return Outcome(OUTCOME_GENERATED, "", "facts added to an existing entry")
        if kind == KIND_HEIF and not HEIC_SUPPORTED:
            return self._placeholder(file_id, sha256, PLACEHOLDER_UNSUPPORTED, "no HEIF decoder in this build")
        try:
            preview, grid = render_thumbnails(data)
        except ThumbnailError as exc:
            return self._placeholder(file_id, sha256, PLACEHOLDER_UNREADABLE, str(exc))
        try:
            self._install(self.path_for(file_id, sha256, SIZE_PREVIEW), preview)
            self._install(self.path_for(file_id, sha256, SIZE_GRID), grid)
            marker = self.placeholder_path(file_id, sha256)
            if marker.exists():
                marker.unlink()
        except OSError as exc:
            # A full disk or a Windows permission error on the rename: this
            # item gets no entry and is tried again next time; the pass
            # goes on to the next file rather than failing whole.
            return Outcome(OUTCOME_MISSING, MISSING_WRITE, f"{type(exc).__name__}: {exc}")
        return Outcome(OUTCOME_GENERATED)

    def write_facts(self, file_id: int, sha256: str, facts: CachedFacts) -> None:
        """Install the facts sidecar of one entry (what `generate` does from the bytes it read)."""
        self._install(self.facts_path(file_id, sha256), facts.to_json().encode("utf-8"))

    def write_placeholder(self, file_id: int, sha256: str, reason: str) -> None:
        if reason not in PLACEHOLDER_REASONS:
            raise ValueError(f"unknown placeholder reason {reason!r}")
        self._install(self.placeholder_path(file_id, sha256), reason.encode("utf-8"))

    def _placeholder(self, file_id: int, sha256: str, reason: str, message: str = "") -> Outcome:
        try:
            self.write_placeholder(file_id, sha256, reason)
        except OSError as exc:
            return Outcome(OUTCOME_MISSING, MISSING_WRITE, f"{type(exc).__name__}: {exc}")
        return Outcome(OUTCOME_PLACEHOLDER, reason, message)

    def invalidate(self, file_id: int, keep_sha256: str | None, *, known: dict[int, set[str]] | None = None) -> int:
        """Delete every entry of one file made from other bytes. Returns how many.

        `known` is `index()` when the caller has it; otherwise the grid
        folder is listed for this id alone.
        """
        prefixes = (known if known is not None else self.index()).get(int(file_id), set())
        keep = keep_sha256[:16] if keep_sha256 else None
        removed = 0
        for prefix in sorted(prefixes):
            if prefix == keep:
                continue
            stem = f"{int(file_id)}-{prefix}"
            for path in (
                self.folder(SIZE_GRID) / (stem + ENTRY_SUFFIX),
                self.folder(SIZE_PREVIEW) / (stem + ENTRY_SUFFIX),
                self.folder(SIZE_GRID) / (stem + PLACEHOLDER_SUFFIX),
                self.root / FACTS_FOLDER / (stem + FACTS_SUFFIX),
            ):
                try:
                    path.unlink()
                except FileNotFoundError:
                    continue
                removed += 1
        return removed

    def _install(self, dest: Path, data: bytes) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        # One name per process and thread: the preparer's pool, the window's own
        # batch and a command line pass may all be making entries at once.
        partial = dest.with_name(f"{dest.name}.{os.getpid()}.{threading.get_ident()}.partial")
        with open(partial, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(partial, dest)


# ----------------------------------------------------------------------
# The passes
# ----------------------------------------------------------------------


@dataclass
class _Counts:
    files: int = 0
    generated: int = 0
    present: int = 0
    placeholder: int = 0
    missing: int = 0
    invalidated: int = 0
    remaining: int = 0
    #: True when a stop request ended the walk before its last row.
    stopped: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "files": self.files,
            "generated": self.generated,
            "present": self.present,
            "placeholder": self.placeholder,
            "missing": self.missing,
            "invalidated": self.invalidated,
            "remaining": self.remaining,
        }


@dataclass
class ThumbnailsReport:
    """The numeric outcome of one `photoflow thumbnails` pass, as the run row carries it."""

    status: RunStatus
    account: str = ""
    files: int = 0
    generated: int = 0
    present: int = 0
    placeholder: int = 0
    missing: int = 0
    invalidated: int = 0
    message: str = ""

    @property
    def exit_code(self) -> ExitCode:
        return exit_code_for(self.status)

    def counts(self) -> dict[str, object]:
        return {
            "files": self.files,
            "generated": self.generated,
            "present": self.present,
            "placeholder": self.placeholder,
            "missing": self.missing,
            "invalidated": self.invalidated,
        }


@dataclass
class BatchReport:
    """What one engine batch did, and how much the next one has left."""

    generated: int = 0
    present: int = 0
    placeholder: int = 0
    missing: int = 0
    invalidated: int = 0
    remaining: int = 0
    #: The files this batch touched (worked on, or found present when asked
    #: for by id), so the window can repaint their cells.
    file_ids: tuple[int, ...] = ()
    #: The last `files.id` a background batch visited: the next batch
    #: starts after it. 0 for a batch of named files.
    cursor: int = 0

    @property
    def done(self) -> bool:
        return self.remaining == 0


def run_thumbnails(
    config,
    *,
    account_name: str,
    sink: AuditSink,
    catalog: Catalog,
    stream: TextIO,
) -> ThumbnailsReport:
    """The pass over one source: every recorded file, one audit line each, one run row.

    `config` is `photoflow.cli.Config`, typed loosely so this module does
    not import the CLI it is called from; `source` and the thumbnails
    root are read. The run row is opened before the walk and closed from
    the actual outcome, or as interrupted or failed if the process
    escapes, the contract the other passes keep.
    """
    account = config.source(account_name)
    cache = ThumbnailCache(thumbnails_root_for(config))
    run_id = catalog.start_run(account=account.name, period=THUMBNAILS_SCOPE, kind=RUN_KIND_THUMBNAILS)
    sink.emit(
        "thumbnails.started",
        {
            "account": account.name,
            "photoflow_version": __version__,
            "thumbnails_root": str(cache.root),
            "heic_decoder": HEIC_SUPPORTED,
            "run_row": run_id,
        },
    )
    try:
        counts = _Counts()
        rows = catalog.copies_for_account(account.name)
        _process(rows, cache=cache, sink=sink, counts=counts, limit=None, invalidate=True, known=cache.index())
        report = ThumbnailsReport(
            status=RunStatus.OK,
            account=account.name,
            files=counts.files,
            generated=counts.generated,
            present=counts.present,
            placeholder=counts.placeholder,
            missing=counts.missing,
            invalidated=counts.invalidated,
        )
        if counts.missing:
            report.status = RunStatus.INCOMPLETE
            report.message = (
                f"{counts.missing} file(s) could not be read and have no thumbnail. "
                f"Run: photoflow verify --account {account.name}"
            )
        if counts.stopped:
            report.status = RunStatus.STOPPED
            report.message = "Stopped after the current photo. Run it again to continue."
        return _finish(sink, report, stream, catalog, run_id)
    except BaseException as exc:
        closed = catalog.run(run_id)
        if closed is not None and not closed.finished:
            interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
            catalog.finish_run(
                run_id,
                status=RUN_INCOMPLETE if interrupted else RUN_FAILED,
                counts={"interrupted": True} if interrupted else {"crashed": True},
            )
        raise


def thumbnail_batch(
    config,
    *,
    catalog: Catalog,
    sink: AuditSink,
    limit: int,
    file_ids: Sequence[int] | None = None,
    account_name: str | None = None,
    after_id: int = 0,
) -> BatchReport:
    """At most `limit` generations, then report what is left. No run row.

    With `file_ids` (the cells a scroll brought into view) only those rows
    are visited, in the order given, each checked with a stat rather than
    a listing of the cache, and `remaining` is how many of them the limit
    left untouched; a row already present is in `file_ids` of the report
    (its cell can be painted) and gets no audit line. Without, every
    recorded file of every source (or of `account_name`) with an id above
    `after_id` is visited in id order, present entries skipped silently
    from one listing of the cache, `cursor` is the last row visited, and
    `remaining` counts the rows after it the batch did not visit (present
    or not: only a visit can tell a complete entry from a half one), so
    the engine queues the next batch from the cursor and a chain walks the
    catalog once: a row whose file is missing is tried once per chain, and
    the chain ends only when a batch has visited the last row.
    """
    cache = ThumbnailCache(thumbnails_root_for(config))
    counts = _Counts()
    if file_ids is not None:
        rows = [copy for copy in (catalog.copy_by_id(int(file_id)) for file_id in file_ids) if copy is not None]
        touched, cursor = _process(
            rows, cache=cache, sink=sink, counts=counts, limit=max(0, int(limit)),
            invalidate=False, known=None, emit_present=False, report_present=True,
        )
        cursor = 0
    else:
        names = [account_name] if account_name is not None else list(config.source_names())
        rows = []
        for name in names:
            rows.extend(catalog.copies_for_account(name))
        rows = sorted((copy for copy in rows if copy.id is not None and copy.id > int(after_id)), key=lambda c: c.id)
        touched, cursor = _process(
            rows, cache=cache, sink=sink, counts=counts, limit=max(0, int(limit)),
            invalidate=True, known=cache.index(), emit_present=False, report_present=False,
        )
    return BatchReport(
        generated=counts.generated,
        present=counts.present,
        placeholder=counts.placeholder,
        missing=counts.missing,
        invalidated=counts.invalidated,
        remaining=counts.remaining,
        file_ids=tuple(touched),
        cursor=cursor,
    )


# ----------------------------------------------------------------------
# The background preparation's side the documented contract
# ----------------------------------------------------------------------

#: Rows read per query while looking for the next files that need an entry.
_SCAN_PAGE = 500


class CacheView:
    """What the cache folder holds, listed once and kept current as entries are made.

    The catalog does not record the cache (module docstring), so "which
    files still need a thumbnail" is the catalog's rows against a listing
    of `grid/`. The background preparation lists the folder once per sweep
    (`refresh`) and keeps the listing current in memory as it makes
    entries, instead of listing the whole folder for every few files.
    `whole` holds the entries a visit found complete (both sizes and the
    facts, or a placeholder this build cannot improve on): the listing
    alone cannot tell those from a half entry, so each is looked at once
    and then never again while the window is open.
    """

    def __init__(self, cache: ThumbnailCache) -> None:
        self.cache = cache
        self.known: dict[int, set[str]] = {}
        self.whole: set[tuple[int, str]] = set()

    def refresh(self) -> None:
        self.known = self.cache.index()
        self.whole = {key for key in self.whole if key[1] in self.known.get(key[0], set())}

    def listed(self, copy: CopyRecord) -> bool:
        """An entry or a placeholder of these bytes is in the listing (whole or not)."""
        return copy.id is not None and copy.sha256[:16] in self.known.get(copy.id, set())

    def settled(self, copy: CopyRecord) -> bool:
        """Nothing to make for this file. Looks at the folder the first time an entry is listed."""
        if copy.id is None:
            return True
        key = (copy.id, copy.sha256[:16])
        if key in self.whole:
            return True
        if self.listed(copy) and self.cache.has(copy.id, copy.sha256):
            self.whole.add(key)
            return True
        return False

    def made(self, copy: CopyRecord) -> None:
        if copy.id is not None:
            self.known.setdefault(copy.id, set()).add(copy.sha256[:16])
            self.whole.add((copy.id, copy.sha256[:16]))


def pending(catalog: Catalog, accounts: Sequence[str], view: CacheView) -> int:
    """How many recorded files of these sources have no entry and no placeholder listed for their bytes."""
    count = 0
    before: int | None = None
    while True:
        rows = catalog.copies_page(accounts, before_id=before, limit=_SCAN_PAGE * 4)
        if not rows:
            return count
        count += sum(1 for copy in rows if not view.listed(copy))
        before = rows[-1].id


def next_pending(catalog: Catalog, accounts: Sequence[str], *, before_id: int | None, limit: int) -> list[CopyRecord]:
    """The next page of recorded files, newest first below `before_id`.

    Every file is a candidate: only the cache folder says which still
    need an entry, and the caller asks its `CacheView` about each row.
    """
    return catalog.copies_page(accounts, before_id=before_id, limit=limit)


def prepare_page(
    copies: Iterable[CopyRecord],
    *,
    cache: ThumbnailCache,
    view: CacheView,
    sink: AuditSink,
    counts: _Counts,
    pool: Pool | SerialPool = SERIAL,
) -> tuple[list[int], list[int]]:
    """Make the entries of these files, one audit line each. Returns the ids worked on and the ids to try again later.

    The same per-file work as the pass: stale entries of other bytes are
    deleted first, the bytes read are hashed, and each file is installed
    through a `.partial` rename. A file that is not on disk (or not the
    catalog's bytes) gets no entry and comes back in the second list:
    during a check it may simply be on its way into the library, so it is
    tried again rather than settled. Looks for a stop request between
    files; `counts.stopped` says the page was cut short.

    With a `pool`, the files are read, decoded, resized and written by its
    threads, a few at a time; the audit lines, the counts and the listing
    stay on this thread and come out in the order the files were given.
    A stop request is looked for before each file is handed over, so the
    files already in hand are finished and recorded, never abandoned.
    """
    touched: list[int] = []
    retry: list[int] = []

    def handed_over() -> Iterable[CopyRecord]:
        for copy in copies:
            if copy.id is None:
                continue
            if stop_requested():
                counts.stopped = True
                return
            stale = cache.invalidate(copy.id, copy.sha256, known=view.known)
            if stale:
                counts.invalidated += stale
                view.known[copy.id] = {copy.sha256[:16]} & view.known.get(copy.id, set())
                sink.emit(
                    "thumbnails.invalidated",
                    {"account": copy.account, "file_id": copy.id, "path": copy.path, "entries": stale},
                )
            yield copy

    def make(copy: CopyRecord) -> Outcome:
        assert copy.id is not None
        return cache.generate(copy.id, copy.sha256, copy.path)

    with contextlib.closing(pool.map_ordered(make, handed_over())) as made:
        for copy, outcome in made:
            assert copy.id is not None
            counts.files += 1
            if outcome.outcome == OUTCOME_PRESENT:
                counts.present += 1
                view.made(copy)
                continue
            touched.append(copy.id)
            if outcome.outcome == OUTCOME_GENERATED:
                counts.generated += 1
                view.made(copy)
            elif outcome.outcome == OUTCOME_PLACEHOLDER:
                counts.placeholder += 1
                view.made(copy)
            else:
                counts.missing += 1
                retry.append(copy.id)
            _emit_item(sink, copy, outcome)
    return touched, retry


def _process(
    rows: Iterable[CopyRecord],
    *,
    cache: ThumbnailCache,
    sink: AuditSink,
    counts: _Counts,
    limit: int | None,
    invalidate: bool,
    known: dict[int, set[str]] | None,
    emit_present: bool = True,
    report_present: bool = False,
) -> tuple[list[int], int]:
    """Visit `rows` in order; stop after `limit` items needed work.

    Returns the ids touched and the last id visited. `known` is the
    cache's listing (`index()`), or None to stat each row instead, which
    is cheaper for a handful of named rows. A present row gets an audit
    line only when `emit_present` (the pass), and is in the touched list
    only when `report_present` (named rows, whose cells want repainting).
    """
    rows = list(rows)
    touched: list[int] = []
    worked = 0
    cursor = 0
    for position, copy in enumerate(rows):
        if copy.id is None:
            continue
        if stop_requested():
            # Between files, never inside one: a cache entry is written to
            # `.partial` and renamed, so the file just finished is whole and
            # the rest is left for the next run to pick up.
            counts.stopped = True
            counts.remaining = len(rows) - position
            break
        if invalidate and known is not None:
            stale = cache.invalidate(copy.id, copy.sha256, known=known)
            if stale:
                counts.invalidated += stale
                known[copy.id] = {copy.sha256[:16]} & known.get(copy.id, set())
                sink.emit(
                    "thumbnails.invalidated",
                    {"account": copy.account, "file_id": copy.id, "path": copy.path, "entries": stale},
                )
        if known is not None:
            present = copy.sha256[:16] in known.get(copy.id, set()) and cache.has(copy.id, copy.sha256)
        else:
            present = cache.has(copy.id, copy.sha256)
        if present:
            counts.files += 1
            counts.present += 1
            cursor = copy.id
            if report_present:
                touched.append(copy.id)
            if emit_present:
                _emit_item(sink, copy, Outcome(OUTCOME_PRESENT))
            continue
        if limit is not None and worked >= limit:
            # Every row not yet visited counts: the listing of `grid/`
            # cannot tell a complete entry from one whose preview is gone
            # or a marker this build can now improve on, and only the
            # `has` check made on a visit can. Counting conservatively
            # keeps the chain walking until a batch has visited the last
            # row, so the two-size cache completes; the number overstates
            # what is left to make when present rows lie ahead.
            counts.remaining = len(rows) - position
            break
        worked += 1
        counts.files += 1
        outcome = cache.generate(copy.id, copy.sha256, copy.path)
        touched.append(copy.id)
        cursor = copy.id
        if outcome.outcome == OUTCOME_GENERATED:
            counts.generated += 1
            if known is not None:
                known.setdefault(copy.id, set()).add(copy.sha256[:16])
        elif outcome.outcome == OUTCOME_PLACEHOLDER:
            counts.placeholder += 1
            if known is not None:
                known.setdefault(copy.id, set()).add(copy.sha256[:16])
        elif outcome.outcome == OUTCOME_PRESENT:
            counts.present += 1
        else:
            counts.missing += 1
        _emit_item(sink, copy, outcome)
    return touched, cursor


def _emit_item(sink: AuditSink, copy: CopyRecord, outcome: Outcome) -> None:
    sink.emit(
        "thumbnails.item",
        {
            "account": copy.account,
            "asset_id": copy.asset_id,
            "role": copy.role,
            "file_id": copy.id,
            "path": copy.path,
            "sha256": copy.sha256,
            "kind": media_kind(copy.path),
            "outcome": outcome.outcome,
            "reason": outcome.reason,
            "message": outcome.message,
        },
    )


def _finish(
    sink: AuditSink,
    report: ThumbnailsReport,
    stream: TextIO,
    catalog: Catalog,
    run_id: int,
) -> ThumbnailsReport:
    status = (
        RUN_STOPPED
        if report.status is RunStatus.STOPPED
        else RUN_COMPLETE
        if report.status is RunStatus.OK
        else RUN_INCOMPLETE
    )
    catalog.finish_run(run_id, status=status, counts=report.counts())
    sink.emit(
        "thumbnails.finished",
        {
            "account": report.account,
            "status": report.status,
            "exit_code": int(report.exit_code),
            **report.counts(),
        },
    )
    print(summary_line(report), file=stream)
    return report


def summary_line(report: ThumbnailsReport) -> str:
    line = (
        f"thumbnails {report.account}: {report.status}; {report.files} file(s), "
        f"{report.generated} generated, {report.present} present, "
        f"{report.placeholder} placeholder(s), {report.missing} missing, "
        f"{report.invalidated} stale entr{'y' if report.invalidated == 1 else 'ies'} removed"
    )
    if report.message:
        line += f". {report.message}"
    return line
