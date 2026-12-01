"""The six seams between the redesign's pieces stay closed.

1. Closing the window while PhotoFlow is busy asks one short question in person words.
2. No page has a status strip, a details dock or a "Settings applied." line.
3. "Get earlier photos" is a sheet of three choices, opening on last year's book, and a
   book year is worded "April 2026 to March 2027" everywhere.
4. A person is shown by name, never by the account key: `primary` is "You" until renamed,
   and Rename changes only what the window shows.
5. The remaining banned words are gone (a visible-strings scan over every page keeps them gone).
6. Photo books fits at the smallest window width, with its button reachable.
"""
from __future__ import annotations

import os
import re
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
from PySide6.QtCore import QPoint
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QDialog,
    QLabel,
    QMessageBox,
    QProgressBar,
    QRadioButton,
    QScrollArea,
    QWidget,
)

from photoflow.cli import AccountRef, load_config
from photoflow.dashboard import SourceHealth
from photoflow.gui import main_window, names
from photoflow.gui.dialogs import STOPS_AFTER_THE_PHOTO, PromptKind, confirm_close, dialog_for, report_close_timeout
from photoflow.gui.engine import Job, JobKind
from photoflow.gui.export import ExportView
from photoflow.gui.home import EarlierPhotos, people_line
from photoflow.gui.home_status import Working, build_view
from photoflow.gui.main_window import MainWindow, doing_words
from photoflow.gui.prompts import PromptRequest
from photoflow.gui.tabs.book_year import current_book_year_words
from test_export_view import _sample_state
from test_plain_words import visible_strings
from test_qt_layer import _dashboard, _placed_facts, _run, _window_collecting_jobs, qapp  # noqa: F401
from test_settings import _sample_config, _window

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=ZoneInfo("UTC"))
TODAY = date(2026, 11, 26)

#: What must not reach a person on any page (the redesign report's vocabulary table, section 6).
#: Matched against every string a page can show, with tags stripped.
BANNED = re.compile(
    r"trusted session|\bVerify\b|audit trail|not verified|verified in iCloud|"
    r"settings applied|activity details|in the background|\bjob\b|\bsync(?:ing|hronize)?\b|\bprimary\b|"
    r"nothing needs you|needs attention|\bruns?\b",
    re.IGNORECASE,
)
#: Also banned where a photo is being copied or a person is being talked to: a file's format is not their business.
BANNED_FORMATS = re.compile(r"\bHEIC\b|\bJPEG\b", re.IGNORECASE)


@pytest.fixture(autouse=True)
def _forget_renames():
    names.load(None)
    yield
    names.load(None)


def _plain(root: QWidget) -> list[str]:
    return [re.sub(r"<[^>]+>", "", text) for text in visible_strings(root)]


def assert_no_banned(root: QWidget, where: str, *, formats: bool = False) -> None:
    pattern = re.compile(BANNED.pattern + (f"|{BANNED_FORMATS.pattern}" if formats else ""), re.IGNORECASE)
    offenders = sorted({text for text in _plain(root) if pattern.search(text)})
    assert not offenders, f"{where} shows words a person should not see: {offenders}"


# -- 1. closing -----------------------------------------------------------------------------------


def _capture_boxes(monkeypatch, press: str | None):
    """Record each QMessageBox shown instead of blocking on it, pressing the button named `press`."""
    boxes: list[dict] = []

    def fake_exec(self):
        boxes.append(
            {
                "title": self.windowTitle(),
                "text": self.text(),
                "info": self.informativeText(),
                "buttons": [button.text() for button in self.buttons()],
            }
        )
        for button in self.buttons():
            if press and button.text() == press:
                button.click()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    return boxes


def test_closing_while_working_is_one_short_question_in_person_words(qapp, monkeypatch):
    boxes = _capture_boxes(monkeypatch, "Close")
    assert confirm_close(None, "getting photos") is True
    assert boxes == [
        {
            "title": "Close PhotoFlow?",
            "text": "PhotoFlow is still getting photos.",
            "info": "Close anyway? It will finish the photo it is on first.",
            "buttons": ["Close", "Keep working"],
        }
    ]
    for box in boxes:
        assert not BANNED.search(" ".join(str(value) for value in box.values()))
    boxes.clear()
    keep = _capture_boxes(monkeypatch, "Keep working")
    assert confirm_close(None, "getting photos") is False and len(keep) == 1


def test_the_close_that_cannot_finish_yet_says_so_without_the_old_words(qapp, monkeypatch):
    boxes = _capture_boxes(monkeypatch, None)
    report_close_timeout(None, "getting photos")
    (box,) = boxes
    assert box["text"] == "PhotoFlow is still getting photos, so it can't close just yet."
    assert box["info"] == "It is finishing the photo it is on. Try closing again in a little while."
    assert not BANNED.search(" ".join(str(value) for value in box.values()))
    assert "second" not in box["info"], "no seconds, no promise about how long"


def test_the_window_asks_about_closing_with_what_it_is_doing_never_the_job_label(qapp, monkeypatch):
    window, _ = _window_collecting_jobs(qapp)
    asked: list[str] = []
    try:
        for job, words in (
            (SimpleNamespace(kind=JobKind.SYNC), "getting photos"),
            (SimpleNamespace(kind=JobKind.EXPORT), "making your photo book folder"),
            (SimpleNamespace(kind=JobKind.AUTH), "signing in"),
            (SimpleNamespace(kind=JobKind.BATCH), "working on your photos"),
        ):
            assert doing_words(job) == words
            monkeypatch.setattr(type(window.controller.engine), "current_job", property(lambda self, job=job: job))
            monkeypatch.setattr(main_window, "confirm_close", lambda parent, doing: asked.append(doing) or False)

            class _Event:
                ignored = False

                def ignore(self):
                    self.ignored = True

                def accept(self):
                    raise AssertionError("the window closed after Keep working")

            event = _Event()
            window.closeEvent(event)
            assert event.ignored
        assert asked == ["getting photos", "making your photo book folder", "signing in", "working on your photos"]
    finally:
        monkeypatch.undo()
        window.close()


def test_the_close_box_only_promises_the_photo_for_jobs_that_stop_there(qapp, monkeypatch):
    boxes = _capture_boxes(monkeypatch, None)
    for doing in ("getting photos", "making your photo book folder", "signing in", "working on your photos"):
        confirm_close(None, doing)
        report_close_timeout(None, doing)
    promised = [("the photo it is on" in box["info"]) for box in boxes]
    assert promised == [True, True, True, True, False, False, False, False]
    assert all("what it is doing" in box["info"] for box in boxes[4:])
    # And the promise follows the engine: exactly the jobs request_stop reaches get the photo wording.
    for kind in JobKind.STOPPABLE:
        assert doing_words(SimpleNamespace(kind=kind)) in STOPS_AFTER_THE_PHOTO
    for kind in (JobKind.AUTH, JobKind.BATCH, JobKind.VERIFY, JobKind.REVIEW_SET):
        assert doing_words(SimpleNamespace(kind=kind)) not in STOPS_AFTER_THE_PHOTO


@pytest.mark.parametrize("kind", ["verify", "thumbnails", "index"])
def test_closing_the_window_during_a_library_pass_returns_within_seconds(qapp, tmp_path, monkeypatch, kind) -> None:
    """A pass that used to run on for hours (and forced a force close) now ends after its file when the window closes."""
    import threading
    import time

    from photoflow.stop import stop_requested

    config = _sample_config(tmp_path)
    window, _ = _window(qapp, tmp_path, config)
    engine = window.controller.engine
    entered = threading.Event()

    def pass_over_the_library(*args, **kwargs):
        entered.set()
        deadline = time.monotonic() + 60
        while not stop_requested() and time.monotonic() < deadline:
            time.sleep(0.01)  # one file at a time, as the real passes work
        return {"verify": [], "thumbnails": SimpleNamespace(remaining=0), "index": SimpleNamespace(more=False)}[kind]

    monkeypatch.setattr(engine, {"verify": "_run_verify", "thumbnails": "_thumbnail_batch", "index": "_index_batch"}[kind], pass_over_the_library)
    monkeypatch.setattr(main_window, "confirm_close", lambda parent, doing: True)
    try:
        assert engine.submit({"verify": Job(JobKind.VERIFY, "personal"), "thumbnails": Job(JobKind.THUMBNAILS, "*"), "index": Job(JobKind.INDEX, "*")}[kind])
        assert entered.wait(10)
        started = time.monotonic()
        event = QCloseEvent()
        window.closeEvent(event)
        assert event.isAccepted(), "the close went through without the 300 second refusal"
        assert time.monotonic() - started < 10
        assert not engine._thread.is_alive(), "and the worker is joined"
    finally:
        monkeypatch.undo()
        window.hide()


def test_choosing_close_requests_the_cooperative_stop_before_the_worker_is_joined(qapp, monkeypatch):
    window, _ = _window_collecting_jobs(qapp)
    order: list[str] = []
    try:
        job = SimpleNamespace(kind=JobKind.SYNC)
        engine = window.controller.engine
        monkeypatch.setattr(type(engine), "current_job", property(lambda self: job))
        monkeypatch.setattr(main_window, "confirm_close", lambda parent, doing: True)
        monkeypatch.setattr(engine, "stop_for_close", lambda: order.append("stop"))
        monkeypatch.setattr(window.controller, "close", lambda timeout: order.append("join") or True)
        event = QCloseEvent()
        window.closeEvent(event)
        assert event.isAccepted() and order == ["stop", "join"]
        # Keep working asks for nothing.
        order.clear()
        window._closing = False
        monkeypatch.setattr(main_window, "confirm_close", lambda parent, doing: False)
        window.closeEvent(QCloseEvent())
        assert order == []
    finally:
        monkeypatch.undo()
        window.close()


# -- 2. no status strip ---------------------------------------------------------------------------


def test_no_page_has_a_status_strip_a_details_dock_or_a_settings_applied_line(qapp, tmp_path):
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    try:
        window.show()
        assert not hasattr(window, "activity") and not hasattr(window, "log_drawer")
        for page in ("home", "browser", "export", "settings"):
            window._select_tab(page)
            qapp.processEvents()
            shown = [text for text in _plain(window.tabs.currentWidget())]
            shown += [text for text in _plain(window.sidebar)]
            assert "Ready." not in shown, page
            if page != "browser":  # Photos has its own "Details" for one photo; the strip's was on the other pages
                assert "Details" not in shown, page
            assert not [text for text in shown if "Settings applied" in text or "Activity details" in text], page
        # Changing a setting says nothing in a strip: there is nowhere on the window for it.
        window.reconfigure(window.config)
        qapp.processEvents()
        assert not [text for text in _plain(window) if "Settings applied" in text]
        assert not [w for w in window.findChildren(QWidget) if w.windowTitle() == "Activity details"]
    finally:
        window.close()


def test_photo_books_keeps_its_own_progress_and_stop_and_nothing_repeats_it(qapp, tmp_path):
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    try:
        window.show()
        window._select_tab("export")
        state = replace(_sample_state(tmp_path), state="writing", writing_target="April 2026 to March 2027",
                        total_files=10, done_files=3, eta_text="about 1 min left")
        window.export.render(state)
        qapp.processEvents()
        bars = [bar for bar in window.findChildren(QProgressBar) if bar.isVisible()]
        stops = [b for b in window.findChildren(QAbstractButton) if b.isVisible() and b.text() == "Stop"]
        assert bars == [window.export.writing_progress]
        assert stops == [window.export.stop_btn]
        window.export.request_stop()  # no engine job: stays a no-op, and still nothing on the window to update
    finally:
        window.close()


def test_the_help_report_still_gets_the_recent_activity_without_a_log_dock(qapp, tmp_path):
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    try:
        window.home.log("Getting photos for Nora finished")
        assert "Getting photos for Nora finished" in window.settings_page.help.report_text()
    finally:
        window.close()


# -- 3. the earlier-photos sheet and one wording for a book year ------------------------------


def test_get_earlier_photos_is_a_sheet_of_three_cards_opening_on_last_years_book(qapp, tmp_path):
    config = replace(_sample_config(tmp_path), accounts=(
        AccountRef("primary", "a@example.invalid", tmp_path / "a"), AccountRef("Nora", "m@example.invalid", tmp_path / "m")))
    sheet = EarlierPhotos(config)
    sheet.picker.set_today(TODAY)
    sheet.show()
    qapp.processEvents()
    assert sheet.windowTitle() == "Get photos from an earlier time"
    radios = [r.text() for r in sheet.findChildren(QRadioButton)]
    assert radios == ["A photo book year", "Between two dates", "Everything in iCloud"]
    picker = sheet.picker
    # Last year's book, not the unfinished current one.
    assert picker.choice.itemText(0) == "April 2026 to March 2027"
    assert picker.choice.currentText() == "April 2025 to March 2026" and picker.year_note.text() == "Last year's book"
    assert picker.spec() == "book-year:2025" and picker.kind == "book-year"
    # It names whose photos it will get.
    assert sheet.whose.text() == "From you and Nora. Photos you already have are skipped."
    assert people_line(None) == "Photos you already have are skipped."
    # The three choices.
    picker.choose_custom(date(2026, 1, 1), date(2026, 3, 15))
    assert picker.spec() == "range:2026-01-01..2026-03-15" and picker.kind == "custom"
    picker.choose_everything()
    assert picker.spec() == "all" and "can take a day or more" in picker.all_note.text()
    # Touching a card's own control chooses that card.
    picker.choice.activated.emit(3)
    assert picker.kind == "book-year"
    picker.choose_custom(date(2026, 3, 15), date(2026, 1, 1))
    assert picker.spec() is None and not sheet.get.isEnabled()
    assert picker.summary.text() == "The end date is before the start date."


def test_the_first_run_reuses_the_same_sheet_choices(qapp, tmp_path):
    from photoflow.gui.period_picker import PeriodPicker
    from photoflow.gui.welcome import FirstRun

    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    flow = FirstRun(window.controller, _sample_config(tmp_path), window.context, today=TODAY)
    assert type(flow.picker) is PeriodPicker
    assert [r.text() for r in flow.picker.findChildren(QRadioButton)] == [
        "A photo book year", "Between two dates", "Everything in iCloud"]
    assert flow.picker.choice.currentText() == "April 2025 to March 2026"


def test_a_book_year_reads_the_same_in_the_picker_settings_and_photo_books(qapp, tmp_path):
    config = _sample_config(tmp_path)
    window, _ = _window(qapp, tmp_path, config)
    try:
        sheet = EarlierPhotos(config)
        sheet.picker.set_today(TODAY)
        in_picker = sheet.picker.choice.itemText(0)
        window.settings_page.book_year.set_today(TODAY)
        in_settings = window.settings_page.book_year.row.sub.text()
        view = ExportView(None, None)
        view.render(_sample_state(tmp_path))
        in_books = view.combo_book_year.itemText(0)
        assert in_picker == in_books == "April 2026 to March 2027"
        assert in_settings == "Now: April 2026 to March 2027"
        assert current_book_year_words(TODAY, 4, 1) == in_picker
        # A year that starts on another day keeps the days.
        assert current_book_year_words(TODAY, 1, 15) == "January 15, 2026 to January 14, 2027"
        for text in (in_picker, in_settings, in_books):
            assert not re.search(r"Book year|\bApr\b|\bMar\b|\d{4}-\d{4}", text)
    finally:
        window.close()


# -- 4. people, not account keys --------------------------------------------------------------


def test_an_account_named_primary_is_shown_as_you_with_one_casing(qapp):
    assert names.person_name("primary") == "You"
    assert names.person_name("Primary") == "You"
    assert names.person_name("Nora") == "Nora"
    assert names.possessive("You") == "your" and names.possessive("Nora") == "Nora's"


def test_home_says_you_for_primary_and_still_acts_on_the_stored_name(qapp):
    from test_home_plain import NOW as HOME_NOW

    signed_out = SourceHealth("primary", "icloud", _run(2, "primary", "download", status="needs_sign_in"), None, 1, True)
    fine = SourceHealth("Nora", "icloud", _run(3, "Nora", "download", downloaded=3), _run(3, "Nora", "download", downloaded=3), 0, False)
    view = build_view(replace(_dashboard(), sources=(signed_out, fine)), None, now=HOME_NOW)
    assert view.message.headline == "You need to sign in to iCloud again"
    assert view.message.button.label == "Sign in" and view.message.button.arg == "primary", "the job still names the account key"
    assert [tile.name for tile in view.tiles] == ["You", "Nora"]
    working = build_view(
        _dashboard(sources=(signed_out, fine)), None, now=HOME_NOW,
        working=Working(person="Nora", arrived={"primary": 3}, finished=("primary",)),
    )
    assert working.message.headline == "Getting new photos from Nora..."
    assert "Yours are done: 3 new." in working.message.detail and [t.name for t in working.tiles] == ["You", "Nora"]
    mine = build_view(_dashboard(sources=(signed_out, fine)), None, now=HOME_NOW, working=Working(person="primary"))
    assert mine.message.headline == "Getting your new photos..."
    for text in (view.message.headline, view.message.detail, working.message.detail, mine.message.headline):
        assert "primary" not in text.lower()


def test_photos_names_the_owner_the_same_way(qapp, tmp_path):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        inspector = window.tab_widgets["browser"].inspector
        inspector.show_facts(replace(_placed_facts(), account="primary"), timezone="UTC")
        assert "You (iCloud)" in inspector.fact_from.text() and "rimary" not in inspector.fact_from.text()
        inspector.show_facts(replace(_placed_facts(), account="Nora"), timezone="UTC")
        assert "Nora (iCloud)" in inspector.fact_from.text()
    finally:
        window.close()


def test_the_photos_whose_photos_choices_show_names_and_follow_a_rename_and_applied_settings(qapp, tmp_path):
    window, _ = _people_window(qapp, tmp_path)
    try:
        source = window.tab_widgets["browser"].filters.source

        def shown():
            return [(source.itemText(i), source.itemData(i)) for i in range(source.count())]

        window.tab_widgets["browser"].refresh_names()
        assert shown()[1:] == [("You", "primary"), ("Nora", "Nora"), ("Camera-card", "Camera-card")]
        window.settings_page.people.rename_person("primary", "Scott")
        assert shown()[1:] == [("Scott", "primary"), ("Nora", "Nora"), ("Camera-card", "Camera-card")], "a rename shows at once, keys kept as data"
        # Applying any setting rebuilds the list from the config: names stay mapped, never the raw key.
        window.reconfigure(window.config)
        assert shown()[1:] == [("Scott", "primary"), ("Nora", "Nora"), ("Camera-card", "Camera-card")]
        window.settings_page.people.rename_person("primary", "You")
        window.reconfigure(window.config)
        assert shown()[1:] == [("You", "primary"), ("Nora", "Nora"), ("Camera-card", "Camera-card")]
        assert "primary" not in [text for text, _ in shown()]
    finally:
        window.close()


def _people_window(qapp, tmp_path):
    base = _sample_config(tmp_path)
    config = replace(base, accounts=(
        AccountRef("primary", "first.person@example.invalid", tmp_path / "s" / "primary"),
        AccountRef("Nora", "nora.person@example.invalid", tmp_path / "s" / "nora"),
    ))
    window, config_file = _window(qapp, tmp_path, config)
    return window, config_file


def test_whose_photos_shows_you_and_offers_rename_that_changes_only_the_shown_name(qapp, tmp_path):
    window, config_file = _people_window(qapp, tmp_path)
    try:
        people = window.settings_page.people
        assert people._rows["primary"].name_lbl.text() == "You"
        assert people._rows["Nora"].name_lbl.text() == "Nora"
        assert all(row.rename_btn.text() == "Rename" for row in people._rows.values())

        before = config_file.read_text()
        assert people.rename_person("primary", "  Scott  ") == "Scott"
        # Every screen draws the new name; the settings file and the catalog key are untouched.
        assert people._rows["primary"].name_lbl.text() == "Scott" and "primary" in people._rows
        assert config_file.read_text() == before
        assert [a.name for a in load_config(config_file).accounts] == ["primary", "Nora"]
        assert names.person_name("primary") == "Scott"
        view = build_view(
            replace(_dashboard(), sources=(SourceHealth("primary", "icloud", _run(2, "primary", "download", status="needs_sign_in"), None, 1, True),)),
            None, now=NOW)
        assert view.message.headline == "Scott needs to sign in to iCloud again" and view.message.button.arg == "primary"
        assert window.home.view is not None

        # It is remembered: a fresh window on the same settings shows the same name.
        names.load(None)
        assert names.person_name("primary") == "You"
        names.load(window.config)
        assert names.person_name("primary") == "Scott"

        # Typing back what it would have been anyway forgets the rename.
        people.rename_person("primary", "You")
        names.load(window.config)
        assert names.person_name("primary") == "You"
    finally:
        window.close()


def test_rename_refuses_an_empty_a_long_or_a_taken_name(qapp, tmp_path):
    window, _ = _people_window(qapp, tmp_path)
    try:
        people = window.settings_page.people
        for bad, why in (("", "Type a name."), ("   ", "Type a name."), ("x" * 41, "That name is too long."),
                         ("nora", "Someone is already called nora."), ("you", "Someone is already called you.")):
            if bad == "you":
                with pytest.raises(names.RenameError):  # "primary" is You, and Nora may not take it
                    people.rename_person("Nora", bad)
                continue
            with pytest.raises(names.RenameError, match=re.escape(why)):
                people.rename_person("primary", bad)
        assert names.person_name("primary") == "You" and names.person_name("Nora") == "Nora"
    finally:
        window.close()


def test_the_rename_button_asks_for_a_name_and_keeps_asking_after_a_refusal(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QInputDialog

    window, _ = _people_window(qapp, tmp_path)
    try:
        people = window.settings_page.people
        answers = iter([("Nora", True), ("Dad", True)])
        monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: next(answers))
        told: list[str] = []
        monkeypatch.setattr(QMessageBox, "information", lambda parent, title, text: told.append(text))
        people._rows["primary"].rename_btn.click()
        assert told == ["Someone is already called Nora."]
        assert people._rows["primary"].name_lbl.text() == "Dad"
        monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: ("", False))
        people._rows["primary"].rename_btn.click()
        assert people._rows["primary"].name_lbl.text() == "Dad", "cancel changes nothing"
    finally:
        window.close()


def test_the_sign_in_sheet_names_the_person_not_the_account_key(qapp):
    sheet = dialog_for(PromptRequest(PromptKind.CODE, "primary"))
    assert sheet._acct_name.text() == "You"
    assert sheet._code_prompt_title.text() == "Enter the code Apple sent to your devices."
    sheet = dialog_for(PromptRequest(PromptKind.CODE, "Nora"))
    assert sheet._code_prompt_title.text() == "Enter the code Apple sent to Nora's devices."


# -- 5. the remaining banned words -------------------------------------------------------------


def test_the_sign_in_sheet_has_no_trusted_session_verify_or_long_code_explanation(qapp):
    from photoflow.gui.dialogs import SignInState

    for kind, account in ((PromptKind.PASSWORD, "Nora"), (PromptKind.CODE, "Nora"), (PromptKind.CODE, "primary")):
        sheet = dialog_for(PromptRequest(kind, account))
        sheet.show()
        for state in (SignInState.PASSWORD, SignInState.CODE, SignInState.CHECKING, SignInState.WRONG_CODE,
                      SignInState.SIGNED_IN, SignInState.FAILED):
            sheet.set_state(state)
            assert_no_banned(sheet, f"the sign-in sheet, {state}", formats=True)
        for failure in ("rejected", "auth_failed", "other"):
            sheet.show_failed(failure, "password was wrong")
            assert_no_banned(sheet, f"the sign-in sheet, failed ({failure})")
        sheet.set_state(SignInState.CODE)
        assert sheet._action_button.text() == "Continue"
        assert sheet._paste_hint.text() == "Paste works too."
        assert not hasattr(sheet, "_code_prompt_sub"), "the three-sentence code explanation is gone"
        sheet.set_state(SignInState.PASSWORD)
        assert sheet._action_button.text() == "Continue"
        sheet.hide()


def test_signed_in_says_the_person_is_ready_without_trusted_or_sync(qapp):
    from photoflow.gui.dialogs import SignInState

    sheet = dialog_for(PromptRequest(PromptKind.CODE, "Nora"))
    sheet.show_signed_in()
    assert sheet._signed_in_banner.text() == "<b>Signed in.</b> PhotoFlow can get photos for Nora now."
    owner = dialog_for(PromptRequest(PromptKind.CODE, "primary"))
    owner.set_state(SignInState.SIGNED_IN)
    assert owner._signed_in_banner.text() == "<b>Signed in.</b> PhotoFlow can get photos for you now."


def test_photo_books_progress_never_mentions_heic_or_jpeg(qapp, tmp_path):
    view = ExportView(None, None)
    view.show()
    state = replace(_sample_state(tmp_path), state="writing", writing_target="April 2026 to March 2027",
                    total_files=10, done_files=3, current_file="IMG_1.HEIC", eta_text="about 1 min left")
    view.render(state)
    assert view.writing_file_label.text() == "Copying your photos. You can keep using your computer."
    view._on_audit("export.file", {"source_path": "/x/IMG_2.HEIC", "conversion": "heic_to_jpeg", "outcome": "written"})
    assert view.writing_file_label.text() == "Copying your photos. You can keep using your computer."
    assert_no_banned(view.page_writing, "Photo books, writing", formats=True)


def test_the_photo_panel_never_says_not_verified_or_in_icloud(qapp):
    window, _ = _window_collecting_jobs(qapp)
    try:
        window._select_tab("browser")
        inspector = window.tab_widgets["browser"].inspector
        for status in ("present", "absent", "unavailable", "unknown", None):
            inspector.show_facts(replace(_placed_facts(), cloud_status=status), timezone="UTC")
            assert_no_banned(inspector, f"the photo panel ({status})")
            assert "In iCloud" not in " ".join(_plain(inspector))
        inspector.show_facts(replace(_placed_facts(), cloud_status="absent"), timezone="UTC")
        assert inspector.fact_icloud.isVisibleTo(inspector) and "Only on this computer" in inspector.fact_icloud.text()
        inspector.show_facts(replace(_placed_facts(), cloud_status="present"), timezone="UTC")
        assert not inspector.fact_icloud.isVisibleTo(inspector)
    finally:
        window.close()


def test_no_page_shows_a_banned_word(qapp, tmp_path, monkeypatch):
    """The scan that keeps the seams closed: every string every page can show, against the banned list."""
    from photoflow.gui.tabs import LaunchContext

    config = replace(_sample_config(tmp_path), accounts=(
        AccountRef("primary", "first.person@example.invalid", tmp_path / "s" / "primary"),
        AccountRef("Nora", "nora.person@example.invalid", tmp_path / "s" / "nora"),
    ))
    window, _ = _window(qapp, tmp_path, config)
    try:
        window.show()
        window.home.render(_dashboard(sources=(
            SourceHealth("primary", "icloud", _run(2, "primary", "download", status="needs_sign_in"), None, 1, True),
            SourceHealth("Nora", "icloud", _run(3, "Nora", "download", downloaded=3), _run(3, "Nora", "download", downloaded=3), 0, False),
        ), held_by_reason={"low": 3}))
        window._select_tab("home")
        assert_no_banned(window.home, "Home", formats=True)
        assert_no_banned(window.sidebar, "the sidebar")

        window._select_tab("browser")
        assert_no_banned(window.tab_widgets["browser"], "Photos")

        window._select_tab("export")
        state = _sample_state(tmp_path)
        for name, extra in (("normal", {}), ("writing", {"writing_target": "April 2026 to March 2027", "total_files": 10,
                                                         "done_files": 3, "current_file": "IMG_1.HEIC"}),
                            ("done", {"done_message": "10 photos copied."}), ("empty", {}),
                            ("folder_error", {"root_error": "The photo book folder cannot be used right now."})):
            window.export.render(replace(state, state=name, **extra))
            assert_no_banned(window.export, f"Photo books, {name}", formats=True)

        # Settings: the main page, Help and About (Advanced is where the technical words live).
        window._select_tab("settings")
        for page in ("main", "help", "about"):
            window.settings_page.show_page(page)
            qapp.processEvents()
            visible = [text for text in _plain(window.settings_page) if not text.startswith("photoflow bundles third-party")]
            visible = [text for text in visible if not text.startswith("Like IMG_")]  # an example file name
            offenders = sorted({text for text in visible if BANNED.search(text)})
            assert not offenders, f"Settings, {page} shows banned words: {offenders}"

        # First run, every step, and the sheets and boxes reached from the pages.
        from photoflow.gui.welcome import FirstRun

        flow = FirstRun(window.controller, config, LaunchContext(config_path=tmp_path / "config.toml"), today=TODAY)
        for step in range(3):
            flow.show_step(step)
            assert_no_banned(flow, f"first run, step {step + 1}", formats=True)
        sheet = EarlierPhotos(config)
        assert_no_banned(sheet, "Get earlier photos")
        boxes = _capture_boxes(monkeypatch, None)
        confirm_close(None, doing_words(SimpleNamespace(kind=JobKind.SYNC)))
        report_close_timeout(None, doing_words(SimpleNamespace(kind=JobKind.SYNC)))
        assert len(boxes) == 2
        for box in boxes:
            assert not BANNED.search(" ".join(str(value) for value in box.values()))
    finally:
        window.close()


# -- 6. Photo books at the smallest window ----------------------------------------------------


@pytest.mark.parametrize("width", [800, 900, 1000])
def test_photo_books_fits_and_its_button_is_reachable_at_every_width(qapp, tmp_path, width):
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    try:
        window.resize(width, 600)
        window.show()
        window._select_tab("export")
        # A strip of photos is the widest thing on the page, so give it a full row of real pictures.
        from PySide6.QtGui import QColor, QPixmap

        view = window.export
        view.render(_sample_state(tmp_path))
        tiles = []
        for index in range(8):
            tile = QLabel()
            pixmap = QPixmap(88, 66)
            pixmap.fill(QColor(40 + index * 20, 120, 160))
            tile.setPixmap(pixmap)
            tile.setFixedSize(88, 66)
            tiles.append(tile)
        view.thumb_host.set_tiles(tiles)
        view.thumb_host.show()
        for _ in range(5):
            qapp.processEvents()
        assert window.width() == width
        scroll = view.findChild(QScrollArea)
        assert view.pages.minimumSizeHint().width() <= scroll.viewport().width(), "the page needs a horizontal scrollbar"
        assert not scroll.horizontalScrollBar().isVisible()
        button = view.write_folder_btn
        right_edge = button.mapTo(view, QPoint(button.width(), 0)).x()
        assert button.isVisible() and right_edge <= view.width(), f"the button is cut off at {right_edge} of {view.width()}"
        shown = [tile for tile in tiles if tile.isVisibleTo(view.thumb_host)]
        assert 1 <= len(shown) <= 8
        if width == 800:
            assert len(shown) < 8, "a narrow window shows fewer photos instead of widening the page"
    finally:
        window.close()
