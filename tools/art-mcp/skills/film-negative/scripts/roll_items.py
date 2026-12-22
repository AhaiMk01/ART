# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Turn what a step found for each frame into one edit of the whole roll.

Prints the list `art-axi edit --items` and `edit_profile`'s `items` take, one
entry per frame with its path in ROLL:

    uv run roll_items.py fit fit.json roll/ | art-axi edit --items -
    uv run roll_items.py crop frames.json roll/ > crops.json

`fit` takes the `--json` of pooled_fit.py: each frame's film-negative settings.
`crop` takes the `--json` of frame_candidates.py, after you looked at its sheet
and corrected the file: each frame's box, every side moved in by the frame's own
edge width (`inset`), and further where the flat field is spoiled there (`clean`).
The boxes are in the frame as it was oriented when they were found. Frames the
file has nothing for are named on stderr and left out.

It changes no profile. Exit 0, 1 (nothing printed) or 2 (bad usage).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


class ItemsError(Exception):
    """The file does not hold what the edit needs."""


def fit_edit(frame: dict) -> dict | None:
    return frame.get("edit_profile")


def crop_edit(frame: dict) -> dict | None:
    if not frame.get("crop"):
        return None
    x, y, w, h = frame["crop"]
    inset = frame.get("inset") or 0
    left, top, right, bottom = x + inset, y + inset, x + w - inset, y + h - inset
    if frame.get("clean"):
        x, y, w, h = frame["clean"]
        left, top, right, bottom = max(left, x), max(top, y), min(right, x + w), min(bottom, y + h)
    if right <= left or bottom <= top:
        raise ItemsError(f"the box {frame['crop']} has nothing left inside its inset and clean area")
    # The box is measured, so the editor must not fit it to a ratio.
    return {
        "adjustments": {
            "crop": {
                "enabled": True, "x": left, "y": top, "w": right - left, "h": bottom - top, "fixed_ratio": False,
            }  # fmt: skip
        }
    }


KINDS = {
    "fit": (fit_edit, "no NamiColor settings", "run pooled_fit.py with --base or --green, once the slope is set"),
    "crop": (crop_edit, "no box", "frame_candidates.py found no picture edges"),
}


def items(kind: str, source: Path, roll: Path) -> tuple[list[dict], list[str]]:
    """The edits, and the frames the file has nothing for."""
    edit_of, nothing, advice = KINDS[kind]
    try:
        frames = json.loads(source.read_text(encoding="utf-8-sig"))["frames"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ItemsError(f"{source} is not the --json of that step: {e!r}") from e
    missing = [name for name in frames if not (roll / name).is_file()]
    if missing:
        raise ItemsError(f"not in {roll}: {' '.join(missing)}")
    out, without = [], []
    for name, frame in frames.items():
        try:
            edit = edit_of(frame)
        except (ItemsError, TypeError, ValueError) as e:
            raise ItemsError(f"{name}: {e}") from e
        if edit is None:
            without.append(name)
        else:
            out.append({"path": str((roll / name).resolve()), **edit})
    if not out:
        raise ItemsError(f"{source} has {nothing} for any frame: {advice}")
    return out, without


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="roll_items.py", description=__doc__.split("\n\n")[0])
    p.add_argument("kind", choices=KINDS, help="which step's result")
    p.add_argument("source", type=Path, metavar="FILE.json")
    p.add_argument("roll", type=Path, metavar="ROLL", help="the folder of the roll's images")
    a = p.parse_args(argv)
    try:
        out, without = items(a.kind, a.source, a.roll)
    except ItemsError as e:
        print(f"roll_items.py: {e}", file=sys.stderr)
        return 1
    if without:
        print(f"left out, {KINDS[a.kind][1]}: {' '.join(without)}", file=sys.stderr)
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
