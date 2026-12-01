"Face detection, embedding, grouping and the owner's approval. No Qt."

from __future__ import annotations

import hashlib
import io
import math
import os
import struct
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from typing import Any, Protocol, TextIO

from photoflow import __version__
from photoflow.catalog import (
    RUN_FAILED,
    RUN_INCOMPLETE,
    RUN_KIND_FACES,
    RUN_STOPPED,
    Catalog,
    CatalogConflict,
    CopyRecord,
    FaceCardRow,
    FaceLeadRow,
    FacesChange,
    NewFace,
    PeopleConflict,
    PeopleTotals,
    PersonRow,
)
from photoflow.exit_codes import ExitCode, RunStatus, exit_code_for
from photoflow.icloud.ports import AuditSink
from photoflow.providers import (
    LOCAL,
    LOCAL_ONNX,
    AiConfig,
    AiProfileRow,
    ProfileChoice,
    authorize,
    choose_profile,
    profile_locality,
)
from photoflow.runtime import local_app_data_root
from photoflow.stop import stop_requested
from photoflow.thumbnails import (
    KIND_VIDEO,
    LOOKUP_PLACEHOLDER,
    LOOKUP_READY,
    SIZE_PREVIEW,
    VIDEO_SUFFIXES,
    ThumbnailCache,
    cache_key,
    media_kind,
    thumbnails_root_for,
)

__all__ = [
    "absorb_confirmed",
    "align_face",
    "answer_face",
    "box_iou",
    "bring_back",
    "build_people_view",
    "CloudDescriber",
    "cosine_distance",
    "crop_cache_for",
    "CROP_EDGE",
    "crop_face",
    "crop_fraction",
    "CROP_SEND_MAX_FRACTION",
    "CropDeletion",
    "DEFAULT_LOOSE_DISTANCE",
    "DEFAULT_MIN_FACE_SIZE",
    "DEFAULT_MIN_SCORE",
    "DEFAULT_TWIN_DISTANCE",
    "Detection",
    "dismiss_face",
    "DismissedEntry",
    "download_models",
    "EMBEDDING_SIZE",
    "ensure_local_profile",
    "erase_due_removals",
    "erase_removed",
    "FaceCard",
    "FaceCropCache",
    "FaceEngine",
    "faces_config_for",
    "FACES_FOLDER",
    "faces_provider",
    "FacesConfig",
    "FacesError",
    "FacesReport",
    "FacesSession",
    "FaceUnit",
    "format_dismissed",
    "format_people",
    "format_removed",
    "format_who",
    "LOCAL_MODEL_ID",
    "LOCAL_PROFILE_NAME",
    "match_faces",
    "MatchReport",
    "merge_people",
    "MODELS",
    "models_dir",
    "models_status",
    "MODELS_TOTAL_BYTES",
    "ModelSpec",
    "ModelsStatus",
    "name_face",
    "NamedPerson",
    "next_pending",
    "OnnxFaceEngine",
    "open_session",
    "OUTCOME_PRESENT",
    "OUTCOME_SCANNED",
    "OUTCOME_SKIPPED",
    "pack_embedding",
    "pending",
    "PeopleQuery",
    "PeopleView",
    "PERSON_FACES",
    "PERSON_PHOTOS",
    "PERSON_QUESTIONS_SHOWN",
    "PersonPage",
    "PersonPhoto",
    "QUESTIONS_AFTER_PEOPLE",
    "QUESTIONS_SHOWN",
    "remove_face_data",
    "REMOVED_KEPT_DAYS",
    "RemovedEntry",
    "rename_person",
    "resolve_person",
    "restore_removed",
    "RETRY_SKIPS",
    "run_faces",
    "runtime_self_check",
    "runtime_version",
    "SAMPLE_FACES",
    "scan_page",
    "SKIP_DETECT_FAILED",
    "SKIP_NO_THUMBNAIL",
    "SKIP_UNREADABLE",
    "SKIP_UNSUPPORTED",
    "SKIP_VIDEO",
    "summary_line",
    "take_out_face",
    "thread_cap",
    "UNIT_FACES_SHOWN",
    "undo_last",
    "UndoNote",
    "unit_of",
    "unname_person",
    "unpack_embedding",
    "WHO_PAGE",
]


class FacesError(Exception):
    """A request that changes nothing: AI off, no provider, the gate refusing, models missing, a bad id or word."""


# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------

#: Cosine distance within which a face is "just like" another: its near
#: twin, the only faces a name reaches. SFace's own same-identity threshold
#: is a similarity of 0.363 (a distance of 0.637); this is far tighter, and
#: it is measured from the one face picked, never along a chain.
DEFAULT_TWIN_DISTANCE = 0.3
#: Cosine distance within which an unnamed face "looks a bit like" a face
#: the owner confirmed for a named person. Such a face is only ever asked
#: about ("Is this the user?"), never named on PhotoFlow's own word.
DEFAULT_LOOSE_DISTANCE = 0.55
#: How many people must be named before the questions are asked, so there
#: are several people to tell apart.
QUESTIONS_AFTER_PEOPLE = 3
#: How many days removed face data can be brought back before it is erased.
REMOVED_KEPT_DAYS = 30
#: The detector's score below which a box is not a face.
DEFAULT_MIN_SCORE = 0.8
#: The smaller side of a face box, in pixels of the preview thumbnail,
#: below which the face is too small to embed usefully.
DEFAULT_MIN_FACE_SIZE = 40


@dataclass(frozen=True)
class FacesConfig:
    """`[faces]`: the two matching distances and the detector's floors. Every value has a documented default."""

    min_score: float = DEFAULT_MIN_SCORE
    min_face_size: int = DEFAULT_MIN_FACE_SIZE
    twin_distance: float = DEFAULT_TWIN_DISTANCE
    loose_distance: float = DEFAULT_LOOSE_DISTANCE


def faces_config_for(config) -> FacesConfig:
    value = getattr(config, "faces", None)
    return value if isinstance(value, FacesConfig) else FacesConfig()


# ----------------------------------------------------------------------
# The models
# ----------------------------------------------------------------------

#: The OpenCV model zoo commit the two files are pinned to, so the URL, the
#: size and the hash below describe one artifact forever.
MODEL_SOURCE_COMMIT = "48b10fa505aeb51fbd127fc60a5c660040e823b7"
_ZOO = f"https://github.com/opencv/opencv_zoo/raw/{MODEL_SOURCE_COMMIT}/models"


@dataclass(frozen=True)
class ModelSpec:
    role: str
    name: str
    version: str
    file_name: str
    url: str
    sha256: str
    size: int
    license: str

    @property
    def label(self) -> str:
        return f"{self.name} {self.version}"


MODELS: tuple[ModelSpec, ...] = (
    ModelSpec(
        role="detector",
        name="YuNet",
        version="2023mar",
        file_name="face_detection_yunet_2023mar.onnx",
        url=f"{_ZOO}/face_detection_yunet/face_detection_yunet_2023mar.onnx",
        sha256="8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
        size=232589,
        license="MIT",
    ),
    ModelSpec(
        role="embedder",
        name="SFace",
        version="2021dec",
        file_name="face_recognition_sface_2021dec.onnx",
        url=f"{_ZOO}/face_recognition_sface/face_recognition_sface_2021dec.onnx",
        sha256="0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
        size=38696353,
        license="Apache-2.0",
    ),
)
MODELS_TOTAL_BYTES = sum(model.size for model in MODELS)
#: The `model` a `local_onnx` profile carries, and what every face row records.
LOCAL_MODEL_ID = "yunet-2023mar+sface-2021dec"
#: The saved profile `ensure_local_profile` writes.
LOCAL_PROFILE_NAME = "local-faces"
MODELS_DIR_NAME = "face-models"
#: How long one model download may take.
DOWNLOAD_TIMEOUT = 120.0
_CHUNK = 1 << 16

#: The engine's numbers.
DETECTOR_INPUT_EDGE = 640
EMBEDDER_INPUT_EDGE = 112
EMBEDDING_SIZE = 128
NMS_IOU = 0.3
#: The square crop cached per face: the box widened by `CROP_EXPAND`, at `CROP_EDGE` pixels.
CROP_EDGE = 160
CROP_EXPAND = 1.6
#: A crop covering more of the picture than this fraction of its area is
#: the picture, not a crop, and is never sent to a cloud provider under a
#: `crop` authorization (a close-up portrait, a square picture with one
#: large face). It is still cached and embedded locally.
CROP_SEND_MAX_FRACTION = 0.5
CROP_QUALITY = 85
FACES_FOLDER = "faces"
#: The ArcFace 112x112 alignment template SFace was trained on: image-left
#: eye, image-right eye, nose tip, image-left mouth corner, image-right mouth corner.
_ALIGN_TEMPLATE = (
    (38.2946, 51.6963),
    (73.5318, 51.5014),
    (56.0252, 71.7366),
    (41.5493, 92.3655),
    (70.7299, 92.2041),
)


def models_dir(root: Path | None = None) -> Path:
    """Where the models live: `<local app data>/photoflow/face-models`, or `$PHOTOFLOW_FACE_MODELS` when set."""
    if root is not None:
        return Path(root)
    override = (os.environ.get("PHOTOFLOW_FACE_MODELS") or "").strip()
    if override:
        return Path(override)
    return local_app_data_root() / "photoflow" / MODELS_DIR_NAME


def runtime_version() -> str | None:
    """The `onnxruntime` version when it imports here, else None. Information about this build."""
    try:
        import onnxruntime  # noqa: F401

        return str(getattr(onnxruntime, "__version__", "unknown"))
    except Exception:  # noqa: BLE001 - absent or broken wheel both mean "no runtime"
        return None


def _tiny_identity_model() -> bytes:
    """An ONNX model of one `Identity` node over a float tensor of shape (1), written as raw protobuf.

    Built here because the `onnx` package is not a dependency. Field
    numbers from onnx.proto: ModelProto.ir_version 1, opset_import 8,
    graph 7; OperatorSetIdProto.domain 1, version 2; GraphProto.node 1,
    name 2, input 11, output 12; NodeProto.input 1, output 2, op_type 4;
    ValueInfoProto.name 1, type 2; TypeProto.tensor_type 1;
    TypeProto.Tensor.elem_type 1, shape 2; TensorShapeProto.dim 1;
    Dimension.dim_value 1.
    """

    def varint(value: int) -> bytes:
        out = bytearray()
        while True:
            byte = value & 0x7F
            value >>= 7
            if value:
                out.append(byte | 0x80)
            else:
                out.append(byte)
                return bytes(out)

    def field(number: int, payload: bytes) -> bytes:
        return varint((number << 3) | 2) + varint(len(payload)) + payload

    def scalar(number: int, value: int) -> bytes:
        return varint(number << 3) + varint(value)

    shape = field(1, scalar(1, 1))
    tensor = scalar(1, 1) + field(2, shape)
    value_type = field(1, tensor)
    x = field(1, b"x") + field(2, value_type)
    y = field(1, b"y") + field(2, value_type)
    node = field(1, b"x") + field(2, b"y") + field(4, b"Identity")
    graph = field(1, node) + field(2, b"photoflow-check") + field(11, x) + field(12, y)
    opset = field(1, b"") + scalar(2, 13)
    return scalar(1, 7) + field(8, opset) + field(7, graph)


def runtime_self_check() -> tuple[bool, str]:
    """Does `onnxruntime` run a session here? A tiny model built in memory through the CPU provider, no file, no download.

    The self-test records this as a check that fails the build, because
    a bundle that carries the package but not its native library would
    otherwise pass CI and fail on the owner's machine at "Find faces".
    """
    version = runtime_version()
    if version is None:
        return False, "onnxruntime does not import in this build"
    try:
        import numpy
        import onnxruntime

        options = onnxruntime.SessionOptions()
        options.log_severity_level = 3
        session = onnxruntime.InferenceSession(_tiny_identity_model(), options, providers=["CPUExecutionProvider"])
        result = session.run(None, {"x": numpy.array([3.5], dtype=numpy.float32)})[0]
        if float(result[0]) != 3.5:
            return False, f"onnxruntime {version} ran the check model and answered {result!r}"
    except Exception as exc:  # noqa: BLE001 - any failure is the answer
        return False, f"onnxruntime {version} imports but cannot run a session: {type(exc).__name__}: {exc}"
    return True, f"onnxruntime {version} ran a session on the CPU provider ({', '.join(onnxruntime.get_available_providers())})"


@dataclass(frozen=True)
class ModelsStatus:
    """What `photoflow faces status`, the Providers validation and the People page say about the models."""

    directory: Path
    present: tuple[str, ...]
    missing: tuple[str, ...]
    runtime_version: str | None

    @property
    def models_present(self) -> bool:
        return not self.missing

    @property
    def ready(self) -> bool:
        return self.models_present and self.runtime_version is not None

    @property
    def summary(self) -> str:
        runtime = f"onnxruntime {self.runtime_version}" if self.runtime_version else "onnxruntime is not installed in this build"
        if self.models_present:
            return f"face models present in {self.directory} ({', '.join(self.present)}); {runtime}"
        return (
            f"face models not downloaded ({', '.join(self.missing)} missing from {self.directory}; "
            f"about {MODELS_TOTAL_BYTES // 1_000_000} MB, photoflow faces download-models); {runtime}"
        )


def models_status(directory: Path | None = None) -> ModelsStatus:
    """Which of the two model files are present with the pinned size (the hash was checked when they were written)."""
    folder = models_dir(directory)
    present: list[str] = []
    missing: list[str] = []
    for model in MODELS:
        path = folder / model.file_name
        try:
            ok = path.is_file() and path.stat().st_size == model.size
        except OSError:
            ok = False
        (present if ok else missing).append(model.label)
    return ModelsStatus(folder, tuple(present), tuple(missing), runtime_version())


Fetch = Callable[[str, Path], None]


def _default_fetch(url: str, partial: Path) -> None:
    """Stream one URL to `partial`. GitHub answers the raw path with a redirect, which this follows."""
    request = urllib.request.Request(url, headers={"User-Agent": "photoflow"})
    with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response, open(partial, "wb") as handle:  # noqa: S310 - pinned URL, hash checked
        while True:
            chunk = response.read(_CHUNK)
            if not chunk:
                break
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())


def download_models(
    directory: Path | None = None,
    *,
    sink: AuditSink,
    stream: TextIO | None = None,
    fetch: Fetch | None = None,
) -> ModelsStatus:
    """Fetch every missing model into the folder, checking the size and the SHA-256 before it is named a model.

    A file already present with the pinned size is left alone. A download
    whose bytes do not match is deleted and raised as `FacesError`; nothing
    half-checked is ever renamed into place. One `faces.models.downloaded`
    audit line per file fetched.
    """
    folder = models_dir(directory)
    folder.mkdir(parents=True, exist_ok=True)
    fetch = fetch or _default_fetch
    before = models_status(folder)
    for model in MODELS:
        dest = folder / model.file_name
        if model.label in before.present:
            continue
        if stream is not None:
            print(f"faces: downloading {model.label} ({model.size:,} bytes, {model.license}) from {model.url}", file=stream)
        partial = dest.with_name(f"{dest.name}.{os.getpid()}.partial")
        try:
            fetch(model.url, partial)
            digest = hashlib.sha256()
            size = 0
            with open(partial, "rb") as handle:
                while True:
                    chunk = handle.read(_CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
                    size += len(chunk)
            if size != model.size or digest.hexdigest() != model.sha256:
                raise FacesError(
                    f"{model.label} did not match its pinned hash or size ({size:,} bytes, sha256 {digest.hexdigest()[:16]}...); "
                    f"the file was deleted and no model is in use. Check the network and try again"
                )
            os.replace(partial, dest)
        except (OSError, urllib.error.URLError) as exc:
            raise FacesError(f"could not download {model.label} from {model.url}: {type(exc).__name__}: {getattr(exc, 'reason', None) or exc}") from exc
        finally:
            try:
                if partial.exists():
                    partial.unlink()
            except OSError:
                pass
        sink.emit(
            "faces.models.downloaded",
            {"model": model.label, "role": model.role, "bytes": model.size, "sha256": model.sha256, "license": model.license, "path": str(dest)},
        )
        if stream is not None:
            print(f"faces: {model.label} verified and saved to {dest}", file=stream)
    status = models_status(folder)
    if stream is not None:
        print(f"faces: {status.summary}", file=stream)
    return status


def ensure_local_profile(catalog: Catalog, *, sink: AuditSink, stream: TextIO | None = None) -> AiProfileRow:
    """The saved `local_onnx` profile the pass uses, written once. Returns the existing row when there is one."""
    existing = catalog.ai_profile_by_name(LOCAL_PROFILE_NAME)
    if existing is not None:
        return existing
    for row in catalog.ai_profiles():
        if row.type == LOCAL_ONNX:
            return row
    try:
        row = catalog.add_ai_profile(name=LOCAL_PROFILE_NAME, type=LOCAL_ONNX, model=LOCAL_MODEL_ID, base_url="", capabilities=("face",))
    except CatalogConflict as exc:  # pragma: no cover - a race between two processes
        raise FacesError(str(exc)) from exc
    sink.emit("ai.profile.added", {"profile": row.name, "type": row.type, "model": row.model, "base_url": "", "locality": LOCAL, "capabilities": list(row.capabilities)})
    if stream is not None:
        print(f"faces: saved the local profile {row.name} ({LOCAL_MODEL_ID}); nothing it does leaves this machine", file=stream)
    return row


# ----------------------------------------------------------------------
# The engine
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class Detection:
    """One face as the detector found it, in pixels of the image it was given."""

    box: tuple[float, float, float, float]
    landmarks: tuple[tuple[float, float], ...]
    score: float

    @property
    def size(self) -> float:
        return min(self.box[2], self.box[3])


class FaceEngine(Protocol):
    """What the pass needs of a detector and embedder. `OnnxFaceEngine` is the real one; a test may bring another."""

    provider: str
    model: str
    version: str

    def detect(self, image: Any) -> list[Detection]: ...

    def embed(self, image: Any, detection: Detection) -> tuple[float, ...]: ...


def pack_embedding(values: Sequence[float]) -> bytes:
    """Little-endian float32, so the blob reads the same on every machine."""
    return struct.pack(f"<{len(values)}f", *values)


def unpack_embedding(blob: bytes) -> tuple[float, ...]:
    count = len(blob) // 4
    return struct.unpack(f"<{count}f", blob[: count * 4])


def _normalize(values: Sequence[float]) -> tuple[float, ...]:
    norm = math.sqrt(sum(v * v for v in values))
    if norm <= 0:
        return tuple(float(v) for v in values)
    return tuple(float(v) / norm for v in values)


def cosine_distance(a: Sequence[float], b: Sequence[float]) -> float:
    """`1 - cosine similarity` of two embeddings, normalized here so a caller need not."""
    na, nb = _normalize(a), _normalize(b)
    return 1.0 - sum(x * y for x, y in zip(na, nb, strict=True))


def box_iou(a: Sequence[float], b: Sequence[float]) -> float:
    """Intersection over union of two `(x, y, w, h)` boxes in any one unit."""
    ax2, ay2 = a[0] + a[2], a[1] + a[3]
    bx2, by2 = b[0] + b[2], b[1] + b[3]
    iw = max(0.0, min(ax2, bx2) - max(a[0], b[0]))
    ih = max(0.0, min(ay2, by2) - max(a[1], b[1]))
    inter = iw * ih
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def _nms(detections: list[Detection], iou: float) -> list[Detection]:
    kept: list[Detection] = []
    for det in sorted(detections, key=lambda d: d.score, reverse=True):
        if all(box_iou(det.box, other.box) <= iou for other in kept):
            kept.append(det)
    return kept


def crop_side(image: Any, detection: Detection, *, expand: float = CROP_EXPAND) -> float:
    """The side of the square crop for one face, in pixels of `image`: the box's longer edge widened, capped at the picture's short edge."""
    _x, _y, w, h = detection.box
    side = max(w, h) * expand
    return min(side, float(image.width), float(image.height)) if side > 0 else float(min(image.width, image.height))


def crop_fraction(image: Any, detection: Detection, *, expand: float = CROP_EXPAND) -> float:
    """How much of the picture's area the crop covers, 0 to 1."""
    side = crop_side(image, detection, expand=expand)
    return (side * side) / float(image.width * image.height)


def crop_face(image: Any, detection: Detection, *, edge: int = CROP_EDGE, expand: float = CROP_EXPAND) -> bytes:
    """The square crop cached for one face: the box widened, kept inside the picture, `edge` pixels, JPEG."""
    from PIL import Image

    x, y, w, h = detection.box
    side = crop_side(image, detection, expand=expand)
    cx, cy = x + w / 2, y + h / 2
    left = min(max(0.0, cx - side / 2), image.width - side)
    top = min(max(0.0, cy - side / 2), image.height - side)
    crop = image.crop((int(round(left)), int(round(top)), int(round(left + side)), int(round(top + side))))
    crop = crop.convert("RGB").resize((edge, edge), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    crop.save(out, format="JPEG", quality=CROP_QUALITY, optimize=True)
    return out.getvalue()


def align_face(image: Any, detection: Detection, *, edge: int = EMBEDDER_INPUT_EDGE) -> Any:
    """The face warped onto the embedder's template by a similarity transform from its five landmarks.

    Without five landmarks the box itself is cropped square and resized,
    which embeds worse but still embeds.
    """
    from PIL import Image

    points = detection.landmarks
    if len(points) != 5:
        x, y, w, h = detection.box
        side = max(w, h, 1.0)
        cx, cy = x + w / 2, y + h / 2
        return image.crop((int(cx - side / 2), int(cy - side / 2), int(cx + side / 2), int(cy + side / 2))).convert("RGB").resize((edge, edge), Image.Resampling.BICUBIC)
    scale = edge / EMBEDDER_INPUT_EDGE
    template = [(tx * scale, ty * scale) for tx, ty in _ALIGN_TEMPLATE]
    # Least squares for x' = a x - b y + tx, y' = b x + a y + ty: four unknowns, ten equations.
    rows: list[list[float]] = []
    rhs: list[float] = []
    for (sx, sy), (tx, ty) in zip(points, template, strict=True):
        rows.append([sx, -sy, 1.0, 0.0])
        rhs.append(tx)
        rows.append([sy, sx, 0.0, 1.0])
        rhs.append(ty)
    a, b, tx, ty = _lstsq4(rows, rhs)
    s2 = a * a + b * b
    if s2 <= 1e-9:
        return align_face(image, Detection(detection.box, (), detection.score), edge=edge)
    # PIL maps an output pixel to its source pixel: the inverse similarity.
    ia, ib = a / s2, b / s2
    idd, ie = -b / s2, a / s2
    coefficients = (ia, ib, -(ia * tx + ib * ty), idd, ie, -(idd * tx + ie * ty))
    return image.convert("RGB").transform((edge, edge), Image.Transform.AFFINE, coefficients, resample=Image.Resampling.BICUBIC)


def _lstsq4(rows: list[list[float]], rhs: list[float]) -> tuple[float, float, float, float]:
    """Solve the 4-unknown least squares by the normal equations with Gaussian elimination. Tiny, so no numpy needed."""
    n = 4
    ata = [[sum(r[i] * r[j] for r in rows) for j in range(n)] for i in range(n)]
    atb = [sum(r[i] * v for r, v in zip(rows, rhs, strict=True)) for i in range(n)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(ata[r][col]))
        if abs(ata[pivot][col]) < 1e-12:
            return 0.0, 0.0, 0.0, 0.0
        ata[col], ata[pivot] = ata[pivot], ata[col]
        atb[col], atb[pivot] = atb[pivot], atb[col]
        for r in range(n):
            if r == col:
                continue
            factor = ata[r][col] / ata[col][col]
            for c in range(col, n):
                ata[r][c] -= factor * ata[col][c]
            atb[r] -= factor * atb[col]
    return tuple(atb[i] / ata[i][i] for i in range(n))  # type: ignore[return-value]


def thread_cap(cpus: int | None = None) -> int:
    """How many threads the background face pass lets the ONNX runtime use: half the cores, between one and four.

    The runtime runs a model on a pool of its own, sized by default to
    every core. The background preparation has other threads doing
    other work (thumbnails, the local lane's pool, the AI lane's
    coordinator) and a person is using the computer, so the face pass
    gets its own cap instead of the whole machine. Not a setting: the
    same default as the local lane's worker count.
    """
    count = cpus if cpus is not None else (os.cpu_count() or 2)
    return max(1, min(4, count // 2))


class OnnxFaceEngine:
    """YuNet and SFace through `onnxruntime` on the CPU. Raises `FacesError` when the runtime or a model is missing.

    `threads` caps the runtime's own thread pool for both models (one
    thread inside an operator and one operator at a time, so the cap is
    the most cores a scan can keep busy); None leaves the runtime's
    default of every core, which is what a person's own scan (the People
    page, the console) keeps.
    """

    provider = LOCAL_ONNX
    model = LOCAL_MODEL_ID

    def __init__(self, directory: Path | None = None, *, min_score: float = DEFAULT_MIN_SCORE, threads: int | None = None) -> None:
        status = models_status(directory)
        if status.runtime_version is None:
            raise FacesError("onnxruntime is not installed in this build; the face pass cannot run (pip install photoflow[faces])")
        if not status.models_present:
            raise FacesError(status.summary)
        import numpy
        import onnxruntime

        self.version = str(status.runtime_version)
        self.min_score = min_score
        self._np = numpy
        options = onnxruntime.SessionOptions()
        options.log_severity_level = 3
        self.threads = None if threads is None else max(1, int(threads))
        if self.threads is not None:
            options.intra_op_num_threads = self.threads
            options.inter_op_num_threads = 1
            options.execution_mode = onnxruntime.ExecutionMode.ORT_SEQUENTIAL
        folder = status.directory
        detector, embedder = MODELS
        self._detector = onnxruntime.InferenceSession(str(folder / detector.file_name), options, providers=["CPUExecutionProvider"])
        self._embedder = onnxruntime.InferenceSession(str(folder / embedder.file_name), options, providers=["CPUExecutionProvider"])
        self._detector_input = self._detector.get_inputs()[0].name
        self._embedder_input = self._embedder.get_inputs()[0].name
        self._detector_outputs = [o.name for o in self._detector.get_outputs()]

    def _blob(self, image: Any, edge: int, *, bgr: bool) -> Any:
        """Float32 `(1, 3, edge, edge)` with no scaling. YuNet takes BGR (OpenCV's default blob); SFace takes RGB.

        OpenCV's `FaceRecognizerSF` builds its blob with `swapRB`, and an
        embedding made from a BGR crop agrees with OpenCV's at a cosine of
        only 0.59 against 1.00 for RGB (checked against `cv2` while this
        was built), so the order is part of the model's contract.
        """
        np = self._np
        array = np.asarray(image.convert("RGB"), dtype=np.float32)
        if bgr:
            array = array[:, :, ::-1]
        return np.ascontiguousarray(array.transpose(2, 0, 1)[np.newaxis, :, :, :])

    def detect(self, image: Any) -> list[Detection]:
        from PIL import Image

        np = self._np
        edge = DETECTOR_INPUT_EDGE
        scale = min(edge / image.width, edge / image.height)
        width = max(1, int(round(image.width * scale)))
        height = max(1, int(round(image.height * scale)))
        canvas = Image.new("RGB", (edge, edge))
        canvas.paste(image.convert("RGB").resize((width, height), Image.Resampling.BILINEAR), (0, 0))
        outputs = dict(zip(self._detector_outputs, self._detector.run(None, {self._detector_input: self._blob(canvas, edge, bgr=True)}), strict=True))
        detections: list[Detection] = []
        for stride in (8, 16, 32):
            cls = np.clip(outputs[f"cls_{stride}"][0, :, 0], 0.0, 1.0)
            obj = np.clip(outputs[f"obj_{stride}"][0, :, 0], 0.0, 1.0)
            bbox = outputs[f"bbox_{stride}"][0]
            kps = outputs[f"kps_{stride}"][0]
            scores = np.sqrt(cls * obj)
            cols = edge // stride
            for j in np.nonzero(scores >= self.min_score)[0]:
                row, col = divmod(int(j), cols)
                cx = (col + float(bbox[j, 0])) * stride
                cy = (row + float(bbox[j, 1])) * stride
                w = math.exp(float(bbox[j, 2])) * stride
                h = math.exp(float(bbox[j, 3])) * stride
                x1, y1 = (cx - w / 2) / scale, (cy - h / 2) / scale
                landmarks = tuple(((col + float(kps[j, 2 * k])) * stride / scale, (row + float(kps[j, 2 * k + 1])) * stride / scale) for k in range(5))
                box = (
                    max(0.0, x1),
                    max(0.0, y1),
                    min(float(image.width), x1 + w / scale) - max(0.0, x1),
                    min(float(image.height), y1 + h / scale) - max(0.0, y1),
                )
                if box[2] <= 0 or box[3] <= 0:
                    continue
                detections.append(Detection(box, landmarks, float(scores[j])))
        return _nms(detections, NMS_IOU)

    def embed(self, image: Any, detection: Detection) -> tuple[float, ...]:
        aligned = align_face(image, detection)
        output = self._embedder.run(None, {self._embedder_input: self._blob(aligned, EMBEDDER_INPUT_EDGE, bgr=False)})[0]
        return _normalize([float(v) for v in output.reshape(-1)[:EMBEDDING_SIZE]])


# ----------------------------------------------------------------------
# The crop cache
# ----------------------------------------------------------------------


class FaceCropCache:
    """`<thumbnails root>/faces/<key>.jpg`: one small square JPEG per face, written whole, deleted by Forget."""

    def __init__(self, thumbnails_root: Path | str) -> None:
        self.root = Path(thumbnails_root) / FACES_FOLDER

    @staticmethod
    def key(file_id: int, sha256: str, index: int) -> str:
        return f"{cache_key(file_id, sha256)}-{index}"

    def path_for(self, key: str) -> Path:
        return self.root / f"{key}.jpg"

    def write(self, key: str, data: bytes) -> Path:
        dest = self.path_for(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        partial = dest.with_name(f"{dest.name}.{os.getpid()}.partial")
        with open(partial, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(partial, dest)
        return dest

    def delete(self, keys: Iterable[str]) -> CropDeletion:
        """Delete the crops of `keys`. A crop that will not go (Windows holds a file another program has open) is reported, not dropped."""
        return self.delete_paths(self.path_for(key) for key in keys if key)

    def delete_paths(self, paths: Iterable[Path]) -> CropDeletion:
        deleted = 0
        failed: list[tuple[Path, str]] = []
        for path in paths:
            try:
                path.unlink()
                deleted += 1
            except FileNotFoundError:
                continue
            except OSError as exc:
                failed.append((path, f"{type(exc).__name__}: {exc.strerror or exc}"))
        return CropDeletion(deleted, tuple(failed))


@dataclass(frozen=True)
class CropDeletion:
    """What a crop deletion did: how many went, and the paths (with the OS's reason) that did not."""

    deleted: int
    failed: tuple[tuple[Path, str], ...] = ()

    @property
    def ok(self) -> bool:
        return not self.failed

    def describe(self) -> str:
        shown = "; ".join(f"{path} ({reason})" for path, reason in self.failed[:3])
        more = f"; and {len(self.failed) - 3} more" if len(self.failed) > 3 else ""
        return f"{len(self.failed)} crop(s) could not be deleted: {shown}{more}"


def crop_cache_for(config) -> FaceCropCache:
    return FaceCropCache(thumbnails_root_for(config))


# ----------------------------------------------------------------------
# A cloud vision provider, crop only
# ----------------------------------------------------------------------

_DESCRIBE_PROMPT = (
    "This is a small cropped photograph of one face. In at most eight words, describe what is visible "
    "(apparent age range, expression, glasses, hair). Do not guess who the person is and do not name anyone."
)


class CloudDescriber:
    """Sends one face crop (and nothing else) to an OpenAI, Anthropic or OpenAI-compatible vision model for a description.

    Built only after the gate passed for `crop`. `describe` takes the crop
    bytes the cache holds; there is no method that takes a path or a full
    picture.
    """

    def __init__(self, profile: AiProfileRow, secret: str | None, opener=None, timeout: float = 60.0) -> None:
        from photoflow.providers import _default_opener, _Http

        self.profile = profile
        self._http = _Http(profile, secret, opener or _default_opener, timeout)

    @property
    def label(self) -> str:
        return f"{self.profile.type}:{self.profile.model}"

    def describe(self, crop_jpeg: bytes) -> str:
        import base64

        data = base64.b64encode(crop_jpeg).decode("ascii")
        base = self.profile.base_url.rstrip("/")
        if self.profile.type == "anthropic":
            status, _headers, parsed = self._http.call(
                "POST",
                f"{base}/v1/messages",
                {
                    "model": self.profile.model,
                    "max_tokens": 40,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}},
                                {"type": "text", "text": _DESCRIBE_PROMPT},
                            ],
                        }
                    ],
                },
            )
            if status != 200:
                raise FacesError(f"the vision provider answered HTTP {status}")
            content = parsed.get("content") if isinstance(parsed, dict) else None
            text = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict)) if isinstance(content, list) else ""
            return text.strip()
        status, _headers, parsed = self._http.call(
            "POST",
            f"{base}/chat/completions",
            {
                "model": self.profile.model,
                "max_tokens": 40,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": _DESCRIBE_PROMPT},
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{data}"}},
                        ],
                    }
                ],
            },
        )
        if status != 200:
            raise FacesError(f"the vision provider answered HTTP {status}")
        try:
            return str(parsed["choices"][0]["message"]["content"]).strip()
        except (KeyError, IndexError, TypeError):
            return ""


# ----------------------------------------------------------------------
# The pass
# ----------------------------------------------------------------------

FACES_SCOPE = "every recorded file"
OUTCOME_SCANNED = "scanned"
OUTCOME_PRESENT = "present"
OUTCOME_SKIPPED = "skipped"
SKIP_VIDEO = "video"
SKIP_UNREADABLE = "unreadable"
SKIP_UNSUPPORTED = "unsupported"
SKIP_NO_THUMBNAIL = "no_thumbnail"
SKIP_DETECT_FAILED = "detect_failed"
#: The skips that make a run incomplete, because a later pass can do better.
RETRY_SKIPS = frozenset({SKIP_NO_THUMBNAIL, SKIP_DETECT_FAILED})


@dataclass
class FacesReport:
    """The numeric outcome of one `photoflow faces` pass over one source, as the run row carries it."""

    status: RunStatus
    account: str = ""
    provider: str = ""
    model: str = ""
    version: str = ""
    locality: str = ""
    files: int = 0
    scanned: int = 0
    present: int = 0
    skipped: int = 0
    skipped_by_reason: dict[str, int] = field(default_factory=dict)
    faces_found: int = 0
    crops_sent: int = 0
    #: After the pass: faces in no person, the units of near twins they fall into, and the units being asked about.
    unnamed: int = 0
    units: int = 0
    questions: int = 0
    message: str = ""

    @property
    def exit_code(self) -> ExitCode:
        return exit_code_for(self.status)

    def counts(self) -> dict[str, object]:
        return {
            "files": self.files,
            "scanned": self.scanned,
            "present": self.present,
            "skipped": self.skipped,
            "skipped_by_reason": dict(self.skipped_by_reason),
            "faces_found": self.faces_found,
            "crops_sent": self.crops_sent,
            "unnamed": self.unnamed,
            "units": self.units,
            "questions": self.questions,
            "provider": self.provider,
            "model": self.model,
            "version": self.version,
        }


def summary_line(report: FacesReport) -> str:
    skips = ", ".join(f"{reason} {count}" for reason, count in sorted(report.skipped_by_reason.items()))
    line = (
        f"faces {report.account}: {report.status.value}; {report.files} file(s), {report.scanned} scanned, "
        f"{report.present} present, {report.skipped} skipped{f' ({skips})' if skips else ''}; "
        f"{report.faces_found} face(s) found, {report.crops_sent} crop(s) sent; "
        f"{report.unnamed} not named in {report.units} group(s) of near twins, {report.questions} to ask about"
    )
    if report.message:
        line += f". {report.message}"
    return line


def _check_enabled(ai: AiConfig) -> None:
    if not ai.enabled:
        raise FacesError("AI is off in the config ([ai] enabled = false); no face pass runs and nothing is sent anywhere")


def faces_provider(ai: AiConfig, catalog: Catalog) -> ProfileChoice:
    """The profile the pass would use, by the slice 17 rule. `profile` None means no pass can run."""
    return choose_profile("faces", ai=ai, catalog=catalog)


@dataclass
class FacesSession:
    """What one face pass works with once it has been allowed to run: the profile, its gate decision and the tools."""

    ai: AiConfig
    settings: FacesConfig
    profile: AiProfileRow
    decision: Any
    engine: FaceEngine
    describer: CloudDescriber | None
    cache: ThumbnailCache
    crops: FaceCropCache


def open_session(config, *, catalog: Catalog, sink: AuditSink, engine: FaceEngine | None = None, credentials=None, opener=None) -> FacesSession:
    """Ask the gate and open the tools for a face pass. Raises `FacesError` (nothing written) when it may not run.

    Refuses with AI off, with no faces provider chosen, when the gate
    refuses, when the models or the runtime are missing, or when a cloud
    profile has no key. The pass over a source calls this once; the
    background preparation calls it once per page, so the gate is asked
    again for every batch of files.
    """
    ai: AiConfig = getattr(config, "ai", AiConfig())
    settings = faces_config_for(config)
    _check_enabled(ai)
    choice = faces_provider(ai, catalog)
    if choice.profile is None:
        raise FacesError(f"no faces provider: {choice.reason}. photoflow faces download-models saves the local one")
    profile = choice.profile
    decision = authorize(profile, "faces", "crop", ai=ai, catalog=catalog, sink=sink)
    if not decision.allowed:
        raise FacesError(f"the gate refused {profile.name}: {decision.reason}")
    if engine is None:
        engine = OnnxFaceEngine(min_score=settings.min_score)
    describer: CloudDescriber | None = None
    if profile.type != LOCAL_ONNX:
        secret = None
        if credentials is not None:
            try:
                secret = credentials.get(profile.name)
            except Exception:  # noqa: BLE001 - a damaged store is "no key"
                secret = None
        if profile_locality(profile) != LOCAL and not secret:
            raise FacesError(f"no API key is stored for {profile.name} (photoflow ai set-key {profile.name}); nothing was sent")
        describer = CloudDescriber(profile, secret, opener)
    return FacesSession(
        ai=ai, settings=settings, profile=profile, decision=decision, engine=engine, describer=describer,
        cache=ThumbnailCache(thumbnails_root_for(config)), crops=crop_cache_for(config),
    )


def _scan_copy(session: FacesSession, copy: CopyRecord, *, catalog: Catalog, sink: AuditSink, report: FacesReport) -> str:
    """Scan one file not yet scanned by this model, with its audit line. The skip reason, or "" when it was scanned.

    The one definition of the per-file work, for the pass over a source and
    for the background preparation's pages.
    """
    assert copy.id is not None
    engine, describer = session.engine, session.describer
    lookup = session.cache.lookup(copy.id, copy.sha256, SIZE_PREVIEW)
    if lookup.status == LOOKUP_PLACEHOLDER:
        reason = lookup.reason if lookup.reason in (SKIP_UNREADABLE, SKIP_UNSUPPORTED, SKIP_VIDEO) else SKIP_UNREADABLE
        _skip(report, sink, copy, reason, f"the thumbnail cache holds a {reason} placeholder")
        return reason
    if lookup.status != LOOKUP_READY or lookup.path is None:
        _skip(report, sink, copy, SKIP_NO_THUMBNAIL, "no preview thumbnail yet; run photoflow thumbnails")
        return SKIP_NO_THUMBNAIL
    sent_before = report.crops_sent
    try:
        found = _scan_one(
            copy, lookup.path, engine=engine, settings=session.settings, crops=session.crops, catalog=catalog,
            describer=describer, ai=session.ai, sink=sink, profile=session.profile, report=report,
        )
    except FacesError as exc:
        _skip(report, sink, copy, SKIP_DETECT_FAILED, str(exc), sent=report.crops_sent - sent_before, describer=describer)
        return SKIP_DETECT_FAILED
    except Exception as exc:  # noqa: BLE001 - one file's failure must not stop the pass
        _skip(report, sink, copy, SKIP_DETECT_FAILED, f"{type(exc).__name__}: {exc}", sent=report.crops_sent - sent_before, describer=describer)
        return SKIP_DETECT_FAILED
    report.scanned += 1
    report.faces_found += found
    return ""


# ----------------------------------------------------------------------
# The background preparation's side the documented contract
# ----------------------------------------------------------------------


def pending(catalog: Catalog, accounts: Sequence[str], engine: FaceEngine) -> int:
    """How many pictures of these sources this model has not scanned from their current bytes. A video is never scanned."""
    return catalog.pending_count("faces", accounts, (engine.provider, engine.model, engine.version), skip_suffixes=VIDEO_SUFFIXES)


def next_pending(catalog: Catalog, accounts: Sequence[str], engine: FaceEngine, *, before_id: int | None, limit: int) -> list[CopyRecord]:
    """The next page of the files `pending` counts, newest first below `before_id`."""
    return catalog.pending_page(
        "faces", accounts, (engine.provider, engine.model, engine.version), before_id=before_id, limit=limit, skip_suffixes=VIDEO_SUFFIXES
    )


def scan_page(
    session: FacesSession, copies: Iterable[CopyRecord], *, catalog: Catalog, sink: AuditSink, report: FacesReport
) -> tuple[list[int], list[int], bool]:
    """Scan these files, each recorded as it is done. `(settled without a scan, to try again later, stopped)`.

    A file whose thumbnail is a placeholder has no picture to read and is
    settled until its bytes change; one with no preview yet, or one the
    detector failed on, is tried again later.
    """
    settled: list[int] = []
    retry: list[int] = []
    stopped = False
    for copy in copies:
        if copy.id is None:
            continue
        if stop_requested():
            stopped = True
            break
        report.files += 1
        reason = _scan_copy(session, copy, catalog=catalog, sink=sink, report=report)
        if reason in RETRY_SKIPS:
            retry.append(copy.id)
        elif reason:
            settled.append(copy.id)
    return settled, retry, stopped


def run_faces(
    config,
    *,
    account_name: str,
    sink: AuditSink,
    catalog: Catalog,
    stream: TextIO,
    engine: FaceEngine | None = None,
    credentials=None,
    opener=None,
    refresh: bool = False,
) -> FacesReport:
    """The pass over one source, then the matching over every unnamed face. One run row.

    `config` is `photoflow.cli.Config`, typed loosely so this module does
    not import the CLI; `source`, the thumbnails root, `[ai]` and `[faces]`
    are read. Refuses (nothing written, no run row) with AI off, with no
    faces provider chosen, when the gate refuses, when the models or the
    runtime are missing, or when a cloud profile has no key. `engine` is
    the detector and embedder (the real one by default); `credentials` the
    store a cloud profile's key is read from; `refresh` scans every file
    again, carrying the owner's links to the faces found in the same place.
    """
    account = config.source(account_name)
    session = open_session(config, catalog=catalog, sink=sink, engine=engine, credentials=credentials, opener=opener)
    settings, profile, decision, describer = session.settings, session.profile, session.decision, session.describer
    engine, crops = session.engine, session.crops
    run_id = catalog.start_run(account=account.name, period=FACES_SCOPE, kind=RUN_KIND_FACES)
    sink.emit(
        "faces.started",
        {
            "account": account.name,
            "photoflow_version": __version__,
            "profile": profile.name,
            "locality": decision.locality,
            "provider": engine.provider,
            "model": engine.model,
            "version": engine.version,
            "describer": describer.label if describer is not None else None,
            "twin_distance": settings.twin_distance,
            "loose_distance": settings.loose_distance,
            "min_score": settings.min_score,
            "min_face_size": settings.min_face_size,
            "refresh": refresh,
            "run_row": run_id,
        },
    )
    report = FacesReport(
        status=RunStatus.OK, account=account.name, provider=engine.provider, model=engine.model, version=engine.version, locality=decision.locality
    )
    try:
        crops.delete(catalog.drop_stale_faces())
        scans = catalog.face_scans()
        stopped = False
        for copy in catalog.copies_for_account(account.name):
            if copy.id is None:
                continue
            if stop_requested():
                # Between files: each scanned file's faces are already
                # recorded, and a recorded scan is `present` on the next run.
                stopped = True
                break
            report.files += 1
            if media_kind(copy.path) == KIND_VIDEO:
                _skip(report, sink, copy, SKIP_VIDEO, "a video; faces in video are not read")
                continue
            scan = scans.get(copy.id)
            if (
                not refresh
                and scan is not None
                and scan.sha256 == copy.sha256
                and (scan.provider, scan.model, scan.version) == (engine.provider, engine.model, engine.version)
            ):
                report.present += 1
                _emit_item(sink, copy, OUTCOME_PRESENT, faces=scan.faces, provider=engine)
                continue
            _scan_copy(session, copy, catalog=catalog, sink=sink, report=report)
        if not stopped:
            matching = match_faces(catalog, settings, sink, should_stop=stop_requested)
            report.unnamed, report.units, report.questions = matching.faces, matching.units, matching.questions
        retry = sum(count for reason, count in report.skipped_by_reason.items() if reason in RETRY_SKIPS)
        if retry:
            report.status = RunStatus.INCOMPLETE
            report.message = f"{retry} file(s) could not be scanned yet. Run: photoflow thumbnails --account {account.name}, then photoflow faces"
        if stopped:
            report.status = RunStatus.STOPPED
            report.message = "Stopped after the current photo. Run it again to continue."
        return _finish(sink, report, stream, catalog, run_id)
    except BaseException as exc:
        closed = catalog.run(run_id)
        if closed is not None and not closed.finished:
            interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
            catalog.finish_run(run_id, status=RUN_INCOMPLETE if interrupted else RUN_FAILED, counts={"interrupted": True} if interrupted else {"crashed": True})
        raise


def _scan_one(
    copy: CopyRecord,
    preview_path: Path,
    *,
    engine: FaceEngine,
    settings: FacesConfig,
    crops: FaceCropCache,
    catalog: Catalog,
    describer: CloudDescriber | None,
    ai: AiConfig,
    sink: AuditSink,
    profile: AiProfileRow,
    report: FacesReport,
) -> int:
    """Detect, crop, embed and record one file; returns the faces found.

    Every crop sent is counted on `report` and audited the moment it is
    attempted, so a local failure afterwards cannot hide a transfer.
    """
    from PIL import Image, UnidentifiedImageError

    assert copy.id is not None
    try:
        with Image.open(preview_path) as opened:
            opened.load()
            image = opened.convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise FacesError(f"the preview thumbnail could not be read: {type(exc).__name__}: {exc}") from exc
    detections = [
        d for d in engine.detect(image) if d.score >= settings.min_score and d.size >= settings.min_face_size
    ]
    width, height = float(image.width), float(image.height)
    old = catalog.faces_for_file(copy.id)
    old_keys = [face.crop_key for face in old]
    new_faces: list[NewFace] = []
    crop_bytes: list[bytes] = []
    sendable: list[bool] = []
    for index, detection in enumerate(detections):
        key = FaceCropCache.key(copy.id, copy.sha256, index)
        jpeg = crop_face(image, detection)
        sendable.append(crop_fraction(image, detection) <= CROP_SEND_MAX_FRACTION)
        embedding = engine.embed(image, detection)
        x, y, w, h = detection.box
        new_faces.append(
            NewFace(
                box=(x / width, y / height, w / width, h / height),
                landmarks=tuple((px / width, py / height) for px, py in detection.landmarks),
                score=detection.score,
                embedding=pack_embedding(embedding),
                crop_key=key,
            )
        )
        crop_bytes.append(jpeg)
    sent = 0
    described_count = 0
    withheld = 0
    refused = 0
    if describer is not None and new_faces:
        # The gate before every crop, not once per file: a revocation
        # between two crops of the same picture stops the next send. A
        # refusal is not asked again within the file; the crops left are
        # withheld and the audit line says how many went before it. Only
        # the crops go, and a crop that is most of the picture (a
        # close-up) does not go at all: that would be the picture under a
        # `crop` authorization.
        described: list[NewFace] = []
        refusal: str | None = None
        for face, jpeg, allowed in zip(new_faces, crop_bytes, sendable, strict=True):
            text = ""
            if not allowed:
                withheld += 1
                sink.emit(
                    "faces.crop_withheld",
                    {"file_id": copy.id, "crop_key": face.crop_key, "reason": f"the crop covers more than {CROP_SEND_MAX_FRACTION:.0%} of the picture; not sent"},
                )
                described.append(face)
                continue
            if refusal is None:
                decision = authorize(profile, "faces", "crop", ai=ai, catalog=catalog, sink=sink)
                if not decision.allowed:
                    if sent == 0:
                        raise FacesError(f"the gate refused {profile.name} before any crop was sent: {decision.reason}")
                    refusal = decision.reason
            if refusal is not None:
                refused += 1
                sink.emit(
                    "faces.crop_refused",
                    {"file_id": copy.id, "crop_key": face.crop_key, "sent_before": sent, "reason": f"the gate refused {profile.name}: {refusal}"},
                )
                described.append(face)
                continue
            # Counted as sent before the call: the crop leaves with the
            # request, whatever comes back (a 429, a 400, a dropped
            # connection), and the audit line must say what left.
            sent += 1
            report.crops_sent += 1
            sink.emit(
                "faces.crop_sent",
                {"file_id": copy.id, "crop_key": face.crop_key, "sent_to": describer.label, "payload": "crop", "full_image_sent": False},
            )
            try:
                text = describer.describe(jpeg)
                described_count += 1
            except (FacesError, OSError, ValueError, HTTPException) as exc:
                sink.emit("faces.describe_failed", {"file_id": copy.id, "crop_key": face.crop_key, "reason": str(exc)})
            described.append(NewFace(face.box, face.landmarks, face.score, face.embedding, face.crop_key, text, describer.label if text else ""))
        new_faces = described
    carry: dict[int, int] = {}
    # Approval and rejection follow the same face in the same bytes only.
    # A face found in changed bytes is a fresh suggestion: a box at the
    # same place in a different picture is not the same person.
    for face in (f for f in old if f.sha256 == copy.sha256):
        best, best_iou = None, 0.0
        for index, candidate in enumerate(new_faces):
            iou = box_iou(face.box, candidate.box)
            if iou > best_iou and index not in carry.values():
                best, best_iou = index, iou
        if best is not None and best_iou >= 0.5:
            carry[face.id] = best
    crops.delete(key for key in old_keys if key not in {f.crop_key for f in new_faces})
    for face, jpeg in zip(new_faces, crop_bytes, strict=True):
        crops.write(face.crop_key, jpeg)
    catalog.record_file_faces(
        copy.id, sha256=copy.sha256, provider=engine.provider, model=engine.model, version=engine.version, faces=new_faces, carry=carry
    )
    _emit_item(
        sink, copy, OUTCOME_SCANNED, faces=len(new_faces), provider=engine,
        sent=sent, describer=describer.label if describer is not None else None, carried=len(carry), withheld=withheld,
        described=described_count, refused=refused,
    )
    return len(new_faces)


def _skip(
    report: FacesReport, sink: AuditSink, copy: CopyRecord, reason: str, message: str, *, sent: int = 0, describer: CloudDescriber | None = None
) -> None:
    report.skipped += 1
    report.skipped_by_reason[reason] = report.skipped_by_reason.get(reason, 0) + 1
    _emit_item(sink, copy, OUTCOME_SKIPPED, reason=reason, message=message, sent=sent, describer=describer.label if describer is not None else None)


def _emit_item(
    sink: AuditSink,
    copy: CopyRecord,
    outcome: str,
    *,
    faces: int | None = None,
    provider: FaceEngine | None = None,
    reason: str = "",
    message: str = "",
    sent: int = 0,
    describer: str | None = None,
    carried: int = 0,
    withheld: int = 0,
    described: int = 0,
    refused: int = 0,
) -> None:
    fields: dict[str, object] = {
        "account": copy.account,
        "asset_id": copy.asset_id,
        "role": copy.role,
        "file_id": copy.id,
        "path": copy.path,
        "sha256": copy.sha256,
        "outcome": outcome,
    }
    if faces is not None:
        fields["faces"] = faces
    if provider is not None:
        fields.update({"provider": provider.provider, "model": provider.model, "version": provider.version})
    if reason:
        fields["reason"] = reason
    if message:
        fields["message"] = message
    if outcome == OUTCOME_SKIPPED and sent:
        # The file failed after a crop had already left: say what went.
        fields["crops_sent"] = sent
        fields["sent_to"] = describer
        fields["payload"] = "crop"
        fields["full_image_sent"] = False
    if outcome == OUTCOME_SCANNED:
        fields["carried_links"] = carried
        fields["crops_sent"] = sent
        fields["full_image_sent"] = False
        if describer is not None:
            fields["sent_to"] = describer
            fields["payload"] = "crop" if sent else "nothing"
            fields["crops_described"] = described
            fields["crops_withheld"] = withheld
            fields["crops_refused"] = refused
            fields["note"] = f"{sent} face crop(s) of {CROP_EDGE}x{CROP_EDGE} pixels sent to {describer}; the full picture was not" + (
                f"; {sent - described} send(s) failed, no description" if sent != described else ""
            ) + (
                f"; {withheld} crop(s) withheld as most of the picture" if withheld else ""
            ) + (
                f"; {refused} crop(s) not sent, the gate refused after {sent}" if refused else ""
            )
        else:
            fields["sent_to"] = None
            fields["payload"] = "nothing"
            fields["note"] = "local detector and embedder; nothing left this machine"
    sink.emit("faces.item", fields)


def _finish(sink: AuditSink, report: FacesReport, stream: TextIO, catalog: Catalog, run_id: int) -> FacesReport:
    status = {RunStatus.OK: "complete", RunStatus.INCOMPLETE: RUN_INCOMPLETE, RunStatus.STOPPED: RUN_STOPPED}.get(report.status, RUN_FAILED)
    catalog.finish_run(run_id, status=status, counts=report.counts())
    sink.emit("faces.finished", {"account": report.account, "status": report.status.value, "exit_code": int(report.exit_code), **report.counts()})
    print(summary_line(report), file=stream)
    return report


# ----------------------------------------------------------------------
# Matching: near twins, the order of offer, and the loose matches
# ----------------------------------------------------------------------

#: About how many similarities are held at once while comparing faces
#: (`rows * faces` float32 cells), so the working memory stays near 32 MB
#: however many faces there are.
_BLOCK_CELLS = 8_000_000
#: How many near pairs the matching keeps from its one pass over every face (about 8 bytes each).
_PAIRS_KEPT = 6_000_000
#: How many of the biggest units are looked at for "is this one like a face already offered higher up".
_OFFER_POOL = 3000


@dataclass(frozen=True)
class MatchReport:
    """What one matching found: unnamed faces, the units they fell into, and how many units look a bit like someone named."""

    faces: int = 0
    units: int = 0
    questions: int = 0
    confirmed: int = 0
    fresh: bool = True
    stopped: bool = False


def _unit_vectors(blobs: Sequence[bytes]) -> Any:
    """The embeddings as rows of unit length, float32. Every blob must be the same length."""
    import numpy as np

    matrix = np.frombuffer(b"".join(blobs), dtype="<f4").reshape(len(blobs), -1).astype(np.float32)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


def _same_length(rows: Sequence[tuple], blob_at: int) -> tuple[list[tuple], list[tuple]]:
    """Rows whose embedding has the usual length, and the odd ones out (another model's), which are never compared."""
    if not rows:
        return [], []
    lengths: dict[int, int] = {}
    for row in rows:
        lengths[len(row[blob_at])] = lengths.get(len(row[blob_at]), 0) + 1
    usual = max(lengths, key=lambda size: (lengths[size], size))
    if usual == 0 or usual % 4:
        return [], list(rows)
    return [row for row in rows if len(row[blob_at]) == usual], [row for row in rows if len(row[blob_at]) != usual]


def match_faces(
    catalog: Catalog,
    settings: FacesConfig | None = None,
    sink: AuditSink | None = None,
    *,
    should_stop: Callable[[], bool] | None = None,
) -> MatchReport:
    'Work out, for every face in no person and not dismissed, the unit it is in and whether the unit looks a bit like someone named.'
    import numpy as np

    settings = settings or FacesConfig()
    state = catalog.face_match_state()
    usable, odd = _same_length(catalog.unnamed_face_embeddings(), 1)
    stop = should_stop or (lambda: False)
    twins: list[tuple[int, int, float]] = [(face_id, face_id, 0.0) for face_id, _blob in odd]
    leads: list[tuple[int, int, int | None, float | None, int | None]] = [(face_id, 1, None, None, None) for face_id, _blob in odd]
    questions = 0
    confirmed_count = 0
    if usable:
        ids = np.array([row[0] for row in usable], dtype=np.int64)
        vectors = _unit_vectors([row[1] for row in usable])
        count = len(ids)
        twin_similarity = 1.0 - float(settings.twin_distance)
        block = max(16, min(1024, _BLOCK_CELLS // count))
        degree = np.zeros(count, dtype=np.int64)
        # Who is near whom, kept from the one pass that compares every face with every other, as long
        # as it stays small (a few million pairs); past that a lead's row is simply compared again.
        near: list[tuple[Any, Any] | None] = [None] * count
        kept = 0
        for start in range(0, count, block):
            if stop():
                return MatchReport(stopped=True)
            similarity = vectors[start : start + block] @ vectors.T
            close = similarity >= twin_similarity
            degree[start : start + block] = close.sum(axis=1)
            if kept <= _PAIRS_KEPT:
                for row in range(close.shape[0]):
                    columns = np.nonzero(close[row])[0]
                    kept += len(columns)
                    if kept > _PAIRS_KEPT:
                        break
                    near[start + row] = (columns.astype(np.int32), np.clip(1.0 - similarity[row][columns], 0.0, 2.0).astype(np.float32))
        lead_of = np.full(count, -1, dtype=np.int64)
        distance = np.zeros(count, dtype=np.float32)
        alone = degree <= 1
        lead_of[alone] = np.nonzero(alone)[0]
        # Most near twins first, the lower face id first among equals, so two runs offer the same faces.
        order = np.lexsort((ids, -degree))
        for step, index in enumerate(order.tolist()):
            if lead_of[index] != -1:
                continue
            if step % 256 == 0 and stop():
                return MatchReport(stopped=True)
            stored = near[index]
            if stored is None:
                line = vectors[index] @ vectors.T
                columns = np.nonzero(line >= twin_similarity)[0]
                how_far = np.clip(1.0 - line[columns], 0.0, 2.0)
            else:
                columns, how_far = stored
            free = lead_of[columns] == -1
            members = columns[free]
            lead_of[members] = index
            distance[members] = how_far[free]
            lead_of[index] = index
            distance[index] = 0.0
        del near
        sizes = np.bincount(lead_of, minlength=count)
        lead_indices = np.nonzero(sizes)[0]

        candidate: dict[int, tuple[int, float]] = {}
        confirmed, _odd_confirmed = _same_length(catalog.confirmed_face_embeddings(), 2)
        confirmed = [row for row in confirmed if len(row[2]) == vectors.shape[1] * 4]
        confirmed_count = len(confirmed)
        if confirmed and len(lead_indices):
            person_ids = np.array([row[1] for row in confirmed], dtype=np.int64)
            known = _unit_vectors([row[2] for row in confirmed])
            loose_similarity = 1.0 - float(settings.loose_distance)
            index_of = {int(face_id): position for position, face_id in enumerate(ids.tolist())}
            refused: dict[int, set[int]] = {}
            for face_id, person_id in catalog.not_person_pairs():
                where = index_of.get(face_id)
                if where is not None:
                    refused.setdefault(int(lead_of[where]), set()).add(person_id)
            rows_at_once = max(16, min(1024, _BLOCK_CELLS // len(confirmed)))
            for start in range(0, len(lead_indices), rows_at_once):
                if stop():
                    return MatchReport(stopped=True)
                chunk = lead_indices[start : start + rows_at_once]
                similarity = vectors[chunk] @ known.T
                for row, lead in enumerate(chunk.tolist()):
                    line = similarity[row]
                    no = refused.get(lead)
                    if no:
                        line = np.where(np.isin(person_ids, list(no)), -2.0, line)
                    best = int(line.argmax())
                    if float(line[best]) >= loose_similarity:
                        candidate[lead] = (int(person_ids[best]), float(min(2.0, max(0.0, 1.0 - float(line[best])))))
        for index in range(count):
            twins.append((int(ids[index]), int(ids[int(lead_of[index])]), float(distance[index])))
        # The order of offer: most near twins first, but a face that looks a bit like one already
        # higher up waits behind the ones that do not, so the first screen is different people and
        # not twenty pictures of whoever is photographed most.
        by_size = sorted(lead_indices.tolist(), key=lambda lead: (-int(sizes[lead]), int(ids[lead])))
        pool = by_size[:_OFFER_POOL]
        front: list[int] = []
        behind: list[int] = []
        if pool:
            if stop():
                return MatchReport(stopped=True)
            alike = vectors[pool] @ vectors[pool].T >= 1.0 - float(settings.loose_distance)
            ahead: list[int] = []
            for position, lead in enumerate(pool):
                if ahead and bool(alike[position, ahead].any()):
                    behind.append(lead)
                else:
                    ahead.append(position)
                    front.append(lead)
        for rank, lead in enumerate(front + behind + by_size[_OFFER_POOL:]):
            person_id, how_far = candidate.get(lead, (None, None))
            leads.append((int(ids[lead]), int(sizes[lead]), person_id, how_far, rank))
        questions = len(candidate)
    if stop():
        return MatchReport(stopped=True)
    fresh = catalog.replace_face_matches(twins, leads, edits_seen=state.edits)
    report = MatchReport(faces=len(twins), units=len(leads), questions=questions, confirmed=confirmed_count, fresh=fresh)
    if sink is not None:
        sink.emit(
            "faces.matched",
            {
                "faces": report.faces, "units": report.units, "questions": report.questions, "confirmed_faces": report.confirmed,
                "twin_distance": settings.twin_distance, "loose_distance": settings.loose_distance, "overtaken": not fresh,
            },
        )
    return report


def absorb_confirmed(catalog: Catalog, settings: FacesConfig | None, person_id: int, face_ids: Sequence[int]) -> int:
    """These faces were just confirmed for a person: every unit that now looks a bit like them becomes a question about them.

    The quick half of the matching, done at once after a name, a click on
    an existing name or a Yes, so the next questions are there when the
    page comes back: each lead against the few new faces only. A lead
    already nearer to a face of someone else keeps that person, and a
    unit the owner said No to for this person is left alone. Returns how
    many units changed.
    """
    import numpy as np

    settings = settings or FacesConfig()
    fresh = [row for row in catalog.embeddings_of(face_ids) if row[1]]
    leads = catalog.lead_embeddings()
    if not fresh or not leads:
        return 0
    size = len(fresh[0][1])
    fresh = [row for row in fresh if len(row[1]) == size]
    leads = [row for row in leads if len(row[3]) == size]
    if not fresh or not leads or size % 4:
        return 0
    new = _unit_vectors([row[1] for row in fresh])
    refused = catalog.leads_not_person(person_id)
    loose = float(settings.loose_distance)
    changed: list[tuple[int, int, float]] = []
    step = max(16, min(4096, _BLOCK_CELLS // len(fresh)))
    for start in range(0, len(leads), step):
        chunk = leads[start : start + step]
        nearest = 1.0 - (_unit_vectors([row[3] for row in chunk]) @ new.T).max(axis=1)
        for (lead_id, current, how_far, _blob), value in zip(chunk, np.clip(nearest, 0.0, 2.0).tolist(), strict=True):
            if value > loose or lead_id in refused:
                continue
            if current is not None and current != person_id and how_far is not None and how_far <= value:
                continue
            if current == person_id and how_far is not None and how_far <= value:
                continue
            changed.append((lead_id, person_id, float(value)))
    return catalog.set_lead_candidates(changed)


# ----------------------------------------------------------------------
# The owner's word
# ----------------------------------------------------------------------


def resolve_person(catalog: Catalog, ref: str | int) -> PersonRow:
    """A named person by id, `#<id>` or exact name; `FacesError` naming what was tried when there is none."""
    text = str(ref).strip()
    person: PersonRow | None = None
    if text.startswith("#"):
        text = text[1:]
    if text.isdigit():
        person = catalog.person(int(text))
    if person is None and text:
        person = catalog.person_by_name(str(ref).strip())
    if person is None:
        raise FacesError(f"no person {ref!r}; photoflow people list shows them by id and name")
    return person


def _clean_name(name: str) -> str:
    clean = " ".join(str(name).split())
    if not clean or len(clean) > 80:
        raise FacesError("a person's name is one to eighty characters")
    return clean


def unit_of(catalog: Catalog, face_id: int) -> tuple[int, list[int]]:
    """`(lead face id, every face id in the unit)` for the unit an unnamed face is in. `FacesError` for a face that is named, dismissed or gone.

    A face found since the last matching is in no unit yet: it stands
    alone, so naming it names it and nothing else.
    """
    lead = catalog.face_lead(int(face_id))
    if lead is not None:
        return lead.face_id, catalog.unit_face_ids(lead.face_id)
    face = catalog.face(int(face_id))
    if face is None:
        raise FacesError(f"no face {face_id}; photoflow people who lists the faces that can be named")
    if face.person_id is not None:
        raise FacesError(f"face {face_id} already has a name; photoflow people take-out {face_id} takes it out first")
    if face.rejected:
        raise FacesError(f"face {face_id} is dismissed; photoflow people dismissed lists what can be brought back")
    return int(face_id), [int(face_id)]


def _chosen_faces(
    catalog: Catalog, face_id: int, only: Sequence[int] | None, expect: int | None, done: str, exclude: Sequence[int] = ()
) -> tuple[int, list[int]]:
    """The faces one click covers: the unit, or exactly the faces the page showed (`only`), without the ones clicked out. Never more than `expect`."""
    lead, members = unit_of(catalog, face_id)
    out = set(_clicked_out(face_id, exclude))
    wanted = [value for value in (dict.fromkeys(int(value) for value in only) if only is not None else members) if value not in out]
    ids = [int(face_id)] + [value for value in wanted if value != int(face_id)] if int(face_id) in wanted else wanted
    if expect is not None and len(ids) > int(expect):
        raise FacesError(f"{len(ids)} faces would be {done}, more than the {int(expect)} shown. Nothing was changed; look again and repeat it.")
    return lead, ids


def _clicked_out(face_id: int, exclude: Sequence[int]) -> list[int]:
    """The faces clicked out of a unit. The face the change was asked for is never one of them."""
    return [value for value in dict.fromkeys(int(value) for value in exclude) if value != int(face_id)]


def _refused(exc: PeopleConflict) -> FacesError:
    return FacesError(f"{exc}. Nothing was changed.")


def name_face(
    face_id: int,
    name: str,
    *,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO | None = None,
    only: Sequence[int] | None = None,
    exclude: Sequence[int] = (),
    expect: int | None = None,
    settings: FacesConfig | None = None,
) -> FacesChange:
    """`photoflow people name FACE NAME`: this face and its near twins are this person. Nothing looser is touched.

    With a name nobody has yet, the person is made; with a name already
    given, the faces join that person (what "merge" used to be). `only`
    is the exact faces the page showed and `expect` the number on its
    button: the change never covers more than `expect` faces, and is
    refused whole when it would. `exclude` are faces the owner clicked out
    as wrong: they stay unnamed and are never asked about this person.
    """
    clean = _clean_name(name)
    lead, ids = _chosen_faces(catalog, face_id, only, expect, "named", exclude)
    try:
        change = catalog.confirm_faces(ids, name=clean, exclude_ids=_clicked_out(face_id, exclude), action="name", limit=expect)
    except PeopleConflict as exc:
        raise _refused(exc) from exc
    if not change.faces:
        raise FacesError("there is nothing to name: those faces already have a name or are dismissed")
    absorb_confirmed(catalog, settings, int(change.person_id), change.face_ids)
    sink.emit(
        "people.named",
        {"person_id": change.person_id, "name": change.person_name, "created": change.created, "faces": change.faces, "lead_face_id": lead, "excluded": len(exclude)},
    )
    if stream is not None:
        print(f"people: {change.summary} (person #{change.person_id})", file=stream)
    return change


def answer_face(
    face_id: int,
    person: str | int,
    *,
    yes: bool,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO | None = None,
    only: Sequence[int] | None = None,
    exclude: Sequence[int] = (),
    expect: int | None = None,
    settings: FacesConfig | None = None,
) -> FacesChange:
    """`photoflow people yes|no FACE PERSON`: the owner's answer to "is this face that person", for the face and its near twins.

    Yes puts them with the person. No leaves them unnamed and stops the
    question being asked about that person for any of them; they may
    still be named as somebody else or dismissed. `exclude` are faces the
    owner clicked out before answering: the answer does not cover them.
    After a Yes they stay unnamed and are not asked about that person
    (the owner looked and said they are someone else); a No leaves them
    as they were.
    """
    target = resolve_person(catalog, person)
    lead, ids = _chosen_faces(catalog, face_id, only, expect, "answered", exclude)
    try:
        if yes:
            change = catalog.confirm_faces(ids, person_id=target.id, exclude_ids=_clicked_out(face_id, exclude), action="yes", limit=expect)
        else:
            change = catalog.deny_faces(ids, target.id, limit=expect)
    except PeopleConflict as exc:
        raise _refused(exc) from exc
    if not change.faces:
        raise FacesError("there is nothing to answer: those faces already have a name or are dismissed")
    if yes:
        absorb_confirmed(catalog, settings, target.id, change.face_ids)
    sink.emit(
        "people.answered",
        {"person_id": target.id, "name": target.name, "answer": "yes" if yes else "no", "faces": change.faces, "lead_face_id": lead, "excluded": len(exclude)},
    )
    if stream is not None:
        print(f"people: {change.summary}", file=stream)
    return change


def take_out_face(face_id: int, *, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None) -> FacesChange:
    """`photoflow people take-out FACE`: one face is not the person it was put with. It is unnamed again and not asked about them."""
    change = catalog.take_face_out(int(face_id))
    if not change.faces:
        raise FacesError(f"face {face_id} is with no named person; there is nothing to take it out of")
    sink.emit("people.face_taken_out", {"face_id": int(face_id), "person_id": change.person_id, "name": change.person_name})
    if stream is not None:
        print(f"people: face {face_id} taken out of {change.person_name}", file=stream)
    return change


def dismiss_face(
    face_id: int,
    *,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO | None = None,
    only: Sequence[int] | None = None,
    expect: int | None = None,
) -> FacesChange:
    """`photoflow people dismiss FACE`: not someone to keep track of. The face and its near twins are hidden; nothing is deleted."""
    lead, ids = _chosen_faces(catalog, face_id, only, expect, "dismissed")
    try:
        change = catalog.dismiss_faces(ids, lead_id=int(face_id), limit=expect)
    except PeopleConflict as exc:
        raise _refused(exc) from exc
    if not change.faces:
        raise FacesError("there is nothing to dismiss: those faces already have a name or are dismissed")
    sink.emit("people.dismissed", {"dismissal_id": change.dismissal_id, "faces": change.faces, "lead_face_id": lead})
    if stream is not None:
        print(f"people: {change.summary} Nothing was deleted; photoflow people bring-back {change.dismissal_id} puts them back", file=stream)
    return change


def bring_back(dismissal_id: int, *, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None) -> FacesChange:
    """`photoflow people bring-back ID`: the faces dismissed together are back under "Who is this?"."""
    change = catalog.restore_dismissal(int(dismissal_id))
    if not change.faces:
        raise FacesError(f"no dismissal {dismissal_id}; photoflow people dismissed lists them")
    sink.emit("people.brought_back", {"dismissal_id": int(dismissal_id), "faces": change.faces})
    if stream is not None:
        print(f"people: {change.summary}", file=stream)
    return change


def rename_person(ref: str | int, name: str, *, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None) -> FacesChange:
    """`photoflow people rename PERSON NAME`."""
    person = resolve_person(catalog, ref)
    clean = _clean_name(name)
    if clean == person.name:
        raise FacesError(f"{clean!r} is already their name")
    try:
        change = catalog.rename_person(person.id, clean)
    except PeopleConflict as exc:
        raise _refused(exc) from exc
    sink.emit("people.renamed", {"person_id": person.id, "name": clean, "name_before": person.name})
    if stream is not None:
        print(f"people: {change.summary}", file=stream)
    return change


def unname_person(ref: str | int, *, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None, expect: int | None = None) -> FacesChange:
    """`photoflow people unname PERSON`: remove the name. Every face of theirs is unnamed again; nothing is deleted."""
    person = resolve_person(catalog, ref)
    try:
        change = catalog.unname_person(person.id, limit=expect)
    except PeopleConflict as exc:
        raise _refused(exc) from exc
    sink.emit("people.unnamed", {"person_id": person.id, "name": person.name, "faces": change.faces})
    if stream is not None:
        print(f"people: {change.summary}", file=stream)
    return change


def merge_people(from_ref: str | int, into_ref: str | int, *, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None) -> PersonRow:
    """`photoflow people merge FROM INTO`: two names turned out to be one person. Every face of FROM joins INTO and FROM goes."""
    source = resolve_person(catalog, from_ref)
    target = resolve_person(catalog, into_ref)
    if source.id == target.id:
        raise FacesError(f"person #{source.id} cannot be merged into itself")
    moved = catalog.merge_named_people(source.id, target.id)
    row = catalog.person(target.id)
    assert row is not None
    sink.emit("people.merged", {"from_person_id": source.id, "from_name": source.name, "faces_moved": moved, "person_id": row.id, "name": row.name, "faces": row.faces})
    if stream is not None:
        print(f"people: merged {source.label} ({moved} face(s)) into {row.label}; now {row.faces} face(s)", file=stream)
    return row


def undo_last(
    *, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None, record_id: int | None = None, expect: int | None = None
) -> FacesChange:
    """`photoflow people undo`: put back the last change made to the people.

    `record_id` and `expect` are the page's: the change it showed beside
    Undo and the number it gave. The undo is refused, with nothing
    changed, when the last change is by now a different one.
    """
    try:
        change = catalog.undo_people_change(record_id=record_id, limit=expect)
    except PeopleConflict as exc:
        raise _refused(exc) from exc
    if not change.summary:
        raise FacesError("there is nothing to undo")
    sink.emit("people.undone", {"action": change.undone, "faces": change.faces})
    if stream is not None:
        print(f"people: {change.summary}", file=stream)
    return change


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def remove_face_data(
    config,
    *,
    catalog: Catalog,
    sink: AuditSink,
    stream: TextIO | None = None,
    person: str | int | None = None,
    expect: int | None = None,
    now: datetime | None = None,
) -> FacesChange:
    """`photoflow people remove PERSON | --everyone`: face data out of sight now, erased after `REMOVED_KEPT_DAYS` days.

    One named person's faces (with the name, the answers about them and
    what was learned about those faces), or every face. Nothing else in
    PhotoFlow sees them from this moment. The crops and the rows are kept
    apart until the removal is erased (`erase_due_removals`, or
    `erase_removed` at once), and `restore_removed` puts everything back
    until then. No photo is touched. Refused whole when it would take
    more faces than `expect`.
    """
    del config
    target = resolve_person(catalog, person) if person is not None else None
    moment = now or datetime.now(UTC)
    try:
        change = catalog.remove_face_data(target.id if target is not None else None, erase_after=_stamp(moment + timedelta(days=REMOVED_KEPT_DAYS)), limit=expect)
    except PeopleConflict as exc:
        raise _refused(exc) from exc
    sink.emit(
        "faces.removed",
        {
            "scope": "person" if target is not None else "all", "person_id": target.id if target is not None else None,
            "faces": change.faces, "photos": change.photos, "removal_id": change.removal_id, "kept_days": REMOVED_KEPT_DAYS,
        },
    )
    if stream is not None:
        what = f"for {target.label}" if target is not None else "for every face"
        print(
            f"faces: removed face data {what}: {change.faces} face(s) in {change.photos} photo(s). No photo was touched. "
            f"photoflow people restore {change.removal_id} brings it back for {REMOVED_KEPT_DAYS} days; after that it is erased.",
            file=stream,
        )
    return change


def restore_removed(removal_id: int, *, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None) -> FacesChange:
    """`photoflow people restore ID`: bring removed face data back as it was."""
    if catalog.removal(int(removal_id)) is None:
        raise FacesError(f"no removal {removal_id}; photoflow people removed lists what can be brought back")
    change = catalog.restore_removal(int(removal_id))
    sink.emit("faces.restored", {"removal_id": int(removal_id), "faces": change.faces})
    if stream is not None:
        print(f"faces: {change.summary}", file=stream)
    return change


def erase_removed(
    config, removal_id: int, *, catalog: Catalog, sink: AuditSink, stream: TextIO | None = None, expect: int | None = None, reason: str = "asked"
) -> FacesChange:
    """`photoflow people erase ID`: erase a removal for good, now. Crops first, rows after.

    A crop that will not go (Windows holds a file another program has
    open) stops the erase before any row is deleted, so the removal is
    still there to erase again, instead of a private crop left on disk
    with nothing that names it.
    """
    row = catalog.removal(int(removal_id))
    if row is None:
        raise FacesError(f"no removal {removal_id}; photoflow people removed lists them")
    faces = catalog.removal_face_count(int(removal_id))
    if expect is not None and faces > int(expect):
        raise FacesError(f"{faces} faces would be erased, more than the {int(expect)} shown. Nothing was changed; look again and repeat it.")
    crops = crop_cache_for(config)
    gone = crops.delete(catalog.removal_crop_keys(int(removal_id)))
    if not gone.ok:
        sink.emit("faces.erase_failed", {"removal_id": int(removal_id), "crops_deleted": gone.deleted, "crops_failed": [str(p) for p, _ in gone.failed], "catalog_changed": False})
        raise FacesError(f"{gone.describe()}. Nothing was erased from PhotoFlow's records; close whatever holds the file and erase again")
    try:
        change = catalog.erase_removal(int(removal_id), limit=expect)
    except PeopleConflict as exc:
        raise _refused(exc) from exc
    sink.emit("faces.erased", {"removal_id": int(removal_id), "scope": row.scope, "faces": change.faces, "crops": gone.deleted, "reason": reason})
    if stream is not None:
        print(f"faces: {change.summary} {gone.deleted} crop(s) deleted.", file=stream)
    return change


def erase_due_removals(config, *, catalog: Catalog, sink: AuditSink, now: datetime | None = None) -> int:
    """Erase every removal whose days are up. Returns how many were erased; one that will not go is tried again next time."""
    moment = _stamp(now or datetime.now(UTC))
    erased = 0
    for row in catalog.removals():
        if row.erase_after > moment:
            continue
        try:
            erase_removed(config, row.id, catalog=catalog, sink=sink, reason="days_up")
            erased += 1
        except FacesError:
            continue
    return erased


def format_people(catalog: Catalog, *, faces: bool = False) -> list[str]:
    """`photoflow people list`: the numbers, then one line per named person; with `faces`, one indented line per face."""
    totals = catalog.people_totals()
    questions = sum(count for _units, count in catalog.question_totals().values())
    lines = [
        f"people: {totals.people} named; {totals.faces} face(s) in {totals.scanned_files} scanned file(s): {totals.named_faces} named, "
        f"{totals.open_faces} not named in {totals.units} group(s) of near twins, {totals.dismissed_faces} dismissed; "
        f"{questions} face(s) waiting on a yes or no"
    ]
    for person in catalog.named_people():
        lines.append(f"#{person.id} {person.name}: {person.faces} face(s)")
        if faces:
            for face in catalog.faces(person_id=person.id):
                lines.append(f"  face {face.id}: file {face.file_id} {Path(face.path).name if face.path else ''}, score {face.score:.2f}")
    return lines


def format_who(catalog: Catalog, *, limit: int = 21) -> list[str]:
    """`photoflow people who`: the faces offered first, with how many are just like each, and who it is asked about."""
    names = {person.id: person.name for person in catalog.named_people()}
    asking = len(names) >= QUESTIONS_AFTER_PEOPLE
    lines: list[str] = []
    for lead in catalog.who_leads(int(limit), questions_out=False):
        line = f"face {lead.face_id}: {lead.faces - 1} just like it"
        if asking and lead.person_id in names:
            line += f"; is this {names[lead.person_id]}? photoflow people yes|no {lead.face_id} {names[lead.person_id]!r}"
        lines.append(line)
    if not lines:
        lines.append("no faces to name: none found yet, or the matching has not run (photoflow faces)")
    return lines


def format_dismissed(catalog: Catalog) -> list[str]:
    lines = [f"dismissal {row.id}: {row.faces} face(s), dismissed {row.dismissed_at} (face {row.face.face_id})" for row in catalog.dismissals()]
    return lines or ["nothing is dismissed"]


def format_removed(catalog: Catalog) -> list[str]:
    lines = [
        f"removal {row.id}: {row.faces} face(s){f' named {row.name}' if row.name else ''}, removed {row.removed_at}, erased for good after {row.erase_after}"
        for row in catalog.removals()
    ]
    return lines or ["no removed face data is waiting"]


# ----------------------------------------------------------------------
# The People page's value
# ----------------------------------------------------------------------

#: How many faces "Who is this?" offers at first, and with each "Show more faces": three rows of seven.
WHO_PAGE = 21
#: How many question cards the page shows at a time.
QUESTIONS_SHOWN = 4
#: How many question cards a person's own page shows at a time.
PERSON_QUESTIONS_SHOWN = 6
#: How many faces of a unit the panel shows before "See all": the lead, then the least alike first.
SAMPLE_FACES = 8
#: How many faces of a unit "See all" draws at most; a bigger unit shows its least alike ones.
UNIT_FACES_SHOWN = 240
#: How many of a person's photos and faces their page reads at once.
PERSON_PHOTOS = 120
PERSON_FACES = 120


@dataclass(frozen=True)
class FaceCard:
    """One face as the page draws it. `month` is `YYYY-MM` of the photo's date, "" when unknown or not asked for."""

    face_id: int
    crop_key: str
    file_id: int
    month: str = ""
    distance: float = 0.0


@dataclass(frozen=True)
class FaceUnit:
    """A face and the faces just like it: what one name, one answer or one dismissal covers."""

    lead: FaceCard
    faces: int
    #: The other faces of the unit, least alike first; the first few unless the whole unit was asked for.
    sample: tuple[FaceCard, ...] = ()
    person_id: int | None = None
    person_name: str = ""
    #: Every face id in the unit: exactly what an action on it is sent with.
    face_ids: tuple[int, ...] = ()

    @property
    def others(self) -> int:
        return max(0, self.faces - 1)


@dataclass(frozen=True)
class NamedPerson:
    id: int
    name: str
    faces: int
    cover: FaceCard | None = None
    #: Faces waiting on a yes or a no about this person.
    question_faces: int = 0


@dataclass(frozen=True)
class DismissedEntry:
    id: int
    faces: int
    dismissed_at: str
    face: FaceCard


@dataclass(frozen=True)
class RemovedEntry:
    id: int
    scope: str
    name: str | None
    faces: int
    photos: int
    removed_at: str
    erase_after: str
    crop_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class PersonPhoto:
    file_id: int
    sha256: str
    month: str = ""


@dataclass(frozen=True)
class PersonPage:
    """One named person's page: their photos, their faces, and the questions about them."""

    person: NamedPerson
    photos: int
    photo_rows: tuple[PersonPhoto, ...] = ()
    faces: tuple[FaceCard, ...] = ()
    #: How many newer faces come before `faces`: the Faces view shows `PERSON_FACES` at a time.
    faces_offset: int = 0
    questions: tuple[FaceUnit, ...] = ()
    question_faces: int = 0
    question_units: int = 0


@dataclass(frozen=True)
class UndoNote:
    summary: str
    faces: int
    action: str
    #: Which change this is, so Undo puts back this one and no other.
    id: int = 0


@dataclass(frozen=True)
class PeopleQuery:
    """What the page is looking at, so a read after a change comes back to the same place."""

    who_limit: int = WHO_PAGE
    #: Only this person's questions on the People page (a chip), None for everyone's.
    question_person: int | None = None
    #: The lead face of a unit whose every face is wanted ("See all").
    unit: int | None = None
    #: A named person whose page is open.
    person: int | None = None
    #: How many of that person's newest faces the Faces view has gone past.
    person_faces_offset: int = 0
    #: Whether the Dismissed page is open.
    dismissed: bool = False


@dataclass(frozen=True)
class PeopleView:
    """Everything the People page draws, built off the UI thread from the catalog alone. No embedding is read and nothing is compared here."""

    enabled: bool
    models: ModelsStatus
    provider_name: str | None
    provider_locality: str | None
    provider_reason: str
    crops_root: Path
    thumbnails_root: Path
    totals: PeopleTotals = field(default_factory=PeopleTotals)
    people: tuple[NamedPerson, ...] = ()
    who: tuple[FaceUnit, ...] = ()
    who_units: int = 0
    who_faces: int = 0
    #: Whether enough people are named for the questions to be asked.
    questions_on: bool = False
    names_needed: int = QUESTIONS_AFTER_PEOPLE
    questions: tuple[FaceUnit, ...] = ()
    question_units: int = 0
    question_faces: int = 0
    undo: UndoNote | None = None
    #: Faces were found that the matching has not looked at yet.
    stale: bool = False
    unit: FaceUnit | None = None
    person: PersonPage | None = None
    dismissed: tuple[DismissedEntry, ...] | None = None
    removed: tuple[RemovedEntry, ...] = ()
    query: PeopleQuery = field(default_factory=PeopleQuery)

    @property
    def can_run(self) -> bool:
        return self.enabled and self.provider_name is not None and self.models.ready

    def person_named(self, name: str) -> NamedPerson | None:
        return next((person for person in self.people if person.name == name), None)

    def summary(self) -> str:
        """The page's top line, in the owner's words."""
        if not self.enabled:
            return "AI is off, so PhotoFlow looks for no faces."
        total = self.totals.faces
        if not total:
            if self.totals.scanned_files:
                return "PhotoFlow has not found any faces in your photos yet."
            return "PhotoFlow has not looked for faces yet."
        found = f"PhotoFlow found {total:,} face{'s' if total != 1 else ''} in your photos."
        named = self.totals.named_faces
        if not self.people:
            return f"{found} Nobody has a name yet."
        return f"{found} {named:,} {'have' if named != 1 else 'has'} a name so far."


def _card(row: FaceCardRow, months: Mapping[int, str] | None = None) -> FaceCard:
    return FaceCard(face_id=row.face_id, crop_key=row.crop_key, file_id=row.file_id, month=(months or {}).get(row.file_id, ""), distance=row.distance)


def _unit(catalog: Catalog, lead: FaceLeadRow, names: Mapping[int, str], *, months: Mapping[int, str] | None = None, whole: bool = False) -> FaceUnit:
    rows = catalog.unit_faces(lead.face_id, limit=(UNIT_FACES_SHOWN if whole else SAMPLE_FACES) + 1)
    cards = [_card(row) for row in rows]
    head = next((card for card in cards if card.face_id == lead.face_id), None) or FaceCard(lead.face_id, lead.crop_key, lead.file_id)
    if months:
        head = replace(head, month=months.get(head.file_id, ""))
    return FaceUnit(
        lead=head,
        faces=lead.faces,
        sample=tuple(card for card in cards if card.face_id != lead.face_id),
        person_id=lead.person_id,
        person_name=names.get(lead.person_id, "") if lead.person_id is not None else "",
        face_ids=tuple(catalog.unit_face_ids(lead.face_id)),
    )


def _questions(catalog: Catalog, leads: Sequence[FaceLeadRow], names: Mapping[int, str]) -> tuple[FaceUnit, ...]:
    months = catalog.file_months([lead.file_id for lead in leads]) if leads else {}
    return tuple(_unit(catalog, lead, names, months=months) for lead in leads)


def build_people_view(config, catalog: Catalog, *, models_directory: Path | None = None, query: PeopleQuery | None = None) -> PeopleView:
    """The People page's value. Reads the catalog and the models folder; opens no model, compares no face, sends nothing.

    Everything that takes comparing faces (the units, their order, who a
    unit looks a bit like) was worked out beforehand by `match_faces` and
    is only read here, a screenful at a time: the people, the first
    `query.who_limit` faces to offer, a few questions, and whichever of
    the unit, the person's page or the Dismissed list `query` has open.
    """
    query = query or PeopleQuery()
    ai: AiConfig = getattr(config, "ai", AiConfig())
    choice = faces_provider(ai, catalog)
    totals = catalog.people_totals()
    asked = catalog.question_totals()
    named = catalog.named_people()
    names = {person.id: person.name for person in named}
    questions_on = len(named) >= QUESTIONS_AFTER_PEOPLE
    people = tuple(
        NamedPerson(
            id=person.id, name=person.name, faces=person.faces, cover=_card(person.cover) if person.cover is not None else None,
            question_faces=asked.get(person.id, (0, 0))[1] if questions_on else 0,
        )
        for person in named
    )
    who_units, who_faces = catalog.who_totals(questions_out=questions_on)
    who = tuple(_unit(catalog, lead, names) for lead in catalog.who_leads(max(1, int(query.who_limit)), questions_out=questions_on))
    questions: tuple[FaceUnit, ...] = ()
    question_units = question_faces = 0
    if questions_on:
        chosen = query.question_person if query.question_person in names else None
        questions = _questions(catalog, catalog.question_leads(QUESTIONS_SHOWN, person_id=chosen), names)
        if chosen is not None:
            question_units, question_faces = asked.get(chosen, (0, 0))
        else:
            question_units = sum(units for units, _faces in asked.values())
            question_faces = sum(faces for _units, faces in asked.values())
    last = catalog.last_people_change()
    unit: FaceUnit | None = None
    if query.unit is not None:
        lead = catalog.face_lead(int(query.unit))
        if lead is not None:
            unit = _unit(catalog, lead, names, whole=True)
    page: PersonPage | None = None
    if query.person is not None:
        person = next((entry for entry in people if entry.id == int(query.person)), None)
        if person is not None:
            photos = catalog.person_photos(person.id, limit=PERSON_PHOTOS)
            mine = catalog.question_leads(PERSON_QUESTIONS_SHOWN, person_id=person.id) if questions_on else []
            units, faces_waiting = asked.get(person.id, (0, 0)) if questions_on else (0, 0)
            # A whole screen at a time, and never past the last one: a face taken out can empty the screen it was on.
            last_screen = max(0, (person.faces - 1) // PERSON_FACES) * PERSON_FACES
            offset = min(max(0, int(query.person_faces_offset)) // PERSON_FACES * PERSON_FACES, last_screen)
            page = PersonPage(
                person=person,
                photos=catalog.person_photo_count(person.id),
                photo_rows=tuple(PersonPhoto(file_id=row.file_id, sha256=row.sha256, month=(row.chosen or "")[:7]) for row in photos),
                faces=tuple(_card(row) for row in catalog.person_face_cards(person.id, limit=PERSON_FACES, offset=offset)),
                faces_offset=offset,
                questions=_questions(catalog, mine, names),
                question_faces=faces_waiting,
                question_units=units,
            )
    dismissed: tuple[DismissedEntry, ...] | None = None
    removed: tuple[RemovedEntry, ...] = ()
    if query.dismissed:
        dismissed = tuple(DismissedEntry(id=row.id, faces=row.faces, dismissed_at=row.dismissed_at, face=_card(row.face)) for row in catalog.dismissals())
        removed = tuple(
            RemovedEntry(
                id=row.id, scope=row.scope, name=row.name, faces=row.faces, photos=row.photos, removed_at=row.removed_at,
                erase_after=row.erase_after, crop_keys=tuple(catalog.removal_crop_keys(row.id, limit=3, shared=True)),
            )
            for row in catalog.removals()
        )
    return PeopleView(
        enabled=ai.enabled,
        models=models_status(models_directory),
        provider_name=choice.profile.name if choice.profile is not None else None,
        provider_locality=choice.locality,
        provider_reason=choice.reason,
        crops_root=crop_cache_for(config).root,
        thumbnails_root=Path(thumbnails_root_for(config)),
        totals=totals,
        people=people,
        who=who,
        who_units=who_units,
        who_faces=who_faces,
        questions_on=questions_on,
        names_needed=max(0, QUESTIONS_AFTER_PEOPLE - len(named)),
        questions=questions,
        question_units=question_units,
        question_faces=question_faces,
        undo=UndoNote(summary=last.summary, faces=last.faces, action=last.action, id=last.id) if last is not None else None,
        stale=catalog.face_match_state().stale,
        unit=unit,
        person=page,
        dismissed=dismissed,
        removed=removed,
        query=query,
    )
