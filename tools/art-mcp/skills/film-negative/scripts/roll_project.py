# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy>=1.24", "pillow>=10", "tifffile>=2023.7.10", "imagecodecs>=2023.7.10"]
# ///
r"""Record what each step of a roll was made from, and say what is out of date.

`roll.json` is an index, not a store: profiles stay in their `.arp` sidecars,
picks in `picks.json`, a fit in its report. A step is a name with what it read
and what it wrote, fingerprinted when it was recorded:

    uv run roll_project.py record roll.json sampling --in "scans/*.ARW" flat.tif --out picks.json
    uv run roll_project.py record roll.json fit --in picks.json --out fit.json
    uv run roll_project.py record roll.json apply --in fit.json --out "scans/*.arp#Film Negative"
    uv run roll_project.py record roll.json finish --out "scans/*.arp#Crop+Print Projection"
    uv run roll_project.py record roll.json export --out "out/*.jpg" \
        --in "scans/*.ARW" "scans/*.arp#Film Negative+Crop+Print Projection"
    uv run roll_project.py check roll.json

What makes two things the same depends on what they are. A file nobody rewrites
(a raw, a flat, picks, a report) is its bytes. An exported image is its decoded
pixels: exporting again changes the bytes (a timestamp). A sidecar is neither.
ART writes the whole file whenever it saves, spelling numbers and file names
its own way and filling in values it read from the image, so the file changes
when no setting did. A step therefore names the settings it read or set,
`file.arp#Group` or `#Group.Key`, several joined by `+`, and only their values
are compared (a number by its value, a file name by the file it names). A
sidecar cannot be named without them, and nothing here knows what a setting
does: which ones a step used is for the step to say.

`check` reads everything again. A step is stale when something it read is
missing or differs from its fingerprint, or when a stale step wrote it; the
frames it names are the outputs that share a name stem with what changed (all
of them when the change is not one frame's). `unnamed_changes` lists, for each
sidecar saved since it was last recorded, the groups holding a changed value
that no step names: a hand edit, or what ART filled in. They make nothing
stale; name a setting in a step to have it tracked.

Prints JSON. Exit 0, 1 (something is stale, missing or could not be read) or 2 (bad usage).
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import glob
import hashlib
import json
import os
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

SCHEMA = "art.roll-project.v1"
SIDECAR = ".arp"
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".tif", ".tiff")

Name = tuple[str, str | None]
"""A setting a step names: a sidecar group, or one key of it."""
Values = dict[str, dict[str, str]]
"""A sidecar as compared: group, key, value as `canonical` gives it."""


class ProjectError(Exception):
    pass


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def short(text: str) -> str:
    return sha256(text.encode("utf-8"))[:16]


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def file_named(value: str, folder: Path) -> Path | None:
    """The file a sidecar value names, when it is a file name: an absolute path, or the URI ART saves one
    as, which places it in the sidecar's folder (`file://B/`), the home folder (`file://H/`) or nowhere
    (`file:///`). A name ART placed in its own folders (`S`, `U`) or left relative (`R`) is no path here:
    only ART knows where those are."""
    if not value.startswith("file://"):
        return Path(value) if os.path.isabs(value) else None
    parts = urlsplit(value)
    rest = unquote(parts.path).lstrip("/")
    if parts.netloc == "B":
        return folder / rest
    if parts.netloc == "H":
        return Path.home() / rest
    if parts.netloc:
        return None
    return Path(rest) if os.path.isabs(rest) else Path("/" + rest)


def canonical(value: str, folder: Path) -> str:
    """A sidecar value without its spelling: a number by its value, a list without a trailing separator, a
    file name by the file it names (from the sidecar's `folder` when it is inside it, so a roll can move).
    `0.1`, `0.10000000000000001` and `0.1;` are one value, and so are `E:/roll/flat.ARW` and
    `file:///E:/roll/flat.ARW`."""
    named = file_named(value.strip(), folder)
    if named is not None:
        place = Path(os.path.normcase(os.path.abspath(named)))
        try:
            return "./" + place.relative_to(os.path.normcase(os.path.abspath(folder))).as_posix()
        except ValueError:
            return place.as_posix()
    items = [item.strip() for item in value.split(";")]
    while len(items) > 1 and not items[-1]:
        items.pop()
    for index, item in enumerate(items):
        try:
            items[index] = repr(float(item) + 0.0)
        except ValueError:
            pass
    return ";".join(items)


def sidecar_values(path: Path) -> Values:
    values: Values = {}
    group = None
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            group = line[1:-1]
            values.setdefault(group, {})
        elif group is not None and line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[group][key.strip()] = canonical(value, path.parent)
    return values


def label(name: Name) -> str:
    group, key = name
    return group if key is None else f"{group}.{key}"


def named(values: Values, names: tuple[Name, ...]) -> dict[str, str]:
    """A digest of each setting ``names`` covers that the sidecar holds, keyed `Group.Key`."""
    found: dict[str, str] = {}
    for group, key in names:
        held = values.get(group, {})
        for each in held if key is None else [key] if key in held else []:
            found[f"{group}.{each}"] = short(held[each])
    return found


def absent(values: Values, names: tuple[Name, ...]) -> str | None:
    """What to say about the first name the sidecar does not hold, or None when it holds them all."""
    for group, key in names:
        if group not in values:
            wanted, among, what = group, list(values), f"no [{group}] group"
        elif key is not None and key not in values[group]:
            wanted, among, what = key, list(values[group]), f"no {key} in [{group}]"
        else:
            continue
        near = [n for n in among if wanted.lower() in n.lower()] or difflib.get_close_matches(wanted, among, 3)
        return what + (f"; it has {', '.join(near[:3])}" if near else "")
    return None


def group_digests(values: Values) -> dict[str, str]:
    return {group: short("\n".join(sorted(f"{k}={v}" for k, v in held.items()))) for group, held in values.items()}


def pixel_digest(path: Path) -> str | None:
    """A digest of an image's decoded pixels, or None when it cannot be decoded here."""
    try:
        if path.suffix.lower() in (".tif", ".tiff"):
            import tifffile

            pixels = tifffile.imread(path)
        else:
            import numpy as np
            from PIL import Image

            with Image.open(path) as image:
                pixels = np.asarray(image)
        return sha256(f"{pixels.shape}{pixels.dtype}".encode() + pixels.tobytes())
    except Exception:  # an undecodable output is compared by its bytes alone
        return None


def split_names(text: str) -> tuple[str, tuple[Name, ...]]:
    """`file.arp#Group+Group.Key` as the path (or pattern) and the settings named."""
    at = text.lower().rfind(SIDECAR + "#")
    if at < 0:
        return text, ()
    path, listed = text[: at + len(SIDECAR)], text[at + len(SIDECAR) + 1 :]
    names: list[Name] = []
    for item in listed.split("+"):
        group, dot, key = (part.strip() for part in item.partition("."))
        if not group or (dot and not key):
            raise ProjectError(f"{text}: after # give Group or Group.Key, several joined by +")
        names.append((group, key or None))
    return path, tuple(names)


def stored(path: Path, root: Path) -> str:
    """A path as `roll.json` keeps it: relative to the project's folder when inside it, forward slashes."""
    full = path.resolve()
    try:
        return full.relative_to(root).as_posix()
    except ValueError:
        return full.as_posix()


def located(key: str, root: Path) -> tuple[Path, tuple[Name, ...]]:
    text, names = split_names(key)
    path = Path(text)
    return (path if path.is_absolute() else root / path), names


def expand(texts: list[str], root: Path) -> dict[str, tuple[Path, tuple[Name, ...]]]:
    """The files the arguments name, keyed as `roll.json` stores them."""
    found: dict[str, tuple[Path, tuple[Name, ...]]] = {}
    for text in texts:
        pattern, names = split_names(text)
        if glob.has_magic(pattern):
            paths = [Path(p) for p in sorted(glob.glob(pattern))]
        else:
            paths = [Path(pattern)]
        paths = [p for p in paths if p.is_file()]
        if not paths:
            raise ProjectError(f"{pattern}: no such file")
        for path in paths:
            if path.suffix.lower() == SIDECAR and not names:
                raise ProjectError(
                    f"{path}: name the settings the step read or set, as {path.name}#Group or #Group.Key joined "
                    "by +; a sidecar's bytes change whenever ART saves it"
                )
            key = stored(path, root) + ("#" + "+".join(label(n) for n in names) if names else "")
            found[key] = (path, names)
    return found


class Files:
    """What has been read of each file, so that a file several steps name is read once."""

    def __init__(self) -> None:
        self.seen: dict[Path, dict] = {}

    def of(self, path: Path, what: str):
        now = self.seen.setdefault(path, {})
        if what not in now:
            now[what] = {"sha256": file_digest, "values": sidecar_values, "pixels": pixel_digest}[what](path)
        return now[what]


def fingerprint(path: Path, names: tuple[Name, ...], pixels: bool, files: Files) -> dict:
    """What is recorded about one file: its bytes, the settings named in a sidecar, the pixels of a written image."""
    entry: dict = {"sha256": files.of(path, "sha256"), "bytes": path.stat().st_size}
    if names:
        values = files.of(path, "values")
        missing = absent(values, names)
        if missing:
            raise ProjectError(f"{path}: {missing}")
        entry["settings"] = named(values, names)
    elif pixels and path.suffix.lower() in IMAGE_SUFFIXES:
        digest = files.of(path, "pixels")
        if digest is not None:
            entry["pixels"] = digest
    return entry


def load(project: Path) -> dict:
    if not project.exists():
        return {"schema": SCHEMA, "steps": {}, "sidecars": {}}
    try:
        data = json.loads(project.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ProjectError(f"{project}: {e}") from e
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("steps"), dict):
        raise ProjectError(f"{project}: not a {SCHEMA} file")
    data.setdefault("sidecars", {})
    return data


def save(project: Path, data: dict) -> None:
    temp = project.with_name(project.name + ".tmp")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temp, project)


def record(project: Path, step: str, inputs: list[str], outputs: list[str], note: str | None) -> dict:
    root = project.resolve().parent
    data = load(project)
    files = Files()
    read, written = expand(inputs, root), expand(outputs, root)
    entry = {
        "recorded": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "inputs": {key: fingerprint(path, names, False, files) for key, (path, names) in read.items()},
        "outputs": {key: fingerprint(path, names, True, files) for key, (path, names) in written.items()},
    }
    if note:
        entry["note"] = note
    replaced = step in data["steps"]
    data["steps"][step] = entry
    for path, names in [*read.values(), *written.values()]:
        if names:  # every group as it is now, to tell later what changed outside the settings steps name
            data["sidecars"][stored(path, root)] = {
                "sha256": files.of(path, "sha256"),
                "groups": group_digests(files.of(path, "values")),
            }
    save(project, data)
    return {
        "project": project.resolve().as_posix(),
        "step": step,
        "replaced": replaced,
        "inputs": len(entry["inputs"]),
        "outputs": len(entry["outputs"]),
    }


def difference(key: str, entry: dict, root: Path, files: Files) -> dict | None:
    """How what ``key`` names differs from its fingerprint, or None when it does not: a sidecar in the
    settings named, an image in its pixels, anything else in its bytes."""
    path, names = located(key, root)
    if not path.is_file():
        return {"path": key, "state": "missing"}
    if files.of(path, "sha256") == entry["sha256"]:
        return None
    if names:
        now, then = named(files.of(path, "values"), names), entry["settings"]
        changed = sorted(name for name in {*now, *then} if now.get(name) != then.get(name))
        return {"path": key, "state": "changed", "settings": changed} if changed else None
    if "pixels" in entry and files.of(path, "pixels") == entry["pixels"]:
        return None
    return {"path": key, "state": "changed"}


def file_of(key: str) -> str:
    return split_names(key)[0]


def share_a_setting(one: str, other: str) -> bool:
    """Whether two stored keys of one file meet: always for a plain file, in a named setting for a sidecar."""
    ours, theirs = split_names(one)[1], split_names(other)[1]
    if not ours or not theirs:
        return True
    return any(a[0] == b[0] and (a[1] == b[1] or None in (a[1], b[1])) for a in ours for b in theirs)


def stem(key: str) -> str:
    return Path(file_of(key)).name.split(".")[0]


def affected(changed: list[str], outputs: list[str]) -> list[str] | str:
    """The outputs a change reaches: those sharing a name stem with it, or all when a change is not one frame's."""
    stems = {stem(key) for key in outputs}
    if not changed or any(stem(key) not in stems for key in changed):
        return "all"
    hit = {stem(key) for key in changed}
    reached = sorted(key for key in outputs if stem(key) in hit)
    return "all" if len(reached) == len(outputs) else reached


def unnamed_changes(data: dict, root: Path, files: Files, reported: dict[str, set[str]]) -> list[dict]:
    """For each sidecar saved since it was last recorded, the groups holding a changed value other than
    the settings ``reported`` as changed on a step."""
    found = []
    for text, then in data["sidecars"].items():
        path = located(text, root)[0]
        if not path.is_file() or files.of(path, "sha256") == then["sha256"]:
            continue
        now = group_digests(files.of(path, "values"))
        groups = sorted(g for g in {*now, *then["groups"]} if now.get(g) != then["groups"].get(g))
        groups = [g for g in groups if g not in reported.get(text, ())]
        if groups:
            found.append({"path": text, "groups": groups})
    return found


def check(project: Path) -> dict:
    root = project.resolve().parent
    data = load(project)
    files = Files()
    writers: dict[str, list[tuple[str, str]]] = {}
    for name, step in data["steps"].items():
        for key in step["outputs"]:
            writers.setdefault(file_of(key), []).append((name, key))
    reports: dict[str, dict] = {}
    for name, step in data["steps"].items():
        inputs = [d for key, entry in step["inputs"].items() if (d := difference(key, entry, root, files))]
        outputs = [d for key, entry in step["outputs"].items() if (d := difference(key, entry, root, files))]
        reports[name] = {"step": name, "state": "current", "inputs_changed": inputs, "outputs_changed": outputs}

    def reach(name: str, seen: tuple[str, ...]) -> list[str] | str | None:
        """The outputs of ``name`` that are out of date ("all", a list, or None when it is current)."""
        report = reports[name]
        if "affected" in report:
            return report["affected"]
        step = data["steps"][name]
        changed = [d["path"] for d in report["inputs_changed"]]
        upstream = []
        for key in step["inputs"]:
            for writer, wrote in writers.get(file_of(key), []):
                if writer == name or writer in seen or not share_a_setting(key, wrote):
                    continue
                theirs = reach(writer, (*seen, name))
                if theirs is not None and (theirs == "all" or wrote in theirs):
                    if key not in changed:
                        changed.append(key)
                    if writer not in upstream:
                        upstream.append(writer)
        if changed:
            report["state"] = "stale"
            report["stale_upstream"] = upstream
            report["affected"] = affected(changed, list(step["outputs"]))
        else:
            report["affected"] = None
        return report["affected"]

    for name in data["steps"]:
        reach(name, ())
    steps = []
    reported: dict[str, set[str]] = {}
    for report in reports.values():
        if report["affected"] is None:
            del report["affected"]
        steps.append(report)
        for d in report["inputs_changed"] + report["outputs_changed"]:
            reported.setdefault(file_of(d["path"]), set()).update(s.partition(".")[0] for s in d.get("settings", ()))
    return {
        "project": project.resolve().as_posix(),
        "steps": steps,
        "stale": [r["step"] for r in steps if r["state"] == "stale"],
        "missing": sorted(
            {d["path"] for r in steps for d in r["inputs_changed"] + r["outputs_changed"] if d["state"] == "missing"}
        ),
        "outputs_changed_since_recorded": sorted({d["path"] for r in steps for d in r["outputs_changed"]}),
        "unnamed_changes": unnamed_changes(data, root, files, reported),
    }


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f"{self.prog}: {message}", file=sys.stderr)
        raise SystemExit(2)


def parser() -> Parser:
    p = Parser(prog="roll_project.py", description=__doc__.split("\n\n")[0])
    commands = p.add_subparsers(dest="command", required=True, parser_class=Parser)
    r = commands.add_parser("record", help="fingerprint the files a step read and wrote; replaces the step")
    r.add_argument("project", type=Path, metavar="ROLL.json")
    r.add_argument("step")
    r.add_argument("--in", dest="inputs", nargs="+", default=[], metavar="PATH", help="files or patterns it read")
    r.add_argument("--out", dest="outputs", nargs="+", default=[], metavar="PATH", help="files or patterns it wrote")
    r.add_argument("--note", help="what was decided by hand at this step")
    c = commands.add_parser("check", help="read every recorded file again and list the stale steps")
    c.add_argument("project", type=Path, metavar="ROLL.json")
    return p


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    try:
        if a.command == "record":
            if not a.inputs and not a.outputs:
                raise ProjectError("give --in, --out or both")
            out = record(a.project, a.step, a.inputs, a.outputs, a.note)
            code = 0
        else:
            if not a.project.exists():
                raise ProjectError(f"{a.project}: no such file")
            out = check(a.project)
            code = 1 if out["stale"] or out["missing"] else 0
    except ProjectError as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
