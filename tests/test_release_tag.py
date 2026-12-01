import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "release_tag.py"

_spec = importlib.util.spec_from_file_location("release_tag", SCRIPT)
release_tag = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_tag)


def run(*args):
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *args],
        capture_output=True,
        text=True,
    )


def test_stable_tag_yields_its_version():
    result = run("validate", "tag", "v0.7.0")
    assert result.returncode == 0
    assert result.stdout.strip() == "0.7.0"


def test_multi_digit_components_are_kept():
    assert release_tag.version_from_ref("tag", "v10.20.30") == "10.20.30"


@pytest.mark.parametrize(
    "name",
    ["v1.2", "v1.2.3rc1", "1.2.3", "v1.2.3.4", "v1.2.3-dev", "v1.2.3\n", "vx.y.z", ""],
)
def test_malformed_tags_are_refused(name):
    result = run("validate", "tag", name)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "vX.Y.Z" in result.stderr


@pytest.mark.parametrize("ref_type", ["branch", ""])
def test_a_non_tag_ref_is_refused(ref_type):
    result = run("validate", ref_type, "v1.2.3")
    assert result.returncode == 1
    assert result.stdout == ""
    assert "only on a tag" in result.stderr


def test_stamp_writes_the_version_module(tmp_path):
    target = tmp_path / "_version.py"
    target.write_text('__version__ = "0.7.0.dev4"\n', encoding="utf-8")
    result = run("stamp", "1.2.3", str(target))
    assert result.returncode == 0
    assert target.read_text(encoding="ascii") == '__version__ = "1.2.3"\n'
    namespace = {}
    exec(target.read_text(encoding="ascii"), namespace)
    assert namespace["__version__"] == "1.2.3"


@pytest.mark.parametrize("odd", ["", "garbage without a version", "# only a comment\n"])
def test_stamp_replaces_an_odd_version_file(tmp_path, odd):
    target = tmp_path / "_version.py"
    target.write_text(odd, encoding="utf-8")
    assert run("stamp", "1.2.3", str(target)).returncode == 0
    assert target.read_text(encoding="ascii") == '__version__ = "1.2.3"\n'


def test_stamp_refuses_a_missing_file_and_does_not_create_it(tmp_path):
    target = tmp_path / "_version.py"
    result = run("stamp", "1.2.3", str(target))
    assert result.returncode == 1
    assert "does not exist" in result.stderr
    assert not target.exists()


@pytest.mark.parametrize("version", ["1.2", "1.2.3rc1", "1.2.3.dev4", 'x"; import os', ""])
def test_stamp_refuses_a_bad_version_and_leaves_the_file(tmp_path, version):
    target = tmp_path / "_version.py"
    target.write_text('__version__ = "0.7.0.dev4"\n', encoding="utf-8")
    result = run("stamp", version, str(target))
    assert result.returncode == 1
    assert target.read_text(encoding="utf-8") == '__version__ = "0.7.0.dev4"\n'


def test_the_repo_version_file_is_stamped_in_the_expected_shape(tmp_path):
    copy = tmp_path / "_version.py"
    copy.write_text((ROOT / "src" / "photoflow" / "_version.py").read_text(encoding="utf-8"))
    assert run("stamp", "9.8.7", str(copy)).returncode == 0
    assert copy.read_text(encoding="ascii") == '__version__ = "9.8.7"\n'
