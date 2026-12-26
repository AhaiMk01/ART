"""Unified ART backends and minimal ``ArtBackend`` protocol.

All Render and AXI operations talk to ART through ``ArtBackend``:

- ``LibArtBackend`` wraps upstream's ``artlib.Engine(inprocess=True, ...)``,
  handles Windows DLL search directories cleanly, discovers ``libART`` and
  ``data_dir`` via ``artdir``, and pools engine instances up to ``max_workers``
  so repeated operations on an image reuse its decoded raw and incremental
  preview state.
- ``ServerBackend`` talks directly to a running ``ART-cli --server`` over an
  ``AF_UNIX`` socket using the ``ART1`` wire protocol from
  ``src/engine/remote/wire.cc`` (natively via ``socket.AF_UNIX`` on POSIX and
  Winsock2 ``ws2_32.dll`` on Windows), enabling cross-invocation caching for
  ``art-axi`` with zero subprocess overhead per command.
- ``GuiCmdBackend`` talks to a running ART GUI via official ``ART --cmd``
  (libART's D-Bus GUI backend on POSIX, or ``ART.exe --cmd`` on Windows) and
  never launches ART. Used by ``render/save_ops.py``'s ``open_in_editor``
  safety guard.
"""

from __future__ import annotations

import ctypes
import hashlib
import importlib
import importlib.util
import json
import math
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NoReturn, Protocol, runtime_checkable

from art_mcp import artdir
from art_mcp.concurrency import image_key

ART_ERR_TIMEOUT = 6
ART_ERR_UNSUPPORTED = 8

WIRE_MAX_REQUEST = 1 << 20
WIRE_MAX_FRAME = 64 << 20
WIRE_MAX_RESPONSE = 64 << 20
_WIRE_MAX_HEADER = 40
_AF_UNIX_PATH_MAX = 108

_EXACT_PROFILE_BASES = frozenset({":open", ":default", ":neutral"})
_MUTATING_PROFILE_VERBS = frozenset({
    "undo",
    "redo",
    "history-goto",
    "snapshot-activate",
    "snapshot-overwrite",
    "snapshot-remove",
})


class BackendError(Exception):
    """A failure talking to or executing a command in ART."""


class BackendCommandError(BackendError):
    """ART ran the command and reported an error (``{"ok": false}``)."""

    def __init__(self, verb: str, message: str) -> None:
        super().__init__(message)
        self.verb = verb
        self.message = message


class BackendTimeout(BackendError):
    """A command timed out."""


class BackendUnsupported(BackendError):
    """The loaded libART does not support this verb or mode."""


class ArtNotRunning(BackendError):
    """No running ART GUI instance to talk to."""


class GuiCmdTimeout(BackendTimeout):
    """ART accepted the command but did not answer in time."""


class GuiCmdError(BackendError):
    """ART returned an error (or unparseable output)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@runtime_checkable
class ArtBackend(Protocol):
    """Minimal contract shared by ``LibArtBackend``, ``ServerBackend``, ``GuiCmdBackend``, and test fakes."""

    max_workers: int

    def run(self, verb: str, *args: Any) -> Any:
        """Run one ServerCore verb and return its JSON ``result``
        (``{}`` or ``None`` when the reply carries no ``result``)."""
        ...

    def session(self, image: Path | None = None) -> AbstractContextManager[ArtBackend]:
        """Acquire an exclusive engine handle for a stateful sequence
        (e.g. ``open`` -> ``apply`` -> ``preview``). ``image`` is a hint for
        reusing an engine that already has that file open."""
        ...

    def close(self) -> None:
        """Release any underlying engine resources."""
        ...


_dll_lock = threading.Lock()
_dll_handles: list[Any] = []
_dll_dirs_seen: set[str] = set()


def register_windows_dll_dirs(lib_path: Path | None, env: Mapping[str, str] = os.environ) -> None:
    """Register directories holding ``libART.dll`` and its runtime DLLs via
    ``os.add_dll_directory`` (Windows only; no-op elsewhere)."""
    if sys.platform != "win32" or not hasattr(os, "add_dll_directory"):
        return
    with _dll_lock:
        for directory in artdir.windows_dll_dirs(lib_path, env):
            key = os.path.normcase(os.path.normpath(str(directory)))
            if key in _dll_dirs_seen:
                continue
            try:
                _dll_handles.append(os.add_dll_directory(str(directory)))
                _dll_dirs_seen.add(key)
            except OSError:
                continue


_crt_handler: Any = None


def tolerate_invalid_crt_arguments() -> None:
    """Have the C runtime report an invalid argument as an error instead of
    ending the process (Windows only; no-op elsewhere).

    ART's own executables get this from their MinGW start-up code, and ART
    relies on it: for a file without a capture date it formats an all-zero
    date. A Python process starts with the runtime's default, which
    terminates the process without a message."""
    global _crt_handler
    if sys.platform != "win32":
        return
    with _dll_lock:
        if _crt_handler is not None:
            return
        proto = ctypes.CFUNCTYPE(
            None, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_size_t
        )
        handler = proto(lambda *_: None)
        try:
            crt = ctypes.CDLL("ucrtbase")
            crt._set_invalid_parameter_handler.argtypes = [proto]
            crt._set_invalid_parameter_handler.restype = ctypes.c_void_p
            crt._set_invalid_parameter_handler(handler)
        except (OSError, AttributeError):
            return
        _crt_handler = handler  # the runtime keeps the pointer: keep the callback alive


_artlib_lock = threading.Lock()


def load_artlib_module(lib_path: Path | None = None, data_dir: Path | None = None) -> Any:
    """Import upstream's ``artlib`` Python binding, searching ``sys.path``,
    ``ART_LIBART_PYTHON``, beside ``lib_path`` / ``data_dir``, and the ART
    source tree."""
    with _artlib_lock:
        existing = sys.modules.get("artlib")
        if existing is not None:
            return existing
        try:
            return importlib.import_module("artlib")
        except ImportError:
            pass

        candidates: list[Path] = []
        if os.environ.get("ART_LIBART_PYTHON"):
            p = Path(os.environ["ART_LIBART_PYTHON"])
            candidates.append(p if p.is_file() else p / "artlib.py")
        if lib_path is not None:
            candidates.append(lib_path.parent / "artlib.py")
        if data_dir is not None:
            candidates.append(data_dir / "python" / "artlib.py")
            candidates.append(data_dir.parent / "src" / "libart" / "bindings" / "python" / "artlib.py")
        # Repo layout: tools/art-mcp/art_mcp/backend.py -> src/libart/bindings/python/artlib.py
        repo_root = Path(__file__).resolve().parents[3]
        candidates.append(repo_root / "src" / "libart" / "bindings" / "python" / "artlib.py")

        for candidate in candidates:
            if candidate.is_file():
                spec = importlib.util.spec_from_file_location("artlib", candidate)
                if spec is not None and spec.loader is not None:
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    sys.modules["artlib"] = module
                    return module
        raise BackendError(
            "cannot find artlib.py (upstream libART Python binding); "
            "install it or set ART_LIBART_PYTHON to its directory"
        )


FileSig = tuple[str, int, int]


def _file_sig(path: Path) -> FileSig | None:
    try:
        st = path.stat()
        resolved = path.resolve()
    except OSError:
        return None
    return (image_key(resolved), st.st_mtime_ns, st.st_size)


def _file_digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


@dataclass
class _EngineSlot:
    engine: Any
    opened_sig: FileSig | None = None
    applied_key: tuple[str, ...] | None = None


class _SlotHandle:
    """Exclusive handle to one pooled engine inside ``LibArtBackend.session``."""

    def __init__(self, parent: LibArtBackend, slot: _EngineSlot) -> None:
        self._parent = parent
        self._slot = slot
        self.max_workers = parent.max_workers

    def run(self, verb: str, *args: Any) -> dict[str, Any]:
        return self._parent._exec_on_slot(self._slot, verb, args)

    @contextmanager
    def session(self, image: Path | None = None) -> Iterator[ArtBackend]:
        # Already inside an exclusive session on this slot.
        yield self

    def close(self) -> None:
        # Lifecycle is managed by the parent pool.
        pass


class LibArtBackend:
    """Pooled in-process ``libART`` backend implementing ``ArtBackend``."""

    def __init__(
        self,
        *,
        library: Path | str | None = None,
        data_dir: Path | str | None = None,
        config_dir: Path | str | None = None,
        cache_dir: Path | str | None = None,
        max_workers: int = 2,
        engine_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.library = Path(library) if library is not None else None
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.config_dir = Path(config_dir) if config_dir is not None else None
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.max_workers = max(1, max_workers)
        self._engine_factory = engine_factory
        self._artlib: Any = None
        self._slots = threading.Semaphore(self.max_workers)
        self._pool_lock = threading.Lock()
        self._idle: list[_EngineSlot] = []
        self._closed = False

    @classmethod
    def from_art_dir(
        cls,
        art_dir: str | Path | None = None,
        *,
        env: Mapping[str, str] = os.environ,
        max_workers: int = 2,
    ) -> LibArtBackend:
        """Discover ``libART``, ``data_dir`` and ``config_dir`` via ``artdir``."""
        program_files = artdir.windows_install_root(env)
        flag = str(art_dir) if art_dir is not None else None
        folder = artdir.find_art_dir(flag, env, program_files)
        lib_path = artdir.locate_libart(folder, env, program_files)
        if lib_path is None:
            raise FileNotFoundError(
                "libART not found; pass --art-dir, set ART_DIR, or set ART_LIBRARY"
            )
        data_dir = artdir.find_data_dir(folder, env, lib_path=lib_path)
        if data_dir is None:
            raise FileNotFoundError(
                "ART data directory not found; set ART_DATA_DIR or pass --art-dir"
            )
        config_dir = artdir.user_config_dir(env, art_dir=folder)
        return cls(
            library=lib_path,
            data_dir=data_dir,
            config_dir=config_dir,
            max_workers=max_workers,
        )

    def _create_engine(self) -> Any:
        if self._engine_factory is not None:
            return self._engine_factory()
        if self._artlib is None:
            register_windows_dll_dirs(self.library)
            tolerate_invalid_crt_arguments()
            self._artlib = load_artlib_module(self.library, self.data_dir)
        try:
            return self._artlib.Engine(
                inprocess=True,
                data_dir=str(self.data_dir) if self.data_dir is not None else None,
                config_dir=str(self.config_dir) if self.config_dir is not None else None,
                cache_dir=str(self.cache_dir) if self.cache_dir is not None else None,
                library=str(self.library) if self.library is not None else None,
            )
        except Exception as e:
            raise BackendError(f"cannot initialise libART: {e}") from e

    def _acquire_slot(self, image: Path | None) -> _EngineSlot:
        self._slots.acquire()
        slot: _EngineSlot | None = None
        try:
            target_sig = _file_sig(image) if image is not None else None
            with self._pool_lock:
                if self._closed:
                    raise BackendError("backend is closed")
                if target_sig is not None:
                    for idx, candidate in enumerate(self._idle):
                        if candidate.opened_sig == target_sig:
                            slot = self._idle.pop(idx)
                            break
                if slot is None and self._idle:
                    slot = self._idle.pop(0)
            if slot is None:
                slot = _EngineSlot(self._create_engine())
            return slot
        except BaseException:
            self._slots.release()
            raise

    def _release_slot(self, slot: _EngineSlot) -> None:
        close_now = False
        try:
            with self._pool_lock:
                if self._closed:
                    close_now = True
                else:
                    self._idle.append(slot)
        finally:
            self._slots.release()
        if close_now:
            self._close_engine(slot.engine)

    @staticmethod
    def _close_engine(engine: Any) -> None:
        try:
            engine.close()
        except Exception:
            pass

    @contextmanager
    def session(self, image: Path | None = None) -> Iterator[ArtBackend]:
        slot = self._acquire_slot(image)
        try:
            yield _SlotHandle(self, slot)
        finally:
            self._release_slot(slot)

    def run(self, verb: str, *args: Any) -> dict[str, Any]:
        with self.session() as eng:
            return eng.run(verb, *args)

    def _exec_on_slot(self, slot: _EngineSlot, verb: str, args: tuple[Any, ...]) -> dict[str, Any]:
        # Avoid redundant raw decode / profile re-application on pooled engines.
        if verb == "open":
            if len(args) == 1:
                sig = _file_sig(Path(args[0]))
                if sig is not None and slot.opened_sig == sig:
                    return {}
                try:
                    res = self._raw_exec(slot.engine, verb, args)
                except BaseException:
                    slot.opened_sig = None
                    slot.applied_key = None
                    raise
                slot.opened_sig = sig
                slot.applied_key = (":open",) if sig is not None else None
                return res
            try:
                return self._raw_exec(slot.engine, verb, args)
            finally:
                slot.opened_sig = None
                slot.applied_key = None

        if verb == "apply" and args:
            if len(args) == 1:
                target = str(args[0])
                if target in (":default", ":neutral"):
                    target_key = (target,)
                    if slot.applied_key == target_key:
                        return {}
                    try:
                        res = self._raw_exec(slot.engine, verb, args)
                    except BaseException:
                        slot.applied_key = None
                        raise
                    slot.applied_key = target_key
                    return res

                digest = _file_digest(Path(target))
                if (
                    digest is not None
                    and slot.applied_key is not None
                    and len(slot.applied_key) == 2
                    and slot.applied_key[0] in _EXACT_PROFILE_BASES
                    and slot.applied_key[1] == digest
                ):
                    return {}
                prev_base = (
                    slot.applied_key[0]
                    if slot.applied_key is not None
                    and len(slot.applied_key) == 1
                    and slot.applied_key[0] in _EXACT_PROFILE_BASES
                    else None
                )
                try:
                    res = self._raw_exec(slot.engine, verb, args)
                except BaseException:
                    slot.applied_key = None
                    raise
                slot.applied_key = (prev_base, digest) if (prev_base is not None and digest is not None) else None
                return res

            try:
                return self._raw_exec(slot.engine, verb, args)
            finally:
                slot.applied_key = None

        if verb in _MUTATING_PROFILE_VERBS or verb in ("close", "quit"):
            try:
                return self._raw_exec(slot.engine, verb, args)
            finally:
                slot.opened_sig = None
                slot.applied_key = None

        return self._raw_exec(slot.engine, verb, args)

    @staticmethod
    def _raw_exec(engine: Any, verb: str, args: tuple[Any, ...]) -> dict[str, Any]:
        try:
            result = engine.run(verb, *args)
        except Exception as e:
            code = getattr(e, "code", None)
            if code == ART_ERR_TIMEOUT:
                raise BackendTimeout(str(e)) from e
            if code == ART_ERR_UNSUPPORTED:
                raise BackendUnsupported(str(e)) from e
            raise BackendError(str(e)) from e

        if not result.ok:
            _raise_command_error(verb, result.error or f"{verb} failed")

        return _wrap_result_data(result.data)

    def close(self) -> None:
        with self._pool_lock:
            self._closed = True
            idle, self._idle = self._idle, []
        for slot in idle:
            self._close_engine(slot.engine)


def _raise_command_error(verb: str, msg: str) -> None:
    low = msg.lower()
    if "unknown command" in low or "not supported" in low or "unsupported" in low:
        raise BackendUnsupported(msg)
    if "timeout" in low:
        raise BackendTimeout(msg)
    raise BackendCommandError(verb, msg)


def _wrap_result_data(data: Any) -> dict[str, Any]:
    if data is None:
        return {}
    if isinstance(data, dict):
        return data
    return {"result": data}


def default_server_socket(env: Mapping[str, str] = os.environ, *, system: str | None = None) -> Path:
    """Default ``ART-cli --server`` Unix domain socket path, matching
    ``art::engine::remote::ipc::defaultSocketPath`` in ``unix_socket.cc`` verbatim.

    Order of precedence:
    - ``$ART_SERVER_SOCKET`` if non-empty.
    - Windows: ``%TEMP%`` (else ``%TMP%``) + ``ART-<USERNAME or 'user'>/server.sock``.
    - POSIX: ``$XDG_RUNTIME_DIR/ART/server.sock`` if ``$XDG_RUNTIME_DIR`` starts
      with ``/``, else ``<$TMPDIR or /tmp>/ART-<$USER or euid>/server.sock``.
    """
    override = env.get("ART_SERVER_SOCKET")
    if override:
        return Path(override)

    host = system or artdir.host_system()
    if host == "windows":
        tmp = env.get("TEMP") or env.get("TMP")
        if not tmp:
            raise BackendError("no temporary directory (TEMP) for the socket; use --socket or ART_SERVER_SOCKET")
        t = tmp
        while len(t) > 1 and t[-1] in ("\\", "/"):
            t = t[:-1]
        user = env.get("USERNAME") or "user"
        return Path(t) / f"ART-{user}" / "server.sock"

    xdg = env.get("XDG_RUNTIME_DIR", "")
    if xdg.startswith("/"):
        return Path(xdg) / "ART" / "server.sock"

    tmp = env.get("TMPDIR") or "/tmp"
    t = tmp
    while len(t) > 1 and t.endswith("/"):
        t = t[:-1]
    user = env.get("USER") or (str(os.geteuid()) if hasattr(os, "geteuid") else "user")
    return Path(t) / f"ART-{user}" / "server.sock"


def encode_wire_request(args: Sequence[str], cwd: str = "") -> bytes:
    """Encode an ``ART1`` wire request matching ``wire::writeRequest`` in ``wire.cc``."""
    parts = [cwd, "0", *(str(a) for a in args)]
    chunks: list[bytes] = []
    for item in parts:
        encoded = item.encode("utf-8")
        if b"\x00" in encoded:
            raise BackendError("wire request argument contains NUL byte")
        chunks.append(encoded + b"\x00")
    payload = b"".join(chunks)
    if len(payload) > WIRE_MAX_REQUEST:
        raise BackendError(f"wire request too large ({len(payload)} bytes > {WIRE_MAX_REQUEST})")
    header = f"ART1 {len(payload)}\n".encode("ascii")
    return header + payload


def _parse_wire_header(line: bytes) -> tuple[str, int]:
    if len(line) < 3 or line[1] != 0x20:  # ' '
        raise BackendError("protocol error")
    kind = chr(line[0])
    num = line[2:]
    if not num or len(num) > 12 or not (num.isascii() and num.isdigit()):
        raise BackendError("protocol error")
    return kind, int(num)


class _StreamReader:
    """Buffered byte reader over a ``recv(n) -> bytes`` stream."""

    def __init__(self, recv: Callable[[int], bytes]) -> None:
        self._recv = recv
        self._buf = bytearray()
        self._pos = 0

    def read_line(self, max_len: int = _WIRE_MAX_HEADER) -> bytes:
        while True:
            end = min(len(self._buf), self._pos + max_len + 1)
            nl = self._buf.find(b"\n", self._pos, end)
            if nl != -1:
                line = bytes(self._buf[self._pos : nl])
                self._pos = nl + 1
                return line
            if len(self._buf) - self._pos >= max_len:
                raise BackendError("protocol error")
            if self._pos > 0:
                del self._buf[: self._pos]
                self._pos = 0
            chunk = self._recv(4096)
            if not chunk:
                raise BackendError("the connection to the server was lost")
            self._buf.extend(chunk)

    def read_exact(self, n: int) -> bytes:
        if n == 0:
            return b""
        parts: list[bytes] = []
        avail = len(self._buf) - self._pos
        if avail >= n:
            out = bytes(self._buf[self._pos : self._pos + n])
            self._pos += n
            return out
        if avail > 0:
            parts.append(bytes(self._buf[self._pos :]))
            n -= avail
        self._buf.clear()
        self._pos = 0
        while n > 0:
            chunk = self._recv(min(n, 65536))
            if not chunk:
                raise BackendError("the connection to the server was lost")
            parts.append(chunk)
            n -= len(chunk)
        return b"".join(parts)


def read_wire_response(
    recv: Callable[[int], bytes],
    *,
    max_bytes: int = WIRE_MAX_RESPONSE,
) -> tuple[bytes, bytes, int]:
    """Read framed ``O`` / ``E`` / ``X`` response matching ``wire::readResponse``."""
    reader = _StreamReader(recv)
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    total = 0
    while True:
        line = reader.read_line(_WIRE_MAX_HEADER)
        if not line:
            raise BackendError("the connection to the server was lost")
        kind, n = _parse_wire_header(line)
        if kind == "X":
            return b"".join(out_chunks), b"".join(err_chunks), n
        if kind not in ("O", "E") or n > WIRE_MAX_FRAME:
            raise BackendError("protocol error")
        if total + n > max_bytes:
            raise BackendError(f"wire response too large (exceeded {max_bytes} bytes)")
        total += n
        data = reader.read_exact(n)
        if kind == "O":
            out_chunks.append(data)
        else:
            err_chunks.append(data)


class _UnixStream(Protocol):
    def sendall(self, data: bytes) -> None: ...
    def recv(self, n: int) -> bytes: ...
    def close(self) -> None: ...


class _DeadlineSocket:
    """``_UnixStream`` adapter over ``socket.socket`` enforcing one monotonic deadline."""

    def __init__(self, sock: socket.socket, deadline: float | None) -> None:
        self._sock = sock
        self._deadline = deadline

    def _apply_timeout(self, op: str) -> None:
        if self._deadline is None:
            return
        rem = self._deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"socket {op} timed out")
        self._sock.settimeout(rem)

    def sendall(self, data: bytes) -> None:
        view = memoryview(data)
        offset = 0
        while offset < len(view):
            self._apply_timeout("send")
            sent = self._sock.send(view[offset:])
            if sent <= 0:
                raise OSError("socket connection broken during send")
            offset += sent

    def recv(self, n: int) -> bytes:
        self._apply_timeout("recv")
        return self._sock.recv(n)

    def close(self) -> None:
        self._sock.close()


# -- Cross-process lock on <socket_path>.lock ------------------------------

_LOCK_POLL_INTERVAL = 0.01
_socket_lock_local = threading.local()

if sys.platform == "win32":
    import msvcrt as _msvcrt

    _WIN_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    _WIN_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
    _WIN_ERROR_LOCK_VIOLATION = 33
    _WIN_ERROR_IO_PENDING = 997

    class _WinOverlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", ctypes.c_uint32),
            ("OffsetHigh", ctypes.c_uint32),
            ("hEvent", ctypes.c_void_p),
        ]

    _k32_lock = threading.Lock()
    _k32_dll: Any = None

    def _get_kernel32() -> Any:
        global _k32_dll
        with _k32_lock:
            if _k32_dll is not None:
                return _k32_dll
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.LockFileEx.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.POINTER(_WinOverlapped),
            ]
            k32.LockFileEx.restype = ctypes.c_int
            k32.UnlockFileEx.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.POINTER(_WinOverlapped),
            ]
            k32.UnlockFileEx.restype = ctypes.c_int
            _k32_dll = k32
            return k32

    def _try_lock_file(fd: int) -> bool:
        k32 = _get_kernel32()
        handle = ctypes.c_void_p(_msvcrt.get_osfhandle(fd))
        ov = _WinOverlapped()
        flags = _WIN_LOCKFILE_EXCLUSIVE_LOCK | _WIN_LOCKFILE_FAIL_IMMEDIATELY
        if k32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(ov)):
            return True
        err = ctypes.get_last_error()
        if err in (_WIN_ERROR_LOCK_VIOLATION, _WIN_ERROR_IO_PENDING):
            return False
        raise ctypes.WinError(err)

    def _unlock_file(fd: int) -> None:
        k32 = _get_kernel32()
        handle = ctypes.c_void_p(_msvcrt.get_osfhandle(fd))
        ov = _WinOverlapped()
        k32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(ov))

else:
    import errno as _errno
    import fcntl as _fcntl

    def _try_lock_file(fd: int) -> bool:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        except OSError as e:
            if e.errno in (_errno.EACCES, _errno.EAGAIN, _errno.EWOULDBLOCK):
                return False
            raise

    def _unlock_file(fd: int) -> None:
        _fcntl.flock(fd, _fcntl.LOCK_UN)


def _socket_lock_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


@contextmanager
def server_socket_lock(
    socket_path: Path | str,
    *,
    timeout: float | None = None,
) -> Iterator[None]:
    """Acquire a cross-process exclusive lock on ``<socket_path>.lock``.

    Reentrant within the same thread; serializes independent threads and
    processes sharing an ``ART-cli --server`` socket. Raises ``BackendTimeout``
    if the lock cannot be acquired within ``timeout`` seconds, or
    ``BackendError`` if the lock file cannot be opened or locked.
    """
    sock = Path(socket_path)
    lock_path = sock.with_name(sock.name + ".lock")
    key = _socket_lock_key(lock_path)
    depths: dict[str, int] = _socket_lock_local.__dict__.setdefault("depths", {})
    if depths.get(key, 0) > 0:
        depths[key] += 1
        try:
            yield
        finally:
            depths[key] -= 1
        return

    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+b")
    except OSError as e:
        raise BackendError(f"cannot open ART server lock {lock_path}: {e}") from e

    deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
    acquired = False
    try:
        fd = handle.fileno()
        while True:
            try:
                if _try_lock_file(fd):
                    acquired = True
                    break
            except OSError as e:
                raise BackendError(f"cannot lock ART server lock {lock_path}: {e}") from e
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise BackendTimeout(f"timeout waiting for ART server lock {lock_path}")
                time.sleep(min(_LOCK_POLL_INTERVAL, rem))
            else:
                time.sleep(_LOCK_POLL_INTERVAL)

        depths[key] = 1
        try:
            yield
        finally:
            depths[key] = 0
    finally:
        if acquired:
            try:
                _unlock_file(handle.fileno())
            except OSError:
                pass
        handle.close()


# -- Windows Winsock2 AF_UNIX fallback (CPython on Windows omits socket.AF_UNIX) --

_WINSOCK_AF_UNIX = 1
_WINSOCK_SOCK_STREAM = 1
_WINSOCK_SOL_SOCKET = 0xFFFF
_WINSOCK_SO_SNDTIMEO = 0x1005
_WINSOCK_SO_RCVTIMEO = 0x1006
_WINSOCK_SO_ERROR = 0x1007
_WINSOCK_FIONBIO = 0x8004667E
_WINSOCK_WSAEWOULDBLOCK = 10035
_WINSOCK_WSAEINPROGRESS = 10036
_WINSOCK_WSAETIMEDOUT = 10060
_WINSOCK_WSAECONNREFUSED = 10061
_WINSOCK_CHUNK = 0x100000


class _WinFdSet(ctypes.Structure):
    _fields_ = [
        ("fd_count", ctypes.c_uint),
        ("fd_array", ctypes.c_size_t * 1),
    ]


class _WinTimeval(ctypes.Structure):
    _fields_ = [
        ("tv_sec", ctypes.c_long),
        ("tv_usec", ctypes.c_long),
    ]


_ws2_lock = threading.Lock()
_ws2_dll: Any = None


def _get_ws2() -> Any:
    global _ws2_dll
    with _ws2_lock:
        if _ws2_dll is not None:
            return _ws2_dll
        ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)
        sock_t = ctypes.c_size_t
        ws2.WSAStartup.argtypes = [ctypes.c_uint16, ctypes.c_void_p]
        ws2.WSAStartup.restype = ctypes.c_int
        ws2.socket.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
        ws2.socket.restype = sock_t
        ws2.connect.argtypes = [sock_t, ctypes.c_void_p, ctypes.c_int]
        ws2.connect.restype = ctypes.c_int
        ws2.ioctlsocket.argtypes = [sock_t, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
        ws2.ioctlsocket.restype = ctypes.c_int
        ws2.select.argtypes = [
            ctypes.c_int,
            ctypes.POINTER(_WinFdSet),
            ctypes.POINTER(_WinFdSet),
            ctypes.POINTER(_WinFdSet),
            ctypes.POINTER(_WinTimeval),
        ]
        ws2.select.restype = ctypes.c_int
        ws2.setsockopt.argtypes = [sock_t, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        ws2.setsockopt.restype = ctypes.c_int
        ws2.getsockopt.argtypes = [
            sock_t,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
        ]
        ws2.getsockopt.restype = ctypes.c_int
        ws2.send.argtypes = [sock_t, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        ws2.send.restype = ctypes.c_int
        ws2.recv.argtypes = [sock_t, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        ws2.recv.restype = ctypes.c_int
        ws2.closesocket.argtypes = [sock_t]
        ws2.closesocket.restype = ctypes.c_int
        ws2.WSAGetLastError.argtypes = []
        ws2.WSAGetLastError.restype = ctypes.c_int

        wsa_data = ctypes.create_string_buffer(512)
        rc = ws2.WSAStartup(0x0202, wsa_data)
        if rc != 0:
            raise OSError(rc, f"WSAStartup failed ({rc})")
        _ws2_dll = ws2
        return ws2


class _WinUnixStream:
    """Direct Winsock2 ``AF_UNIX`` stream client matching ``unix_socket.cc``."""

    def __init__(self, path: Path, timeout: float | None) -> None:
        raw = os.fsencode(str(path))
        if not raw or len(raw) >= _AF_UNIX_PATH_MAX:
            raise BackendError(
                f"socket path too long (at most {_AF_UNIX_PATH_MAX - 1} bytes; "
                f"use --socket or ART_SERVER_SOCKET): {path}"
            )
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        ws2 = _get_ws2()
        invalid = ctypes.c_size_t(-1).value
        fd = ws2.socket(_WINSOCK_AF_UNIX, _WINSOCK_SOCK_STREAM, 0)
        if fd == invalid:
            err = ws2.WSAGetLastError()
            raise OSError(err, f"socket(AF_UNIX) failed (WSA {err})")
        self._ws2 = ws2
        self._fd = fd
        self._closed = False
        self._deadline = deadline
        try:
            ms = self._remaining_ms("connect")
            self._set_timeout_ms(_WINSOCK_SO_RCVTIMEO, ms)
            self._set_timeout_ms(_WINSOCK_SO_SNDTIMEO, ms)
            addr = struct.pack(f"<H{_AF_UNIX_PATH_MAX}s", _WINSOCK_AF_UNIX, raw)
            addr_buf = ctypes.create_string_buffer(addr, len(addr))
            if deadline is not None:
                self._connect_with_deadline(path, addr_buf, len(addr))
            elif ws2.connect(fd, addr_buf, len(addr)) != 0:
                self._raise_connect_error(path, ws2.WSAGetLastError())
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _raise_connect_error(path: Path, err: int) -> NoReturn:
        if err == _WINSOCK_WSAETIMEDOUT:
            raise TimeoutError(f"timed out connecting to {path}")
        if err == _WINSOCK_WSAECONNREFUSED:
            raise ConnectionRefusedError(err, f"connect({path}) failed (WSA {err})")
        raise OSError(err, f"connect({path}) failed (WSA {err})")

    def _set_nonblocking(self, enabled: bool) -> None:
        mode = ctypes.c_uint32(1 if enabled else 0)
        rc = self._ws2.ioctlsocket(self._fd, _WINSOCK_FIONBIO, ctypes.byref(mode))
        if rc != 0:
            err = self._ws2.WSAGetLastError()
            raise OSError(err, f"ioctlsocket(FIONBIO={int(enabled)}) failed (WSA {err})")

    def _connect_with_deadline(self, path: Path, addr_buf: Any, addr_len: int) -> None:
        assert self._deadline is not None
        self._set_nonblocking(True)
        rc = self._ws2.connect(self._fd, addr_buf, addr_len)
        if rc != 0:
            err = self._ws2.WSAGetLastError()
            if err not in (_WINSOCK_WSAEWOULDBLOCK, _WINSOCK_WSAEINPROGRESS):
                self._raise_connect_error(path, err)
            rem = self._deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"timed out connecting to {path}")
            sec = min(int(rem), 0x7FFFFFFF)
            usec = int((rem - int(rem)) * 1_000_000) if sec < 0x7FFFFFFF else 0
            if sec == 0 and usec == 0:
                usec = 1
            writefds = _WinFdSet(1, (self._fd,))
            exceptfds = _WinFdSet(1, (self._fd,))
            tv = _WinTimeval(sec, usec)
            ready = self._ws2.select(
                0, None, ctypes.byref(writefds), ctypes.byref(exceptfds), ctypes.byref(tv)
            )
            if ready == 0:
                raise TimeoutError(f"timed out connecting to {path}")
            if ready < 0:
                sel_err = self._ws2.WSAGetLastError()
                raise OSError(sel_err, f"select(connect {path}) failed (WSA {sel_err})")
            so_err = ctypes.c_int(0)
            so_err_len = ctypes.c_int(ctypes.sizeof(so_err))
            if (
                self._ws2.getsockopt(
                    self._fd,
                    _WINSOCK_SOL_SOCKET,
                    _WINSOCK_SO_ERROR,
                    ctypes.byref(so_err),
                    ctypes.byref(so_err_len),
                )
                != 0
            ):
                g_err = self._ws2.WSAGetLastError()
                raise OSError(g_err, f"getsockopt(SO_ERROR) failed (WSA {g_err})")
            if so_err.value != 0:
                self._raise_connect_error(path, so_err.value)
            if writefds.fd_count == 0:
                raise OSError(f"connect({path}) failed")
        self._set_nonblocking(False)

    def _remaining_ms(self, op: str) -> int:
        if self._deadline is None:
            return 0
        rem = self._deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"socket {op} timed out")
        return max(1, int(math.ceil(rem * 1000)))

    def _set_timeout_ms(self, opt: int, ms: int) -> None:
        val = ctypes.c_uint32(ms)
        rc = self._ws2.setsockopt(
            self._fd, _WINSOCK_SOL_SOCKET, opt, ctypes.byref(val), ctypes.sizeof(val)
        )
        if rc != 0:
            err = self._ws2.WSAGetLastError()
            raise OSError(err, f"setsockopt({opt:#x}) failed (WSA {err})")

    def sendall(self, data: bytes) -> None:
        view = memoryview(data)
        offset = 0
        while offset < len(view):
            if self._deadline is not None:
                self._set_timeout_ms(_WINSOCK_SO_SNDTIMEO, self._remaining_ms("send"))
            chunk = bytes(view[offset : offset + _WINSOCK_CHUNK])
            buf = ctypes.create_string_buffer(chunk, len(chunk))
            sent = self._ws2.send(self._fd, buf, len(chunk), 0)
            if sent <= 0:
                err = self._ws2.WSAGetLastError()
                if err == _WINSOCK_WSAETIMEDOUT:
                    raise TimeoutError("socket send timed out")
                raise OSError(err, f"socket send failed (WSA {err})")
            offset += sent

    def recv(self, n: int) -> bytes:
        if self._deadline is not None:
            self._set_timeout_ms(_WINSOCK_SO_RCVTIMEO, self._remaining_ms("recv"))
        size = max(1, min(n, _WINSOCK_CHUNK))
        buf = ctypes.create_string_buffer(size)
        got = self._ws2.recv(self._fd, buf, size, 0)
        if got == 0:
            return b""
        if got < 0:
            err = self._ws2.WSAGetLastError()
            if err == _WINSOCK_WSAETIMEDOUT:
                raise TimeoutError("socket recv timed out")
            raise OSError(err, f"socket recv failed (WSA {err})")
        return buf.raw[:got]

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._ws2.closesocket(self._fd)


def _connect_af_unix(path: Path, timeout: float | None) -> _UnixStream:
    """Open an ``AF_UNIX`` stream connection to ``path`` on POSIX or Windows."""
    if hasattr(socket, "AF_UNIX"):
        raw = os.fsencode(str(path))
        if not raw or len(raw) >= _AF_UNIX_PATH_MAX:
            raise BackendError(
                f"socket path too long (at most {_AF_UNIX_PATH_MAX - 1} bytes; "
                f"use --socket or ART_SERVER_SOCKET): {path}"
            )
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            if deadline is None:
                sock.settimeout(None)
            else:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"timed out connecting to {path}")
                sock.settimeout(rem)
            sock.connect(str(path))
            return _DeadlineSocket(sock, deadline)
        except BaseException:
            sock.close()
            raise
    if sys.platform == "win32":
        return _WinUnixStream(path, timeout)
    raise BackendUnsupported("AF_UNIX sockets are not supported on this platform")


class _ServerSessionHandle:
    """Exclusive handle inside ``ServerBackend.session``."""

    def __init__(self, parent: ServerBackend) -> None:
        self._parent = parent
        self.max_workers = parent.max_workers

    def run(self, verb: str, *args: Any) -> dict[str, Any]:
        return self._parent._exec(verb, args)

    @contextmanager
    def session(self, image: Path | None = None) -> Iterator[ArtBackend]:
        yield self

    def close(self) -> None:
        pass


class ServerBackend:
    """``ArtBackend`` client speaking the ``ART1`` wire protocol directly to a
    running ``ART-cli --server`` over ``AF_UNIX`` (zero subprocess overhead)."""

    max_workers: int = 1

    def __init__(
        self,
        socket_path: Path | str | None = None,
        *,
        timeout: float | None = 120.0,
        config_dir: Path | None = None,
        cwd: str | None = None,
        env: Mapping[str, str] = os.environ,
    ) -> None:
        self.socket_path = Path(socket_path) if socket_path is not None else default_server_socket(env)
        self.timeout = timeout
        self.config_dir = config_dir
        self._cwd = cwd
        self._lock = threading.Lock()
        self._closed = False

    @classmethod
    def probe(
        cls,
        socket_path: Path | str | None = None,
        *,
        timeout: float = 1.0,
        env: Mapping[str, str] = os.environ,
    ) -> Literal["running", "busy", "stopped"]:
        """Probe an ``ART-cli --server`` socket: ``'running'``, ``'busy'``
        (timed out while processing another command), or ``'stopped'``
        (missing socket or connection refused)."""
        try:
            client = cls(socket_path, timeout=timeout, env=env)
            reply = client._raw_exec("ping", ())
            return "running" if reply.get("result") == "pong" else "stopped"
        except BackendTimeout:
            return "busy"
        except BackendError:
            return "stopped"

    @classmethod
    def is_running(
        cls,
        socket_path: Path | str | None = None,
        *,
        timeout: float = 1.0,
        env: Mapping[str, str] = os.environ,
    ) -> bool:
        """Quick ``ping`` check against an ``ART-cli --server`` socket."""
        return cls.probe(socket_path, timeout=timeout, env=env) == "running"

    @contextmanager
    def session(self, image: Path | None = None) -> Iterator[ArtBackend]:
        with self._lock:
            if self._closed:
                raise BackendError("backend is closed")
            with server_socket_lock(self.socket_path, timeout=self.timeout):
                yield _ServerSessionHandle(self)

    def run(self, verb: str, *args: Any) -> dict[str, Any]:
        with self.session() as eng:
            return eng.run(verb, *args)

    def _exec(self, verb: str, args: tuple[Any, ...]) -> dict[str, Any]:
        # Never skip `open` or `apply` based on client-local cache: the daemon
        # socket may be shared across concurrent clients or files replaced on disk.
        return self._raw_exec(verb, args)

    def _raw_exec(self, verb: str, args: tuple[Any, ...]) -> dict[str, Any]:
        cwd = self._cwd if self._cwd is not None else os.getcwd()
        req = encode_wire_request([verb, *(str(a) for a in args)], cwd=cwd)
        try:
            stream = _connect_af_unix(self.socket_path, self.timeout)
        except TimeoutError as e:
            raise BackendTimeout(f"timeout connecting to ART server at {self.socket_path}: {e}") from e
        except OSError as e:
            raise BackendError(f"cannot reach ART server at {self.socket_path}: {e}") from e

        try:
            stream.sendall(req)
            out_bytes, err_bytes, status = read_wire_response(stream.recv)
        except TimeoutError as e:
            raise BackendTimeout(f"timeout waiting for ART server ({verb}): {e}") from e
        except BackendError:
            raise
        except OSError as e:
            raise BackendError(f"connection to ART server failed ({verb}): {e}") from e
        finally:
            stream.close()

        out_text = out_bytes.decode("utf-8", errors="replace").strip()
        err_text = err_bytes.decode("utf-8", errors="replace").strip()
        reply: Any = None
        if out_text:
            try:
                reply = json.loads(out_text)
            except ValueError as e:
                if status != 0:
                    _raise_command_error(verb, err_text or out_text)
                raise BackendError(f"invalid JSON reply from ART server ({verb}): {e}") from e

        if isinstance(reply, dict):
            if reply.get("ok") is False:
                msg = reply.get("error") or err_text or f"{verb} failed"
                _raise_command_error(verb, str(msg))
            if status != 0:
                _raise_command_error(verb, str(reply.get("error") or err_text or f"{verb} failed (exit {status})"))
            return _wrap_result_data(reply.get("result"))

        if status != 0:
            _raise_command_error(verb, err_text or out_text or f"{verb} failed (exit {status})")
        return {}

    def close(self) -> None:
        # Does not shut down the external ART-cli --server; only closes this handle.
        with self._lock:
            self._closed = True


def find_art_cli(
    art_dir: str | Path | None = None,
    *,
    env: Mapping[str, str] = os.environ,
    system: str | None = None,
) -> Path | None:
    """Locate the ``ART-cli`` executable (installed layout, PATH, or CMake build tree)."""
    host = system or artdir.host_system()
    program_files = artdir.windows_install_root(env) if host == "windows" else None
    flag = str(art_dir) if art_dir is not None else None
    folder = artdir.find_art_dir(flag, env, program_files, system=host)

    candidates: list[Path] = []
    if folder is not None:
        candidates.extend([folder, folder / "bin", folder / "src" / "gui", folder.parent / "gui"])
    lib_path = artdir.locate_libart(folder, env, program_files, system=host)
    if lib_path is not None:
        candidates.extend([lib_path.parent, lib_path.parent.parent / "gui", lib_path.parent.parent / "bin"])
    for entry in env.get("PATH", "").split(os.pathsep):
        if entry:
            candidates.append(Path(entry))
    if program_files is not None and program_files.is_dir():
        for install in sorted(program_files.iterdir(), reverse=True):
            if install.is_dir():
                candidates.append(install)
    candidates.extend(artdir.standard_dirs(host, env))

    seen: set[str] = set()
    for candidate in candidates:
        key = os.path.normcase(os.path.normpath(str(candidate)))
        if key in seen:
            continue
        seen.add(key)
        found = artdir.find_cli(candidate, host)
        if found is not None:
            return found
    return None


def connect_or_inprocess(
    art_dir: str | Path | None = None,
    *,
    socket_path: Path | str | None = None,
    prefer_server: bool = True,
    env: Mapping[str, str] = os.environ,
    max_workers: int = 2,
    timeout: float | None = 120.0,
) -> ArtBackend:
    """Connect to a running ``ART-cli --server`` when available (and ``prefer_server``
    is true), otherwise fall back cleanly to in-process ``LibArtBackend``."""
    if prefer_server:
        try:
            sock = Path(socket_path) if socket_path is not None else default_server_socket(env)
        except BackendError:
            sock = None
        if sock is not None and ServerBackend.is_running(sock, env=env):
            program_files = artdir.windows_install_root(env)
            flag = str(art_dir) if art_dir is not None else None
            folder = artdir.find_art_dir(flag, env, program_files)
            config_dir = artdir.user_config_dir(env, art_dir=folder)
            return ServerBackend(sock, timeout=timeout, config_dir=config_dir, env=env)
    return LibArtBackend.from_art_dir(art_dir, env=env, max_workers=max_workers)


# -- GUI command backend (ART --cmd / POSIX libART D-Bus) -------------------

START_HINT = "start ART first"
GUI_NAMES: dict[str, tuple[str, ...]] = {
    "windows": ("ART.exe", "ART"),
    "macos": ("ART",),
    "linux": ("ART", "art"),
}
_STRUCTURED_CODES = frozenset({
    "bad_reply",
    "bad_request",
    "busy",
    "empty_queue",
    "internal",
    "not_found",
    "not_open",
    "out_of_range",
    "timeout",
    "unsupported",
    "write_failed",
})


def find_gui_in_dir(folder: Path, system: str | None = None) -> Path | None:
    """Return the ART GUI executable inside ``folder``, if present."""
    for name in GUI_NAMES[system or artdir.host_system()]:
        candidate = folder / name
        if candidate.is_file():
            return candidate
    return None


def find_gui_exe(
    art_dir: Path | None = None,
    env: Mapping[str, str] = os.environ,
    program_files: Path | None = None,
    *,
    system: str | None = None,
) -> Path | None:
    """Locate the ART GUI executable: ``art_dir``, ``ART_DIR``, ``PATH``, or
    standard install folders."""
    sys_name = system or artdir.host_system()
    roots: list[Path] = []
    if art_dir is not None:
        roots.append(art_dir)
    if env.get("ART_DIR"):
        roots.append(Path(env["ART_DIR"]))
    for entry in env.get("PATH", "").split(os.pathsep):
        if entry:
            roots.append(Path(entry))
    pf = program_files if program_files is not None else artdir.windows_install_root(env)
    if pf is not None and pf.is_dir():
        installs = [d for d in pf.iterdir() if d.is_dir() and find_gui_in_dir(d, sys_name)]
        if installs:
            roots.extend(sorted(installs, key=lambda d: d.name, reverse=True))
    roots.extend(artdir.standard_dirs(sys_name, env))
    for folder in roots:
        found = find_gui_in_dir(folder, sys_name)
        if found is not None:
            return found
    return None


def _raise_cmd_error(message: str) -> NoReturn:
    msg = message.strip() or "command failed"
    low = msg.lower()
    if "no running instance" in low:
        raise ArtNotRunning(f"ART is not running ({msg}); {START_HINT}")
    prefix, sep, rest = msg.partition(": ")
    if sep and prefix in _STRUCTURED_CODES:
        raise GuiCmdError(prefix, rest)
    if "no image is open" in low or "is not open" in low:
        raise GuiCmdError("not_open", msg)
    if "no such file" in low or "no such profile" in low:
        raise GuiCmdError("not_found", msg)
    if "timeout" in low:
        raise GuiCmdError("timeout", msg)
    if "unknown command" in low or "not available in this mode" in low:
        raise GuiCmdError("unsupported", msg)
    if "outside the" in low or "out of bounds" in low or "out of range" in low or low.startswith("invalid "):
        raise GuiCmdError("out_of_range", msg)
    raise GuiCmdError("error", msg)


def parse_cmd_reply(raw: str, stderr: str = "") -> Any:
    """Parse one JSON reply line from ``ART --cmd`` / ``artlib.Engine(gui=True)``."""
    text = raw.strip()
    doc: Any = None
    if text:
        try:
            doc = json.loads(text)
        except ValueError:
            # Tolerate any stray non-JSON log lines printed before the reply.
            for line in reversed(text.splitlines()):
                line = line.strip()
                if line.startswith("{"):
                    try:
                        doc = json.loads(line)
                        break
                    except ValueError:
                        continue
    if not isinstance(doc, dict) or not isinstance(doc.get("ok"), bool):
        detail = text[:200] or stderr.strip()[:200]
        raise GuiCmdError("bad_reply", f"unexpected output from ART --cmd: {detail!r}")
    if doc["ok"] is True:
        return doc.get("result")
    error = doc.get("error")
    if isinstance(error, str):
        _raise_cmd_error(error)
    raise GuiCmdError("bad_reply", f"error reply without message: {text[:200]!r}")


def _try_load_artlib(library: Path | None = None) -> Any | None:
    """Load upstream ``artlib`` if available and built with the POSIX GUI backend."""
    try:
        mod = load_artlib_module(lib_path=library)
    except Exception:
        try:
            import artlib as mod  # type: ignore[import-not-found,no-redef]
        except Exception:
            return None
    try:
        if library is not None:
            mod._api(str(library))
        if not mod.has_gui_backend():
            return None
    except Exception:
        return None
    return mod


class GuiCmdBackend:
    """Speaks official ``ART --cmd`` to a running ART GUI instance, implementing
    ``ArtBackend``."""

    max_workers: int = 1

    def __init__(
        self,
        *,
        art_dir: Path | None = None,
        art_exe: Path | None = None,
        command: tuple[str, ...] | None = None,
        timeout: float = 30.0,
        library: Path | None = None,
        bus: str | None = None,
        prefer_libart: bool | None = None,
    ) -> None:
        self.art_dir = art_dir
        self.art_exe = art_exe
        self.command = command
        self.timeout = timeout
        self.library = library
        self.bus = bus
        self._prefer_libart = (artdir.host_system() != "windows") if prefer_libart is None else prefer_libart
        self._lock = threading.RLock()

    @contextmanager
    def session(self, image: Path | None = None) -> Iterator[ArtBackend]:
        with self._lock:
            yield self

    def close(self) -> None:
        # Never shuts down the external ART GUI process.
        pass

    def run(self, *args: Any, timeout: float | None = None) -> Any:
        if not args:
            raise ValueError("no command given")
        argv = [str(a) for a in args]
        limit = self.timeout if timeout is None else timeout

        if self.command is None and self._prefer_libart:
            mod = _try_load_artlib(self.library)
            if mod is not None:
                return self._run_libart(mod, argv, limit)
        return self._run_subprocess(argv, limit)

    def _run_libart(self, artlib: Any, argv: list[str], limit: float) -> Any:
        lib_arg = str(self.library) if self.library is not None else None
        try:
            with artlib.Engine(gui=True, bus=self.bus, timeout=limit, library=lib_arg) as engine:
                res = engine.run(*argv)
        except artlib.ArtError as e:
            msg = str(getattr(e, "message", e))
            if "timeout" in msg.lower():
                raise GuiCmdTimeout(f"ART did not answer `{argv[0]}` within {limit:g} s ({msg})") from None
            raise ArtNotRunning(f"cannot reach running ART GUI ({msg}); {START_HINT}") from None
        return parse_cmd_reply(res.out, res.err)

    def _run_subprocess(self, argv: list[str], limit: float) -> Any:
        if self.command is not None:
            cmd = [*self.command, "--cmd", *argv]
        else:
            exe = self.art_exe or find_gui_exe(self.art_dir)
            if exe is None:
                raise ArtNotRunning(
                    f"ART executable not found; pass --art-dir or set ART_DIR, and {START_HINT}"
                )
            cmd = [str(exe), "--cmd", *argv]
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": limit,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(cmd, **kwargs)
        except subprocess.TimeoutExpired:
            raise GuiCmdTimeout(f"ART did not answer `{argv[0]}` within {limit:g} s") from None
        except OSError as e:
            raise ArtNotRunning(f"cannot run `{cmd[0]}` ({e}); {START_HINT}") from None
        return parse_cmd_reply(proc.stdout, proc.stderr)
