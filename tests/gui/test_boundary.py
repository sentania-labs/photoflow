'The architectural invariant of the documented contract, enforced as a build failure.'

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src" / "photoflow"
GUI_ROOT = SOURCE_ROOT / "gui"

#: Import roots that mean Qt. `PySide6` is the dependency the documented contract
#: authorized; the others are the frameworks a future contributor might
#: plausibly reach for, and each would break the same three things.
QT_ROOTS = frozenset({"PySide6", "PyQt5", "PyQt6", "PySide2", "shiboken6"})

#: The GUI package, as an import root.
GUI_MODULE = "photoflow.gui"


def _core_modules() -> list[Path]:
    """Every module under `src/photoflow/` that is not part of the GUI."""
    return sorted(
        path
        for path in SOURCE_ROOT.rglob("*.py")
        if GUI_ROOT not in path.parents and path != GUI_ROOT
    )


def _gui_modules() -> list[Path]:
    return sorted(GUI_ROOT.rglob("*.py"))


def _imported_roots(path: Path) -> set[str]:
    """Every module name imported by `path`, as written.

    Covers both `import x.y` and `from x.y import z`. A relative import
    (`from . import x`) has `node.module` of None or a non-zero level and
    cannot name another top-level package, so it is skipped rather than
    misread as an absolute one.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                names.add(node.module)
    return names


def _matches(imported: str, root: str) -> bool:
    """True if `imported` is `root` or a submodule of it.

    Compared on dotted-segment boundaries so that `photoflow.guidance` is not
    read as a hit on `photoflow.gui`.
    """
    return imported == root or imported.startswith(root + ".")


def _describe(path: Path) -> str:
    return str(path.relative_to(SOURCE_ROOT.parent.parent))


def test_the_walk_finds_the_modules_it_claims_to_check() -> None:
    """Guard against the whole file passing because it found nothing.

    A rename that moved the source tree would otherwise turn every assertion
    below into a loop over an empty list, and this file would go green while
    checking nothing at all. That is the standard way an invariant test stops
    being one.
    """
    core = _core_modules()
    assert core, f"no core modules found under {SOURCE_ROOT}"
    assert len(core) >= 8, f"expected the Phase 1a core, found only {len(core)} modules"
    assert any(path.name == "cli.py" for path in core)
    assert any(path.name == "adapter.py" for path in core)
    assert GUI_ROOT.is_dir(), f"the GUI package is missing at {GUI_ROOT}"
    assert _gui_modules(), "the GUI package has no modules"


@pytest.mark.parametrize("module", _core_modules(), ids=_describe)
def test_no_core_module_imports_qt(module: Path) -> None:
    """A core module importing Qt breaks the CLI, the scheduled task, and this suite.

    All three of those run in environments with no PySide6 installed. This
    test runs in one of them.
    """
    offenders = sorted(
        imported
        for imported in _imported_roots(module)
        for root in QT_ROOTS
        if _matches(imported, root)
    )
    assert not offenders, (
        f"{_describe(module)} imports {', '.join(offenders)}. No module outside "
        f"photoflow/gui/ may import Qt: the headless CLI, the Windows scheduled "
        f"task, and this test suite all run without PySide6 installed. Whatever "
        f"this module needs from the GUI belongs on the GUI side of the seam."
    )


@pytest.mark.parametrize("module", _core_modules(), ids=_describe)
def test_no_core_module_imports_the_gui_package(module: Path) -> None:
    """Dependency points one way: gui depends on core, never the reverse."""
    offenders = sorted(
        imported
        for imported in _imported_roots(module)
        if _matches(imported, GUI_MODULE)
    )
    assert not offenders, (
        f"{_describe(module)} imports {', '.join(offenders)}. The dependency runs "
        f"one way: photoflow.gui imports photoflow.*, never the reverse. A core "
        f"module reaching into the GUI drags Qt in transitively and erodes the "
        f"same boundary by a slower route."
    )


def test_the_gui_actually_reuses_the_core() -> None:
    """The other direction, so the rule is not satisfied by isolation.

    A `gui/` package that imported nothing from `photoflow` would pass every
    assertion above while having reimplemented the seam instead of reusing
    it, which is the outcome the documented contract's in-process ruling exists to
    prevent.
    """
    imported: set[str] = set()
    for module in _gui_modules():
        imported |= _imported_roots(module)

    from_core = {
        name
        for name in imported
        if _matches(name, "photoflow") and not _matches(name, GUI_MODULE)
    }
    assert from_core, (
        "no module under photoflow/gui/ imports the photoflow core. The GUI is "
        "supposed to run the existing core on a worker thread, not carry its own "
        "copy of it."
    )


def test_qt_is_confined_to_the_gui_package() -> None:
    """State the invariant once more as a whole-tree claim, not per module.

    The parametrized tests above check each module in isolation. This one
    fails if Qt appears anywhere outside `gui/` at all, which is the sentence
    the documented contract actually wrote, and it keeps saying so even if the
    parametrization is ever changed to a subset.
    """
    outside = {
        _describe(module)
        for module in _core_modules()
        for imported in _imported_roots(module)
        for root in QT_ROOTS
        if _matches(imported, root)
    }
    assert outside == set(), f"Qt imported outside photoflow/gui/: {sorted(outside)}"
