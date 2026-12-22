r"""Run one recorded step of a roll on its own and compare what it writes with what was accepted.

`roll.json` (`roll_project.py`) says what each step read and wrote. That makes
every recorded step a test case: what it read is the frozen input, what it
wrote is the accepted result. To test one function, run only its step, from
those inputs, somewhere else:

    uv run --no-sync python skills/film-negative/scripts/step_replay.py sandbox roll.json fit E:/work/fit-test
    uv run pooled_fit.py E:/work/fit-test/picks.json --json E:/work/fit-test/fit.json
    uv run --no-sync python skills/film-negative/scripts/step_replay.py compare roll.json fit E:/work/fit-test

`sandbox` makes a new folder holding what the step read and nothing else, at
the same paths relative to it as they have beside `roll.json`. It refuses when
an input no longer matches its fingerprint: the test would not start from the
accepted state. A file is copied; with `--link`, a file no recorded step wrote
(a raw, a flat) is hard-linked instead, which costs no space and must only be
used where nothing writes into such files. A sidecar is not copied. The step
named the settings it read, so the frame gets a new sidecar made of those
settings over ART's default profile, saved through ART: what a later step set
in the same file is not there. A file such a setting names (a flat field, a
stock beside the roll) comes along, and the setting names the copy. A frame
whose settings the step writes comes along with its image. What the step wrote
is left out: the step has to make it.

Nothing here knows what a step does. Run it in the sandbox the way the roll
runs it; for art-axi and the scripts built on it, set `ART_AXI_HOME` to the
`axi_home` that `sandbox` prints, where the frames with a sidecar are open.

`compare` reads what the step was recorded to write, in the sandbox, and says
for each whether it is the same as accepted: a file by its bytes, an image by
its pixels, a sidecar by the settings named. A setting or a text that names a
path in the sandbox is the one that names the same place beside `roll.json`,
so where the sandbox is makes no difference. For one that
differs it measures by how much against the accepted file beside `roll.json`:
numbers in JSON and in text by their difference, pixels by their difference,
settings value by value. It gives no verdict on a difference: how large one
may be is for the test to say. The full list is written to
`.replay/comparison.json`. It also says when a linked file changed meanwhile.

Needs numpy and Pillow, and for a step that reads sidecar settings art-mcp's
own modules and ART: use that project's environment, from `tools/art-mcp`.

Prints JSON. Exit 0, 1 (failed, or something differs or is missing) or 2 (bad usage).
"""

from __future__ import annotations

import datetime
import difflib
import json
import os
import re
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import roll_project as rp

SCHEMA = "art.step-replay.v1"
HOUSE = ".replay"
"""The sandbox folder that holds what belongs to this script: its manifest, art-axi's state, the comparison."""
NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


class ReplayError(Exception):
    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.details = details


# ---- what a step read and wrote ----


def step_of(data: dict, name: str) -> dict:
    if name not in data["steps"]:
        raise ReplayError(f"no step {name!r}", steps=list(data["steps"]))
    return data["steps"][name]


def inside(text: str) -> bool:
    """Whether a stored path is beside `roll.json` (relative), so that it has a place in a sandbox."""
    return not Path(text).is_absolute()


def image_of(sidecar: Path) -> Path | None:
    """The image a sidecar belongs to: `IMG.ARW` for `IMG.ARW.arp`, else the file of the same stem."""
    plain = sidecar.with_suffix("")
    if plain.is_file():
        return plain
    same = [p for p in sorted(sidecar.parent.glob(sidecar.stem + ".*")) if p.suffix.lower() != rp.SIDECAR]
    return same[0] if len(same) == 1 and same[0].is_file() else None


def plan(step: dict, root: Path) -> tuple[dict[str, Path], dict[str, list[rp.Name]], list[str]]:
    """The files a sandbox of ``step`` holds, the settings each of its sidecars is made of, and what the
    step read outside the project's folder (left where it is)."""
    files: dict[str, Path] = {}
    settings: dict[str, list[rp.Name]] = {}
    outside = []
    for key in step["inputs"]:
        path, names = rp.located(key, root)
        text = rp.file_of(key)
        if not inside(text):
            outside.append(text)
        elif names:
            settings.setdefault(text, []).extend(n for n in names if n not in settings.get(text, []))
        else:
            files[text] = path
    for key in step["outputs"]:  # a frame the step writes settings of is there to be written to
        text, names = rp.split_names(key)
        if names and inside(text):
            settings.setdefault(text, [])
    for text in settings:
        image = image_of(root / text)
        if image is None:
            raise ReplayError(f"{text}: cannot tell which image this sidecar belongs to")
        files.setdefault(rp.stored(image, root), image)
    return files, settings, outside


def read_settings(source: Path, names: list[rp.Name]) -> dict[str, dict[str, str]]:
    """The named settings of a sidecar as it spells them, with the version that wrote them."""
    from art_mcp import sidecar as sidecars

    held = sidecars.parse(source.read_bytes())
    partial: dict[str, dict[str, str]] = {}
    if "Version" in held:  # ART reads the values as the version that wrote them
        partial["Version"] = dict(held["Version"])
    for group, key in names:
        for each in held.get(group, {}) if key is None else [key] if key in held.get(group, {}) else []:
            partial.setdefault(group, {})[each] = held[group][each]
    return partial


def recorded_as(data: dict, text: str) -> set[str]:
    """Every fingerprint the index holds of a plain file."""
    return {
        entry["sha256"]
        for step in data["steps"].values()
        for held in (step["inputs"], step["outputs"])
        for key, entry in held.items()
        if key == text
    }


# ---- sandbox ----


def place(source: Path, target: Path, link: bool) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    if link:
        try:
            os.link(source, target)
            return "linked"
        except OSError:  # another volume, or a file system without hard links
            pass
    shutil.copy2(source, target)
    return "copied"


def make_sidecars(
    dest: Path,
    root: Path,
    partials: dict[str, dict[str, dict[str, str]]],
    session_factory: Callable[[Any], Any] | None,
) -> None:
    """Save, for each frame, a sidecar of its settings over ART's default profile. The frames stay open in
    the sandbox's own art-axi state."""
    from art_mcp import keyfile
    from art_mcp.axi.core import Context, Failure
    from art_mcp.layering import resolve_layer_uris
    from art_mcp.render import save_ops
    from art_mcp.render.errors import RenderError

    ctx = Context(dest / HOUSE / "axi", None, None, session_factory)
    preset = dest / HOUSE / "named.arp"
    try:
        session = ctx.session()
        for text, partial in partials.items():
            source = root / text
            preset.write_text(keyfile.dumps(resolve_layer_uris(partial, source.parent)), encoding="utf-8")
            image = (dest / rp.stored(image_of(source), root)).resolve()
            session.open(image, preset)
            saved = save_ops.commit_save(session, str(image), save_ops.prepare_save(session, str(image)), None)
            if Path(saved.path).resolve() != (dest / text).resolve():
                raise ReplayError(f"{text}: ART keeps this image's sidecar at {saved.path} now")
    except (Failure, RenderError) as e:
        raise ReplayError(f"cannot make the sidecars: {e}") from e
    finally:
        preset.unlink(missing_ok=True)
        ctx.close()


def sandbox(
    project: Path, name: str, dest: Path, link: bool, session_factory: Callable[[Any], Any] | None = None
) -> dict:
    root = project.resolve().parent
    data = rp.load(project)
    step = step_of(data, name)
    if dest.exists():
        raise ReplayError(f"{dest} exists; give a new folder")
    read = rp.Files()
    changed = [d for key, entry in step["inputs"].items() if (d := rp.difference(key, entry, root, read))]
    if changed:
        raise ReplayError(
            f"what {name} read is not what it was recorded with; a test from it would not start from the "
            "accepted state",
            inputs_changed=changed,
        )
    files, settings, outside = plan(step, root)
    partials = {text: read_settings(root / text, names) for text, names in settings.items() if names}
    brought, stale = [], []
    for text, partial in partials.items():
        for held in partial.values():
            for key, value in held.items():
                named = rp.file_named(value, (root / text).parent)
                if named is None or not named.is_file():
                    continue
                at = rp.stored(named, root)
                if not inside(at):
                    outside.append(at)
                    continue
                known = recorded_as(data, at)
                if known and read.of(named.resolve(), "sha256") not in known:
                    stale.append({"path": at, "state": "changed", "named_by": text})
                files.setdefault(at, named.resolve())
                brought.append(at)
                held[key] = (dest.resolve() / at).as_posix()
    if stale:
        raise ReplayError("a file the settings name is not the one the roll recorded", inputs_changed=stale)
    outside = sorted(set(outside))
    written = {rp.file_of(key) for each in data["steps"].values() for key in each["outputs"]}
    (dest / HOUSE).mkdir(parents=True)
    try:
        placed = {text: place(path, dest / text, link and text not in written) for text, path in files.items()}
        linked = {text: read.of(files[text], "sha256") for text, how in placed.items() if how == "linked"}
        for key in step["outputs"]:
            if inside(rp.file_of(key)):
                (dest / rp.file_of(key)).parent.mkdir(parents=True, exist_ok=True)
        if partials:
            make_sidecars(dest, root, partials, session_factory)
    except BaseException:  # a sandbox is whole or not there: the folder was made here, so it is ours to remove
        shutil.rmtree(dest, ignore_errors=True)
        raise
    made = {text: [rp.label(n) for n in settings[text]] for text in partials}
    manifest = {
        "schema": SCHEMA,
        "project": project.resolve().as_posix(),
        "step": name,
        "recorded": step.get("recorded"),
        "made": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "files": placed,
        "linked": linked,
        "sidecars": made,
        "named_by_settings": sorted(set(brought)),
        "outside": outside,
    }
    (dest / HOUSE / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", "utf-8")
    return {
        "sandbox": dest.resolve().as_posix(),
        "step": name,
        "note": step.get("note"),
        "copied": sum(how == "copied" for how in placed.values()),
        "linked": sum(how == "linked" for how in placed.values()),
        "sidecars_made": len(made),
        "read_outside_the_project": outside,
        "axi_home": (dest / HOUSE / "axi").resolve().as_posix(),
        "to_write": sorted({rp.file_of(key) for key in step["outputs"]}),
    }


# ---- how much two things differ ----


def text_delta(accepted: str, replayed: str) -> float | None:
    """The largest difference between the numbers of two texts that are otherwise the same, or None when
    they differ in more than their numbers."""
    if NUMBER.split(accepted) != NUMBER.split(replayed):
        return None
    ours, theirs = NUMBER.findall(accepted), NUMBER.findall(replayed)
    return max((abs(float(a) - float(b)) for a, b in zip(ours, theirs, strict=True)), default=0.0)


def leaves(value: Any, path: str = "") -> dict[str, Any]:
    """A JSON value as its leaves, each under its path."""
    if isinstance(value, dict):
        items = [(str(k), v) for k, v in value.items()]
    elif isinstance(value, list):
        items = [(str(i), v) for i, v in enumerate(value)]
    else:
        return {path: value}
    found: dict[str, Any] = {} if items else {path: value}
    for key, each in items:
        found.update(leaves(each, f"{path}/{key}" if path else key))
    return found


def differing(accepted: dict[str, Any], replayed: dict[str, Any]) -> list[dict]:
    """The entries two flat mappings do not share, each with the difference of its numbers when it has one."""
    found = []
    for path in [*accepted, *(p for p in replayed if p not in accepted)]:
        if path not in replayed:
            found.append({"at": path, "accepted": accepted[path], "state": "absent"})
        elif path not in accepted:
            found.append({"at": path, "replayed": replayed[path], "state": "new"})
        elif accepted[path] != replayed[path]:
            a, b = accepted[path], replayed[path]
            number = (int, float)
            if isinstance(a, number) and isinstance(b, number) and not isinstance(a, bool) and not isinstance(b, bool):
                delta: float | None = abs(float(a) - float(b))
            else:
                delta = text_delta(a, b) if isinstance(a, str) and isinstance(b, str) else None
            found.append({"at": path, "accepted": a, "replayed": b, "delta": delta})
    return found


def lines_of(accepted: str, replayed: str) -> list[dict]:
    """The lines two texts do not share, paired where one took the other's place."""
    ours, theirs = accepted.splitlines(), replayed.splitlines()
    found = []
    for op, a0, a1, b0, b1 in difflib.SequenceMatcher(None, ours, theirs, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        for offset in range(max(a1 - a0, b1 - b0)):
            a = ours[a0 + offset] if a0 + offset < a1 else None
            b = theirs[b0 + offset] if b0 + offset < b1 else None
            if a is None:
                found.append({"at": f"line {b0 + offset + 1}", "replayed": b, "state": "new"})
            elif b is None:
                found.append({"at": f"line {a0 + offset + 1}", "accepted": a, "state": "absent"})
            else:
                found.append({"at": f"line {a0 + offset + 1}", "accepted": a, "replayed": b, "delta": text_delta(a, b)})
    return found


def pixels_of(path: Path):
    import numpy as np

    if path.suffix.lower() in (".tif", ".tiff"):
        import tifffile

        return np.asarray(tifffile.imread(path))
    from PIL import Image

    with Image.open(path) as image:
        return np.asarray(image)


def image_delta(accepted: Path, replayed: Path) -> list[dict]:
    import numpy as np

    a, b = pixels_of(accepted), pixels_of(replayed)
    if a.shape != b.shape or a.dtype != b.dtype:
        return [{"at": "shape", "accepted": f"{a.shape} {a.dtype}", "replayed": f"{b.shape} {b.dtype}", "delta": None}]
    apart = np.abs(a.astype(np.float64) - b.astype(np.float64))
    return [
        {
            "at": "pixels",
            "delta": float(apart.max()),
            "mean": float(apart.mean()),
            "differing": float((apart > 0).mean()),
        }
    ]


def settings_of(path: Path, names: tuple[rp.Name, ...], home: tuple[Path, Path] | None = None) -> dict[str, str]:
    """The named settings a sidecar holds, as compared. With ``home`` (the sandbox, the project's folder) a
    value that names a file in the sandbox is the one that names that file in the project's folder."""
    values = rp.sidecar_values(path)
    found = {
        f"{group}.{each}": values[group][each]
        for group, key in names
        for each in (values.get(group, {}) if key is None else [key] if key in values.get(group, {}) else [])
    }
    if home is not None:
        here, there = (Path(os.path.normcase(os.path.abspath(p))) for p in home)
        for name, value in found.items():
            if os.path.isabs(value) and Path(value).is_relative_to(here):
                found[name] = (there / Path(value).relative_to(here)).as_posix()
    return found


def measure(
    accepted: Path, replayed: Path, names: tuple[rp.Name, ...], home: tuple[Path, Path]
) -> tuple[str, list[dict]]:
    """What kind of thing two files are compared as, and where they differ."""
    if names:
        return "settings", differing(settings_of(accepted, names), settings_of(replayed, names, home))
    if accepted.suffix.lower() in rp.IMAGE_SUFFIXES:
        try:
            return "pixels", image_delta(accepted, replayed)
        except Exception:  # not decodable here: its bytes differ, and that is all there is to say
            return "bytes", []
    try:
        ours, theirs = accepted.read_text(encoding="utf-8"), replayed.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return "bytes", []
    here, there = (Path(os.path.abspath(p)) for p in home)
    for spelled in (Path.as_posix, str):  # a path into the sandbox is the path to the same place in the project
        theirs = theirs.replace(spelled(here), spelled(there))
    if ours == theirs:
        return "text", []
    try:
        return "json", differing(leaves(json.loads(ours)), leaves(json.loads(theirs)))
    except ValueError:
        return "text", lines_of(ours, theirs)


def largest(found: list[dict]) -> dict | None:
    """The difference with the largest number, or the first one that is not a number's."""
    measured = [d for d in found if d.get("delta") is not None]
    return max(measured, key=lambda d: d["delta"]) if measured else (found[0] if found else None)


# ---- compare ----


def compare(project: Path, name: str, dest: Path) -> tuple[dict, bool]:
    root = project.resolve().parent
    data = rp.load(project)
    step = step_of(data, name)
    try:
        manifest = json.loads((dest / HOUSE / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ReplayError(f"{dest} is not a sandbox made by this script: {e}") from e
    if manifest.get("schema") != SCHEMA or manifest.get("step") != name:
        raise ReplayError(f"{dest} is a sandbox of step {manifest.get('step')!r}, not {name!r}")
    if manifest.get("recorded") != step.get("recorded"):
        raise ReplayError(f"{name} was recorded again after this sandbox was made; make a new one")
    now, then = rp.Files(), rp.Files()
    outputs, full = [], {}
    for key, entry in step["outputs"].items():
        text, names = rp.split_names(key)
        if not inside(text):
            outputs.append({"path": key, "state": "outside the project: not in the sandbox"})
            continue
        found = rp.difference(key, entry, dest.resolve(), now)
        if found is None:
            outputs.append({"path": key, "state": "same"})
            continue
        if found["state"] == "missing":
            outputs.append({"path": key, "state": "missing"})
            continue
        report: dict[str, Any] = {"path": key, "state": "changed"}
        accepted = rp.difference(key, entry, root, then)
        if accepted is not None and accepted["state"] == "missing":
            report["accepted"] = "the accepted file is gone: only its fingerprint could be compared"
        else:
            kind, where = measure(root / text, dest / text, names, (dest, root))
            if kind in ("settings", "text") and not where and accepted is None:  # only where the sandbox is
                outputs.append({"path": key, "state": "same"})
                continue
            if accepted is not None:
                report["accepted"] = "the accepted file changed since it was recorded; measured against it as it is"
            report.update(compared_as=kind, differences=len(where), largest=largest(where))
            full[key] = where
        outputs.append(report)
    spoiled = [text for text, digest in manifest["linked"].items() if rp.file_digest(dest / text) != digest]
    (dest / HOUSE / "comparison.json").write_text(json.dumps(full, indent=2, ensure_ascii=False) + "\n", "utf-8")
    count = {state: sum(o["state"] == state for o in outputs) for state in ("same", "changed", "missing")}
    out = {
        "sandbox": dest.resolve().as_posix(),
        "step": name,
        **count,
        "outputs": [o for o in outputs if o["state"] != "same"],
        "every_difference": (dest / HOUSE / "comparison.json").resolve().as_posix(),
    }
    if spoiled:
        out["linked_inputs_changed"] = spoiled
    return out, not (count["changed"] or count["missing"] or spoiled)


# ---- the command ----


def parser() -> rp.Parser:
    p = rp.Parser(prog="step_replay.py", description=__doc__.split("\n\n")[0])
    commands = p.add_subparsers(dest="command", required=True, parser_class=rp.Parser)
    s = commands.add_parser("sandbox", help="a new folder holding what a recorded step read, and nothing else")
    c = commands.add_parser("compare", help="measure what the step wrote there against what was accepted")
    for each in (s, c):
        each.add_argument("project", type=Path, metavar="ROLL.json")
        each.add_argument("step")
        each.add_argument("sandbox", type=Path, metavar="FOLDER")
    s.add_argument("--link", action="store_true", help="hard-link the files no recorded step wrote, not copy them")
    return p


def main(argv: list[str] | None = None, session_factory: Callable[[Any], Any] | None = None) -> int:
    a = parser().parse_args(argv)
    try:
        if not a.project.exists():
            raise ReplayError(f"{a.project}: no such file")
        if a.command == "sandbox":
            out, fine = sandbox(a.project, a.step, a.sandbox, a.link, session_factory), True
        else:
            out, fine = compare(a.project, a.step, a.sandbox)
    except (ReplayError, rp.ProjectError) as e:
        print(json.dumps({"error": str(e), **getattr(e, "details", {})}, indent=2, ensure_ascii=False))
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0 if fine else 1


if __name__ == "__main__":
    sys.exit(main())
