"""Manage a persistent background ``ART-cli --server`` for cross-invocation caching."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from art_mcp.axi.core import Context, Failure, Parser
from art_mcp.axi.output import shown
from art_mcp.backend import BackendError, ServerBackend, default_server_socket, find_art_cli

DEFAULT_START_TIMEOUT = 15.0
DEFAULT_STOP_TIMEOUT = 5.0
_POLL_INTERVAL = 0.05


def build_server(p: Parser) -> None:
    p.add_argument(
        "action",
        choices=("start", "stop", "status"),
        help="start a background ART-cli --server, check status, or stop it (uses --socket or ART_SERVER_SOCKET)",
    )


def _show_socket(sock: Path) -> str:
    """Display socket path cleanly without ``Path.resolve()`` turning Windows
    AF_UNIX reparse points into ``//?/`` paths."""
    return Path(os.path.abspath(sock)).as_posix()


def _resolve_socket(ctx: Context) -> Path:
    if ctx.socket:
        sock = Path(ctx.socket)
    else:
        try:
            sock = default_server_socket(os.environ)
        except BackendError as e:
            raise Failure(str(e), ["pass --socket <path> or set ART_SERVER_SOCKET"], "server_failed") from e
    if len(os.fsencode(str(sock))) >= 108:
        raise Failure(
            f"socket path too long (at most 107 bytes for AF_UNIX): {_show_socket(sock)}",
            ["pass a shorter --socket <path> or set ART_SERVER_SOCKET"],
            "server_failed",
        )
    return sock


def _server_env(cli_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    if sys.platform == "win32":
        # Priority: ART-cli's own folder (bundled release DLLs win), ART_DLL_DIR,
        # MSYS2 UCRT64 runtime (for local CMake builds), then existing PATH.
        priority: list[Path] = [cli_path.parent]
        for entry in env.get("ART_DLL_DIR", "").split(os.pathsep):
            if entry:
                priority.append(Path(entry))
        for msys in (Path(r"C:\msys64\ucrt64\bin"), Path(r"C:\msys64\usr\local\bin")):
            priority.append(msys)
        current = env.get("PATH", "")
        front: list[str] = []
        seen: set[str] = set()
        for folder in priority:
            if not folder.is_dir():
                continue
            key = os.path.normcase(os.path.normpath(str(folder)))
            if key not in seen:
                seen.add(key)
                front.append(str(folder))
        tail = [
            p
            for p in current.split(os.pathsep)
            if p and os.path.normcase(os.path.normpath(p)) not in seen
        ]
        env["PATH"] = os.pathsep.join(front + tail)
    return env


def _spawn_detached(cmd: list[str], env: dict[str, str]) -> subprocess.Popen[bytes]:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "env": env,
    }
    if sys.platform == "win32":
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)


def _run_status(ctx: Context, sock: Path) -> dict[str, Any]:
    if not ServerBackend.is_running(sock, timeout=1.0):
        return {
            "server": "stopped",
            "socket": _show_socket(sock),
            "help": ["art-axi server start"],
        }
    out: dict[str, Any] = {"server": "running", "socket": _show_socket(sock)}
    client = ServerBackend(sock, timeout=ctx.timeout or 5.0)
    try:
        ver = client.run("get-version").get("version")
        if isinstance(ver, str) and ver.strip():
            out["version"] = ver.strip()
    except BackendError:
        pass
    try:
        files = client.run("get-files").get("result")
        if isinstance(files, list) and files and isinstance(files[0], str):
            out["open_file"] = shown(files[0])
    except BackendError:
        pass
    out["help"] = ["art-axi server stop"]
    return out


def _run_start(ctx: Context, sock: Path) -> dict[str, Any]:
    if ServerBackend.is_running(sock, timeout=0.5):
        return {
            "server": "already running (no-op)",
            "socket": _show_socket(sock),
            "help": ["art-axi server status", "art-axi server stop"],
        }
    cli_path = find_art_cli(ctx.art_dir, env=os.environ)
    if cli_path is None:
        raise Failure(
            "ART-cli not found; pass --art-dir or set ART_DIR",
            [
                "set ART_DIR to your ART build/install folder",
                "or pass --art-dir <folder> to `art-axi server start`",
            ],
            "art_not_found",
        )
    try:
        sock.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise Failure(f"cannot create socket directory {shown(sock.parent)}: {e}", code="server_failed") from e

    # servermode.cc requires --socket PATH before --server.
    cmd = [str(cli_path), "--socket", str(sock), "--server"]
    try:
        proc = _spawn_detached(cmd, _server_env(cli_path))
    except OSError as e:
        raise Failure(f"cannot start {shown(cli_path)}: {e}", code="server_failed") from e

    wait_s = ctx.timeout if ctx.timeout is not None else DEFAULT_START_TIMEOUT
    deadline = time.monotonic() + max(0.1, wait_s)
    while time.monotonic() < deadline:
        if ServerBackend.is_running(sock, timeout=0.5):
            return {
                "server": "started",
                "pid": proc.pid,
                "socket": _show_socket(sock),
                "help": ["art-axi server status", "art-axi server stop"],
            }
        rc = proc.poll()
        if rc is not None:
            raise Failure(
                f"ART-cli --server exited early with status {rc}",
                ["verify your ART build with `ART-cli --server -V`"],
                "server_failed",
            )
        time.sleep(_POLL_INTERVAL)

    try:
        proc.terminate()
    except OSError:
        pass
    raise Failure(
        f"ART-cli --server did not respond on {_show_socket(sock)} within {wait_s:g}s",
        ["retry with --timeout <seconds>"],
        "timeout",
    )


def _run_stop(ctx: Context, sock: Path) -> dict[str, Any]:
    if not ServerBackend.is_running(sock, timeout=0.5):
        return {
            "server": "not running (no-op)",
            "socket": _show_socket(sock),
        }
    client = ServerBackend(sock, timeout=ctx.timeout or 10.0)
    try:
        client.run("quit")
    except BackendError as e:
        if ServerBackend.is_running(sock, timeout=0.5):
            raise Failure(f"cannot stop ART-cli --server: {e}", code="server_failed") from e

    wait_s = min(ctx.timeout, 10.0) if ctx.timeout is not None else DEFAULT_STOP_TIMEOUT
    deadline = time.monotonic() + max(0.1, wait_s)
    while time.monotonic() < deadline:
        if not ServerBackend.is_running(sock, timeout=0.2):
            return {"server": "stopped", "socket": _show_socket(sock)}
        time.sleep(_POLL_INTERVAL)
    raise Failure(
        f"ART-cli --server on {_show_socket(sock)} did not exit within {wait_s:g}s",
        ["check `art-axi server status`"],
        "timeout",
    )


def run_server(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    sock = _resolve_socket(ctx)
    if a.action == "status":
        return _run_status(ctx, sock)
    if a.action == "start":
        return _run_start(ctx, sock)
    return _run_stop(ctx, sock)
