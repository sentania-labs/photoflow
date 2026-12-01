'The faces-first People page end to end the documented contract: the real window, the real engine, a made-up library.'

from __future__ import annotations

import os
import time
from dataclasses import replace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip(
    "PySide6.QtWidgets",
    reason="the Qt runtime is unavailable (PySide6 missing, or its native libraries are)",
    exc_type=ImportError,
)

from PySide6.QtWidgets import QApplication  # noqa: E402

import synthetic_faces  # noqa: E402
from photoflow.catalog import Catalog  # noqa: E402
from photoflow.faces import PERSON_FACES, QUESTIONS_SHOWN, WHO_PAGE, match_faces, name_face  # noqa: E402
from photoflow.gui import app as gui_app  # noqa: E402
from photoflow.gui.main_window import MainWindow  # noqa: E402
from photoflow.gui.people_model import yes_words  # noqa: E402
from photoflow.providers import AiConfig  # noqa: E402

TIMEOUT = 20.0


@pytest.fixture(scope="session")
def qapp():
    application = QApplication.instance() or QApplication([])
    yield application


def pump_until(application, predicate, timeout: float = TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    application.processEvents()
    return predicate()


class Quiet:
    def emit(self, event: str, fields) -> None:
        del event, fields


class Stage:
    def __init__(self, qapp, tmp_path, *, faces: int = 900, seed: int = 8) -> None:
        self.app = qapp
        self.config = replace(
            gui_app.build_offline_config(),
            catalog_path=tmp_path / "catalog.sqlite", audit_log_dir=tmp_path / "audit", staging_root=tmp_path / "staging",
            library_root=tmp_path / "library", thumbnails_root=tmp_path / "Thumbnails", ai=AiConfig(enabled=True),
        )
        with Catalog(self.config.catalog_path) as catalog:
            self.planted = synthetic_faces.build_library(catalog, tmp_path / "library", faces=faces, seed=seed)
            match_faces(catalog)
        self.window = MainWindow(self.config, check_sessions_on_launch=False)
        self.window.resize(1280, 800)
        self.window.show()
        self.page = self.window.tab_widgets["people"]

    def done(self, action) -> None:
        """One click, and the page drawn from what came back."""
        drawn = self.page.reads_drawn
        action()
        assert pump_until(self.app, lambda: self.page.reads_drawn > drawn), "the page never drew the answer"
        self.app.processEvents()

    def named(self) -> dict[str, set[int]]:
        with Catalog.reader(self.config.catalog_path) as catalog:
            return {person.name: {face.id for face in catalog.faces(person_id=person.id)} for person in catalog.named_people()}

    def name(self, lead: int, text: str) -> None:
        self.page.select_unit(lead)
        self.page.name_edit.setText(text)
        self.done(self.page.name_button.click)

    def close(self) -> None:
        self.window.close()


def test_the_page_names_answers_dismisses_and_undoes_through_the_real_engine_and_never_mixes_two_people(qapp, tmp_path) -> None:
    stage = Stage(qapp, tmp_path)
    page, planted = stage.page, stage.planted
    try:
        stage.done(stage.window.open_people)
        assert page.stack.currentWidget() is page.main_page and len(page.who_tiles) == WHO_PAGE
        assert page.summary.text() == f"PhotoFlow found {planted.faces:,} faces in your photos. Nobody has a name yet."
        assert page.question_cards == {} and page.name_button is None

        # The first face: the panel states the count, the button repeats it, and exactly those faces get the name.
        first = next(iter(page.who_tiles))
        page.select_unit(first)
        unit = page.selected_unit()
        assert page.unit_count.text() == f"{unit.faces} faces" and page.who_tiles[first].caption.text() == f"{unit.faces - 1} just like it"
        page.name_edit.setText("Scott")
        assert page.name_button.text() == f"This is Scott: name {unit.faces} faces"
        stage.done(page.name_button.click)
        assert stage.named() == {"Scott": set(unit.face_ids)}
        assert len({planted.identity_of[face] for face in unit.face_ids}) == 1
        assert page.bar_text.text() == f"Named {unit.faces} faces Scott." and page.undo_button.isVisibleTo(page)
        assert first not in page.who_tiles and page.selected_unit() is None and list(page.person_tiles.values())[0].title.text() == "Scott"

        # Undo puts the faces back in the grid, as the unit they were.
        stage.done(page.undo_button.click)
        assert stage.named() == {} and page.bar_text.text() == "Undone." and not page.undo_button.isVisibleTo(page)
        assert next(iter(page.who_tiles)) == first and page.who_tiles[first].caption.text() == f"{unit.faces - 1} just like it"

        # Three names, and the questions start.
        for name in ("Scott", "Maya", "Robin"):
            assert page.question_cards == {}
            stage.name(next(iter(page.who_tiles)), name)
        assert set(stage.named()) == {"Scott", "Maya", "Robin"}
        assert 0 < len(page.question_cards) <= QUESTIONS_SHOWN and page.view.questions_on and page.view.question_faces > 0
        truth = {name: planted.identity_of[next(iter(faces))] for name, faces in stage.named().items()}

        # A yes (to a card that really is that made-up person) and a no, each on the card's own number.
        card = next(card for card in page.question_cards.values() if planted.identity_of[card.unit.lead.face_id] == truth[card.unit.person_name])
        asked, about = card.unit, card.unit.person_name
        before = stage.named()[about]
        assert card.yes_button.text().endswith(str(asked.faces)) or asked.faces == 1
        stage.done(card.yes_button.click)
        assert stage.named()[about] == before | set(asked.face_ids)
        assert page.bar_text.text() == f"Added {asked.faces} face{'s' if asked.faces != 1 else ''} to {about}."
        card = next(iter(page.question_cards.values()))
        refused, about = card.unit, card.unit.person_name
        before = stage.named()
        stage.done(card.no_button.click)
        assert stage.named() == before and refused.lead.face_id not in page.question_cards
        with Catalog.reader(stage.config.catalog_path) as catalog:
            person = catalog.person_by_name(about)
            assert {(face, person.id) for face in refused.face_ids} <= catalog.not_person_pairs()

        # Dismissing hides the faces and deletes none; the Dismissed page brings them back.
        lead = next(iter(page.who_tiles))
        page.select_unit(lead)
        gone = page.selected_unit()
        stage.done(page.dismiss_button.click)
        assert page.bar_text.text().startswith(f"Dismissed {gone.faces} face") and page.dismissed_button.text() == f"Dismissed ({gone.faces})"
        assert lead not in page.who_tiles
        stage.done(page.show_dismissed_button.click)
        assert page.stack.currentWidget() is page.dismissed_page and len(page.bring_back_buttons) == 1
        stage.done(next(iter(page.bring_back_buttons.values())).click)
        assert page.bring_back_buttons == {} and page.view.totals.dismissed_faces == 0
        stage.done(page.back_to_people)
        assert lead in page.who_tiles

        # One person's page: the count box names the person and the number, and removing it can be undone.
        robin = page.view.person_named("Robin")
        stage.done(lambda: page.open_person(robin.id))
        assert page.stack.currentWidget() is page.person_page and page.view.person.photos == robin.faces
        page.remove_person_action.trigger()
        assert page.sheet.isVisibleTo(page) and page.sheet.title.text() == "Remove face data for Robin?"
        assert page.sheet.go_button.text() == f"Remove {robin.faces} faces" and page.sheet.count.text() == f"{robin.faces} faces"
        stage.done(page.sheet.go_button.click)
        assert "Robin" not in stage.named() and page.stack.currentWidget() is page.main_page
        assert page.bar_text.text() == f"Removed face data for {robin.faces} faces." and page.view.totals.faces == planted.faces - robin.faces
        stage.done(page.undo_button.click)
        assert len(stage.named()["Robin"]) == robin.faces and page.view.totals.faces == planted.faces

        # Whatever was clicked, no name ever went on two of the made-up people.
        for name, faces in stage.named().items():
            assert {planted.identity_of[face] for face in faces} == {truth[name]}, name
    finally:
        stage.close()


def test_a_question_about_several_faces_opens_to_show_them_and_the_answer_leaves_out_the_ones_clicked_out(qapp, tmp_path) -> None:
    stage = Stage(qapp, tmp_path)
    page = stage.page
    try:
        stage.done(stage.window.open_people)
        for name in ("Scott", "Maya", "Robin"):
            stage.name(next(iter(page.who_tiles)), name)
        card = next((card for card in page.question_cards.values() if card.unit.faces >= 4), None)
        assert card is not None, "no question on the page covers four or more faces"
        unit, about = card.unit, card.unit.person_name
        assert card.yes_button.text() == yes_words(unit.faces) and card.look_button is not None and str(unit.faces) in card.look_button.text()
        before = stage.named()

        # Opening it changes nothing and shows the question beside every face the Yes would cover.
        drawn = page.reads_drawn
        card.look_button.click()
        if len(unit.sample) < unit.others:
            assert pump_until(stage.app, lambda: page.reads_drawn > drawn), "the rest of the faces were never read"
        stage.app.processEvents()
        assert page.selected_unit().lead.face_id == unit.lead.face_id and stage.named() == before
        assert set(page.sample_views) == set(unit.face_ids) - {unit.lead.face_id}
        assert page.panel_yes is not None and page.panel_yes.text() == yes_words(unit.faces)
        assert page.panel_yes.isVisibleTo(page) and page.panel_no.isVisibleTo(page)
        # The question is what the panel shows; naming them as somebody else or dismissing them is one click further, and changes nothing.
        assert page.name_edit is None and page.dismiss_button is None
        page.other_button.click()
        assert page.name_edit is not None and page.dismiss_button is not None and page.panel_yes.text() == yes_words(unit.faces)
        assert about not in {button.text().strip() for button in page.pick_buttons.values()} and stage.named() == before

        # Two faces clicked out: the panel's Yes and the card's Yes both state the number left, and nothing has changed yet.
        out = sorted(page.sample_views)[:2]
        for face in out:
            page.sample_views[face].clicked.emit()
        card = page.question_cards[unit.lead.face_id]
        kept = unit.faces - len(out)
        assert page.panel_yes.text() == card.yes_button.text() == yes_words(kept, some=True)
        assert all(page.sample_views[face].taken_out for face in out) and stage.named() == before
        # Clicking one back in and out again keeps the number in step.
        page.sample_views[out[0]].clicked.emit()
        assert card.yes_button.text() == yes_words(kept + 1, some=True)
        page.sample_views[out[0]].clicked.emit()
        assert card.yes_button.text() == yes_words(kept, some=True)

        # The card's own Yes: exactly the faces left in join, and the two clicked out are with nobody and not asked about that person again.
        stage.done(card.yes_button.click)
        assert stage.named()[about] == before[about] | (set(unit.face_ids) - set(out))
        assert page.bar_text.text() == f"Added {kept} face{'s' if kept != 1 else ''} to {about}."
        with Catalog.reader(stage.config.catalog_path) as catalog:
            person = catalog.person_by_name(about)
            assert {(face, person.id) for face in out} <= catalog.not_person_pairs()
            assert all(catalog.face(face).person_id is None for face in out)
        assert page.selected_unit() is None and page.panel_yes is None

        # On a person's own page the same way in opens the faces on the People page, with the answer beside them.
        waiting = next((entry for entry in page.view.people if entry.question_faces), None)
        assert waiting is not None
        stage.done(lambda: page.open_person(waiting.id))
        card = next(iter(page.question_cards.values()))
        asked = card.unit
        before = stage.named()
        stage.done(lambda: page.look_through(asked.lead.face_id))
        assert page.stack.currentWidget() is page.main_page and page.selected_unit().lead.face_id == asked.lead.face_id
        assert page.panel_no is not None and stage.named() == before
        stage.done(page.panel_no.click)
        assert stage.named() == before
        with Catalog.reader(stage.config.catalog_path) as catalog:
            assert {(face, waiting.id) for face in asked.face_ids} <= catalog.not_person_pairs()
    finally:
        stage.close()


def test_a_persons_older_faces_are_reached_a_screen_at_a_time_and_a_wrong_one_can_be_taken_out(qapp, tmp_path) -> None:
    stage = Stage(qapp, tmp_path, faces=2500, seed=5)
    page, planted = stage.page, stage.planted
    try:
        # One made-up person named unit by unit, as the owner would over time, until they hold more faces than one screen shows.
        with Catalog(stage.config.catalog_path) as catalog:
            leads = catalog.who_leads(100_000, questions_out=False)
            sizes: dict[int, int] = {}
            for lead in leads:
                sizes[planted.identity_of[lead.face_id]] = sizes.get(planted.identity_of[lead.face_id], 0) + lead.faces
            most = max(sizes, key=sizes.get)
            assert sizes[most] > PERSON_FACES, "the planted library has nobody with more faces than one screen"
            for lead in leads:
                if planted.identity_of[lead.face_id] == most:
                    name_face(lead.face_id, "Scott", catalog=catalog, sink=Quiet())
        stage.done(stage.window.open_people)
        scott = page.view.person_named("Scott")
        assert scott.faces == sizes[most]
        stage.done(lambda: page.open_person(scott.id))
        page.faces_toggle.click()
        newest = set(page.face_views)
        assert len(newest) == PERSON_FACES and not page.newer_faces_button.isEnabled() and page.older_faces_button.isEnabled()
        assert page.newer_faces_button.toolTip() == "These are the newest faces."

        stage.done(page.older_faces_button.click)
        older = set(page.face_views)
        assert older and not older & newest and max(older) < min(newest) and page.newer_faces_button.isEnabled()
        assert page.view.person.faces_offset == PERSON_FACES

        # A wrong face on the older screen is taken out there, and the page stays on that screen.
        wrong = min(older)
        page.face_views[wrong].clicked.emit()
        stage.done(page.not_them_button.click)
        assert wrong not in stage.named()["Scott"] and len(stage.named()["Scott"]) == scott.faces - 1
        assert page.view.person.faces_offset == PERSON_FACES and wrong not in page.face_views and page.stack.currentWidget() is page.person_page

        # Every face of theirs is on one screen or another.
        seen = set(newest) | set(page.face_views)
        while page.older_faces_button is not None and page.older_faces_button.isEnabled():
            stage.done(page.older_faces_button.click)
            seen |= set(page.face_views)
        assert seen == stage.named()["Scott"]
        stage.done(page.newer_faces_button.click)
        assert page.view.person is not None and page.view.person.faces_offset < PERSON_FACES * (len(seen) // PERSON_FACES + 1)
    finally:
        stage.close()


def test_the_dismissed_list_draws_a_screenful_and_show_more_adds_the_next(qapp, tmp_path) -> None:
    """Two thousand dismissals drew two thousand cards at once and the window stopped answering: the newest first, more on request."""
    from photoflow.faces import dismiss_face
    from photoflow.gui.tabs.people import DISMISSED_PAGE

    stage = Stage(qapp, tmp_path)
    page = stage.page
    try:
        made = 0
        with Catalog(stage.config.catalog_path) as catalog:
            for (face_id,) in catalog.conn.execute("SELECT id FROM faces ORDER BY id").fetchall():
                if catalog.conn.execute("SELECT dismissal_id FROM faces WHERE id = ?", (face_id,)).fetchone()[0] is None:
                    dismiss_face(int(face_id), catalog=catalog, sink=Quiet())
                    made += 1
                if made == DISMISSED_PAGE + 20:
                    break
        assert made == DISMISSED_PAGE + 20
        stage.done(stage.window.open_people)
        stage.done(page.show_dismissed_button.click)
        assert page.stack.currentWidget() is page.dismissed_page and len(page.view.dismissed) == made
        assert len(page.bring_back_buttons) == DISMISSED_PAGE, "a screenful of cards, not one for every dismissal"
        assert page.dismissed_shown.text() == f"Showing the newest {DISMISSED_PAGE} of {made} dismissals."
        assert page.dismissed_more_button.isVisibleTo(page) and page.dismissed_more_button.text() == "Show 20 more"
        newest = [entry.id for entry in page.view.dismissed[:DISMISSED_PAGE]]
        assert list(page.bring_back_buttons) == newest

        page.dismissed_more_button.click()
        assert len(page.bring_back_buttons) == made and not page.dismissed_more_button.isVisibleTo(page)
        assert not page.dismissed_shown.isVisibleTo(page)
        assert all(button.isEnabled() for button in page.bring_back_buttons.values()), "the cards added are offered like the first ones"

        # Bringing one back draws the list again as long as it was, and a fresh visit starts from the first screenful.
        stage.done(page.bring_back_buttons[newest[0]].click)
        assert len(page.bring_back_buttons) == made - 1 and newest[0] not in page.bring_back_buttons
        stage.done(page.back_to_people)
        stage.done(page.show_dismissed_button.click)
        assert len(page.bring_back_buttons) == DISMISSED_PAGE
    finally:
        stage.close()
