# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy>=1.24", "tifffile>=2023.7.10", "imagecodecs>=2023.7.10"]
# ///
"""Apply a matched spatial flat to linear TIFF before film base sampling and inversion."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import struct
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import tifffile

SCHEMA = "art.flat-field.v1"
# The optical path sets the spatial response. Exposure time and ISO scale a whole frame, and the flat is
# divided by its own median, so they only have to agree between a dark and the frames it is subtracted from.
OPTICAL_TAGS = ("Make", "Model", "LensModel", "FNumber", "FocalLength")
EXPOSURE_TAGS = ("ExposureTime", "ISOSpeedRatings")
CAPTURE_TAGS = OPTICAL_TAGS + EXPOSURE_TAGS
TRC_TAGS = (b"rTRC", b"gTRC", b"bTRC", b"kTRC")
Rect = tuple[int, int, int, int]


class FlatFieldError(ValueError):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details


@dataclass
class Tiff:
    pixels: np.ndarray
    info: dict
    clip_level: float | None


def icc_transfer_is_linear(profile: bytes) -> bool:
    """Whether an ICC profile's tone curves are all the identity. A profile without curves is not linear."""
    try:
        (count,) = struct.unpack_from(">I", profile, 128)
        entries = [struct.unpack_from(">4sII", profile, 132 + 12 * i) for i in range(count)]
        curves = [profile[offset:offset + size] for tag, offset, size in entries if tag in TRC_TAGS]
        if not curves:
            return False
        for curve in curves:
            if curve[:4] == b"curv":
                (points,) = struct.unpack_from(">I", curve, 8)
                values = struct.unpack_from(f">{points}H", curve, 12)
                if points == 1:
                    linear = values[0] == 256  # u8Fixed8 gamma 1.0
                else:  # no points is the identity; a table must be the identity ramp
                    linear = all(abs(v * (points - 1) - i * 65535) <= (points - 1) / 2 for i, v in enumerate(values))
            elif curve[:4] == b"para":
                kind, _, gamma = struct.unpack_from(">HHi", curve, 8)
                linear = kind == 0 and gamma == 65536  # s15Fixed16 gamma 1.0, no offsets
            else:
                linear = False
            if not linear:
                return False
    except struct.error:
        return False
    return True


def read_tiff(path: Path, clip_level: float | None) -> Tiff:
    with path.open("rb") as stream, tifffile.TiffFile(stream) as image:
        if len(image.pages) != 1:
            raise FlatFieldError(f"{path}: expected a single-page TIFF")
        page = image.pages[0]
        tags = page.tags
        description = tags.valueof("ImageDescription", "")
        if SCHEMA in description:
            raise FlatFieldError(f"{path}: already spatially flat-field corrected (TIFF marker)")
        if tags.valueof("Orientation", 1) != 1:
            raise FlatFieldError(f"{path}: TIFF Orientation must be top-left (1)")
        if any(code in tags for code in (301, 40961)):
            raise FlatFieldError(f"{path}: use a verified linear export (transfer/color-space tag)")
        icc = tags.valueof(34675)
        if icc is not None and not icc_transfer_is_linear(bytes(icc)):
            raise FlatFieldError(f"{path}: the embedded ICC profile does not declare a linear transfer")
        if page.subifds or page.extrasamples or (page.photometric, page.axes) not in {
            (tifffile.PHOTOMETRIC.MINISBLACK, "YX"),
            (tifffile.PHOTOMETRIC.RGB, "YXS"),
            (tifffile.PHOTOMETRIC.RGB, "SYX"),
        }:
            raise FlatFieldError(f"{path}: expected grayscale or RGB TIFF without alpha, subimages or palettes")
        exif = tags.valueof(34665, {})
        if 40961 in exif or "ColorSpace" in exif:
            raise FlatFieldError(f"{path}: use an untagged, verified linear export (EXIF ColorSpace tag)")
        settings = {key: tags.valueof(key, exif.get(key)) for key in CAPTURE_TAGS}
        settings = {key: value for key, value in settings.items() if value is not None}
        data = page.asarray()
        if page.axes == "SYX":
            data = np.moveaxis(data, 0, -1)
        if data.ndim == 2:
            data = data[..., None]
        if data.shape[-1] not in (1, 3) or (page.photometric == tifffile.PHOTOMETRIC.RGB and data.shape[-1] != 3):
            raise FlatFieldError(f"{path}: expected one grayscale or exactly three RGB samples per pixel")
        if data.dtype.kind == "u" and page.bitspersample in (8, 16, 32):
            scale = (1 << page.bitspersample) - 1
            white = min(clip_level, 1.0) if clip_level is not None else 1.0
        elif data.dtype.kind == "f" and page.bitspersample in (16, 32, 64):
            scale, white = 1, clip_level
            if white is not None:
                with np.errstate(over="ignore", under="ignore"):
                    white = float(data.dtype.type(white))
                if not math.isfinite(white) or white <= 0:
                    raise FlatFieldError(f"{path}: --clip-level is outside the sample type's positive finite range")
        else:
            raise FlatFieldError(f"{path}: expected 8/16/32-bit unsigned or floating-point samples")
        stream.seek(0)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return Tiff(data.astype(np.float64) / scale, {
            "path": str(path.resolve()),
            "sha256": digest,
            "shape_yxc": list(data.shape),
            "dtype": data.dtype.name,
            "orientation": 1,
            "capture_tags": settings,
            "embedded_icc": None if icc is None else {
                "transfer": "linear", "sha256": hashlib.sha256(bytes(icc)).hexdigest(),
            },
            "clip_level": white,
        }, white)


def match_capture(source: Tiff, other: Tiff, channels: int, exposure: bool) -> None:
    """Same raster and optics as the source; with `exposure`, the same exposure time and ISO too."""
    expected = (*source.pixels.shape[:2], channels)
    path = other.info["path"]
    if other.pixels.shape != expected:
        raise FlatFieldError(f"{path}: image shape {other.pixels.shape} does not match expected {expected}")
    settings = source.info["capture_tags"]
    for key in OPTICAL_TAGS + (EXPOSURE_TAGS if exposure else ()):
        value = other.info["capture_tags"].get(key)
        if value is not None and key in settings and settings[key] != value:
            raise FlatFieldError(f"{path}: capture metadata mismatch for {key}")


def region_pixels(data: np.ndarray, rect: Rect) -> np.ndarray:
    x, y, w, h = rect
    return data[y:y + h, x:x + w]


def regions(shape: tuple[int, ...], norm: Rect | None) -> tuple[Rect, dict[str, Rect]]:
    h, w = shape[:2]
    dw, dh = max(1, w // 10), max(1, h // 10)
    center = ((w - dw) // 2, (h - dh) // 2, dw, dh)
    if norm is None:
        norm = center
    x, y, rw, rh = norm
    if x < 0 or y < 0 or rw < 1 or rh < 1 or x + rw > w or y + rh > h:
        raise FlatFieldError("--region X,Y,W,H must be a nonempty rectangle within the stored image")
    return norm, {
        "center": center,
        "top_left": (0, 0, dw, dh),
        "top_right": (w - dw, 0, dw, dh),
        "bottom_left": (0, h - dh, dw, dh),
        "bottom_right": (w - dw, h - dh, dw, dh),
    }


def counts(mask: np.ndarray) -> list[int]:
    return np.count_nonzero(mask, axis=(0, 1)).tolist()


def reject_regions(path: str, problems: dict[str, np.ndarray]) -> None:
    details = {}
    for name, mask in problems.items():
        if not mask.any():
            continue
        # Locate the union across the affected channels without allocating a list of every pixel.
        ys = np.flatnonzero(mask.any(axis=(1, 2)))
        xs = np.flatnonzero(mask.any(axis=(0, 2)))
        details[name] = {
            "samples_per_channel": counts(mask),
            "bounds_xywh": [int(xs[0]), int(ys[0]), int(xs[-1] - xs[0] + 1), int(ys[-1] - ys[0] + 1)],
        }
    if details:
        raise FlatFieldError(f"{path}: invalid pixels ({', '.join(details)})", details)


def checked_reference(tiff: Tiff) -> None:
    if tiff.clip_level is None:
        raise FlatFieldError(f"{tiff.info['path']}: float reference requires a known --clip-level")
    reject_regions(tiff.info["path"], {
        "nonfinite": ~np.isfinite(tiff.pixels),
        "saturated": tiff.pixels >= tiff.clip_level,
    })


def correction(flat: np.ndarray, dark: np.ndarray | float, region: Rect, args) -> tuple[np.ndarray, dict]:
    with np.errstate(over="ignore", invalid="ignore"):
        response = flat - dark
    reject_regions("dark-subtracted flat", {
        "nonfinite": ~np.isfinite(response),
        "near_zero": response < args.min_flat_level,
    })
    # Divide by the fixed flat median only. No measurement of a film frame sets its exposure.
    reference = np.median(region_pixels(response, region), axis=(0, 1))
    with np.errstate(over="ignore", invalid="ignore"):
        relative = response / reference
    reject_regions("relative flat", {
        "nonfinite": ~np.isfinite(relative),
        "near_zero": relative < args.min_flat_fraction,
    })
    with np.errstate(over="ignore", divide="ignore"):
        multiplier = 1.0 / relative
    reject_regions("flat multiplier", {"nonfinite": ~np.isfinite(multiplier)})
    return multiplier, {
        "region_xywh": region,
        "flat_median_linear": reference.tolist(),
        "relative_flat_min": relative.min(axis=(0, 1)).tolist(),
        "relative_flat_max": relative.max(axis=(0, 1)).tolist(),
        "multiplier_min": multiplier.min(axis=(0, 1)).tolist(),
        "multiplier_max": multiplier.max(axis=(0, 1)).tolist(),
    }


def apply(tiff: Tiff, dark: np.ndarray | float, multiplier: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    reject_regions(tiff.info["path"], {"nonfinite": ~np.isfinite(tiff.pixels)})
    with np.errstate(over="ignore", invalid="ignore"):
        before = tiff.pixels - dark
        after = (before * multiplier).astype(np.float32)
    reject_regions(tiff.info["path"], {"nonfinite_after_correction": ~np.isfinite(before) | ~np.isfinite(after)})
    return before, after


def uniform_metrics(data: np.ndarray, patches: dict[str, Rect]) -> dict:
    medians = {name: np.median(region_pixels(data, rect), axis=(0, 1)) for name, rect in patches.items()}
    center = medians["center"]
    return {
        "median_linear": {name: val.tolist() for name, val in medians.items()},
        "corner_minus_center_density_d": {
            name: [math.log10(float(c)) - math.log10(float(v)) if c > 0 and v > 0 else None
                   for c, v in zip(center, val, strict=True)]
            for name, val in medians.items() if name != "center"
        },
    }


def sample_metrics(before: np.ndarray, after: np.ndarray) -> dict:
    return {
        stage: {
            "nonpositive_samples": counts(values <= 0),
            "above_one_samples": counts(values > 1),
        }
        for stage, values in (("before_spatial_correction", before), ("after_spatial_correction", after))
    }


def write_outputs(out: Path, report_path: Path, pixels: np.ndarray, report: dict) -> str:
    # Create exclusively so an existing image, sidecar or concurrent run cannot be overwritten.
    created = []
    try:
        with ExitStack() as stack:
            image_stream = stack.enter_context(out.open("x+b"))
            created.append(out)
            report_stream = stack.enter_context(report_path.open("x", encoding="utf-8"))
            created.append(report_path)
            mono = pixels.shape[-1] == 1
            description = json.dumps({"schema": SCHEMA, "transfer": "linear", "capture_id": report["capture_id"]},
                                     ensure_ascii=True)
            tifffile.imwrite(image_stream, pixels[..., 0] if mono else pixels,
                             photometric="minisblack" if mono else "rgb", metadata=None,
                             description=description)
            image_stream.flush()
            image_stream.seek(0)
            report["output"]["sha256"] = hashlib.file_digest(image_stream, "sha256").hexdigest()
            text = json.dumps(report, indent=2, allow_nan=False)
            report_stream.write(text + "\n")
        return text
    except BaseException:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        raise


def run(args) -> str:
    if not args.confirm_matched_linear or not args.capture_id.strip():
        raise FlatFieldError("supply --confirm-matched-linear and a nonempty --capture-id")
    if args.prior_flat != "none":
        raise FlatFieldError("prior spatial correction is present or unknown; use a verified uncorrected export")
    if (args.dark is not None) != (args.black_level == "subtract-dark"):
        raise FlatFieldError("--dark is required for subtract-dark and forbidden for other black-level states")
    if args.out.suffix.lower() not in (".tif", ".tiff"):
        raise FlatFieldError("--out must end in .tif or .tiff")
    report_path = args.report or args.out.with_suffix(args.out.suffix + ".json")
    if report_path.suffix.lower() != ".json":
        raise FlatFieldError("--report must end in .json")
    for path in (args.out, report_path):
        if path.exists() or path.is_symlink():
            raise FlatFieldError(f"{path}: output exists; choose a new path")

    source = read_tiff(args.source, args.clip_level)
    channels = source.pixels.shape[-1]
    if args.flat_rgb and channels != 3:
        raise FlatFieldError("--flat-rgb requires a source with three bands")
    region, patches = regions(source.pixels.shape, args.region)
    references = [read_tiff(path, args.clip_level) for path in (args.flat_rgb or [args.flat])]
    shared_dark = args.dark is not None
    for ref in references:
        match_capture(source, ref, 1 if args.flat_rgb else channels, shared_dark)
        checked_reference(ref)
    flat = np.concatenate([ref.pixels for ref in references], axis=-1) if args.flat_rgb else references[0].pixels
    dark = read_tiff(args.dark, args.clip_level) if args.dark is not None else None
    if dark is not None:
        match_capture(source, dark, channels, True)
        checked_reference(dark)
    uniform = read_tiff(args.uniform, args.clip_level) if args.uniform is not None else None
    calibration_hashes = [ref.info["sha256"] for ref in references]
    if dark is not None:
        if dark.info["sha256"] in calibration_hashes:
            raise FlatFieldError("dark must be a different capture from every flat")
        calibration_hashes.append(dark.info["sha256"])
    if source.info["sha256"] in calibration_hashes:
        raise FlatFieldError("source must be a different capture from the flats and dark")

    offset = dark.pixels if dark is not None else 0.0
    multiplier, normalization = correction(flat, offset, region, args)
    before, after = apply(source, offset, multiplier)
    clip = source.clip_level
    clipped = counts(source.pixels >= clip) if clip is not None else None
    warnings = []
    if clipped is None:
        warnings.append("Source saturation unknown without a capture clip level")
    elif any(clipped):
        warnings.append("Source has samples at or above the clip level; correction cannot recover clipped detail")
    validation = None
    if uniform is not None:
        match_capture(source, uniform, channels, shared_dark)
        if uniform.info["sha256"] in [source.info["sha256"], *calibration_hashes]:
            raise FlatFieldError("--uniform must be an independent capture, distinct from source, flat and dark")
        checked_reference(uniform)
        if min(source.pixels.shape[:2]) < 3:
            raise FlatFieldError("--uniform requires at least 3x3 pixels for separate center and corner patches")
        uniform_before, uniform_after = apply(uniform, offset, multiplier)
        validation = {
            "input": uniform.info,
            "patches_xywh": patches,
            "before": uniform_metrics(uniform_before, patches),
            "after": uniform_metrics(uniform_after, patches),
        }

    report = {
        "schema": SCHEMA,
        "stage": "pre_inversion_linear_transmission",
        "capture_id": args.capture_id,
        "matched_linear_and_aligned_confirmed_by_operator": True,
        "prior_spatial_correction": args.prior_flat,
        "black_level": args.black_level,
        "stray_light": args.stray_light,
        "source": source.info,
        "flats": dict(zip("RGB" if args.flat_rgb else ["shared"], (ref.info for ref in references), strict=True)),
        "dark": dark.info if dark is not None else None,
        "channels": list("RGB") if channels == 3 else ["Y"],
        "normalization": normalization,
        "limits": {"min_flat_level": args.min_flat_level, "min_flat_fraction": args.min_flat_fraction},
        "source_at_or_above_clip_samples": clipped,
        "samples": sample_metrics(before, after),
        "uniform_validation": validation,
        "warnings": warnings,
        "output": {"path": str(args.out.resolve()), "dtype": "float32"},
        "versions": {"numpy": np.__version__, "tifffile": tifffile.__version__},
    }
    return write_outputs(args.out, report_path, after, report)


def parse_rect(value: str) -> Rect:
    try:
        x, y, w, h = map(int, value.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError("expected four integers X,Y,W,H") from None
    return x, y, w, h


def positive(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("expected a positive finite number")
    return number


def fraction(value: str) -> float:
    number = positive(value)
    if number > 1:
        raise argparse.ArgumentTypeError("expected a fraction in (0, 1]")
    return number


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="linear, uncorrected negative TIFF")
    flats = parser.add_mutually_exclusive_group(required=True)
    flats.add_argument("--flat", type=Path, help="matching TIFF in the source's grayscale or RGB layout")
    flats.add_argument("--flat-rgb", type=Path, nargs=3, metavar=("R", "G", "B"),
                       help="one matching grayscale TIFF for each source band, in native coordinates")
    parser.add_argument("--dark", type=Path, help="matched electrical dark TIFF in the source layout")
    parser.add_argument("--uniform", type=Path, help="independent matched uniform TIFF for validation")
    parser.add_argument("--out", type=Path, required=True, help="new float32 TIFF")
    parser.add_argument("--report", type=Path, help="new JSON report (default: append .json to output TIFF name)")
    parser.add_argument("--capture-id", required=True, help="identifier for the recorded matching capture recipe")
    parser.add_argument("--confirm-matched-linear", action="store_true",
                        help="attest linear transfer, matching capture settings and pixel alignment for all inputs")
    parser.add_argument("--prior-flat", required=True, choices=("none", "applied", "unknown"),
                        help="prior RAW or TIFF spatial correction; only none can be corrected here")
    parser.add_argument("--black-level", required=True, choices=("pre-subtracted", "negligible", "subtract-dark"))
    parser.add_argument("--stray-light", required=True, choices=("untreated", "pre-subtracted", "unknown"))
    parser.add_argument("--region", type=parse_rect, metavar="X,Y,W,H",
                        help="fixed flat normalization rectangle (default: middle tenth of width and height)")
    parser.add_argument("--clip-level", type=positive,
                        help="capture clipping threshold in linear units (float refs require it)")
    parser.add_argument("--min-flat-level", type=positive, default=1e-6,
                        help="minimum flat response after dark subtraction in linear units (default: 1e-6)")
    parser.add_argument("--min-flat-fraction", type=fraction, default=0.05,
                        help="minimum response relative to reference median (default: 0.05)")
    args = parser.parse_args(argv)
    try:
        print(run(args))
    except (ValueError, OSError, RuntimeError) as exc:
        error = {"error": str(exc)}
        if isinstance(exc, FlatFieldError) and exc.details is not None:
            error["invalid_regions"] = exc.details
        print(json.dumps(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
