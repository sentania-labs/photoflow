"The face pass's own ONNX thread cap, so it does not oversubscribe the cores the documented contract. No Qt, no models."

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from photoflow import faces, prepare
from photoflow.catalog import Catalog
from photoflow.faces import ModelsStatus, OnnxFaceEngine, ensure_local_profile, thread_cap
from photoflow.prepare import Foreground, Preparation
from prepare_helpers import FakeFaces, RecordingSink, library, make_config


def test_the_cap_is_half_the_cores_between_one_and_four() -> None:
    assert [thread_cap(cpus) for cpus in (1, 2, 3, 4, 6, 8, 16, 64)] == [1, 1, 1, 2, 3, 4, 4, 4]
    assert 1 <= thread_cap() <= 4


class _Options:
    def __init__(self) -> None:
        self.log_severity_level = 0
        self.intra_op_num_threads = 0
        self.inter_op_num_threads = 0
        self.execution_mode = None


class _Session:
    sessions: list["_Session"] = []

    def __init__(self, path, options, providers) -> None:
        self.path, self.options, self.providers = path, options, providers
        _Session.sessions.append(self)

    def get_inputs(self):
        return [types.SimpleNamespace(name="input")]

    def get_outputs(self):
        return [types.SimpleNamespace(name="out")]


@pytest.fixture
def fake_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    runtime = types.ModuleType("onnxruntime")
    runtime.SessionOptions = _Options
    runtime.InferenceSession = _Session
    runtime.ExecutionMode = types.SimpleNamespace(ORT_SEQUENTIAL="sequential")
    runtime.__version__ = "0.0-test"
    monkeypatch.setitem(sys.modules, "onnxruntime", runtime)
    monkeypatch.setattr(
        faces, "models_status", lambda directory=None: ModelsStatus(tmp_path, tuple(m.label for m in faces.MODELS), (), "0.0-test")
    )
    _Session.sessions = []
    return runtime


def test_the_engine_gives_the_runtime_its_cap_for_both_models(fake_runtime) -> None:
    engine = OnnxFaceEngine(threads=2)
    assert engine.threads == 2
    assert len(_Session.sessions) == 2, "the detector and the embedder"
    for session in _Session.sessions:
        assert session.options.intra_op_num_threads == 2, "inside an operator"
        assert session.options.inter_op_num_threads == 1, "one operator at a time"
        assert session.options.execution_mode == "sequential"
        assert session.providers == ["CPUExecutionProvider"]


def test_with_no_cap_the_runtime_keeps_its_own_default_for_a_persons_own_scan(fake_runtime) -> None:
    engine = OnnxFaceEngine()
    assert engine.threads is None
    assert all(session.options.intra_op_num_threads == 0 and session.options.inter_op_num_threads == 0 for session in _Session.sessions)


class Recording(FakeFaces):
    built: list[int | None] = []

    def __init__(self, *, min_score: float = 0.0, threads: int | None = None) -> None:
        super().__init__()
        self.threads = threads
        Recording.built.append(threads)


def test_the_background_pass_builds_its_engine_for_the_cap_that_holds_and_remakes_it_when_that_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    Recording.built = []
    monkeypatch.setattr(faces, "OnnxFaceEngine", Recording)
    monkeypatch.setattr(prepare._Faces, "slice", 2)
    cap = {"threads": 3}
    config = make_config(tmp_path, ai=True)
    sink = RecordingSink()
    with Catalog(config.catalog_path) as catalog:
        ensure_local_profile(catalog, sink=RecordingSink())
        library(catalog, config, 8)
        scanned: list[int | None] = []
        detect = FakeFaces.detect

        def watching(self, image):
            scanned.append(getattr(self, "threads", None))
            cap["threads"] = 1
            return detect(self, image)

        monkeypatch.setattr(Recording, "detect", watching)
        prep = Preparation(config, catalog=catalog, sink=sink, face_threads=lambda foreground: cap["threads"])
        assert prep.sweep() is True
        assert Recording.built == [3, 1], "built for the cap in force, and again when it dropped to one thread"
        assert scanned[0] == 3 and scanned[-1] == 1 and len(scanned) == 8, "every photo scanned, once, by the engine of its moment"
        assert len(catalog.face_scans()) == 8


def test_while_a_check_runs_the_face_pass_gets_one_thread() -> None:
    assert prepare._face_threads(Foreground(checking=True)) == 1
    assert prepare._face_threads(Foreground()) == thread_cap()
