#!/usr/bin/env python3
"""Validate a release tag and stamp its version into src/photoflow/_version.py.

release.yml calls this so the tag rules live in one tested place:

  release_tag.py validate REF_TYPE REF_NAME   print X.Y.Z for a vX.Y.Z tag ref
  release_tag.py stamp VERSION FILE           write __version__ into FILE
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

TAG_RE = re.compile(r"^v(\d+\.\d+\.\d+)$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def version_from_ref(ref_type: str, ref_name: str) -> str:
    if ref_type != "tag":
        raise ValueError(
            f"release runs only on a tag, not a {ref_type or 'missing'} ref; "
            f"push an annotated vX.Y.Z tag on main (ref is {ref_name})"
        )
    match = TAG_RE.fullmatch(ref_name)
    if not match:
        raise ValueError(f"tag {ref_name} is not of the form vX.Y.Z")
    return match.group(1)


def stamp_version(path: Path, version: str) -> None:
    if not VERSION_RE.fullmatch(version):
        raise ValueError(f"version {version} is not of the form X.Y.Z")
    if not path.is_file():
        raise ValueError(f"{path} does not exist; run from the repository root")
    path.write_text(f'__version__ = "{version}"\n', encoding="ascii")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    validate = sub.add_parser("validate")
    validate.add_argument("ref_type")
    validate.add_argument("ref_name")
    stamp = sub.add_parser("stamp")
    stamp.add_argument("version")
    stamp.add_argument("file", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            print(version_from_ref(args.ref_type, args.ref_name))
        else:
            stamp_version(args.file, args.version)
            print(args.file.read_text(encoding="ascii"), end="")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
