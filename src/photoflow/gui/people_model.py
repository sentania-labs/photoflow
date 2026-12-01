"The People page's view model: requests to the worker and the words on the buttons. No Qt."

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from photoflow.faces import (
    PERSON_FACES,
    REMOVED_KEPT_DAYS,
    WHO_PAGE,
    DismissedEntry,
    FacesError,
    FaceUnit,
    NamedPerson,
    PeopleQuery,
    PeopleView,
    RemovedEntry,
)
from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind

__all__ = [
    "ACTIONS",
    "PeopleModel",
    "PeopleRequest",
    "count_words",
    "dismiss_words",
    "erase_words",
    "just_like_it",
    "month_words",
    "name_button_words",
    "remove_words",
    "when_words",
    "yes_words",
]

#: Every action a request may carry. `scan` and `refresh` run the pass;
#: `download-models` fetches the models; the rest are `photoflow people`.
ACTIONS = (
    "name", "yes", "no", "take-out", "dismiss", "bring-back", "rename", "unname", "remove", "restore", "erase", "undo",
    "download-models", "scan", "refresh",
)

_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")


def count_words(count: int, one: str = "face", many: str | None = None) -> str:
    """`1 face`, `64 faces`, `1,912 faces`."""
    return f"{count:,} {one if count == 1 else (many or one + 's')}"


def just_like_it(faces: int) -> str:
    """What stands under a face in the grid: how many others a name would reach."""
    return "only this one" if faces <= 1 else f"{faces - 1:,} just like it"


def name_button_words(name: str, faces: int) -> str:
    """The one blue button: the name and the number, before anything is applied."""
    clean = " ".join(name.split())
    return f"This is {clean}: name {count_words(faces)}" if clean else "Type a name first"


def yes_words(faces: int, *, some: bool = False) -> str:
    """The Yes button: the number it covers. `some` when faces were clicked out, so it is no longer all of them."""
    if faces <= 1:
        return "Yes, this one" if some else "Yes"
    return f"Yes, these {faces:,}" if some else f"Yes, all {faces:,}"


def dismiss_words(faces: int) -> str:
    return f"Not someone I want to keep track of. Hides {'this face' if faces <= 1 else f'these {faces:,} faces'}, deletes nothing."


def remove_words(faces: int) -> str:
    return f"Remove {count_words(faces)}"


def erase_words(faces: int) -> str:
    return f"Erase {count_words(faces)}"


def month_words(month: str) -> str:
    """`2025-03` to `March 2025`; "" for anything else."""
    try:
        year, number = month.split("-")[:2]
        return f"{_MONTHS[int(number) - 1]} {int(year)}"
    except (ValueError, IndexError):
        return ""


def when_words(stamp: str, *, today: datetime | None = None) -> str:
    """An ISO time as the page says it: `today`, or `24 November`."""
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return ""
    now = today or datetime.now(moment.tzinfo)
    local = moment.astimezone() if moment.tzinfo is not None else moment
    here = now.astimezone() if now.tzinfo is not None else now
    if local.date() == here.date():
        return "today"
    return f"{local.day} {_MONTHS[local.month - 1]}" + ("" if local.year == here.year else f" {local.year}")


@dataclass(frozen=True)
class PeopleRequest:
    """One `photoflow people` or `photoflow faces` action for the worker.

    `face_ids` are the exact faces the page showed for this click and
    `expect` the number its button said; the change is refused whole when
    it would cover more. `query` is what the page has open, so the view
    that comes back with the answer is of the same place.
    """

    action: str
    person: str | None = None
    name: str | None = None
    target: str | None = None
    face_id: int | None = None
    face_ids: tuple[int, ...] | None = None
    exclude_ids: tuple[int, ...] = ()
    expect: int | None = None
    record_id: int | None = None
    all_people: bool = False
    query: PeopleQuery | None = None

    def __post_init__(self) -> None:
        if self.action not in ACTIONS:
            raise ValueError(f"{self.action!r} is not a people action; use one of {', '.join(ACTIONS)}")

    @property
    def label(self) -> str:
        if self.action == "name":
            return f"people name {self.face_id} {self.name}"
        if self.action in ("yes", "no"):
            return f"people {self.action} {self.face_id} {self.person}"
        if self.action in ("take-out", "dismiss"):
            return f"people {self.action} {self.face_id}"
        if self.action in ("bring-back", "restore", "erase"):
            return f"people {self.action} {self.record_id}"
        if self.action == "rename":
            return f"people rename {self.person} {self.name}"
        if self.action == "remove":
            return "people remove --everyone" if self.all_people else f"people remove {self.person}"
        if self.action == "download-models":
            return "faces download-models"
        if self.action == "refresh":
            return "faces --refresh"
        if self.action == "scan":
            return "faces"
        if self.action == "undo":
            return "people undo"
        return f"people {self.action} {self.person}"


class PeopleModel:
    """The page's requests, bound to one `submit` callable (`RunController.submit`), checked before they are queued."""

    def __init__(self, submit: Callable[[Job], bool]) -> None:
        self._submit = submit
        self.view: PeopleView | None = None
        #: What the page has open; every read and every change carries it.
        self.query = PeopleQuery()

    def replace(self, view: PeopleView | None) -> None:
        self.view = view
        if view is not None:
            self.query = view.query

    def person(self, person_id: int) -> NamedPerson | None:
        if self.view is None:
            return None
        return next((person for person in self.view.people if person.id == person_id), None)

    # -- reads ---------------------------------------------------------------

    def read(self, **changes) -> Job:
        """A read of the page with `changes` made to what it has open (`PeopleQuery` fields)."""
        self.query = replace(self.query, **changes)
        return Job(JobKind.PEOPLE, EVERY_SOURCE, people=self.query)

    def more_faces(self) -> Job:
        return self.read(who_limit=self.query.who_limit + WHO_PAGE)

    def person_faces(self, *, older: bool) -> Job:
        """The next screen of the open person's faces, older or newer."""
        step = PERSON_FACES if older else -PERSON_FACES
        return self.read(person_faces_offset=max(0, self.query.person_faces_offset + step))

    # -- changes -------------------------------------------------------------

    def send(self, request: PeopleRequest) -> Job:
        """Queue a request made earlier (the count box holds one while it asks)."""
        return self._queue(request)

    def _queue(self, request: PeopleRequest) -> Job:
        job = Job(JobKind.PEOPLE_ACTION, EVERY_SOURCE, people=request)
        if not self._submit(job):
            raise FacesError("PhotoFlow is closing; nothing was changed")
        return job

    def name_request(self, unit: FaceUnit, name: str, exclude: Sequence[int] = ()) -> PeopleRequest:
        """The request "This is NAME" stands for: the unit's faces without the ones clicked out. `expect` is the number on the button."""
        clean = " ".join(name.split())
        if not clean or len(clean) > 80:
            raise FacesError("A name is one to eighty characters.")
        out = tuple(sorted({int(face_id) for face_id in exclude} - {unit.lead.face_id}))
        keep = tuple(face_id for face_id in unit.face_ids if face_id not in out)
        if unit.lead.face_id not in keep:
            keep = (unit.lead.face_id, *keep)
        return PeopleRequest("name", face_id=unit.lead.face_id, name=clean, face_ids=keep, exclude_ids=out, expect=len(keep), query=self.query)

    def name(self, unit: FaceUnit, name: str, exclude: Sequence[int] = ()) -> Job:
        return self._queue(self.name_request(unit, name, exclude))

    def answer_request(self, unit: FaceUnit, *, yes: bool, exclude: Sequence[int] = ()) -> PeopleRequest:
        """The request a Yes or a No stands for: the unit's faces without the ones clicked out. `expect` is the number on the button."""
        if unit.person_id is None:
            raise FacesError("PhotoFlow is not asking about this face.")
        out = tuple(sorted({int(face_id) for face_id in exclude} - {unit.lead.face_id}))
        ids = tuple(face_id for face_id in (unit.face_ids or (unit.lead.face_id,)) if face_id not in out)
        return PeopleRequest(
            "yes" if yes else "no", face_id=unit.lead.face_id, person=f"#{unit.person_id}", face_ids=ids, exclude_ids=out, expect=len(ids), query=self.query
        )

    def answer(self, unit: FaceUnit, *, yes: bool, exclude: Sequence[int] = ()) -> Job:
        return self._queue(self.answer_request(unit, yes=yes, exclude=exclude))

    def dismiss_request(self, unit: FaceUnit) -> PeopleRequest:
        ids = unit.face_ids or (unit.lead.face_id,)
        return PeopleRequest("dismiss", face_id=unit.lead.face_id, face_ids=ids, expect=len(ids), query=self.query)

    def dismiss(self, unit: FaceUnit) -> Job:
        return self._queue(self.dismiss_request(unit))

    def take_out(self, face_id: int) -> Job:
        return self._queue(PeopleRequest("take-out", face_id=int(face_id), expect=1, query=self.query))

    def bring_back(self, entry: DismissedEntry) -> Job:
        return self._queue(PeopleRequest("bring-back", record_id=entry.id, expect=entry.faces, query=self.query))

    def rename(self, person_id: int, name: str) -> Job:
        person = self.person(person_id)
        if person is None:
            raise FacesError("That person is no longer here. Look at the page again.")
        clean = " ".join(name.split())
        if not clean or len(clean) > 80:
            raise FacesError("A name is one to eighty characters.")
        if clean == person.name:
            raise FacesError(f"{clean} is already their name.")
        if self.view is not None and self.view.person_named(clean) is not None:
            raise FacesError(f"{clean} is already someone you named. To put faces with {clean}, pick them and click that name.")
        return self._queue(PeopleRequest("rename", person=f"#{person_id}", name=clean, query=self.query))

    def unname_request(self, person: NamedPerson) -> PeopleRequest:
        return PeopleRequest("unname", person=f"#{person.id}", expect=person.faces, query=replace(self.query, person=None))

    def unname(self, person: NamedPerson) -> Job:
        return self._queue(self.unname_request(person))

    def remove_request(self, person: NamedPerson | None) -> PeopleRequest:
        """Remove face data: one person's, or (None) everything. `expect` is the number in the question and on the red button."""
        if person is None:
            total = self.view.totals.faces if self.view is not None else 0
            if not total:
                raise FacesError("There is no face data to remove.")
            return PeopleRequest("remove", all_people=True, expect=total, query=replace(self.query, person=None, unit=None))
        return PeopleRequest("remove", person=f"#{person.id}", expect=person.faces, query=replace(self.query, person=None))

    def remove(self, person: NamedPerson | None) -> Job:
        return self._queue(self.remove_request(person))

    def restore(self, entry: RemovedEntry) -> Job:
        return self._queue(PeopleRequest("restore", record_id=entry.id, expect=entry.faces, all_people=entry.scope == "all", query=self.query))

    def erase_request(self, entry: RemovedEntry) -> PeopleRequest:
        return PeopleRequest("erase", record_id=entry.id, expect=entry.faces, all_people=entry.scope == "all", query=self.query)

    def erase(self, entry: RemovedEntry) -> Job:
        return self._queue(self.erase_request(entry))

    def undo(self) -> Job:
        if self.view is None or self.view.undo is None:
            raise FacesError("There is nothing to undo.")
        # The change the bar is showing, by its id: Undo puts back that one or nothing the documented contract.
        return self._queue(PeopleRequest("undo", record_id=self.view.undo.id, expect=self.view.undo.faces, query=self.query))

    def download_models(self) -> Job:
        if self.view is not None and self.view.models.models_present:
            raise FacesError("The face models are already downloaded.")
        return self._queue(PeopleRequest("download-models", query=self.query))

    def scan(self, *, refresh: bool = False) -> Job:
        if self.view is not None:
            if not self.view.enabled:
                raise FacesError("AI is off, so PhotoFlow looks for no faces.")
            if self.view.provider_name is None:
                raise FacesError("PhotoFlow has nothing set up to look for faces with. See Settings, Advanced.")
            if not self.view.models.ready:
                raise FacesError("The face models are not downloaded yet.")
        return self._queue(PeopleRequest("refresh" if refresh else "scan", query=self.query))


#: How long removed face data can be brought back, for the page's wording.
KEPT_DAYS = REMOVED_KEPT_DAYS
