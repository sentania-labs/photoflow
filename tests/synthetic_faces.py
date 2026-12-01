"""A made-up library of faces with planted identities, for the People page's tests and its proof screenshots.

Nothing here is, or comes from, a real photograph or a real catalog. Every
"face" is a drawing (a few ellipses and polygons in made-up colours) and
every embedding is a random vector built so that the answer is known:

- an **identity** is one made-up person: a random direction in the
  embedding's 128 dimensions;
- a **look** of an identity (an age, a haircut, glasses on or off) is that
  direction nudged a fair way, so two looks of one person are a loose
  match for each other and never near twins;
- a **face** is a look nudged a little, so the faces of one look are near
  twins of each other.

With the default distances (`[faces] twin_distance` 0.3, `loose_distance`
0.55) the faces of one look fall in one unit, the looks of one person look
"a bit like" each other, and two different people never do, except for the
pairs planted as relatives, who look a bit like each other the way a
parent and a child do. `Planted.identity_of` says which made-up person
each face id belongs to, so a test can check that no change ever mixed
two of them or touched more faces than it said.

`build_library` writes it into a catalog through the catalog's own
methods (`record`, `record_file_faces`, `record_dates`), optionally with a
drawn crop per face and a drawn thumbnail per photo. Twenty thousand faces
take about a minute without pictures.
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from photoflow.catalog import Catalog, DateRow, NewFace
from photoflow.faces import FaceCropCache, pack_embedding
from photoflow.thumbnails import SIZE_GRID, SIZE_PREVIEW, ThumbnailCache

__all__ = ["FAMILY", "Look", "Planted", "build_library", "draw_face", "draw_photo", "plan"]

#: How far a look sits from its person, and a face from its look (the standard deviation per dimension).
LOOK_SPREAD = 0.064
FACE_SPREAD = 0.034
RELATIVE_SPREAD = 0.08
SIZE = 128

SKINS = ("#f6d3b3", "#eebf95", "#e2ad80", "#d09a66", "#b97c4d", "#8d5a36", "#6f4528")
HAIRS = ("#2b2019", "#3d2a1c", "#5a3d2b", "#7a4f2a", "#b9864a", "#d8b36a", "#a8452d", "#1a1a1e")
GREYS = ("#8c8f94", "#c9ccd1", "#b0b3b8")
SHIRTS = ("#3b5b7a", "#b6423a", "#2f7f73", "#d2a235", "#6a4c93", "#4a7c3f", "#c96f3b", "#44506b", "#8a3f5e", "#e4e1d8", "#2d2f36")
BACKS = ("#5c7ea6", "#7a9a6b", "#a88f6b", "#6f6a8f", "#4f7f86", "#9a6f6f", "#8a8f99", "#b29a5a", "#3f5670", "#6b8f7a", "#7f6f5a", "#56617a")
STYLES = ("short", "side", "buzz", "long", "bob", "curly", "bun", "spiky", "bald")


@dataclass(frozen=True)
class Look:
    """How one made-up person is drawn."""

    skin: str
    hair: str
    style: str
    shirt: str
    age: str = "adult"
    glasses: bool = False
    beard: bool = False


#: The made-up family: a name the tests and screenshots give them, how they are drawn, and whose relative they are.
FAMILY: tuple[tuple[str, Look, int | None], ...] = (
    ("Scott", Look("#eebf95", "#5a3d2b", "short", "#3b5b7a", glasses=True, beard=True), None),
    ("Robin", Look("#f6d3b3", "#b9864a", "spiky", "#b6423a", age="kid"), 0),
    ("Maya", Look("#d09a66", "#1a1a1e", "long", "#2f7f73"), None),
    ("Nora", Look("#eebf95", "#d8b36a", "bob", "#d2a235", age="kid"), 2),
    ("Lou", Look("#e2ad80", "#c9ccd1", "bald", "#4a7c3f", age="old", glasses=True), None),
    ("Jo", Look("#f6d3b3", "#c9ccd1", "bun", "#8a3f5e", age="old", glasses=True), None),
    ("Sam", Look("#b97c4d", "#2b2019", "buzz", "#44506b", beard=True), None),
    ("Ana", Look("#e2ad80", "#3d2a1c", "curly", "#6a4c93"), None),
    ("Ben", Look("#8d5a36", "#1a1a1e", "short", "#c96f3b"), None),
    ("Ivy", Look("#f6d3b3", "#a8452d", "long", "#e4e1d8"), None),
    ("Max", Look("#d09a66", "#7a4f2a", "side", "#2d2f36", age="kid"), 8),
    ("Uma", Look("#6f4528", "#2b2019", "bun", "#2f7f73"), None),
)
#: How the family's share of the faces is split, most photographed first.
FAMILY_SHARE = (0.13, 0.11, 0.09, 0.075, 0.055, 0.045, 0.035, 0.03, 0.025, 0.02, 0.015, 0.01)
#: Faces in the biggest look of each family member; the rest of their looks tail off from it.
TOP_LOOK = (64, 51, 43, 38, 27, 24, 22, 19, 17, 15, 14, 12)


@dataclass(frozen=True)
class PlannedFace:
    identity: int
    look: int
    vector: np.ndarray
    month_offset: int


@dataclass
class Planted:
    """What was written, and the truth about it."""

    faces: int = 0
    files: int = 0
    #: Face id to the made-up person it is of (0 to 11 the family in `FAMILY` order, 100 and up strangers).
    identity_of: dict[int, int] = field(default_factory=dict)
    #: Face id to `(identity, look)`.
    look_of: dict[int, tuple[int, int]] = field(default_factory=dict)
    file_of: dict[int, int] = field(default_factory=dict)
    looks: dict[int, Look] = field(default_factory=dict)

    def faces_of(self, identity: int) -> list[int]:
        return sorted(face_id for face_id, who in self.identity_of.items() if who == identity)


def _unit(vector: np.ndarray) -> np.ndarray:
    return vector / np.linalg.norm(vector)


def _stranger_look(rng: np.random.Generator) -> Look:
    age = str(rng.choice(["adult", "adult", "adult", "kid", "old"]))
    return Look(
        skin=str(rng.choice(SKINS)),
        hair=str(rng.choice(GREYS if age == "old" else HAIRS)),
        style=str(rng.choice(STYLES)),
        shirt=str(rng.choice(SHIRTS)),
        age=age,
        glasses=bool(rng.random() < 0.25),
        beard=bool(age != "kid" and rng.random() < 0.25),
    )


def plan(faces: int = 20_000, seed: int = 1) -> tuple[list[PlannedFace], dict[int, Look]]:
    """At least `faces` planted faces, the family first, and how each identity is drawn."""
    rng = np.random.default_rng(seed)
    planned: list[PlannedFace] = []
    looks: dict[int, Look] = {}
    centres: dict[int, np.ndarray] = {}
    for identity, (_name, look, relative) in enumerate(FAMILY):
        looks[identity] = look
        centre = _unit(rng.normal(0, 1, SIZE)) if relative is None else _unit(centres[relative] + rng.normal(0, RELATIVE_SPREAD, SIZE))
        centres[identity] = centre
        wanted = max(TOP_LOOK[identity], int(round(faces * FAMILY_SHARE[identity])))
        size = float(TOP_LOOK[identity])
        # Enough looks, tailing off slowly, to use the person's share of the faces.
        decay = max(0.5, 1.0 - TOP_LOOK[identity] / max(wanted, TOP_LOOK[identity] + 1))
        look_index = 0
        placed = 0
        while placed < wanted:
            count = max(1, min(wanted - placed, int(round(size))))
            where = _unit(centre + rng.normal(0, LOOK_SPREAD, SIZE))
            for _ in range(count):
                planned.append(PlannedFace(identity, look_index, _unit(where + rng.normal(0, FACE_SPREAD, SIZE)), int(rng.integers(0, 24))))
            placed += count
            size *= decay
            look_index += 1
    identity = 100
    while len(planned) < faces:
        looks[identity] = _stranger_look(rng)
        centre = _unit(rng.normal(0, 1, SIZE))
        for _ in range(int(rng.choice([1, 1, 1, 2, 2, 3, 5]))):
            planned.append(PlannedFace(identity, 0, _unit(centre + rng.normal(0, FACE_SPREAD, SIZE)), int(rng.integers(0, 24))))
        identity += 1
    return planned, looks


# -- drawing ---------------------------------------------------------------


def _rgb(colour: str) -> tuple[int, int, int]:
    return int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16)


def _mix(colour: str, amount: float) -> tuple[int, int, int]:
    target = 0 if amount < 0 else 255
    return tuple(int(round(value + (target - value) * abs(amount))) for value in _rgb(colour))  # type: ignore[return-value]


def _bust(draw, look: Look, cx: float, cy: float, scale: float, variant: int, *, cap: str | None = None) -> None:
    """One drawn head and shoulders, centred on `(cx, cy)`, `scale` pixels per unit (a head is about 50 units tall)."""

    def box(x0, y0, x1, y1):
        return [cx + x0 * scale, cy + y0 * scale, cx + x1 * scale, cy + y1 * scale]

    def points(pairs):
        return [(cx + x * scale, cy + y * scale) for x, y in pairs]

    kid, old = look.age == "kid", look.age == "old"
    rx, ry = (22, 23) if kid else (20.5, 25.5)
    eye_y, eye_r, eye_x = (2, 2.7, 8.6) if kid else (-1.5, 2.1, 7.8)
    skin, shade = _rgb(look.skin), _mix(look.skin, -0.16)
    hair, dark = _rgb(look.hair), _mix(look.hair, -0.25)
    shirt = _rgb(SHIRTS[(SHIRTS.index(look.shirt) + variant) % len(SHIRTS)] if look.shirt in SHIRTS else look.shirt)
    style = "short" if cap else look.style
    top = ry + 4.5
    if style == "long":
        draw.rounded_rectangle(box(-rx - 5, -top, rx + 5, 36), radius=14 * scale, fill=hair)
    if style == "bob":
        draw.rounded_rectangle(box(-rx - 4, -top, rx + 4, 18), radius=12 * scale, fill=hair)
    if style == "bun":
        draw.ellipse(box(-8.5, -ry - 15, 8.5, -ry + 2), fill=hair)
    if style == "curly":
        for step in range(9):
            angle = math.pi * (1.05 + step * 0.1125)
            x, y = math.cos(angle) * (rx + 3), math.sin(angle) * (ry + 3) - 2
            draw.ellipse(box(x - 8.5, y - 8.5, x + 8.5, y + 8.5), fill=hair)
    draw.pieslice(box(-46, 28, 46, 112), 180, 360, fill=shirt)
    draw.rounded_rectangle(box(-8.5, 14, 8.5, 34), radius=6 * scale, fill=shade)
    draw.ellipse(box(-rx - 4.6, -2.6, -rx + 4.6, 6.6), fill=skin)
    draw.ellipse(box(rx - 4.6, -2.6, rx + 4.6, 6.6), fill=skin)
    draw.ellipse(box(-rx, -ry, rx, ry), fill=skin)
    if look.beard:
        draw.pieslice(box(-rx + 0.5, -ry + 6, rx - 0.5, ry + 3), 8, 172, fill=hair)
        draw.ellipse(box(-12, 2, 12, 16), fill=skin)
    if style in ("short", "long", "bun", "bob", "side"):
        draw.pieslice(box(-rx - 2, -top - 1, rx + 2, 16), 180, 360, fill=hair)
        draw.ellipse(box(-rx + 3, -18 if style != "side" else -20, rx - 3 + (8 if style == "side" else 0), 6), fill=skin)
    elif style == "buzz":
        draw.pieslice(box(-rx - 1, -top + 2, rx + 1, 12), 180, 360, fill=_mix(look.hair, 0.15))
        draw.ellipse(box(-rx + 2, -20, rx - 2, 6), fill=skin)
    elif style == "curly":
        draw.pieslice(box(-rx, -top + 2, rx, 10), 180, 360, fill=hair)
        draw.ellipse(box(-rx + 3, -17, rx - 3, 6), fill=skin)
    elif style == "spiky":
        draw.polygon(points([(-rx - 1, -3), (-rx - 3, -18), (-17, -17), (-16, -top - 4), (-8, -22), (-3, -top - 7), (3, -22), (10, -top - 6), (13, -20), (rx + 1, -top + 1), (rx, -14), (rx + 2, -3), (0, -16)]), fill=hair)
    elif style == "bald" and old:
        draw.ellipse(box(-rx - 3, -14, -rx + 4, 2), fill=hair)
        draw.ellipse(box(rx - 4, -14, rx + 3, 2), fill=hair)
    if cap:
        draw.pieslice(box(-rx - 3, -top - 4, rx + 3, 14), 180, 360, fill=_rgb(cap))
        draw.rounded_rectangle(box(-rx - 2, -11, rx + 16, -5), radius=3 * scale, fill=_mix(cap, -0.25))
    brow = eye_y - 6.2
    width = max(1, int(round((2.2 if old else 1.7) * scale)))
    draw.line(points([(-eye_x - 4, brow + 0.6), (-eye_x, brow - 1.2), (-eye_x + 4, brow + 0.4)]), fill=dark, width=width)
    draw.line(points([(eye_x - 4, brow + 0.4), (eye_x, brow - 1.2), (eye_x + 4, brow + 0.6)]), fill=dark, width=width)
    for side in (-1, 1):
        draw.ellipse(box(side * eye_x - eye_r, eye_y - eye_r, side * eye_x + eye_r, eye_y + eye_r), fill=(42, 36, 34))
    draw.arc(box(-2.6, eye_y + 6.5, 2.6, eye_y + 10.8), 20, 160, fill=_mix(look.skin, -0.3), width=max(1, int(round(1.5 * scale))))
    mouth = eye_y + 14.5
    kind = variant % 4
    if kind == 0:
        draw.chord(box(-7.5, mouth - 6, 7.5, mouth + 7), 0, 180, fill=(122, 46, 46))
        draw.chord(box(-6, mouth - 3, 6, mouth + 2.5), 0, 180, fill=(255, 255, 255))
    elif kind == 3:
        draw.line(points([(-5.5, mouth + 1), (5.5, mouth + 1)]), fill=(138, 64, 56), width=max(1, int(round(1.8 * scale))))
    else:
        draw.arc(box(-7, mouth - 6, 7, mouth + 5), 15, 165, fill=(138, 64, 56), width=max(1, int(round(1.9 * scale))))
    if look.glasses:
        rim = max(1, int(round(1.5 * scale)))
        for side in (-1, 1):
            draw.ellipse(box(side * eye_x - 6.2, eye_y - 6.2, side * eye_x + 6.2, eye_y + 6.2), outline=(34, 37, 43), width=rim)
        draw.line(points([(-eye_x + 6.2, eye_y), (eye_x - 6.2, eye_y)]), fill=(34, 37, 43), width=rim)


def draw_face(look: Look, variant: int = 0, *, edge: int = 160) -> bytes:
    """A drawn face crop as JPEG bytes: the same made-up person for every `variant`, in a different made-up shot."""
    from PIL import Image, ImageDraw

    rng = np.random.default_rng(variant * 7919 + 13)
    work = edge * 2
    back = BACKS[variant % len(BACKS)]
    image = Image.new("RGB", (work, work), _rgb(back))
    draw = ImageDraw.Draw(image)
    spot = float(rng.random())
    draw.ellipse([work * (spot - 0.3), -work * 0.3, work * (spot + 0.5), work * 0.5], fill=_mix(back, 0.13))
    draw.rectangle([0, work * 0.76, work, work], fill=_mix(back, -0.12))
    scale = work / 100 * (1.1 + float(rng.random()) * 0.25)
    cap = "#2f5f8a" if variant % 11 == 7 else None
    _bust(draw, look, work / 2 + float(rng.normal(0, 3)) * work / 100, work * 0.5 + float(rng.normal(0, 2.5)) * work / 100, scale, variant, cap=cap)
    image = image.resize((edge, edge), Image.LANCZOS)
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=88)
    return out.getvalue()


def draw_photo(looks: list[Look], variant: int = 0, *, size: tuple[int, int] = (640, 480)):
    """A drawn photo (a made-up scene with one or two drawn people in it) as a PIL image."""
    from PIL import Image, ImageDraw

    rng = np.random.default_rng(variant * 104729 + 5)
    width, height = size
    image = Image.new("RGB", size, (169, 211, 238))
    draw = ImageDraw.Draw(image)
    kind = variant % 6
    if kind == 0:
        draw.rectangle([0, height * 0.43, width, height * 0.65], fill=(63, 134, 181))
        draw.rectangle([0, height * 0.62, width, height], fill=(227, 207, 156))
        draw.ellipse([width * 0.7, height * 0.08, width * 0.84, height * 0.27], fill=(255, 229, 154))
    elif kind == 1:
        draw.rectangle([0, height * 0.58, width, height], fill=(109, 163, 90))
        for x in (0.14, 0.86):
            draw.rectangle([width * (x - 0.02), height * 0.5, width * (x + 0.02), height * 0.72], fill=(107, 74, 47))
            draw.ellipse([width * (x - 0.14), height * 0.2, width * (x + 0.14), height * 0.58], fill=(63, 122, 68))
    elif kind == 2:
        image.paste((197, 214, 230), [0, 0, width, height])
        draw.polygon([(0, height * 0.6), (width * 0.25, height * 0.25), (width * 0.44, height * 0.52), (width * 0.65, height * 0.18), (width, height * 0.6)], fill=(143, 163, 184))
        draw.rectangle([0, height * 0.7, width, height], fill=(241, 245, 249))
    elif kind == 3:
        image.paste((90, 74, 102), [0, 0, width, height])
        draw.rectangle([0, height * 0.73, width, height], fill=(122, 90, 68))
        for x, colour in ((0.16, (224, 96, 90)), (0.29, (240, 192, 74)), (0.84, (90, 160, 224))):
            draw.ellipse([width * (x - 0.07), height * 0.1, width * (x + 0.07), height * 0.3], fill=colour)
            draw.line([width * x, height * 0.3, width * x, height * 0.6], fill=(216, 208, 200), width=2)
    elif kind == 4:
        image.paste((31, 42, 68), [0, 0, width, height])
        draw.rectangle([0, height * 0.72, width, height], fill=(42, 47, 58))
        for step in range(8):
            x = width * (0.06 + step * 0.125)
            draw.ellipse([x - 6, height * (0.14 + (step % 2) * 0.05) - 6, x + 6, height * (0.14 + (step % 2) * 0.05) + 6], fill=(255, 217, 138))
    else:
        image.paste((185, 165, 140), [0, 0, width, height])
        draw.rectangle([0, height * 0.7, width, height], fill=(124, 96, 70))
        draw.rectangle([width * 0.62, height * 0.12, width * 0.9, height * 0.45], fill=(207, 230, 245), outline=(243, 239, 230), width=8)
    count = len(looks)
    for index, look in enumerate(looks):
        scale = height / 120 * (0.95 + float(rng.random()) * 0.2 if count == 1 else 0.8)
        x = width * (0.35 + float(rng.random()) * 0.3) if count == 1 else width * (0.3 + index * 0.4)
        _bust(draw, look, x, height - 46 * scale, scale, variant + index)
    return image


# -- writing it into a catalog ----------------------------------------------


def build_library(
    catalog: Catalog,
    root: Path,
    *,
    faces: int = 20_000,
    seed: int = 1,
    thumbnails_root: Path | None = None,
    crops: bool = False,
    photos_for: tuple[int, ...] = (),
    account: str = "personal",
    start: datetime | None = None,
) -> Planted:
    """Write a planted library into `catalog`: one file per face, each with a date, a face row and (asked for) drawn pictures.

    `crops` draws a 160 pixel face per face row into the crop cache under
    `thumbnails_root`. `photos_for` draws a grid and a preview thumbnail
    for every photo of those identities, so a named person's page has
    photos to show. With neither, nothing but the catalog is written.
    """
    planned, looks = plan(faces, seed)
    order = np.random.default_rng(seed + 1).permutation(len(planned))
    base = start or datetime(2026, 9, 1, 12, 0, 0)
    crop_cache = FaceCropCache(thumbnails_root) if crops and thumbnails_root is not None else None
    thumbs = ThumbnailCache(thumbnails_root) if photos_for and thumbnails_root is not None else None
    result = Planted(looks=looks)
    # A scratch catalog a test throws away: no need to wait for the disk after every one of forty thousand rows.
    catalog.conn.execute("PRAGMA synchronous = OFF")
    for position, index in enumerate(order.tolist()):
        spec = planned[index]
        number = position + 1
        sha = f"{number:064x}"
        month = base - timedelta(days=30 * spec.month_offset)
        folder = root / f"{month.year:04d}" / f"{month.month:02d}"
        catalog.record(sha256=sha, path=str(folder / f"IMG_{number:05d}.JPG"), account=account, asset_id=f"a{number}", byte_size=10, role="original")
        file_id = catalog.copies_for_source(account, f"a{number}")[0].id
        key = FaceCropCache.key(file_id, sha, 0)
        rows = catalog.record_file_faces(
            file_id, sha256=sha, provider="synthetic", model="planted", version="1",
            faces=[NewFace((0.3, 0.2, 0.3, 0.4), (), 0.95, pack_embedding(spec.vector.tolist()), key)],
        )
        face_id = rows[0].id
        result.identity_of[face_id] = spec.identity
        result.look_of[face_id] = (spec.identity, spec.look)
        result.file_of[face_id] = file_id
        chosen = (month.replace(day=1 + position % 27, hour=9 + position % 10)).isoformat()
        catalog.record_dates([DateRow(file_id=file_id, sha256=sha, confidence="high", chosen=chosen, source="exif", candidates_json="[]")])
        if crop_cache is not None:
            crop_cache.write(key, draw_face(looks[spec.identity], variant=number))
        if thumbs is not None and spec.identity in photos_for:
            picture = draw_photo([looks[spec.identity]], variant=number)
            for size, edge in ((SIZE_GRID, 320), (SIZE_PREVIEW, 640)):
                path = thumbs.path_for(file_id, sha, size)
                path.parent.mkdir(parents=True, exist_ok=True)
                shown = picture.copy()
                shown.thumbnail((edge, edge))
                shown.save(path, format="JPEG", quality=85)
    result.faces = len(planned)
    result.files = len(planned)
    return result
