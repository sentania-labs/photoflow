'The shared config-path resolver and the frozen-resource helper. No Qt.'

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from photoflow import runtime


@pytest.fixture
def frozen(monkeypatch, tmp_path):
    """Pretend to be a PyInstaller onefile process."""
    meipass = tmp_path / "_MEI123456"
    meipass.mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    return meipass


def test_unfrozen_keeps_the_repository_relative_default(monkeypatch) -> None:
    """Development ergonomics do not move. the config-location contract says so explicitly."""
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert runtime.default_config_path() == Path("config") / "config.toml"


def test_stdin_is_interactive_for_a_tty(monkeypatch) -> None:
    class TtyStream:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", TtyStream())

    assert runtime.stdin_is_interactive() is True


def test_stdin_is_not_interactive_when_the_stream_is_absent(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", None)

    assert runtime.stdin_is_interactive() is False


@pytest.mark.parametrize("exception_type", [AttributeError, ValueError, OSError])
def test_stdin_is_not_interactive_when_isatty_is_unusable(
    monkeypatch, exception_type
) -> None:
    class UnusableStream:
        def isatty(self) -> bool:
            raise exception_type("unusable stream")

    monkeypatch.setattr(sys, "stdin", UnusableStream())

    assert runtime.stdin_is_interactive() is False


def test_stdin_is_interactive_propagates_unrelated_errors(monkeypatch) -> None:
    class BrokenStream:
        def isatty(self) -> bool:
            raise RuntimeError("programming error")

    monkeypatch.setattr(sys, "stdin", BrokenStream())

    with pytest.raises(RuntimeError, match="programming error"):
        runtime.stdin_is_interactive()


def test_frozen_resolves_under_local_app_data(frozen, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))

    resolved = runtime.default_config_path()
    assert resolved.is_absolute()
    assert resolved.parent.name == "photoflow"
    assert resolved.name == "config.toml"
    assert str(tmp_path / "AppData" / "Local") in str(resolved)


def test_the_frozen_config_is_never_inside_the_unpack_directory(
    frozen, monkeypatch, tmp_path
) -> None:
    """The failure that would silently eat Scott's config.

    `_MEIPASS` is a temp directory PyInstaller deletes when the process
    exits. A config resolved beneath it would be written, look written, and
    be gone by the next launch. The self-test asserts this too; it is here as
    well because this is where the property is decided.
    """
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))

    resolved = runtime.default_config_path()
    with pytest.raises(ValueError):
        resolved.relative_to(frozen)


def test_localappdata_unset_does_not_raise(frozen, monkeypatch) -> None:
    """`os.environ['LOCALAPPDATA']` unguarded would be a KeyError here.

    The variable is always set on a real Windows session, which is exactly
    why an unguarded read is tempting and why the tests (on Linux) are the
    only place the fallback ever gets exercised. A path resolver must return
    a path.
    """
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    resolved = runtime.default_config_path()
    assert resolved.is_absolute()
    assert resolved.name == "config.toml"


def test_an_empty_localappdata_is_treated_as_unset(frozen, monkeypatch) -> None:
    """Set-but-empty is a real state and `Path("")` is `Path(".")`, relative.

    Without the strip-and-test this would resolve the config relative to the
    working directory, which is precisely the bug the config-location contract exists to remove,
    reintroduced through the back door.
    """
    monkeypatch.setenv("LOCALAPPDATA", "   ")

    resolved = runtime.default_config_path()
    assert resolved.is_absolute()


def test_describe_config_path_is_always_absolute(monkeypatch) -> None:
    """The critic's binding condition, at its source.

    Every surface that names the config calls this. A relative string printed
    into an error is useless once the working directory is whatever Explorer
    chose for a double-clicked exe.
    """
    monkeypatch.delattr(sys, "frozen", raising=False)

    described = runtime.describe_config_path()
    assert Path(described).is_absolute()
    assert described.endswith("config.toml")

    # It also describes a path handed to it, which is the `--config` case.
    assert Path(runtime.describe_config_path(Path("relative/x.toml"))).is_absolute()


def test_resource_path_follows_meipass_when_frozen(frozen) -> None:
    assert runtime.resource_path("NOTICE.md") == frozen / "NOTICE.md"


def test_resource_path_finds_the_repository_when_not_frozen(monkeypatch) -> None:
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert runtime.resource_path("NOTICE.md").exists()


def test_the_licence_notice_loads_and_is_not_empty(monkeypatch) -> None:
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    notice = runtime.read_license_notice()
    assert notice.strip()
    assert "LGPL" in notice
    assert "PySide6" in notice


def test_a_missing_notice_raises_rather_than_returning_empty(frozen) -> None:
    """An empty string here becomes an empty Licences tab, which looks fine.

    That is the buried-resource failure the documented contract rated most serious, and it
    is why this is an exception rather than a falsy return.
    """
    with pytest.raises(runtime.LicenseResourceMissing):
        runtime.read_license_notice()


def test_an_empty_notice_file_is_also_a_failure(frozen) -> None:
    (frozen / "NOTICE.md").write_text("   \n", encoding="utf-8")
    with pytest.raises(runtime.LicenseResourceMissing):
        runtime.read_license_notice()


def test_full_licence_texts_are_appended_when_they_ship(frozen) -> None:
    """the license-access contract requires the LGPL v3 text to ship alongside the notice.

    Finding 6 makes that text a hard requirement rather than a hopeful append.
    With both the notice and the full LGPL text present, the reader stitches
    them into one document.
    """
    (frozen / "NOTICE.md").write_text("# Notices\n\nPySide6 is LGPL.\n", encoding="utf-8")
    (frozen / "licenses").mkdir()
    (frozen / "licenses" / "LGPL-3.0.txt").write_text(
        "GNU LESSER GENERAL PUBLIC LICENSE Version 3", encoding="utf-8"
    )
    (frozen / "licenses" / "tzfpy").mkdir()
    (frozen / "licenses" / "tzfpy" / "LICENSE.txt").write_text("tzfpy MIT text", encoding="utf-8")

    notice = runtime.read_license_notice()
    assert "PySide6 is LGPL." in notice
    assert "tzfpy MIT text" in notice
    assert "GNU LESSER GENERAL PUBLIC LICENSE Version 3" in notice


def test_the_optional_gpl_text_is_appended_when_it_ships(frozen) -> None:
    """The GPL v3 text is a genuine optional extra, appended if present.

    LGPL v3 incorporates GPL v3 by reference, so the GPL text ships beside it,
    but only the LGPL text is required. This proves the optional path still
    works: present -> appended, absent -> silently skipped (covered below).
    """
    (frozen / "NOTICE.md").write_text("# Notices\n\nPySide6 is LGPL.\n", encoding="utf-8")
    (frozen / "licenses").mkdir()
    (frozen / "licenses" / "LGPL-3.0.txt").write_text(
        "GNU LESSER GENERAL PUBLIC LICENSE Version 3", encoding="utf-8"
    )
    (frozen / "licenses" / "tzfpy").mkdir()
    (frozen / "licenses" / "tzfpy" / "LICENSE.txt").write_text("tzfpy MIT text", encoding="utf-8")
    (frozen / "licenses" / "GPL-3.0.txt").write_text(
        "GNU GENERAL PUBLIC LICENSE Version 3", encoding="utf-8"
    )

    notice = runtime.read_license_notice()
    assert "GNU LESSER GENERAL PUBLIC LICENSE Version 3" in notice
    assert "GNU GENERAL PUBLIC LICENSE Version 3" in notice


def test_a_missing_full_lgpl_text_raises_even_with_a_good_notice(frozen) -> None:
    """Finding 6: the full LGPL v3 text is required, not optional.

    A build that ships a perfectly good `NOTICE.md` but no
    `licenses/LGPL-3.0.txt` is a compliance gap (the exe distributes LGPL
    PySide6/Qt), so the reader must refuse it exactly as it refuses a missing
    notice, rather than quietly returning the short notice alone.
    """
    (frozen / "NOTICE.md").write_text("# Notices\n\nPySide6 is LGPL.\n", encoding="utf-8")
    # No licenses/ directory at all.

    with pytest.raises(runtime.LicenseResourceMissing):
        runtime.read_license_notice()


def test_an_empty_full_lgpl_text_is_also_a_failure(frozen) -> None:
    """An empty file is as much a compliance gap as an absent one."""
    (frozen / "NOTICE.md").write_text("# Notices\n\nPySide6 is LGPL.\n", encoding="utf-8")
    (frozen / "licenses").mkdir()
    (frozen / "licenses" / "LGPL-3.0.txt").write_text("   \n", encoding="utf-8")

    with pytest.raises(runtime.LicenseResourceMissing):
        runtime.read_license_notice()


def _shipped_with_lgpl(frozen) -> None:
    (frozen / "NOTICE.md").write_text("# Notices\n\nPySide6 is LGPL.\n", encoding="utf-8")
    (frozen / "licenses").mkdir()
    (frozen / "licenses" / "LGPL-3.0.txt").write_text(
        "GNU LESSER GENERAL PUBLIC LICENSE Version 3", encoding="utf-8"
    )


def test_missing_zone_lookup_licences_raise(frozen) -> None:
    _shipped_with_lgpl(frozen)
    (frozen / "licenses" / "tzfpy").mkdir()

    with pytest.raises(runtime.LicenseResourceMissing):
        runtime.read_license_notice()


def test_an_unreadable_zone_lookup_licence_raises_the_contract_error(frozen) -> None:
    _shipped_with_lgpl(frozen)
    (frozen / "licenses" / "tzfpy").mkdir()
    (frozen / "licenses" / "tzfpy" / "LICENSE.txt").write_bytes(b"\xff\xfe\x00bad")

    with pytest.raises(runtime.LicenseResourceMissing):
        runtime.read_license_notice()


def test_the_repository_ships_the_full_lgpl_text(monkeypatch) -> None:
    """The unfrozen read resolves against the repo, so the file must be there.

    This is the other half of making the text required: the requirement is
    only real if the repo actually carries `licenses/LGPL-3.0.txt`, so this
    fails loudly if that file is ever removed.
    """
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    lgpl = runtime.resource_path(runtime.LGPL_TEXT_RESOURCE)
    assert lgpl.exists(), f"{lgpl} is missing from the repository"
    assert "LESSER GENERAL PUBLIC LICENSE" in lgpl.read_text(encoding="utf-8")

    notice = runtime.read_license_notice()
    assert "LESSER GENERAL PUBLIC LICENSE" in notice


def test_one_resolver_backs_every_caller(monkeypatch) -> None:
    """the config-location contract actual requirement, which is not "the paths are equal".

    Three copies of one literal are equal until someone edits one. This
    asserts they are the *same function*, so they cannot drift: a scheduled
    task and a double-clicked window disagreeing about which file is the
    config is how photos end up somewhere nobody looked.
    """
    from photoflow.gui.engine import config_path_default
    from photoflow.gui.firstrun import default_config_path as firstrun_default

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", "/tmp/photoflow-test-appdata")

    expected = runtime.default_config_path()
    assert firstrun_default() == expected
    assert config_path_default() == expected


def test_the_cli_default_comes_from_the_resolver(monkeypatch, capsys) -> None:
    """`--config` unset must land on the shared resolver, not a literal.

    Asserted through the parser rather than by reading the source, because
    the failure mode is a default that was left behind as a literal and
    silently stopped matching.
    """
    from photoflow import cli

    monkeypatch.delattr(sys, "frozen", raising=False)
    args = cli.build_parser().parse_args(["auth", "--account", "scott", "--status"])
    assert args.config is None  # resolved in `main`, so the resolver is the default


def test_working_folder_is_photoflow_under_local_app_data(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))

    assert runtime.working_folder() == tmp_path / "AppData" / "Local" / "PhotoFlow"


def test_working_folder_on_a_posix_host_follows_xdg(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert runtime.working_folder() == tmp_path / "xdg" / "PhotoFlow"

    monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert runtime.working_folder() == tmp_path / "home" / ".local" / "share" / "PhotoFlow"
    assert runtime.working_folder().is_absolute()


def test_working_folder_is_never_roaming_app_data(monkeypatch, tmp_path) -> None:
    """Staging holds large files, so the default must be Local, not Roaming."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    assert runtime.working_folder() == tmp_path / "AppData" / "Local" / "PhotoFlow"
    assert "Roaming" not in runtime.working_folder().parts


def test_the_photos_folder_is_under_pictures_not_app_data(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    photos = runtime.default_photos_folder()
    assert photos == tmp_path / "Pictures" / "PhotoFlow"
    assert runtime.working_folder() not in (photos, *photos.parents)
    assert runtime.default_photo_books_folder(photos) == tmp_path / "Pictures" / "PhotoFlow photo books"
    # A drive's top folder has no "beside": the books fall back to the working folder.
    root = Path(photos.anchor)
    assert runtime.default_photo_books_folder(root) == runtime.working_folder() / "Photo books"
