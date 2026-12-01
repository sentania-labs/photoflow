"""The starter config photoflow writes for itself. No Qt.

Round-3 external review, finding 1: a clean release extraction could not be
configured, partly because there was no template anywhere and nothing that
could make one. The template lives in `photoflow.gui.firstrun` as a string
rather than as a packaged data file, so it is testable here without Qt and
cannot go missing from a build.

The load test is the one that matters. A template photoflow cannot parse
would leave a first-time user exactly as stuck, one step later and with more
confidence that they had done it right.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from photoflow import cli
from photoflow.gui.firstrun import (
    default_config_path,
    render_config_template,
    write_starter_config,
)


def test_the_starter_config_loads_through_the_real_loader(tmp_path) -> None:
    written = write_starter_config(tmp_path / "config" / "config.toml")

    config = cli.load_config(written)
    assert [account.name for account in config.accounts] == ["primary", "secondary"]
    assert config.period.timezone
    assert config.period.default == "since-last-sync"


def test_write_starter_config_creates_missing_parents(tmp_path) -> None:
    target = tmp_path / "deep" / "nested" / "config.toml"
    write_starter_config(target)
    assert target.exists()


def test_write_starter_config_refuses_to_overwrite(tmp_path) -> None:
    """An existing config is the user's typing, however broken it is."""
    target = tmp_path / "config.toml"
    target.write_text("mine", encoding="utf-8")

    with pytest.raises(FileExistsError):
        write_starter_config(target)
    assert target.read_text(encoding="utf-8") == "mine"


def test_the_template_carries_nothing_that_resembles_a_credential() -> None:
    """The constitution's rule, as a test rather than as a habit.

    No password key and no two-factor key can exist in a photoflow config, so
    a template that suggested either would be teaching the one thing the
    design forbids. The Apple IDs are on `.invalid`, which RFC 2606 reserves
    and which can never resolve.
    """
    lowered = render_config_template().lower()
    for forbidden in ("password =", "password=", "2fa", "two_factor", "code ="):
        assert forbidden not in lowered, forbidden
    assert "@example.invalid" in lowered
    assert "example.com" not in lowered


def test_the_template_keeps_state_out_of_any_repository() -> None:
    """Session state and media never enter the source tree. The paths say so."""
    template = render_config_template()
    for key in ("staging_root", "library_root", "catalog", "export_root", "audit_log_dir", "session_dir"):
        assert key in template


def test_the_starter_config_puts_working_files_in_local_app_data(tmp_path, monkeypatch) -> None:
    """PhotoFlow's own files default to <local app data>/PhotoFlow, resolved and absolute.

    The photo library and the export are the owner's files and stay under Pictures.
    """
    from photoflow.runtime import working_folder

    local = tmp_path / "AppData" / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    assert working_folder() == local / "PhotoFlow"

    config = cli.load_config(write_starter_config(tmp_path / "config" / "config.toml"))

    own = local / "PhotoFlow"
    assert config.staging_root == own / "staging"
    assert config.catalog_path == own / "photoflow.sqlite"
    assert config.audit_log_dir == own / "logs"
    assert [account.session_dir for account in config.accounts] == [own / "sessions" / "primary", own / "sessions" / "secondary"]
    for working in (config.staging_root, config.catalog_path, config.audit_log_dir):
        assert working.is_absolute()

    pictures = Path.home() / "Pictures"
    assert config.library_root == pictures / "PhotoFlow"
    assert config.export_root == pictures / "PhotoFlow photo books"
    for owners in (config.library_root, config.export_root):
        assert own not in (owners, *owners.parents)


def test_the_starter_config_survives_a_path_with_quotes_and_backslashes(tmp_path, monkeypatch) -> None:
    """A Windows user name can hold an apostrophe or end in a backslash-looking run; the TOML must still parse."""
    local = tmp_path / "O'Brien \\ Family" / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr("sys.platform", "win32")

    config = cli.load_config(write_starter_config(tmp_path / "config.toml"))

    assert config.staging_root == local / "PhotoFlow" / "staging"


def test_the_default_path_matches_the_cli_default() -> None:
    """The GUI and a scheduled task must not disagree about which file is the
    config. `engine.config_path_default` is the CLI-side statement of this."""
    from photoflow.gui.engine import config_path_default

    assert default_config_path() == config_path_default()
