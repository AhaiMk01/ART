"""Unit tests for ``ArtBackend``, ``LibArtBackend`` pooling, ``frame`` and ``artdir`` libART discovery."""

from __future__ import annotations

import ctypes
import json
import os
import socket
import struct
import sys
import tempfile
import textwrap
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fake_backend import FakeArtBackend

from art_mcp import artdir
from art_mcp import backend as art_backend
from art_mcp.backend import (
    ART_ERR_TIMEOUT,
    ART_ERR_UNSUPPORTED,
    WIRE_MAX_RESPONSE,
    ArtBackend,
    ArtNotRunning,
    BackendCommandError,
    BackendError,
    BackendTimeout,
    BackendUnsupported,
    GuiCmdBackend,
    GuiCmdError,
    GuiCmdTimeout,
    LibArtBackend,
    ServerBackend,
    connect_or_inprocess,
    default_server_socket,
    encode_wire_request,
    find_art_cli,
    load_artlib_module,
    parse_cmd_reply,
    read_wire_response,
    server_socket_lock,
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
    gui = GuiCmdBackend(prefer_libart=False)
    assert isinstance(gui, ArtBackend)
    assert gui.max_workers == 1
    with gui.session() as eng:
        assert eng is gui
    gui.close()

    # Unified error hierarchy.
    assert issubclass(ArtNotRunning, BackendError)
    assert issubclass(GuiCmdTimeout, BackendTimeout)
    assert issubclass(GuiCmdError, BackendError)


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


@pytest.mark.parametrize(
    "mutating_verb",
    [
        "undo",
        "redo",
        "history-goto",
        "snapshot-activate",
        "snapshot-overwrite",
        "snapshot-remove",
    ],
)
def test_libart_backend_mutating_verbs_invalidate_slot_cache(tmp_path, mutating_verb):
    stub = _StubEngine()
    img = tmp_path / "photo.arw"
    img.write_bytes(b"raw-v1")
    arp = tmp_path / "p.arp"
    arp.write_text("[Exposure]\nCompensation=0\n", encoding="utf-8")

    backend = LibArtBackend(engine_factory=lambda: stub, max_workers=1)
    with backend.session(img) as eng:
        eng.run("open", str(img))
        eng.run("apply", str(arp))
        eng.run(mutating_verb)
        eng.run("open", str(img))
        eng.run("apply", str(arp))

    assert [c[0] for c in stub.calls] == ["open", "apply", mutating_verb, "open", "apply"]
    backend.close()


def test_libart_backend_partial_apply_not_cached_without_exact_base(tmp_path):
    stub = _StubEngine()
    img = tmp_path / "photo.arw"
    img.write_bytes(b"raw-v1")
    arp_a = tmp_path / "a.arp"
    arp_b = tmp_path / "b.arp"
    arp_a.write_text("[Exposure]\nCompensation=1\n", encoding="utf-8")
    arp_b.write_text("[White Balance]\nTemperature=6000\n", encoding="utf-8")

    backend = LibArtBackend(engine_factory=lambda: stub, max_workers=1)
    with backend.session(img) as eng:
        eng.run("open", str(img))
        eng.run("apply", str(arp_a))
        # Second different partial apply drops exact-base status: neither b nor a is skipped after.
        eng.run("apply", str(arp_b))
        eng.run("apply", str(arp_b))
        eng.run("apply", str(arp_a))
        # --append also drops exact-base status.
        eng.run("apply", ":default")
        eng.run("apply", "--append", str(arp_a))
        eng.run("apply", str(arp_a))
        eng.run("apply", str(arp_a))
        # Restoring an exact base (:default) allows caching a single apply on top of it again.
        eng.run("apply", ":default")
        eng.run("apply", ":default")
        eng.run("apply", str(arp_a))
        eng.run("apply", str(arp_a))

    assert [c[0] for c in stub.calls] == [
        "open",
        "apply",  # a
        "apply",  # b
        "apply",  # b (not skipped)
        "apply",  # a (not skipped)
        "apply",  # :default
        "apply",  # --append a
        "apply",  # a (not skipped)
        "apply",  # a (not skipped)
        "apply",  # :default
        # second :default skipped
        "apply",  # a on exact :default base
        # second a skipped
    ]
    backend.close()


def test_libart_backend_acquire_slot_releases_semaphore_on_file_sig_error(tmp_path, monkeypatch):
    stub = _StubEngine()
    img = tmp_path / "photo.arw"
    img.write_bytes(b"raw")
    backend = LibArtBackend(engine_factory=lambda: stub, max_workers=1)

    orig_sig = art_backend._file_sig
    monkeypatch.setattr(art_backend, "_file_sig", lambda _p: (_ for _ in ()).throw(RuntimeError("stat boom")))
    with pytest.raises(RuntimeError, match="stat boom"):
        with backend.session(img):
            pass

    # Permit must have been released: a subsequent session succeeds without deadlocking.
    monkeypatch.setattr(art_backend, "_file_sig", orig_sig)
    with backend.session(img) as eng:
        assert eng.run("get-version") == {"version": "1.26.test"}
    backend.close()


def test_load_artlib_module_serialized_and_skips_publishing_failed_module(tmp_path, monkeypatch):
    orig = sys.modules.pop("artlib", None)
    try:
        broken = tmp_path / "broken_artlib.py"
        broken.write_text("PARTIAL = 1\nraise RuntimeError('artlib init boom')\n", encoding="utf-8")
        monkeypatch.setenv("ART_LIBART_PYTHON", str(broken))
        with pytest.raises(RuntimeError, match="artlib init boom"):
            load_artlib_module()
        assert "artlib" not in sys.modules

        count_file = tmp_path / "exec_count.txt"
        good = tmp_path / "good_artlib.py"
        good.write_text(
            textwrap.dedent(f"""
            import time
            from pathlib import Path
            time.sleep(0.05)
            p = Path({str(count_file)!r})
            with p.open("a", encoding="utf-8") as f:
                f.write("x\\n")
            SENTINEL = object()
            """),
            encoding="utf-8",
        )
        monkeypatch.setenv("ART_LIBART_PYTHON", str(good))

        results: list[Any] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                results.append(load_artlib_module())
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        assert len(results) == 4
        assert all(r is results[0] for r in results)
        assert sys.modules.get("artlib") is results[0]
        assert len(count_file.read_text(encoding="utf-8").splitlines()) == 1
    finally:
        sys.modules.pop("artlib", None)
        if orig is not None:
            sys.modules["artlib"] = orig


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


# -- Mock AF_UNIX ART-cli --server for unit tests (POSIX + Windows Winsock2) --


def _short_socket_dir() -> tempfile.TemporaryDirectory[str]:
    """Temp directory short enough that ``<dir>/s.sock`` fits in AF_UNIX's 107-byte sun_path."""
    base: str | None = None
    probe = tempfile.gettempdir()
    if len(os.fsencode(os.path.join(probe, "a12345678", "s.sock"))) >= 104:
        if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
            candidate = os.path.join(os.environ["LOCALAPPDATA"], "Temp")
            if os.path.isdir(candidate):
                base = candidate
        elif os.path.isdir("/tmp"):
            base = "/tmp"
    return tempfile.TemporaryDirectory(prefix="a", dir=base)


class _MockAfUnixServer:
    """Minimal ``ART1`` wire-protocol server over real ``AF_UNIX`` sockets."""

    def __init__(self, socket_path: Path, handler: Any) -> None:
        self.socket_path = socket_path
        self._handler = handler
        self._stop = threading.Event()
        self.requests: list[tuple[str, list[str]]] = []
        self._thread: threading.Thread | None = None
        self._srv_sock: Any = None
        self._ws2: Any = None

    def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            self.socket_path.unlink()
        if hasattr(socket, "AF_UNIX"):
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(self.socket_path))
            srv.listen(8)
            srv.settimeout(0.05)
            self._srv_sock = srv
        else:
            assert sys.platform == "win32"
            ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)
            sock_t = ctypes.c_size_t
            ws2.WSAStartup.argtypes = [ctypes.c_uint16, ctypes.c_void_p]
            ws2.WSAStartup.restype = ctypes.c_int
            ws2.socket.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
            ws2.socket.restype = sock_t
            ws2.bind.argtypes = [sock_t, ctypes.c_void_p, ctypes.c_int]
            ws2.bind.restype = ctypes.c_int
            ws2.listen.argtypes = [sock_t, ctypes.c_int]
            ws2.listen.restype = ctypes.c_int
            ws2.accept.argtypes = [sock_t, ctypes.c_void_p, ctypes.c_void_p]
            ws2.accept.restype = sock_t
            ws2.recv.argtypes = [sock_t, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
            ws2.recv.restype = ctypes.c_int
            ws2.send.argtypes = [sock_t, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
            ws2.send.restype = ctypes.c_int
            ws2.closesocket.argtypes = [sock_t]
            ws2.closesocket.restype = ctypes.c_int
            ws2.setsockopt.argtypes = [sock_t, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
            ws2.setsockopt.restype = ctypes.c_int
            ws2.WSAStartup(0x0202, ctypes.create_string_buffer(512))
            fd = ws2.socket(1, 1, 0)
            assert fd != ctypes.c_size_t(-1).value
            raw = os.fsencode(str(self.socket_path))
            assert 0 < len(raw) < 108, f"socket path too long ({len(raw)} bytes): {self.socket_path}"
            addr = struct.pack("<H108s", 1, raw)
            assert ws2.bind(fd, ctypes.create_string_buffer(addr, len(addr)), len(addr)) == 0
            assert ws2.listen(fd, 8) == 0
            self._ws2 = ws2
            self._srv_sock = fd

        self._thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._thread.start()

    def _serve_loop(self) -> None:
        if hasattr(socket, "AF_UNIX"):
            while not self._stop.is_set():
                try:
                    conn, _ = self._srv_sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    self._handle_conn(conn.recv, conn.sendall)
        else:
            invalid = ctypes.c_size_t(-1).value
            while not self._stop.is_set():
                conn = self._ws2.accept(self._srv_sock, None, None)
                if conn == invalid:
                    break
                try:
                    def _recv(n: int, c: int = conn) -> bytes:
                        buf = ctypes.create_string_buffer(n)
                        got = self._ws2.recv(c, buf, n, 0)
                        return b"" if got <= 0 else buf.raw[:got]

                    def _send(data: bytes, c: int = conn) -> None:
                        buf = ctypes.create_string_buffer(data, len(data))
                        self._ws2.send(c, buf, len(data), 0)

                    self._handle_conn(_recv, _send)
                finally:
                    self._ws2.closesocket(conn)

    def _handle_conn(self, recv: Any, sendall: Any) -> None:
        buf = bytearray()
        while b"\n" not in buf:
            chunk = recv(4096)
            if not chunk:
                return
            buf.extend(chunk)
        nl = buf.index(b"\n")
        head = bytes(buf[:nl]).decode("ascii")
        assert head.startswith("ART1 ")
        size = int(head.split(" ", 1)[1])
        body = bytearray(buf[nl + 1 :])
        while len(body) < size:
            chunk = recv(size - len(body))
            if not chunk:
                return
            body.extend(chunk)
        fields = bytes(body[:size]).split(b"\x00")[:-1]
        cwd = fields[0].decode("utf-8")
        args = [f.decode("utf-8") for f in fields[2:]]
        self.requests.append((cwd, args))

        out, err, status, stop_after = self._handler(cwd, args)
        frames = bytearray()
        if out:
            raw_out = out.encode("utf-8")
            frames.extend(f"O {len(raw_out)}\n".encode("ascii") + raw_out)
        if err:
            raw_err = err.encode("utf-8")
            frames.extend(f"E {len(raw_err)}\n".encode("ascii") + raw_err)
        frames.extend(f"X {status}\n".encode("ascii"))
        sendall(bytes(frames))
        if stop_after:
            self._stop.set()
            self._close_listener()

    def _close_listener(self) -> None:
        srv, self._srv_sock = self._srv_sock, None
        if srv is None:
            return
        if hasattr(socket, "AF_UNIX"):
            try:
                srv.close()
            except OSError:
                pass
        else:
            self._ws2.closesocket(srv)

    def stop(self) -> None:
        self._stop.set()
        self._close_listener()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        try:
            self.socket_path.unlink(missing_ok=True)
        except OSError:
            pass


def test_default_server_socket_matches_unix_socket_cc():
    assert default_server_socket({"ART_SERVER_SOCKET": "/custom/s.sock"}, system="linux") == Path("/custom/s.sock")
    assert default_server_socket({"ART_SERVER_SOCKET": r"C:\x\s.sock"}, system="windows") == Path(r"C:\x\s.sock")

    # Windows: TEMP -> TMP, strip trailing slashes, USERNAME -> "user"
    assert default_server_socket(
        {"TEMP": "C:/Users/alice/Temp/", "USERNAME": "alice"}, system="windows"
    ) == Path("C:/Users/alice/Temp") / "ART-alice" / "server.sock"
    assert default_server_socket(
        {"TMP": "C:/Temp\\\\"}, system="windows"
    ) == Path("C:/Temp") / "ART-user" / "server.sock"
    with pytest.raises(BackendError, match="TEMP"):
        default_server_socket({}, system="windows")

    # POSIX: XDG_RUNTIME_DIR (absolute only) -> TMPDIR -> /tmp
    assert default_server_socket(
        {"XDG_RUNTIME_DIR": "/run/user/1000", "USER": "bob"}, system="linux"
    ) == Path("/run/user/1000/ART/server.sock")
    assert default_server_socket(
        {"XDG_RUNTIME_DIR": "relative", "TMPDIR": "/var/tmp///", "USER": "bob"}, system="linux"
    ) == Path("/var/tmp/ART-bob/server.sock")
    assert default_server_socket({"USER": "carol"}, system="macos") == Path("/tmp/ART-carol/server.sock")


def test_wire_request_and_response_framing():
    raw = encode_wire_request(["apply", "--merge", "Exposure", "my file\nname.arp"], cwd="/work/dir")
    header, payload = raw.split(b"\n", 1)
    assert header == f"ART1 {len(payload)}".encode("ascii")
    assert payload == b"/work/dir\x000\x00apply\x00--merge\x00Exposure\x00my file\nname.arp\x00"

    with pytest.raises(BackendError, match="NUL"):
        encode_wire_request(["open", "bad\x00name"])

    # Chunked 1-byte reads over O + E + X frames
    stream = bytearray(b'O 11\n{"ok":true}' b"E 5\nwarn\n" b"X 0\n")

    def recv_one(n: int) -> bytes:
        if not stream:
            return b""
        b = bytes(stream[:1])
        del stream[:1]
        return b

    out, err, status = read_wire_response(recv_one)
    assert out == b'{"ok":true}'
    assert err == b"warn\n"
    assert status == 0

    with pytest.raises(BackendError, match="protocol error"):
        read_wire_response(lambda n: b"Z 1\n")

    with pytest.raises(BackendError, match="lost"):
        read_wire_response(lambda n: b"")

    assert WIRE_MAX_RESPONSE == 64 << 20
    # Aggregate output cap across multiple small frames
    multi = bytearray(b"O 10\n0123456789" b"E 10\nabcdefghij" b"O 10\n0123456789" b"X 0\n")

    def recv_multi(n: int) -> bytes:
        chunk = bytes(multi[:n])
        del multi[:n]
        return chunk

    with pytest.raises(BackendError, match="too large"):
        read_wire_response(recv_multi, max_bytes=25)


def test_win_unix_stream_setsockopt_check_and_single_monotonic_deadline(monkeypatch, tmp_path):
    sock_path = tmp_path / "w.sock"

    class _FakeWs2:
        def __init__(
            self,
            *,
            fail_setsockopt: bool = False,
            connect_err: int = 0,
            select_rc: int = 1,
            so_error: int = 0,
        ) -> None:
            self.fail_setsockopt = fail_setsockopt
            self.connect_err = connect_err
            self.select_rc = select_rc
            self.so_error = so_error
            self.last_error = 0
            self.sockopts: list[tuple[int, int]] = []
            self.ioctls: list[tuple[int, int]] = []
            self.select_timeouts: list[tuple[int, int]] = []
            self.closed: list[int] = []
            self.send_calls = 0
            self.recv_calls = 0
            self.clock = 100.0

        def socket(self, _af: int, _ty: int, _proto: int) -> int:
            return 77

        def ioctlsocket(self, _fd: int, cmd: int, arg_ptr: Any) -> int:
            val = ctypes.cast(arg_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value
            self.ioctls.append((cmd, val))
            return 0

        def select(self, _nfds: int, _rfds: Any, wfds: Any, efds: Any, tv_ptr: Any) -> int:
            tv = ctypes.cast(tv_ptr, ctypes.POINTER(art_backend._WinTimeval)).contents
            self.select_timeouts.append((tv.tv_sec, tv.tv_usec))
            self.clock += 0.1
            if self.select_rc == 0:
                if wfds is not None:
                    ctypes.cast(wfds, ctypes.POINTER(art_backend._WinFdSet)).contents.fd_count = 0
                if efds is not None:
                    ctypes.cast(efds, ctypes.POINTER(art_backend._WinFdSet)).contents.fd_count = 0
            elif self.so_error != 0 and wfds is not None:
                ctypes.cast(wfds, ctypes.POINTER(art_backend._WinFdSet)).contents.fd_count = 0
            return self.select_rc

        def getsockopt(self, _fd: int, _lvl: int, opt: int, val_ptr: Any, _len_ptr: Any) -> int:
            assert opt == art_backend._WINSOCK_SO_ERROR
            ctypes.cast(val_ptr, ctypes.POINTER(ctypes.c_int)).contents.value = self.so_error
            return 0

        def setsockopt(self, _fd: int, _lvl: int, opt: int, val_ptr: Any, _size: int) -> int:
            if self.fail_setsockopt:
                self.last_error = 10022
                return -1
            ms = ctypes.cast(val_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value
            self.sockopts.append((opt, ms))
            return 0

        def connect(self, _fd: int, _addr: Any, _len: int) -> int:
            if self.connect_err:
                self.last_error = self.connect_err
                return -1
            self.clock += 0.125
            return 0

        def send(self, _fd: int, _buf: Any, length: int, _flags: int) -> int:
            self.send_calls += 1
            self.clock += 0.125
            return length

        def recv(self, _fd: int, buf: Any, _length: int, _flags: int) -> int:
            self.recv_calls += 1
            self.clock += 0.375
            buf[0] = b"X"
            return 1

        def closesocket(self, fd: int) -> int:
            self.closed.append(fd)
            return 0

        def WSAGetLastError(self) -> int:
            return self.last_error

    # 1. setsockopt failure must raise OSError and close socket.
    ws_fail = _FakeWs2(fail_setsockopt=True)
    monkeypatch.setattr(art_backend, "_get_ws2", lambda: ws_fail)
    monkeypatch.setattr(art_backend.time, "monotonic", lambda: ws_fail.clock)
    with pytest.raises(OSError, match="setsockopt"):
        art_backend._WinUnixStream(sock_path, timeout=1.0)
    assert ws_fail.closed == [77]

    # 2. WSAECONNREFUSED maps to ConnectionRefusedError and closes socket.
    ws_refused = _FakeWs2(connect_err=art_backend._WINSOCK_WSAECONNREFUSED)
    monkeypatch.setattr(art_backend, "_get_ws2", lambda: ws_refused)
    monkeypatch.setattr(art_backend.time, "monotonic", lambda: ws_refused.clock)
    with pytest.raises(ConnectionRefusedError):
        art_backend._WinUnixStream(sock_path, timeout=1.0)
    assert ws_refused.closed == [77]

    # 3. Non-blocking connect (WSAEWOULDBLOCK) -> select timeout raises TimeoutError and closes socket.
    ws_nb_to = _FakeWs2(connect_err=art_backend._WINSOCK_WSAEWOULDBLOCK, select_rc=0)
    monkeypatch.setattr(art_backend, "_get_ws2", lambda: ws_nb_to)
    monkeypatch.setattr(art_backend.time, "monotonic", lambda: ws_nb_to.clock)
    with pytest.raises(TimeoutError, match="timed out connecting"):
        art_backend._WinUnixStream(sock_path, timeout=0.25)
    assert ws_nb_to.ioctls == [(art_backend._WINSOCK_FIONBIO, 1)]
    assert ws_nb_to.select_timeouts == [(0, 250_000)]
    assert ws_nb_to.closed == [77]

    # 4. Non-blocking connect -> select ready + SO_ERROR=WSAECONNREFUSED raises ConnectionRefusedError.
    ws_nb_err = _FakeWs2(
        connect_err=art_backend._WINSOCK_WSAEWOULDBLOCK,
        select_rc=1,
        so_error=art_backend._WINSOCK_WSAECONNREFUSED,
    )
    monkeypatch.setattr(art_backend, "_get_ws2", lambda: ws_nb_err)
    monkeypatch.setattr(art_backend.time, "monotonic", lambda: ws_nb_err.clock)
    with pytest.raises(ConnectionRefusedError):
        art_backend._WinUnixStream(sock_path, timeout=0.5)
    assert ws_nb_err.closed == [77]

    # 5. Non-blocking connect -> select ready + SO_ERROR=0 restores blocking mode (FIONBIO=0).
    ws_nb_ok = _FakeWs2(connect_err=art_backend._WINSOCK_WSAEWOULDBLOCK, select_rc=1, so_error=0)
    monkeypatch.setattr(art_backend, "_get_ws2", lambda: ws_nb_ok)
    monkeypatch.setattr(art_backend.time, "monotonic", lambda: ws_nb_ok.clock)
    nb_stream = art_backend._WinUnixStream(sock_path, timeout=0.5)
    try:
        assert ws_nb_ok.ioctls == [
            (art_backend._WINSOCK_FIONBIO, 1),
            (art_backend._WINSOCK_FIONBIO, 0),
        ]
        assert ws_nb_ok.select_timeouts == [(0, 500_000)]
    finally:
        nb_stream.close()
    assert ws_nb_ok.closed == [77]

    # 6. Single monotonic deadline shrinks SO_SNDTIMEO / SO_RCVTIMEO and stops once expired.
    ws_ok = _FakeWs2()
    monkeypatch.setattr(art_backend, "_get_ws2", lambda: ws_ok)
    monkeypatch.setattr(art_backend.time, "monotonic", lambda: ws_ok.clock)
    stream = art_backend._WinUnixStream(sock_path, timeout=0.5)
    try:
        assert ws_ok.ioctls == [
            (art_backend._WINSOCK_FIONBIO, 1),
            (art_backend._WINSOCK_FIONBIO, 0),
        ]
        stream.sendall(b"hi")  # clock 100.125 -> setsockopt 375ms, advances to 100.25
        assert stream.recv(1) == b"X"  # clock 100.25 -> setsockopt 250ms, advances to 100.625
        with pytest.raises(TimeoutError, match="recv timed out"):
            stream.recv(1)  # clock 100.625 > deadline 100.5 -> raises before calling ws2.recv
        assert ws_ok.recv_calls == 1
        timeouts = [ms for _, ms in ws_ok.sockopts]
        assert timeouts == [500, 500, 375, 250]
    finally:
        stream.close()
    assert ws_ok.closed == [77]


def test_server_backend_slow_drip_hits_single_total_deadline():
    with _short_socket_dir() as sock_dir:
        sock = Path(sock_dir) / "drip.sock"
        stop_drip = threading.Event()

        class _DripServer(_MockAfUnixServer):
            def _handle_conn(self, recv: Any, sendall: Any) -> None:
                # Drain request header+body, then drip 1-byte O frames slowly.
                buf = bytearray()
                while b"\n" not in buf:
                    chunk = recv(4096)
                    if not chunk:
                        return
                    buf.extend(chunk)
                nl = buf.index(b"\n")
                size = int(bytes(buf[:nl]).decode("ascii").split(" ", 1)[1])
                body = bytearray(buf[nl + 1 :])
                while len(body) < size:
                    chunk = recv(size - len(body))
                    if not chunk:
                        return
                    body.extend(chunk)
                for _ in range(30):
                    if stop_drip.is_set():
                        return
                    try:
                        sendall(b"O 1\n ")
                    except OSError:
                        return
                    time.sleep(0.06)

        srv = _DripServer(sock, lambda _c, _a: ("", "", 0, False))
        srv.start()
        try:
            client = ServerBackend(sock, timeout=0.22)
            t0 = time.monotonic()
            with pytest.raises(BackendTimeout):
                client.run("ping")
            elapsed = time.monotonic() - t0
            assert elapsed < 1.2
        finally:
            stop_drip.set()
            srv.stop()


def test_server_backend_roundtrip_cross_client_safety_and_errors(tmp_path):
    with _short_socket_dir() as sock_dir:
        sock = Path(sock_dir) / "s.sock"
        state: dict[str, Any] = {"opened": None, "applied": None, "next_error": None}

        def handler(_cwd: str, args: list[str]) -> tuple[str, str, int, bool]:
            verb = args[0]
            if state["next_error"] is not None:
                msg = state["next_error"]
                state["next_error"] = None
                return json.dumps({"ok": False, "error": msg}) + "\n", f"ART: error: {msg}\n", 1, False
            if verb == "ping":
                return json.dumps({"ok": True, "result": "pong"}) + "\n", "", 0, False
            if verb == "get-version":
                return json.dumps({"ok": True, "result": {"version": "1.26.server"}}) + "\n", "", 0, False
            if verb == "get-files":
                files = [state["opened"]] if state["opened"] else []
                return json.dumps({"ok": True, "result": files}) + "\n", "", 0, False
            if verb == "open":
                state["opened"] = args[1]
                return json.dumps({"ok": True}) + "\n", "", 0, False
            if verb == "apply":
                state["applied"] = args[1]
                return json.dumps({"ok": True}) + "\n", "", 0, False
            if verb == "get-info":
                info = {"full_width": 4000, "full_height": 3000, "opened": state["opened"], "applied": state["applied"]}
                return json.dumps({"ok": True, "result": info}) + "\n", "", 0, False
            if verb == "quit":
                return json.dumps({"ok": True}) + "\n", "", 0, True
            return json.dumps({"ok": False, "error": f"unknown command: {verb}"}) + "\n", "", 1, False

        assert not ServerBackend.is_running(sock)
        assert ServerBackend.probe(sock) == "stopped"
        srv = _MockAfUnixServer(sock, handler)
        srv.start()
        try:
            assert ServerBackend.is_running(sock)
            assert ServerBackend.probe(sock) == "running"
            backend = ServerBackend(sock, timeout=5.0)
            assert isinstance(backend, ArtBackend)
            assert backend.max_workers == 1
            assert backend.run("get-version") == {"version": "1.26.server"}

            img_a = tmp_path / "photo_a.arw"
            img_b = tmp_path / "photo_b.arw"
            img_a.write_bytes(b"raw-a-v1")
            img_b.write_bytes(b"raw-b-v1")
            arp_a = tmp_path / "a.arp"
            arp_b = tmp_path / "b.arp"
            arp_a.write_text("[Exposure]\nCompensation=0\n", encoding="utf-8")
            arp_b.write_text("[Exposure]\nCompensation=2\n", encoding="utf-8")

            with backend.session(img_a) as eng:
                assert eng.run("open", str(img_a)) == {}
                assert eng.run("apply", str(arp_a)) == {}
                info = eng.run("get-info")
                assert info["opened"] == str(img_a) and info["applied"] == str(arp_a)

            # A second client switches the shared daemon to img_b + arp_b.
            backend2 = ServerBackend(sock, timeout=5.0)
            with backend2.session(img_b) as eng:
                assert eng.run("open", str(img_b)) == {}
                assert eng.run("apply", str(arp_b)) == {}

            # First client MUST NOT skip open/apply based on stale local state.
            with backend.session(img_a) as eng:
                assert eng.run("open", str(img_a)) == {}
                assert eng.run("apply", str(arp_a)) == {}
                info = eng.run("get-info")
                assert info["opened"] == str(img_a) and info["applied"] == str(arp_a)

            # Replacing img_a on disk and opening from a new client also always issues open.
            img_a.write_bytes(b"raw-a-v2-replaced")
            opens_before = sum(1 for _, a in srv.requests if a[0] == "open")
            backend3 = ServerBackend(sock, timeout=5.0)
            with backend3.session(img_a) as eng:
                assert eng.run("open", str(img_a)) == {}
            opens_after = sum(1 for _, a in srv.requests if a[0] == "open")
            assert opens_after == opens_before + 1

            # Error mapping
            with pytest.raises(BackendUnsupported):
                backend.run("bogus-verb")
            state["next_error"] = "timeout while rendering"
            with pytest.raises(BackendTimeout):
                backend.run("get-info")
            state["next_error"] = "cannot load image"
            with pytest.raises(BackendCommandError, match="cannot load image"):
                backend.run("get-info")

            backend.close()
            with pytest.raises(BackendError, match="closed"):
                backend.run("ping")

            # Quit stops the mock server cleanly
            backend2.run("quit")
        finally:
            srv.stop()
        assert not ServerBackend.is_running(sock)


def test_server_backend_concurrent_sessions_serialize_across_clients(tmp_path):
    """Two independent ServerBackend clients running compound open->apply->get-info
    sessions concurrently must serialize via <socket>.lock so A never gets B's image."""
    with _short_socket_dir() as sock_dir:
        sock = Path(sock_dir) / "shared.sock"
        state: dict[str, Any] = {"opened": None, "applied": None}

        def handler(_cwd: str, args: list[str]) -> tuple[str, str, int, bool]:
            verb = args[0]
            if verb == "open":
                state["opened"] = args[1]
                return json.dumps({"ok": True}) + "\n", "", 0, False
            if verb == "apply":
                state["applied"] = args[1]
                return json.dumps({"ok": True}) + "\n", "", 0, False
            if verb == "get-info":
                return (
                    json.dumps({"ok": True, "result": {"opened": state["opened"], "applied": state["applied"]}}) + "\n",
                    "",
                    0,
                    False,
                )
            return json.dumps({"ok": True}) + "\n", "", 0, False

        srv = _MockAfUnixServer(sock, handler)
        srv.start()
        try:
            img_a, img_b = tmp_path / "a.arw", tmp_path / "b.arw"
            arp_a, arp_b = tmp_path / "a.arp", tmp_path / "b.arp"
            for p in (img_a, img_b):
                p.write_bytes(b"raw")
            arp_a.write_text("[Exposure]\nCompensation=0\n", encoding="utf-8")
            arp_b.write_text("[Exposure]\nCompensation=2\n", encoding="utf-8")

            barrier = threading.Barrier(2)
            errors: list[BaseException] = []
            seen: dict[str, list[tuple[str, str]]] = {"a": [], "b": []}

            def run_client(label: str, img: Path, arp: Path) -> None:
                client = ServerBackend(sock, timeout=5.0)
                try:
                    barrier.wait(timeout=2.0)
                    for _ in range(4):
                        with client.session(img) as eng:
                            eng.run("open", str(img))
                            time.sleep(0.025)
                            eng.run("apply", str(arp))
                            time.sleep(0.025)
                            info = eng.run("get-info")
                            seen[label].append((info["opened"], info["applied"]))
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)

            t_a = threading.Thread(target=run_client, args=("a", img_a, arp_a))
            t_b = threading.Thread(target=run_client, args=("b", img_b, arp_b))
            t_a.start()
            t_b.start()
            t_a.join(timeout=10.0)
            t_b.join(timeout=10.0)

            assert not errors
            assert seen["a"] == [(str(img_a), str(arp_a))] * 4
            assert seen["b"] == [(str(img_b), str(arp_b))] * 4

            # Verify reentrancy in the same thread and timeout contention across threads.
            held = threading.Event()
            release = threading.Event()
            contend_result: list[str] = []

            def holder() -> None:
                with server_socket_lock(sock, timeout=1.0):
                    with server_socket_lock(sock, timeout=0.0):
                        held.set()
                        release.wait(timeout=2.0)

            th = threading.Thread(target=holder)
            th.start()
            assert held.wait(timeout=2.0)
            try:
                with pytest.raises(BackendTimeout):
                    with server_socket_lock(sock, timeout=0.05):
                        contend_result.append("acquired")
            finally:
                release.set()
                th.join(timeout=2.0)
            assert contend_result == []
        finally:
            srv.stop()


def test_connect_or_inprocess_prefers_running_server_and_falls_back(monkeypatch):
    with _short_socket_dir() as sock_dir:
        sock = Path(sock_dir) / "a.sock"
        sentinel = LibArtBackend(engine_factory=_StubEngine, max_workers=1)
        monkeypatch.setattr(LibArtBackend, "from_art_dir", classmethod(lambda cls, *a, **kw: sentinel))

        # No server running -> falls back to LibArtBackend
        got = connect_or_inprocess(socket_path=sock, env={})
        assert got is sentinel

        # Running server -> returns ServerBackend
        def handler(_cwd: str, args: list[str]) -> tuple[str, str, int, bool]:
            if args[0] == "ping":
                return json.dumps({"ok": True, "result": "pong"}) + "\n", "", 0, False
            return json.dumps({"ok": True}) + "\n", "", 0, False

        srv = _MockAfUnixServer(sock, handler)
        srv.start()
        try:
            got_srv = connect_or_inprocess(socket_path=sock, env={})
            assert isinstance(got_srv, ServerBackend)
            assert got_srv.socket_path == sock
            # prefer_server=False still forces in-process
            assert connect_or_inprocess(socket_path=sock, prefer_server=False, env={}) is sentinel
        finally:
            srv.stop()


def test_find_art_cli_discovers_cmake_build_and_install_layouts(tmp_path):
    build = tmp_path / "build"
    gui_dir = build / "src" / "gui"
    gui_dir.mkdir(parents=True)
    cli_exe = gui_dir / "ART-cli.exe"
    cli_exe.write_bytes(b"")
    assert find_art_cli(build, env={}, system="windows") == cli_exe

    linux_bin = tmp_path / "prefix" / "bin"
    linux_bin.mkdir(parents=True)
    linux_cli = linux_bin / "ART-cli"
    linux_cli.write_bytes(b"")
    assert find_art_cli(tmp_path / "prefix", env={}, system="linux") == linux_cli


# -- GuiCmdBackend (ART --cmd subprocess and POSIX artlib.Engine(gui=True)) --


@pytest.fixture
def fake_art_script(tmp_path):
    """A tiny Python script mimicking ``ART --cmd <verb> <args...>``."""
    script = tmp_path / "fake_art.py"
    script.write_text(
        textwrap.dedent("""
        import json, sys, time
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        assert sys.argv[1] == "--cmd", sys.argv
        verb, rest = sys.argv[2], sys.argv[3:]
        if verb == "get-version":
            print(json.dumps({"ok": True, "result": {"version": "1.26.test"}}))
        elif verb == "echo":
            print(json.dumps({"ok": True, "result": rest}, ensure_ascii=False))
        elif verb == "void":
            print(json.dumps({"ok": True}))
        elif verb == "noisy":
            print("Gtk-WARNING: harmless diagnostic")
            print(json.dumps({"ok": True, "result": ["a.ARW"]}))
        elif verb == "not-running":
            print(json.dumps({"ok": False, "error": "no running instance"}))
            sys.exit(1)
        elif verb == "structured":
            print(json.dumps({"ok": False, "error": "empty_queue: the export queue has no entries"}))
            sys.exit(1)
        elif verb == "no-file":
            print(json.dumps({"ok": False, "error": "no such file: /missing.ARW"}))
            sys.exit(1)
        elif verb == "bad-json":
            print("not json at all")
            sys.exit(1)
        elif verb == "slow":
            time.sleep(5)
        """),
        encoding="utf-8",
    )
    return script


def _make_gui_backend(script: Path, **kw: Any) -> GuiCmdBackend:
    return GuiCmdBackend(command=(sys.executable, str(script)), **kw)


def test_gui_cmd_subprocess_runs_and_parses_replies(fake_art_script):
    backend = _make_gui_backend(fake_art_script)
    assert backend.run("get-version") == {"version": "1.26.test"}
    with backend.session() as eng:
        assert eng.run("get-version") == {"version": "1.26.test"}
    assert backend.run("echo", "C:/Fotos/Größe.ARW") == ["C:/Fotos/Größe.ARW"]
    assert backend.run("void") is None
    assert backend.run("noisy") == ["a.ARW"]
    backend.close()


def test_gui_cmd_subprocess_error_mapping(fake_art_script):
    backend = _make_gui_backend(fake_art_script)
    with pytest.raises(ArtNotRunning, match="start ART first"):
        backend.run("not-running")

    with pytest.raises(GuiCmdError) as exc:
        backend.run("structured")
    assert (exc.value.code, exc.value.message) == ("empty_queue", "the export queue has no entries")

    with pytest.raises(GuiCmdError) as exc:
        backend.run("no-file")
    assert exc.value.code == "not_found" and "/missing.ARW" in exc.value.message

    with pytest.raises(GuiCmdError) as exc:
        backend.run("bad-json")
    assert exc.value.code == "bad_reply"

    with pytest.raises(GuiCmdTimeout, match="slow"):
        _make_gui_backend(fake_art_script, timeout=0.3).run("slow")


def test_gui_cmd_missing_executable_raises_art_not_running(monkeypatch):
    monkeypatch.delenv("ART_DIR", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(art_backend, "find_gui_exe", lambda *a, **kw: None)
    with pytest.raises(ArtNotRunning, match="ART executable not found"):
        GuiCmdBackend(prefer_libart=False).run("get-version")


def test_gui_cmd_posix_prefers_artlib_engine_gui_mode(monkeypatch):
    seen: list[tuple[dict[str, Any], tuple[Any, ...]]] = []

    class FakeArtError(Exception):
        def __init__(self, message: str) -> None:
            super().__init__(message)
            self.message = message

    class FakeEngine:
        def __init__(self, **kw: Any) -> None:
            self.kw = kw

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def run(self, *args: Any):
            seen.append((self.kw, args))
            return SimpleNamespace(out=json.dumps({"ok": True, "result": ["photo.ARW"]}), err="")

    fake_mod = SimpleNamespace(Engine=FakeEngine, ArtError=FakeArtError, has_gui_backend=lambda: True)
    monkeypatch.setattr(art_backend, "_try_load_artlib", lambda _lib=None: fake_mod)

    backend = GuiCmdBackend(prefer_libart=True, timeout=12.0)
    assert backend.run("get-files") == ["photo.ARW"]
    assert seen == [({"gui": True, "bus": None, "timeout": 12.0, "library": None}, ("get-files",))]


def test_gui_cmd_artlib_error_maps_timeout_and_not_running(monkeypatch):
    class FakeArtError(Exception):
        def __init__(self, message: str) -> None:
            super().__init__(message)
            self.message = message

    class FailingEngine:
        def __init__(self, msg: str) -> None:
            self.msg = msg

        def __enter__(self):
            raise FakeArtError(self.msg)

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(
        art_backend,
        "_try_load_artlib",
        lambda _lib=None: SimpleNamespace(
            Engine=lambda **kw: FailingEngine("no ART instance on D-Bus"), ArtError=FakeArtError
        ),
    )
    with pytest.raises(ArtNotRunning, match="D-Bus"):
        GuiCmdBackend(prefer_libart=True).run("get-files")

    monkeypatch.setattr(
        art_backend,
        "_try_load_artlib",
        lambda _lib=None: SimpleNamespace(
            Engine=lambda **kw: FailingEngine("request timeout"), ArtError=FakeArtError
        ),
    )
    with pytest.raises(GuiCmdTimeout, match="timeout"):
        GuiCmdBackend(prefer_libart=True).run("get-files")


@pytest.mark.parametrize(
    ("msg", "expected_code"),
    [
        ("no image is open in the editor", "not_open"),
        ("unknown command: foo", "unsupported"),
        ("a spot is outside the 6000x4000 frame", "out_of_range"),
        ("timeout waiting for the editor", "timeout"),
    ],
)
def test_parse_cmd_reply_error_classification(msg, expected_code):
    with pytest.raises(GuiCmdError) as exc:
        parse_cmd_reply(json.dumps({"ok": False, "error": msg}))
    assert exc.value.code == expected_code
