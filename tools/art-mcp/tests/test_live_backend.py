"""Tests for ``GuiCmdBackend`` (subprocess ``ART --cmd`` and POSIX ``artlib.Engine(gui=True)``)."""

from __future__ import annotations

import json
import sys
import textwrap
from types import SimpleNamespace

import pytest

from art_mcp.live import backend as live_backend
from art_mcp.live.backend import ArtNotRunning, GuiCmdBackend, GuiCmdError, GuiCmdTimeout, parse_cmd_reply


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


def make_backend(script, **kw) -> GuiCmdBackend:
    return GuiCmdBackend(command=(sys.executable, str(script)), **kw)


def test_subprocess_runs_cmd_and_returns_result(fake_art_script):
    backend = make_backend(fake_art_script)
    assert backend.run("get-version") == {"version": "1.26.test"}
    with backend.session() as eng:
        assert eng.run("get-version") == {"version": "1.26.test"}
    backend.close()


def test_subprocess_preserves_unicode_arguments(fake_art_script):
    assert make_backend(fake_art_script).run("echo", "C:/Fotos/Größe.ARW") == ["C:/Fotos/Größe.ARW"]


def test_void_ok_reply_returns_none(fake_art_script):
    assert make_backend(fake_art_script).run("void") is None


def test_stray_lines_before_json_reply_are_tolerated(fake_art_script):
    assert make_backend(fake_art_script).run("noisy") == ["a.ARW"]


def test_no_running_instance_raises_art_not_running(fake_art_script):
    with pytest.raises(ArtNotRunning, match="start ART first"):
        make_backend(fake_art_script).run("not-running")


def test_structured_error_code_is_preserved(fake_art_script):
    with pytest.raises(GuiCmdError) as exc:
        make_backend(fake_art_script).run("structured")
    assert (exc.value.code, exc.value.message) == ("empty_queue", "the export queue has no entries")


def test_upstream_not_found_error_is_mapped(fake_art_script):
    with pytest.raises(GuiCmdError) as exc:
        make_backend(fake_art_script).run("no-file")
    assert exc.value.code == "not_found" and "/missing.ARW" in exc.value.message


def test_non_json_output_is_bad_reply(fake_art_script):
    with pytest.raises(GuiCmdError) as exc:
        make_backend(fake_art_script).run("bad-json")
    assert exc.value.code == "bad_reply"


def test_slow_command_times_out(fake_art_script):
    with pytest.raises(GuiCmdTimeout, match="slow"):
        make_backend(fake_art_script, timeout=0.3).run("slow")


def test_missing_executable_raises_art_not_running(tmp_path, monkeypatch):
    monkeypatch.delenv("ART_DIR", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(live_backend, "find_gui_exe", lambda *a, **kw: None)
    with pytest.raises(ArtNotRunning, match="ART executable not found"):
        GuiCmdBackend(prefer_libart=False).run("get-version")


def test_posix_prefers_artlib_engine_gui_mode(monkeypatch):
    seen: list[tuple[dict, tuple]] = []

    class FakeArtError(Exception):
        def __init__(self, message: str) -> None:
            super().__init__(message)
            self.message = message

    class FakeEngine:
        def __init__(self, **kw) -> None:
            self.kw = kw

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def run(self, *args):
            seen.append((self.kw, args))
            return SimpleNamespace(out=json.dumps({"ok": True, "result": ["photo.ARW"]}), err="")

    fake_mod = SimpleNamespace(Engine=FakeEngine, ArtError=FakeArtError, has_gui_backend=lambda: True)
    monkeypatch.setattr(live_backend, "_try_load_artlib", lambda _lib=None: fake_mod)

    backend = GuiCmdBackend(prefer_libart=True, timeout=12.0)
    assert backend.run("get-files") == ["photo.ARW"]
    assert seen == [({"gui": True, "bus": None, "timeout": 12.0, "library": None}, ("get-files",))]


def test_artlib_error_maps_timeout_and_not_running(monkeypatch):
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
        live_backend,
        "_try_load_artlib",
        lambda _lib=None: SimpleNamespace(
            Engine=lambda **kw: FailingEngine("no ART instance on D-Bus"), ArtError=FakeArtError
        ),
    )
    with pytest.raises(ArtNotRunning, match="D-Bus"):
        GuiCmdBackend(prefer_libart=True).run("get-files")

    monkeypatch.setattr(
        live_backend,
        "_try_load_artlib",
        lambda _lib=None: SimpleNamespace(Engine=lambda **kw: FailingEngine("request timeout"), ArtError=FakeArtError),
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
