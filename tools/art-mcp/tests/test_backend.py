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
    parse_cmd_reply,
    read_wire_response,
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


def test_server_backend_roundtrip_caching_and_errors(tmp_path):
    with _short_socket_dir() as sock_dir:
        sock = Path(sock_dir) / "s.sock"
        state: dict[str, Any] = {"opened": None, "next_error": None}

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
                return json.dumps({"ok": True}) + "\n", "", 0, False
            if verb == "get-info":
                info = {"full_width": 4000, "full_height": 3000}
                return json.dumps({"ok": True, "result": info}) + "\n", "", 0, False
            if verb == "quit":
                return json.dumps({"ok": True}) + "\n", "", 0, True
            return json.dumps({"ok": False, "error": f"unknown command: {verb}"}) + "\n", "", 1, False

        assert not ServerBackend.is_running(sock)
        srv = _MockAfUnixServer(sock, handler)
        srv.start()
        try:
            assert ServerBackend.is_running(sock)
            backend = ServerBackend(sock, timeout=5.0)
            assert isinstance(backend, ArtBackend)
            assert backend.max_workers == 1
            assert backend.run("get-version") == {"version": "1.26.server"}

            img = tmp_path / "photo.arw"
            img.write_bytes(b"raw-v1")
            arp = tmp_path / "p.arp"
            arp.write_text("[Exposure]\nCompensation=0\n", encoding="utf-8")

            with backend.session(img) as eng:
                assert eng.run("open", str(img)) == {}
                assert eng.run("apply", str(arp)) == {}
                assert eng.run("get-info") == {"full_width": 4000, "full_height": 3000}
                # Same-instance repeat skips open & apply.
                assert eng.run("open", str(img)) == {}
                assert eng.run("apply", str(arp)) == {}

            verbs = [args[0] for _, args in srv.requests]
            assert verbs.count("open") == 1
            assert verbs.count("apply") == 1

            # Cross-invocation caching: a brand-new ServerBackend sees `img` already open via get-files!
            backend2 = ServerBackend(sock, timeout=5.0)
            with backend2.session(img) as eng:
                assert eng.run("open", str(img)) == {}
                assert eng.run("get-info") == {"full_width": 4000, "full_height": 3000}
            verbs_after = [args[0] for _, args in srv.requests]
            assert verbs_after.count("open") == 1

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
