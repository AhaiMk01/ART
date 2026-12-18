"""Client for a running ART GUI via official ``ART --cmd``.

On POSIX (Linux, macOS) this speaks to the running ART GUI through libART's
official D-Bus backend (``artlib.Engine(gui=True)``, which never launches ART),
falling back to ``ART --cmd ...`` if libART is unavailable. On Windows it runs
``ART.exe --cmd ...`` as a subprocess, which forwards the command to the running
ART instance and fails with ``no running instance`` without starting a GUI.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn, Protocol, runtime_checkable

from art_mcp import artdir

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


class ArtNotRunning(Exception):
    """No running ART GUI instance to talk to."""


class GuiCmdTimeout(Exception):
    """ART accepted the command but did not answer in time."""


class GuiCmdError(Exception):
    """ART returned an error (or unparseable output)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@runtime_checkable
class LiveBackend(Protocol):
    """Minimal contract shared by ``GuiCmdBackend`` and test fakes."""

    timeout: float

    def run(self, *args: Any, timeout: float | None = None) -> Any:
        """Run one ``ART --cmd`` verb and return its JSON ``result`` (or None
        when the reply has no ``result``)."""
        ...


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
        from art_mcp.backend import load_artlib_module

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
    """Speaks official ``ART --cmd`` to a running ART GUI instance."""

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
