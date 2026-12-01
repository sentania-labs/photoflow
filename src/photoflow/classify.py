"""Screenshot and document classification without an AI provider. No Qt.

Roadmap slice 13, steering spec section 7.1 ("screenshot and document
classification"). The owner's library mixes photographs with phone
screenshots, scanned pages and receipts. Before any housekeeping he must be
able to see which files are probably not photographs, as a filter and a
count, with the evidence, without anything moving and without an AI
provider (Milestone 4 adds providers for the uncertain rest). This module
gives every file a `kind` in `KINDS` (`photo`, `screenshot`, `document`,
`unknown`) with a confidence and the evidence the decision rests on.

**The rules are pure functions over a small set of facts** (`FileFacts`):
the pixel size, the container, what the EXIF says about the device, the
file's own name, and two numbers read from the grid thumbnail. Each rule
returns an `Evidence` record (which rule, which kind it points at, how
many points, and a sentence a person can check) or nothing. `judge` adds
the points per kind and names the winner only when it is clear:

* `device_screen`: the pixel size matches a known device screen
  (`DEVICE_SCREENS`, either orientation; `[classify] device_screens` adds
  more). A screenshot is exactly the screen's size; a photograph never is.
  Three points for a PNG, two for anything else (an export at 1920 by
  1080 is a JPEG, a phone screenshot is a PNG).
* `png_without_camera`: a PNG container with no camera maker note, no
  camera model and no GPS. Cameras do not write PNG; screenshot tools do.
* `camera_model`, `maker_note`, `gps`: the EXIF names the device, carries
  a maker note, or carries a position. Each is two points for `photo`: a
  screenshot or a scan has none of them.
* `heif_container`: the HEIC container is what the phone's camera writes.
* `name`: `Screenshot`, `Screen Shot`, `Screenshot_...` and the macOS
  "at HH.MM.SS" stamp point at `screenshot`; `Scan`, `Receipt`,
  `Invoice`, `CamScanner` and the like at `document`; `IMG_`, `DSC`,
  `PXL_` and other camera prefixes weakly at `photo` (an iPhone names its
  screenshots `IMG_` too, so one point only).
* `paper_aspect`: the aspect ratio of an A-series, Letter or Legal page,
  or the long strip of a receipt, one point for `document`.
* `white_border`: the fraction of near-white pixels in the outer band of
  the grid thumbnail. A scanned page sits on white; the rule is three
  points for `document` past `WHITE_BORDER_RATIO`, one more when the
  whole thumbnail is mostly white, and none (recorded, not counted) when
  the pixel size is a device screen, since a light-mode screenshot is
  mostly white too and no scan is exactly a screen's size.

The winner needs `MIN_SCORE` points and a lead of `MIN_MARGIN` over the
runner-up; anything else is `unknown`, which is the honest answer for the
files Milestone 4 is for. The confidence is `high`, `medium` or `low` from
the score and the lead (`confidence_for`).

**What is read.** The thumbnail cache only: the grid entry (already decoded
by the thumbnail pass) and the facts sidecar the thumbnail pass wrote
beside it from the same bytes (`thumbnails.CachedFacts`: the container,
the pixel size and the EXIF camera facts, a PNG's `eXIf` chunk included,
through `metadata.camera_facts_of`). No original is opened, no image is
decoded, no provider is called. An entry with no sidecar yet (a cache made
before slice 13) is skipped with `no_facts` until the next thumbnail pass
completes it.

**The pass** is `photoflow classify [--account NAME]`, run by `sync` after
thumbnails and before variants. Resumable: a row made from the file's
current bytes is one dictionary lookup (`present`); a file whose bytes
changed is judged again, and so is a file judged under other rule inputs
(`rules_key`: the rules' version and the device screen table, so a screen
added to the config reaches the files already judged); a video is
skipped; a file with no thumbnail or no facts yet is skipped with the
reason and the run is `incomplete` so the next pass tries again. One `classify.item` audit line per file, judgements written
five hundred per transaction, one run row of kind `classify` per source.

**The owner wins.** `photoflow classify set ID KIND` (and the inspector)
records the owner's kind on the row (`set_owner_kind`); a later pass
rewrites the judged fields and never the owner's, and the kind the
Browser, the inspector and the Dashboard show is the owner's when there is
one. `KIND` may be `auto` to withdraw the override. Nothing moves in this
slice; consolidation and housekeeping stay in slice 15.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from photoflow import __version__
from photoflow.catalog import (
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_CLASSIFY,
    RUN_STOPPED,
    Catalog,
    ClassificationRow,
    CopyRecord,
)
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.icloud.ports import AuditSink
from photoflow.pool import SERIAL, Pool, SerialPool
from photoflow.stop import stop_requested
from photoflow.thumbnails import (
    KIND_VIDEO,
    LOOKUP_PLACEHOLDER,
    LOOKUP_READY,
    SIZE_GRID,
    VIDEO_SUFFIXES,
    CachedFacts,
    ThumbnailCache,
    container_of,
    media_kind,
    thumbnails_root_for,
)

__all__ = [
    "CONFIDENCES",
    "CONFIDENCE_HIGH",
    "CONFIDENCE_LOW",
    "CONFIDENCE_MEDIUM",
    "DEVICE_SCREENS",
    "JUDGEMENT_BATCH",
    "KINDS",
    "KIND_DOCUMENT",
    "KIND_LABELS",
    "KIND_PHOTO",
    "KIND_SCREENSHOT",
    "KIND_UNKNOWN",
    "MIN_MARGIN",
    "MIN_SCORE",
    "NEAR_WHITE",
    "OUTCOME_JUDGED",
    "OUTCOME_PRESENT",
    "OUTCOME_SKIPPED",
    "OWNER_CLEAR",
    "RETRY_SKIPS",
    "RULES_VERSION",
    "SKIP_NO_FACTS",
    "SKIP_NO_THUMBNAIL",
    "SKIP_READ_FAILED",
    "SKIP_VIDEO",
    "WHITE_BORDER_RATIO",
    "ClassifyError",
    "ClassifyReport",
    "Evidence",
    "FileFacts",
    "Judgement",
    "border_light",
    "classify_page",
    "confidence_for",
    "container_of",
    "device_screens_for",
    "facts_for",
    "iter_evidence",
    "judge",
    "next_pending",
    "parse_screen",
    "pending",
    "rule_camera_facts",
    "rule_device_screen",
    "rule_heif_container",
    "rule_name",
    "rule_paper_aspect",
    "rule_png_without_camera",
    "rule_white_border",
    "rules_key",
    "run_classify",
    "set_owner_kind",
    "summary_line",
]

KIND_PHOTO = "photo"
KIND_SCREENSHOT = "screenshot"
KIND_DOCUMENT = "document"
KIND_UNKNOWN = "unknown"
KINDS = (KIND_PHOTO, KIND_SCREENSHOT, KIND_DOCUMENT, KIND_UNKNOWN)
KIND_LABELS = {
    KIND_PHOTO: "Photo",
    KIND_SCREENSHOT: "Screenshot",
    KIND_DOCUMENT: "Document",
    KIND_UNKNOWN: "Unknown",
}
#: The word `photoflow classify set` and the inspector take to withdraw the owner's kind.
OWNER_CLEAR = "auto"

CONFIDENCE_HIGH = "high"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_LOW = "low"
CONFIDENCES = (CONFIDENCE_HIGH, CONFIDENCE_MEDIUM, CONFIDENCE_LOW)

#: The least a kind must score to be named, and its least lead over the runner-up.
MIN_SCORE = 3
MIN_MARGIN = 2


#: A grey level this bright, of 255, is "white" for the border rule, and
#: the fraction of the thumbnail's edge band that must be white for a scan.
NEAR_WHITE = 225
WHITE_BORDER_RATIO = 0.80
#: The edge band's width as a fraction of the thumbnail's shorter side.
BORDER_BAND = 0.06

#: Judgements written per transaction (see `variants.HASH_BATCH`).
JUDGEMENT_BATCH = 500

#: Bumped when a rule or a weight changes, so every row is judged again
#: by the next pass; part of `rules_key` with the device screen table.
RULES_VERSION = 2

#: The `runs.period` text for a classify pass.
CLASSIFY_SCOPE = "every thumbnailed file"

OUTCOME_JUDGED = "judged"
OUTCOME_PRESENT = "present"
OUTCOME_SKIPPED = "skipped"
SKIP_VIDEO = "video"
SKIP_NO_THUMBNAIL = "no_thumbnail"
SKIP_READ_FAILED = "read_failed"
SKIP_NO_FACTS = "no_facts"
#: Skips the next pass can improve on; `video` is settled.
RETRY_SKIPS = frozenset({SKIP_NO_THUMBNAIL, SKIP_NO_FACTS, SKIP_READ_FAILED})

#: Known device screens as `(width, height, label)`, portrait where the
#: device is a phone or a tablet, landscape for a desktop. A small table,
#: not a registry: the point is that a photograph is never exactly one of
#: these sizes and a screenshot always is. `[classify] device_screens`
#: appends to it (`device_screens_for`).
DEVICE_SCREENS: tuple[tuple[int, int, str], ...] = (
    (640, 1136, "iPhone 5, SE"),
    (750, 1334, "iPhone 6, 7, 8, SE 2"),
    (1080, 1920, "iPhone Plus, 1080p phone"),
    (1125, 2436, "iPhone X, XS, 11 Pro"),
    (828, 1792, "iPhone XR, 11"),
    (1242, 2688, "iPhone XS Max, 11 Pro Max"),
    (1170, 2532, "iPhone 12, 13, 14"),
    (1080, 2340, "iPhone 12 mini, 13 mini, 1080p phone"),
    (1284, 2778, "iPhone 12 Pro Max, 13 Pro Max, 14 Plus"),
    (1179, 2556, "iPhone 14 Pro, 15, 16"),
    (1290, 2796, "iPhone 14 Pro Max, 15 Pro Max, 15 Plus, 16 Plus"),
    (1206, 2622, "iPhone 16 Pro"),
    (1320, 2868, "iPhone 16 Pro Max"),
    (1536, 2048, "iPad, iPad mini"),
    (1620, 2160, "iPad 10th generation"),
    (1640, 2360, "iPad Air"),
    (1668, 2224, "iPad Pro 10.5"),
    (1668, 2388, "iPad Pro 11"),
    (2048, 2732, "iPad Pro 12.9"),
    (1488, 2266, "iPad mini 6"),
    (720, 1600, "720p phone"),
    (1080, 2160, "18:9 phone"),
    (1080, 2280, "19:9 phone"),
    (1080, 2400, "20:9 phone"),
    (1440, 2560, "QHD phone"),
    (1440, 2960, "Galaxy S8, S9"),
    (1440, 3120, "Galaxy S20, S21"),
    (1440, 3200, "QHD+ phone"),
    (1366, 768, "laptop 1366x768"),
    (1536, 864, "laptop 1536x864"),
    (1280, 720, "720p display"),
    (1280, 800, "WXGA display"),
    (1440, 900, "WXGA+ display"),
    (1600, 900, "HD+ display"),
    (1680, 1050, "WSXGA+ display"),
    (1920, 1080, "1080p display"),
    (1920, 1200, "WUXGA display"),
    (2560, 1080, "ultrawide display"),
    (2560, 1440, "1440p display"),
    (2560, 1600, "MacBook 13 (2x)"),
    (2560, 1664, "MacBook Air 13 (2x)"),
    (2880, 1800, "MacBook Pro 15 (2x)"),
    (3024, 1964, "MacBook Pro 14 (2x)"),
    (3456, 2234, "MacBook Pro 16 (2x)"),
    (3440, 1440, "ultrawide 1440p display"),
    (3840, 2160, "4K display"),
    (5120, 2880, "5K display"),
)

#: Paper aspect ratios (long side over short side) and how close the
#: file's must be. A receipt is a strip: anything past `RECEIPT_ASPECT`.
PAPER_ASPECTS: tuple[tuple[float, str], ...] = (
    (1.4142, "A-series page"),
    (1.2941, "Letter page"),
    (1.6471, "Legal page"),
)
PAPER_TOLERANCE = 0.025
RECEIPT_ASPECT = 2.5

_SCREENSHOT_TOKENS = frozenset({"screenshot", "screenshots", "screencap", "screencapture", "snip", "capture"})
_SCREENSHOT_PHRASES = ("screen shot", "screen_shot", "screen-shot")
#: The macOS stamp: "Screen Shot 2024-05-01 at 10.22.33 AM" and the Windows
#: Snipping Tool's "Screenshot 2024-05-01 102233"; the Android form
#: "Screenshot_20240501-102233" is caught by the token.
_SCREENSHOT_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}[ _]at[ _]\d{1,2}\.\d{2}\.\d{2}", re.IGNORECASE)
_DOCUMENT_TOKENS = frozenset(
    {
        "scan", "scans", "scanned", "scanner", "scanning",
        "receipt", "receipts", "invoice", "invoices", "statement", "contract",
        "document", "documents", "doc", "docs", "form", "camscanner", "adobescan", "genius",
    }
)
_DOCUMENT_PREFIX = re.compile(r"^(scan|receipt|invoice|doc)[\s_-]?\d", re.IGNORECASE)
_PHOTO_PREFIX = re.compile(r"^(IMG_|IMG-|DSC[_F N]?|DSCN|PXL_|DJI_|GOPR|P\d{7}|_MG_|MVIMG_|PANO_)", re.IGNORECASE)

class ClassifyError(Exception):
    """A refusal `photoflow classify set` reports: a bad id or kind. Nothing changed."""


# ----------------------------------------------------------------------
# Facts and evidence
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class FileFacts:
    """What the rules read about one file. Every field a plain value; None is "not known"."""

    name: str
    container: str = "unknown"
    width: int | None = None
    height: int | None = None
    camera_make: str | None = None
    camera_model: str | None = None
    has_maker_note: bool = False
    has_gps: bool = False
    #: The fraction of near-white pixels in the thumbnail's edge band and
    #: over the whole thumbnail; None when there was no thumbnail to read.
    border_light: float | None = None
    overall_light: float | None = None

    @property
    def has_camera_facts(self) -> bool:
        return bool(self.camera_make or self.camera_model or self.has_maker_note or self.has_gps)

    @property
    def aspect(self) -> float | None:
        """Long side over short side, or None without a size."""
        if not self.width or not self.height:
            return None
        return max(self.width, self.height) / min(self.width, self.height)


@dataclass(frozen=True)
class Evidence:
    """One rule's finding: the kind it points at, its weight, and a sentence a person can check."""

    rule: str
    kind: str
    points: int
    detail: str

    def as_dict(self) -> dict[str, object]:
        return {"rule": self.rule, "kind": self.kind, "points": self.points, "detail": self.detail}


@dataclass(frozen=True)
class Judgement:
    """What `judge` decided: the kind, the confidence, the evidence, and every kind's score."""

    kind: str
    confidence: str
    evidence: tuple[Evidence, ...]
    scores: Mapping[str, int]

    @property
    def evidence_records(self) -> list[dict[str, object]]:
        return [item.as_dict() for item in self.evidence]


# ----------------------------------------------------------------------
# The rules. Each is pure: facts in, evidence or None out.
# ----------------------------------------------------------------------


def rule_device_screen(facts: FileFacts, screens: Sequence[tuple[int, int, str]] = DEVICE_SCREENS) -> Evidence | None:
    """The pixel size is exactly a known device screen, in either orientation."""
    if not facts.width or not facts.height:
        return None
    for width, height, label in screens:
        if (facts.width, facts.height) in ((width, height), (height, width)):
            points = 3 if facts.container == "png" else 2
            return Evidence(
                "device_screen", KIND_SCREENSHOT, points,
                f"{facts.width}x{facts.height} is the screen of {label}",
            )
    return None


def rule_png_without_camera(facts: FileFacts) -> Evidence | None:
    """A PNG with no camera maker note, no camera model and no GPS: a screenshot tool's output."""
    if facts.container == "png" and not facts.has_camera_facts:
        return Evidence("png_without_camera", KIND_SCREENSHOT, 2, "PNG with no camera model, maker note or GPS")
    return None


def rule_camera_facts(facts: FileFacts) -> list[Evidence]:
    """Each camera fact the EXIF carries is two points for a photograph."""
    out: list[Evidence] = []
    if facts.camera_model or facts.camera_make:
        model = " ".join(part for part in (facts.camera_make, facts.camera_model) if part)
        out.append(Evidence("camera_model", KIND_PHOTO, 2, f"camera model {model}"))
    if facts.has_maker_note:
        out.append(Evidence("maker_note", KIND_PHOTO, 2, "EXIF carries a camera maker note"))
    if facts.has_gps:
        out.append(Evidence("gps", KIND_PHOTO, 2, "EXIF carries a GPS position"))
    return out


def rule_heif_container(facts: FileFacts) -> Evidence | None:
    """HEIC is what a phone camera writes; screenshot and scanning tools do not."""
    if facts.container == "heif":
        return Evidence("heif_container", KIND_PHOTO, 1, "HEIC container, the camera's own format")
    return None


def rule_name(facts: FileFacts) -> Evidence | None:
    """The file name: a screenshot tool's, a scanner's, or a camera's."""
    stem = Path(facts.name).stem
    lowered = stem.lower()
    tokens = set(re.split(r"[^a-z0-9]+", lowered)) - {""}
    if tokens & _SCREENSHOT_TOKENS or any(phrase in lowered for phrase in _SCREENSHOT_PHRASES):
        return Evidence("name", KIND_SCREENSHOT, 3, f"name {stem!r} says screenshot")
    if _SCREENSHOT_STAMP.search(stem):
        return Evidence("name", KIND_SCREENSHOT, 2, f"name {stem!r} carries a screenshot tool's time stamp")
    if tokens & _DOCUMENT_TOKENS or _DOCUMENT_PREFIX.match(stem):
        return Evidence("name", KIND_DOCUMENT, 3, f"name {stem!r} says scan, receipt or document")
    if _PHOTO_PREFIX.match(stem):
        return Evidence("name", KIND_PHOTO, 1, f"name {stem!r} has a camera's prefix (a phone names screenshots so too)")
    return None


def rule_paper_aspect(facts: FileFacts) -> Evidence | None:
    """The aspect ratio of a page or a receipt strip, a weak sign of a scan."""
    aspect = facts.aspect
    if aspect is None:
        return None
    for ratio, label in PAPER_ASPECTS:
        if abs(aspect - ratio) <= PAPER_TOLERANCE:
            return Evidence("paper_aspect", KIND_DOCUMENT, 1, f"aspect {aspect:.3f} is {label}")
    if aspect >= RECEIPT_ASPECT:
        return Evidence("paper_aspect", KIND_DOCUMENT, 1, f"aspect {aspect:.2f} is a receipt-like strip")
    return None


def rule_white_border(facts: FileFacts, *, ratio: float = WHITE_BORDER_RATIO, screen: bool = False) -> Evidence | None:
    """A near-white border round the grid thumbnail: a page on a scanner bed.

    With `screen` (the pixel size is a known device screen) the finding is
    recorded with no points: a light-mode screenshot is mostly white too,
    and a scanned page is never exactly a screen's size.
    """
    if facts.border_light is None:
        return None
    if facts.border_light >= ratio:
        points = 3 + (1 if (facts.overall_light or 0.0) >= 0.75 else 0)
        whole = f", {facts.overall_light:.0%} of the whole" if facts.overall_light is not None else ""
        detail = f"{facts.border_light:.0%} of the thumbnail's edge is near white{whole}"
        if screen:
            return Evidence("white_border", KIND_DOCUMENT, 0, detail + "; not counted, the size is a device screen")
        return Evidence("white_border", KIND_DOCUMENT, points, detail)
    return None


def confidence_for(score: int, margin: int) -> str:
    if score >= 6 and margin >= 4:
        return CONFIDENCE_HIGH
    if score >= 4:
        return CONFIDENCE_MEDIUM
    return CONFIDENCE_LOW


def judge(facts: FileFacts, screens: Sequence[tuple[int, int, str]] = DEVICE_SCREENS) -> Judgement:
    """Run every rule, add the points per kind, and name the winner only when it is clear. Pure."""
    evidence: list[Evidence] = []
    screen = rule_device_screen(facts, screens)
    for item in (
        screen,
        rule_png_without_camera(facts),
        *rule_camera_facts(facts),
        rule_heif_container(facts),
        rule_name(facts),
        rule_paper_aspect(facts),
        rule_white_border(facts, screen=screen is not None),
    ):
        if item is not None:
            evidence.append(item)
    scores = {KIND_PHOTO: 0, KIND_SCREENSHOT: 0, KIND_DOCUMENT: 0}
    for item in evidence:
        scores[item.kind] = scores.get(item.kind, 0) + item.points
    ranked = sorted(scores.items(), key=lambda pair: (-pair[1], KINDS.index(pair[0])))
    best_kind, best = ranked[0]
    second = ranked[1][1]
    margin = best - second
    if best < MIN_SCORE or margin < MIN_MARGIN:
        return Judgement(KIND_UNKNOWN, CONFIDENCE_LOW, tuple(evidence), scores)
    return Judgement(best_kind, confidence_for(best, margin), tuple(evidence), scores)


# ----------------------------------------------------------------------
# Reading the facts
# ----------------------------------------------------------------------


def border_light(jpeg: bytes, *, near_white: int = NEAR_WHITE, band: float = BORDER_BAND) -> tuple[float, float]:
    """`(edge fraction, whole fraction)` of near-white pixels in one picture's bytes (the grid thumbnail).

    Greyscale; the edge band is `band` of the shorter side, at least two
    pixels. Raises `ValueError` when Pillow cannot read the bytes.
    """
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(jpeg)) as image:
            image.load()
            grey = image.convert("L")
            width, height = grey.size
            pixels = grey.tobytes()
    except (UnidentifiedImageError, OSError, ValueError, TypeError, SyntaxError, EOFError) as exc:
        raise ValueError(f"{type(exc).__name__}: {exc}") from exc
    if width == 0 or height == 0:
        raise ValueError("empty picture")
    edge = max(2, round(min(width, height) * band))
    edge_total = edge_light = total_light = 0
    for y in range(height):
        row = pixels[y * width:(y + 1) * width]
        on_edge_row = y < edge or y >= height - edge
        for x, value in enumerate(row):
            light = value >= near_white
            total_light += light
            if on_edge_row or x < edge or x >= width - edge:
                edge_total += 1
                edge_light += light
    return (edge_light / edge_total if edge_total else 0.0, total_light / (width * height))


def facts_for(copy: CopyRecord, *, thumbnail: bytes | None, cached: CachedFacts) -> FileFacts:
    """The facts of one file from the cache: the facts sidecar and the grid thumbnail's bytes. Nothing is opened."""
    border = overall = None
    if thumbnail is not None:
        try:
            border, overall = border_light(thumbnail)
        except ValueError:
            border = overall = None
    return FileFacts(
        name=Path(copy.path).name,
        container=cached.container,
        width=cached.width,
        height=cached.height,
        camera_make=cached.camera_make,
        camera_model=cached.camera_model,
        has_maker_note=cached.has_maker_note,
        has_gps=cached.has_gps,
        border_light=border,
        overall_light=overall,
    )


def parse_screen(text: str) -> tuple[int, int]:
    """`"1170x2532"` to `(1170, 2532)`; raises `ValueError` for anything else."""
    match = re.fullmatch(r"\s*(\d{2,5})\s*[xX×]\s*(\d{2,5})\s*", text)
    if match is None:
        raise ValueError(f"{text!r} is not WIDTHxHEIGHT")
    return (int(match.group(1)), int(match.group(2)))


def rules_key(screens: Sequence[tuple[int, int, str]]) -> str:
    """A short fingerprint of the rule inputs: the rules' version and the screen sizes in force.

    Stored on every judgement; a row made under another key is stale, so a
    screen added to `[classify] device_screens` (or a rule change) reaches
    the files already judged on the next pass, resumable as before.
    """
    sizes = ",".join(f"{w}x{h}" for w, h in sorted((int(w), int(h)) for w, h, _label in screens))
    return f"v{RULES_VERSION}:{hashlib.sha256(sizes.encode('ascii')).hexdigest()[:12]}"


def device_screens_for(config) -> tuple[tuple[int, int, str], ...]:
    """The built-in table plus `[classify] device_screens` from the config."""
    table = getattr(config, "classify", None)
    extra = getattr(table, "device_screens", ()) or ()
    return DEVICE_SCREENS + tuple((int(w), int(h), "a screen named in the config") for w, h in extra)


# ----------------------------------------------------------------------
# The pass
# ----------------------------------------------------------------------


@dataclass
class ClassifyReport:
    """The numeric outcome of one `photoflow classify` pass, as the run row carries it."""

    status: RunStatus
    account: str = ""
    files: int = 0
    judged: int = 0
    present: int = 0
    skipped: int = 0
    skipped_by_reason: dict[str, int] = field(default_factory=dict)
    #: The kinds the source's files show after the pass (owner's word first).
    kinds: dict[str, int] = field(default_factory=dict)
    owner_kinds: int = 0
    message: str = ""

    @property
    def exit_code(self) -> ExitCode:
        return exit_code_for(self.status)

    def counts(self) -> dict[str, object]:
        return {
            "files": self.files,
            "judged": self.judged,
            "present": self.present,
            "skipped": self.skipped,
            "skipped_by_reason": dict(self.skipped_by_reason),
            "kinds": dict(self.kinds),
            "owner_kinds": self.owner_kinds,
        }


def run_classify(
    config,
    *,
    account_name: str,
    sink: AuditSink,
    catalog: Catalog,
    stream: TextIO,
) -> ClassifyReport:
    """The pass over one source. One run row, one audit line per file.

    `config` is `photoflow.cli.Config`, typed loosely so this module does
    not import the CLI it is called from; `source`, the thumbnails root
    and `[classify] device_screens` are read. The run row is opened before
    the walk and closed from the outcome, or as interrupted or failed if
    the process escapes, the contract the other passes keep.
    """
    account = config.source(account_name)
    cache = ThumbnailCache(thumbnails_root_for(config))
    screens = device_screens_for(config)
    key = rules_key(screens)
    run_id = catalog.start_run(account=account.name, period=CLASSIFY_SCOPE, kind=RUN_KIND_CLASSIFY)
    sink.emit(
        "classify.started",
        {
            "account": account.name,
            "photoflow_version": __version__,
            "thumbnails_root": str(cache.root),
            "device_screens": len(screens),
            "rules": key,
            "run_row": run_id,
        },
    )
    try:
        report = ClassifyReport(status=RunStatus.OK, account=account.name)
        catalog.drop_stale_classifications()
        known = {row.file_id: row for row in catalog.classification_rows()}
        batch: list[tuple] = []
        stopped = False
        for copy in catalog.copies_for_account(account.name):
            if copy.id is None:
                continue
            if stop_requested():
                # Between files: what was judged so far is written below, the
                # rest is judged by the next run (a judged row is `present`).
                stopped = True
                break
            row, _reason = _judge_one(copy, known.get(copy.id), cache=cache, screens=screens, key=key, sink=sink, report=report)
            if row is not None:
                batch.append(row)
                if len(batch) >= JUDGEMENT_BATCH:
                    catalog.record_classifications(batch)
                    batch = []
        if batch:
            catalog.record_classifications(batch)
        retry = sum(count for reason, count in report.skipped_by_reason.items() if reason in RETRY_SKIPS)
        if retry:
            report.status = RunStatus.INCOMPLETE
            report.message = (
                f"{retry} file(s) could not be judged yet. "
                f"Run: photoflow thumbnails --account {account.name}, then photoflow classify"
            )
        if stopped:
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


@dataclass(frozen=True)
class _Assessment:
    """What looking at one file came to, before anything is counted, written or audited.

    `kind` is `present` (already judged from these bytes under these rules),
    `skipped` (with a `reason` and `message`), or `judged` (with the `facts`
    and the `verdict`).
    """

    kind: str
    reason: str = ""
    message: str = ""
    facts: FileFacts | None = None
    verdict: Judgement | None = None


_PRESENT = "present"
_SKIPPED = "skipped"
_JUDGED = "judged"


def _assess(
    copy: CopyRecord,
    existing: ClassificationRow | None,
    *,
    cache: ThumbnailCache,
    screens: Sequence[tuple[int, int, str]],
    key: str,
) -> _Assessment:
    """Look at one file from the cache and decide. Reads the cache folder and nothing else: no catalog, no audit, no report.

    Safe to run on a pool thread. A file already judged from its current
    bytes under these rules is `present`.
    """
    assert copy.id is not None
    if existing is not None and existing.sha256 == copy.sha256 and existing.rules == key:
        return _Assessment(_PRESENT)
    if media_kind(copy.path) == KIND_VIDEO:
        return _Assessment(_SKIPPED, SKIP_VIDEO, "a video is not classified")
    thumbnail, reason, message = _thumbnail_bytes(cache, copy)
    if reason:
        return _Assessment(_SKIPPED, reason, message)
    cached = cache.facts(copy.id, copy.sha256)
    if cached is None:
        return _Assessment(_SKIPPED, SKIP_NO_FACTS, "no facts in the thumbnail cache yet; run photoflow thumbnails")
    facts = facts_for(copy, thumbnail=thumbnail, cached=cached)
    return _Assessment(_JUDGED, facts=facts, verdict=judge(facts, screens))


def _record_assessment(
    copy: CopyRecord,
    existing: ClassificationRow | None,
    assessment: _Assessment,
    *,
    key: str,
    sink: AuditSink,
    report: ClassifyReport,
) -> tuple[tuple | None, str]:
    """Count and audit what `_assess` found. `(row to record or None, skip reason or "")`. The owner thread's half."""
    assert copy.id is not None
    report.files += 1
    if assessment.kind == _PRESENT:
        assert existing is not None
        report.present += 1
        _count_kind(report, existing.effective_kind, existing.owner_kind)
        _emit_item(sink, copy, OUTCOME_PRESENT, row=existing)
        return None, ""
    if assessment.kind == _SKIPPED:
        _skip(report, sink, copy, assessment.reason, assessment.message)
        return None, assessment.reason
    verdict = assessment.verdict
    assert verdict is not None
    report.judged += 1
    owner_kind = existing.owner_kind if existing is not None else None
    _count_kind(report, owner_kind or verdict.kind, owner_kind)
    _emit_item(sink, copy, OUTCOME_JUDGED, judgement=verdict, owner_kind=owner_kind, facts=assessment.facts)
    return (copy.id, copy.sha256, verdict.kind, verdict.confidence, verdict.evidence_records, key), ""


def _judge_one(
    copy: CopyRecord,
    existing: ClassificationRow | None,
    *,
    cache: ThumbnailCache,
    screens: Sequence[tuple[int, int, str]],
    key: str,
    sink: AuditSink,
    report: ClassifyReport,
) -> tuple[tuple | None, str]:
    """Judge one file from the cache, with its audit line. `(row to record or None, skip reason or "")`.

    The one definition of the per-file work, for the pass over a source and
    for the background preparation's pages (which run `_assess` on a pool).
    A file already judged from its current bytes under these rules is
    `present` and nothing is returned.
    """
    return _record_assessment(
        copy, existing, _assess(copy, existing, cache=cache, screens=screens, key=key), key=key, sink=sink, report=report
    )


# ----------------------------------------------------------------------
# The background preparation's side the documented contract
# ----------------------------------------------------------------------


def pending(config, catalog: Catalog, accounts: Sequence[str]) -> int:
    """How many pictures of these sources have no judgement of their current bytes under the current rules.

    The same test the pass makes per file, as one count: a video is never
    judged, so it is never pending.
    """
    key = rules_key(device_screens_for(config))
    return catalog.pending_count("classify", accounts, (key,), skip_suffixes=VIDEO_SUFFIXES)


def next_pending(config, catalog: Catalog, accounts: Sequence[str], *, before_id: int | None, limit: int) -> list[CopyRecord]:
    """The next page of the files `pending` counts, newest first below `before_id`."""
    key = rules_key(device_screens_for(config))
    return catalog.pending_page("classify", accounts, (key,), before_id=before_id, limit=limit, skip_suffixes=VIDEO_SUFFIXES)


def classify_page(
    config,
    copies: Iterable[CopyRecord],
    *,
    catalog: Catalog,
    sink: AuditSink,
    report: ClassifyReport,
    pool: Pool | SerialPool = SERIAL,
) -> tuple[list[int], bool]:
    """Judge these files and record the judgements in one transaction. `(ids to try again later, stopped)`.

    A file with no thumbnail or facts yet comes back in the list: the
    thumbnail pass has not reached it, so it is tried again, not settled.
    With a `pool`, its threads read the cache and apply the rules; this
    thread reads the catalog before each file is handed over and counts,
    audits and records what comes back, in the order given.
    """
    cache = ThumbnailCache(thumbnails_root_for(config))
    screens = device_screens_for(config)
    key = rules_key(screens)
    batch: list[tuple] = []
    retry: list[int] = []
    stopped = False

    def handed_over() -> Iterable[tuple[CopyRecord, ClassificationRow | None]]:
        nonlocal stopped
        for copy in copies:
            if copy.id is None:
                continue
            if stop_requested():
                stopped = True
                return
            yield copy, catalog.classification_for(copy.id)

    def look(pair: tuple[CopyRecord, ClassificationRow | None]) -> _Assessment:
        copy, existing = pair
        return _assess(copy, existing, cache=cache, screens=screens, key=key)

    with contextlib.closing(pool.map_ordered(look, handed_over())) as looked:
        for (copy, existing), assessment in looked:
            assert copy.id is not None
            row, reason = _record_assessment(copy, existing, assessment, key=key, sink=sink, report=report)
            if row is not None:
                batch.append(row)
            elif reason in RETRY_SKIPS:
                retry.append(copy.id)
    if batch:
        catalog.record_classifications(batch)
    return retry, stopped


def _thumbnail_bytes(cache: ThumbnailCache, copy: CopyRecord) -> tuple[bytes | None, str, str]:
    """The grid entry's bytes, or None for a settled placeholder; a reason when the file must wait."""
    assert copy.id is not None
    lookup = cache.lookup(copy.id, copy.sha256, SIZE_GRID)
    if lookup.status == LOOKUP_PLACEHOLDER:
        return None, "", ""
    if lookup.status != LOOKUP_READY or lookup.path is None:
        return None, SKIP_NO_THUMBNAIL, "no grid thumbnail yet; run photoflow thumbnails"
    try:
        return lookup.path.read_bytes(), "", ""
    except OSError as exc:
        return None, SKIP_READ_FAILED, f"{type(exc).__name__}: {exc}"


def _skip(report: ClassifyReport, sink: AuditSink, copy: CopyRecord, reason: str, message: str) -> None:
    report.skipped += 1
    report.skipped_by_reason[reason] = report.skipped_by_reason.get(reason, 0) + 1
    _emit_item(sink, copy, OUTCOME_SKIPPED, reason=reason, message=message)


def _count_kind(report: ClassifyReport, kind: str, owner_kind: str | None) -> None:
    report.kinds[kind] = report.kinds.get(kind, 0) + 1
    if owner_kind is not None:
        report.owner_kinds += 1


def _emit_item(
    sink: AuditSink,
    copy: CopyRecord,
    outcome: str,
    *,
    reason: str = "",
    message: str = "",
    judgement: Judgement | None = None,
    row: ClassificationRow | None = None,
    owner_kind: str | None = None,
    facts: FileFacts | None = None,
) -> None:
    if row is not None:
        kind, confidence, evidence, owner_kind = row.kind, row.confidence, list(row.evidence), row.owner_kind
    elif judgement is not None:
        kind, confidence, evidence = judgement.kind, judgement.confidence, judgement.evidence_records
    else:
        kind, confidence, evidence = "", "", []
    sink.emit(
        "classify.item",
        {
            "account": copy.account,
            "asset_id": copy.asset_id,
            "role": copy.role,
            "file_id": copy.id,
            "path": copy.path,
            "sha256": copy.sha256,
            "outcome": outcome,
            "reason": reason,
            "message": message,
            "kind": kind,
            "confidence": confidence,
            "owner_kind": owner_kind or "",
            "evidence": evidence,
            "width": facts.width if facts is not None else None,
            "height": facts.height if facts is not None else None,
            "container": facts.container if facts is not None else "",
        },
    )


def _finish(sink: AuditSink, report: ClassifyReport, stream: TextIO, catalog: Catalog, run_id: int) -> ClassifyReport:
    status = RUN_STOPPED if report.status is RunStatus.STOPPED else RUN_COMPLETE if report.status is RunStatus.OK else RUN_INCOMPLETE
    catalog.finish_run(run_id, status=status, counts=report.counts())
    sink.emit(
        "classify.finished",
        {
            "account": report.account,
            "status": report.status,
            "exit_code": int(report.exit_code),
            **report.counts(),
        },
    )
    print(summary_line(report), file=stream)
    return report


def summary_line(report: ClassifyReport) -> str:
    skipped = ""
    if report.skipped_by_reason:
        skipped = " (" + ", ".join(f"{reason} {count}" for reason, count in sorted(report.skipped_by_reason.items())) + ")"
    kinds = ", ".join(f"{kind} {report.kinds.get(kind, 0)}" for kind in KINDS)
    owner = f" (owner's word on {report.owner_kinds})" if report.owner_kinds else ""
    line = (
        f"classify {report.account}: {report.status}; {report.files} file(s), "
        f"{report.judged} judged, {report.present} present, {report.skipped} skipped{skipped}; "
        f"kinds: {kinds}{owner}"
    )
    if report.message:
        line += f". {report.message}"
    return line


# ----------------------------------------------------------------------
# The owner's word
# ----------------------------------------------------------------------


def set_owner_kind(
    config,
    *,
    file_id: int,
    kind: str,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO,
) -> RunStatus:
    """`photoflow classify set ID KIND`: record the owner's kind for one file, or withdraw it with `auto`.

    Refuses, with `ClassifyError` and nothing changed, an id the catalog
    does not have or a word that is not a kind. One `classify.owner` audit
    line names the file, the word before and the word after. The owner's
    kind outlives a change of bytes and is never written by a pass.
    """
    word = kind.strip().lower()
    if word not in KINDS and word != OWNER_CLEAR:
        offered = ", ".join((*KINDS, OWNER_CLEAR))
        raise ClassifyError(f"{kind!r} is not a kind; use one of {offered}")
    copy = catalog.copy_by_id(file_id)
    if copy is None or copy.id is None:
        raise ClassifyError(f"no file {file_id} in the catalog")
    before = catalog.classification_for(file_id)
    row = catalog.set_owner_kind(file_id, None if word == OWNER_CLEAR else word)
    sink.emit(
        "classify.owner",
        {
            "account": copy.account,
            "asset_id": copy.asset_id,
            "role": copy.role,
            "file_id": copy.id,
            "path": copy.path,
            "sha256": copy.sha256,
            "owner_kind_before": before.owner_kind if before is not None else None,
            "owner_kind": row.owner_kind,
            "judged_kind": row.kind,
            "judged_confidence": row.confidence,
        },
    )
    if row.owner_kind is None:
        print(
            f"classify set {file_id}: your word withdrawn; the file shows the pass's judgement, "
            f"{row.kind} ({row.confidence})",
            file=stream,
        )
    else:
        print(
            f"classify set {file_id}: {row.owner_kind} (your word; the pass judged {row.kind}, {row.confidence}). "
            f"Nothing moves.",
            file=stream,
        )
    return RunStatus.OK


def iter_evidence(row: ClassificationRow) -> Iterable[str]:
    """The stored evidence as sentences, `rule: detail (+points kind)`, for the inspector and the views."""
    for item in row.evidence:
        rule = str(item.get("rule", ""))
        detail = str(item.get("detail", ""))
        kind = str(item.get("kind", ""))
        points = item.get("points", 0)
        yield f"{detail} (+{points} {kind}, rule {rule})"
