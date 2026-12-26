"""Run repeatable regression checks on archived source-stage film roll picks."""

import argparse
import contextlib
import hashlib
import io
import json
import math
import re
import statistics
import sys
import time
from pathlib import Path

import namicolor
import namicolor_fold
import numpy as np
import pooled_fit

SCHEMA_VERSION = 1
FIT_OPTIONS = {
    "flare", "slopes", "prior", "keep-light", "green", "base", "base-frame",
    "soft-toe", "matrix", "color-matrix", "input-gain", "floor", "input-gamma",
    "w", "black-mode", "basis",
}
DIRECTIONS = {"lower", "higher", "observe"}
STAGES = {"capture", "pre_inversion", "post_inversion", "render", "workflow"}


def invalid_constant(value):
    raise ValueError(f"invalid JSON number: {value}")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=invalid_constant,
                      object_pairs_hook=unique_object)


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                    encoding="utf-8")


def fingerprint(path):
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return {"path": str(path), "sha256": digest.hexdigest()}


def validate_config(config):
    if config.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"expected schema_version {SCHEMA_VERSION}")
    rolls = config["rolls"]
    if not isinstance(rolls, dict) or not rolls:
        raise ValueError("rolls must be a non-empty object keyed by roll ID")
    for roll_id, roll in rolls.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", roll_id):
            raise ValueError(f"unsafe roll ID: {roll_id!r}")
        if not isinstance(roll, dict):
            raise ValueError(f"{roll_id}: expected a roll object")
    if len({roll_id.casefold() for roll_id in rolls}) != len(rolls):
        raise ValueError("roll IDs must also be unique ignoring case")
    return rolls


def fit_argv(options):
    args = []
    for name, value in options.items():
        if name not in FIT_OPTIONS:
            raise ValueError(f"unsupported fit option: {name}")
        if value is True:
            args.append(f"--{name}")
            continue
        if type(value) not in (str, int, float) or not str(value):
            raise ValueError(f"{name}: expected a number, a non-empty string or true")
        args.append(f"--{name}={value}")
    return args


def object_id(square):
    return square.get("object_id") or square.get("material", "?")


def overlaps(first, second):
    if any(not isinstance(square.get(axis), (int, float))
           for square in (first, second) for axis in ("x", "y", "size")):
        return False
    half_width_sum = (first["size"] + second["size"]) / 2
    return all(abs(first[axis] - second[axis]) < half_width_sum for axis in ("x", "y"))


def split_picks(picks, selectors, base_frame):
    """Exclude all squares for a frame/object, including alternate basis labels."""
    frames = picks["frames"]
    by_frame = {}
    for selector in selectors:
        if set(selector) not in ({"frame"}, {"frame", "object_id"}):
            raise ValueError("holdout needs frame and optionally object_id")
        frame = selector["frame"]
        obj = selector.get("object_id")
        if frame not in frames:
            raise ValueError(f"unknown holdout frame: {frame}")
        if "object_id" in selector and (not isinstance(obj, str) or not obj):
            raise ValueError("holdout object_id must be a non-empty string")
        if obj is None and frame == base_frame:
            raise ValueError(f"{frame}: a whole-frame holdout cannot supply --base-frame")
        objects = by_frame.setdefault(frame, set())
        if obj in objects or (objects and (obj is None or None in objects)):
            raise ValueError(f"{frame}: repeated or overlapping holdout selectors")
        if not any(sq["basis"] == "material" and (obj is None or object_id(sq) == obj)
                   for sq in frames[frame].get("squares", [])):
            raise ValueError(f"{frame}: holdout has no matching material square: {obj}")
        objects.add(obj)

    train_frames, target_frames, targets = {}, {}, []
    for frame, data in frames.items():
        selected = by_frame.get(frame, set())
        keep, removed = [], []
        for sq in data.get("squares", []):
            (removed if None in selected or object_id(sq) in selected else keep).append(sq)
        if any(overlaps(a, b) for a in removed for b in keep):
            raise ValueError(f"{frame}: held-out and retained squares overlap")
        train_frames[frame] = dict(data, squares=keep)
        if selected:
            material = [sq for sq in removed if sq["basis"] == "material"]
            target_frames[frame] = dict(data, squares=material)
            targets.extend({"frame": frame, "object_id": obj,
                            "split": "frame" if None in selected else "object"}
                           for obj in sorted({object_id(sq) for sq in material}))
    return dict(picks, frames=train_frames), dict(picks, frames=target_frames), targets


def load_stage_metrics(path, frames):
    records = read_json(path)
    if not isinstance(records, list):
        raise ValueError("stage measurements must be a JSON array")
    result = {}
    for record in records:
        stage = record["stage"]
        if stage not in STAGES:
            raise ValueError(f"unknown measurement stage: {stage}")
        frame = record.get("frame")
        if frame is not None and frame not in frames:
            raise ValueError(f"unknown measurement frame: {frame}")
        fields = ("metric", "region", "channel", "unit", "method")
        if any(not isinstance(record.get(key), str) or not record[key] for key in fields):
            raise ValueError(f"measurements require non-empty strings for {', '.join(fields)}")
        direction = record.get("direction", "observe")
        if direction not in DIRECTIONS:
            raise ValueError(f"unknown measurement direction: {direction}")
        value = record["value"]
        if value is None:
            if not isinstance(record.get("reason"), str) or not record["reason"]:
                raise ValueError("missing measurement values require a reason")
        elif type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("measurements require finite numeric values or null")
        key = json.dumps([stage, frame, *(record[k] for k in fields[:3])], ensure_ascii=False)
        if key in result:
            raise ValueError(f"duplicate stage measurement: {key}")
        result[key] = dict(record, direction=direction)
    return result


def run_fit(picks_path, args, folder, name):
    result_path = folder / f"{name}.json"
    capture = io.StringIO()
    started = time.perf_counter()
    report = {}
    try:
        with contextlib.redirect_stdout(capture), contextlib.redirect_stderr(capture):
            pooled_fit.main([str(picks_path), *args, "--json", str(result_path)])
        result = read_json(result_path)
    except (SystemExit, ValueError, TypeError, OSError, KeyError, ArithmeticError,
            np.linalg.LinAlgError) as exc:
        result = None
        report["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        (folder / f"{name}.log").write_text(capture.getvalue(), encoding="utf-8")
        report["seconds"] = time.perf_counter() - started
    if result is None:
        report["status"] = "failed"
    else:
        report.update(status="slope_unset" if any(s["k"] is None for s in result["slopes"].values())
                      else "ok", output=result_path.name, sha256=fingerprint(result_path)["sha256"])
    return result, report


def residual_metrics(rows, key):
    return {ch: {"rms_mD": math.sqrt(statistics.mean(row[key][i] ** 2 for row in rows)),
                 "max_abs_mD": max(abs(row[key][i]) for row in rows)}
            for i, ch in enumerate("RB")} if rows else {}


def score_holdouts(result, target_path, targets):
    if result is None:
        return dict(status="unavailable", reason="split fit failed",
                    rows=[dict(row, status="split_fit_failed") for row in targets])
    m = result["manifest"]
    slopes = {ch: result["slopes"][ch]["k"] for ch in "RB"}
    proc = namicolor_fold.Processing(
        flare=m["flare_source"], matrix=np.array(m["matrix"]), floor=m["floor"], input_gamma=m["gamma"]
    )
    rows, _ = pooled_fit.load(target_path, proc)
    measured = {(r["frame"], r["obj"]): r["D"] for r in rows["material"]}
    scored = []
    for target in targets:
        frame = target["frame"]
        density = measured.get((frame, target["object_id"]))
        fitted = result["frames"][frame]
        row = dict(target)
        if density is None:
            row.update(status="invalid_transmission")
        elif None in slopes.values():
            row.update(status="slope_unset")
        elif fitted.get("as_recorded"):
            row.update(status="scene_light_as_recorded")
        elif not all(ch in fitted for ch in "RB"):
            row.update(status="no_offset")
        else:
            row.update(status="scored", D_G=float(density[1]),
                       offset_source="frame" if "fit" in fitted["R"] and not fitted.get("near_base") else "sun",
                       residual_mD=[1000 * float(density[i] - slopes[ch] * density[1]
                                                  - fitted[ch]["final"])
                                    for i, ch in ((0, "R"), (2, "B"))])
        scored.append(row)
    usable = [row for row in scored if row["status"] == "scored"]
    by_frame = {frame: residual_metrics([row for row in usable if row["frame"] == frame],
                                        "residual_mD")
                for frame in sorted({row["frame"] for row in usable})}
    return dict(status="ok" if len(usable) == len(scored) else "partial" if usable else "unavailable",
                rows=scored, residual=residual_metrics(usable, "residual_mD"), by_frame=by_frame)


def fit_diagnostics(result, picks):
    span = {}
    frame_stats = {}
    material = result["material"]
    surfaces = result["uniform_surface"]
    for frame, data in result["frames"].items():
        rs = [row for row in material if row["frame"] == frame]
        ds = [row["D_G"] for row in rs + [r for r in surfaces if r["frame"] == frame]]
        span[frame] = max(ds) - min(ds) if ds else None
        frame_stats[frame] = {
            "status": ("scene_light_as_recorded" if data.get("as_recorded") else
                       "no_offset" if "R" not in data else
                       "frame_offset" if "fit" in data["R"] and not data.get("near_base") else "sun_offset"),
            "notes": data.get("notes", []),
            "offset": {ch: data[ch] for ch in "RB" if ch in data},
            "offset_from_sun_D": data.get("from_sun"),
            "fit_residual": residual_metrics([row for row in rs if "resid_fit" in row], "resid_fit"),
            "predicted_base": data.get("diagnostics", {}).get("base_anchor_check"),
        }
    ds = [row["D_G"] for row in material + surfaces]
    return {
        "manifest": result["manifest"], "slopes": result["slopes"],
        "checked_D_G": result["checked_D_G"],
        "slope_evidence_D_G_range": [min(ds), max(ds)] if ds else None,
        "frame_D_G_span": span, "frames": frame_stats,
        "input_square_count": sum(len(f.get("squares", [])) for f in picks["frames"].values()),
        "material_objects": len(material), "surface_observations": len(surfaces),
        "sun_offset": result.get("sun_offset"),
        "fit_residual": result["residual_summary"],
        "surface_fit_residual": result.get("uniform_surface_residual_summary", {}),
        "checks": result["checks"], "curvature": result["curvature"],
        "weak": result["weak"], "search_again": result.get("search_again", []),
    }


def run_roll(roll, config_dir, folder, repeats):
    report = {"runs": [], "errors": []}
    try:
        picks_source = (config_dir / roll["picks"]).resolve()
        source = fingerprint(picks_source)
        picks_path = folder / "picks.json"
        picks_path.write_bytes(picks_source.read_bytes())
        if source["sha256"] != fingerprint(picks_path)["sha256"]:
            raise ValueError("picks changed while taking the snapshot")
        picks = read_json(picks_path)
        report["picks"] = source
        report["provenance"] = roll["provenance"]
        report["artifacts"] = {key: fingerprint((config_dir / file).resolve())
                               for key, file in roll.get("artifacts", {}).items()}
        options = roll.get("fit_options", {})
        args = fit_argv(options)
        report["fit_options"] = options
        selectors = roll.get("holdouts", [])
        report["holdouts"] = selectors
        targets = []
        if selectors:
            if {"slopes", "prior"} & options.keys() and not report["provenance"].get("slope_reference"):
                raise ValueError("holdouts with --slopes or --prior require independent provenance.slope_reference")
            train, target, targets = split_picks(picks, selectors, options.get("base-frame"))
            train_path, target_path = folder / "train.json", folder / "holdout.json"
            write_json(train_path, train)
            write_json(target_path, target)
    except (AttributeError, ValueError, TypeError, OSError, KeyError, ArithmeticError) as exc:
        report["errors"].append(f"inputs: {type(exc).__name__}: {exc}")
        return report

    report["stage_measurements"] = {}
    if "stage_measurements" in roll:
        try:
            stage_path = (config_dir / roll["stage_measurements"]).resolve()
            snapshot = folder / "stage-measurements.json"
            snapshot.write_bytes(stage_path.read_bytes())
            report["stage_measurement_file"] = dict(fingerprint(snapshot), path=str(stage_path))
            report["stage_measurements"] = load_stage_metrics(snapshot, picks["frames"])
        except (AttributeError, ValueError, TypeError, OSError, KeyError, ArithmeticError) as exc:
            report["errors"].append(f"stage measurements: {type(exc).__name__}: {exc}")

    for index in range(1, repeats + 1):
        full, fit = run_fit(picks_path, args, folder, f"full-{index}")
        if full is not None:
            fit["diagnostics"] = fit_diagnostics(full, picks)
        run = {"fit": fit, "holdout": {"status": "not_configured", "rows": []}}
        if targets:
            split, run["split_fit"] = run_fit(train_path, args, folder, f"split-{index}")
            if split is not None:
                run["split_fit"]["diagnostics"] = fit_diagnostics(split, train)
            try:
                run["holdout"] = score_holdouts(split, target_path, targets)
            except (AttributeError, ValueError, TypeError, OSError, KeyError, ArithmeticError) as exc:
                run["holdout"] = dict(status="unavailable", error=str(exc),
                                      rows=[dict(row, status="scoring_failed") for row in targets])
        report["runs"].append(run)
    return report


def capture(config_path, output, repeats):
    config_path = config_path.resolve()
    config = read_json(config_path)
    rolls = validate_config(config)
    output.mkdir(parents=True, exist_ok=False)
    snapshot = output / "config.json"
    write_json(snapshot, config)
    report = {
        "schema_version": SCHEMA_VERSION,
        "config": dict(fingerprint(snapshot), source_path=str(config_path)),
        "toolchain": {
            "python": sys.version, "numpy": np.__version__,
            **{m.__name__: fingerprint(Path(m.__file__).resolve()) for m in (pooled_fit, namicolor_fold, namicolor)},
            "roll_regression": fingerprint(Path(__file__).resolve()),
        },
        "rolls": {},
    }
    for roll_id, roll in rolls.items():
        folder = output / f"roll-{roll_id}"
        folder.mkdir()
        report["rolls"][roll_id] = run_roll(roll, config_path.parent, folder, repeats)
    write_json(output / "report.json", report)
    return report


def numbers(value, prefix=()):
    """Yield numeric leaves with tuple keys to preserve frame and region IDs."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from numbers(item, (*prefix, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from numbers(item, (*prefix, index))
    elif type(value) in (int, float):
        yield prefix, value


def run_metrics(run):
    for name in ("fit", "split_fit"):
        fit = run.get(name, {}).get("diagnostics", {})
        diagnostics = {key: value for key, value in fit.items()
                       if key in {"checked_D_G", "slope_evidence_D_G_range", "frame_D_G_span",
                                  "slopes", "fit_residual", "surface_fit_residual", "frames"}}
        for key, value in numbers(diagnostics, (name,)):
            yield key, value, "observe"
    for key, value in numbers(run["holdout"].get("residual", {}), ("holdout",)):
        yield key, value, "lower"
    for key, value in numbers(run["holdout"].get("by_frame", {}), ("holdout_frame",)):
        yield key, value, "lower"


def holdout_cohort(run):
    return {(row["frame"], row["object_id"], row["split"]): row["status"]
            for row in run["holdout"]["rows"]}


def same_cohorts(runs):
    cohorts = [holdout_cohort(run) for run in runs]
    frames = {key[0] for cohort in cohorts for key in cohort}
    same_frames = {
        frame for frame in frames
        if all({k: s for k, s in cohort.items() if k[0] == frame}
               == {k: s for k, s in cohorts[0].items() if k[0] == frame} for cohort in cohorts)
    }
    return same_frames == frames, same_frames


def metric_delta(key, base, candidate, direction):
    result = {"metric": list(key), "direction": direction}
    if not base or not candidate:
        return dict(result, status="missing", baseline=base, candidate=candidate)
    old = statistics.median(base)
    new = statistics.median(candidate)
    tolerance = max(base) - min(base) if len(base) >= 2 else None
    delta = new - old
    if delta == 0 or (tolerance is not None and abs(delta) <= tolerance):
        status = "stable"
    elif direction == "observe":
        status = "changed"
    elif tolerance is None:
        status = "change_without_repeat_tolerance"
    else:
        status = "improved" if ((delta < 0) == (direction == "lower")) else "regressed"
    return dict(result, baseline=old, candidate=new, delta=delta, tolerance=tolerance,
                baseline_range=[min(base), max(base)], candidate_range=[min(candidate), max(candidate)],
                repeat_counts=[len(base), len(candidate)], status=status)


def outcome(run):
    diagnostics = run["fit"].get("diagnostics", {})
    return {
        "fit": run["fit"]["status"],
        "fit_error": run["fit"].get("error"),
        "split_fit": run.get("split_fit", {}).get("status"),
        "split_error": run.get("split_fit", {}).get("error"),
        "holdout": run["holdout"]["status"],
        "unscored_holdouts": [r for r in run["holdout"]["rows"] if r["status"] != "scored"],
        "checks": diagnostics.get("checks", []),
        "weak": diagnostics.get("weak", []),
        "frames": {frame: data["status"] for frame, data in diagnostics.get("frames", {}).items()},
    }


def compare_roll(baseline, candidate):
    statuses = {"baseline": [outcome(run) for run in baseline["runs"]],
                "candidate": [outcome(run) for run in candidate["runs"]]}
    comparable_picks = (baseline.get("picks", {}).get("sha256") is not None
                        and baseline["picks"]["sha256"] == candidate.get("picks", {}).get("sha256"))
    all_runs = baseline["runs"] + candidate["runs"]
    same_cohort, same_frames = same_cohorts(all_runs)
    same_split = baseline.get("holdouts") == candidate.get("holdouts")
    metrics = []
    if comparable_picks:
        series = [{key: [] for run in side["runs"] for key, _, _ in run_metrics(run)}
                  for side in (baseline, candidate)]
        directions = {}
        for side, observations in zip((baseline, candidate), series, strict=True):
            for run in side["runs"]:
                for key, value, direction in run_metrics(run):
                    observations[key].append(value)
                    directions[key] = direction
        old, new = series
        for key in sorted(directions):
            if key[0] == "split_fit" and not same_split:
                continue
            if key[0] == "holdout" and not same_cohort:
                continue
            if key[0] == "holdout_frame" and key[1] not in same_frames:
                continue
            metrics.append(metric_delta(key, old.get(key, []), new.get(key, []), directions[key]))

    old_stage, new_stage = (side.get("stage_measurements", {}) for side in (baseline, candidate))
    for key in sorted(old_stage.keys() | new_stage.keys()):
        a, b = old_stage.get(key), new_stage.get(key)
        descriptor = ("unit", "method", "direction")
        metric = ["stage", *json.loads(key)]
        if a and b and any(a[k] != b[k] for k in descriptor):
            metrics.append(dict(metric=metric, status="measurement_protocol_changed",
                                baseline=a, candidate=b))
        else:
            metrics.append(dict(metric_delta(metric, [a["value"]] if a and a["value"] is not None else [],
                                             [b["value"]] if b and b["value"] is not None else [],
                                             (a or b)["direction"]),
                                baseline_measurement=a, candidate_measurement=b))
    return {
        "same_picks": comparable_picks, "same_holdout_cohort": comparable_picks and same_cohort,
        "same_holdout_split": same_split,
        "fit_options_changed": baseline.get("fit_options") != candidate.get("fit_options"),
        "provenance_changed": baseline.get("provenance") != candidate.get("provenance"),
        "artifact_digests_changed": sorted(
            key for key in baseline.get("artifacts", {}).keys() | candidate.get("artifacts", {}).keys()
            if baseline.get("artifacts", {}).get(key, {}).get("sha256")
            != candidate.get("artifacts", {}).get(key, {}).get("sha256")
        ),
        "outcomes": statuses,
        "input_errors": {"baseline": baseline["errors"], "candidate": candidate["errors"]},
        "stable_fit_bytes": {
            name: {key: (len(runs) >= 2 and all(run.get(key, {}).get("sha256") for run in runs)
                         and len({run[key]["sha256"] for run in runs}) == 1)
                   for key in ("fit", "split_fit")}
            for name, runs in (("baseline", baseline["runs"]), ("candidate", candidate["runs"]))
        },
        "metric_counts": {status: sum(m["status"] == status for m in metrics)
                          for status in sorted({m["status"] for m in metrics})},
        "metrics": metrics,
    }


def compare(baseline_path, candidate_path, output):
    old, new = read_json(baseline_path), read_json(candidate_path)
    if any(report.get("schema_version") != SCHEMA_VERSION for report in (old, new)):
        raise ValueError(f"expected report schema_version {SCHEMA_VERSION}")
    old_rolls, new_rolls = old["rolls"], new["rolls"]
    common = old_rolls.keys() & new_rolls.keys()
    result = {
        "schema_version": SCHEMA_VERSION,
        "baseline": fingerprint(baseline_path.resolve()), "candidate": fingerprint(candidate_path.resolve()),
        "toolchains": {"baseline": old["toolchain"], "candidate": new["toolchain"]},
        "missing_rolls": sorted(old_rolls.keys() - new_rolls.keys()),
        "added_rolls": sorted(new_rolls.keys() - old_rolls.keys()),
        "rolls": {roll_id: compare_roll(old_rolls[roll_id], new_rolls[roll_id])
                  for roll_id in sorted(common)},
    }
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "comparison.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="capture one or more repeats in a fresh output directory")
    run.add_argument("config", type=Path)
    run.add_argument("output", type=Path)
    run.add_argument("--repeats", type=int, default=2)
    diff = commands.add_parser("compare", help="compare two reports in a fresh output directory")
    diff.add_argument("baseline", type=Path)
    diff.add_argument("candidate", type=Path)
    diff.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "compare":
            comparison = compare(args.baseline, args.candidate, args.output)
            for roll_id, roll in comparison["rolls"].items():
                print(f"{roll_id}: {roll['metric_counts']}")
            print(args.output / "comparison.json")
            return 0
        if args.repeats < 1:
            parser.error("--repeats must be positive")
        report = capture(args.config, args.output, args.repeats)
        incomplete = False
        for roll_id, roll in report["rolls"].items():
            states = [(run["fit"]["status"], run["holdout"]["status"]) for run in roll["runs"]]
            print(f"{roll_id}: {states}" + (f"; {roll['errors']}" if roll["errors"] else ""))
            incomplete |= bool(roll["errors"]) or any(
                fit != "ok" or holdout in {"partial", "unavailable"} for fit, holdout in states
            )
        print(args.output / "report.json")
        return int(incomplete)
    except (AttributeError, ValueError, TypeError, OSError, KeyError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
