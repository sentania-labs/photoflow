"""Tests for Settings on one page: the five groups, Advanced, Help and About.

Verifies that every setting is changed and saved from the new page, that a change
is saved as it is made and only when it is valid, that the risky steps are still
previewed, that the words on the page are the person's own, and that the help
report holds nothing that could sign someone in. Uses synthetic sample data only.
"""

from __future__ import annotations

import io
import os
import re
import time
from dataclasses import replace
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
)

from photoflow.cli import AccountRef, Config, LocalSourceRef, PeriodConfig, load_config
from photoflow.gui.folders import MoveLibraryDialog, validate_path
from photoflow.gui.main_window import MainWindow
from photoflow.gui.settings import WIDE_AT
from photoflow.gui.sources import AddFolderDialog, AddICloudAccountDialog
from photoflow.gui.theme import apply_theme


@pytest.fixture(scope="session")
def qapp():
    """One QApplication for the session. Qt does not allow two."""
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _delete_windows_after_each_test(qapp, monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    """A closed window is only hidden. Left alive it is restyled by every later
    theme change, which makes the rest of the file slower with each test."""
    yield
    for widget in QApplication.topLevelWidgets():
        widget.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _sample_config(tmp_path: Path) -> Config:
    lib = tmp_path / "PhotoFlow" / "Library"
    stg = tmp_path / "PhotoFlow" / "Downloads"
    cat = tmp_path / "PhotoFlow" / "photoflow.sqlite"
    logs = tmp_path / "PhotoFlow" / "logs"
    sessions = tmp_path / "PhotoFlow" / "sessions"
    camera = tmp_path / "DCIM"

    for p in (lib, stg, logs, sessions, camera):
        p.mkdir(parents=True, exist_ok=True)

    return Config(
        accounts=(
            AccountRef("Home", "home.user@example.invalid", sessions / "Home"),
            AccountRef("Studio", "studio.user@example.invalid", sessions / "Studio"),
        ),
        local_sources=(LocalSourceRef("Camera-card", camera),),
        period=PeriodConfig("America/Chicago", 4, 1, "since-last-sync"),
        staging_root=stg,
        catalog_path=cat,
        audit_log_dir=logs,
        library_root=lib,
    )


def _window(qapp, tmp_path: Path, config: Config | None):
    from photoflow.gui.config_writer import write_config_file
    from photoflow.gui.tabs import LaunchContext

    config_file = tmp_path / "config.toml"
    if config is not None:
        write_config_file(config_file, config)
    context = LaunchContext(config_path=config_file)
    window = MainWindow(config, context=context, check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    return window, config_file


def _folders_with_catalog(qapp, tmp_path: Path):
    from photoflow.catalog import Catalog

    config = _sample_config(tmp_path)
    Catalog(config.catalog_path).close()
    window, config_file = _window(qapp, tmp_path, config)
    return config, window, config_file, window.settings_page


def _answer(monkeypatch, yes: bool = True) -> list[str]:
    """Answer every two-button question the same way and record what was asked."""
    asked: list[str] = []

    def confirm(parent, title, text, yes_label, no_label):
        asked.append(text)
        return yes

    monkeypatch.setattr("photoflow.gui.settings._confirm", confirm)
    monkeypatch.setattr("photoflow.gui.sources._confirm", confirm)
    return asked


def _catalog_tables(path: Path) -> set[str]:
    import sqlite3

    with sqlite3.connect(path) as conn:
        return {row[0] for row in conn.execute("select name from sqlite_master where type = 'table'")}


def _schedule_window(qapp, tmp_path: Path, monkeypatch, installed: bool = False, period_default: str | None = None):
    from photoflow.gui.config_writer import write_config_file
    from photoflow.gui.tabs import LaunchContext
    from photoflow.gui.tabs import schedule as schedule_tab
    from photoflow.schedule import build_definition, install_task, task_xml

    config = _sample_config(tmp_path)
    if period_default is not None:
        config = replace(config, period=replace(config.period, default=period_default))
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    if installed:
        install_task(build_definition(config_path=config_file, log_dir=config.audit_log_dir), stream=io.StringIO())
    calls: list[tuple[str, object]] = []

    def fake_install(definition, stream):
        calls.append(("install", definition))
        (config.audit_log_dir / "photoflow-sync-task.xml").write_text(task_xml(definition), encoding="utf-16")
        return 0

    def fake_remove(stream):
        calls.append(("remove", None))
        return 0

    monkeypatch.setattr(schedule_tab, "install_task", fake_install)
    monkeypatch.setattr(schedule_tab, "remove_task", fake_remove)
    window = MainWindow(config, context=LaunchContext(config_path=config_file), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    return window, config_file, calls


def _settle(qapp, card, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and card._busy:
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()


# -- the page itself --------------------------------------------------------------------


def _visible_strings(widget) -> list[str]:
    """Every string a person could read on `widget`: labels, buttons, tool tips, choices, placeholders."""
    found: list[str] = []
    for child in [widget, *widget.findChildren(object)]:
        if not hasattr(child, "isWidgetType") or not child.isWidgetType():
            continue
        if isinstance(child, QPlainTextEdit):
            continue
        found.append(child.toolTip())
        found.append(child.accessibleName())
        for getter in ("text", "placeholderText", "title", "windowTitle"):
            value = getattr(child, getter, None)
            if callable(value):
                try:
                    found.append(value())
                except TypeError:
                    pass
        if isinstance(child, QComboBox):
            found.extend(child.itemText(i) for i in range(child.count()))
        if isinstance(child, QSpinBox):
            found.append(child.suffix())
    return [text for text in found if isinstance(text, str) and text.strip()]


BANNED = re.compile(r"\b(sources?|sync(?:s|ed|ing)?|staging|catalog(?:s)?|workers?|periods?|sessions?)\b", re.IGNORECASE)


def test_settings_is_five_groups_and_nothing_else(qapp, tmp_path: Path) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    try:
        page = window.settings_page
        window._select_tab("settings")
        headings = [label.text() for label in page.main.findChildren(QLabel) if label.styleSheet().startswith("font-size: 14px")]
        assert headings == ["Whose photos", "Where photos go", "New photos", "Photo books", "More"]
        buttons = {button.text() for button in page.main.findChildren(QPushButton)}
        assert not {"Apply", "Discard changes", "Discard", "Save"} & buttons
        assert {"Open", "Change...", "Remove", "Sign in", "+ Add someone's photos", "Add a folder"} <= buttons
        assert page.more.advanced.title.text() == "Advanced"
        assert page.more.help.title.text() == "Help"
        assert page.more.about.title.text() == "About PhotoFlow"
        # The sidebar no longer carries the version or the About button.
        assert not hasattr(window, "about_button") and not hasattr(window, "version_label")
    finally:
        window.close()


@pytest.mark.parametrize("name", ["main", "advanced", "help", "about", "ai"])
def test_no_banned_word_is_visible_on_any_settings_page(qapp, tmp_path: Path, name: str) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    try:
        page = window.settings_page
        widget = page.pages[name]
        if name == "about":
            widget = page.about
        bad = [text for text in _visible_strings(widget) if BANNED.search(text)]
        # The licence notice is third-party text, not ours.
        bad = [text for text in bad if widget is not page.about or text not in _visible_strings(page.licenses)]
        assert bad == []
    finally:
        window.close()


def test_the_dialogs_behind_settings_use_the_persons_words(qapp, tmp_path: Path) -> None:
    folder = AddFolderDialog(set(), [])
    account = AddICloudAccountDialog(set())
    move = MoveLibraryDialog("/old", "/new")
    for dialog in (folder, account, move):
        bad = [text for text in _visible_strings(dialog) if BANNED.search(text)]
        assert bad == [], type(dialog).__name__


def test_settings_screens_render_both_themes_and_widths(qapp, tmp_path: Path) -> None:
    for theme, width in (("light", 800), ("dark", 1000), ("light", 1280)):
        apply_theme(qapp, theme)
        window = MainWindow(_sample_config(tmp_path), check_sessions_on_launch=False)
        window.resize(width, 800)
        window.show()
        try:
            window._select_tab("settings")
            page = window.settings_page
            qapp.processEvents()
            assert window.tabs.currentIndex() == window._tab_order.index("settings")
            assert window.width() == width
            assert page._wide is (page.width() >= WIDE_AT)
            for key in ("advanced", "help", "about", "ai", "main"):
                page.show_page(key)
                qapp.processEvents()
                assert page.current_page() == key
        finally:
            apply_theme(qapp, "light")
            window.close()


def test_settings_shrunk_from_wide_goes_to_one_column_without_scrolling_sideways(qapp, tmp_path: Path) -> None:
    """A person who maximises the window and then makes it smaller must not be left scrolling sideways."""
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    try:
        window.resize(1280, 800)
        window.show()
        window._select_tab("settings")
        qapp.processEvents()
        assert window.settings_page._wide is True
        for width in (1000, window.minimumWidth()):
            window.resize(width, 800)
            qapp.processEvents()
            qapp.processEvents()
            assert window.tabs.currentWidget().horizontalScrollBar().maximum() == 0, width
    finally:
        window.close()


def test_settings_pages_draw_no_light_theme_colours_in_the_dark_theme(qapp, tmp_path: Path) -> None:
    light_greys = {0xD9DEE5, 0xEDF0F4}
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    apply_theme(qapp, "dark")
    try:
        window.resize(1100, 900)
        window.show()
        window._select_tab("settings")
        for key in ("main", "advanced", "help"):
            window.settings_page.show_page(key)
            qapp.processEvents()
            image = window.settings_page.grab().toImage()
            seen = {
                image.pixel(x, y) & 0xFFFFFF
                for x in range(0, image.width(), 3)
                for y in range(0, image.height(), 3)
            }
            assert not (seen & light_greys), key
    finally:
        apply_theme(qapp, "light")
        window.close()


def test_settings_fits_at_the_minimum_window_width(qapp, tmp_path: Path) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    try:
        assert window.minimumWidth() >= 800
        window.resize(window.minimumWidth(), 800)
        window.show()
        window._select_tab("settings")
        for key in ("main", "advanced"):
            window.settings_page.show_page(key)
            qapp.processEvents()
            scroll = window.tabs.currentWidget()
            assert scroll.horizontalScrollBar().maximum() == 0, key
    finally:
        window.close()


def test_the_old_names_for_settings_open_the_page_that_holds_them(qapp, tmp_path: Path) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    try:
        page = window.settings_page
        expected = {
            "config": "main", "folders": "main", "accounts": "main", "sources": "main", "schedule": "main",
            "book_year": "main", "bookyear": "main", "providers": "ai", "licenses": "about", "settings": "main",
        }
        for key, shown in expected.items():
            window._select_tab("home")
            window._select_tab(key)
            assert window.tabs.currentIndex() == window._tab_order.index("settings"), key
            assert page.current_page() == shown, key
            assert window.navigation["Settings"].isChecked()
        # The Home page's buttons use these names.
        window.home.navigate.emit("accounts")
        assert page.current_page() == "main"
        # Clicking Settings in the sidebar always comes back to the first page.
        page.show_page("advanced")
        window.navigation["Settings"].click()
        assert page.current_page() == "main"
        assert not window.subnav.isVisibleTo(window)
    finally:
        window.close()


def test_the_parts_of_settings_keep_the_names_other_screens_use(qapp, tmp_path: Path) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    try:
        page = window.settings_page
        assert window.tab_widgets["accounts"] is page.people
        assert window.tab_widgets["config"] is page.places
        assert window.tab_widgets["schedule"] is page.night
        assert window.tab_widgets["book_year"] is page.book_year
        assert window.tab_widgets["providers"] is page.providers
        assert window.tab_widgets["licenses"] is page.licenses
        assert window.first_run.sources_tab is page.people
    finally:
        window.close()


# -- folders: Where photos go, and Advanced ------------------------------------------------


FOLDER_KEYS = {
    "lib": "library_root",
    "stg": "staging_root",
    "exp": "export_root",
    "thm": "thumbnails_root",
    "log": "audit_log_dir",
}


@pytest.mark.parametrize("key", list(FOLDER_KEYS))
def test_every_folder_saves_as_it_is_chosen(qapp, tmp_path: Path, key: str) -> None:
    window, config_file = _window(qapp, tmp_path, _sample_config(tmp_path))
    page = window.settings_page
    try:
        chosen = tmp_path / "Chosen" / key
        chosen.mkdir(parents=True)
        assert page.set_folder(key, str(chosen))
        field = FOLDER_KEYS[key]
        assert getattr(load_config(config_file), field) == chosen
        assert getattr(window.config, field) == chosen
        assert page.folder(key) == str(chosen)
        shown = {"lib": page.places.lib_row, "exp": page.places.exp_row, "stg": page.advanced.stg_row,
                 "thm": page.advanced.thm_row, "log": page.advanced.log_row}[key]
        assert shown.sub.text() == str(chosen)
        assert page.status.text() == "Saved."
    finally:
        window.close()


def test_the_change_button_asks_where_and_saves(qapp, tmp_path: Path, monkeypatch) -> None:
    window, config_file = _window(qapp, tmp_path, _sample_config(tmp_path))
    page = window.settings_page
    chosen = tmp_path / "PicturesElsewhere"
    chosen.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(chosen))
    try:
        page.places.exp_change.click()
        assert load_config(config_file).export_root == chosen
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "")
        page.places.exp_change.click()
        assert load_config(config_file).export_root == chosen
    finally:
        window.close()


def test_the_catalog_file_picker_selects_existing_or_new_files(qapp, tmp_path: Path, monkeypatch) -> None:
    _config, window, config_file, page = _folders_with_catalog(qapp, tmp_path)
    _answer(monkeypatch)
    seen = []
    choices = [str(tmp_path / "new-catalog.sqlite"), ""]

    def choose_file(*args, **kwargs):
        seen.append(kwargs)
        return choices.pop(0), "PhotoFlow records (*.sqlite *.db)"

    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose_file)
    try:
        page.advanced.cat_change.click()
        assert load_config(config_file).catalog_path == tmp_path / "new-catalog.sqlite"
        page.advanced.cat_change.click()
        assert load_config(config_file).catalog_path == tmp_path / "new-catalog.sqlite"
        assert all(kw["options"] & QFileDialog.Option.DontConfirmOverwrite for kw in seen)
    finally:
        window.close()


@pytest.mark.parametrize(
    ("key", "make", "words"),
    [
        ("lib", lambda t, c: c.staging_root / "Inside", "can't be inside the waiting folder"),
        ("stg", lambda t, c: c.library_root / "Waiting", "can't be inside your photos folder"),
        ("exp", lambda t, c: c.library_root, "can't be the same folder"),
        ("log", lambda t, c: t / "DCIM" / "logs" / "..", None),
        ("lib", lambda t, c: t / "fake_repo", "code repository"),
        ("cat", lambda t, c: t / "records.txt", ".sqlite or .db"),
        ("lib", lambda t, c: "", "can't be empty"),
    ],
)
def test_a_folder_that_cannot_be_used_is_never_written(qapp, tmp_path: Path, key, make, words) -> None:
    config = _sample_config(tmp_path)
    (tmp_path / "fake_repo" / ".git").mkdir(parents=True)
    window, config_file = _window(qapp, tmp_path, config)
    page = window.settings_page
    try:
        before = config_file.read_text(encoding="utf-8")
        shown_before = page.folder(key)
        bad = make(tmp_path, config)
        saved = page.set_folder(key, str(bad))
        if words is None:
            return  # a path that happens to be fine; nothing to assert about the refusal
        assert saved is False
        assert words in page.status.text()
        assert page.status.property("status") == "bad"
        assert config_file.read_text(encoding="utf-8") == before
        assert page.folder(key) == shown_before
        # The messages use the person's names for the folders.
        assert not re.search(r"\b(Library|Downloads|Shutterfly|Catalog)\b", page.status.text())
    finally:
        window.close()


def test_a_refused_config_leaves_the_file_and_says_why_in_plain_words(qapp, tmp_path: Path, monkeypatch) -> None:
    window, config_file = _window(qapp, tmp_path, _sample_config(tmp_path))
    page = window.settings_page
    try:
        before = config_file.read_text(encoding="utf-8")
        inside_library = Path(window.config.library_root) / "Cards"
        inside_library.mkdir()
        new_config = replace(window.config, local_sources=(*window.config.local_sources, LocalSourceRef("Inside", inside_library)))
        assert page.commit(new_config) is False
        assert config_file.read_text(encoding="utf-8") == before
        assert page.status.text().startswith("Not saved")
        assert "overlap" in page.status.text() and "library_root" not in page.status.text()
        assert "library_root" in page.status.toolTip()
        assert page.status.property("status") == "bad"
    finally:
        window.close()


def test_a_folder_change_with_no_settings_yet_writes_nothing(qapp, tmp_path: Path) -> None:
    window, config_file = _window(qapp, tmp_path, None)
    page = window.settings_page
    try:
        chosen = tmp_path / "Mine"
        chosen.mkdir()
        assert page.set_folder("lib", str(chosen))
        assert not config_file.exists()
        assert page.folder("lib") == str(chosen)
        assert page.pending_folders()["lib"] == str(chosen)
    finally:
        window.close()


def test_the_library_move_is_previewed_and_declining_changes_nothing(qapp, tmp_path: Path, monkeypatch) -> None:
    config = _sample_config(tmp_path)
    (config.library_root / "2025").mkdir()
    (config.library_root / "2025" / "IMG_1.jpg").write_bytes(b"x")
    window, config_file = _window(qapp, tmp_path, config)
    page = window.settings_page
    shown: list[tuple[str, str]] = []
    new_library = tmp_path / "NewLibrary"
    new_library.mkdir()
    try:
        monkeypatch.setattr(MoveLibraryDialog, "exec", lambda dlg: shown.append((dlg.windowTitle(), dlg.findChild(QLabel, "").text() if False else "")) or QDialog.DialogCode.Rejected)
        before = config_file.read_text(encoding="utf-8")
        assert page.set_folder("lib", str(new_library)) is False
        assert shown and shown[0][0] == "Use a different folder for new photos"
        assert config_file.read_text(encoding="utf-8") == before
        assert window.config.library_root == config.library_root

        monkeypatch.setattr(MoveLibraryDialog, "exec", lambda dlg: QDialog.DialogCode.Accepted)
        assert page.set_folder("lib", str(new_library)) is True
        assert load_config(config_file).library_root == new_library
        assert (config.library_root / "2025" / "IMG_1.jpg").exists()
    finally:
        window.close()


def test_the_waiting_folder_with_photos_in_it_asks_first(qapp, tmp_path: Path, monkeypatch) -> None:
    config = _sample_config(tmp_path)
    (config.staging_root / "IMG_0001.JPG").write_bytes(b"x")
    window, config_file = _window(qapp, tmp_path, config)
    page = window.settings_page
    new_waiting = tmp_path / "NewWaiting"
    new_waiting.mkdir()
    try:
        asked = _answer(monkeypatch, yes=False)
        before = config_file.read_text(encoding="utf-8")
        assert page.set_folder("stg", str(new_waiting)) is False
        assert asked and "stay at" in asked[0] and "will not move them" in asked[0]
        assert config_file.read_text(encoding="utf-8") == before
        assert (config.staging_root / "IMG_0001.JPG").exists()
        assert window.config.staging_root == config.staging_root

        _answer(monkeypatch, yes=True)
        assert page.set_folder("stg", str(new_waiting)) is True
        assert load_config(config_file).staging_root == new_waiting
    finally:
        window.close()


def test_changing_the_waiting_folder_alone_never_moves_a_library_the_file_left_unnamed(qapp, tmp_path: Path) -> None:
    from photoflow.gui.config_writer import write_config_file
    from photoflow.gui.tabs import LaunchContext

    config = _sample_config(tmp_path)
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    lines = [ln for ln in config_file.read_text(encoding="utf-8").splitlines() if not ln.startswith("library_root")]
    config_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    loaded = load_config(config_file)
    assert loaded.library_root == config.staging_root.parent / "library"
    loaded.library_root.mkdir(parents=True, exist_ok=True)
    window = MainWindow(loaded, context=LaunchContext(config_path=config_file), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        elsewhere = tmp_path / "elsewhere" / "Downloads"
        elsewhere.mkdir(parents=True)
        assert window.settings_page.set_folder("stg", str(elsewhere))
        reloaded = load_config(config_file)
        assert reloaded.staging_root == elsewhere
        assert reloaded.library_root == loaded.library_root
        assert window.config.library_root == loaded.library_root
    finally:
        window.close()


def test_moving_the_waiting_folder_or_records_keeps_the_photo_book_and_thumbnail_folders_where_they_were(
    qapp, tmp_path: Path, monkeypatch
) -> None:
    config, window, config_file, page = _folders_with_catalog(qapp, tmp_path)
    assert config.export_root is None and config.thumbnails_root is None
    book = page.folder("exp")
    thumbs = page.folder("thm")
    _answer(monkeypatch)
    try:
        elsewhere = tmp_path / "elsewhere" / "Downloads"
        elsewhere.mkdir(parents=True)
        assert page.set_folder("stg", str(elsewhere))
        assert page.folder("exp") == book
        assert str(load_config(config_file).export_root) == book

        new_catalog = tmp_path / "elsewhere" / "photoflow.sqlite"
        assert page.set_folder("cat", str(new_catalog))
        assert page.folder("thm") == thumbs
        assert str(load_config(config_file).thumbnails_root) == thumbs
    finally:
        window.close()


def test_changing_the_records_to_a_missing_path_copies_the_current_ones_on_confirm(qapp, tmp_path: Path, monkeypatch) -> None:
    config, window, config_file, page = _folders_with_catalog(qapp, tmp_path)
    asked = _answer(monkeypatch)
    try:
        new_catalog = tmp_path / "Elsewhere" / "photoflow.sqlite"
        assert page.set_folder("cat", str(new_catalog))
        assert asked and "Copy the current records" in asked[0]
        assert _catalog_tables(new_catalog) == _catalog_tables(config.catalog_path) != set()
        assert load_config(config_file).catalog_path == new_catalog
        assert window.config.catalog_path == new_catalog
    finally:
        window.close()


def test_declining_the_records_change_applies_nothing_and_copies_nothing(qapp, tmp_path: Path, monkeypatch) -> None:
    config, window, config_file, page = _folders_with_catalog(qapp, tmp_path)
    _answer(monkeypatch, yes=False)
    try:
        before = config_file.read_text(encoding="utf-8")
        new_catalog = tmp_path / "Elsewhere" / "photoflow.sqlite"
        assert page.set_folder("cat", str(new_catalog)) is False
        assert not new_catalog.exists()
        assert config_file.read_text(encoding="utf-8") == before
        assert window.config.catalog_path == config.catalog_path
    finally:
        window.close()


def test_pointing_the_records_at_an_existing_file_asks_and_does_not_copy(qapp, tmp_path: Path, monkeypatch) -> None:
    from photoflow.catalog import Catalog

    _config, window, config_file, page = _folders_with_catalog(qapp, tmp_path)
    other = tmp_path / "Other" / "other.sqlite"
    other.parent.mkdir()
    Catalog(other).close()
    before = other.read_bytes()
    asked = _answer(monkeypatch)
    try:
        assert page.set_folder("cat", str(other))
        assert asked and "records already at" in asked[0]
        assert other.read_bytes() == before
        assert load_config(config_file).catalog_path == other
    finally:
        window.close()


def test_a_records_change_with_nothing_to_preserve_does_not_ask(qapp, tmp_path: Path, monkeypatch) -> None:
    config = _sample_config(tmp_path)
    window, config_file = _window(qapp, tmp_path, config)
    page = window.settings_page
    monkeypatch.setattr("photoflow.gui.settings._confirm", lambda *a, **k: pytest.fail("nothing to preserve"))
    try:
        for leftover in config.catalog_path.parent.glob(config.catalog_path.name + "*"):
            leftover.unlink()
        new_catalog = tmp_path / "Elsewhere" / "photoflow.sqlite"
        assert page.set_folder("cat", str(new_catalog))
        assert load_config(config_file).catalog_path == new_catalog
    finally:
        window.close()


def test_a_records_change_stops_if_a_job_starts_during_the_question(qapp, tmp_path: Path, monkeypatch) -> None:
    from photoflow.gui.engine import Job, JobKind

    config, window, config_file, page = _folders_with_catalog(qapp, tmp_path)
    new_catalog = tmp_path / "Elsewhere" / "photoflow.sqlite"

    def question_and_become_busy(parent, title, text, yes, no):
        window.controller.engine._current = Job(JobKind.VERIFY, account="Home")
        return True

    monkeypatch.setattr("photoflow.gui.settings._confirm", question_and_become_busy)
    try:
        assert page.set_folder("cat", str(new_catalog)) is False
        assert not new_catalog.exists()
        assert load_config(config_file).catalog_path == config.catalog_path
        assert window.config.catalog_path == config.catalog_path
        assert page.status.text() == "Checking your photos right now. Try that again in a moment."
    finally:
        window.controller.engine._current = None
        window.close()


def test_nothing_is_saved_while_a_writing_job_runs_and_the_controls_go_back(qapp, tmp_path: Path) -> None:
    from photoflow.gui.engine import Job, JobKind

    config = _sample_config(tmp_path)
    window, config_file = _window(qapp, tmp_path, config)
    page = window.settings_page
    engine = window.controller.engine
    try:
        engine._current = Job(JobKind.SYNC, account="Home")
        window.controller.job_started.emit(engine._current)
        new_downloads = tmp_path / "OtherDownloads"
        new_downloads.mkdir()
        assert page.set_folder("stg", str(new_downloads)) is False
        assert page.status.text() == "Checking for new photos right now. Try that again in a moment."
        assert load_config(config_file).staging_root == config.staging_root
        assert page.advanced.stg_row.sub.text() == str(config.staging_root)

        # A simple choice is refused the same way and the control returns to what is in force.
        page.advanced.speed.setCurrentIndex(3)
        page.advanced.speed.activated.emit(3)
        assert page.advanced.speed.currentData() == 2
        assert load_config(config_file).download_workers == 2

        engine._current = None
        window.controller.idle_changed.emit(True)
        assert page.set_folder("stg", str(new_downloads)) is True
    finally:
        engine._current = None
        window.close()


@pytest.mark.parametrize("kind", ["thumbnails", "index", "dashboard"])
def test_settings_still_save_while_a_background_or_query_job_runs(qapp, tmp_path: Path, kind: str) -> None:
    from photoflow.gui.engine import Job

    config = _sample_config(tmp_path)
    window, config_file = _window(qapp, tmp_path, config)
    page = window.settings_page
    engine = window.controller.engine
    try:
        engine._current = Job(kind, account="*")
        assert window.controller.busy and not window.controller.writing
        window.controller.job_started.emit(engine._current)
        assert page.people.add_account_btn.isEnabled()
        assert all(row.remove_btn.isEnabled() for row in page.people._rows.values())

        new_logs = tmp_path / "OtherLogs"
        new_logs.mkdir()
        assert page.set_folder("log", str(new_logs))
        assert load_config(config_file).audit_log_dir == new_logs

        assert page.people._save_and_apply(replace(window.config, accounts=window.config.accounts[:1]))
        assert [a.name for a in load_config(config_file).accounts] == ["Home"]
    finally:
        engine._current = None
        window.close()


def test_the_records_move_names_the_work_that_holds_it(qapp, tmp_path: Path) -> None:
    from photoflow.gui.engine import Job, JobKind

    config, window, config_file, page = _folders_with_catalog(qapp, tmp_path)
    engine = window.controller.engine
    messages: list[str] = []
    page.say = lambda text, **kw: messages.append(text)
    try:
        engine._current = Job(JobKind.SYNC, "*")
        engine.settings_lock.acquire()
        assert page.set_folder("cat", str(tmp_path / "new-catalog.sqlite")) is False
        assert messages and "current check" in messages[-1]
        assert load_config(config_file).catalog_path == config.catalog_path
    finally:
        engine._current = None
        engine.settings_lock.release()
        window.close()


def test_a_bad_records_name_is_explained_before_the_wait(qapp, tmp_path: Path) -> None:
    config, window, config_file, page = _folders_with_catalog(qapp, tmp_path)
    engine = window.controller.engine
    messages: list[str] = []
    page.say = lambda text, **kw: messages.append(text)
    try:
        with engine._lock:
            engine._outstanding += 1
        assert page.set_folder("cat", str(tmp_path / "missing-folder" / "new-catalog.txt")) is False
        assert messages and not any("Finishing" in message for message in messages)
        assert load_config(config_file).catalog_path == config.catalog_path
        messages.clear()
        assert page.set_folder("cat", str(tmp_path / "new-catalog.sqlite")) is False
        assert messages and "queued tasks" in messages[-1]
    finally:
        engine.acknowledge_result()
        window.close()


def test_the_records_move_waits_for_undelivered_results_and_index_batches(qapp, tmp_path: Path, monkeypatch) -> None:
    from photoflow.gui.engine import Job, JobKind

    config, window, config_file, page = _folders_with_catalog(qapp, tmp_path)
    _answer(monkeypatch)
    engine = window.controller.engine
    target = tmp_path / "new-catalog.sqlite"
    try:
        with engine._lock:
            engine._outstanding += 1
        assert page.set_folder("cat", str(target)) is False
        assert not target.exists()
        engine.acknowledge_result()
        engine._current = Job(JobKind.INDEX, "*")
        assert page.set_folder("cat", str(target)) is False
        assert not target.exists()
        assert load_config(config_file).catalog_path == config.catalog_path
    finally:
        engine._current = None
        window.close()


def test_the_records_move_rejects_new_jobs_while_it_is_being_confirmed(qapp, tmp_path: Path, monkeypatch) -> None:
    from photoflow.gui.engine import Job, JobKind

    _config, window, config_file, page = _folders_with_catalog(qapp, tmp_path)
    attempts = []

    def confirm(parent, title, text, yes, no):
        attempts.append(window.controller.engine.submit(Job(JobKind.DASHBOARD, "*")))
        return True

    monkeypatch.setattr("photoflow.gui.settings._confirm", confirm)
    try:
        target = tmp_path / "new-catalog.sqlite"
        assert page.set_folder("cat", str(target))
        assert attempts == [False]
        assert load_config(config_file).catalog_path == target
        assert window.config.catalog_path == target
    finally:
        window.close()


def test_a_folder_change_keeps_the_ai_choice_stored_with_the_records(qapp, tmp_path: Path) -> None:
    from photoflow.catalog import Catalog

    config, window, _, page = _folders_with_catalog(qapp, tmp_path)
    try:
        with Catalog(config.catalog_path) as catalog:
            catalog.set_ai_enabled(True)
        new_waiting = tmp_path / "NewDownloads"
        new_waiting.mkdir()
        assert page.set_folder("stg", str(new_waiting))
        assert window.config.ai.enabled
        assert window.ai_enabled and window.people_visible
        assert page.advanced.ai_row.sub.text() == "On"
    finally:
        window.close()


def test_the_records_move_adopts_the_ai_choice_of_the_file_it_points_at(qapp, tmp_path: Path, monkeypatch) -> None:
    from photoflow.catalog import Catalog

    _config, window, _, page = _folders_with_catalog(qapp, tmp_path)
    _answer(monkeypatch)
    paths = []
    for enabled in (True, False):
        path = tmp_path / f"ai-{enabled}.sqlite"
        catalog = Catalog(path)
        catalog.set_ai_enabled(enabled)
        catalog.close()
        paths.append((enabled, path))
    try:
        for enabled, path in paths:
            assert page.set_folder("cat", str(path))
            assert window.config.catalog_path == path
            assert window.config.ai.enabled is enabled
            assert window.ai_enabled is enabled
            for key in ("people", "compare"):
                assert window.tabs.isTabVisible(window._tab_order.index(key)) is enabled
    finally:
        window.close()


def test_a_photo_book_folder_chosen_in_export_shows_on_the_page(qapp, tmp_path: Path, monkeypatch) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    page = window.settings_page
    try:
        new_waiting = tmp_path / "NewDownloads"
        new_waiting.mkdir()
        assert page.set_folder("stg", str(new_waiting))
        assert window.export.config.staging_root == new_waiting
        chosen = tmp_path / "Export2"
        chosen.mkdir()
        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(chosen))
        window.export.choose_folder()
        assert window.controller.engine._config.staging_root == new_waiting
        assert window.config.export_root == chosen
        assert page.places.exp_row.sub.text() == str(chosen)
    finally:
        window.close()


def test_the_open_buttons_open_the_folders(qapp, tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtGui import QDesktopServices

    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    page = window.settings_page
    opened: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or True)
    try:
        page.places.lib_open.click()
        page.places.exp_open.click()
        page.advanced.stg_open.click()
        assert opened == [str(window.config.library_root), page.folder("exp"), str(window.config.staging_root)]
    finally:
        window.close()


# -- file names ----------------------------------------------------------------------------


def _layout_window(qapp, tmp_path: Path):
    window, config_file = _window(qapp, tmp_path, _sample_config(tmp_path))
    jobs: list = []
    window.controller.submit = lambda job: (jobs.append(job) or True)
    return window, config_file, window.settings_page.places, jobs


def _answer_layout(places, jobs, **fields):
    """Hand the Settings sheet the worker's answer to its newest layout question."""
    from types import SimpleNamespace

    from photoflow.gui.engine import JobKind
    from photoflow.gui.library_model import LayoutResult

    job = next(job for job in reversed(jobs) if job.kind == JobKind.LAYOUT_STATE)
    payload = LayoutResult(
        folder_layout=job.layout.folder_layout or places.folder_layout(),
        name_format=job.layout.name_format or places.name_format(),
        planned=job.layout.folder_layout is not None, **fields,
    )
    places._on_job_finished(SimpleNamespace(job=job, payload=payload, ok=True))
    return payload


def _ask(monkeypatch, *, accept: bool) -> list:
    from PySide6.QtWidgets import QDialog

    from photoflow.gui.tabs import removed as removed_ui

    asked: list = []

    def ask(dialog):
        asked.append(dialog)
        return QDialog.DialogCode.Accepted if accept else QDialog.DialogCode.Rejected

    monkeypatch.setattr(removed_ui, "ask", ask)
    return asked


def test_a_file_name_or_layout_choice_is_shown_and_not_saved_until_it_is_reviewed(qapp, tmp_path: Path) -> None:
    from photoflow.naming import LAYOUT_PRESETS, NAME_PRESETS

    window, config_file, places, jobs = _layout_window(qapp, tmp_path)
    try:
        before = config_file.read_text(encoding="utf-8")
        assert places.names_row.sub.text() == "Like IMG_4821-3fa91c2e.heic"
        assert places.layout_row.sub.text() == "Like 2025\\07\\IMG_4821-3fa91c2e.heic"
        assert not places.custom_area.isVisibleTo(places) and not places.pending_area.isVisibleTo(places)
        assert [places.name_combo.itemText(i) for i in range(places.name_combo.count())][:3] == [t for t, _ in NAME_PRESETS]
        assert [places.layout_combo.itemText(i) for i in range(places.layout_combo.count())][:4] == [t for t, _ in LAYOUT_PRESETS]

        places.name_combo.setCurrentIndex(1)
        places.name_combo.activated.emit(1)
        places.layout_combo.setCurrentIndex(1)
        places.layout_combo.activated.emit(1)

        assert places.names_row.sub.text() == "Like 20250704_143209_IMG_4821.heic"
        assert places.layout_row.sub.text() == "Like 2025\\07-July\\20250704_143209_IMG_4821.heic"
        assert places.pending_area.isVisibleTo(places) and places.pending_words.text().startswith("Not applied yet.")
        assert config_file.read_text(encoding="utf-8") == before, "choosing saves nothing"
        assert window.config.name_format == "{stem}-{id}"

        places.discard_button.click()
        assert not places.pending_area.isVisibleTo(places)
        assert places.name_combo.currentIndex() == 0 and places.layout_combo.currentIndex() == 0
        assert config_file.read_text(encoding="utf-8") == before
    finally:
        window.close()


def test_review_counts_then_asks_and_only_a_yes_saves_and_starts_the_reorganize(qapp, tmp_path: Path, monkeypatch) -> None:
    from photoflow.gui.engine import JobKind
    from photoflow.gui.library_model import APPLY

    window, config_file, places, jobs = _layout_window(qapp, tmp_path)
    try:
        before = config_file.read_text(encoding="utf-8")
        places.layout_combo.setCurrentIndex(1)
        places.layout_combo.activated.emit(1)
        places.review_button.click()
        question = jobs[-1]
        assert question.kind == JobKind.LAYOUT_STATE
        assert (question.layout.folder_layout, question.layout.name_format) == ("{year}/{month}-{month_name}", "{stem}-{id}")

        asked = _ask(monkeypatch, accept=False)
        samples = (("C:/Lib/2025/07/IMG_1-aa.heic", "C:/Lib/2025/07-July/IMG_1-aa.heic"),)
        _answer_layout(places, jobs, photos=12480, videos=312, samples=samples)
        [dialog] = asked
        assert dialog.windowTitle() == "Reorganize your library?"
        assert config_file.read_text(encoding="utf-8") == before, "Cancel saves nothing and moves nothing"
        assert not any(job.kind == JobKind.LAYOUT_ACTION for job in jobs)
        assert "12,480 photos and 312 videos" in places.pending_words.text()

        _ask(monkeypatch, accept=True)
        places.review_button.click()
        _answer_layout(places, jobs, photos=12480, videos=312, samples=samples)
        saved = load_config(config_file)
        assert saved.folder_layout == "{year}/{month}-{month_name}" and window.config.folder_layout == saved.folder_layout
        assert jobs[-1].kind == JobKind.LAYOUT_ACTION and jobs[-1].layout.action == APPLY
        assert not places.pending_area.isVisibleTo(places)
    finally:
        window.close()


def test_a_change_that_moves_nothing_is_saved_without_a_question(qapp, tmp_path: Path, monkeypatch) -> None:
    window, config_file, places, jobs = _layout_window(qapp, tmp_path)
    try:
        asked = _ask(monkeypatch, accept=False)
        places.layout_combo.setCurrentIndex(2)
        places.layout_combo.activated.emit(2)
        places.review_button.click()
        _answer_layout(places, jobs)
        assert asked == [] and load_config(config_file).folder_layout == "{year}/{year}-{month}"
    finally:
        window.close()


def test_a_custom_layout_is_refused_when_unsafe_and_only_cautioned_when_odd(qapp, tmp_path: Path) -> None:
    window, config_file, places, jobs = _layout_window(qapp, tmp_path)
    try:
        before = config_file.read_text(encoding="utf-8")
        last = places.layout_combo.count() - 1
        places.layout_combo.setCurrentIndex(last)
        places.layout_combo.activated.emit(last)
        assert places.layout_custom.isVisibleTo(places)

        for bad in ("{yaer}", "..\\{year}", "C:\\x", "{year}\\"):
            places.layout_edit.setText(bad)
            places.layout_edit.textEdited.emit(bad)
            assert places.layout_row.sub.property("status") == "bad", bad
            assert not places.pending_area.isVisibleTo(places) and places.review_layout() is False
        assert config_file.read_text(encoding="utf-8") == before

        places.layout_edit.setText("{year}")
        places.layout_edit.textEdited.emit("{year}")
        assert places.layout_row.sub.property("status") is None
        assert "no month" in places.layout_caution.text() and places.pending_area.isVisibleTo(places)

        places.name_combo.setCurrentIndex(places.name_combo.count() - 1)
        places.name_combo.activated.emit(places.name_combo.count() - 1)
        places.name_edit.setText("{nope}")
        places.name_edit.textEdited.emit("{nope}")
        assert places.names_row.sub.property("status") == "bad" and places.commit_name_format() is False
        assert config_file.read_text(encoding="utf-8") == before
    finally:
        window.close()


def test_a_paused_reorganize_offers_continue_and_go_back_and_earlier_layouts_can_be_used_again(qapp, tmp_path: Path, monkeypatch) -> None:
    from photoflow.gui.engine import JobKind
    from photoflow.gui.library_model import APPLY, LayoutRequest

    window, config_file, places, jobs = _layout_window(qapp, tmp_path)
    try:
        window.show()
        window._select_tab("settings")
        qapp.processEvents()
        assert any(job.kind == JobKind.LAYOUT_STATE and job.layout == LayoutRequest() for job in jobs), "the sheet asks what is owed"
        assert not places.status_area.isVisibleTo(places) and not places.earlier_area.isVisibleTo(places)

        _answer_layout(
            places, jobs, owed=True, owed_moved=4210, owed_from=("{year}/{month}/{day}", "{date}_{time}"),
            earlier=(("{year}/{month}-{month_name}", "{stem}-{id}", "2026-03-02T10:00:00+00:00"),),
        )
        assert "paused" in places.layout_status.text() and "4,210" in places.layout_status.text()
        assert places.layout_continue.isVisibleTo(places) and places.layout_back.isVisibleTo(places)
        assert not places.layout_stop.isVisibleTo(places)
        [again] = places.earlier_buttons

        places.layout_continue.click()
        assert jobs[-1].kind == JobKind.LAYOUT_ACTION and jobs[-1].layout.action == APPLY

        places.layout_back.click()
        assert (jobs[-1].layout.folder_layout, jobs[-1].layout.name_format) == ("{year}/{month}/{day}", "{date}_{time}")

        again.click()
        assert (jobs[-1].layout.folder_layout, jobs[-1].layout.name_format) == ("{year}/{month}-{month_name}", "{stem}-{id}")
        assert places.layout_combo.currentIndex() == 1
    finally:
        window.close()


def test_a_running_reorganize_shows_how_far_it_is_and_locks_the_choices(qapp, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind
    from photoflow.gui.library_model import APPLY, LayoutRequest, LayoutResult

    window, config_file, places, jobs = _layout_window(qapp, tmp_path)
    try:
        window.show()
        window._select_tab("settings")
        qapp.processEvents()
        job = Job(JobKind.LAYOUT_ACTION, EVERY_SOURCE, layout=LayoutRequest(action=APPLY))
        places._on_job_started(job)
        assert places.layout_stop.isVisibleTo(places) and not places.layout_combo.isEnabled()
        places._on_audit("reorganize.progress", {"done": 4200, "planned": 12792})
        assert places.layout_status.text() == "Reorganizing your folders: 4,200 of 12,792 moved."

        done = LayoutResult(action=APPLY, moved=12792, folders_left=("C:/Lib/2025/03",))
        places._on_job_finished(SimpleNamespace(job=job, payload=done, ok=True))
        assert not places.status_area.isVisibleTo(places) and places.layout_combo.isEnabled()
    finally:
        window.close()


def test_the_words_for_a_reorganize() -> None:
    from photoflow.gui import library_model
    from photoflow.gui.library_model import LayoutResult

    plan = LayoutResult(planned=True, photos=12480, videos=312, samples=(("a/2025/07/x.heic", "a/2025/07-July/x.heic"),))
    title, body, action = library_model.layout_confirmation(plan, synced=True)
    assert title == "Reorganize your library?" and action == "Move 12,792 files"
    assert body.startswith("12,480 photos and 312 videos will move to new folders.")
    assert "a/2025/07/x.heic\na/2025/07-July/x.heic" in body and "OneDrive will sync all 12,792 moves" in body
    assert "OneDrive" not in library_model.layout_confirmation(plan, synced=False)[1]
    assert library_model.in_synced_folder("C:\\Users\\You\\OneDrive\\Pictures") and not library_model.in_synced_folder("D:\\Photos")
    assert library_model.layout_pending_words(plan) == (
        "Applying this moves 12,480 photos and 312 videos into new folders. Nothing changes until you review it."
    )
    assert library_model.layout_pending_words(LayoutResult(planned=True)) == "No photo has to move for this."
    assert library_model.layout_result_words(LayoutResult(moved=3, folders_left=("x",))) == (
        "Your library is reorganized. 3 files moved. 1 old folder still holds files that are not photos or videos, "
        "so it was left in place."
    )
    assert library_model.layout_result_words(LayoutResult(moved=2, stopped=True)) == "Reorganizing is paused. 2 files moved so far."
    assert "could not be moved" in library_model.layout_result_words(LayoutResult(moved=2, failed=1))


# -- the nightly check, the book year, and Advanced ----------------------------------------


def test_the_nightly_check_reads_the_installed_task(qapp, tmp_path: Path, monkeypatch) -> None:
    window, _, calls = _schedule_window(qapp, tmp_path, monkeypatch, installed=True)
    try:
        card = window.settings_page.night
        assert card.enabled.isChecked()
        assert card.chosen() == (True, "02:00")
        assert card.start.isEnabled()
        assert calls == []
        # The Home page's schedule button lands here.
        window.navigation["Home"].click()
        window.home.navigate.emit("schedule")
        assert window.tabs.currentIndex() == window._tab_order.index("settings")
    finally:
        window.close()


def test_the_nightly_check_switch_and_time_change_the_task_as_they_are_changed(qapp, tmp_path: Path, monkeypatch) -> None:
    window, config_file, calls = _schedule_window(qapp, tmp_path, monkeypatch)
    card = window.settings_page.night
    try:
        assert not card.enabled.isChecked()
        assert not card.start.isEnabled()
        card.enabled.setChecked(True)
        _settle(qapp, card)
        assert [kind for kind, _ in calls] == ["install"]
        assert calls[0][1].start_time == "02:00" and calls[0][1].every_hours is None
        assert card.enabled.isChecked() and card.start.isEnabled()

        card.start.setCurrentIndex(card.start.findData("03:30"))
        card.start.activated.emit(card.start.currentIndex())
        _settle(qapp, card)
        assert [kind for kind, _ in calls] == ["install", "install"]
        assert calls[1][1].start_time == "03:30"
        assert card.chosen() == (True, "03:30")
        assert window.settings_page.status.text() == "Saved."

        card.enabled.setChecked(False)
        _settle(qapp, card)
        assert [kind for kind, _ in calls] == ["install", "install", "remove"]
        assert not (window.config.audit_log_dir / "photoflow-sync-task.xml").exists()
        assert not card.enabled.isChecked() and not card.start.isEnabled()
        assert load_config(config_file).period.default == "since-last-sync"
    finally:
        window.close()


def test_moving_the_nightly_check_keeps_an_existing_repeat(qapp, tmp_path: Path, monkeypatch) -> None:
    import io as _io

    from photoflow.gui.config_writer import write_config_file
    from photoflow.schedule import build_definition, install_task

    config = _sample_config(tmp_path)
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    install_task(build_definition(config_path=config_file, log_dir=config.audit_log_dir, every=6), stream=_io.StringIO())
    window, _, calls = _schedule_window(qapp, tmp_path, monkeypatch)
    card = window.settings_page.night
    try:
        card.start.setCurrentIndex(card.start.findData("04:00"))
        card.start.activated.emit(card.start.currentIndex())
        _settle(qapp, card)
        assert calls and calls[-1][1].every_hours == 6 and calls[-1][1].start_time == "04:00"
    finally:
        window.close()


def test_a_failed_nightly_change_is_explained_logged_and_undone(qapp, tmp_path: Path, monkeypatch) -> None:
    from photoflow.gui.tabs import schedule as schedule_tab

    window, _, _calls = _schedule_window(qapp, tmp_path, monkeypatch)
    card = window.settings_page.night
    monkeypatch.setattr(schedule_tab, "install_task", lambda definition, stream: (stream.write("denied"), 1)[1])
    try:
        card.enabled.setChecked(True)
        _settle(qapp, card)
        assert not card.enabled.isChecked()
        assert "could not be changed" in window.settings_page.status.text()
        assert window.settings_page.status.toolTip() == "denied"
        assert any("could not be changed" in line for line in window.home.log_lines)
    finally:
        window.close()


@pytest.mark.parametrize(
    ("spec", "words"),
    [("book-year:2025", "Book year 2025"), ("2025-04", "April 2025")],
)
def test_a_nonstandard_coverage_is_shown_as_its_own_choice_and_kept(qapp, tmp_path: Path, monkeypatch, spec, words) -> None:
    window, config_file, _ = _schedule_window(qapp, tmp_path, monkeypatch, period_default=spec)
    advanced = window.settings_page.advanced
    try:
        assert advanced.coverage.count() == 3
        assert advanced.coverage.currentText() == words
        assert advanced.coverage.currentData() == spec
        window.settings_page.set_folder("log", str(tmp_path / "L"))  # an unrelated save keeps the choice
        assert load_config(config_file).period.default == spec
    finally:
        window.close()


def test_what_the_nightly_check_covers_saves_as_chosen(qapp, tmp_path: Path, monkeypatch) -> None:
    window, config_file, _ = _schedule_window(qapp, tmp_path, monkeypatch)
    advanced = window.settings_page.advanced
    try:
        # "Last month" is gone: it stopped at the end of last month, which is not up to today.
        assert [advanced.coverage.itemText(i) for i in range(advanced.coverage.count())] == ["Since the last check", "This book year"]
        assert advanced.coverage.currentData() == "since-last-sync"
        for index, spec in ((1, "this-book-year"), (0, "since-last-sync")):
            advanced.coverage.setCurrentIndex(index)
            advanced.coverage.activated.emit(index)
            assert load_config(config_file).period.default == spec
            assert window.config.period.default == spec
            assert window.home.period in (None, spec)
    finally:
        window.close()


def test_the_book_year_start_saves_as_chosen_and_names_the_year(qapp, tmp_path: Path) -> None:
    from datetime import date

    window, config_file = _window(qapp, tmp_path, _sample_config(tmp_path))
    card = window.settings_page.book_year
    try:
        card.set_today(date(2026, 11, 26))
        assert card.combo.currentText() == "April 1"
        assert card.row.sub.text() == "Now: April 2026 to March 2027"
        index = card.combo.findData("1-1")
        card.combo.setCurrentIndex(index)
        card.combo.activated.emit(index)
        assert load_config(config_file).book_year_start == (1, 1)
        assert window.config.book_year_start == (1, 1)
        assert card.row.sub.text() == "Now: January 2026 to December 2026"
    finally:
        window.close()


def test_a_book_year_start_that_is_not_the_first_is_kept_and_shown(qapp, tmp_path: Path) -> None:
    from photoflow.gui.config_writer import write_config_file

    config = _sample_config(tmp_path)
    config = replace(config, period=replace(config.period, book_year_start_month=4, book_year_start_day=15))
    window, config_file = _window(qapp, tmp_path, config)
    card = window.settings_page.book_year
    try:
        assert card.combo.currentText() == "April 15"
        assert card.combo.count() == 13
        write_config_file(config_file, window.config)
        window.settings_page.set_folder("log", str(tmp_path / "L2"))
        assert load_config(config_file).book_year_start == (4, 15)
    finally:
        window.close()


def test_download_speed_time_zone_and_the_dates_rule_save_as_chosen(qapp, tmp_path: Path) -> None:
    window, config_file = _window(qapp, tmp_path, _sample_config(tmp_path))
    advanced = window.settings_page.advanced
    try:
        assert [advanced.speed.itemText(i) for i in range(4)] == ["Slow", "Normal", "Fast", "Fastest"]
        assert advanced.speed.currentData() == 2
        advanced.speed.setCurrentIndex(3)
        advanced.speed.activated.emit(3)
        assert load_config(config_file).download_workers == 4
        assert window.config.download_workers == 4

        index = advanced.timezone.findData("Europe/London")
        advanced.timezone.setCurrentIndex(index)
        advanced.timezone.activated.emit(index)
        assert load_config(config_file).period.timezone == "Europe/London"

        advanced.agreement.setValue(7)
        assert load_config(config_file).dates.tolerance.total_seconds() == 7 * 60
        assert window.config.dates.tolerance.total_seconds() == 7 * 60
        assert advanced.agreement.minimum() == 0 and advanced.agreement.maximum() == 1440
    finally:
        window.close()


def test_the_dates_rule_refuses_a_value_out_of_range_and_keeps_a_part_minute(qapp, tmp_path: Path) -> None:
    from datetime import timedelta

    from photoflow.cli import DatesConfig
    from photoflow.gui.config_writer import write_config_file

    config = replace(_sample_config(tmp_path), dates=DatesConfig(tolerance=timedelta(seconds=90)))
    window, config_file = _window(qapp, tmp_path, config)
    advanced = window.settings_page.advanced
    try:
        before = config_file.read_text(encoding="utf-8")
        advanced._on_agreement(5000)
        advanced._on_agreement(-1)
        assert config_file.read_text(encoding="utf-8") == before
        # 90 seconds shows as the nearest whole minute and is not rewritten until it is changed.
        write_config_file(config_file, window.config)
        window.settings_page.set_folder("log", str(tmp_path / "L3"))
        assert load_config(config_file).dates.tolerance.total_seconds() == 90
    finally:
        window.close()


def test_a_value_that_does_not_fit_the_settings_file_is_not_saved_and_the_control_goes_back(qapp, tmp_path: Path, monkeypatch) -> None:
    from photoflow.cli import ConfigError

    window, config_file = _window(qapp, tmp_path, _sample_config(tmp_path))
    page = window.settings_page
    advanced = page.advanced

    def refuse(path, config, **kwargs):
        raise ConfigError("could not write config: nope")

    monkeypatch.setattr("photoflow.gui.settings.write_config_file", refuse)
    try:
        before = config_file.read_text(encoding="utf-8")
        advanced.speed.setCurrentIndex(0)
        advanced.speed.activated.emit(0)
        assert config_file.read_text(encoding="utf-8") == before
        assert advanced.speed.currentData() == 2
        assert page.status.text().startswith("Not saved")
        assert "nope" in page.status.toolTip()
    finally:
        window.close()


def test_the_status_line_goes_away_after_a_save(qapp, tmp_path: Path) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    page = window.settings_page
    try:
        page.advanced.agreement.setValue(9)
        assert page.status.text() == "Saved." and not page.status.isHidden()
        page._clear_say(page._say_generation)
        assert page.status.isHidden()
    finally:
        window.close()


def test_advanced_holds_what_it_should_and_the_ai_page_is_behind_it(qapp, tmp_path: Path) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    page = window.settings_page
    try:
        advanced = page.advanced
        titles = {row.title.text() for row in advanced.findChildren(type(advanced.speed_row)) if hasattr(row, "title")}
        assert {"Download speed", "Waiting folder", "What the nightly check covers", "Records", "Thumbnails", "Logs",
                "Time zone", "Two dates are the same when within"} <= titles
        assert advanced.ai_row.title.text() == "AI features"
        advanced.ai_row.clicked.emit()
        assert page.current_page() == "ai"
        page.ai.back.click()
        assert page.current_page() == "advanced"
        page.advanced.back.click()
        assert page.current_page() == "main"
        page.more.help.clicked.emit()
        assert page.current_page() == "help"
        page.more.about.clicked.emit()
        assert page.current_page() == "about"
    finally:
        window.close()


def test_the_ai_state_on_advanced_follows_the_ai_page(qapp, tmp_path: Path) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    page = window.settings_page
    try:
        assert page.advanced.ai_row.sub.text() == "Off"
        page.providers.enabled_changed.emit(True)
        assert page.advanced.ai_row.sub.text() == "On"
        window.reconfigure(replace(window.config, ai=replace(window.config.ai, enabled=False)))
        assert page.advanced.ai_row.sub.text() == "Off"
    finally:
        window.close()


def test_reconfigure_updates_ai_page_visibility(qapp, tmp_path: Path) -> None:
    config = _sample_config(tmp_path)
    window, _ = _window(qapp, tmp_path, config)
    try:
        for enabled in (True, False):
            updated = replace(config, ai=replace(config.ai, enabled=enabled))
            window.reconfigure(updated)
            assert window.config is updated
            assert window.ai_enabled is enabled
            assert window.people_visible is enabled
            for key in ("people", "compare"):
                assert window.tabs.isTabVisible(window._tab_order.index(key)) is enabled
    finally:
        window.close()


def test_a_save_reaches_the_other_screens_in_place(qapp, tmp_path: Path) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    page = window.settings_page
    browser = window.tab_widgets["browser"]
    try:
        assert browser.filters.source.findData("Camera-card") >= 0
        page.people._local_rows["Camera-card"].remove_btn.click()
        assert browser._config is window.config
        assert browser.filters.source.findData("Camera-card") < 0
    finally:
        window.close()


def test_reconfigure_survives_an_unusable_records_file(qapp, tmp_path: Path) -> None:
    config, window, _, _ = _folders_with_catalog(qapp, tmp_path)
    try:
        bad = tmp_path / "not-a-catalog.sqlite"
        bad.write_bytes(b"this is not a sqlite database" * 100)
        window.reconfigure(replace(config, catalog_path=bad))
        assert window.config.catalog_path == bad
    finally:
        window.close()


def test_switching_records_clears_what_the_other_pages_remember(qapp, tmp_path: Path) -> None:
    from photoflow.events import Day, EventQuery, EventsView, Occasion

    old = Occasion("2026-01-01", (Day("2026-01-01", (1,)),), "A big day")
    config, window, _, _ = _folders_with_catalog(qapp, tmp_path)
    try:
        people = window.tab_widgets["people"]
        suggestions = window.tab_widgets["suggestions"]
        compare = window.tab_widgets["compare"]
        people._say("Named 3 faces Old person.", undo=True)
        people._selected, people._name_text = 7, "Old person"
        suggestions.render(EventsView(EventQuery(), occasions=(old,), counts={"waiting": 1}, ready=True))
        assert len(suggestions.view.occasions) == 1 and suggestions.to_name.text() == "To name (1)"
        compare.ids.setText("123")
        window.reconfigure(replace(config, catalog_path=tmp_path / "different.sqlite"))
        assert people.view is None and people.bar.isHidden() and people.selected_unit() is None and people._name_text == ""
        assert suggestions.view is None
        assert suggestions.to_name.text() == "To name", "the old records' occasions are not this one's"
        assert compare.ids.text() == ""
    finally:
        window.close()


# -- the engine's rules about moving the records (no page involved) --------------------------


def test_catalog_switch_drops_queued_background_work(qapp, tmp_path: Path) -> None:
    import heapq

    from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind

    _config, window, _config_file, _page = _folders_with_catalog(qapp, tmp_path)
    engine = window.controller.engine
    try:
        jobs = [Job(JobKind.THUMBNAILS, EVERY_SOURCE), Job(JobKind.INDEX, EVERY_SOURCE)]
        with engine._lock, engine._queue.mutex:
            for job in jobs:
                heapq.heappush(engine._queue.queue, (job.priority, next(engine._arrivals), job))
                engine._queue.unfinished_tasks += 1
                engine._outstanding += 1
                engine._passes[job.kind] = engine._passes.get(job.kind, 0) + 1
        assert engine.has_background_pass(JobKind.THUMBNAILS) and engine.has_background_pass(JobKind.INDEX)
        assert engine.begin_catalog_switch()
        assert engine._outstanding == 0
        assert not engine.has_background_pass(JobKind.THUMBNAILS)
        assert not engine.has_background_pass(JobKind.INDEX)
        assert engine._queue.qsize() == 0
        assert not engine.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE))
        engine.end_catalog_switch()
    finally:
        window.close()


def test_refused_catalog_switch_leaves_background_passes_restartable(qapp, tmp_path: Path) -> None:
    import heapq

    from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind

    _config, window, _config_file, _page = _folders_with_catalog(qapp, tmp_path)
    engine = window.controller.engine
    try:
        job = Job(JobKind.THUMBNAILS, EVERY_SOURCE)
        with engine._lock, engine._queue.mutex:
            heapq.heappush(engine._queue.queue, (job.priority, next(engine._arrivals), job))
            engine._queue.unfinished_tasks += 1
            engine._outstanding += 2
            engine._passes[job.kind] = 1
        assert not engine.begin_catalog_switch()
        assert not engine.has_background_pass(JobKind.THUMBNAILS)
        assert window.controller.submit(Job(JobKind.THUMBNAILS, EVERY_SOURCE))
    finally:
        window.close()


def test_catalog_switch_lets_on_demand_thumbnail_batches_finish(qapp, tmp_path: Path) -> None:
    import heapq

    from photoflow.gui.engine import Job, JobKind

    _config, window, _config_file, _page = _folders_with_catalog(qapp, tmp_path)
    engine = window.controller.engine
    try:
        queued = Job(JobKind.THUMBNAILS, "*", limit=2, file_ids=(1, 2))
        with engine._lock, engine._queue.mutex:
            heapq.heappush(engine._queue.queue, (queued.priority, next(engine._arrivals), queued))
            engine._queue.unfinished_tasks += 1
            engine._outstanding += 1
        assert not engine.begin_catalog_switch()
        assert engine._queue.qsize() == 1 and engine._outstanding == 1

        running = Job(JobKind.THUMBNAILS, "*", limit=2, file_ids=(3, 4))
        engine._current = running
        assert not engine.begin_catalog_switch()
        assert not running.stop.is_set()
    finally:
        engine._current = None
        with engine._queue.mutex:
            engine._queue.queue.clear()
        engine._outstanding = 0
        window.close()


def test_catalog_switch_stops_a_running_background_chain(qapp, tmp_path: Path) -> None:
    from photoflow.exit_codes import ExitCode, RunStatus
    from photoflow.gui.engine import EVERY_SOURCE, Job, JobKind, JobResult

    _config, window, _config_file, _page = _folders_with_catalog(qapp, tmp_path)
    engine = window.controller.engine
    try:
        job = Job(JobKind.THUMBNAILS, EVERY_SOURCE)
        engine._current = job
        assert not engine.begin_catalog_switch()
        assert "photo preparation" in engine.catalog_switch_wait()
        engine._current = None
        report = type("Report", (), {"remaining": 5, "cursor": 9})()
        result = JobResult(job=job, status=RunStatus.OK, exit_code=ExitCode.OK, message="", payload=report)
        before = engine._queue.qsize()
        engine._chain_thumbnails(result)
        assert engine._queue.qsize() == before
        assert engine._outstanding == 0
    finally:
        window.close()


def test_reconfigure_defers_and_resumes_when_worker_becomes_idle(qapp, tmp_path: Path) -> None:
    from photoflow.gui.engine import Job, JobKind

    config = _sample_config(tmp_path)
    window, _ = _window(qapp, tmp_path, config)
    engine = window.controller.engine
    try:
        updated = replace(config, download_workers=3)
        engine._current = Job(JobKind.SYNC, account="Home")
        window.reconfigure(updated)
        assert window.config is config
        engine._current = None
        window.controller.idle_changed.emit(True)
        qapp.processEvents()
        assert window.config is updated
    finally:
        engine._current = None
        window.close()


# -- no settings yet: the setup banner ------------------------------------------------------


def test_with_no_settings_the_page_offers_to_set_up_and_does_it(qapp, tmp_path: Path) -> None:
    from photoflow.gui.tabs import LaunchContext

    target = tmp_path / "cfg" / "config.toml"
    window = MainWindow(None, context=LaunchContext(config_path=target), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    window.show()
    try:
        page = window.settings_page
        assert window.tabs.currentIndex() == window._tab_order.index("settings") or window.first_run_active
        assert page.banner.isVisibleTo(page)
        assert page.banner._create.isEnabled()
        assert "ready to be set up" in page.banner._status.text()
        assert not page.people.card.isVisibleTo(page) and page.people.no_config_label.isVisibleTo(page)
        assert not page.advanced.speed.isEnabled()
        assert not page.night.enabled.isEnabled()

        chosen = tmp_path / "MyPhotos"
        chosen.mkdir()
        assert page.set_folder("lib", str(chosen))
        assert not target.exists()

        page.banner._create.click()
        assert target.exists()
        assert window.config is not None and window.config.library_root == chosen
        assert window.controller.engine._config is window.config
        assert window.tab_widgets["browser"]._config is window.config
        assert window.tab_widgets["accounts"].add_account_btn.isEnabled()
        assert not page.banner.isVisibleTo(page)
        assert page.advanced.speed.isEnabled()
        assert "Add someone's photos" in page.status.text()
        assert window.home.period == window.config.period.default
    finally:
        window.close()


def test_a_settings_file_that_did_not_load_shows_why_and_offers_recovery(qapp, tmp_path: Path) -> None:
    from photoflow.gui.tabs import LaunchContext

    target = tmp_path / "config.toml"
    target.write_text("this is not valid toml [[[", encoding="utf-8")
    context = LaunchContext(config_path=target, error="could not read config: broken")
    window = MainWindow(None, context=context, check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    window.show()
    try:
        page = window.settings_page
        assert window.tabs.currentIndex() == window._tab_order.index("settings")
        assert page.banner.isVisibleTo(page)
        assert "broken" in page.banner._detail.toPlainText()
        assert "Back up settings and set up fresh" in page.banner._create.text()
        assert "could not read its settings file" in page.banner._status.text()

        page.banner._create.click()
        assert window.config is not None
        backups = list(tmp_path.glob("config.backup-*"))
        assert len(backups) == 1
        assert backups[0].read_text(encoding="utf-8") == "this is not valid toml [[["
        assert load_config(target).accounts == ()
        assert "Previous settings backed up to config.backup-" in page.status.text()
        assert "are not in the new settings" in page.status.text()
        # The line stays until something else is said.
        for _ in range(10):
            qapp.processEvents()
        assert "backed up" in page.status.text()
        page.say("Saved.", transient=True)
        page._clear_say(page._say_generation)
        assert "backed up" in page.status.text()
    finally:
        window.close()


def test_set_up_fresh_replaces_a_parseable_config_the_loader_refuses(qapp, tmp_path: Path) -> None:
    from photoflow.cli import ConfigError
    from photoflow.gui.tabs import LaunchContext

    target = tmp_path / "config.toml"
    typo = '[[account]]\nname = "Home"\n'
    target.write_text(typo, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(target)
    context = LaunchContext(config_path=target, error="config has a table 'account'")
    window = MainWindow(None, context=context, check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    window.show()
    try:
        window.settings_page.banner._create.click()
        assert window.config is not None
        assert load_config(target).accounts == ()
        backups = list(tmp_path.glob("config.backup-*"))
        assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == typo
    finally:
        window.close()


def test_setting_up_refuses_untouched_default_folders_that_fail_validation(qapp, tmp_path: Path, monkeypatch) -> None:
    from photoflow.gui.tabs import LaunchContext

    target = tmp_path / "config.toml"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / "Pictures" / "PhotoFlow").mkdir(parents=True)
    (tmp_path / "Pictures" / "PhotoFlow" / ".git").mkdir()
    window = MainWindow(None, context=LaunchContext(config_path=target), check_sessions_on_launch=False)
    window.controller.submit = lambda job: True
    try:
        page = window.settings_page
        page.banner._create.click()
        assert not target.exists()
        assert "code repository" in page.banner._status.text()
    finally:
        window.close()


@pytest.mark.parametrize(
    "error_msg",
    [
        "library_root and staging_root overlap: see [paths]",
        "[paths] root must be a non-empty path",
        "could not read config /tmp/cfg.toml: [Errno 13] Permission denied: '/tmp/cfg.toml'",
        "could not read config /tmp/cfg.toml: 'utf-8' codec can't decode byte 0xff in position 0",
    ],
)
def test_the_banner_does_not_guess_a_reason_for_unknown_causes(qapp, tmp_path: Path, error_msg: str) -> None:
    from photoflow.gui.tabs import LaunchContext

    target = tmp_path / "config.toml"
    target.write_text("corrupted content", encoding="utf-8")
    window = MainWindow(None, context=LaunchContext(config_path=target, error=error_msg), check_sessions_on_launch=False)
    try:
        status = window.settings_page.banner._status.text()
        assert "required folder setting" not in status
        assert "invalid TOML" not in status
    finally:
        window.close()


@pytest.mark.parametrize(
    ("error_msg", "expected_phrase"),
    [
        (
            "account name 'Alice' and 'alice' differ only in capital letters; they would share one folder on Windows",
            "two account or folder names differ only in capital letters",
        ),
        ("account name '...' must not be only dots (it names a folder)", "a name cannot be made only of dots"),
        ("config is missing the [paths] table", "a required folder setting is missing"),
        ("could not read config /tmp/cfg.toml: Invalid statement (at line 1, column 5)", "the file contains invalid TOML"),
    ],
)
def test_the_banner_gives_the_plain_reason_for_known_causes(qapp, tmp_path: Path, error_msg: str, expected_phrase: str) -> None:
    from photoflow.gui.tabs import LaunchContext

    target = tmp_path / "config.toml"
    target.write_text("corrupted content", encoding="utf-8")
    window = MainWindow(None, context=LaunchContext(config_path=target, error=error_msg), check_sessions_on_launch=False)
    try:
        banner = window.settings_page.banner
        assert expected_phrase in banner._status.text()
        assert "inspect technical details" in banner._status.text()
        assert error_msg in banner._detail.toPlainText()
    finally:
        window.close()


def test_navigation_with_no_settings(qapp, tmp_path: Path) -> None:
    window, _ = _window(qapp, tmp_path, None)
    try:
        window._select_tab("accounts")
        assert window.tabs.currentIndex() == window._tab_order.index("settings")
        window.home.navigate.emit("accounts")
        assert window.tabs.currentIndex() == window._tab_order.index("settings")
        window.export.navigate.emit("home")
        # With no settings file, Home's slot holds the first run's steps the documented contract.
        assert window.first_run_active
        assert window.tabs.currentIndex() == window._tab_order.index("welcome")
    finally:
        window.close()


# -- Whose photos --------------------------------------------------------------------------


def test_whose_photos_shows_people_and_folders_and_adds_and_removes_them(qapp, tmp_path: Path, monkeypatch) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    people = window.settings_page.people
    try:
        assert set(people._rows) == {"Home", "Studio"} and set(people._local_rows) == {"Camera-card"}
        home_row = people._rows["Home"]
        assert home_row.id_lbl.text() == "ho•••••@example.invalid"
        assert home_row.status_lbl.text() == "Checking..."
        assert people._local_rows["Camera-card"].status_lbl.text() == "Nothing copied yet"

        def mock_account_exec(dlg):
            dlg.name_input.setText("Work")
            dlg.apple_id_input.setText("work.user@example.invalid")
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(AddICloudAccountDialog, "exec", mock_account_exec)
        people.add_account_btn.click()
        assert "Work" in people._rows and any(a.name == "Work" for a in window.config.accounts)
        assert (tmp_path / "appdata" / "PhotoFlow" / "sessions" / "Work").exists()

        asked = _answer(monkeypatch)
        people._rows["Work"].remove_btn.click()
        assert asked == ["Remove Work's photos from PhotoFlow?\n\nPhotos already copied stay in your folders."]
        assert "Work" not in people._rows and not any(a.name == "Work" for a in window.config.accounts)

        new_folder = tmp_path / "DroneDCIM"
        new_folder.mkdir()

        def mock_folder_exec(dlg):
            dlg.name_input.setText("Drone")
            dlg.path_input.setText(str(new_folder))
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(AddFolderDialog, "exec", mock_folder_exec)
        people.add_folder_btn.click()
        assert "Drone" in people._local_rows and any(s.name == "Drone" for s in window.config.local_sources)

        # Taking a folder off the list asks nothing: no photo is lost and it can be added back.
        asked.clear()
        people._local_rows["Drone"].remove_btn.click()
        assert asked == []
        assert "Drone" not in people._local_rows and not any(s.name == "Drone" for s in window.config.local_sources)
    finally:
        window.close()


def test_declining_to_remove_someone_keeps_them(qapp, tmp_path: Path, monkeypatch) -> None:
    window, config_file = _window(qapp, tmp_path, _sample_config(tmp_path))
    people = window.settings_page.people
    try:
        _answer(monkeypatch, yes=False)
        people._rows["Home"].remove_btn.click()
        assert [a.name for a in load_config(config_file).accounts] == ["Home", "Studio"]
    finally:
        window.close()


def test_add_account_still_starts_sign_in_when_the_sign_in_folder_cannot_be_created(qapp, tmp_path: Path, monkeypatch) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    people = window.settings_page.people

    def mock_account_exec(dlg):
        dlg.name_input.setText("Work")
        dlg.apple_id_input.setText("work.user@example.invalid")
        return QDialog.DialogCode.Accepted

    real_mkdir = Path.mkdir

    def failing_mkdir(self, *args, **kwargs):
        if self.name == "Work":
            raise PermissionError("read-only")
        return real_mkdir(self, *args, **kwargs)

    signed_in: list[str] = []
    monkeypatch.setattr(AddICloudAccountDialog, "exec", mock_account_exec)
    monkeypatch.setattr(Path, "mkdir", failing_mkdir)
    monkeypatch.setattr(people, "_on_sign_in", signed_in.append)
    try:
        people.add_account_btn.click()
        assert any(a.name == "Work" for a in window.config.accounts)
        assert signed_in == ["Work"]
    finally:
        window.close()


def test_the_sign_in_button_asks_the_engine_to_sign_that_person_in(qapp, tmp_path: Path) -> None:
    from photoflow.gui.engine import JobKind

    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    people = window.settings_page.people
    submitted = []
    window.controller.submit = lambda job: submitted.append(job) or True
    try:
        people.check_sessions()
        row = people._rows["Studio"]
        row.set_state("needs-sign-in")
        assert row.status_lbl.text() == "Needs to sign in" and not row.sign_in_btn.isHidden()
        row.sign_in_btn.click()
        assert [(job.kind, job.account) for job in submitted] == [(JobKind.AUTH, "Studio")]
    finally:
        window.close()


def test_a_persons_status_follows_the_sign_in_check(qapp, tmp_path: Path) -> None:
    from photoflow.gui.widgets import SessionState

    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    people = window.settings_page.people
    try:
        row = people._rows["Home"]
        for state, text, status, sign_in in (
            (SessionState.OK, "Signed in", "ok", False),
            (SessionState.NEEDS_SIGN_IN, "Needs to sign in", "warn", True),
            (SessionState.CHECKING, "Checking...", None, False),
            (SessionState.ERROR, "Could not check", "bad", True),
        ):
            row.set_state(state)
            assert row.status_lbl.text() == text
            assert row.status_lbl.property("status") == status
            assert row.sign_in_btn.isHidden() is (not sign_in)
    finally:
        window.close()


def test_a_removed_person_added_again_does_not_keep_the_old_signed_in_status(qapp, tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from photoflow.exit_codes import RunStatus
    from photoflow.gui.engine import Job, JobKind

    config = _sample_config(tmp_path)
    window, _ = _window(qapp, tmp_path, config)
    people = window.settings_page.people
    try:
        people._on_job_finished(SimpleNamespace(job=Job(JobKind.AUTH_STATUS, "Studio"), status=RunStatus.OK))
        assert people._rows["Studio"].status_lbl.text() == "Signed in"
        _answer(monkeypatch)
        people._rows["Studio"].remove_btn.click()
        assert "Studio" not in people._rows
        assert people._save_and_apply(replace(window.config, accounts=config.accounts))
        assert people._rows["Studio"].status_lbl.text() == "Checking..."
    finally:
        window.close()


def test_removing_someone_deletes_only_the_sign_in_folder_photoflow_made(qapp, tmp_path: Path, monkeypatch) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    people = window.settings_page.people
    try:
        studio = tmp_path / "PhotoFlow" / "sessions" / "Studio"
        studio.mkdir(parents=True)
        (studio / ".photoflow_session_created").write_text("created by photoflow\n", encoding="utf-8")
        (studio / "cookie").write_text("x", encoding="utf-8")
        _answer(monkeypatch)
        people._rows["Studio"].remove_btn.click()
        assert "Studio" not in people._rows
        assert not studio.exists()
    finally:
        window.close()


def test_removing_someone_leaves_a_sign_in_folder_photoflow_did_not_create(qapp, tmp_path: Path, monkeypatch) -> None:
    config = _sample_config(tmp_path)
    shared = tmp_path / "elsewhere"
    shared.mkdir()
    (shared / "keep").write_text("x", encoding="utf-8")
    accounts = (config.accounts[0], AccountRef("Studio", "studio.user@example.invalid", shared))
    window, _ = _window(qapp, tmp_path, replace(config, accounts=accounts))
    people = window.settings_page.people
    try:
        _answer(monkeypatch)
        people._rows["Studio"].remove_btn.click()
        assert "Studio" not in people._rows
        assert (shared / "keep").exists()
    finally:
        window.close()


def test_removing_someone_never_deletes_a_sign_in_folder_another_person_uses(qapp, tmp_path: Path, monkeypatch) -> None:
    config = _sample_config(tmp_path)
    studio = tmp_path / "PhotoFlow" / "sessions" / "Studio"
    studio.mkdir(parents=True)
    (studio / "keep").write_text("x", encoding="utf-8")
    (studio / ".photoflow_session_created").write_text("created by photoflow\n", encoding="utf-8")
    accounts = (
        AccountRef("Home", "home.user@example.invalid", studio),
        AccountRef("Studio", "studio.user@example.invalid", studio),
    )
    window, _ = _window(qapp, tmp_path, replace(config, accounts=accounts))
    people = window.settings_page.people
    try:
        _answer(monkeypatch)
        people._rows["Studio"].remove_btn.click()
        assert (studio / "keep").exists()
    finally:
        window.close()


def test_removing_someone_is_refused_when_a_job_starts_during_the_question(qapp, tmp_path: Path, monkeypatch) -> None:
    from photoflow.gui.engine import Job, JobKind

    config = _sample_config(tmp_path)
    session = config.accounts[1].session_dir
    session.mkdir(parents=True)
    (session / ".photoflow_session_created").write_text("created by photoflow\n", encoding="utf-8")
    window, config_file = _window(qapp, tmp_path, config)
    people = window.settings_page.people
    warned: list[str] = []

    def confirm(parent, title, text, yes, no):
        window.controller.engine._current = Job(JobKind.VERIFY, account="Home")
        return True

    monkeypatch.setattr("photoflow.gui.sources._confirm", confirm)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warned.append(a[2]))
    try:
        people._rows["Studio"].remove_btn.click()
        assert warned and "started working" in warned[0]
        assert session.exists()
        assert [a.name for a in load_config(config_file).accounts] == ["Home", "Studio"]
    finally:
        window.controller.engine._current = None
        window.close()


def test_saving_people_is_refused_while_a_job_holds_the_settings_lock(qapp, tmp_path: Path, monkeypatch) -> None:
    config = _sample_config(tmp_path)
    window, config_file = _window(qapp, tmp_path, config)
    people = window.settings_page.people
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: shown.append((a[1], a[2])))
    try:
        with window.controller.engine.settings_lock:
            assert not people._save_and_apply(replace(config, accounts=config.accounts[:1]))
        assert shown == [("Not saved", "PhotoFlow is busy right now. Wait for it to finish, then try again.")]
        assert len(load_config(config_file).accounts) == 2
        assert people._save_and_apply(replace(config, accounts=config.accounts[:1]))
        assert len(load_config(config_file).accounts) == 1
    finally:
        window.close()


def test_a_refused_people_change_is_explained_in_plain_words(qapp, tmp_path: Path, monkeypatch) -> None:
    window, config_file = _window(qapp, tmp_path, _sample_config(tmp_path))
    people = window.settings_page.people
    shown: list[QMessageBox] = []
    monkeypatch.setattr(QMessageBox, "exec", lambda self: shown.append(self) or 0)
    try:
        before = config_file.read_text(encoding="utf-8")
        inside_library = Path(window.config.library_root) / "Cards"
        inside_library.mkdir()
        new_config = replace(
            window.config,
            local_sources=(*window.config.local_sources, LocalSourceRef("Inside", inside_library)),
        )
        assert people._save_and_apply(new_config) is False
        assert config_file.read_text(encoding="utf-8") == before
        assert "library_root" not in shown[0].text() and "overlap" in shown[0].text()
        assert "library_root" in shown[0].detailedText()
    finally:
        window.close()


def test_people_actions_are_disabled_and_inert_without_settings(qapp, tmp_path: Path, monkeypatch) -> None:
    window, config_file = _window(qapp, tmp_path, None)
    people = window.settings_page.people
    try:
        assert not people.add_account_btn.isEnabled() and not people.add_folder_btn.isEnabled()
        monkeypatch.setattr(AddICloudAccountDialog, "exec", lambda dlg: pytest.fail("dialog must not open"))
        people._on_add_account()
        people._on_add_folder()
        assert not config_file.exists()
    finally:
        window.close()


def test_a_folders_photo_count_is_read_without_locking_the_records(qapp, tmp_path: Path) -> None:
    import sqlite3

    config, window, _, page = _folders_with_catalog(qapp, tmp_path)
    try:
        writer = sqlite3.connect(config.catalog_path, isolation_level=None)
        writer.execute(
            "INSERT INTO files (sha256, account, asset_id, role, dest_path, byte_size, recorded_at, version) "
            "VALUES ('aa', 'Camera-card', 'a1', 'original', 'x', 1, 'now', 1)"
        )
        try:
            page.people._render_sources()
            assert page.people._local_rows["Camera-card"].status_lbl.text() == "1 photos so far"
        finally:
            writer.close()
    finally:
        window.close()


def test_an_empty_card_says_nobody_yet(qapp, tmp_path: Path) -> None:
    config = replace(_sample_config(tmp_path), accounts=(), local_sources=())
    window, _ = _window(qapp, tmp_path, config)
    try:
        texts = [label.text() for label in window.settings_page.people.findChildren(QLabel)]
        assert "Nobody yet. Add someone's photos to get started." in texts
    finally:
        window.close()


# -- Help ---------------------------------------------------------------------------------


def _seed_secrets(config: Config) -> None:
    """Sign-in material and a log that mentions it, as a real run could leave behind."""
    session = config.accounts[0].session_dir
    session.mkdir(parents=True, exist_ok=True)
    (session / "cookies.txt").write_text("COOKIE-SECRET-VALUE-123", encoding="utf-8")
    (session / "trust.json").write_text('{"trust_token": "TRUST-TOKEN-456"}', encoding="utf-8")
    config.audit_log_dir.mkdir(parents=True, exist_ok=True)
    (config.audit_log_dir / "photoflow.jsonl").write_text(
        "\n".join(
            [
                '{"event": "run.started", "ts": "2026-11-26T08:00:00Z", "account": "Home"}',
                '{"event": "auth.failed", "account": "Home", "apple_id": "home.user@example.invalid", "password": "hunter2-SECRET"}',
                f'{{"event": "auth.ok", "trust_token": "TRUST-TOKEN-456", "session_dir": "{config.accounts[0].session_dir.as_posix()}", "scnt": "SCNT-789"}}',
                '{"event": "note", "detail": "signed in as home.user@example.invalid with password=hunter2-SECRET"}',
                "plain line: Cookie: COOKIE-SECRET-VALUE-123 for studio.user@example.invalid",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


SECRETS = ("hunter2-SECRET", "TRUST-TOKEN-456", "COOKIE-SECRET-VALUE-123", "SCNT-789", "home.user@example.invalid", "studio.user@example.invalid")


def test_the_help_report_holds_the_facts_and_no_sign_in_material(qapp, tmp_path: Path) -> None:
    config = _sample_config(tmp_path)
    _seed_secrets(config)
    window, _ = _window(qapp, tmp_path, config)
    try:
        text = window.settings_page.help.report_text()
        for secret in SECRETS:
            assert secret not in text, secret
        assert str(config.accounts[0].session_dir) not in text and config.accounts[0].session_dir.as_posix() not in text
        # What a helper needs is there.
        assert "PhotoFlow version:" in text and "Python:" in text
        assert str(config.library_root) in text and str(config.audit_log_dir) in text
        assert "ho•••••@example.invalid" in text and "st•••••@example.invalid" in text
        assert "run.started" in text and "auth.failed" in text
        assert "Check every night: off" in text
    finally:
        window.close()


def test_the_report_never_reads_the_sign_in_folder(qapp, tmp_path: Path, monkeypatch) -> None:
    from photoflow import help_report

    config = _sample_config(tmp_path)
    _seed_secrets(config)
    opened: list[str] = []
    real_open = Path.open

    def watching_open(self, *args, **kwargs):
        opened.append(str(self))
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", watching_open)
    from datetime import datetime

    help_report.build_report(config, version="1.0.0", now=datetime(2026, 11, 26, 9, 0))
    assert not any(str(config.accounts[0].session_dir) in name for name in opened)


def test_save_a_report_writes_the_file_the_person_chose(qapp, tmp_path: Path, monkeypatch) -> None:
    config = _sample_config(tmp_path)
    _seed_secrets(config)
    window, _ = _window(qapp, tmp_path, config)
    page = window.settings_page.help
    target = tmp_path / "for-the-helper.txt"
    try:
        monkeypatch.setattr(page, "_choose_path", lambda: str(target))
        page.save_button.click()
        text = target.read_text(encoding="utf-8")
        assert "PhotoFlow help report" in text
        assert not any(secret in text for secret in SECRETS)
        assert page.result.text().startswith("Saved.") and not page.result.isHidden()

        monkeypatch.setattr(page, "_choose_path", lambda: "")
        target.unlink()
        page.save_button.click()
        assert not target.exists()

        monkeypatch.setattr(page, "_choose_path", lambda: str(tmp_path / "missing-folder" / "x.txt"))
        assert page.save_report() is False
        assert "could not be saved" in page.result.text()
    finally:
        window.close()


def test_the_report_includes_the_activity_the_window_shows_without_its_secrets(qapp, tmp_path: Path) -> None:
    config = _sample_config(tmp_path)
    window, _ = _window(qapp, tmp_path, config)
    try:
        window.home.log("Signing in home.user@example.invalid password=hunter2-SECRET")
        text = window.settings_page.help.report_text()
        assert "Recent activity" in text and "Signing in ho•••••@example.invalid" in text
        assert "hunter2-SECRET" not in text and "home.user@example.invalid" not in text
    finally:
        window.close()


def test_open_the_log_folder_opens_where_the_log_is(qapp, tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtGui import QDesktopServices

    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    opened: list[str] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toLocalFile()) or True)
    try:
        window.settings_page.help.open_button.click()
        assert opened == [str(window.config.audit_log_dir)]
    finally:
        window.close()


def test_help_names_what_it_offers(qapp, tmp_path: Path) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    try:
        texts = _visible_strings(window.settings_page.help)
        assert "Save a report to send for help" in texts and "Open the log folder" in texts
    finally:
        window.close()


# -- About --------------------------------------------------------------------------------


def test_about_holds_the_version_the_update_link_and_the_licences(qapp, tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QDesktopServices

    from photoflow import __version__, releases

    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    try:
        about = window.settings_page.about
        assert about.version_label.text() == f"PhotoFlow {__version__}"
        assert window.settings_page.more.about.sub.text() == f"Version {__version__}, licences"
        assert "LGPL" in window.tab_widgets["licenses"]._text.toPlainText()

        window._show_update("v9.9.9")
        assert "9.9.9 available" in about.version_label.text()
        assert releases.RELEASE_PAGE in about.version_label.text()
        assert about.version_label.textFormat() == Qt.TextFormat.RichText
        opened = []
        monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)
        about.version_label.linkActivated.emit(releases.RELEASE_PAGE)
        assert opened == [releases.RELEASE_PAGE]
    finally:
        window.close()


def test_the_sidebar_has_no_version_and_no_about(qapp, tmp_path: Path) -> None:
    from photoflow import __version__

    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    try:
        sidebar_texts = [
            label.text() for label in window.findChildren(QLabel)
            if label.parent() is not None and label.parent().property("lattice") == "sidebar"
        ]
        assert all(__version__ not in text for text in sidebar_texts)
        assert "About" not in {button.text() for button in window.findChildren(QPushButton)
                               if button.parent() is not None and button.parent().property("lattice") == "sidebar"}
    finally:
        window.close()


# -- kept from the earlier Settings tests: the config writer and the add dialogs ---------------


def test_validate_path_rules(tmp_path: Path) -> None:
    lib = tmp_path / "Library"
    lib.mkdir()
    downloads_inside = lib / "Downloads"
    downloads_inside.mkdir()

    # Nested check
    err = validate_path("Downloads", str(downloads_inside), {"Library": str(lib)})
    assert err is not None
    assert "Downloads can't be inside the Library folder" in err

    # Valid check
    downloads_outside = tmp_path / "Downloads"
    downloads_outside.mkdir()
    ok = validate_path("Downloads", str(downloads_outside), {"Library": str(lib)})
    assert ok is None

    # Repo check
    repo_dir = tmp_path / "fake_repo"
    (repo_dir / ".git").mkdir(parents=True)
    err_repo = validate_path("Library", str(repo_dir), {})
    assert err_repo is not None
    assert "code repository" in err_repo

    # Cloud storage / OneDrive paths are treated like any other folder
    onedrive_dir = tmp_path / "OneDrive" / "Folder"
    onedrive_dir.mkdir(parents=True)
    for name in ("Library", "Shutterfly export", "Downloads", "Catalog", "Thumbnails", "Logs"):
        assert validate_path(name, str(onedrive_dir), {}) is None


def test_write_config_file_round_trips_backslashes_and_control_characters(tmp_path: Path) -> None:
    from dataclasses import replace

    from photoflow.gui.config_writer import write_config_file

    config = _sample_config(tmp_path)
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    tricky = replace(config, accounts=(AccountRef("Home", 'a\\b "q"\tz', tmp_path / "s"),))
    saved = write_config_file(config_file, tricky)
    assert saved.accounts[0].apple_id == 'a\\b "q"\tz'
    assert load_config(config_file).accounts[0].apple_id == 'a\\b "q"\tz'


def test_write_config_file_refuses_a_config_that_will_not_load_and_keeps_the_file(tmp_path: Path) -> None:
    from dataclasses import replace

    from photoflow.cli import ConfigError
    from photoflow.gui.config_writer import write_config_file

    config = _sample_config(tmp_path)
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    before = config_file.read_text(encoding="utf-8")

    nested = replace(config, local_sources=(LocalSourceRef("Inside", config.library_root / "in"),))
    with pytest.raises(ConfigError):
        write_config_file(config_file, nested)

    assert config_file.read_text(encoding="utf-8") == before
    assert not list(tmp_path.glob("config-*.tmp"))


def test_write_config_file_does_not_overwrite_an_unparseable_file(tmp_path: Path) -> None:
    from photoflow.cli import ConfigError
    from photoflow.gui.config_writer import write_config_file

    config_file = tmp_path / "config.toml"
    config_file.write_text("this is = not [valid", encoding="utf-8")
    with pytest.raises(ConfigError):
        write_config_file(config_file, _sample_config(tmp_path))
    assert config_file.read_text(encoding="utf-8") == "this is = not [valid"


def test_the_first_config_is_kept_as_orig_beside_the_rolling_backup(tmp_path: Path) -> None:
    from photoflow.gui.config_writer import write_config_file

    config = _sample_config(tmp_path)
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    first = config_file.read_text(encoding="utf-8")
    config_file.write_text("# my notes\n" + first, encoding="utf-8")
    hand_edited = config_file.read_text(encoding="utf-8")

    write_config_file(config_file, replace(config, audit_log_dir=tmp_path / "logs2"))
    write_config_file(config_file, replace(config, audit_log_dir=tmp_path / "logs3"))

    assert (tmp_path / "config.toml.orig").read_text(encoding="utf-8") == hand_edited
    assert (tmp_path / "config.toml.bak").read_text(encoding="utf-8") != hand_edited


def test_a_failed_orig_copy_leaves_the_original_file_in_place(tmp_path: Path, monkeypatch) -> None:
    import shutil

    from photoflow.cli import ConfigError
    from photoflow.gui.config_writer import write_config_file

    config = _sample_config(tmp_path)
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    (tmp_path / "config.toml.orig").unlink(missing_ok=True)
    before = config_file.read_text(encoding="utf-8")

    real_copy = shutil.copy2

    def copy(src, dst, *a, **k):
        if ".orig" in Path(dst).name:
            raise OSError("disk full")
        return real_copy(src, dst, *a, **k)

    monkeypatch.setattr(shutil, "copy2", copy)
    with pytest.raises(ConfigError):
        write_config_file(config_file, replace(config, audit_log_dir=tmp_path / "logs2"))

    assert config_file.read_text(encoding="utf-8") == before
    assert not (tmp_path / "config.toml.orig").exists()


def test_a_half_written_orig_copy_is_not_kept_as_the_first_backup(tmp_path: Path, monkeypatch) -> None:
    import shutil

    from photoflow.cli import ConfigError
    from photoflow.gui.config_writer import write_config_file

    config = _sample_config(tmp_path)
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    (tmp_path / "config.toml.orig").unlink(missing_ok=True)
    before = config_file.read_text(encoding="utf-8")

    def partial_copy(src, dst, *a, **k):
        Path(dst).write_text(Path(src).read_text(encoding="utf-8")[:10], encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copy2", partial_copy)
    with pytest.raises(ConfigError):
        write_config_file(config_file, replace(config, audit_log_dir=tmp_path / "logs2"))
    monkeypatch.undo()

    assert not (tmp_path / "config.toml.orig").exists()
    write_config_file(config_file, replace(config, audit_log_dir=tmp_path / "logs3"))
    assert (tmp_path / "config.toml.orig").read_text(encoding="utf-8") == before
    assert sorted(p.name for p in tmp_path.glob("config.toml.orig*")) == ["config.toml.orig"]


def test_a_value_the_writer_cannot_express_is_named_in_the_error(tmp_path: Path) -> None:
    from photoflow.cli import ConfigError
    from photoflow.gui.config_writer import plain_config_error, write_config_file

    config = _sample_config(tmp_path)
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    original = config_file.read_text(encoding="utf-8")
    config_file.write_text(original + "\n[extras.deeper.deepest]\nkey = 1\n", encoding="utf-8")
    before = config_file.read_text(encoding="utf-8")

    with pytest.raises(ConfigError) as caught:
        write_config_file(config_file, config)

    assert "extras.deeper" in str(caught.value)
    assert "extras.deeper" in plain_config_error(caught.value)
    assert config_file.read_text(encoding="utf-8") == before


def test_load_config_refuses_names_that_differ_only_in_case(tmp_path: Path) -> None:
    from photoflow.cli import ConfigError
    from photoflow.gui.config_writer import write_config_file

    config = _sample_config(tmp_path)
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    text = config_file.read_text(encoding="utf-8")

    config_file.write_text(
        text + f'\n[[accounts]]\nname = "home"\napple_id = "x@example.invalid"\nsession_dir = "{(tmp_path / "s").as_posix()}"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as caught:
        load_config(config_file)
    assert "'home'" in str(caught.value) and "'Home'" in str(caught.value)

    config_file.write_text(
        text + f'\n[[local_sources]]\nname = "STUDIO"\npath = "{(tmp_path / "DCIM2").as_posix()}"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as caught:
        load_config(config_file)
    assert "'STUDIO'" in str(caught.value) and "'Studio'" in str(caught.value)


def test_add_folder_browse_suggests_a_name_the_dialog_accepts(qapp, tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtWidgets import QFileDialog

    card = tmp_path / "DCIM 100 (card)"
    card.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(card))
    dialog = AddFolderDialog(set(), [])
    dialog._on_browse()
    assert dialog.name_input.text() == "DCIM-100-card"
    dialog._on_submit()
    assert dialog.result() == QDialog.DialogCode.Accepted, dialog.error_label.text()


@pytest.mark.parametrize("name", [".", "..", "..."])
def test_the_add_dialogs_refuse_names_made_only_of_dots(qapp, tmp_path: Path, name: str) -> None:
    account = AddICloudAccountDialog(set())
    account.name_input.setText(name)
    account.apple_id_input.setText("someone@example.invalid")
    account._on_submit()
    assert account.result() != QDialog.DialogCode.Accepted
    assert account.error_label.text()

    folder = AddFolderDialog(set(), [])
    folder.name_input.setText(name)
    folder.path_input.setText(str(tmp_path))
    folder._on_submit()
    assert folder.result() != QDialog.DialogCode.Accepted
    assert folder.error_label.text()


def test_write_config_file_reports_a_failed_replace_as_a_config_error(tmp_path: Path, monkeypatch) -> None:
    from dataclasses import replace

    from photoflow.cli import ConfigError
    from photoflow.gui.config_writer import write_config_file

    config = _sample_config(tmp_path)
    config_file = tmp_path / "config.toml"
    write_config_file(config_file, config)
    before = config_file.read_text(encoding="utf-8")

    def locked(*args, **kwargs):
        raise PermissionError("config.toml is locked")

    monkeypatch.setattr(os, "replace", locked)
    with pytest.raises(ConfigError, match="locked"):
        write_config_file(config_file, replace(config, library_root=tmp_path / "Other"))

    assert config_file.read_text(encoding="utf-8") == before
    assert not list(tmp_path.glob("config-*.tmp"))


def test_system_timezone_resolves_iana_zone(monkeypatch) -> None:
    from photoflow.gui.tabs.config import _system_timezone

    monkeypatch.setenv("TZ", "America/New_York")
    assert _system_timezone() == "America/New_York"


def test_the_add_dialogs_treat_names_differing_only_in_case_as_taken(qapp, tmp_path: Path) -> None:
    window, _ = _window(qapp, tmp_path, _sample_config(tmp_path))
    sources_tab = window.tab_widgets["accounts"]
    try:
        taken = sources_tab._taken_names()
        account = AddICloudAccountDialog(taken)
        account.name_input.setText("home")
        account.apple_id_input.setText("someone@example.invalid")
        account._on_submit()
        assert account.result() != QDialog.DialogCode.Accepted
        assert "already in use" in account.error_label.text()

        folder = AddFolderDialog(taken, [])
        folder.name_input.setText("CAMERA-CARD")
        folder.path_input.setText(str(tmp_path))
        folder._on_submit()
        assert folder.result() != QDialog.DialogCode.Accepted
        assert "already in use" in folder.error_label.text()
    finally:
        window.close()


def test_this_book_year_is_a_period_the_chain_resolves() -> None:
    from datetime import date

    from photoflow.period import resolve_period

    period = resolve_period("this-book-year", timezone="America/Chicago", book_year_start=(4, 1), today=date(2026, 11, 14))
    assert (period.start_local.date(), period.end_local.date()) == (date(2026, 4, 1), date(2027, 4, 1))
    early = resolve_period("this-book-year", timezone="America/Chicago", book_year_start=(4, 1), today=date(2026, 2, 1))
    assert early.start_local.date() == date(2025, 4, 1)


def test_folder_messages_say_the_direction_that_is_true_for_each_row(qapp, tmp_path: Path) -> None:
    library = tmp_path / "Pictures" / "Library"
    inside = library / "Downloads"
    library.mkdir(parents=True)
    assert validate_path("Downloads", str(inside), {"Library": str(library)}).startswith("Downloads can't be inside the Library folder.")
    assert validate_path("Library", str(library), {"Downloads": str(inside)}) == (
        "Downloads can't be inside the Library folder; move Downloads out, or choose another Library folder."
    )
    assert validate_path("Library", str(inside), {"Downloads": str(library)}) == "Library can't be inside the Downloads folder."
    assert validate_path("Shutterfly export", str(library), {"Library": str(library)}) == "Shutterfly export and Library can't be the same folder."


def test_how_much_the_log_says_is_a_choice_in_advanced_that_is_saved(qapp, tmp_path: Path) -> None:
    window, config_file = _window(qapp, tmp_path, _sample_config(tmp_path))
    advanced = window.settings_page.advanced
    try:
        assert [advanced.log_detail.itemText(i) for i in range(2)] == ["Normal", "Detailed"]
        assert advanced.log_detail.currentData() == "normal"
        advanced.log_detail.setCurrentIndex(1)
        advanced.log_detail.activated.emit(1)
        assert load_config(config_file).audit_log_level == "detailed"
        assert window.config.audit_log_level == "detailed"
        advanced.reload()
        assert advanced.log_detail.currentData() == "detailed"
        advanced.log_detail.setCurrentIndex(0)
        advanced.log_detail.activated.emit(0)
        assert load_config(config_file).audit_log_level == "normal"
    finally:
        window.close()
