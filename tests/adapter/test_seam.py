'The one-seam rule, enforced rather than documented.'

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from photoflow.icloud.adapter import vendored_packages

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src" / "photoflow"
ADAPTER = SOURCE_ROOT / "icloud" / "adapter.py"

_IMPORT = re.compile(
    r"^\s*(?:from\s+(?P<from>[\w.]+)\s+import|import\s+(?P<import>[\w.]+))",
    re.MULTILINE,
)


def _imported_roots(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8")
    roots: set[str] = set()
    for match in _IMPORT.finditer(text):
        module = match.group("from") or match.group("import")
        roots.add(module.split(".")[0])
    return roots


def test_only_the_adapter_imports_the_vendored_tree() -> None:
    vendored = set(vendored_packages())
    offenders = {
        path.relative_to(SOURCE_ROOT).as_posix(): sorted(_imported_roots(path) & vendored)
        for path in SOURCE_ROOT.rglob("*.py")
        if path != ADAPTER
    }
    offenders = {path: roots for path, roots in offenders.items() if roots}
    assert offenders == {}, f"vendored imports outside the adapter seam: {offenders}"


def test_the_adapter_does_not_import_the_vendored_tree_at_module_scope() -> None:
    # Importing upstream is a side-effecting act: PyiCloudService.__init__
    # authenticates over the network. Nothing should trigger that merely by
    # importing a photoflow module, and the tree may not be present at all in
    # a worktree that does not have review's slice yet.
    text = ADAPTER.read_text(encoding="utf-8")
    for match in _IMPORT.finditer(text):
        module = (match.group("from") or match.group("import")).split(".")[0]
        if module in set(vendored_packages()):
            line_start = text.rfind("\n", 0, match.start()) + 1
            indent = len(match.group(0)) - len(match.group(0).lstrip())
            assert indent > 0 or text[line_start] in " \t", (
                "vendored import must be inside a function, not at module scope"
            )


def test_the_vendored_closure_imports_as_top_level_packages() -> None:
    # The closure, not just pyicloud_ipd: the pinned tree imports `foundation`
    # and `icloudpd.paths` absolutely (services/photos.py:15-18, base.py:20-26),
    # so vendoring the single directory does not import in a clean
    # environment. This test is mandatory once the slices are integrated.
    for package in vendored_packages():
        assert importlib.util.find_spec(package) is not None, f"{package} is not importable"

    from photoflow.icloud.adapter import _import_upstream

    assert hasattr(_import_upstream(), "PyiCloudService")
