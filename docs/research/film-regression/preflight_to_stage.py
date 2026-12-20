"""Map one frame of the film-negative preflight.py JSON to A1 external stage records."""

import argparse
import hashlib
import json
import math
from pathlib import Path

# Engine keys, A1 metric names, and units. A None unit uses the converted stage unit.
METRICS = (
    ("floor_hit_frac", "floor_hit_frac", "fraction", "lower"),
    ("nonfinite", "nonfinite_count", "samples", "lower"),
    ("negative_frac", "negative_frac", "fraction", "observe"),
    ("above_one_frac", "above_one_frac", "fraction", "observe"),
    ("p01", "converted_p01", None, "observe"),
)


def fingerprint(path):
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    return {"path": str(path.resolve()), "sha256": digest}


def inversion_gap(stage, trc):
    if stage.get("status") != "measured":
        return stage.get("reason") or stage.get("error") or "Converted preflight was unavailable."
    if stage.get("film") == "disabled" or trc.get("film_enabled") is False:
        return "Film inversion was disabled."
    if stage.get("film") != "namicolor":
        return "Preflight did not establish that film inversion was active."
    return None


def measurement_value(row, key, unit):
    value = row.get(key)
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{key} must be finite numeric data or null")
    if unit == "fraction" and not 0 <= value <= 1:
        raise ValueError(f"{key} must be a fraction between 0 and 1")
    if unit == "samples" and (value < 0 or int(value) != value):
        raise ValueError(f"{key} must be a nonnegative sample count")
    return value


def map_frame(frame, frame_id, provenance):
    stages = frame.get("stages", {})
    stage = stages.get("converted", {})
    trc = stages.get("input_trc", {})
    if stage.get("stage", "converted") != "converted":
        raise ValueError("Expected ART converted stage")
    gap = inversion_gap(stage, trc)
    if gap is None and not provenance.get("profile"):
        raise ValueError("An active inversion measurement requires the effective profile snapshot.")
    region = stage.get("region", "unknown region")
    coordinates = stage.get("region_coordinates", "unknown coordinates")
    region_key = region if isinstance(region, str) else json.dumps(region, sort_keys=True, separators=(",", ":"))
    sampling = {key: stage[key] for key in ("max_size", "width", "height", "source_width", "source_height")
                if key in stage}
    description = stage.get("method", "ART stage-stats")
    method = f"{description} | {json.dumps(sampling, sort_keys=True, separators=(',', ':'))}"
    provenance = {
        **provenance, "preflight_path": frame.get("path"), "profile_from": frame.get("profile_from"),
        "source_stage": "converted", "source_status": stage.get("status", "unknown"),
        "region": region, "region_coordinates": coordinates, "sampling": sampling,
        "film": stage.get("film"), "film_enabled": trc.get("film_enabled"),
        "resolved_input_trc": trc.get("resolved_input_trc"), "working_profile": trc.get("working_profile"),
        "floor_status": stage.get("floor_status"), "nonfinite_status": stage.get("nonfinite_status"),
    }
    channels = {}
    for row in stage.get("channels", []):
        channel = row["ch"].lower()
        if channel in channels or channel not in "rgb" or len(channel) != 1:
            raise ValueError(f"Invalid or duplicate channel {channel!r}")
        channels[channel] = row

    records = []
    for channel in "rgb":
        row = channels.get(channel, {})
        for key, metric, unit, direction in METRICS:
            unit = unit or stage.get("unit") or "unknown"
            reason = gap
            if reason is None and key == "floor_hit_frac" and stage.get("floor_status") == "not_applicable":
                reason = "ART marked the transmission floor measurement not applicable."
            value = measurement_value(row, key, unit) if reason is None else None
            record = {
                "stage": "post_inversion", "frame": frame_id, "metric": metric,
                "region": f"{region_key} ({coordinates})", "channel": channel.upper(),
                "unit": unit, "method": method, "value": value, "direction": direction,
                "provenance": provenance,
            }
            if value is None:
                record["reason"] = reason or f"ART returned no {key} for channel {channel.upper()}."
            records.append(record)
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("preflight_json", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--frame", required=True, help="frame ID in the A1 picks file")
    parser.add_argument("--image", required=True, type=Path, help="exact image path in the preflight report")
    parser.add_argument("--profile", type=Path, help="effective ARP snapshot used in preflight")
    parser.add_argument("--engine", required=True, type=Path, help="ART engine binary used in preflight")
    parser.add_argument("--fit", type=Path, help="fitter JSON supplying the applied frame recipe")
    args = parser.parse_args()
    try:
        report = json.loads(args.preflight_json.read_text(encoding="utf-8-sig"))
        matches = [frame for frame in report["frames"]
                   if frame.get("path") and Path(frame["path"]).resolve() == args.image.resolve()]
        if len(matches) != 1:
            raise ValueError("expected one preflight frame for --image")
        if args.fit:
            frame_fit = json.loads(args.fit.read_text(encoding="utf-8-sig"))["frames"].get(args.frame, {})
            if not frame_fit.get("edit_profile"):
                raise ValueError("--frame has no fitted profile in the named fitter JSON")
        if matches[0].get("profile_from") == "sidecar" and args.profile:
            sidecar = args.image.with_name(args.image.name + ".arp")
            if fingerprint(sidecar)["sha256"] != fingerprint(args.profile)["sha256"]:
                raise ValueError("effective profile snapshot differs from the image sidecar")
        evidence = {key: fingerprint(path) for key, path in {
            "preflight": args.preflight_json, "image": args.image,
            "profile": args.profile, "engine": args.engine, "fit": args.fit,
        }.items() if path is not None}
        records = map_frame(matches[0], args.frame, evidence)
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(records, output, indent=2, allow_nan=False)
            output.write("\n")
    except (KeyError, OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
