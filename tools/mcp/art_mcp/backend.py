"""In-process libART backend and minimal ``ArtBackend`` protocol.

All Render/AXI operations talk to ART through ``ArtBackend.run(verb, *args)``
(returning the JSON ``result`` dict of the command, or ``{}`` when the command
returns no data) and ``ArtBackend.session(image)`` (checking out an exclusive
engine handle for a multi-verb sequence on one image).

``LibArtBackend`` wraps upstream's ``artlib.Engine(inprocess=True, ...)``,
handles Windows DLL search directories cleanly, discovers ``libART`` and
``data_dir`` via ``artdir``, and pools engine instances up to ``max_workers``
so repeated operations on an image reuse its decoded raw and incremental
preview state.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import os
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from art_mcp import artdir
from art_mcp.concurrency import image_key

ART_ERR_TIMEOUT = 6
ART_ERR_UNSUPPORTED = 8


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


@runtime_checkable
class ArtBackend(Protocol):
    """Minimal contract shared by ``LibArtBackend`` and test fakes."""

    max_workers: int

    def run(self, verb: str, *args: Any) -> dict[str, Any]:
        """Run one ServerCore verb and return its JSON ``result`` dict
        (``{}`` when the reply carries no ``result``)."""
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


def load_artlib_module(lib_path: Path | None = None, data_dir: Path | None = None) -> Any:
    """Import upstream's ``artlib`` Python binding, searching ``sys.path``,
    ``ART_LIBART_PYTHON``, beside ``lib_path`` / ``data_dir``, and the ART
    source tree."""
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
    # Repo layout: tools/mcp/art_mcp/backend.py -> src/libart/bindings/python/artlib.py
    repo_root = Path(__file__).resolve().parents[3]
    candidates.append(repo_root / "src" / "libart" / "bindings" / "python" / "artlib.py")

    for candidate in candidates:
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("artlib", candidate)
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                sys.modules["artlib"] = module
                spec.loader.exec_module(module)
                return module
    raise BackendError(
        "cannot find artlib.py (upstream libART Python binding); "
        "install it or set ART_LIBART_PYTHON to its directory"
    )


FileSig = tuple[str, int, int]


def _file_sig(path: Path) -> FileSig | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (image_key(path.resolve()), st.st_mtime_ns, st.st_size)


def _file_digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


@dataclass
class _EngineSlot:
    engine: Any
    opened_sig: FileSig | None = None
    applied_key: str | None = None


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
        target_sig = _file_sig(image) if image is not None else None
        slot: _EngineSlot | None = None
        try:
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
        if verb == "open" and len(args) == 1:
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
            slot.applied_key = None
            return res

        if verb == "apply" and args:
            cache_key: str | None = None
            if len(args) == 1:
                target = str(args[0])
                if target in (":default", ":neutral"):
                    cache_key = target
                else:
                    cache_key = _file_digest(Path(target))
            if cache_key is not None and slot.applied_key == cache_key:
                return {}
            try:
                res = self._raw_exec(slot.engine, verb, args)
            except BaseException:
                slot.applied_key = None
                raise
            slot.applied_key = cache_key
            return res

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
            msg = result.error or f"{verb} failed"
            low = msg.lower()
            if "unknown command" in low or "not supported" in low or "unsupported" in low:
                raise BackendUnsupported(msg)
            if "timeout" in low:
                raise BackendTimeout(msg)
            raise BackendCommandError(verb, msg)

        data = result.data
        if data is None:
            return {}
        if isinstance(data, dict):
            return data
        return {"result": data}

    def close(self) -> None:
        with self._pool_lock:
            self._closed = True
            idle, self._idle = self._idle, []
        for slot in idle:
            self._close_engine(slot.engine)
