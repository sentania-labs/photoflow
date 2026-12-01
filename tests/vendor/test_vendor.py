from __future__ import annotations

import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load_verifier():
    spec = importlib.util.spec_from_file_location("verify_vendor", ROOT / "tools/verify_vendor.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VendorTests(unittest.TestCase):
    def test_checksums_and_import_seam(self) -> None:
        verifier = load_verifier()
        self.assertEqual([], verifier.verify_checksums(ROOT))
        self.assertEqual([], verifier.verify_seam(ROOT))

    def test_import_closure_without_installed_pyicloud(self) -> None:
        script = """
import importlib.util
import pathlib
import sys
import types

vendor = pathlib.Path(sys.argv[1]).resolve()
assert importlib.util.find_spec("pyicloud_ipd") is None
for dependency in ("keyring", "srp"):
    if importlib.util.find_spec(dependency) is None:
        sys.modules[dependency] = types.ModuleType(dependency)
if importlib.util.find_spec("tzlocal") is None:
    tzlocal = types.ModuleType("tzlocal")
    tzlocal.get_localzone = lambda: None
    sys.modules["tzlocal"] = tzlocal
sys.path.insert(0, str(vendor))
from pyicloud_ipd import PyiCloudService
import foundation
import icloudpd.paths
import pyicloud_ipd
for module in (foundation, icloudpd.paths, pyicloud_ipd):
    assert pathlib.Path(module.__file__).resolve().is_relative_to(vendor)
assert PyiCloudService.__module__ == "pyicloud_ipd.base"
"""
        subprocess.run(
            [sys.executable, "-I", "-c", script, str(ROOT / "third_party")],
            cwd=ROOT,
            check=True,
        )


if __name__ == "__main__":
    unittest.main()
