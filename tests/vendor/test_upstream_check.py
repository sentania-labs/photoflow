from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load_checker():
    spec = importlib.util.spec_from_file_location(
        "check_upstream_tags", ROOT / "tools/check_upstream_tags.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class UpstreamCheckTests(unittest.TestCase):
    def test_release_version_parsing(self) -> None:
        checker = load_checker()
        self.assertEqual((1, 34, 0), checker.version("v1.34.0"))
        self.assertEqual((2, 0, 0), checker.version("2.0.0"))
        self.assertIsNone(checker.version("v1.33.0-beta.1"))


if __name__ == "__main__":
    unittest.main()
