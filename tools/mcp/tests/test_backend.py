"""Unit tests for ``ArtBackend``, ``LibArtBackend`` pooling, ``frame`` and ``artdir`` libART discovery."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

import pytest
from fake_backend import FakeArtBackend

from art_mcp import artdir
from art_mcp.backend import (
    ART_ERR_TIMEOUT,
    ART_ERR_UNSUPPORTED,
    ArtBackend,
    BackendCommandError,
    BackendError,
    BackendTimeout,
    BackendUnsupported,
    LibArtBackend,
)
from art_mcp.frame import Rect, region_rect
from art_mcp.render.errors import RenderError
from art_mcp.render.export_ops import export_verb_args, output_format


@dataclass
class _StubResult:
    ok: bool
    data: Any = None
    error: str | None = None


class _StubError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class _StubEngine:
    """In-memory stand-in for ``artlib.Engine`` to test ``LibArtBackend`` pooling."""

    def __init__(self, *, delay: float = 0.0) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.closed = False
        self.delay = delay
        self.next_result: _StubResult | Exception | None = None

    def run(self, *args: Any) -> _StubResult:
        self.calls.append(args)
        if self.delay:
            time.sleep(self.delay)
        if isinstance(self.next_result, Exception):
            err = self.next_result
            self.next_result = None
            raise err
        if self.next_result is not None:
            res = self.next_result
            self.next_result = None
            return res
        verb = args[0]
        if verb == "get-version":
            return _StubResult(True, {"version": "1.26.test"})
        if verb == "get-info":
            return _StubResult(True, {"full_width": 6000, "full_height": 4000})
        return _StubResult(True, None)

    def close(self) -> None:
        self.closed = True


def test_protocol_conformance():
    assert isinstance(FakeArtBackend(), ArtBackend)
    assert isinstance(LibArtBackend(engine_factory=_StubEngine), ArtBackend)


def test_libart_backend_reuses_engine_and_skips_redundant_open_and_apply(tmp_path):
    created: list[_StubEngine] = []

    def factory() -> _StubEngine:
        eng = _StubEngine()
        created.append(eng)
        return eng

    img = tmp_path / "photo.arw"
    img.write_bytes(b"raw-v1")
    arp = tmp_path / "p.arp"
    arp.write_text("[Exposure]\nCompensation=0\n", encoding="utf-8")

    backend = LibArtBackend(engine_factory=factory, max_workers=2)
    with backend.session(img) as eng:
        assert eng.run("open", str(img)) == {}
        assert eng.run("apply", str(arp)) == {}
        assert eng.run("get-info") == {"full_width": 6000, "full_height": 4000}

    # Second session on the same unchanged file + same profile skips open & apply.
    with backend.session(img) as eng:
        assert eng.run("open", str(img)) == {}
        assert eng.run("apply", str(arp)) == {}
        assert eng.run("get-info") == {"full_width": 6000, "full_height": 4000}

    assert len(created) == 1
    assert [c[0] for c in created[0].calls] == ["open", "apply", "get-info", "get-info"]

    # Changing the profile triggers a fresh apply (but still no re-open).
    arp.write_text("[Exposure]\nCompensation=1\n", encoding="utf-8")
    with backend.session(img) as eng:
        eng.run("open", str(img))
        eng.run("apply", str(arp))

    assert [c[0] for c in created[0].calls] == ["open", "apply", "get-info", "get-info", "apply"]

    # Changing the image bytes triggers a fresh open and re-applies the profile.
    img.write_bytes(b"raw-v2-longer")
    with backend.session(img) as eng:
        eng.run("open", str(img))
        eng.run("apply", str(arp))

    assert [c[0] for c in created[0].calls] == ["open", "apply", "get-info", "get-info", "apply", "open", "apply"]

    backend.close()
    assert created[0].closed


def test_libart_backend_prefers_slot_with_matching_image(tmp_path):
    created: list[_StubEngine] = []

    def factory() -> _StubEngine:
        eng = _StubEngine()
        created.append(eng)
        return eng

    a = tmp_path / "a.arw"
    b = tmp_path / "b.arw"
    a.write_bytes(b"aaa")
    b.write_bytes(b"bbbb")

    backend = LibArtBackend(engine_factory=factory, max_workers=2)
    # Create two concurrent sessions so the pool holds two slots (one for a, one for b).
    with backend.session(a) as eng_a:
        eng_a.run("open", str(a))
        with backend.session(b) as eng_b:
            eng_b.run("open", str(b))

    assert len(created) == 2

    # Asking for `b` picks the slot that already has `b` open (no re-open).
    with backend.session(b) as eng:
        eng.run("open", str(b))
    with backend.session(a) as eng:
        eng.run("open", str(a))

    assert len(created[0].calls) == 1
    assert len(created[1].calls) == 1
    backend.close()
    assert all(e.closed for e in created)


def test_libart_backend_bounds_concurrency_to_max_workers(tmp_path):
    active = 0
    peak = 0
    lock = threading.Lock()

    class _TrackedEngine(_StubEngine):
        def run(self, *args: Any) -> _StubResult:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.05)
                return super().run(*args)
            finally:
                with lock:
                    active -= 1

    backend = LibArtBackend(engine_factory=_TrackedEngine, max_workers=2)
    threads = [threading.Thread(target=lambda: backend.run("get-version")) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert peak == 2
    backend.close()


def test_libart_backend_error_mapping():
    stub = _StubEngine()
    backend = LibArtBackend(engine_factory=lambda: stub, max_workers=1)

    stub.next_result = _StubResult(False, error="unknown command: sample-spots")
    with pytest.raises(BackendUnsupported):
        backend.run("sample-spots")

    stub.next_result = _StubResult(False, error="timeout while rendering the preview")
    with pytest.raises(BackendTimeout):
        backend.run("preview", "out.jpg")

    stub.next_result = _StubResult(False, error="cannot load image")
    with pytest.raises(BackendCommandError, match="cannot load image"):
        backend.run("open", "missing.arw")

    stub.next_result = _StubError(ART_ERR_TIMEOUT, "timed out")
    with pytest.raises(BackendTimeout):
        backend.run("get-info")

    stub.next_result = _StubError(ART_ERR_UNSUPPORTED, "no inprocess backend")
    with pytest.raises(BackendUnsupported):
        backend.run("get-info")

    stub.next_result = _StubError(10, "internal failure")
    with pytest.raises(BackendError):
        backend.run("get-info")

    backend.close()


def test_region_rect_maps_fractions_inside_frame():
    frame = Rect(100, 200, 1000, 500)
    assert region_rect(frame, x=0.0, y=0.0, w=1.0, h=1.0) == frame
    assert region_rect(frame, x=0.5, y=0.2, w=0.25, h=0.4) == Rect(600, 300, 250, 200)
    tiny = region_rect(frame, x=0.9999, y=0.9999, w=0.0001, h=0.0001)
    assert tiny.w >= 1 and tiny.h >= 1 and tiny.x < 1100 and tiny.y < 700


def test_export_output_format_and_verb_args(tmp_path):
    out = output_format("jpeg", 92, "8", True)
    assert export_verb_args(tmp_path / "a.jpg", out) == [
        str(tmp_path / "a.jpg"), "--format", "jpg", "--overwrite", "--quality", "92",
    ]
    out_png = output_format("png", None, 16, False)
    assert export_verb_args(tmp_path / "a.png", out_png) == [
        str(tmp_path / "a.png"), "--format", "png", "--overwrite", "--bits", "16",
    ]
    out_16f = output_format("tiff", None, "16f", False)
    assert export_verb_args(tmp_path / "a.tif", out_16f) == [
        str(tmp_path / "a.tif"), "--format", "tif", "--overwrite", "--bits", "16", "--float",
    ]
    out_32 = output_format("tiff", None, 32, False)
    assert export_verb_args(tmp_path / "a.tif", out_32) == [
        str(tmp_path / "a.tif"), "--format", "tif", "--overwrite", "--bits", "32",
    ]
    with pytest.raises(RenderError, match="out_of_range"):
        output_format("webp", None, None, False)
    with pytest.raises(RenderError, match="out_of_range"):
        output_format("png", 90, None, False)
    with pytest.raises(RenderError, match="out_of_range"):
        output_format("jpeg", 0, None, False)
    with pytest.raises(RenderError, match="out_of_range"):
        output_format("png", None, "32", False)


def test_artdir_discovers_libart_and_data_dir(tmp_path):
    # CMake build tree layout: <repo>/build/src/libart/libART.dll + <repo>/data/camconst.json
    repo = tmp_path / "ART"
    lib_dir = repo / "build" / "src" / "libart"
    lib_dir.mkdir(parents=True)
    lib = lib_dir / "libART.dll"
    lib.write_bytes(b"")
    data = repo / "data"
    data.mkdir()
    (data / "camconst.json").write_text("{}", encoding="utf-8")

    assert artdir.find_libart(repo / "build", "windows") == lib
    assert artdir.find_libart(lib_dir, "windows") == lib
    assert artdir.locate_libart(repo / "build", {}, None, system="windows") == lib
    assert artdir.locate_libart(None, {"ART_LIBRARY": str(lib)}, None, system="windows") == lib
    assert artdir.find_data_dir(repo / "build", {}, lib_path=lib, system="windows") == data
    assert artdir.find_data_dir(None, {"ART_DATA_DIR": str(data)}, system="windows") == data

    # Linux prefix layout: <prefix>/bin + <prefix>/lib/libART.so + <prefix>/share/art/camconst.json
    prefix = tmp_path / "prefix"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "lib").mkdir()
    so = prefix / "lib" / "libART.so"
    so.write_bytes(b"")
    share = prefix / "share" / "art"
    share.mkdir(parents=True)
    (share / "camconst.json").write_text("{}", encoding="utf-8")

    assert artdir.find_libart(prefix / "bin", "linux") == so
    assert artdir.find_data_dir(prefix / "bin", {}, lib_path=so, system="linux") == share
