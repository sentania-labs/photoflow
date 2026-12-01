#!/usr/bin/env python3
"""Report whether a newer icloudpd tag or GitHub release exists."""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request

PINNED_TAG = "v1.34.0"
API_ROOT = "https://api.github.com/repos/icloud-photos-downloader/icloud_photos_downloader"
VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def version(tag: str) -> tuple[int, int, int] | None:
    match = VERSION_RE.match(tag)
    return tuple(map(int, match.groups())) if match else None


def fetch_names(endpoint: str, timeout: float) -> list[str]:
    request = urllib.request.Request(
        f"{API_ROOT}/{endpoint}?per_page=100",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "photoflow-vendor-check"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    key = "name" if endpoint == "tags" else "tag_name"
    return [item[key] for item in payload if key in item]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args(argv)
    names: set[str] = set()
    failures: list[str] = []
    for endpoint in ("tags", "releases"):
        try:
            names.update(fetch_names(endpoint, args.timeout))
        except (OSError, ValueError, urllib.error.HTTPError) as exc:
            failures.append(f"{endpoint}: {exc}")
    if not names:
        print("upstream check unavailable, no drift conclusion: " + "; ".join(failures), file=sys.stderr)
        return 2
    pinned = version(PINNED_TAG)
    newer = sorted((name for name in names if version(name) and version(name) > pinned), key=version)
    if newer:
        print(f"newer upstream tag or release available: {newer[-1]} (pinned {PINNED_TAG})", file=sys.stderr)
        return 1
    if failures:
        print("partial upstream check: " + "; ".join(failures), file=sys.stderr)
    print(f"no tag or release newer than {PINNED_TAG}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
