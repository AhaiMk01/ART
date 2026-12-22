r"""Read-only capture evidence for a film scan or a roll, by stage.

Per frame: TIFF code endpoints (file), how ART reads the input transfer,
source squares and the density span of a known uniform reference, and on
request the converted and display statistics. Nothing is written but the
optional JSON report: an image open in art-axi is measured with a snapshot of
its working profile, any other with its sidecar or ART's default.

It runs on art-mcp's own modules, so use that project's environment, from
`tools/art-mcp`:

    uv run --no-sync python skills/film-negative/scripts/preflight.py roll/ --file-region 240,180,5000,3300
    uv run --no-sync python skills/film-negative/scripts/preflight.py flat.tif \
        --uniform-spot 3000,2000 --uniform-spot 400,400
    uv run --no-sync python skills/film-negative/scripts/preflight.py --all --converted --size 0 \
        --report-json preflight.json

Output is TOON on stdout, as art-axi prints. Exit 0, 1 (a frame failed) or 2
(bad usage). See ../preflight.md for what each stage can and cannot show.
"""

import argparse
import math
import os
import struct
import sys
import tempfile
from array import array
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

from PIL import Image, TiffImagePlugin
from pydantic_core import to_json

from art_mcp import keyfile
from art_mcp.axi import core
from art_mcp.axi.args import SIDECAR_SUFFIXES, comma_floats, spot
from art_mcp.axi.core import EXIT_FAILED, EXIT_OK, Context, Failure, UsageError, cli_errors, error_output
from art_mcp.axi.measuring import scratch_session
from art_mcp.axi.output import as_number, progress, shown
from art_mcp.axi.state import default_home
from art_mcp.render import export_ops, metadata_ops, sampling_ops
from art_mcp.render.errors import RenderError, render_error
from art_mcp.render.preview_ops import MAX_PREVIEW_SIZE, PREVIEW_SIZE, Region
from art_mcp.render.session import RenderSession
from art_mcp.sampling import DEFAULT_SIZE, ImageStats, Spot, StageStats, check_spots

PROG = "preflight.py"
emit = core.emit


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        usage = " ".join(self.format_usage().split()).removeprefix("usage: ")
        raise UsageError(message, [usage, f"{PROG} --help  (flags)"])


def file_region(text: str) -> list[int]:
    message = "--file-region takes X,Y,W,H in stored TIFF pixels, with X,Y >= 0 and W,H > 0"
    try:
        values = [int(v) for v in text.split(",")]
    except ValueError:
        raise argparse.ArgumentTypeError(message) from None
    if len(values) != 4 or min(values[:2]) < 0 or min(values[2:]) < 1:
        raise argparse.ArgumentTypeError(message)
    return values


def parser() -> Parser:
    p = Parser(prog=PROG, description=__doc__.split("\n\n")[0], allow_abbrev=False)
    p.add_argument(
        "paths", nargs="*", metavar="PATH",
        help="images to check; a folder stands for the images in it; sidecar files (.arp, .bak) are skipped",
    )  # fmt: skip
    p.add_argument("--all", action="store_true", help="every image open in art-axi")
    for flag, purpose in (
        ("--spot", "inspect a source square"),
        ("--uniform-spot", "inspect a source square on the same known uniform reference or film base"),
    ):
        p.add_argument(
            flag, action="append", type=spot, default=[], metavar="X,Y[,SIZE]",
            help=f"{purpose}, in frame pixels (repeatable; square side defaults to {DEFAULT_SIZE})",
        )  # fmt: skip
    p.add_argument("--space", choices=("input", "working"), default="input", help="source space (default %(default)s)")
    p.add_argument(
        "--density-tolerance",
        type=float,
        metavar="D",
        help="warn when the uniform reference spans more than D; without it the span is only reported",
    )
    p.add_argument("--file-region", type=file_region, metavar="X,Y,W,H", help="measure this TIFF ROI in stored pixels")
    p.add_argument("--converted", action="store_true", help="check converted channel statistics and inversion floor")
    p.add_argument("--display", action="store_true", help="also measure 8-bit render endpoints")
    p.add_argument("--report-json", type=Path, metavar="PATH", help="also write the full result to a new JSON file")
    p.add_argument(
        "--region", type=comma_floats(4, "--region"), metavar="X,Y,W,H", help="converted/display crop fractions"
    )
    p.add_argument(
        "--size",
        type=int,
        default=PREVIEW_SIZE,
        help="converted/display long edge (default %(default)s; 0 = converted full-res)",
    )
    p.add_argument("--art-dir", metavar="FOLDER", help="ART's folder (default ART_DIR, PATH, newest install)")
    p.add_argument("--socket", metavar="PATH", help="ART-cli --server socket (default ART_SERVER_SOCKET)")
    p.add_argument("--timeout", type=float, metavar="SECONDS", help="per ART call")
    return p


def write_report(path: Path, report: dict[str, Any]) -> None:
    """Publish a complete report without replacing anything at the destination."""
    try:
        if path.resolve() in {Path(frame["path"]) for frame in report["frames"]}:
            raise Failure(
                "The JSON report path is also a preflight input.", "Choose a new --report-json path.", "exists"
            )
        data = to_json(cli_errors(report), indent=2, inf_nan_mode="null") + b"\n"
        with tempfile.TemporaryDirectory(prefix=".art-preflight-", dir=path.parent) as folder:
            staged = Path(folder) / "report.json"
            staged.write_bytes(data)
            if os.name == "nt":
                staged.rename(path)  # Windows rename refuses an existing destination.
            else:
                path.hardlink_to(staged)  # POSIX rename would replace it.
    except FileExistsError as e:
        raise Failure(f"JSON report path already exists: {path}", "Choose a new --report-json path.", "exists") from e
    except (OSError, RuntimeError, ValueError) as e:
        raise Failure(f"Could not write JSON report to {path}: {e}", code="report_write_failed") from e


def unavailable(stage: str, reason: str, status: str = "unknown") -> dict[str, Any]:
    return {"stage": stage, "status": status, "reason": reason}


def observe(stage: str, measure: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return measure()
    except RenderError as e:
        status = "unknown" if e.code in ("unsupported", "metadata_unavailable") else "error"
        return unavailable(stage, e.message, status) | {"code": e.code}
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        return unavailable(stage, str(e), "error") | {"code": "read_failed"}


def warn(evidence: dict[str, Any], code: str, message: str, action: str, channels: list[str] | None = None) -> None:
    warning: dict[str, Any] = {"code": code, "message": message, "action": action}
    if channels:
        warning["channels"] = channels
    evidence.setdefault("warnings", []).append(warning)


TIFF_SUFFIXES = (".tif", ".tiff")
LOSSLESS_COMPRESSION = {1, 5, 8, 32773, 32946}  # none, LZW, Deflate, PackBits, old Deflate


def first_tiff_directory(path: Path) -> TiffImagePlugin.ImageFileDirectory_v2:
    """Read tags even when Pillow lacks a pixel mode for the samples (e.g. float RGB)."""
    with path.open("rb") as source:
        header = source.read(16)
        length = 16 if header[:4] == b"II\x2b\x00" else 8
        if header[:4] == b"MM\x00\x2b":
            raise render_error("unsupported", "Big-endian BigTIFF file-code measurement is unavailable.")
        try:
            tags = TiffImagePlugin.ImageFileDirectory_v2(header[:length])
        except (SyntaxError, struct.error) as e:
            raise render_error("render_failed", f"Invalid TIFF header: {e}") from e
        source.seek(tags.next)
        tags.load(source)
    return tags


def tiff_endpoints(path: Path, region: list[int] | None) -> dict[str, Any]:
    """Read endpoint occupancy at native bit depth, without colour management."""
    tags = first_tiff_directory(path)
    bits = tags.get(TiffImagePlugin.BITSPERSAMPLE, (1,))
    formats = tags.get(TiffImagePlugin.SAMPLEFORMAT, (1,))
    channels = {1: ("gray",), 2: ("r", "g", "b")}.get(tags.get(TiffImagePlugin.PHOTOMETRIC_INTERPRETATION))
    width, height = tags.get(TiffImagePlugin.IMAGEWIDTH, 0), tags.get(TiffImagePlugin.IMAGELENGTH, 0)
    if width <= 0 or height <= 0:
        raise render_error("render_failed", "Missing or invalid dimensions in TIFF directory")
    x, y, w, h = region or [0, 0, width, height]
    evidence: dict[str, Any] = {
        "stage": "file",
        "region": {"coordinates": "stored_tiff_pixels", "xywh": [x, y, w, h]},
        "bits_per_sample": list(bits),
    }
    if x + w > width or y + h > height:
        raise render_error("out_of_range", f"--file-region falls outside stored TIFF size {width}x{height}")
    if 3 in formats:
        return evidence | {"status": "unknown", "reason": "Floating-point TIFF has no fixed code endpoints."}
    if (
        not channels
        or tags.get(TiffImagePlugin.SAMPLESPERPIXEL, 1) != len(channels)
        or set(formats) != {1}
        or set(bits) not in ({8}, {16})
        or tags.get(TiffImagePlugin.COMPRESSION, 1) not in LOSSLESS_COMPRESSION
        or tags.get(50706) is not None  # DNGVersion
        or tags.next
    ):
        return evidence | {
            "status": "unknown",
            "reason": "Endpoint counts require a single-page lossless unsigned 8/16-bit grayscale or RGB TIFF.",
        }
    if region and tags.get(274, 1) != 1:
        return evidence | {"status": "unknown", "reason": "A file ROI requires TIFF orientation 1."}
    depth = bits[0]
    if depth == 16 and len(channels) == 3:
        counts = rgb16_counts(path, (x, y, w, h))
        if counts is None:
            return evidence | {
                "status": "unknown",
                "reason": "Native 16-bit RGB TIFF counts require the tifffile package (art-mcp's dev group).",
            }
        method = "tifffile_native_codes"
    else:
        method = "pillow_native_codes"
        counts = pillow_counts(path, depth, (x, y, x + w, y + h) if region else None)
        if counts is None:
            return evidence | {"status": "unknown", "reason": "Decoder cannot preserve this TIFF's native codes."}
    count = w * h
    return evidence | {
        "status": "measured",
        "method": method,
        "unit": "file_code",
        "sample_count": count,
        "low_code": 0,
        "high_code": (1 << depth) - 1,
        "channels": [
            {"ch": ch, "low_count": lo, "high_count": hi, "low_frac": lo / count, "high_frac": hi / count}
            for ch, (lo, hi) in zip(channels, counts, strict=True)
        ],
    }


def pillow_counts(
    path: Path,
    depth: int,
    box: tuple[int, int, int, int] | None,
) -> list[tuple[int, int]] | None:
    with Image.open(path, formats=["TIFF"]) as image:
        pixels = image.crop(box) if box is not None else image
        if depth == 8 and pixels.mode in ("L", "RGB"):
            hist = pixels.histogram()
            return [(hist[i], hist[i + 255]) for i in range(0, len(hist), 256)]
        if depth == 16 and pixels.mode in ("I;16", "I;16L", "I;16B", "I;16N"):
            # The two endpoints have the same byte representation in either endian order.
            codes = array("H", pixels.tobytes())
            return [(codes.count(0), codes.count(65535))]
    return None


def rgb16_counts(path: Path, region: tuple[int, int, int, int]) -> list[tuple[int, int]] | None:
    # Pillow's RGB mode truncates 16-bit channels to 8 bits.
    try:
        import tifffile
    except ImportError:
        return None
    with tifffile.TiffFile(path) as tif:
        page = tif.pages[0]
        pixels = page.asarray()
        if page.axes == "SYX":
            pixels = pixels.transpose(1, 2, 0)
        if (
            pixels.dtype.kind != "u"
            or pixels.dtype.itemsize != 2
            or pixels.shape != (page.imagelength, page.imagewidth, 3)
        ):
            raise render_error("render_failed", "TIFF decoder did not return native 16-bit RGB")
        x, y, w, h = region
        pixels = pixels[y : y + h, x : x + w]
        return [(int((channel == 0).sum()), int((channel == 65535).sum())) for channel in pixels.transpose(2, 0, 1)]


def file_evidence(image: Path, region: list[int] | None) -> dict[str, Any]:
    if not image.is_file():
        raise render_error("not_found", f"{image} is not a file")
    if image.suffix.lower() not in TIFF_SUFFIXES:
        return unavailable("file", "Native file-code endpoint counts are available only for supported TIFFs.")
    try:
        evidence = tiff_endpoints(image, region)
    except (OverflowError, TypeError, struct.error) as e:
        raise render_error("render_failed", f"Invalid TIFF data: {e}") from e
    for end in ("low", "high"):
        channels = [c["ch"] for c in evidence.get("channels", []) if c[f"{end}_count"]]
        if channels:
            warn(
                evidence, f"file_{end}_endpoint", f"Pixels reach the TIFF's {end} code endpoint.",
                "Review their location and scan settings. Exclude fixtures or sprocket holes with --file-region "
                "if appropriate. File endpoints alone cannot establish sensor clipping.", channels,
            )  # fmt: skip
    return evidence


def profile_session(session: RenderSession, image: Path) -> tuple[RenderSession, str]:
    try:
        return scratch_session(session, [str(image)]), "working"
    except RenderError as e:
        if e.code != "not_open":
            raise
    scratch = scratch_session(session, [])
    return scratch, scratch.open(image)


def input_evidence(session: RenderSession, image: Path) -> dict[str, Any]:
    with session.image(image) as wp:
        profile = wp.changes.profile
        metadata = metadata_ops.read_backend_metadata(session, image, profile_text=keyfile.dumps(profile))
    colour = profile.get("Color Management", {})
    film = profile.get("Film Negative", {})
    enabled = film.get("Enabled")
    trc = metadata.resolved_input_trc
    gamma = as_number(film.get("InputGamma"))
    evidence = {
        "stage": "source",
        "status": "measured" if trc else "unknown",
        "method": "ART get-info with selected profile",
        "region": "image",
        "resolved_input_trc": trc or "unknown",
        "embedded_icc": metadata.embedded_icc if metadata.embedded_icc is not None else "unknown",
        "input_profile": colour.get("InputProfile", "unknown"),
        "working_profile": colour.get("WorkingProfile", "unknown"),
        "film_enabled": {"true": True, "false": False}.get(enabled, "unknown"),
        "film_colour_space": as_number(film.get("ColorSpace", "unknown")),
        "film_input_gamma": gamma if gamma is not None else "unknown",
        "capture": {"iso": metadata.iso, "shutter_seconds": metadata.shutter_seconds, "aperture": metadata.aperture},
    }
    if trc == "srgb_fallback":
        warn(
            evidence,
            "srgb_fallback",
            "ART is assuming an sRGB transfer.",
            "Check scanner/export encoding and select the matching input profile before fitting.",
        )
    elif trc == "unsupported_icc_trc":
        warn(
            evidence,
            "unsupported_icc_trc",
            "ART could not extract the input ICC transfer curve.",
            "Verify a supported input profile before using input-space samples for fitting.",
        )
    elif trc == "ocio_profile":
        warn(
            evidence,
            "ocio_input_trc",
            "Input-space spot sampling cannot extract a separable transfer from OCIO.",
            "Verify the source encoding and use a supported transfer for input-space fitting.",
        )
    elif trc == "none":
        warn(
            evidence,
            "input_trc_none",
            "ART applies no input transfer curve. The file encoding is unverified.",
            "Confirm the scanner/export transfer and check the film InputGamma setting.",
        )
    elif trc is None:
        warn(
            evidence,
            "input_trc_unknown",
            "ART did not report the resolved input transfer.",
            "Check the source encoding and input profile before interpreting source samples.",
        )
    if enabled == "true" and isinstance(gamma, (int, float)) and gamma != 1 and trc not in (None, "none"):
        warn(
            evidence,
            "film_input_gamma_conflict",
            "ART requires unit film InputGamma for RAW or profiled inputs.",
            "Set InputGamma to 1 for this input before reviewing the conversion.",
        )
    return evidence


def source_evidence(session: RenderSession, path: str, a: argparse.Namespace) -> dict[str, Any]:
    spots = [Spot(**spec) for spec in a.spot + a.uniform_spot]
    with session.image(path) as wp:
        frame = session.whole_frame(wp)
    for s in spots:
        side = s.size or DEFAULT_SIZE
        x, y = s.x - side // 2, s.y - side // 2
        if x < 0 or y < 0 or x + side > frame.w or y + side > frame.h:
            raise render_error("out_of_range", f"spot ({s.x}, {s.y}, {side}) does not fit frame {frame.w}x{frame.h}")
    result = sampling_ops.sample_spots(session, path, spots, DEFAULT_SIZE, a.space, "source")
    samples = []
    for index, item in enumerate(result.spots):
        row = {"x": item.x, "y": item.y, "size": item.size, "uniform_reference": index >= len(a.spot)}
        for name in ("avg", "max", "sd"):
            values = getattr(item, name)
            row.update({f"{name}_{ch}": None if values is None else values[i] for i, ch in enumerate("rgb")})
        samples.append(row)
    evidence = {
        "stage": "source",
        "status": "measured",
        "method": "ART sample-spots (square pixel mean, maximum and spatial standard deviation)",
        "region": {"coordinates": "ART uncropped frame pixels", "width": result.width, "height": result.height},
        "space": result.space,
        "unit": result.unit,
        "spots": samples,
    }
    uniform = result.spots[len(a.spot) :]
    if len({(s.x, s.y) for s in uniform}) < 2:
        evidence["uniformity"] = {
            "status": "unknown",
            "reason": "Select at least two distinct squares on the same known uniform target.",
        }
        return evidence
    channels = []
    for i, ch in enumerate("rgb"):
        means = [s.avg[i] for s in uniform]
        # ART clamps the reported source mean below one code, so the ratio is unknown there.
        usable = all(math.isfinite(v) and v > 1 for v in means)
        span = math.log10(max(means)) - math.log10(min(means)) if usable else None
        channels.append({"ch": ch, "density_span": span, "status": "measured" if span is not None else "unknown"})
    evidence["uniformity"] = {
        "method": "log10(max spot mean / min spot mean) on user-identified uniform reference squares",
        "unit": "D",
        "channels": channels,
    }
    if a.density_tolerance is None:
        return evidence
    evidence["uniformity"]["tolerance"] = a.density_tolerance
    affected = [c["ch"] for c in channels if c["density_span"] is not None and c["density_span"] > a.density_tolerance]
    if affected:
        warn(
            evidence,
            "uniform_reference_span",
            "Source density varies across the selected uniform reference.",
            "Verify the reference and source transfer. Compare a matched bare-light frame for uneven illumination.",
            affected,
        )
    return evidence


def stage_evidence(session: RenderSession, path: str, stage: str, size: int, region: Region | None) -> dict[str, Any]:
    stats = sampling_ops.image_stats(session, path=path, max_size=size, region=region, stage=stage)
    evidence: dict[str, Any] = {
        "stage": stage,
        "status": "measured",
        "region": region.model_dump() if region else "whole working crop",
        "region_coordinates": "fractions of working crop",
        "max_size": size,
        "width": stats.width,
        "height": stats.height,
    }
    if isinstance(stats, ImageStats):
        channels = []
        for ch in "rgb":
            channel = getattr(stats, ch)
            channels.append({"ch": ch, "code_0_frac": channel.clipped_low, "code_255_frac": channel.clipped_high})
        evidence.update(method="8-bit rendered PNG", unit="display_code", channels=channels)
        if stats.region:
            evidence["measured_region"] = stats.region.model_dump()
        return evidence

    assert isinstance(stats, StageStats)
    channels = []
    film_on = stats.film not in (None, "disabled")
    keys = ("min", "max", "mean", "p01", "p50", "p99", "negative_frac", "above_one_frac", "nonfinite", "floor_hit_frac")
    for ch, data in zip("rgb", stats.channels, strict=True):
        values = {k: getattr(data, k) if k in data.model_fields_set else None for k in keys}
        if not film_on:
            values["floor_hit_frac"] = None
        channels.append({"ch": ch, **values})
    evidence.update(
        method="ART stage-stats (linear box averaging if resized; floor hits counted before resizing)",
        unit=stats.unit, film=stats.film or "unknown", channels=channels,
        source_width=stats.source_width, source_height=stats.source_height,
        any_above_one_frac=stats.any_above_one_frac, all_above_one_frac=stats.all_above_one_frac,
        floor_status=("not_applicable" if stats.film == "disabled" else
                      "measured" if all(c["floor_hit_frac"] is not None for c in channels) else "unknown"),
        nonfinite_status="measured" if all(c["nonfinite"] is not None for c in channels) else "unknown",
    )  # fmt: skip
    for code, message in (
        ("floor_hit_frac", "Transmission samples hit the pre-log floor."),
        ("nonfinite", "Converted samples contain NaN or infinity."),
    ):
        affected = [c["ch"] for c in channels if (c[code] or 0) > 0]
        if affected:
            warn(
                evidence,
                f"converted_{code}",
                message,
                "Review the input data, film base, flare and transmission floor settings before trusting dark tones.",
                affected,
            )
    return evidence


def frame_evidence(session: RenderSession, path: str, a: argparse.Namespace, region: Region | None) -> dict[str, Any]:
    image = Path(path).resolve()
    requested = {"source": bool(a.spot or a.uniform_spot), "converted": a.converted, "display": a.display}
    stages = {
        "raw": unavailable("raw", "ART does not expose sensor pixels with reliable black and white levels."),
        "file": observe("file", lambda: file_evidence(image, a.file_region)),
        "source": unavailable("source", "No squares selected. Use --spot or --uniform-spot.", "not_requested"),
        "converted": unavailable("converted", "Use --converted to review the fitted profile.", "not_requested"),
        "display": unavailable("display", "Use --display to review 8-bit render endpoints.", "not_requested"),
    }
    report = {
        "path": shown(image),
        "stages": stages,
        "snr": "unknown",
        "snr_reason": "SNR needs repeated exposures, a dark reference or a validated noise model.",
    }

    def check_profile() -> dict[str, Any]:
        scratch, origin = profile_session(session, image)
        report["profile_from"] = origin
        stages["input_trc"] = observe("source", lambda: input_evidence(scratch, image))
        if requested["source"]:
            stages["source"] = observe("source", lambda: source_evidence(scratch, str(image), a))
        for stage in ("converted", "display"):
            if requested[stage]:
                stages[stage] = observe(
                    stage, lambda stage=stage: stage_evidence(scratch, str(image), stage, a.size, region)
                )
        return {"status": "loaded"}

    profile = observe("profile", check_profile)
    if profile["status"] != "loaded":
        report["profile_error"] = profile
        stages["input_trc"] = unavailable("source", "No readable processing profile.")
        for stage, wanted in requested.items():
            if wanted:
                stages[stage] = unavailable(stage, "No readable processing profile.")
    failed = "profile_error" in report or any(s["status"] == "error" for s in stages.values())
    report["status"] = "error" if failed else "ok"
    return report


def run_preflight(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    def bad_spot(_code: str, message: str) -> UsageError:
        return UsageError(message)

    spots = a.spot + a.uniform_spot
    if spots:
        check_spots(
            [(s["x"], s["y"]) for s in spots],
            DEFAULT_SIZE,
            a.space,
            None,
            bad_spot,
            sizes=[s.get("size") for s in spots],
        )
    if a.density_tolerance is not None and (not math.isfinite(a.density_tolerance) or a.density_tolerance < 0):
        raise UsageError("--density-tolerance must be finite and non-negative")
    region = Region(**dict(zip("xywh", a.region, strict=True))) if a.region is not None else None
    if region is not None and (not region.inside_image() or not (a.converted or a.display)):
        raise UsageError("--region must lie inside the working crop and requires --converted or --display")
    lo, hi = (1, MAX_PREVIEW_SIZE) if a.display else (0, sampling_ops.STAGE_MAX_SIZE)
    if not lo <= a.size <= hi:
        raise UsageError(f"--size must be {lo} to {hi} with these options")

    paths: list[tuple[str, dict[str, Any] | None]] = []
    for path in a.paths:
        if Path(path).is_dir():
            try:
                paths.extend((item.path, None) for item in export_ops.folder_items(path, None, None))
            except (RenderError, OSError) as e:
                paths.append((path, {"path": shown(path), "status": "error", "error": str(e)}))
        else:
            paths.append((path, None))

    report_progress = progress("preflight") if len(paths) > 1 else None
    frames = []
    for path, error in paths:
        frames.append(error if error is not None else frame_evidence(ctx.session(), path, a, region))
        if report_progress:
            report_progress(len(frames), len(paths))
    return {
        "frames": frames,
        "failed": sum(frame["status"] == "error" for frame in frames),
        "frames_with_warnings": sum(any("warnings" in s for s in f.get("stages", {}).values()) for f in frames),
    }


def select_paths(ctx: Context, a: argparse.Namespace) -> str | None:
    """Settle ``a.paths``; returns a note on skipped sidecar files, if any."""
    if a.all:
        if a.paths:
            raise UsageError("give PATHs or --all, not both")
        a.paths = [str(wp.image) for wp in ctx.store().all()]
        if not a.paths:
            raise Failure("no images are open in art-axi", "art-axi open <path>...", "not_open")
        return None
    kept = [path for path in a.paths if not path.lower().endswith(SIDECAR_SUFFIXES)]
    skipped = len(a.paths) - len(kept)
    if not kept:
        raise UsageError("only sidecar files given" if a.paths else "no images given", f"{PROG} <image>... | <folder>")
    a.paths = kept
    return f"{skipped} sidecar file(s) among the paths (.arp or .bak)" if skipped else None


def main(argv: list[str] | None = None, session_factory: Callable[[Context], Any] | None = None) -> int:
    try:
        a = parser().parse_args(argv)
        ctx = Context(default_home(), a.art_dir, a.timeout, session_factory, socket=a.socket)
        try:
            skipped = select_paths(ctx, a)
            out = run_preflight(ctx, a)
            if skipped:
                out["skipped"] = skipped
            if a.report_json is not None:
                write_report(a.report_json, out)
            emit(out)
            return EXIT_FAILED if out["failed"] else EXIT_OK
        finally:
            ctx.close()
    except Failure as e:
        emit(error_output(e))
        return e.exit_code


if __name__ == "__main__":
    sys.exit(main())
