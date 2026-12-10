"The faces-first people the documented contract: near twins, the order of offer, the questions, and the owner's changes. No Qt."

from __future__ import annotations

import io
import math
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import synthetic_faces
from photoflow import cli
from photoflow.catalog import SCHEMA_VERSION, Catalog, NewFace, PeopleConflict
from photoflow.faces import (
    PERSON_FACES,
    QUESTIONS_AFTER_PEOPLE,
    REMOVED_KEPT_DAYS,
    FaceCropCache,
    FacesConfig,
    FacesError,
    PeopleQuery,
    absorb_confirmed,
    answer_face,
    bring_back,
    build_people_view,
    dismiss_face,
    erase_due_removals,
    erase_removed,
    format_people,
    format_who,
    match_faces,
    merge_people,
    name_face,
    pack_embedding,
    remove_face_data,
    rename_person,
    restore_removed,
    take_out_face,
    undo_last,
    unit_of,
    unname_person,
)
from photoflow.icloud.adapter import AccountRef
from photoflow.providers import AiConfig

EMBEDDING = 128
TWIN = FacesConfig().twin_distance
LOOSE = FacesConfig().loose_distance


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, event: str, fields) -> None:
        self.events.append((event, dict(fields)))

    def of(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]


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


def spot(identity: int, degrees: float) -> tuple[float, ...]:
    """A unit vector for `identity` at an angle: same identity `1 - cos(difference)` apart, different identities 1 apart."""
    values = [0.0] * EMBEDDING
    values[2 * identity] = math.cos(math.radians(degrees))
    values[2 * identity + 1] = math.sin(math.radians(degrees))
    return tuple(values)


def plant(catalog: Catalog, spots: list[tuple[int, float]], *, start: int | None = None) -> list[int]:
    """One file and one face per `(identity, degrees)`; returns the face ids in order."""
    first = start if start is not None else int(catalog.conn.execute("SELECT COALESCE(MAX(id), 0) FROM files").fetchone()[0]) + 1
    ids: list[int] = []
    for offset, (identity, degrees) in enumerate(spots):
        number = first + offset
        sha = f"{number:064x}"
        catalog.record(sha256=sha, path=f"/library/IMG_{number:05d}.JPG", account="personal", asset_id=f"a{number}", byte_size=10, role="original")
        file_id = catalog.copies_for_source("personal", f"a{number}")[0].id
        key = FaceCropCache.key(file_id, sha, 0)
        rows = catalog.record_file_faces(
            file_id, sha256=sha, provider="t", model="m", version="1",
            faces=[NewFace((0.1, 0.1, 0.3, 0.3), (), 0.9, pack_embedding(spot(identity, degrees)), key)],
        )
        ids.append(rows[0].id)
    return ids


def units(catalog: Catalog) -> dict[int, list[int]]:
    """Lead face id to the face ids of its unit."""
    return {lead.face_id: catalog.unit_face_ids(lead.face_id) for lead in catalog.who_leads(100_000, questions_out=False)}


# ----------------------------------------------------------------------
# The schema step
# ----------------------------------------------------------------------


def test_v26_keeps_names_but_no_face_links_drops_the_groups_photoflow_made_and_turns_rejections_into_dismissals(tmp_path: Path) -> None:
    db = tmp_path / "catalog.sqlite"
    with Catalog(db) as catalog:
        assert catalog.schema_version == SCHEMA_VERSION == 28
        tables = {row[0] for row in catalog.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"face_twins", "face_leads", "face_not_person", "face_dismissals", "people_undo", "face_removals", "removed_faces", "face_match_state"} <= tables
        faces = plant(catalog, [(0, 0), (0, 5), (0, 10), (1, 0), (1, 5), (2, 0), (3, 0)])
    # Back to how 0.7.12 left it: a named person with one approved and one suggested face, an unnamed
    # suggested group, an unnamed approved group, and a rejected face.
    raw = sqlite3.connect(db)
    for table in ("face_twins", "face_leads", "face_not_person", "face_dismissals", "people_undo", "face_removals", "removed_faces", "face_match_state"):
        raw.execute(f"DROP TABLE {table}")
    raw.execute("DROP INDEX IF EXISTS faces_dismissal")
    raw.execute("ALTER TABLE faces DROP COLUMN dismissal_id")
    raw.execute("ALTER TABLE people DROP COLUMN cover_face_id")
    raw.executemany(
        "INSERT INTO people (id, name, state, created_at, updated_at) VALUES (?, ?, ?, 't', 't')",
        [(1, "Alice", "approved"), (2, None, "suggested"), (3, None, "approved")],
    )
    raw.executemany(
        "INSERT INTO person_faces (face_id, person_id, state, set_at) VALUES (?, ?, ?, 't')",
        [(faces[0], 1, "approved"), (faces[1], 1, "suggested"), (faces[3], 2, "suggested"), (faces[4], 2, "suggested"), (faces[5], 3, "approved")],
    )
    raw.execute("UPDATE faces SET rejected_at = '2026-11-01T00:00:00+00:00' WHERE id = ?", (faces[6],))
    raw.execute("DELETE FROM schema_version")
    raw.execute("INSERT INTO schema_version (version) VALUES (25)")
    raw.commit()
    raw.close()

    with Catalog(db) as catalog:
        assert catalog.schema_version == 28
        assert [(person.name, person.faces) for person in catalog.named_people()] == [("Alice", 0)]
        assert catalog.conn.execute("SELECT COUNT(*) FROM people").fetchone()[0] == 1
        assert catalog.conn.execute("SELECT COUNT(*) FROM person_faces").fetchone()[0] == 0
        assert catalog.conn.execute("SELECT cover_face_id FROM people").fetchone()[0] is None
        # Nothing was deleted: every face is still there, six of them free to be named.
        assert catalog.people_totals().faces == 7
        dismissed = catalog.dismissals()
        assert [(entry.faces, entry.face.face_id, entry.dismissed_at) for entry in dismissed] == [(1, faces[6], "2026-11-01T00:00:00+00:00")]
        assert catalog.face_match_state().stale
        match_faces(catalog)
        assert sorted(sum(units(catalog).values(), [])) == sorted(faces[:6])
        # The rejected face can be brought back, which the old page could not do.
        assert bring_back(dismissed[0].id, catalog=catalog, sink=RecordingSink()).faces == 1
    backup = tmp_path / "catalog.sqlite.bak-v25"
    assert backup.exists()
    old = sqlite3.connect(backup)
    assert old.execute("SELECT COUNT(*) FROM people").fetchone()[0] == 3
    old.close()


def test_v26_gives_a_chained_approved_person_back_only_the_name_and_asks_no_question_about_them(tmp_path: Path) -> None:
    db = tmp_path / "catalog.sqlite"
    names = ["Alice", "Bob", "Cara"]
    with Catalog(db) as catalog:
        faces = plant(catalog, [(identity, 5.0 * step) for identity in range(6) for step in range(8)])
    raw = sqlite3.connect(db)
    for table in ("face_twins", "face_leads", "face_not_person", "face_dismissals", "people_undo", "face_removals", "removed_faces", "face_match_state"):
        raw.execute(f"DROP TABLE {table}")
    raw.execute("DROP INDEX IF EXISTS faces_dismissal")
    raw.execute("ALTER TABLE faces DROP COLUMN dismissal_id")
    raw.execute("ALTER TABLE people DROP COLUMN cover_face_id")
    raw.executemany(
        "INSERT INTO people (id, name, state, created_at, updated_at) VALUES (?, ?, 'approved', 't', 't')", list(enumerate(names, start=1))
    )
    raw.executemany(
        "INSERT INTO person_faces (face_id, person_id, state, set_at) VALUES (?, ?, 'approved', 't')",
        [(face, 1 + index % 3) for index, face in enumerate(faces)],
    )
    raw.execute("DELETE FROM schema_version")
    raw.execute("INSERT INTO schema_version (version) VALUES (25)")
    raw.commit()
    raw.close()

    with Catalog(db) as catalog:
        assert [(person.name, person.faces) for person in catalog.named_people()] == [(name, 0) for name in names]
        assert catalog.conn.execute("SELECT COUNT(*) FROM person_faces").fetchone()[0] == 0
        assert catalog.people_totals().faces == len(faces)
        match_faces(catalog)
        assert sorted(sum(units(catalog).values(), [])) == sorted(faces)
        assert catalog.question_totals() == {}
        assert catalog.confirmed_face_embeddings() == []


def test_the_faces_table_accepts_the_two_distances_and_still_loads_the_keys_it_no_longer_reads(tmp_path: Path) -> None:
    assert cli._faces_config({}) == FacesConfig()
    assert (TWIN, LOOSE, QUESTIONS_AFTER_PEOPLE, REMOVED_KEPT_DAYS) == (0.3, 0.55, 3, 30)
    made = cli._faces_config({"faces": {"twin_distance": 0.2, "loose_distance": 0.5, "threshold": 0.4, "min_cluster": 3}})
    assert (made.twin_distance, made.loose_distance) == (0.2, 0.5)
    with pytest.raises(cli.ConfigError, match="twin_distance must be"):
        cli._faces_config({"faces": {"twin_distance": 0.9}})
    with pytest.raises(cli.ConfigError, match="loose_distance must not be smaller"):
        cli._faces_config({"faces": {"twin_distance": 0.4, "loose_distance": 0.3}})
    with pytest.raises(cli.ConfigError, match="has no key 'chain'"):
        cli._faces_config({"faces": {"chain": 1}})


# ----------------------------------------------------------------------
# Matching
# ----------------------------------------------------------------------


def test_a_unit_is_a_face_and_the_faces_near_that_face_itself_and_a_chain_is_never_followed(tmp_path: Path) -> None:
    """Four faces in a row, each close to the next: the old grouping strung all four together."""
    step = 40.0  # 1 - cos(40) = 0.234, inside the twin distance; two steps is 0.826, far outside
    assert 1 - math.cos(math.radians(step)) < TWIN < 1 - math.cos(math.radians(2 * step))
    with Catalog(tmp_path / "c.sqlite") as catalog:
        a, b, c, d = plant(catalog, [(0, 0), (0, step), (0, 2 * step), (0, 3 * step)])
        sink = RecordingSink()
        report = match_faces(catalog, FacesConfig(), sink)
        assert (report.faces, report.units, report.questions, report.fresh) == (4, 2, 0, True)
        # b and c both have two neighbours; the lower id leads and takes its own neighbours, a and c.
        assert units(catalog) == {b: [a, b, c], d: [d]}
        # d is close to c but not to b, the face that leads: it is not in b's unit.
        for lead, members in units(catalog).items():
            for card in catalog.unit_faces(lead):
                assert card.distance <= TWIN + 1e-6 and card.face_id in members
        assert [card.face_id for card in catalog.unit_faces(b)][0] == b
        assert sink.of("faces.matched") == [
            {"faces": 4, "units": 2, "questions": 0, "confirmed_faces": 0, "twin_distance": TWIN, "loose_distance": LOOSE, "overtaken": False}
        ]
        assert not catalog.face_match_state().stale
        # A face found afterwards says the matching is stale again, and stands alone until it is redone.
        (e,) = plant(catalog, [(5, 0)])
        assert catalog.face_match_state().stale and unit_of(catalog, e) == (e, [e])


def test_the_faces_offered_first_are_the_most_seen_and_one_that_looks_like_an_earlier_one_waits_behind_the_rest(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        big = plant(catalog, [(0, 0)] * 6)
        # The same person at another angle: a loose match for the first unit (1 - cos(60) = 0.5), not a twin of it.
        other_look = plant(catalog, [(0, 60)] * 4)
        second = plant(catalog, [(1, 0)] * 3)
        third = plant(catalog, [(2, 0)] * 2)
        match_faces(catalog)
        offered = [(lead.face_id, lead.faces) for lead in catalog.who_leads(10, questions_out=False)]
        assert offered == [(big[0], 6), (second[0], 3), (third[0], 2), (other_look[0], 4)]
        assert format_who(catalog, limit=2) == [f"face {big[0]}: 5 just like it", f"face {second[0]}: 2 just like it"]


def test_a_planted_library_never_has_two_people_in_one_unit_and_its_first_screen_is_different_people(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        planted = synthetic_faces.build_library(catalog, tmp_path / "library", faces=3000, seed=4)
        report = match_faces(catalog)
        assert report.faces == planted.faces >= 3000
        found = units(catalog)
        assert sum(len(members) for members in found.values()) == planted.faces
        for members in found.values():
            assert len({planted.identity_of[face] for face in members}) == 1
        first = [planted.identity_of[lead.face_id] for lead in catalog.who_leads(21, questions_out=False)]
        assert len(set(first)) == len(first)
        # The family is most of the faces, so it leads the screen.
        assert sum(1 for identity in first[:8] if identity < 12) == 8


def test_matching_reads_what_the_owner_did_meanwhile_and_stays_stale_when_it_was_overtaken(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        faces = plant(catalog, [(0, 0), (0, 1), (1, 0), (1, 1)])
        sink = RecordingSink()
        match_faces(catalog)
        before = catalog.face_match_state().edits
        # A matching worked out from an old reading: the owner names one unit before it is written.
        twins = [(face, faces[0] if face in faces[:2] else faces[2], 0.0) for face in faces]
        leads = [(faces[0], 2, None, None, 0), (faces[2], 2, None, None, 1)]
        name_face(faces[0], "Scott", catalog=catalog, sink=sink)
        assert catalog.replace_face_matches(twins, leads, edits_seen=before) is False
        # The named faces were not put back in a unit, and the matching is still owed.
        assert units(catalog) == {faces[2]: [faces[2], faces[3]]}
        assert catalog.face_match_state().stale
        assert match_faces(catalog).fresh and not catalog.face_match_state().stale


def test_a_stopped_matching_writes_nothing(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        plant(catalog, [(0, 0), (0, 1), (1, 0)])
        report = match_faces(catalog, should_stop=lambda: True)
        assert report.stopped and units(catalog) == {} and catalog.face_match_state().stale


# ----------------------------------------------------------------------
# Naming, and the questions that follow
# ----------------------------------------------------------------------


def test_a_name_covers_the_face_and_its_near_twins_and_nothing_looser(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        twins = plant(catalog, [(0, 0), (0, 3), (0, 6)])
        loose = plant(catalog, [(0, 60), (0, 62)])
        stranger = plant(catalog, [(1, 0)])
        match_faces(catalog)
        sink = RecordingSink()
        out = io.StringIO()
        change = name_face(twins[0], "  Alex   B ", catalog=catalog, sink=sink, stream=out)
        assert (change.faces, change.created, change.person_name, change.summary) == (3, True, "Alex B", "Named 3 faces Alex B.")
        assert sorted(change.face_ids) == twins
        assert [(person.name, person.faces, person.cover.face_id) for person in catalog.named_people()] == [("Alex B", 3, twins[0])]
        # The looser faces and the stranger were not touched.
        assert units(catalog) == {loose[0]: loose, stranger[0]: stranger}
        assert sink.of("people.named") == [
            {"person_id": change.person_id, "name": "Alex B", "created": True, "faces": 3, "lead_face_id": twins[0], "excluded": 0}
        ]
        assert out.getvalue().startswith("people: Named 3 faces Alex B.")
        # The looser unit looks a bit like the person now (54 degrees from the nearest face named): it is a question about them, at once.
        assert catalog.question_totals() == {change.person_id: (1, 2)}
        lead = catalog.face_lead(loose[0])
        assert lead.person_id == change.person_id and abs(lead.person_distance - (1 - math.cos(math.radians(54)))) < 0.01
        assert catalog.face_lead(stranger[0]).person_id is None
        for bad in ("", "   ", "x" * 81):
            with pytest.raises(FacesError, match="one to eighty"):
                name_face(stranger[0], bad, catalog=catalog, sink=sink)
        with pytest.raises(FacesError, match="already has a name"):
            name_face(twins[1], "Someone", catalog=catalog, sink=sink)
        with pytest.raises(FacesError, match="no face 999"):
            name_face(999, "Someone", catalog=catalog, sink=sink)


def test_a_name_already_given_takes_the_faces_in_and_a_face_clicked_out_is_never_asked_about_that_person(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        first = plant(catalog, [(0, 0), (0, 2)])
        second = plant(catalog, [(0, 60), (0, 61), (0, 62)])
        match_faces(catalog)
        sink = RecordingSink()
        made = name_face(first[0], "Robin", catalog=catalog, sink=sink)
        wrong = second[2]
        joined = name_face(second[0], "Robin", catalog=catalog, sink=sink, only=second[:2], exclude=[wrong], expect=2)
        assert (joined.faces, joined.created, joined.person_id, joined.summary) == (2, False, made.person_id, "Added 2 faces to Robin.")
        assert catalog.named_people()[0].faces == 4
        # The face clicked out stays unnamed, alone, and is not a question about Robin though it looks like Robin.
        assert units(catalog) == {wrong: [wrong]}
        assert (wrong, made.person_id) in catalog.not_person_pairs()
        match_faces(catalog)
        assert catalog.face_lead(wrong).person_id is None and catalog.question_totals() == {}
        # Naming it Robin after all is the owner's word, and lifts the No.
        name_face(wrong, "Robin", catalog=catalog, sink=sink)
        assert catalog.not_person_pairs() == set() and catalog.named_people()[0].faces == 5


def test_yes_adds_the_unit_no_stops_the_question_and_the_nearest_person_is_the_one_asked_about(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        scott = plant(catalog, [(0, 0), (0, 2)])
        robin = plant(catalog, [(0, 105), (0, 107)])
        near_scott = plant(catalog, [(0, 50), (0, 51)])  # 48 degrees from the user's nearest face (0.33), 54 from Robin's (0.41)
        near_robin = plant(catalog, [(0, 165)])  # 58 degrees from Robin's nearest face (0.47), far from the user's
        nobody = plant(catalog, [(3, 0)])
        match_faces(catalog)
        sink = RecordingSink()
        one = name_face(scott[0], "Scott", catalog=catalog, sink=sink)
        two = name_face(robin[0], "Robin", catalog=catalog, sink=sink)
        match_faces(catalog)
        asked = {lead.face_id: lead.person_id for lead in catalog.question_leads(10)}
        assert asked == {near_scott[0]: one.person_id, near_robin[0]: two.person_id}
        assert [lead.face_id for lead in catalog.who_leads(10, questions_out=True)] == [nobody[0]]
        # No: the faces stay unnamed and are not asked about the user again; the next nearest person may be asked about.
        no = answer_face(near_scott[0], "Scott", yes=False, catalog=catalog, sink=sink, expect=2)
        assert (no.faces, no.summary) == (2, "2 faces are not Scott.")
        assert catalog.face_lead(near_scott[0]).person_id is None and catalog.face_match_state().stale
        match_faces(catalog)
        assert catalog.face_lead(near_scott[0]).person_id == two.person_id
        # Yes: the unit joins the person.
        yes = answer_face(near_robin[0], f"#{two.person_id}", yes=True, catalog=catalog, sink=sink, expect=1)
        assert (yes.faces, yes.summary) == (1, "Added 1 face to Robin.")
        assert {person.name: person.faces for person in catalog.named_people()} == {"Scott": 2, "Robin": 3}
        assert [fields["answer"] for fields in sink.of("people.answered")] == ["no", "yes"]
        with pytest.raises(FacesError, match="no person 'Nobody'"):
            answer_face(nobody[0], "Nobody", yes=True, catalog=catalog, sink=sink)


def test_the_questions_start_after_three_names_and_the_page_read_compares_nothing(tmp_path: Path, monkeypatch) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        planted = synthetic_faces.build_library(catalog, tmp_path / "library", faces=1500, seed=2)
        match_faces(catalog)
        sink = RecordingSink()
        view = build_people_view(config, catalog)
        assert (view.questions_on, view.names_needed, len(view.who), view.people, view.questions) == (False, 3, 21, (), ())
        assert view.summary() == f"PhotoFlow found {planted.faces:,} faces in your photos. Nobody has a name yet."
        assert view.who_faces == planted.faces and view.totals.open_faces == planted.faces
        first = view.who[0]
        assert first.faces == len(first.face_ids) == 1 + len(first.sample) or len(first.sample) == 8
        # Least alike first.
        assert [card.distance for card in first.sample] == sorted((card.distance for card in first.sample), reverse=True)
        for name, unit in zip(("Scott", "Maya"), view.who[:2], strict=True):
            name_face(unit.lead.face_id, name, catalog=catalog, sink=sink, only=unit.face_ids, expect=unit.faces)
        view = build_people_view(config, catalog)
        assert (view.questions_on, view.names_needed, view.questions, view.question_faces) == (False, 1, (), 0)
        # Before the questions start, a face that looks like someone named is still in the grid to be named.
        assert view.who_faces == planted.faces - view.totals.named_faces
        third = view.who[0]
        name_face(third.lead.face_id, "Robin", catalog=catalog, sink=sink, only=third.face_ids, expect=third.faces)
    # The read the page makes: a connection that cannot write, and no embedding is touched.
    for method in ("unnamed_face_embeddings", "confirmed_face_embeddings", "lead_embeddings", "embeddings_of"):
        monkeypatch.setattr(Catalog, method, lambda *_a, **_k: pytest.fail("the page read an embedding"))
    reader = Catalog.reader(config.catalog_path)
    try:
        view = build_people_view(config, reader, query=PeopleQuery(person=1, unit=None))
    finally:
        reader.close()
    assert view.questions_on and view.names_needed == 0 and len(view.questions) == 4 and view.question_faces > 0
    assert sum(person.question_faces for person in view.people) == view.question_faces
    asked = {unit.lead.face_id for unit in view.questions}
    assert asked.isdisjoint(unit.lead.face_id for unit in view.who)
    assert view.who_faces + view.question_faces + view.totals.named_faces == planted.faces
    for unit in view.questions:
        assert unit.person_name in ("Scott", "Maya", "Robin") and unit.faces == len(unit.face_ids)
    assert view.person is not None and view.person.person.name == "Scott" and view.person.photos == view.person.person.faces
    assert len(view.person.questions) <= 6 and all(unit.person_name == "Scott" for unit in view.person.questions)
    assert view.person.photo_rows and view.person.photo_rows[0].month.startswith("20")
    assert view.undo is not None and view.undo.summary.startswith("Named ")


def test_take_out_rename_unname_and_merge(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        scott = plant(catalog, [(0, 0), (0, 1), (0, 2)])
        other = plant(catalog, [(1, 0), (1, 1)])
        match_faces(catalog)
        sink = RecordingSink()
        one = name_face(scott[0], "Scott", catalog=catalog, sink=sink)
        two = name_face(other[0], "Scot", catalog=catalog, sink=sink)
        taken = take_out_face(scott[2], catalog=catalog, sink=sink)
        assert (taken.faces, taken.summary) == (1, "1 face is not Scott.")
        assert unit_of(catalog, scott[2]) == (scott[2], [scott[2]]) and (scott[2], one.person_id) in catalog.not_person_pairs()
        with pytest.raises(FacesError, match="with no named person"):
            take_out_face(scott[2], catalog=catalog, sink=sink)
        with pytest.raises(FacesError, match="already someone you named"):
            rename_person("Scot", "Scott", catalog=catalog, sink=sink)
        assert rename_person("Scot", "Sam", catalog=catalog, sink=sink).summary == "Renamed Scot to Sam."
        merged = merge_people("Sam", "Scott", catalog=catalog, sink=sink)
        assert (merged.name, merged.faces) == ("Scott", 4) and [person.name for person in catalog.named_people()] == ["Scott"]
        with pytest.raises(FacesError, match="nothing to undo"):
            undo_last(catalog=catalog, sink=sink)
        gone = unname_person("Scott", catalog=catalog, sink=sink)
        assert (gone.faces, gone.summary) == (4, "Removed the name Scott from 4 faces.")
        assert catalog.named_people() == [] and catalog.people_totals().faces == 5 and catalog.not_person_pairs() == set()
        del two


# ----------------------------------------------------------------------
# Dismiss, bring back, undo
# ----------------------------------------------------------------------


def test_dismissing_hides_a_face_with_its_near_twins_deletes_nothing_and_bring_back_returns_them_together(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        stranger = plant(catalog, [(0, 0), (0, 1), (0, 2)])
        keep = plant(catalog, [(1, 0)])
        match_faces(catalog)
        sink = RecordingSink()
        change = dismiss_face(stranger[1], catalog=catalog, sink=sink)
        assert (change.faces, change.summary) == (3, "Dismissed 3 faces.")
        assert units(catalog) == {keep[0]: keep}
        totals = catalog.people_totals()
        assert (totals.faces, totals.dismissed_faces, totals.open_faces) == (4, 3, 1)
        (entry,) = catalog.dismissals()
        assert (entry.id, entry.faces, entry.face.face_id) == (change.dismissal_id, 3, stranger[1])
        # A matching leaves them dismissed.
        match_faces(catalog)
        assert units(catalog) == {keep[0]: keep}
        with pytest.raises(FacesError, match="is dismissed"):
            name_face(stranger[0], "Scott", catalog=catalog, sink=sink)
        back = bring_back(change.dismissal_id, catalog=catalog, sink=sink)
        assert back.faces == 3 and catalog.dismissals() == [] and catalog.people_totals().dismissed_faces == 0
        assert units(catalog)[stranger[1]] == stranger
        with pytest.raises(FacesError, match="no dismissal"):
            bring_back(change.dismissal_id, catalog=catalog, sink=sink)


def test_undo_puts_back_each_kind_of_change_exactly(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        scott = plant(catalog, [(0, 0), (0, 1), (0, 2)])
        loose = plant(catalog, [(0, 60), (0, 61)])
        stranger = plant(catalog, [(1, 0), (1, 1)])
        match_faces(catalog)
        sink = RecordingSink()

        def state() -> tuple:
            return (
                sorted((person.name, person.faces) for person in catalog.named_people()),
                {lead: tuple(members) for lead, members in units(catalog).items()},
                catalog.question_totals(),
                sorted(catalog.not_person_pairs()),
                [(entry.id, entry.faces) for entry in catalog.dismissals()],
                catalog.people_totals().faces,
            )

        fresh = state()
        named = name_face(scott[0], "Scott", catalog=catalog, sink=sink)
        assert state() != fresh
        undone = undo_last(catalog=catalog, sink=sink)
        assert (undone.faces, undone.summary, undone.undone) == (3, "Undone: Named 3 faces Scott.", "name") and state() == fresh
        assert catalog.last_people_change() is None
        del named

        scott_person = name_face(scott[0], "Scott", catalog=catalog, sink=sink).person_id
        named_state = state()
        for change in (
            lambda: answer_face(loose[0], "Scott", yes=True, catalog=catalog, sink=sink),
            lambda: answer_face(loose[0], "Scott", yes=False, catalog=catalog, sink=sink),
            lambda: dismiss_face(stranger[0], catalog=catalog, sink=sink),
            lambda: take_out_face(scott[1], catalog=catalog, sink=sink),
            lambda: rename_person("Scott", "Scotty", catalog=catalog, sink=sink),
            lambda: unname_person("Scott", catalog=catalog, sink=sink),
            lambda: remove_face_data(None, catalog=catalog, sink=sink, person="Scott"),
            lambda: remove_face_data(None, catalog=catalog, sink=sink),
        ):
            change()
            assert state() != named_state
            undo_last(catalog=catalog, sink=sink)
            # Taking something back owes a matching; with it done the page is as it was.
            match_faces(catalog)
            assert state() == named_state
            assert catalog.named_people()[0].id == scott_person
        dismissal = dismiss_face(stranger[0], catalog=catalog, sink=sink).dismissal_id
        dismissed_state = state()
        bring_back(dismissal, catalog=catalog, sink=sink)
        undo_last(catalog=catalog, sink=sink)
        assert state() == dismissed_state
        assert [fields["action"] for fields in sink.of("people.undone")][:2] == ["name", "yes"]


# ----------------------------------------------------------------------
# Removing face data
# ----------------------------------------------------------------------


def test_removed_face_data_is_out_of_sight_at_once_comes_back_whole_for_thirty_days_and_is_then_erased(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    crops = FaceCropCache(config.thumbnails_root)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    with Catalog(config.catalog_path) as catalog:
        robin = plant(catalog, [(0, 0), (0, 1), (0, 2)])
        maya = plant(catalog, [(1, 0), (1, 1)])
        asked = plant(catalog, [(0, 60)])
        for face in catalog.faces():
            crops.write(face.crop_key, b"jpeg")
        match_faces(catalog)
        sink = RecordingSink()
        person = name_face(robin[0], "Robin", catalog=catalog, sink=sink).person_id
        name_face(maya[0], "Maya", catalog=catalog, sink=sink)
        answer_face(asked[0], "Maya", yes=False, catalog=catalog, sink=sink) if catalog.face_lead(asked[0]).person_id != person else None
        out = io.StringIO()
        change = remove_face_data(config, catalog=catalog, sink=sink, stream=out, person="Robin", expect=3, now=now)
        assert (change.faces, change.photos, change.summary) == (3, 3, "Removed face data for 3 faces.")
        assert "No photo was touched" in out.getvalue() and f"for {REMOVED_KEPT_DAYS} days" in out.getvalue()
        # Out of sight at once: not a person, not a face of any file, not a question, not in the search's names.
        assert [entry.name for entry in catalog.named_people()] == ["Maya"]
        assert catalog.people_totals().faces == 3 and catalog.approved_people_names() == ["Maya"]
        assert all(catalog.faces_for_file(catalog.face(face).file_id if catalog.face(face) else 0) == [] for face in robin)
        assert catalog.question_totals() == {}
        # The crops are still on disk: nothing is erased yet.
        assert len(list(crops.root.glob("*.jpg"))) == 6
        (waiting,) = catalog.removals()
        assert (waiting.name, waiting.faces, waiting.scope) == ("Robin", 3, "person")
        assert datetime.fromisoformat(waiting.erase_after) == now + timedelta(days=REMOVED_KEPT_DAYS)
        assert sink.of("faces.removed")[0] == {"scope": "person", "person_id": person, "faces": 3, "photos": 3, "removal_id": waiting.id, "kept_days": 30}
        # Not yet due: nothing is erased.
        assert erase_due_removals(config, catalog=catalog, sink=sink, now=now + timedelta(days=29)) == 0
        back = restore_removed(waiting.id, catalog=catalog, sink=sink)
        assert back.faces == 3 and catalog.removals() == []
        assert {entry.name: entry.faces for entry in catalog.named_people()} == {"Robin": 3, "Maya": 2}
        assert catalog.named_people()[0].id == person
        # Removed again, and this time the days run out.
        change = remove_face_data(config, catalog=catalog, sink=sink, person="Robin", now=now)
        assert erase_due_removals(config, catalog=catalog, sink=sink, now=now + timedelta(days=30)) == 1
        assert catalog.removals() == [] and catalog.removal_face_count(change.removal_id) == 0
        assert len(list(crops.root.glob("*.jpg"))) == 3
        assert sink.of("faces.erased")[0]["reason"] == "days_up" and sink.of("faces.erased")[0]["crops"] == 3
        with pytest.raises(FacesError, match="nothing to undo"):
            undo_last(catalog=catalog, sink=sink)
        with pytest.raises(FacesError, match="no removal"):
            restore_removed(change.removal_id, catalog=catalog, sink=sink)


def test_removing_everything_keeps_the_scans_until_it_is_erased_and_an_erase_stops_before_the_rows_when_a_crop_will_not_go(tmp_path: Path, monkeypatch) -> None:
    config = make_config(tmp_path)
    crops = FaceCropCache(config.thumbnails_root)
    with Catalog(config.catalog_path) as catalog:
        faces = plant(catalog, [(0, 0), (0, 1), (1, 0)])
        for face in catalog.faces():
            crops.write(face.crop_key, b"jpeg")
        match_faces(catalog)
        sink = RecordingSink()
        name_face(faces[0], "Scott", catalog=catalog, sink=sink)
        dismiss_face(faces[2], catalog=catalog, sink=sink)
        with pytest.raises(FacesError, match="3 faces would be removed, more than the 2 shown"):
            remove_face_data(config, catalog=catalog, sink=sink, expect=2)
        assert catalog.people_totals().faces == 3
        change = remove_face_data(config, catalog=catalog, sink=sink, expect=3)
        totals = catalog.people_totals()
        assert (change.faces, totals.faces, totals.people, totals.dismissed_faces, totals.scanned_files) == (3, 0, 0, 0, 3)
        # The same files are not looked at again while it can still be brought back.
        assert len(catalog.face_scans()) == 3

        real_delete = FaceCropCache.delete_paths

        def stuck(self, paths):
            outcome = real_delete(self, [])
            return type(outcome)(deleted=0, failed=((Path("held.jpg"), "in use"),)) if hasattr(outcome, "failed") else outcome

        monkeypatch.setattr(FaceCropCache, "delete_paths", stuck)
        with pytest.raises(FacesError, match="Nothing was erased"):
            erase_removed(config, change.removal_id, catalog=catalog, sink=sink)
        assert catalog.removal(change.removal_id) is not None and sink.of("faces.erase_failed")[0]["catalog_changed"] is False
        monkeypatch.setattr(FaceCropCache, "delete_paths", real_delete)
        with pytest.raises(FacesError, match="3 faces would be erased, more than the 1 shown"):
            erase_removed(config, change.removal_id, catalog=catalog, sink=sink, expect=1)
        erased = erase_removed(config, change.removal_id, catalog=catalog, sink=sink, expect=3)
        assert erased.faces == 3 and list(crops.root.glob("*.jpg")) == []
        # Erased for good: the pass starts over on those files.
        assert catalog.face_scans() == {} and catalog.removals() == []


# ----------------------------------------------------------------------
# The catalog refuses on its own account
# ----------------------------------------------------------------------


def test_the_catalog_itself_refuses_a_change_that_covers_more_than_its_limit_and_writes_nothing(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        faces = plant(catalog, [(0, 0), (0, 1), (0, 2), (1, 0)])
        match_faces(catalog)
        with pytest.raises(PeopleConflict, match="3 faces would be named, more than the 2 shown"):
            catalog.confirm_faces(faces[:3], name="Scott", limit=2)
        with pytest.raises(PeopleConflict, match="more than the 1 shown"):
            catalog.dismiss_faces(faces[:3], limit=1)
        assert catalog.named_people() == [] and catalog.dismissals() == [] and catalog.last_people_change() is None
        change = catalog.confirm_faces(faces[:3], name="Scott", limit=3)
        with pytest.raises(PeopleConflict, match="more than the 2 shown"):
            catalog.unname_person(change.person_id, limit=2)
        with pytest.raises(PeopleConflict, match="more than the 2 shown"):
            catalog.remove_face_data(change.person_id, erase_after="2099-01-01T00:00:00+00:00", limit=2)
        with pytest.raises(PeopleConflict, match="more than the 0 shown"):
            catalog.deny_faces([faces[3]], change.person_id, limit=0)
        assert catalog.named_people()[0].faces == 3 and catalog.removals() == [] and catalog.not_person_pairs() == set()
        # Faces already named are skipped, so a change can be smaller than asked and never larger.
        again = catalog.confirm_faces(faces, name="Scott", limit=4)
        assert again.faces == 1 and catalog.named_people()[0].faces == 4


def test_the_quick_half_after_a_name_agrees_with_a_whole_matching(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        planted = synthetic_faces.build_library(catalog, tmp_path / "library", faces=1200, seed=9)
        match_faces(catalog)
        sink = RecordingSink()
        for name, lead in zip(("A", "B", "C", "D"), catalog.who_leads(4, questions_out=False), strict=True):
            name_face(lead.face_id, name, catalog=catalog, sink=sink)
        quick = {lead.face_id: lead.person_id for lead in catalog.question_leads(100_000)}
        assert quick
        catalog.mark_faces_stale()
        match_faces(catalog)
        whole = {lead.face_id: lead.person_id for lead in catalog.question_leads(100_000)}
        # The units are cut afresh, so a few leads differ; a unit both have is asked about the same person.
        both = quick.keys() & whole.keys()
        assert len(both) > len(quick) * 0.7 and all(quick[face] == whole[face] for face in both)
        people = {person.id: person.cover.face_id for person in catalog.named_people()}
        # A question is only ever about the same made-up person, or their planted relative.
        relatives = {1: 0, 0: 1, 3: 2, 2: 3, 10: 8, 8: 10}
        for face, person in whole.items():
            asked, about = planted.identity_of[face], planted.identity_of[people[person]]
            assert asked == about or relatives.get(asked) == about
        assert absorb_confirmed(catalog, None, next(iter(people)), []) == 0
        assert format_people(catalog)[0].startswith("people: 4 named; ")


def test_bringing_back_a_persons_face_data_keeps_the_no_answers_about_faces_that_were_never_theirs(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    with Catalog(config.catalog_path) as catalog:
        robin = plant(catalog, [(0, 0), (0, 1), (0, 2)])
        stranger = plant(catalog, [(0, 60)])
        match_faces(catalog)
        sink = RecordingSink()
        person = name_face(robin[0], "Robin", catalog=catalog, sink=sink).person_id
        answer_face(stranger[0], "Robin", yes=False, catalog=catalog, sink=sink)
        assert (stranger[0], person) in catalog.not_person_pairs()
        removed = remove_face_data(config, catalog=catalog, sink=sink, stream=io.StringIO(), person="Robin", now=now)
        assert (stranger[0], person) not in catalog.not_person_pairs()
        restore_removed(removed.removal_id, catalog=catalog, sink=sink)
        assert (stranger[0], person) in catalog.not_person_pairs()


def test_a_scan_makes_a_matching_that_started_before_it_overtaken(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        plant(catalog, [(0, 0), (0, 1)])
        match_faces(catalog)
        assert not catalog.face_match_state().stale
        seen = catalog.face_match_state().edits
        plant(catalog, [(1, 0)])
        assert catalog.replace_face_matches([], [], edits_seen=seen) is False
        assert catalog.face_match_state().stale


def test_an_answer_does_not_cover_the_faces_clicked_out_before_it(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        scott = plant(catalog, [(0, 0), (0, 2)])
        asked = plant(catalog, [(0, 50), (0, 51), (0, 52), (0, 53)])  # one unit of four, 48 degrees from the user: a loose match
        match_faces(catalog)
        sink = RecordingSink()
        person = name_face(scott[0], "Scott", catalog=catalog, sink=sink).person_id
        match_faces(catalog)
        lead, members = unit_of(catalog, asked[0])
        assert sorted(members) == asked and catalog.face_lead(lead).person_id == person
        out = [face for face in asked if face != lead][:1]
        kept = [face for face in members if face not in out]
        # The number on the button is the faces left in. One fewer than that is refused whole.
        with pytest.raises(FacesError, match="more than the 2 shown"):
            answer_face(lead, "Scott", yes=True, catalog=catalog, sink=sink, only=kept, exclude=out, expect=2)
        assert catalog.named_people()[0].faces == 2 and catalog.not_person_pairs() == set()
        yes = answer_face(lead, "Scott", yes=True, catalog=catalog, sink=sink, only=kept, exclude=out, expect=3)
        assert (yes.faces, sorted(yes.face_ids), yes.summary) == (3, sorted(kept), "Added 3 faces to Scott.")
        assert catalog.named_people()[0].faces == 5 and sink.of("people.answered")[-1]["excluded"] == 1
        # The face clicked out stays unnamed, alone, and is not a question about the user though it looks like the user.
        assert units(catalog) == {out[0]: out} and catalog.not_person_pairs() == {(out[0], person)}
        match_faces(catalog)
        assert catalog.face_lead(out[0]).person_id is None and catalog.question_totals() == {}
        # Undo puts the four back as they were, with nothing said about any of them.
        undo_last(catalog=catalog, sink=sink)
        assert catalog.named_people()[0].faces == 2 and catalog.not_person_pairs() == set()
        match_faces(catalog)
        lead, members = unit_of(catalog, asked[0])
        assert sorted(members) == asked and catalog.face_lead(lead).person_id == person
        # A No, from the console this time (no list of faces, only the one left out): it covers the other three.
        out = [face for face in asked if face != lead][:1]
        no = answer_face(lead, "Scott", yes=False, catalog=catalog, sink=sink, exclude=out, expect=3)
        assert (no.faces, no.summary) == (3, "3 faces are not Scott.")
        assert catalog.not_person_pairs() == {(face, person) for face in asked if face not in out}
        # The face a change is asked for is never one of the faces left out of it.
        solo = plant(catalog, [(4, 0)])
        assert name_face(solo[0], "Maya", catalog=catalog, sink=sink, exclude=solo).faces == 1


def test_undo_puts_back_the_change_the_page_showed_or_nothing(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.sqlite") as catalog:
        scott = plant(catalog, [(0, 0), (0, 1)])
        maya = plant(catalog, [(1, 0), (1, 1), (1, 2)])
        match_faces(catalog)
        sink = RecordingSink()
        first = name_face(scott[0], "Scott", catalog=catalog, sink=sink)
        shown = catalog.last_people_change()  # what a page drawn now says beside its Undo
        assert shown is not None and (shown.id, shown.faces, shown.summary) == (first.undo_id, 2, "Named 2 faces Scott.")
        # Behind that page, somebody else is named at the console: the last change is now a different, bigger one.
        name_face(maya[0], "Maya", catalog=catalog, sink=sink)
        with pytest.raises(FacesError, match="changed again since this page was drawn.*Nothing was changed"):
            undo_last(catalog=catalog, sink=sink, record_id=shown.id, expect=shown.faces)
        with pytest.raises(FacesError, match="3 faces would be put back, more than the 2 shown"):
            undo_last(catalog=catalog, sink=sink, expect=shown.faces)
        with pytest.raises(PeopleConflict):
            catalog.undo_people_change(record_id=shown.id)
        assert {person.name: person.faces for person in catalog.named_people()} == {"Scott": 2, "Maya": 3}
        assert sink.of("people.undone") == []
        # A page that looked again undoes what it now shows, and only that.
        latest = catalog.last_people_change()
        assert latest is not None and latest.id != shown.id
        undone = undo_last(catalog=catalog, sink=sink, record_id=latest.id, expect=latest.faces)
        assert undone.faces == 3 and {person.name: person.faces for person in catalog.named_people()} == {"Scott": 2}
        # With nothing left to undo, the page's Undo says so instead of doing something else.
        with pytest.raises(FacesError, match="nothing to undo"):
            undo_last(catalog=catalog, sink=sink, record_id=latest.id, expect=3)


def test_erasing_a_removal_leaves_the_crops_a_later_removal_of_the_same_faces_still_names(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    crops = FaceCropCache(config.thumbnails_root)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    with Catalog(config.catalog_path) as catalog:
        robin = plant(catalog, [(0, 0), (0, 1), (0, 2)])
        found = [(face.file_id, face.crop_key) for face in catalog.faces()]
        keys = sorted(key for _file, key in found)
        for key in keys:
            crops.write(key, b"jpeg")
        match_faces(catalog)
        sink = RecordingSink()
        name_face(robin[0], "Robin", catalog=catalog, sink=sink)
        first = remove_face_data(config, catalog=catalog, sink=sink, person="Robin", now=now)
        # The photos are looked at again: the same faces are found, and a face's crop is named after its file, so the crops are the same files.
        again: list[int] = []
        for index, (file_id, key) in enumerate(found):
            sha = catalog.conn.execute("SELECT sha256 FROM files WHERE id = ?", (file_id,)).fetchone()[0]
            rows = catalog.record_file_faces(
                file_id, sha256=sha, provider="t", model="m", version="1",
                faces=[NewFace((0.1, 0.1, 0.3, 0.3), (), 0.9, pack_embedding(spot(0, index)), key)],
            )
            again.append(rows[0].id)
        assert sorted(face.crop_key for face in catalog.faces()) == keys
        match_faces(catalog)
        name_face(again[0], "Robin", catalog=catalog, sink=sink)
        second = remove_face_data(config, catalog=catalog, sink=sink, person="Robin", now=now + timedelta(days=1))
        assert first.removal_id != second.removal_id and len(catalog.removals()) == 2
        # While both wait, the crops are neither's to delete, and each can still show them.
        for removal in (first.removal_id, second.removal_id):
            assert catalog.removal_crop_keys(removal) == [] and sorted(catalog.removal_crop_keys(removal, shared=True)) == keys
        erased = erase_removed(config, first.removal_id, catalog=catalog, sink=sink)
        assert erased.faces == 3 and sink.of("faces.erased")[-1]["crops"] == 0
        assert sorted(path.stem for path in crops.root.glob("*.jpg")) == keys
        # So the second removal comes back whole: every face it restores still has its picture.
        back = restore_removed(second.removal_id, catalog=catalog, sink=sink)
        assert back.faces == 3 and all(crops.path_for(face.crop_key).exists() for face in catalog.faces())
        # The last removal to name a crop is the one that takes it.
        third = remove_face_data(config, catalog=catalog, sink=sink, person="Robin", now=now + timedelta(days=2))
        assert sorted(catalog.removal_crop_keys(third.removal_id)) == keys
        erase_removed(config, third.removal_id, catalog=catalog, sink=sink)
        assert list(crops.root.glob("*.jpg")) == [] and sink.of("faces.erased")[-1]["crops"] == 3


def test_every_face_of_a_person_is_reached_a_screen_at_a_time(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    with Catalog(config.catalog_path) as catalog:
        faces = plant(catalog, [(0, index * 0.01) for index in range(PERSON_FACES + 5)])  # near twins, one unit
        match_faces(catalog)
        sink = RecordingSink()
        person = name_face(faces[0], "Scott", catalog=catalog, sink=sink).person_id

        def screen(offset: int):
            page = build_people_view(config, catalog, query=PeopleQuery(person=person, person_faces_offset=offset)).person
            assert page is not None
            return page

        newest, oldest = screen(0), screen(PERSON_FACES)
        assert (newest.person.faces, len(newest.faces), newest.faces_offset) == (PERSON_FACES + 5, PERSON_FACES, 0)
        assert (len(oldest.faces), oldest.faces_offset) == (5, PERSON_FACES)
        # Between them the screens hold every face once, the newest first.
        shown = [face.face_id for face in newest.faces] + [face.face_id for face in oldest.faces]
        assert shown == sorted(faces, reverse=True)
        # An offset that is not a screen's start, or is past the end, lands on a whole screen that exists.
        assert screen(PERSON_FACES + 7).faces_offset == PERSON_FACES and screen(10 * PERSON_FACES).faces_offset == PERSON_FACES
        # One of the oldest faces was wrong: it is taken out from its screen, which is still there to come back to.
        wrong = oldest.faces[-1].face_id
        take_out_face(wrong, catalog=catalog, sink=sink)
        after = screen(PERSON_FACES)
        assert after.faces_offset == PERSON_FACES and wrong not in {face.face_id for face in after.faces} and len(after.faces) == 4
        # When the last screen empties, the page falls back to the one before it instead of showing nothing.
        for face in after.faces:
            take_out_face(face.face_id, catalog=catalog, sink=sink)
        assert (screen(PERSON_FACES).faces_offset, len(screen(PERSON_FACES).faces)) == (0, PERSON_FACES)
