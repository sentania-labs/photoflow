import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_gui_and_build_dependencies_are_optional() -> None:
    with (ROOT / "pyproject.toml").open("rb") as pyproject_file:
        project = tomllib.load(pyproject_file)["project"]

    core_names = {dependency.split(">=", 1)[0].lower() for dependency in project["dependencies"]}
    extras = project["optional-dependencies"]

    assert "pyside6" not in core_names
    assert "pyinstaller" not in core_names
    assert any(dependency.startswith("PySide6>=") for dependency in extras["gui"])
    assert any(dependency.startswith("pyinstaller>=") for dependency in extras["build"])


def test_shared_windows_build_installs_gui_and_build_extras() -> None:
    script = (ROOT / "tools" / "build_windows_artifact.ps1").read_text(encoding="utf-8")

    assert "pip', 'install', '.[gui,build,faces]'" in script


def test_heic_decoder_is_the_decode_only_package_and_the_licence_is_mit() -> None:
    with (ROOT / "pyproject.toml").open("rb") as pyproject_file:
        project = tomllib.load(pyproject_file)["project"]

    core_names = {dependency.split(">=", 1)[0].lower() for dependency in project["dependencies"]}

    # pillow-heif's wheels bundle the GPL x265 encoder; pi-heif is the
    # decode-only build, which is what lets the project carry the MIT licence.
    assert "pi-heif" in core_names
    assert "pillow-heif" not in core_names
    assert project["license"] == "MIT"


def test_no_hevc_encoder_is_available_to_the_build() -> None:
    import pytest

    pi_heif = pytest.importorskip("pi_heif")
    info = pi_heif.libheif_info()
    assert "x265" not in " ".join(str(value) for value in info.values()).lower()
    assert set(info["encoders"]) <= {"mask"}
