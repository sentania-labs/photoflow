"""Natural-language search over the catalog: the offline parser, the filters and the ranking. No Qt.

Roadmap slice 19, steering spec section 7.1 ("a child's name swimming in
2015", "Family pictures at Christmas"). The owner types words into the
Browser's search box or `photoflow search "words"`, and this module turns
them into something the catalog can answer, in two layers:

* **The baseline, with AI off.** `parse_query` reads the words against what
  the catalog already knows and no more: years (`2015`), months
  (`December 2019`, `dec`), seasons and relative periods (`last summer`,
  `winter 2024`, `last year`), a few holidays as months (`Christmas` is
  December), kinds (`screenshot`, `document`, `video`, `live photo`),
  source names, state and confidence words (`duplicates`, `needs review`,
  `low confidence`), album names and book years, and approved people's
  names when the face slice's tables exist. Each becomes a `Term` with a
  chip label; what is left, minus a few noise words (`photos`, `of`,
  `at`), are plain words. A plain word matches a file whose searchable
  words (its name, its album names, the people in it, its kind, its
  source, and its caption when AI is on) contain it. Every term is a hard
  filter, so the result is a Browser filter like any other, and the chips
  show exactly how the words were read. Removing a chip removes those
  words from the query (`ParsedQuery.without`).
* **The semantic layer, behind the slice 17 gate.** When `[ai] enabled`
  is true, a profile with `embeddings` is chosen for the `embed` task and
  the query has plain words, the words are embedded once
  (`photoflow.semantic.embed_query`, through `authorize(profile, "embed",
  "metadata")`: the owner's typed words are metadata and leave the machine
  only under that authorization) and every file whose current embedding
  was made by the same model is ranked by cosine similarity. The
  structured terms stay hard filters; the plain words become the ranking.
  A hit carries its reason: the caption line that matched and the score.
  Files with no vector yet are appended when their catalog words match
  the plain words, so a half-built index still finds what the baseline
  would. When the gate refuses, the provider fails or there is no index,
  the search falls back to the baseline and says why in `SearchResult.note`;
  nothing is retried on its own.

`run_search` is what `photoflow.browser.build_browser` and
`photoflow.batch.file_ids_for_filter` call when a filter carries a
`query`; it reads the catalog (albums, people, captions, embeddings) and
nothing on disk. The cosine ranking uses numpy when it imports and falls
back to the standard library otherwise, so a build without numpy still
searches, slowly.
"""

from __future__ import annotations

import math
import re
import struct
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING

from photoflow.catalog import AlbumRow, Catalog
from photoflow.classify import KIND_DOCUMENT, KIND_LABELS, KIND_SCREENSHOT

if TYPE_CHECKING:  # pragma: no cover - typing only; `browser` imports this module lazily
    from photoflow.browser import BrowserFilter, BrowserItem

try:  # pragma: no cover - which branch runs depends on the environment
    import numpy as _np
except Exception:  # noqa: BLE001 - any import failure means "no numpy"
    _np = None

__all__ = [
    "MIN_SIMILARITY",
    "TOP_K",
    "TERM_ALBUM",
    "TERM_CONFIDENCE",
    "TERM_DATE",
    "TERM_KIND",
    "TERM_MEDIA",
    "TERM_PERSON",
    "TERM_SOURCE",
    "TERM_STATE",
    "TERM_WORD",
    "ParsedQuery",
    "SearchResult",
    "Term",
    "cosine_rank",
    "format_results",
    "pack_vector",
    "parse_query",
    "run_search",
    "searchable_text",
    "tokenize",
    "unpack_vector",
]

#: A semantic hit below this cosine similarity is not shown; the words and
#: the caption have nothing in common worth a cell.
MIN_SIMILARITY = 0.2
#: How many semantic hits a search shows at most, best first.
TOP_K = 200

TERM_DATE = "date"
TERM_KIND = "kind"
TERM_MEDIA = "media"
TERM_STATE = "state"
TERM_CONFIDENCE = "confidence"
TERM_SOURCE = "source"
TERM_ALBUM = "album"
TERM_PERSON = "person"
TERM_WORD = "word"

MONTH_WORDS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4, "apr": 4, "may": 5,
    "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}
MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December",
)
#: A season's months. Winter starts in December of the year before the one it is named for.
SEASONS = {"spring": (3, 4, 5), "summer": (6, 7, 8), "fall": (9, 10, 11), "autumn": (9, 10, 11), "winter": (12, 1, 2)}
#: Holidays the owner is likely to type, as months (years come from the query).
HOLIDAYS = {
    "christmas": (12,), "xmas": (12,), "halloween": (10,), "thanksgiving": (11,), "easter": (3, 4),
    "valentines": (2,), "valentine": (2,),
}
KIND_WORDS = {
    "screenshot": KIND_SCREENSHOT, "screenshots": KIND_SCREENSHOT, "screen": KIND_SCREENSHOT,
    "document": KIND_DOCUMENT, "documents": KIND_DOCUMENT, "scan": KIND_DOCUMENT, "scans": KIND_DOCUMENT, "scanned": KIND_DOCUMENT,
    "receipt": KIND_DOCUMENT, "receipts": KIND_DOCUMENT,
}
VIDEO_WORDS = frozenset({"video", "videos", "movie", "movies", "clip", "clips", "footage"})
STATE_WORDS = {
    "duplicate": "duplicate", "duplicates": "duplicate", "dupes": "duplicate",
    "held": "needs_review", "review": "needs_review", "unsorted": "needs_review",
    "placed": "placed", "library": "placed",
    "staging": "staging", "staged": "staging",
    "damaged": "damaged", "missing": "damaged", "modified": "damaged",
    "variant": "variant", "variants": "variant",
    "corrected": "corrected",
}
CONFIDENCE_WORDS = frozenset({"high", "medium", "low"})
CONFLICT_WORDS = frozenset({"conflict", "conflicting", "conflicts"})
#: Words that say nothing about which file: dropped before anything is matched.
NOISE_WORDS = frozenset(
    {
        "a", "an", "the", "of", "at", "in", "on", "from", "with", "and", "or", "our", "my", "me", "us", "we", "i",
        "during", "for", "to", "show", "find", "all", "any", "some", "that", "those", "these", "this", "taken",
        "photo", "photos", "picture", "pictures", "pic", "pics", "image", "images", "shot", "shots", "snap", "snaps",
        "file", "files", "please", "where", "when", "is", "are", "was", "were", "it", "its", "by", "about",
    }
)

_TOKEN_RE = re.compile(r"\"[^\"]+\"|'[^']+'|[^\s,;]+")
_YEAR_RE = re.compile(r"^(19\d\d|20\d\d)$")
_BOOK_YEAR_RE = re.compile(r"^(19\d\d|20\d\d)[-/](\d\d|19\d\d|20\d\d)$")
_YEAR_MONTH_RE = re.compile(r"^(19\d\d|20\d\d)-(0[1-9]|1[0-2])$")
_CLEAN_RE = re.compile(r"^[^\w\"']+|[^\w\"']+$")


@dataclass(frozen=True)
class Term:
    """One thing the parser read: its kind, its chip label, the word positions it consumed and its value.

    `value` by kind: `date` is a frozenset of `(year or None, month or
    None)` pairs (a year alone is `(year, None)`); `kind` a `classify`
    kind; `media` `video` or `live`; `state` a Browser state; `confidence`
    a confidence word; `source` a source name; `album` an album id;
    `person` a person's name as the catalog spells it; `word` the plain
    word, lower case.
    """

    kind: str
    label: str
    positions: tuple[int, ...]
    value: object

    @property
    def months(self) -> frozenset[tuple[str | None, str | None]]:
        return self.value if self.kind == TERM_DATE and isinstance(self.value, frozenset) else frozenset()


@dataclass(frozen=True)
class ParsedQuery:
    """What the words came to: the tokens as typed and the terms read from them."""

    text: str
    tokens: tuple[str, ...]
    terms: tuple[Term, ...]

    @property
    def active(self) -> bool:
        return bool(self.terms)

    def of(self, kind: str) -> tuple[Term, ...]:
        return tuple(term for term in self.terms if term.kind == kind)

    @property
    def words(self) -> tuple[str, ...]:
        return tuple(str(term.value) for term in self.of(TERM_WORD))

    @property
    def words_text(self) -> str:
        """The plain words as one line: what the semantic layer embeds."""
        return " ".join(self.words)

    @property
    def structured(self) -> bool:
        return any(term.kind != TERM_WORD for term in self.terms)

    def chips(self) -> tuple[tuple[str, str], ...]:
        """`(key, label)` per term, the key `q:<index>` so a chip can be removed by `without`."""
        return tuple((f"q:{index}", term.label) for index, term in enumerate(self.terms))

    def without(self, index: int) -> str:
        """The query text with one term's words taken out; the other words keep their order."""
        if not (0 <= index < len(self.terms)):
            return self.text
        gone = set(self.terms[index].positions)
        return " ".join(token for position, token in enumerate(self.tokens) if position not in gone)

    # -- what the terms ask of a file -----------------------------------------

    def date_pairs(self) -> frozenset[tuple[str | None, str | None]]:
        """The `(year, month)` pairs the date terms allow, months and years combined; empty means any date."""
        pairs: set[tuple[str | None, str | None]] = set()
        for term in self.of(TERM_DATE):
            pairs |= set(term.months)
        years = {year for year, month in pairs if year is not None and month is None}
        months_only = {month for year, month in pairs if year is None and month is not None}
        explicit = {(year, month) for year, month in pairs if year is not None and month is not None}
        if years and months_only:
            # "December 2019 and 2020": every named month in every named year.
            return frozenset(explicit | {(year, month) for year in years for month in months_only})
        if explicit and years and not months_only:
            return frozenset(explicit | {(year, None) for year in years})
        return frozenset(pairs)

    def date_matches(self, year: str | None, month: str | None) -> bool:
        pairs = self.date_pairs()
        if not pairs:
            return True
        if year is None or month is None:
            return False
        for wanted_year, wanted_month in pairs:
            if (wanted_year is None or wanted_year == year) and (wanted_month is None or wanted_month == month):
                return True
        return False


@dataclass(frozen=True)
class SearchResult:
    """What one search came to: the items kept, in order, the parse, and whether the order is a ranking."""

    items: tuple
    parsed: ParsedQuery
    ranked: bool = False
    #: Why the semantic layer did or did not take part, in one line for the summary.
    note: str = ""
    #: `file_id` to the reason it is in the result (the caption line and the score for a semantic hit).
    reasons: Mapping[int, str] = field(default_factory=dict)


# ----------------------------------------------------------------------
# Tokens
# ----------------------------------------------------------------------


def tokenize(text: str) -> tuple[str, ...]:
    """The words as typed, split on whitespace and commas, quotes kept around a phrase, outer punctuation dropped."""
    out: list[str] = []
    for raw in _TOKEN_RE.findall(text or ""):
        token = raw.strip()
        if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
            if token[1:-1].strip():
                out.append(token)
            continue
        token = _CLEAN_RE.sub("", token)
        if token:
            out.append(token)
    return tuple(out)


def _norm(token: str) -> str:
    """A token as the parser compares it: lower case, a quoted phrase unquoted, a possessive dropped."""
    word = token.strip()
    if len(word) >= 2 and word[0] == word[-1] and word[0] in "\"'":
        word = word[1:-1].strip()
    word = word.lower().replace("’", "'")
    if word.endswith("'s"):
        word = word[:-2]
    return word


def _name_tokens(name: str) -> tuple[str, ...]:
    return tuple(_norm(token) for token in tokenize(name))


# ----------------------------------------------------------------------
# The parser
# ----------------------------------------------------------------------


def parse_query(
    text: str,
    *,
    albums: Iterable[AlbumRow] = (),
    sources: Iterable[str] = (),
    people: Iterable[str] = (),
    now: datetime | None = None,
) -> ParsedQuery:
    """Read the words against the catalog's names, the calendar and the Browser's vocabulary.

    `albums` are the catalog's albums (book years and the owner's; a
    multi-word name is matched whole, the owner's before a book year's),
    `sources` the configured source names, `people` the approved names.
    `now` fixes "last summer" and "last year"; the default is today.
    """
    tokens = tokenize(text)
    words = [_norm(token) for token in tokens]
    quoted = [len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'" for token in tokens]
    moment = now if now is not None else datetime.now()
    used: set[int] = set()
    terms: list[Term] = []

    def take(term: Term) -> None:
        used.update(term.positions)
        terms.append(term)

    def free(position: int) -> bool:
        return position not in used and not quoted[position]

    # Names first, longest first, so "Beach day 2024" is the album before the year.
    named: list[tuple[tuple[str, ...], str, object, str]] = []
    for album in albums:
        label = f"Album {album.label}"
        named.append((_name_tokens(album.name), TERM_ALBUM, album.id, label))
        if album.book_year:
            named.append((_name_tokens(album.label), TERM_ALBUM, album.id, label))
    for name in people:
        named.append((_name_tokens(name), TERM_PERSON, name, f"Person {name}"))
    for source in sources:
        named.append((_name_tokens(source), TERM_SOURCE, source, f"Source {source}"))
    # A one-word album that is itself a calendar word (a book year called
    # "2024", an album called "December") stays a date term: the date filter
    # answers the same question and the chip says what was read. A person's
    # approved name is the owner's own word and wins, June included.
    named = [
        entry for entry in named
        if entry[0] and not (entry[1] == TERM_ALBUM and len(entry[0]) == 1 and _calendar_word(entry[0][0]))
    ]
    named.sort(key=lambda entry: (-len(entry[0]), entry[1] != TERM_PERSON, entry[1] != TERM_ALBUM))
    for name_tokens, kind, value, label in named:
        width = len(name_tokens)
        for start in range(0, len(words) - width + 1):
            span = range(start, start + width)
            if any(position in used for position in span):
                continue
            if tuple(words[position] for position in span) != name_tokens:
                continue
            if kind == TERM_ALBUM and any(term.kind == TERM_ALBUM and term.value == value for term in terms):
                continue
            take(Term(kind, label, tuple(span), value))

    # Phrases of the calendar and the vocabulary, two words wide.
    for start in range(len(words) - 1):
        if not (free(start) and free(start + 1)):
            continue
        a, b = words[start], words[start + 1]
        pair = (start, start + 1)
        if a == "last" and b in SEASONS:
            take(Term(TERM_DATE, f"Last {b}", pair, _season_pairs(b, _last_season_year(b, moment))))
        elif a == "this" and b in SEASONS:
            take(Term(TERM_DATE, f"This {b}", pair, _season_pairs(b, _this_season_year(b, moment))))
        elif b in SEASONS and _YEAR_RE.match(a):
            take(Term(TERM_DATE, f"{b.capitalize()} {a}", pair, _season_pairs(b, int(a))))
        elif a in SEASONS and _YEAR_RE.match(b):
            take(Term(TERM_DATE, f"{a.capitalize()} {b}", pair, _season_pairs(a, int(b))))
        elif a == "last" and b == "year":
            take(Term(TERM_DATE, f"Year {moment.year - 1}", pair, frozenset({(f"{moment.year - 1:04d}", None)})))
        elif a == "this" and b == "year":
            take(Term(TERM_DATE, f"Year {moment.year}", pair, frozenset({(f"{moment.year:04d}", None)})))
        elif a == "last" and b == "month":
            year, month = (moment.year, moment.month - 1) if moment.month > 1 else (moment.year - 1, 12)
            take(Term(TERM_DATE, f"{MONTH_NAMES[month - 1]} {year}", pair, frozenset({(f"{year:04d}", f"{month:02d}")})))
        elif a == "this" and b == "month":
            take(Term(TERM_DATE, f"{MONTH_NAMES[moment.month - 1]} {moment.year}", pair, frozenset({(f"{moment.year:04d}", f"{moment.month:02d}")})))
        elif a == "new" and b in ("year", "years"):
            take(Term(TERM_DATE, "New Year (January)", pair, frozenset({(None, "01")})))
        elif a in MONTH_WORDS and _YEAR_RE.match(b):
            take(Term(TERM_DATE, f"{MONTH_NAMES[MONTH_WORDS[a] - 1]} {b}", pair, frozenset({(b, f"{MONTH_WORDS[a]:02d}")})))
        elif b in MONTH_WORDS and _YEAR_RE.match(a):
            take(Term(TERM_DATE, f"{MONTH_NAMES[MONTH_WORDS[b] - 1]} {a}", pair, frozenset({(a, f"{MONTH_WORDS[b]:02d}")})))
        elif a == "live" and b in ("photo", "photos"):
            take(Term(TERM_MEDIA, "Live Photo", pair, "live"))
        elif a == "needs" and b == "review":
            take(Term(TERM_STATE, "Needs Review", pair, "needs_review"))
        elif a == "set" and b == "aside":
            take(Term(TERM_STATE, "Set aside", pair, "set_aside"))
        elif a in CONFIDENCE_WORDS and b == "confidence":
            take(Term(TERM_CONFIDENCE, f"Date {a}", pair, a))
        elif a == "confidence" and b in CONFIDENCE_WORDS:
            take(Term(TERM_CONFIDENCE, f"Date {b}", pair, b))

    # Single words.
    for position, word in enumerate(words):
        if position in used:
            continue
        if quoted[position]:
            take(Term(TERM_WORD, f"Words {word!r}", (position,), word))
            continue
        if _YEAR_RE.match(word):
            take(Term(TERM_DATE, f"Year {word}", (position,), frozenset({(word, None)})))
        elif _YEAR_MONTH_RE.match(word):
            year, month = word.split("-")
            take(Term(TERM_DATE, f"{MONTH_NAMES[int(month) - 1]} {year}", (position,), frozenset({(year, month)})))
        elif _BOOK_YEAR_RE.match(word):
            first, second = _BOOK_YEAR_RE.match(word).groups()  # type: ignore[union-attr]
            second_year = second if len(second) == 4 else first[:2] + second
            take(Term(TERM_DATE, f"Years {first} and {second_year}", (position,), frozenset({(first, None), (second_year, None)})))
        elif word in MONTH_WORDS:
            take(Term(TERM_DATE, MONTH_NAMES[MONTH_WORDS[word] - 1], (position,), frozenset({(None, f"{MONTH_WORDS[word]:02d}")})))
        elif word in SEASONS:
            take(Term(TERM_DATE, word.capitalize(), (position,), frozenset({(None, f"{m:02d}") for m in SEASONS[word]})))
        elif word in HOLIDAYS:
            months = HOLIDAYS[word]
            label = f"{word.capitalize()} ({', '.join(MONTH_NAMES[m - 1] for m in months)})"
            take(Term(TERM_DATE, label, (position,), frozenset({(None, f"{m:02d}") for m in months})))
        elif word in KIND_WORDS:
            take(Term(TERM_KIND, KIND_LABELS.get(KIND_WORDS[word], KIND_WORDS[word]), (position,), KIND_WORDS[word]))
        elif word in VIDEO_WORDS:
            take(Term(TERM_MEDIA, "Video", (position,), "video"))
        elif word in STATE_WORDS:
            from photoflow.browser import STATE_LABELS

            state = STATE_WORDS[word]
            take(Term(TERM_STATE, STATE_LABELS.get(state, state), (position,), state))
        elif word in CONFLICT_WORDS:
            take(Term(TERM_CONFIDENCE, "Date conflict", (position,), "conflict"))
        elif word in NOISE_WORDS or not word:
            used.add(position)
        else:
            take(Term(TERM_WORD, f"Words {word!r}", (position,), word))

    terms.sort(key=lambda term: term.positions[0])
    return ParsedQuery(text=text, tokens=tokens, terms=tuple(terms))


def _calendar_word(word: str) -> bool:
    """A bare year, a year-month, a month, a season or a holiday: a name made of one such word stays a date term.

    A book year's own name (`2024-2025`) is not one: it names the album,
    which is the span the owner means.
    """
    return bool(_YEAR_RE.match(word) or _YEAR_MONTH_RE.match(word)) or word in MONTH_WORDS or word in SEASONS or word in HOLIDAYS


def _season_pairs(season: str, year: int) -> frozenset[tuple[str | None, str | None]]:
    months = SEASONS[season]
    pairs: set[tuple[str | None, str | None]] = set()
    for month in months:
        # Winter is named for the year it ends in; its December belongs to the year before.
        pair_year = year - 1 if season == "winter" and month == 12 else year
        pairs.add((f"{pair_year:04d}", f"{month:02d}"))
    return frozenset(pairs)


def _season_end(season: str, year: int) -> tuple[int, int]:
    months = SEASONS[season]
    return (year, months[-1])


def _last_season_year(season: str, moment: datetime) -> int:
    """The year of the most recent `season` that has ended."""
    year = moment.year
    end_year, end_month = _season_end(season, year)
    if (end_year, end_month) >= (moment.year, moment.month):
        year -= 1
    return year


def _this_season_year(season: str, moment: datetime) -> int:
    """The year of the `season` under way or next to come."""
    year = moment.year
    end_year, end_month = _season_end(season, year)
    if (end_year, end_month) < (moment.year, moment.month):
        year += 1
    return year


# ----------------------------------------------------------------------
# Matching
# ----------------------------------------------------------------------


def searchable_text(item: BrowserItem, people: Sequence[str] = (), caption: str | None = None) -> str:
    """Every catalog word a plain word may match, lower case: the name, the albums (events among them), the tags, the people, the kind, the source, the caption."""
    parts = [item.name, item.account, *item.album_names, *item.tags, *people]
    if item.kind:
        parts.append(item.kind)
        parts.append(KIND_LABELS.get(item.kind, ""))
    if caption:
        parts.append(caption)
    return " ".join(part for part in parts if part).lower()


def _structured_matches(parsed: ParsedQuery, item: BrowserItem, people: Sequence[str]) -> bool:
    from photoflow.browser import BrowserFilter

    if not parsed.date_matches(item.year, item.month):
        return False
    for term in parsed.of(TERM_KIND):
        if item.kind != term.value:
            return False
    for term in parsed.of(TERM_MEDIA):
        if item.media != term.value:
            return False
    for term in parsed.of(TERM_SOURCE):
        if item.account != term.value:
            return False
    for term in parsed.of(TERM_CONFIDENCE):
        if item.confidence != term.value:
            return False
    for term in parsed.of(TERM_STATE):
        if not BrowserFilter(state=str(term.value)).matches(item):
            return False
    for term in parsed.of(TERM_ALBUM):
        if term.value not in item.album_ids:
            return False
    lowered = [name.lower() for name in people]
    for term in parsed.of(TERM_PERSON):
        if str(term.value).lower() not in lowered:
            return False
    return True


def _words_match(parsed: ParsedQuery, item: BrowserItem, people: Sequence[str], caption: str | None) -> bool:
    words = parsed.words
    if not words:
        return True
    haystack = searchable_text(item, people, caption)
    return all(word in haystack for word in words)


def _words_reason(parsed: ParsedQuery, item: BrowserItem, people: Sequence[str], caption: str | None) -> str:
    """Where the plain words were found, for the result's reason column."""
    where: list[str] = []
    for word in parsed.words:
        if word in item.name.lower():
            where.append(f"name has {word!r}")
        elif any(word in name.lower() for name in item.album_names):
            where.append(f"album has {word!r}")
        elif any(word in tag.lower() for tag in item.tags):
            where.append(f"PhotoFlow noticed {word!r}")
        elif any(word in name.lower() for name in people):
            where.append(f"person {word!r}")
        elif caption and word in caption.lower():
            where.append(f"caption has {word!r}")
        else:
            where.append(f"has {word!r}")
    return ", ".join(where)


# ----------------------------------------------------------------------
# Vectors
# ----------------------------------------------------------------------


def pack_vector(values: Sequence[float]) -> bytes:
    """A vector as little-endian float32 bytes, the catalog's `ai_embeddings.vector`."""
    return struct.pack(f"<{len(values)}f", *(float(v) for v in values))


def unpack_vector(data: bytes) -> tuple[float, ...]:
    count = len(data) // 4
    return struct.unpack(f"<{count}f", data[: count * 4])


def cosine_rank(query: Sequence[float], rows: Sequence[tuple[int, bytes]]) -> list[tuple[int, float]]:
    """`(file_id, similarity)` for every row whose vector has the query's length, best first.

    numpy when it is there (one matrix product over the whole index), the
    standard library otherwise (the same arithmetic, a loop). A row of
    another length (another model's vector) is left out: the numbers would
    not be comparable.
    """
    dims = len(query)
    if dims == 0:
        return []
    usable = [(file_id, data) for file_id, data in rows if len(data) == dims * 4]
    if not usable:
        return []
    if _np is not None:
        q = _np.asarray(query, dtype=_np.float32)
        norm_q = float(_np.linalg.norm(q))
        if norm_q == 0.0:
            return []
        matrix = _np.frombuffer(b"".join(data for _file_id, data in usable), dtype="<f4").reshape(len(usable), dims)
        norms = _np.linalg.norm(matrix, axis=1)
        norms[norms == 0.0] = 1.0
        scores = (matrix @ q) / (norms * norm_q)
        order = _np.argsort(-scores, kind="stable")
        return [(usable[int(i)][0], float(scores[int(i)])) for i in order]
    norm_q = math.sqrt(sum(v * v for v in query))
    if norm_q == 0.0:
        return []
    out: list[tuple[int, float]] = []
    for file_id, data in usable:
        vector = unpack_vector(data)
        norm_v = math.sqrt(sum(v * v for v in vector))
        if norm_v == 0.0:
            out.append((file_id, 0.0))
            continue
        out.append((file_id, sum(a * b for a, b in zip(query, vector, strict=True)) / (norm_v * norm_q)))
    out.sort(key=lambda pair: -pair[1])
    return out


# ----------------------------------------------------------------------
# The search
# ----------------------------------------------------------------------


def run_search(
    config,
    catalog: Catalog,
    items: Sequence[BrowserItem],
    browser_filter: BrowserFilter,
    *,
    sink=None,
    credentials=None,
    now: datetime | None = None,
    embed_query=None,
) -> SearchResult:
    """Apply a filter that carries a `query` to the Browser's items. See the module docstring.

    `items` are `browser.items_from_rows` over the whole catalog, in the
    Browser's order; the other fields of `browser_filter` are applied as
    well, so one call answers the whole filter. `sink` is where the gate's
    `ai.authorize` line goes when the semantic layer is tried; without one
    the layer is not tried and the note says so. `embed_query` is
    injectable for the tests; the default is `photoflow.semantic.embed_query`.
    """
    from photoflow.browser import resolve_album_filter

    albums = tuple(catalog.albums())
    people_by_file = catalog.file_people_names()
    people_names = catalog.approved_people_names()
    sources = list(getattr(config, "source_names", lambda: [])())
    parsed = parse_query(browser_filter.query, albums=albums, sources=sources, people=people_names, now=now)
    plain = resolve_album_filter(replace(browser_filter, query=""), albums)
    ai = getattr(config, "ai", None)
    ai_on = ai is not None and bool(getattr(ai, "enabled", False))
    # Captions are the semantic layer: with AI off they are neither matched
    # nor shown as reasons, and the baseline answers from catalog metadata.
    captions = catalog.current_captions() if parsed.words and ai_on else {}

    candidates = [
        item
        for item in items
        if plain.matches(item) and _structured_matches(parsed, item, people_by_file.get(item.file_id, ()))
    ]
    if not parsed.words:
        return SearchResult(tuple(candidates), parsed, note="")

    note = ""
    vector = None
    model = None
    if not ai_on:
        note = "AI off, catalog words only"
    elif sink is None:
        note = "catalog words only (the semantic layer needs the audit log, which this read has no sink for)"
    else:
        from photoflow.semantic import embed_query as _embed_query

        embed = embed_query or _embed_query
        answer = embed(parsed.words_text, config=config, catalog=catalog, sink=sink, credentials=credentials)
        vector, model, note = answer.vector, answer.model, answer.note

    if vector is None:
        kept = [item for item in candidates if _words_match(parsed, item, people_by_file.get(item.file_id, ()), captions.get(item.file_id))]
        reasons = {
            item.file_id: _words_reason(parsed, item, people_by_file.get(item.file_id, ()), captions.get(item.file_id))
            for item in kept
        }
        return SearchResult(tuple(kept), parsed, note=note, reasons=reasons)

    rows = catalog.current_embeddings(model)
    by_id = {item.file_id: item for item in candidates}
    scored = cosine_rank(vector, [(row.file_id, row.vector) for row in rows if row.file_id in by_id])
    ranked: list[BrowserItem] = []
    reasons: dict[int, str] = {}
    with_vector = {file_id for file_id, _score in scored}
    for file_id, score in scored:
        if score < MIN_SIMILARITY or len(ranked) >= TOP_K:
            break
        item = by_id[file_id]
        caption = captions.get(file_id)
        reasons[file_id] = f"caption: {caption} ({score:.2f})" if caption else f"catalog words ({score:.2f})"
        ranked.append(item)
    # What the ranking left out still answers to the words themselves: a
    # file not indexed yet, or one whose vector scored too low or fell past
    # the cap, is kept when its catalog words contain the words, so a name
    # typed exactly is never lost to the index.
    for item in candidates:
        if item.file_id in reasons:
            continue
        people = people_by_file.get(item.file_id, ())
        if _words_match(parsed, item, people, captions.get(item.file_id)):
            prefix = "not indexed yet; " if item.file_id not in with_vector else ""
            reasons[item.file_id] = prefix + _words_reason(parsed, item, people, captions.get(item.file_id))
            ranked.append(item)
    semantic_note = f"ranked by {model} over {len(rows)} indexed file(s)"
    return SearchResult(tuple(ranked), parsed, ranked=True, note=f"{semantic_note}; {note}" if note else semantic_note, reasons=reasons)


def format_results(result: SearchResult, *, limit: int | None = None) -> list[str]:
    """The console's lines for `photoflow search`: the parse as chips, then one line per file with its id and reason."""
    lines: list[str] = []
    chips = ", ".join(label for _key, label in result.parsed.chips()) or "nothing"
    lines.append(f"search: read as {chips}")
    if result.note:
        lines.append(f"search: {result.note}")
    shown = list(result.items)
    if limit is not None:
        shown = shown[:limit]
    order = "best match first" if result.ranked else "the Browser's order, newest first"
    lines.append(f"search: {len(result.items)} file(s) match; {order}" + (f", showing {len(shown)}" if len(shown) < len(result.items) else ""))
    for rank, item in enumerate(shown, start=1):
        reason = result.reasons.get(item.file_id, "")
        when = f"{item.year}-{item.month}" if item.year and item.month else "no date"
        line = f"{rank:>4}. id {item.file_id} {when} {item.account}: {item.path}"
        if reason:
            line += f"  [{reason}]"
        lines.append(line)
    return lines

