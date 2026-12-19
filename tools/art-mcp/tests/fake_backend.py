"""In-process fake ``ArtBackend`` for Render and AXI unit tests.

Implements the exact ServerCore / libART verb contract in-memory with real
Pillow images, configurable failure/timeout/unsupported hooks, and concurrency
tracking — no subprocesses needed.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from PIL import Image

from art_mcp import keyfile
from art_mcp.backend import (
    ArtBackend,
    BackendCommandError,
    BackendUnsupported,
)
from art_mcp.keyfile import KeyFile

DEFAULT_PROFILE = """[Version]
AppVersion=9.9.9
Version=1045

[Exposure]
Enabled=true
Compensation=0
Black=0

[White Balance]
Enabled=true
Setting=Camera

[Crop]
Enabled=false
X=-1
Y=-1
W=-1
H=-1

[LensProfile]
LcMode=none
UseDistortion=true
UseVignette=true
UseCA=false
"""

EXIF_KEY_MAP = {
    "Make": "Exif.Image.Make",
    "Model": "Exif.Image.Model",
    "LensModel": "Exif.Photo.LensModel",
    "Lens": "Exif.Photo.Lens",
    "ISO": "Exif.Photo.ISOSpeedRatings",
    "ExposureTime": "Exif.Photo.ExposureTime",
    "FNumber": "Exif.Photo.FNumber",
    "FocalLength": "Exif.Photo.FocalLength",
    "DateTimeOriginal": "Exif.Photo.DateTimeOriginal",
    "ImageWidth": "Exif.Image.ImageWidth",
    "ImageHeight": "Exif.Image.ImageLength",
    "Orientation": "Exif.Image.Orientation",
    "Software": "Exif.Image.Software",
}


def _to_exiv2_metadata(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if k.startswith("__"):
            continue
        out[EXIF_KEY_MAP.get(k, f"Exif.Image.{k}")] = v
    return out


class _FakeSessionHandle:
    def __init__(self, parent: FakeArtBackend) -> None:
        self._parent = parent
        self.max_workers = parent.max_workers
        self.image: Path | None = None
        self.params: KeyFile = keyfile.loads(parent.default_profile)

    def run(self, verb: str, *args: Any) -> dict[str, Any]:
        return self._parent._dispatch(self, verb, tuple(str(a) for a in args))

    @contextmanager
    def session(self, image: Path | None = None) -> Iterator[ArtBackend]:
        yield self

    def close(self) -> None:
        pass


class FakeArtBackend:
    """Thread-safe in-memory ``ArtBackend`` for unit tests."""

    def __init__(
        self,
        *,
        version: str = "9.9.9",
        frame_size: tuple[int, int] = (6000, 4000),
        default_profile: str = DEFAULT_PROFILE,
        max_workers: int = 2,
    ) -> None:
        self.version = version
        self.frame_size = frame_size
        self.default_profile = default_profile
        self.max_workers = max(1, max_workers)

        # Call recording and concurrency tracking.
        self._lock = threading.Lock()
        self._slots = threading.Semaphore(self.max_workers)
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.applied: list[tuple[str, KeyFile]] = []
        self.intervals: list[tuple[float, float]] = []
        self._active = 0
        self.peak_active = 0
        self.closed = False

        # Test control knobs.
        self.delay: float = 0.0
        self.verb_delays: dict[str, float] = {}
        self.fail_verbs: dict[str, Exception] = {}
        self.on_call: Callable[[str, tuple[str, ...], _FakeSessionHandle], dict[str, Any] | None] | None = None
        self.warnings: list[str] = []
        self.skip_output: bool = False
        self.png_source: Path | None = None
        self.png_dir: Path | None = None
        self.spots_mode: str | None = None  # "unsupported", "nostage"
        self.spots_fail_x: int | None = None
        self.spots_slow_x: int | None = None
        self.metadata_unsupported: bool = False
        self.metadata_by_path: dict[str, dict[str, Any]] = {}
        self.embedded_icc: bool = False
        self.resolved_input_trc: str = "raw_linear"
        self.stage_stats_overrides: dict[str, Any] = {}
        self.exported_profiles: dict[str, KeyFile] = {}
        self.exported_by_image: dict[str, KeyFile] = {}
        self.preview_profiles: dict[str, KeyFile] = {}

    def calls_for(self, verb: str) -> list[tuple[str, ...]]:
        with self._lock:
            return [args for v, args in self.calls if v == verb]

    def reset_calls(self) -> None:
        with self._lock:
            self.calls.clear()
            self.intervals.clear()
            self.peak_active = 0

    @contextmanager
    def session(self, image: Path | None = None) -> Iterator[ArtBackend]:
        self._slots.acquire()
        start = time.monotonic()
        with self._lock:
            self._active += 1
            if self._active > self.peak_active:
                self.peak_active = self._active
        try:
            yield _FakeSessionHandle(self)
        finally:
            end = time.monotonic()
            with self._lock:
                self._active -= 1
                self.intervals.append((start, end))
            self._slots.release()

    def run(self, verb: str, *args: Any) -> dict[str, Any]:
        with self.session() as eng:
            return eng.run(verb, *args)

    def close(self) -> None:
        self.closed = True

    def _frame_for(self, params: KeyFile) -> tuple[int, int]:
        w, h = self.frame_size
        rotate = params.get("Coarse Transformation", {}).get("Rotate", "0")
        if rotate in ("90", "270"):
            return h, w
        return w, h

    def _png_for(self, image: Path | None) -> Path | None:
        if self.png_dir is not None and image is not None:
            own = self.png_dir / f"{image.stem}.png"
            if own.is_file():
                return own
        return self.png_source

    def _dispatch(self, handle: _FakeSessionHandle, verb: str, args: tuple[str, ...]) -> dict[str, Any]:
        with self._lock:
            self.calls.append((verb, args))

        delay = self.verb_delays.get(verb, self.delay)
        if delay > 0:
            time.sleep(delay)

        if self.on_call is not None:
            custom = self.on_call(verb, args, handle)
            if custom is not None:
                return custom

        err = self.fail_verbs.get(verb)
        if err is not None:
            raise err

        if verb == "get-version":
            return {"version": self.version}

        if verb == "get-config":
            return {"mode": "lib", "data-dir": "", "user-config-dir": "", "cache-dir": ""}

        if verb == "open":
            if len(args) != 1:
                raise BackendCommandError(verb, "usage: open FILE")
            img = Path(args[0])
            if not img.is_file():
                raise BackendCommandError(verb, f"no such file: {img}")
            handle.image = img
            handle.params = keyfile.loads(self.default_profile)
            return {}

        if verb == "apply":
            if not args:
                raise BackendCommandError(verb, "usage: apply PROFILE")
            if args == (":default",) or args == (":neutral",):
                handle.params = keyfile.loads(self.default_profile)
                return {}
            append = "--append" in args
            target = Path(args[-1])
            if not target.is_file():
                raise BackendCommandError(verb, f"no such profile: {target}")
            loaded = keyfile.loads(target.read_text(encoding="utf-8"))
            if append:
                merged = {g: dict(v) for g, v in handle.params.items()}
                for g, v in loaded.items():
                    merged.setdefault(g, {}).update(v)
                handle.params = merged
            else:
                handle.params = loaded
            with self._lock:
                self.applied.append((str(handle.image or ""), {g: dict(v) for g, v in handle.params.items()}))
            return {}

        if verb == "get-params":
            return {"params": keyfile.dumps(handle.params)}

        if verb == "get-info":
            if handle.image is None:
                raise BackendCommandError(verb, "no image is open")
            fw, fh = self._frame_for(handle.params)
            return {
                "file": str(handle.image),
                "is_raw": True,
                "source_width": self.frame_size[0],
                "source_height": self.frame_size[1],
                "full_width": fw,
                "full_height": fh,
                "make": "",
                "model": "",
                "lens": "",
                "iso": 0,
                "f_number": 0,
                "focal_length_mm": 0,
                "shutter_s": 0,
                "exposure_compensation": 0,
                "orientation": "",
                "embedded_icc": self.embedded_icc,
                "resolved_input_trc": self.resolved_input_trc,
            }

        if verb == "get-metadata":
            if self.metadata_unsupported:
                raise BackendUnsupported("unknown command: get-metadata")
            if handle.image is None:
                raise BackendCommandError(verb, "no image is open")
            key = str(handle.image)
            if key in self.metadata_by_path:
                return dict(self.metadata_by_path[key])
            exif_sidecar = handle.image.with_name(handle.image.name + ".exif.json")
            if exif_sidecar.is_file():
                data = json.loads(exif_sidecar.read_text(encoding="utf-8"))
                if "__error__" in data:
                    raise BackendCommandError(verb, str(data["__error__"]))
                return _to_exiv2_metadata(data)
            raise BackendCommandError(verb, f"cannot read the metadata of {handle.image}")

        if verb == "preview":
            return self._preview(handle, args)

        if verb == "export":
            return self._export(handle, args)

        if verb == "sample-spots":
            return self._sample_spots(handle, args)

        if verb == "stage-stats":
            return self._stage_stats(handle, args)

        raise BackendUnsupported(f"unknown command: {verb}")

    def _preview(self, handle: _FakeSessionHandle, args: tuple[str, ...]) -> dict[str, Any]:
        if handle.image is None:
            raise BackendCommandError("preview", "no image is open")
        out = Path(args[0])
        scale = 1.0
        fw, fh = self._frame_for(handle.params)
        cx, cy, cw, ch = 0, 0, fw, fh
        i = 1
        while i < len(args):
            if args[i] == "--scale" and i + 1 < len(args):
                scale = float(args[i + 1])
                i += 2
            elif args[i] == "--crop" and i + 1 < len(args):
                cx, cy, cw, ch = (int(p) for p in args[i + 1].split(","))
                i += 2
            else:
                i += 1
        if cx < 0 or cy < 0 or cw <= 0 or ch <= 0 or cx + cw > fw or cy + ch > fh:
            raise BackendCommandError("preview", f"crop out of bounds (full image is {fw}x{fh})")
        ow = max(1, round(cw * scale))
        oh = max(1, round(ch * scale))
        if not self.skip_output:
            if out.suffix.lower() == ".png":
                src = self._png_for(handle.image)
                if src is not None:
                    shutil.copyfile(src, out)
                else:
                    colour = self._profile_colour(handle.params)
                    Image.new("RGB", (min(ow, 1024), min(oh, 1024)), colour).save(out, "PNG")
            else:
                colour = self._profile_colour(handle.params)
                Image.new("RGB", (ow, oh), colour).save(out, "JPEG", quality=95)
        with self._lock:
            self.preview_profiles[str(out)] = {g: dict(v) for g, v in handle.params.items()}
        reply: dict[str, Any] = {"file": str(out), "width": ow, "height": oh}
        if self.warnings:
            reply["warnings"] = list(self.warnings)
        return reply

    def _export(self, handle: _FakeSessionHandle, args: tuple[str, ...]) -> dict[str, Any]:
        if handle.image is None:
            raise BackendCommandError("export", "no image is open")
        out = Path(args[0])
        fmt = out.suffix.lstrip(".").lower()
        overwrite = "--overwrite" in args
        if "--format" in args:
            idx = args.index("--format")
            fmt = args[idx + 1].lower()
        if out.exists() and not overwrite:
            raise BackendCommandError("export", f"{out} already exists (use --overwrite)")
        if not self.skip_output:
            colour = self._profile_colour(handle.params)
            img = Image.new("RGB", (64, 48), colour)
            if fmt in ("jpg", "jpeg"):
                img.save(out, "JPEG", quality=90)
            elif fmt == "png":
                img.save(out, "PNG")
            elif fmt in ("tif", "tiff"):
                img.save(out, "TIFF")
            else:
                raise BackendCommandError("export", f"unknown format {fmt!r}")
        with self._lock:
            snap = {g: dict(v) for g, v in handle.params.items()}
            self.exported_profiles[str(out)] = snap
            self.exported_by_image[str(handle.image)] = snap
        reply: dict[str, Any] = {"file": str(out), "width": 64, "height": 48, "format": fmt}
        if self.warnings:
            reply["warnings"] = list(self.warnings)
        return reply

    def _sample_spots(self, handle: _FakeSessionHandle, args: tuple[str, ...]) -> dict[str, Any]:
        if self.spots_mode == "unsupported":
            raise BackendUnsupported("unknown command: sample-spots")
        if handle.image is None:
            raise BackendCommandError("sample-spots", "no image is open")
        stage = "source"
        pos_args: list[str] = []
        i = 0
        while i < len(args):
            if args[i] == "--stage" and i + 1 < len(args):
                stage = args[i + 1]
                i += 2
            else:
                pos_args.append(args[i])
                i += 1
        size = int(pos_args[0])
        space = pos_args[1]
        if space not in ("working", "input", "camera"):
            raise BackendCommandError("sample-spots", f"invalid space: {space}")
        coords = [int(v) for v in pos_args[2:]]
        xs = coords[::2]
        if self.spots_fail_x is not None and self.spots_fail_x in xs:
            raise BackendCommandError("sample-spots", "sampling failed")
        if self.spots_slow_x is not None and xs and xs[0] == self.spots_slow_x:
            time.sleep(0.5)
        fw, fh = self._frame_for(handle.params)
        spots = [
            {
                "x": x,
                "y": y,
                "avg": [float(x), float(y), float(size)],
                "max": [float(x + 1), float(y + 1), float(size + 1)],
                "sd": [0.0, 0.0, 0.0],
            }
            for x, y in zip(coords[::2], coords[1::2], strict=True)
        ]
        reply: dict[str, Any] = {"width": fw, "height": fh, "spots": spots}
        if stage == "source":
            reply["stage"] = "source"
            reply["unit"] = "linear_65535"
        elif self.spots_mode != "nostage":
            reply["stage"] = stage
            reply["unit"] = "linear_65535"
            reply["film"] = "disabled"
            reply["w"] = None
        return reply

    def _stage_stats(self, handle: _FakeSessionHandle, args: tuple[str, ...]) -> dict[str, Any]:
        if self.spots_mode == "unsupported":
            raise BackendUnsupported("unknown command: stage-stats")
        if handle.image is None:
            raise BackendCommandError("stage-stats", "no image is open")
        stage = "converted"
        bins = 256
        maxsize = 0
        preview_out: Path | None = None
        i = 0
        while i < len(args):
            opt = args[i]
            if opt == "--stage" and i + 1 < len(args):
                stage = args[i + 1]
                i += 2
            elif opt == "--bins" and i + 1 < len(args):
                bins = int(args[i + 1])
                i += 2
            elif opt == "--maxsize" and i + 1 < len(args):
                maxsize = int(args[i + 1])
                i += 2
            elif opt == "--region" and i + 1 < len(args):
                i += 2
            elif opt == "--preview" and i + 1 < len(args):
                preview_out = Path(args[i + 1])
                i += 2
            else:
                i += 1
        lo, hi = -6553.5, 131070.0
        middle = bins // 2
        channels = []
        for index in range(3):
            hist = [0] * bins
            hist[min(middle + index, bins - 1)] = 100
            val = lo + (middle + index + 0.5) / bins * (hi - lo)
            channels.append({
                "min": val, "max": val, "mean": val, "p01": val, "p50": val, "p99": val,
                "below": 0, "above": 0, "nonfinite": 0,
                "negative_frac": 0.0, "above_one_frac": 0.0, "floor_hit_frac": 0.0,
                "hist": hist,
            })
        fw, fh = self._frame_for(handle.params)
        width = maxsize or fw
        height = max(1, round(width * fh / fw))
        if preview_out is not None and not self.skip_output:
            colour = self._profile_colour(handle.params)
            Image.new("RGB", (width, height), colour).save(preview_out, "JPEG", quality=92)
        reply: dict[str, Any] = {
            "stage": stage,
            "unit": "linear_65535",
            "film": "disabled",
            "width": width,
            "height": height,
            "source_width": fw,
            "source_height": fh,
            "w": None,
            "range": [lo, hi],
            "any_above_one_frac": 0.0,
            "all_above_one_frac": 0.0,
            "pre_tone_any_above_one_frac": 0.0,
            "pre_tone_all_above_one_frac": 0.0,
            "channels": channels,
        }
        if self.stage_stats_overrides:
            for k, v in self.stage_stats_overrides.items():
                if k == "channels" and isinstance(v, list):
                    for ch_dict, ov in zip(channels, v, strict=False):
                        if isinstance(ov, dict):
                            ch_dict.update(ov)
                else:
                    reply[k] = v
        if self.warnings:
            reply["warnings"] = list(self.warnings)
        return reply

    @staticmethod
    def _profile_colour(params: KeyFile) -> tuple[int, int, int]:
        digest = hashlib.md5(keyfile.dumps(params).encode("utf-8")).digest()
        return (digest[0], digest[1], digest[2])


def peak_overlap(intervals: list[tuple[float, float]]) -> int:
    """Maximum number of ``(start, end)`` intervals overlapping at any moment."""
    events = [(s, 1) for s, _ in intervals] + [(e, -1) for _, e in intervals]
    events.sort(key=lambda item: (item[0], item[1]))
    running = peak = 0
    for _, delta in events:
        running += delta
        peak = max(peak, running)
    return peak
