"""In-process fake for ``GuiCmdBackend`` speaking official ``ART --cmd`` verbs."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fake_backend import _to_exiv2_metadata

from art_mcp import keyfile
from art_mcp.live.backend import ArtNotRunning, GuiCmdError, GuiCmdTimeout

Handler = Callable[[list[str], float | None], Any]
"""Given the verb's CLI arguments and optional timeout, return the JSON ``result``
(or raise ``ArtNotRunning`` / ``GuiCmdTimeout`` / ``GuiCmdError``)."""


def answer(result: Any) -> Handler:
    return lambda _args, _timeout: result


def fail(code: str, message: str) -> Handler:
    def _raise(_args: list[str], _timeout: float | None) -> Any:
        raise GuiCmdError(code, message)

    return _raise


def write_preview(jpeg: bytes, *, width: int, height: int) -> Handler:
    """Like ``ART --cmd preview OUTFILE [--scale F]``: writes ``jpeg`` to OUTFILE."""

    def _reply(args: list[str], _timeout: float | None) -> dict[str, Any]:
        output = args[0]
        Path(output).write_bytes(jpeg)
        return {"file": output, "width": width, "height": height}

    return _reply


class FakeGuiBackend:
    """Test double implementing ``LiveBackend`` for official ``ART --cmd``."""

    def __init__(self, *, running: bool = True, timeout: float = 30.0) -> None:
        self.running = running
        self.timeout = timeout
        self.calls: list[tuple[str, ...]] = []
        self.verbs: dict[str, Handler] = {
            "get-version": answer({"version": "1.26.test"}),
            "get-files": answer([]),
        }

    def run(self, *args: Any, timeout: float | None = None) -> Any:
        argv = tuple(str(a) for a in args)
        self.calls.append(argv)
        if not self.running:
            raise ArtNotRunning("ART is not running (no running instance); start ART first")
        verb, rest = argv[0], list(argv[1:])
        handler = self.verbs.get(verb)
        if handler is None:
            raise GuiCmdError("unsupported", f"unknown command: {verb}")
        return handler(rest, timeout)

    def calls_for(self, verb: str) -> list[list[str]]:
        return [list(c[1:]) for c in self.calls if c and c[0] == verb]


class FakeEditor:
    """Images open in a fake ART editor behind official ``ART --cmd`` verbs."""

    def __init__(self, backend: FakeGuiBackend) -> None:
        self.backend = backend
        self.images: dict[str, dict[str, Any]] = {}
        self.order: list[str] = []
        """Keys in ``self.images``; index 0 is the active editor tab."""
        self.applied: list[dict[str, str]] = []
        """Each ``apply`` received: ``{"path", "label", "profile"}``."""
        self.saved: list[str] = []
        self.loadable: set[str] = set()
        self.open_delay = 0.0
        """Simulated load time (raises ``GuiCmdTimeout`` if > call timeout)."""
        self.queue: list[dict[str, Any]] = []
        self.queue_running = False
        self.auto_start = False
        backend.verbs.update({
            "get-version": answer({"version": "1.26.test"}),
            "get-files": self._get_files,
            "get-info": self._get_info,
            "get-metadata": self._get_metadata,
            "get-params": self._get_params,
            "get-default-params": self._get_default_params,
            "get-history": self._get_history,
            "apply": self._apply,
            "undo": lambda args, t: self._step(-1),
            "redo": lambda args, t: self._step(+1),
            "open": self._open,
            "save": self._save,
            "export": self._export,
            "queue-start": self._queue_start,
            "queue-status": self._queue_status,
        })

    def add(
        self,
        path: str,
        profile: str,
        width: int | None = 6000,
        height: int | None = 4000,
        *,
        default_profile: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        key = os.path.normcase(path)
        self.images[key] = {
            "path": path,
            "width": width,
            "height": height,
            "history": [("Photo loaded", keyfile.loads(profile))],
            "position": 0,
            "default_profile": default_profile if default_profile is not None else profile,
            "metadata": metadata,
        }
        if key not in self.order:
            self.order.append(key)

    def _active(self) -> dict[str, Any]:
        if not self.order:
            raise GuiCmdError("not_open", "no image is open in the editor")
        return self.images[self.order[0]]

    def profile(self, path: str) -> keyfile.KeyFile:
        image = self.images[os.path.normcase(path)]
        result: keyfile.KeyFile = image["history"][image["position"]][1]
        return result

    def labels(self, path: str) -> list[str]:
        return [label for label, _ in self.images[os.path.normcase(path)]["history"]]

    def _get_files(self, _args: list[str], _timeout: float | None) -> list[str]:
        return [self.images[k]["path"] for k in self.order]

    def _get_info(self, _args: list[str], _timeout: float | None) -> dict[str, Any]:
        image = self._active()
        info: dict[str, Any] = {"file": image["path"], "is_raw": True}
        if image["width"] is not None and image["height"] is not None:
            info["full_width"] = image["width"]
            info["full_height"] = image["height"]
        return info

    def _get_metadata(self, _args: list[str], _timeout: float | None) -> dict[str, Any]:
        image = self._active()
        if image["metadata"] is not None:
            return dict(image["metadata"])
        p = Path(image["path"])
        sidecar = p.with_name(p.name + ".exif.json")
        if sidecar.is_file():
            data = json.loads(sidecar.read_text(encoding="utf-8"))
            if "__error__" in data:
                raise GuiCmdError("error", str(data["__error__"]))
            return _to_exiv2_metadata(data)
        raise GuiCmdError("error", f"cannot read the metadata of {image['path']}")

    def _get_params(self, _args: list[str], _timeout: float | None) -> dict[str, Any]:
        image = self._active()
        return {"params": keyfile.dumps(image["history"][image["position"]][1])}

    def _get_default_params(self, _args: list[str], _timeout: float | None) -> dict[str, Any]:
        image = self._active()
        return {"params": image["default_profile"]}

    def _get_history(self, _args: list[str], _timeout: float | None) -> dict[str, Any]:
        image = self._active()
        entries = [
            {"index": i, "selected": i == image["position"], "text": label, "value": ""}
            for i, (label, _) in enumerate(image["history"])
        ]
        return {"selected": image["position"], "entries": entries}

    def _apply(self, args: list[str], _timeout: float | None) -> None:
        image = self._active()
        arp_path = Path(args[0])
        text = arp_path.read_text(encoding="utf-8")
        label = arp_path.name
        parsed = keyfile.loads(text)
        self.applied.append({"path": image["path"], "label": label, "profile": text})
        merged = {g: dict(keys) for g, keys in image["history"][image["position"]][1].items()}
        for group, keys in parsed.items():
            merged.setdefault(group, {}).update(keys)
        del image["history"][image["position"] + 1 :]
        image["history"].append((label, merged))
        image["position"] = len(image["history"]) - 1

    def _step(self, by: int) -> dict[str, Any]:
        image = self._active()
        target = image["position"] + by
        if target < 0:
            raise GuiCmdError("error", "nothing to undo")
        if target >= len(image["history"]):
            raise GuiCmdError("error", "nothing to redo")
        image["position"] = target
        return {
            "selected": image["position"],
            "count": len(image["history"]),
            "text": image["history"][image["position"]][0],
            "snapshot": None,
        }

    def _open(self, args: list[str], timeout: float | None) -> None:
        path = args[0]
        key = os.path.normcase(path)
        if key in self.images:
            self.order.remove(key)
            self.order.insert(0, key)
            return
        if path not in self.loadable:
            raise GuiCmdError("not_found", f"no such file: {path}")
        if timeout is not None and self.open_delay > timeout:
            raise GuiCmdTimeout(f"ART did not answer `open` within {timeout:g} s")
        self.add(path, "[Exposure]\nCompensation=0\n")
        self.order.remove(key)
        self.order.insert(0, key)

    def _save(self, _args: list[str], _timeout: float | None) -> dict[str, Any]:
        image = self._active()
        self.saved.append(image["path"])
        return {"file": image["path"] + ".arp"}

    def _export(self, args: list[str], _timeout: float | None) -> dict[str, Any]:
        image = self._active()
        outfile = args[0]
        parsed: dict[str, Any] = {"output": outfile, "argv": list(args)}
        i = 1
        while i < len(args):
            opt = args[i]
            if opt == "--float":
                parsed["float"] = True
                i += 1
            elif opt in ("--format", "--quality", "--bits", "--profile") and i + 1 < len(args):
                parsed[opt.lstrip("-")] = args[i + 1]
                i += 2
            else:
                i += 1
        self.queue.append({
            "path": image["path"],
            "output": outfile,
            "state": "queued",
            "progress": 0.0,
            "error": None,
            "args": parsed,
        })
        self.queue_running = self.queue_running or self.auto_start
        return {"file": outfile, "format": parsed.get("format", ""), "queued": True}

    def _queue_start(self, _args: list[str], _timeout: float | None) -> dict[str, Any]:
        if self.queue_running:
            return {"running": True, "already_running": True}
        if not self.queue:
            raise GuiCmdError("empty_queue", "the export queue has no entries")
        self.queue_running = True
        return {"running": True, "already_running": False}

    def _queue_status(self, _args: list[str], _timeout: float | None) -> dict[str, Any]:
        entries = [{k: v for k, v in entry.items() if k != "args"} for entry in self.queue]
        return {"running": self.queue_running, "auto_start": self.auto_start, "entries": entries}
