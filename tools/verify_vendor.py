#!/usr/bin/env python3
"""Verify vendored file integrity and the single import seam."""

from __future__ import annotations

import argparse
import ast
import hashlib
import re
import sys
from pathlib import Path

VENDORED_PACKAGES = frozenset({"foundation", "icloudpd", "pyicloud_ipd"})
ALLOWED_IMPORTER = Path("src/photoflow/icloud/adapter.py")
CHECKSUM_RE = re.compile(r"^([0-9a-f]{64})  (third_party/\S+)$")


def load_checksums(manifest: Path) -> dict[Path, str]:
    checksums: dict[Path, str] = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        match = CHECKSUM_RE.match(line)
        if match:
            digest, path = match.groups()
            checksums[Path(path)] = digest
    if not checksums:
        raise ValueError(f"no checksums found in {manifest}")
    return checksums


def verify_checksums(root: Path) -> list[str]:
    expected = load_checksums(root / "third_party" / "MANIFEST.md")
    actual_paths = {
        path.relative_to(root)
        for path in (root / "third_party").rglob("*")
        if path.is_file()
        and path.name != "MANIFEST.md"
        and "__pycache__" not in path.parts
        and path.suffix not in {".pyc", ".pyo"}
    }
    errors: list[str] = []
    for path in sorted(expected.keys() | actual_paths):
        if path not in expected:
            errors.append(f"unmanifested vendor file: {path.as_posix()}")
            continue
        if path not in actual_paths:
            errors.append(f"missing vendor file: {path.as_posix()}")
            continue
        digest = hashlib.sha256((root / path).read_bytes()).hexdigest()
        if digest != expected[path]:
            errors.append(f"checksum mismatch: {path.as_posix()}")
    return errors


def imported_roots(tree: ast.AST) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.partition(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.partition(".")[0])
    return roots


def verify_seam(root: Path) -> list[str]:
    errors: list[str] = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if relative.parts[0] == "third_party" or relative == ALLOWED_IMPORTER:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(relative))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            errors.append(f"cannot inspect {relative.as_posix()}: {exc}")
            continue
        forbidden = imported_roots(tree) & VENDORED_PACKAGES
        if forbidden:
            names = ", ".join(sorted(forbidden))
            errors.append(f"forbidden vendor import in {relative.as_posix()}: {names}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    root = args.root.resolve()
    errors = verify_checksums(root) + verify_seam(root)
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("vendor checksums and import seam verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
