"""In-process fake ``ArtBackend`` for Render and AXI unit tests.

Implements the exact ServerCore / libART verb contract in-memory with real
Pillow images, configurable failure/timeout/unsupported hooks, and concurrency
tracking — no subprocesses needed.
"""

from __future__ import annotations

import hashlib
import json
import os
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
from art_mcp.printprojection import suppressed_drt_tools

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

[Print Projection]
Version=1
Enabled=false
Target=agx_neutral_v1
StockURI=
StockSHA256=
View=stock
PrintExposureEV=0
LightsRGB=0;0;0;
Preflash=0
PrintGamma=1
ViewingFlare=0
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
        self.print_projection_protocol: int | None = 1
        self.export_intents: list[str] = ["display", "scene_linear"]
        self.stage_stats_file = True  # False: an ART that has no `stage-stats --file`
        self.stage_stats_stages: list[str] = ["converted", "projection_input", "projected"]
        self.drop_print_projection_on_apply: bool = False
        self.drop_print_projection_keys_on_apply: set[str] = set()
        self.print_stocks_unsupported: bool = False
        self.gamut_affected_frac_override: float | None = None
        self.standards_sha256: str = "9" * 64
        self.print_stocks: list[dict[str, Any]] = [
            {
                "id": "agx_neutral_v1",
                "name": "AgX Neutral ART v1",
                "medium": "neutral",
                "model_type": "agx",
                "default_view": "fixed",
                "allowed_views": ["fixed"],
                "method": "analytic",
                "approximation": False,
                "file": "",
                "sha256": "",
                "available": True,
                "unavailable_reason": "",
                "license": "GPL-3.0-or-later",
                "attribution": "ART",
            },
            {
                "id": "kodak_2383_v1",
                "name": "Kodak VISION 2383 (derived approximation)",
                "medium": "film",
                "model_type": "transmission",
                "default_view": "xenon",
                "allowed_views": ["xenon"],
                "method": "derived",
                "approximation": True,
                "file": "kodak_2383_v1.json",
                "sha256": "1" * 64,
                "available": True,
                "unavailable_reason": "",
                "license": "CC-BY-SA-4.0",
                "attribution": "Andrea Volpato (spektrafilm)",
            },
            {
                "id": "kodak_2393_v1",
                "name": "Kodak VISION Premier 2393 (derived approximation)",
                "medium": "film",
                "model_type": "transmission",
                "default_view": "xenon",
                "allowed_views": ["xenon"],
                "method": "derived",
                "approximation": True,
                "file": "kodak_2393_v1.json",
                "sha256": "2" * 64,
                "available": True,
                "unavailable_reason": "",
                "license": "CC-BY-SA-4.0",
                "attribution": "Andrea Volpato (spektrafilm)",
            },
            {
                "id": "kodak_endura_premier_v1",
                "name": "Kodak Endura Premier (derived approximation)",
                "medium": "paper",
                "model_type": "reflection",
                "default_view": "d50",
                "allowed_views": ["d50", "d65"],
                "method": "derived",
                "approximation": True,
                "file": "kodak_endura_premier_v1.json",
                "sha256": "3" * 64,
                "available": True,
                "unavailable_reason": "",
                "license": "CC-BY-SA-4.0",
                "attribution": "Andrea Volpato (spektrafilm)",
            },
            {
                "id": "fuji_crystal_archive_typeii_v1",
                "name": "Fujicolor Crystal Archive Type II (derived approximation)",
                "medium": "paper",
                "model_type": "reflection",
                "default_view": "d50",
                "allowed_views": ["d50", "d65"],
                "method": "derived",
                "approximation": True,
                "file": "fuji_crystal_archive_typeii_v1.json",
                "sha256": "4" * 64,
                "available": True,
                "unavailable_reason": "",
                "license": "CC-BY-SA-4.0",
                "attribution": "Andrea Volpato (spektrafilm)",
            },
            {
                "id": "kodak_portra_endura_v1",
                "name": "Kodak Portra Endura (derived approximation)",
                "medium": "paper",
                "model_type": "reflection",
                "default_view": "d50",
                "allowed_views": ["d50", "d65"],
                "method": "derived",
                "approximation": True,
                "file": "kodak_portra_endura_v1.json",
                "sha256": "5" * 64,
                "available": True,
                "unavailable_reason": "",
                "license": "CC-BY-SA-4.0",
                "attribution": "Andrea Volpato (spektrafilm)",
            },
            {
                "id": "kodak_supra_endura_v1",
                "name": "Kodak Supra Endura (derived approximation)",
                "medium": "paper",
                "model_type": "reflection",
                "default_view": "d50",
                "allowed_views": ["d50", "d65"],
                "method": "derived",
                "approximation": True,
                "file": "kodak_supra_endura_v1.json",
                "sha256": "6" * 64,
                "available": True,
                "unavailable_reason": "",
                "license": "CC-BY-SA-4.0",
                "attribution": "Andrea Volpato (spektrafilm)",
            },
            {
                "id": "kodak_ultra_endura_v1",
                "name": "Kodak Ultra Endura (derived approximation)",
                "medium": "paper",
                "model_type": "reflection",
                "default_view": "d50",
                "allowed_views": ["d50", "d65"],
                "method": "derived",
                "approximation": True,
                "file": "kodak_ultra_endura_v1.json",
                "sha256": "7" * 64,
                "available": True,
                "unavailable_reason": "",
                "license": "CC-BY-SA-4.0",
                "attribution": "Andrea Volpato (spektrafilm)",
            },
            {
                "id": "kodak_ektacolor_edge_v1",
                "name": "Kodak Ektacolor Edge (derived approximation)",
                "medium": "paper",
                "model_type": "reflection",
                "default_view": "d50",
                "allowed_views": ["d50", "d65"],
                "method": "derived",
                "approximation": True,
                "file": "kodak_ektacolor_edge_v1.json",
                "sha256": "8" * 64,
                "available": True,
                "unavailable_reason": "",
                "license": "CC-BY-SA-4.0",
                "attribution": "Andrea Volpato (spektrafilm)",
            },
        ]
        self.metadata_unsupported: bool = False
        self.metadata_by_path: dict[str, dict[str, Any]] = {}
        self.embedded_icc: bool = False
        self.resolved_input_trc: str = "raw_linear"
        self.stage_stats_overrides: dict[str, Any] = {}
        self.exported_profiles: dict[str, KeyFile] = {}
        self.exported_by_image: dict[str, KeyFile] = {}
        self.exported_intents: dict[str, str] = {}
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
            reply: dict[str, Any] = {"version": self.version}
            if self.print_projection_protocol is not None:
                reply.update(
                    {
                        "print_projection_protocol": self.print_projection_protocol,
                        "print_projection_targets": [
                            "kodak_2383_v1",
                            "kodak_2393_v1",
                            "kodak_endura_premier_v1",
                            "fuji_crystal_archive_typeii_v1",
                            "kodak_portra_endura_v1",
                            "kodak_supra_endura_v1",
                            "kodak_ultra_endura_v1",
                            "kodak_ektacolor_edge_v1",
                            "agx_neutral_v1",
                            "custom",
                        ],
                        "stage_stats_stages": list(self.stage_stats_stages),
                        "stage_stats_file": self.stage_stats_file,
                        "export_intents": list(self.export_intents),
                    }
                )
            return reply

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
            if self.drop_print_projection_on_apply:
                loaded.pop("Print Projection", None)
            elif self.drop_print_projection_keys_on_apply and "Print Projection" in loaded:
                for dropped_key in self.drop_print_projection_keys_on_apply:
                    loaded["Print Projection"].pop(dropped_key, None)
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

        if verb == "list-print-stocks":
            return self._list_print_stocks()

        if verb == "validate-print-stock":
            return self._validate_print_stock(handle, args)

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

    def _resolved_projection_meta(self, params: KeyFile) -> dict[str, Any]:
        pp = params.get("Print Projection", {})
        enabled = pp.get("Enabled") == "true"
        if not enabled:
            return {
                "effective_drt": "legacy",
                "suppressed_tools": [],
                "actual_view": "",
                "stock_sha256": "",
                "standards_sha256": "",
                "model": "",
                "quality": "",
            }
        target = pp.get("Target", "agx_neutral_v1")
        req_view = pp.get("View", "stock")
        stock_by_id = {s["id"]: s for s in self.print_stocks}
        info = stock_by_id.get(target)
        if req_view == "stock":
            actual_view = info["default_view"] if info else "embedded"
        else:
            actual_view = req_view
        stock_sha = pp.get("StockSHA256", "") if target == "custom" else (info["sha256"] if info else "")
        standards_sha = "" if target == "agx_neutral_v1" else self.standards_sha256
        model = info["model_type"] if info else "custom"
        return {
            "effective_drt": target,
            "suppressed_tools": suppressed_drt_tools(params),
            "actual_view": actual_view,
            "stock_sha256": stock_sha,
            "standards_sha256": standards_sha,
            "model": model,
            "quality": "analytic" if target == "agx_neutral_v1" else "lut",
        }

    def _export(self, handle: _FakeSessionHandle, args: tuple[str, ...]) -> dict[str, Any]:
        if handle.image is None:
            raise BackendCommandError("export", "no image is open")
        out = Path(args[0])
        fmt = out.suffix.lstrip(".").lower()
        overwrite = "--overwrite" in args
        intent = "display"
        bits = None
        if "--format" in args:
            idx = args.index("--format")
            fmt = args[idx + 1].lower()
        if "--intent" in args:
            idx = args.index("--intent")
            intent = args[idx + 1]
        if "--bits" in args:
            idx = args.index("--bits")
            bits = args[idx + 1]
        if intent not in ("display", "scene_linear"):
            raise BackendCommandError("export", f"unsupported_intent: {intent}")
        out_prof = handle.params.get("Color Management", {}).get("OutputProfile", "RTv2_sRGB")
        if intent == "scene_linear":
            if fmt not in ("tif", "tiff") or bits != "32":
                raise BackendCommandError("export", "unsupported_intent: scene_linear requires 32-bit float TIFF")
            if out_prof != "(none)":
                raise BackendCommandError(
                    "export",
                    f"unsupported_intent: scene_linear requires OutputProfile='(none)' (got {out_prof!r})",
                )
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
            self.exported_intents[str(out)] = intent
        proj_meta = self._resolved_projection_meta(handle.params)
        pp_enabled = handle.params.get("Print Projection", {}).get("Enabled") == "true"
        working_profile = handle.params.get("Color Management", {}).get("WorkingProfile", "Rec2020")
        requested_drt = (
            handle.params.get("Print Projection", {}).get("Target", "agx_neutral_v1")
            if pp_enabled
            else "legacy"
        )
        if intent == "scene_linear":
            effective_drt = "none"
            suppressed: list[str] = []
            actual_view = ""
            stock_sha = ""
            standards_sha = ""
            model_type = ""
            quality = ""
            gamut_compressor_active = False
            gamut_compressed = False
            gamut_affected_frac = 0.0
            gamut_path = "scene_linear"
        else:
            effective_drt = proj_meta["effective_drt"]
            suppressed = proj_meta["suppressed_tools"]
            actual_view = proj_meta["actual_view"]
            stock_sha = proj_meta["stock_sha256"]
            standards_sha = proj_meta["standards_sha256"]
            model_type = proj_meta["model"]
            quality = proj_meta["quality"]
            gamut_compressor_active = pp_enabled and out_prof != "(none)"
            if self.gamut_affected_frac_override is not None:
                gamut_affected_frac = float(self.gamut_affected_frac_override)
            else:
                gamut_affected_frac = 0.25 if gamut_compressor_active else 0.0
            gamut_compressed = gamut_compressor_active and gamut_affected_frac > 0.0
            gamut_path = (
                "dest_gamut_compressed"
                if gamut_compressor_active
                else ("untagged" if out_prof == "(none)" else "legacy")
            )
        reply: dict[str, Any] = {
            "file": str(out),
            "width": 64,
            "height": 48,
            "format": fmt,
            "intent": intent,
            "render_intent": intent,
            "requested_drt": requested_drt,
            "effective_drt": effective_drt,
            "suppressed_tools": suppressed,
            "actual_view": actual_view,
            "stock_sha256": stock_sha,
            "standards_sha256": standards_sha,
            "model_type": model_type,
            "quality": quality,
            "working_profile": working_profile,
            "output_profile": out_prof,
            "gamut_compressor_active": gamut_compressor_active,
            "gamut_compressed": gamut_compressed,
            "gamut_affected_frac": gamut_affected_frac,
            "gamut_path": gamut_path,
        }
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
        if "--file" in args:
            if not self.stage_stats_file:
                raise BackendCommandError("stage-stats", "unknown option: --file")
            at, on = args.index("--file"), args.index("--profile")
            handle = _FakeSessionHandle(self)
            handle.image = Path(args[at + 1])
            handle.params = keyfile.loads(Path(args[on + 1]).read_text(encoding="utf-8"))
        if handle.image is None:
            raise BackendCommandError("stage-stats", "no image is open")
        stage = "converted"
        bins = 256
        maxsize = 0
        region_vals = [0.0, 0.0, 1.0, 1.0]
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
                region_vals = [float(p) for p in args[i + 1].split(",")]
                i += 2
            elif opt == "--preview" and i + 1 < len(args):
                preview_out = Path(args[i + 1])
                i += 2
            else:
                i += 1
        lo, hi = -6553.5, 131070.0
        middle = bins // 2
        fw, fh = self._frame_for(handle.params)
        width = maxsize or fw
        height = max(1, round(width * fh / fw))
        if stage in ("projection_input", "projected"):
            pp = handle.params.get("Print Projection", {})
            if pp.get("Enabled") != "true":
                raise BackendCommandError(
                    "stage-stats", f"stage_unavailable: {stage} requires Print Projection enabled"
                )
            if preview_out is not None:
                raise BackendCommandError("stage-stats", f"--preview is not supported for stage {stage}")
            target = pp.get("Target", "agx_neutral_v1")
            channels = []
            for index in range(3):
                hist = [0] * bins
                hist[min(middle + index, bins - 1)] = 100
                val = lo + (middle + index + 0.5) / bins * (hi - lo)
                channels.append({
                    "min": val, "max": val, "mean": val, "p01": val, "p50": val, "p99": val,
                    "negative_frac": 0.0, "above_one_frac": 0.0,
                    "underflow_count": 0, "overflow_count": 0, "nonfinite": 0,
                    "hist": hist,
                })
            proj_meta = self._resolved_projection_meta(handle.params)
            reg_w = max(1, round((region_vals[2] - region_vals[0]) * fw))
            reg_h = max(1, round((region_vals[3] - region_vals[1]) * fh))
            pixel_count = reg_w * reg_h
            metrics: dict[str, Any] = {
                **proj_meta,
                "pixel_count": pixel_count,
            }
            if target == "agx_neutral_v1":
                metrics.update(
                    {
                        "agx_low_rail_hits": [0, 0, 0],
                        "agx_high_rail_hits": [0, 0, 0],
                        "agx_rail_hit_frac": {"low": [0.0, 0.0, 0.0], "high": [0.0, 0.0, 0.0]},
                    }
                )
            else:
                metrics.update(
                    {
                        "negative_virtual_count": 0,
                        "negative_virtual_frac": 0.0,
                        "hd_low_hits": [0, 0, 0],
                        "hd_high_hits": [0, 0, 0],
                        "hd_low_hit_frac": [0.0, 0.0, 0.0],
                        "hd_high_hit_frac": [0.0, 0.0, 0.0],
                    }
                )
            reply: dict[str, Any] = {
                "stage": stage,
                "unit": "linear_65535",
                "domain": "scene_edited" if stage == "projection_input" else "display_linear",
                "working_profile": handle.params.get("Color Management", {}).get("WorkingProfile", "Rec2020"),
                "width": width,
                "height": height,
                "source_width": fw,
                "source_height": fh,
                "region": region_vals,
                "sampled": bool(maxsize and maxsize < max(fw, fh)),
                "range": [lo, hi],
                "bins": bins,
                "any_above_one_frac": 0.0,
                "all_above_one_frac": 0.0,
                "channels": channels,
                "projection_metrics": metrics,
            }
        else:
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
            if preview_out is not None and not self.skip_output:
                colour = self._profile_colour(handle.params)
                Image.new("RGB", (width, height), colour).save(preview_out, "JPEG", quality=92)
            reply = {
                "stage": stage,
                "unit": "linear_65535",
                "film": "disabled",
                "width": width,
                "height": height,
                "source_width": fw,
                "source_height": fh,
                "w": None,
                "range": [lo, hi],
                "bins": bins,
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

    def _list_print_stocks(self) -> dict[str, Any]:
        if self.print_stocks_unsupported:
            raise BackendUnsupported("unknown command: list-print-stocks")
        return {"stocks": [dict(s) for s in self.print_stocks]}

    def _validate_print_stock(self, handle: _FakeSessionHandle, args: tuple[str, ...]) -> dict[str, Any]:
        if self.print_stocks_unsupported:
            raise BackendUnsupported("unknown command: validate-print-stock")
        usage = "usage: validate-print-stock PATH [--image IMG] [--attach FILE]..."
        if not args:
            raise BackendCommandError("validate-print-stock", usage)
        stock_arg: str | None = None
        image_override: str | None = None
        attached_args: list[str] = []
        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "--image":
                if i + 1 >= len(args):
                    raise BackendCommandError("validate-print-stock", "--image requires a path")
                image_override = args[i + 1]
                i += 2
            elif tok == "--attach":
                if i + 1 >= len(args):
                    raise BackendCommandError("validate-print-stock", "--attach requires a path")
                attached_args.append(args[i + 1])
                i += 2
            elif stock_arg is None:
                stock_arg = tok
                i += 1
            else:
                raise BackendCommandError("validate-print-stock", f"unexpected argument: {tok}")
        if stock_arg is None:
            raise BackendCommandError("validate-print-stock", usage)
        stock_file = Path(stock_arg)
        if not stock_file.is_file():
            raise BackendCommandError("validate-print-stock", f"stock_missing: {stock_file}")

        # Enforce C++-aligned access policy: built-in print_stocks, active --image dir
        # (or handle.image dir), ART_PRINT_STOCK_ROOTS, and exact --attach / ART_PRINT_STOCK_ATTACHED files.
        canon_stock = os.path.normcase(os.path.realpath(str(stock_file)))
        exact_files: set[str] = set()
        for entry in attached_args + [
            e.strip() for e in os.environ.get("ART_PRINT_STOCK_ATTACHED", "").split(os.pathsep) if e.strip()
        ]:
            try:
                exact_files.add(os.path.normcase(os.path.realpath(entry)))
            except OSError:
                continue
        if canon_stock not in exact_files:
            root_cands: list[str] = [
                e.strip() for e in os.environ.get("ART_PRINT_STOCK_ROOTS", "").split(os.pathsep) if e.strip()
            ]
            if os.environ.get("ART_PRINT_STOCKS_DIR", "").strip():
                root_cands.append(os.environ["ART_PRINT_STOCKS_DIR"].strip())
            if os.environ.get("ART_DATA_DIR", "").strip():
                root_cands.append(os.path.join(os.environ["ART_DATA_DIR"].strip(), "print_stocks"))
            ctx_img = (
                image_override
                if image_override is not None
                else (str(handle.image) if handle.image is not None else None)
            )
            if ctx_img:
                root_cands.append(str(Path(ctx_img).parent))
            allowed = False
            for cand in root_cands:
                try:
                    canon_root = os.path.normcase(os.path.realpath(cand))
                    if os.path.commonpath([canon_stock, canon_root]) == canon_root:
                        allowed = True
                        break
                except (OSError, ValueError):
                    continue
            if not allowed:
                raise BackendCommandError("validate-print-stock", f"stock_access_denied: {stock_file}")

        raw_bytes = stock_file.read_bytes()
        digest = hashlib.sha256(raw_bytes).hexdigest()
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise BackendCommandError("validate-print-stock", f"stock_invalid: {e}") from e
        if not isinstance(data, dict) or data.get("schema") != "art.print-stock" or data.get("version") != 1:
            raise BackendCommandError("validate-print-stock", "stock_invalid: expected schema art.print-stock v1")
        for req in ("id", "name", "medium", "provenance", "coupling", "curves", "model", "viewing"):
            if req not in data:
                raise BackendCommandError("validate-print-stock", f"stock_invalid: missing field {req}")
        return {
            "valid": True,
            "id": data["id"],
            "name": data["name"],
            "medium": data["medium"],
            "sha256": digest,
            "model": data["model"].get("type", ""),
            "method": data["provenance"].get("method", ""),
            "default_view": data["viewing"].get("default", ""),
            "views": list(data["viewing"].get("allowed", [])),
            "provenance": data["provenance"],
        }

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
