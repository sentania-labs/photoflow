"`photoflow.gui.people_model` the documented contract: the People page's requests and the numbers on its buttons, without Qt."

from __future__ import annotations

import io
import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

import synthetic_faces
from photoflow import cli
from photoflow.catalog import Catalog
from photoflow.faces import PERSON_FACES, WHO_PAGE, FacesConfig, FacesError, PeopleQuery, build_people_view, match_faces, name_face
from photoflow.gui.engine import Job, JobKind
from photoflow.gui.people_model import (
    ACTIONS,
    PeopleModel,
    PeopleRequest,
    count_words,
    dismiss_words,
    erase_words,
    just_like_it,
    month_words,
    name_button_words,
    remove_words,
    when_words,
    yes_words,
)
from photoflow.icloud.adapter import AccountRef
from photoflow.providers import AiConfig


class Quiet:
    def emit(self, *_args, **_kwargs) -> None:
        pass


def make_config(tmp_path: Path) -> cli.Config:
    return cli.Config(
        accounts=(AccountRef(name="personal", apple_id="a@example.invalid", session_dir=tmp_path / "s"),),
        period=cli.PeriodConfig(timezone="UTC", book_year_start_month=4, book_year_start_day=1, default=None),
        staging_root=tmp_path / "staging",
        catalog_path=tmp_path / "catalog.sqlite",
        audit_log_dir=tmp_path / "audit",
        library_root=tmp_path / "library",
        thumbnails_root=tmp_path / "Thumbnails",
        ai=AiConfig(enabled=True),
    )


def number_in(words: str) -> int:
    """The number a button states."""
    found = re.findall(r"\d[\d,]*", words)
    assert found, f"no number in {words!r}"
    return int(found[-1].replace(",", ""))


def run(config: cli.Config, catalog: Catalog, request: PeopleRequest) -> str:
    """Run a request the way the engine's worker does. Returns "" or the refusal."""
    try:
        cli.run_people_command(
            config, action=request.action, person=request.person, name=request.name, target=request.target, face_id=request.face_id,
            all_people=request.all_people, yes=True, face_ids=request.face_ids, exclude_ids=request.exclude_ids, expect=request.expect,
            record_id=request.record_id, sink=Quiet(), index=catalog, stream=io.StringIO(), interactive=False,
        )
    except cli.ConfigError as exc:
        return str(exc)
    return ""


def snapshot(catalog: Catalog) -> tuple:
    """Everything a change could touch: who each face is with, what is dismissed, what Nos are held, what is removed."""
    links = tuple(catalog.conn.execute("SELECT face_id, person_id FROM person_faces ORDER BY face_id").fetchall())
    people = tuple(catalog.conn.execute("SELECT id, name FROM people ORDER BY id").fetchall())
    dismissed = tuple(catalog.conn.execute("SELECT id FROM faces WHERE dismissal_id IS NOT NULL ORDER BY id").fetchall())
    nots = tuple(sorted(catalog.not_person_pairs()))
    faces = catalog.conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0]
    removed = catalog.conn.execute("SELECT COUNT(*) FROM removed_faces").fetchone()[0]
    return (tuple(map(tuple, links)), tuple(map(tuple, people)), tuple(map(tuple, dismissed)), nots, faces, removed)


def touched(before: tuple, after: tuple) -> set[int]:
    """The face ids whose person, dismissal or No changed between two snapshots."""
    was, now = dict(before[0]), dict(after[0])
    changed = {face for face in was.keys() | now.keys() if was.get(face) != now.get(face)}
    changed |= {row[0] for row in set(before[2]) ^ set(after[2])}
    changed |= {face for face, _person in set(before[3]) ^ set(after[3])}
    return changed


class Stage:
    """A made-up library, matched, with a model looking at it."""

    def __init__(self, tmp_path: Path, *, faces: int = 1500, seed: int = 3) -> None:
        self.config = make_config(tmp_path)
        self.catalog = Catalog(self.config.catalog_path)
        self.planted = synthetic_faces.build_library(self.catalog, tmp_path / "library", faces=faces, seed=seed)
        match_faces(self.catalog)
        self.jobs: list[Job] = []
        self.model = PeopleModel(lambda job: self.jobs.append(job) or True)
        self.look()

    def look(self, **query):
        self.model.query = replace(self.model.query, **query)
        self.model.replace(build_people_view(self.config, self.catalog, query=self.model.query))
        return self.model.view

    def name_three(self) -> None:
        for name, unit in zip(("Scott", "Maya", "Robin"), self.model.view.who[:3], strict=True):
            name_face(unit.lead.face_id, name, catalog=self.catalog, sink=Quiet(), only=unit.face_ids, expect=unit.faces)
        self.look()

    def loosen(self) -> None:
        """Behind the page's back: every unit grows (a matching with a far wider idea of "just like it")."""
        self.catalog.mark_faces_stale()
        match_faces(self.catalog, FacesConfig(twin_distance=0.5, loose_distance=0.6))

    def close(self) -> None:
        self.catalog.close()


@pytest.fixture
def stage(tmp_path: Path):
    made = Stage(tmp_path)
    yield made
    made.close()


# ----------------------------------------------------------------------
# Words and requests
# ----------------------------------------------------------------------


def test_the_words_on_the_buttons_state_the_number() -> None:
    assert (count_words(1), count_words(64), count_words(1912), count_words(2, "photo")) == ("1 face", "64 faces", "1,912 faces", "2 photos")
    assert (just_like_it(1), just_like_it(2), just_like_it(1913)) == ("only this one", "1 just like it", "1,912 just like it")
    assert name_button_words("  Scott  ", 64) == "This is Scott: name 64 faces" and name_button_words("Robin", 1) == "This is Robin: name 1 face"
    assert name_button_words("   ", 64) == "Type a name first"
    assert (yes_words(1), yes_words(15), yes_words(1234)) == ("Yes", "Yes, all 15", "Yes, all 1,234")
    # With faces clicked out it is no longer all of them, and the button says so with the number left.
    assert (yes_words(1, some=True), yes_words(15, some=True), yes_words(1234, some=True)) == ("Yes, this one", "Yes, these 15", "Yes, these 1,234")
    assert dismiss_words(23) == "Not someone I want to keep track of. Hides these 23 faces, deletes nothing."
    assert dismiss_words(1) == "Not someone I want to keep track of. Hides this face, deletes nothing."
    assert (remove_words(1498), erase_words(58)) == ("Remove 1,498 faces", "Erase 58 faces")
    assert (month_words("2025-03"), month_words(""), month_words("nonsense")) == ("March 2025", "", "")
    today = datetime(2026, 11, 30, 12, 0)
    assert when_words("2026-11-30T09:00:00", today=today) == "today" and when_words("2026-11-24T09:00:00", today=today) == "24 November"
    assert when_words("2025-12-12T09:00:00", today=today) == "12 December 2025" and when_words("soon", today=today) == ""
    for words in (name_button_words("Scott", 1912), yes_words(1912), remove_words(1912), erase_words(1912), dismiss_words(1912)):
        assert number_in(words) == 1912
    # The words the old page showed are nowhere in what this one says.
    spoken = " ".join((name_button_words("Scott", 5), yes_words(5), dismiss_words(5), remove_words(5), just_like_it(5))).lower()
    for word in ("person 1", "suggested", "approve", "cluster", "embedding", "provider", "merge", "split", "reject", "forget"):
        assert word not in spoken


def test_requests_carry_their_console_label_and_refuse_an_unknown_action() -> None:
    assert PeopleRequest("name", face_id=7, name="Alice").label == "people name 7 Alice"
    assert PeopleRequest("yes", face_id=7, person="#3").label == "people yes 7 #3" and PeopleRequest("no", face_id=7, person="#3").label == "people no 7 #3"
    assert PeopleRequest("dismiss", face_id=7).label == "people dismiss 7" and PeopleRequest("take-out", face_id=7).label == "people take-out 7"
    assert PeopleRequest("bring-back", record_id=2).label == "people bring-back 2" and PeopleRequest("erase", record_id=2).label == "people erase 2"
    assert PeopleRequest("rename", person="#3", name="Al").label == "people rename #3 Al" and PeopleRequest("unname", person="#3").label == "people unname #3"
    assert PeopleRequest("remove", person="#3").label == "people remove #3" and PeopleRequest("remove", all_people=True).label == "people remove --everyone"
    assert PeopleRequest("undo").label == "people undo" and PeopleRequest("download-models").label == "faces download-models"
    assert PeopleRequest("scan").label == "faces" and PeopleRequest("refresh").label == "faces --refresh"
    with pytest.raises(ValueError, match="not a people action"):
        PeopleRequest("approve")
    assert set(ACTIONS) == {
        "name", "yes", "no", "take-out", "dismiss", "bring-back", "rename", "unname", "remove", "restore", "erase", "undo",
        "download-models", "scan", "refresh",
    }
    assert Job(JobKind.PEOPLE_ACTION, "*", people=PeopleRequest("scan")).label == "faces"
    with pytest.raises(ValueError, match="needs a people request"):
        Job(JobKind.PEOPLE_ACTION, "*")
    with pytest.raises(ValueError, match="takes no people request"):
        Job(JobKind.DASHBOARD, "*", people=PeopleRequest("scan"))
    # A read may say what the page has open.
    assert Job(JobKind.PEOPLE, "*", people=PeopleQuery(person=3)).label == "read people"
    assert Job(JobKind.PEOPLE, "*").label == "read people" and JobKind.PEOPLE in JobKind.QUIET and JobKind.PEOPLE_ACTION not in JobKind.QUIET


def test_the_model_builds_each_request_from_what_is_shown_and_refuses_what_cannot_work(stage: Stage) -> None:
    model, view = stage.model, stage.model.view
    unit = view.who[0]
    assert len(view.who) == WHO_PAGE and unit.faces == len(unit.face_ids) > 1
    wrong = unit.sample[0].face_id
    request = model.name_request(unit, "  Scott ", exclude=[wrong, unit.lead.face_id])
    assert request.name == "Scott" and request.face_id == unit.lead.face_id and request.exclude_ids == (wrong,)
    assert request.expect == unit.faces - 1 == len(request.face_ids) and wrong not in request.face_ids and unit.lead.face_id in request.face_ids
    for bad in ("", "   ", "x" * 81):
        with pytest.raises(FacesError, match="one to eighty"):
            model.name_request(unit, bad)
    with pytest.raises(FacesError, match="not asking about"):
        model.answer_request(unit, yes=True)
    with pytest.raises(FacesError, match="nothing to undo"):
        model.undo()
    job = model.name(unit, "Scott")
    assert stage.jobs == [job] and job.kind == JobKind.PEOPLE_ACTION and job.people.query == model.query
    read = model.more_faces()
    assert read.kind == JobKind.PEOPLE and read.people.who_limit == 2 * WHO_PAGE and model.query.who_limit == 2 * WHO_PAGE
    assert model.read(person=7).people == replace(model.query, person=7)

    stage.name_three()
    view = stage.look(person=None, who_limit=WHO_PAGE)
    scott = view.person_named("Scott")
    with pytest.raises(FacesError, match="already someone you named"):
        model.rename(scott.id, "Maya")
    with pytest.raises(FacesError, match="already their name"):
        model.rename(scott.id, "Scott")
    assert model.rename(scott.id, " Scotty ").people == PeopleRequest("rename", person=f"#{scott.id}", name="Scotty", query=model.query)
    question = view.questions[0]
    yes = model.answer_request(question, yes=True)
    assert (yes.action, yes.person, yes.expect, yes.face_ids) == ("yes", f"#{question.person_id}", question.faces, question.face_ids)
    assert model.remove_request(scott).expect == scott.faces and model.remove_request(None).expect == view.totals.faces
    assert model.remove_request(None).all_people and model.unname_request(scott).expect == scott.faces
    closing = PeopleModel(lambda job: False)
    closing.replace(view)
    with pytest.raises(FacesError, match="closing"):
        closing.dismiss(view.who[0])


# ----------------------------------------------------------------------
# No single action covers more faces than the number on its button
# ----------------------------------------------------------------------


def test_naming_any_face_on_the_first_screen_names_exactly_the_number_on_the_button_and_one_person(tmp_path: Path) -> None:
    for seed in (5, 6):
        stage = Stage(tmp_path / str(seed), faces=1500, seed=seed)
        try:
            for index, unit in enumerate(stage.model.view.who):
                request = stage.model.name_request(unit, f"Person-{index}")
                said = number_in(name_button_words(request.name, request.expect))
                assert said == unit.faces == len(request.face_ids) == number_in(just_like_it(unit.faces)) + 1 if unit.faces > 1 else said == 1
                before = snapshot(stage.catalog)
                assert run(stage.config, stage.catalog, request) == ""
                named = touched(before, snapshot(stage.catalog))
                assert named == set(request.face_ids) and len(named) == said
                assert len({stage.planted.identity_of[face] for face in named}) == 1, "one name never went on two made-up people"
        finally:
            stage.close()


def test_a_name_never_covers_more_than_the_button_said_even_when_the_unit_grew_behind_the_page(stage: Stage) -> None:
    unit = stage.model.view.who[0]
    request = stage.model.name_request(unit, "Scott")
    said = number_in(name_button_words("Scott", request.expect))
    stage.loosen()
    grown = len(stage.catalog.unit_face_ids(stage.catalog.face_lead(unit.lead.face_id).face_id))
    assert grown > said, "the same face would now reach further"
    before = snapshot(stage.catalog)
    # The console form, with only the number the owner was shown: refused whole.
    refusal = run(stage.config, stage.catalog, PeopleRequest("name", face_id=unit.lead.face_id, name="Scott", expect=said))
    assert f"{grown} faces would be named, more than the {said} shown" in refusal and snapshot(stage.catalog) == before
    # The page's own request names exactly the faces it showed.
    assert run(stage.config, stage.catalog, request) == ""
    named = touched(before, snapshot(stage.catalog))
    assert named == set(unit.face_ids) and len(named) == said


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_an_answer_never_covers_more_than_its_button_said(stage: Stage, answer: str) -> None:
    stage.name_three()
    unit = stage.model.view.questions[0]
    request = stage.model.answer_request(unit, yes=answer == "yes")
    said = number_in(yes_words(unit.faces)) if unit.faces > 1 else 1
    assert request.expect == said == len(request.face_ids)
    stage.loosen()
    before = snapshot(stage.catalog)
    lead = stage.catalog.face_lead(unit.lead.face_id)
    if lead is not None and lead.faces > said:
        refusal = run(stage.config, stage.catalog, PeopleRequest(answer, face_id=unit.lead.face_id, person=request.person, expect=said))
        assert f"more than the {said} shown" in refusal and snapshot(stage.catalog) == before
    assert run(stage.config, stage.catalog, request) == ""
    changed = touched(before, snapshot(stage.catalog))
    assert changed == set(unit.face_ids) and len(changed) == said


def test_a_dismissal_never_covers_more_than_its_words_said(stage: Stage) -> None:
    unit = stage.model.view.who[1]
    request = stage.model.dismiss_request(unit)
    said = number_in(dismiss_words(unit.faces))
    assert request.expect == said == unit.faces
    stage.loosen()
    before = snapshot(stage.catalog)
    refusal = run(stage.config, stage.catalog, PeopleRequest("dismiss", face_id=unit.lead.face_id, expect=said))
    assert f"more than the {said} shown" in refusal and snapshot(stage.catalog) == before
    assert run(stage.config, stage.catalog, request) == ""
    after = snapshot(stage.catalog)
    assert touched(before, after) == set(unit.face_ids) and after[4] == before[4], "hidden, and no face deleted"


def test_removing_a_name_or_face_data_is_refused_whole_when_the_person_has_more_faces_than_the_box_said(stage: Stage) -> None:
    stage.name_three()
    view = stage.model.view
    scott = view.person_named("Scott")
    unname, remove = stage.model.unname_request(scott), stage.model.remove_request(scott)
    everything = stage.model.remove_request(None)
    assert number_in(remove_words(remove.expect)) == scott.faces == unname.expect and number_in(remove_words(everything.expect)) == view.totals.faces
    # Behind the page: the user gains the faces of a question about him, and a new face is found.
    mine = next(unit for unit in build_people_view(stage.config, stage.catalog, query=PeopleQuery(question_person=scott.id)).questions)
    assert run(stage.config, stage.catalog, stage.model.answer_request(mine, yes=True)) == ""
    synthetic_faces.build_library(stage.catalog, stage.config.library_root / "more", faces=3, seed=77, account="later")
    before = snapshot(stage.catalog)
    for request in (unname, remove, everything):
        refusal = run(stage.config, stage.catalog, request)
        assert f"more than the {request.expect} shown. Nothing was changed" in refusal, request.action
        assert snapshot(stage.catalog) == before and stage.catalog.removals() == []
    # Looked at again, the numbers are right and each does exactly what it says.
    view = stage.look()
    scott = view.person_named("Scott")
    request = stage.model.remove_request(scott)
    assert run(stage.config, stage.catalog, request) == ""
    after = snapshot(stage.catalog)
    assert before[4] - after[4] == after[5] == request.expect == scott.faces
    (waiting,) = build_people_view(stage.config, stage.catalog, query=PeopleQuery(dismissed=True)).removed
    erase = stage.model.erase_request(waiting)
    assert number_in(erase_words(erase.expect)) == waiting.faces == scott.faces
    assert run(stage.config, stage.catalog, erase) == "" and snapshot(stage.catalog)[5] == 0


def test_every_change_the_page_can_make_is_bounded_by_its_request(stage: Stage) -> None:
    """One pass over every kind of change, each with the number checked against what really moved."""
    stage.name_three()
    model = stage.model

    def do(request: PeopleRequest) -> set[int]:
        before = snapshot(stage.catalog)
        assert run(stage.config, stage.catalog, request) == "", request.action
        after = snapshot(stage.catalog)
        moved = touched(before, after) | ({-1} if before[4] != after[4] else set())
        assert len(moved - {-1}) <= (request.expect if request.expect is not None else 0), request.action
        stage.look()
        return moved

    view = model.view
    assert len(do(model.answer_request(view.questions[0], yes=True))) == view.questions[0].faces
    view = model.view
    assert len(do(model.answer_request(view.questions[0], yes=False))) == view.questions[0].faces
    view = model.view
    assert len(do(model.dismiss_request(view.who[0]))) == view.who[0].faces
    view = stage.look(dismissed=True)
    (entry,) = view.dismissed
    stage.jobs.clear()
    model.bring_back(entry)
    assert len(do(stage.jobs[-1].people)) == entry.faces
    view = stage.look(dismissed=False, person=model.view.person_named("Maya").id)
    face = view.person.faces[0].face_id
    stage.jobs.clear()
    model.take_out(face)
    assert do(stage.jobs[-1].people) == {face}
    stage.jobs.clear()
    model.undo()
    assert len(do(stage.jobs[-1].people)) == 1


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_an_answer_with_faces_clicked_out_covers_the_faces_left_in_and_never_more_than_its_button_said(stage: Stage, answer: str) -> None:
    stage.name_three()
    lead = next((row for row in stage.catalog.question_leads(500) if row.faces >= 4), None)
    assert lead is not None, "the planted library has no question about four or more faces"
    unit = stage.look(unit=lead.face_id).unit
    assert unit is not None and unit.person_id is not None and len(unit.face_ids) == unit.faces
    out = [face for face in unit.face_ids if face != unit.lead.face_id][:2]
    request = stage.model.answer_request(unit, yes=answer == "yes", exclude=out)
    said = number_in(yes_words(unit.faces - len(out), some=True))
    assert request.expect == said == len(request.face_ids) == unit.faces - 2
    assert not set(out) & set(request.face_ids) and request.exclude_ids == tuple(sorted(out)) and unit.lead.face_id in request.face_ids
    # The face the question is about cannot be clicked out of its own answer.
    assert unit.lead.face_id in stage.model.answer_request(unit, yes=True, exclude=[unit.lead.face_id]).face_ids
    stage.loosen()
    before = snapshot(stage.catalog)
    assert run(stage.config, stage.catalog, request) == ""
    after = snapshot(stage.catalog)
    person = int(request.person.lstrip("#"))
    joined = {face for face, _person in set(after[0]) - set(before[0])}
    said_no = {face for face, who in set(after[3]) - set(before[3]) if who == person}
    if answer == "yes":
        # Exactly the faces left in join; the ones clicked out join nobody and are not asked about that person again.
        assert joined == set(request.face_ids) and len(joined) == said
        assert said_no == set(out)
    else:
        assert joined == set() and said_no == set(request.face_ids) and len(said_no) == said
    assert touched(before, after) <= set(unit.face_ids)


def test_the_pages_undo_is_refused_when_the_last_change_is_no_longer_the_one_it_showed(stage: Stage) -> None:
    unit = stage.model.view.who[0]
    assert run(stage.config, stage.catalog, stage.model.name_request(unit, "Scott")) == ""
    shown = stage.look().undo
    assert shown is not None and shown.faces == unit.faces
    stage.model.undo()
    request = stage.jobs[-1].people
    assert (request.action, request.record_id, request.expect) == ("undo", shown.id, unit.faces)
    # Behind the page, something else is dismissed at the console: that is now the last change.
    other = stage.model.view.who[0]
    assert run(stage.config, stage.catalog, PeopleRequest("dismiss", face_id=other.lead.face_id)) == ""
    before = snapshot(stage.catalog)
    refusal = run(stage.config, stage.catalog, request)
    assert "changed again since this page was drawn" in refusal and "Nothing was changed" in refusal
    assert snapshot(stage.catalog) == before
    # The page looks again and its Undo now stands for the dismissal: that is put back, and the name stays.
    assert stage.look().undo.id != shown.id
    stage.model.undo()
    assert run(stage.config, stage.catalog, stage.jobs[-1].people) == ""
    assert touched(before, snapshot(stage.catalog)) == set(other.face_ids)
    assert {person.name: person.faces for person in stage.catalog.named_people()} == {"Scott": unit.faces}


def test_the_model_asks_for_a_persons_faces_a_screen_at_a_time(stage: Stage) -> None:
    older = stage.model.person_faces(older=True)
    assert older.kind == JobKind.PEOPLE and older.people.person_faces_offset == PERSON_FACES
    assert stage.model.person_faces(older=True).people.person_faces_offset == 2 * PERSON_FACES
    assert stage.model.person_faces(older=False).people.person_faces_offset == PERSON_FACES
    stage.model.person_faces(older=False)
    assert stage.model.person_faces(older=False).people.person_faces_offset == 0
