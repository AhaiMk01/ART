"""Reading and changing working profiles: ``profile``, ``edit``, ``describe``
and ``preset``."""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from art_mcp.axi import toon
from art_mcp.axi.args import add_paths, names, raw_edit
from art_mcp.axi.core import Context, Failure, Parser, UsageError, adjustments_arg, call, edit_count
from art_mcp.axi.output import TRUNCATE, as_number, brief_rows, image_labels, progress, prune, rows, shown, truncated


def build_profile(p: Parser) -> None:
    p.add_argument("path", metavar="PATH")
    p.add_argument("--groups", type=names, metavar="G,G", help="only these [Group]s, e.g. Exposure,ToneCurve")
    p.add_argument(
        "--all", action="store_true",
        help="every value, not only those that differ from ART's default (about 15k tokens without --groups)",
    )  # fmt: skip


def run_profile(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    from art_mcp.render import profile_ops

    session = ctx.session()
    view = call(lambda: profile_ops.get_profile(session, a.path, a.groups, changed_only=not a.all), a.path)
    with session.image(a.path) as wp:
        edits = edit_count(wp)
        stored = wp.changes.profile
    values, structured = profile_rows(prune(view.adjustments), view.raw, stored)
    out: dict[str, Any] = {"path": shown(a.path), "ppversion": view.ppversion, "unsaved_edits": edits}
    if not values and not structured:
        scope = f" in {','.join(a.groups)}" if a.groups else ""
        out["profile"] = f"no values{scope} differ from ART's default for this image"
        out["help"] = [
            f"art-axi profile {shown(a.path)} --all" + (f" --groups {','.join(a.groups)}" if a.groups else "")
        ]
    else:
        if values:
            out["values"] = rows(values, ["key", "stored", "name", "value"])
        if structured:
            out["structured"] = structured
    if view.warnings:
        out["warnings"] = view.warnings
    return out


def profile_rows(
    adjustments: dict[str, dict[str, Any]], raw: dict[str, dict[str, str]], stored: dict[str, dict[str, str]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """A profile view as one table: per value its `Group/Key` and the stored
    value (what `edit --set` takes) and, for a curated tool's field, its name
    and typed value (what `edit --adjust` takes). Curated values that aren't
    one number or word (curves, regions) come back apart, as they are."""
    from art_mcp.schema import describe_adjustments

    tools = describe_adjustments().tools
    table: list[dict[str, Any]] = []
    structured: dict[str, Any] = {}
    for tool, fields in adjustments.items():
        for attr, value in fields.items():
            described = tools[tool].fields.get(attr) if tool in tools else None
            if described is None or not toon.is_primitive(value):
                structured.setdefault(tool, {})[attr] = value
                continue
            table.append(
                {
                    "key": f"{described.group}/{described.key}",
                    "stored": as_number(stored.get(described.group, {}).get(described.key)),
                    "name": f"{tool}.{attr}",
                    "value": value,
                }
            )
    for group, entries in raw.items():
        for key, value in entries.items():
            table.append({"key": f"{group}/{key}", "stored": as_number(value)})
    return table, structured


def changes_table(changes: dict[str, dict[str, str]], before: dict[str, dict[str, str]]) -> list[dict[str, Any]]:
    """[Group] -> Key -> new value as rows `Group/Key, old, new`."""
    return [
        {"key": f"{group}/{key}", "old": as_number(before.get(group, {}).get(key)), "new": as_number(new)}
        for group, entries in changes.items()
        for key, new in entries.items()
    ]


def build_edit(p: Parser) -> None:
    add_paths(p, "images to change the same way (up to 50)")
    p.add_argument(
        "--set", dest="raw", action="append", type=raw_edit, default=[], metavar="GROUP/KEY=VALUE",
        help="set one stored [Group] Key (repeatable); the key must exist (art-axi profile <path> --all)",
    )  # fmt: skip
    p.add_argument(
        "--adjust", metavar="JSON",
        help='curated adjustments as a JSON object, e.g. \'{"exposure":{"compensation":0.5}}\' (art-axi describe)',
    )  # fmt: skip
    p.add_argument(
        "--items", metavar="FILE",
        help="a different edit per image, instead of PATHs, --set and --adjust: a JSON file (- for stdin) with a "
        'list of {"path", "adjustments"?, "raw_edits"?: [{"group", "key", "value"}]}',
    )  # fmt: skip
    p.add_argument(
        "--full", action="store_true", help="whole lists, every digit, and the groups touched (one image only)"
    )


ITEMS_EXAMPLE = """[{"path":"a.ARW","adjustments":{"exposure":{"compensation":0.5}}}, ...]"""


def read_items(source: str) -> list[Any]:
    """The ``EditItem`` list of ``--items``, all of it checked before anything changes."""
    from pydantic import TypeAdapter, ValidationError

    from art_mcp.schema import EditItem

    try:
        # utf-8-sig: PowerShell's redirections can put a byte order mark in front
        text = sys.stdin.read().removeprefix("\ufeff") if source == "-" else Path(source).read_text("utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        raise Failure(f"cannot read --items {source}: {e}", code="not_found") from e
    try:
        items = TypeAdapter(list[EditItem]).validate_json(text)
    except ValidationError as e:
        first = e.errors()[0]
        where = "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in first["loc"])
        raise UsageError(f"--items{where}: {first['msg']}", f"--items takes {ITEMS_EXAMPLE}") from e
    if not items:
        raise UsageError("--items lists no images", f"--items takes {ITEMS_EXAMPLE}")
    return items


def edit_requests(a: argparse.Namespace) -> list[tuple[str, dict[str, Any] | None, list[Any] | None]]:
    """What to edit: each image with its adjustments and raw edits."""
    from art_mcp.schema import RawEdit

    if a.items is not None:
        if a.paths or a.all or a.raw or a.adjust is not None:
            raise UsageError(
                "--items names its images and their edits: give no PATH, --all, --set or --adjust with it",
                ["art-axi edit --items <file>", "a second `art-axi edit` for what every image shares"],
            )
        return [(item.path, item.adjustments, item.raw_edits) for item in read_items(a.items)]
    if not a.raw and a.adjust is None:
        raise UsageError(
            "nothing to change: give --set and/or --adjust, or --items",
            ["art-axi edit <path> --set Group/Key=value", "art-axi edit --items <file>  (a different edit per image)"],
        )
    adjustments = adjustments_arg(a.adjust)
    raw = [RawEdit(**r) for r in a.raw] or None
    return [(path, adjustments, raw) for path in a.paths]


def run_edit(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    from art_mcp.render import profile_ops

    requests = edit_requests(a)
    if a.full and len(requests) > 1:
        raise UsageError("--full goes with one image", "art-axi edit <path> --full ...")
    session = ctx.session()
    # One image at a time, each all-or-nothing: an image that fails is its own
    # error and the others still change, and every result lists its keys.
    results: list[tuple[str, dict[str, Any] | None, str | None]] = []
    for path, adjustments, raw in requests:
        try:
            before = call(lambda path=path: profile_before(session, path), path)
            result = call(
                lambda path=path, adjustments=adjustments, raw=raw: profile_ops.edit_profile(
                    session, path, adjustments, raw, a.full
                ),
                path,
            )
        except Failure as e:
            if len(requests) == 1:
                raise
            results.append((path, None, f"{e.code}: {e}"))
            continue
        out = prune(result)
        for name in ("changed", "implied"):
            if name in out:
                out[name] = rows(changes_table(out[name], before), ["key", "old", "new"])
        if not out.get("changed") and not out.get("implied") and not out.get("created"):
            out = {"edit": "no change (the values were already set)", **out}
        results.append((path, out, None))
    if len(requests) == 1:
        only = results[0][1] or {}
        return only if a.full else brief_changes(only, f"art-axi profile {shown(requests[0][0])}")
    done = [out for _, out, _ in results if out is not None]
    folder, label = image_labels([path for path, _, _ in requests])
    failures = [{"image": label[path], "error": error} for path, _, error in results if error]
    summary: dict[str, Any] = {"edited": f"{len(done)} of {len(results)}", **({"folder": folder} if folder else {})}
    if failures:
        summary["failed"] = rows(failures, ["image", "error"])
    if done and all(out == done[0] for out in done):
        # The same change to every image: said once.
        return brief_changes({**summary, **done[0]})
    edited = [{"image": label[path], **out} for path, out, _ in results if out is not None]
    for name in ("changed", "implied", "warnings"):
        shared = take_shared(edited, name)
        if shared:
            summary[f"{name}_in_every_image"] = shared
    return brief_changes({**summary, "images": edited})


def brief_changes(out: dict[str, Any], whole: str = "art-axi profile <path>") -> dict[str, Any]:
    """An edit's or preset's result with the values of its tables of changes
    cut to what reads across, and, if a list was cut, the command that prints it
    ``whole``. Last of all: what is the same in every image is told by the values themselves."""
    cut = False

    def tables(fields: dict[str, Any]) -> dict[str, Any]:
        nonlocal cut
        done = dict(fields)
        for name, table in fields.items():
            if name.startswith(("changed", "implied")) and isinstance(table, list):
                done[name], shorter = brief_rows(table)
                cut = cut or shorter
        return done

    out = tables(out)
    if "images" in out:
        out["images"] = [tables(image) for image in out["images"]]
    if cut:
        out.setdefault("help", [f"{whole}  (whole lists)"])
    return out


def take_shared(images: list[dict[str, Any]], name: str) -> list[Any]:
    """Take what every image has in its list ``name`` out of each one's, so that it is said once."""
    tables = [image.get(name, []) for image in images]
    shared = [row for row in tables[0] if all(row in table for table in tables)] if tables else []
    for image, table in zip(images, tables, strict=True):
        own = [row for row in table if row not in shared]
        if own:
            image[name] = own
        else:
            image.pop(name, None)
    return shared


def profile_before(session: Any, path: str) -> dict[str, dict[str, str]]:
    """A copy of the image's stored values, to show what an edit replaced."""
    with session.image(path) as wp:
        return {group: dict(entries) for group, entries in wp.changes.profile.items()}


def build_describe(p: Parser) -> None:
    p.add_argument("tool", nargs="?", metavar="TOOL", help="one adjustment's fields (default: list them all)")
    p.add_argument("--full", action="store_true", help="the tool's whole description, untruncated")


def run_describe(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    from art_mcp.schema import describe_adjustments

    description = describe_adjustments()
    if a.tool is None:
        tools = [
            {"name": name, "group": t.group, "fields": " ".join(t.fields)} for name, t in description.tools.items()
        ]
        return {
            "schema_ppversion": description.schema_ppversion,
            "tools": rows(tools, ["name", "group", "fields"]),
            "help": ["art-axi describe <tool>  (its fields, ranges and keys)", "art-axi edit <path> --adjust '<json>'"],
        }
    tool = description.tools.get(a.tool)
    if tool is None:
        raise Failure(f"no adjustment {a.tool!r}", f"valid: {', '.join(description.tools)}", "unknown_tool")
    fields = []
    for name, f in tool.fields.items():
        fields.append(
            {
                "name": name,
                "key": f"{f.group}/{f.key}",
                "type": f.type if not f.enum else "|".join(f.enum),
                "min": f.minimum,
                "max": f.maximum,
                "unit": f.unit,
                "art_default": f.default if toon.is_primitive(f.default) else json.dumps(f.default),
            }
        )
    out: dict[str, Any] = {
        "tool": a.tool,
        "group": tool.group,
        "description": truncated(tool.description, a.full),
        "fields": rows(fields, ["name", "key", "type", "min", "max", "unit", "art_default"]),
        "note": "art_default is ART's built-in value; an image starts from its processing profile, which can "
        "differ (art-axi profile <path> --all shows it)",
    }
    if len(tool.description) > TRUNCATE and not a.full:
        out["help"] = [f"art-axi describe {a.tool} --full"]
    return out


def profile_changes(before: dict[str, dict[str, str]], after: dict[str, dict[str, str]]) -> list[dict[str, Any]]:
    """Every stored value that differs between two copies of a profile, as rows
    `Group/Key, old, new` (null: absent); [Version] is left out."""
    table = []
    for group in [*after, *(g for g in before if g not in after)]:
        if group == "Version":
            continue
        old, new = before.get(group, {}), after.get(group, {})
        for key in [*new, *(k for k in old if k not in new)]:
            if old.get(key) != new.get(key):
                table.append({"key": f"{group}/{key}", "old": as_number(old.get(key)), "new": as_number(new.get(key))})
    return table


def build_preset(p: Parser) -> None:
    add_paths(p, "open images to lay the preset over")
    p.add_argument("--profile", required=True, metavar="ARP", help="the preset: an .arp, partial or complete")
    p.add_argument(
        "--exclude", action="append", default=[], metavar="GROUP[/KEY]",
        help="leave this [Group] or Group/Key of the preset out, so the frames keep theirs (repeatable)",
    )  # fmt: skip


def run_preset(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    """Lay an .arp over the working profiles: its keys win, every other value
    (crop, earlier edits) stays; the changes count as the agent's, like edit's."""
    from art_mcp.render import preset_ops

    session = ctx.session()
    before = {path: call(lambda path=path: profile_before(session, path), path) for path in a.paths}
    result = call(
        lambda: preset_ops.apply_preset(session, a.paths, a.profile, a.exclude or None, on_progress=progress("preset")),
        a.paths[0],
    )
    folder, label = image_labels(a.paths)
    done = [i for i in result.items if not i.error]
    failures = [{"image": label.get(i.path, i.path), "error": i.error} for i in result.items if i.error]
    out: dict[str, Any] = {
        "applied": f"{result.applied} of {len(result.items)}",
        "preset": shown(result.profile),
        **({"folder": folder} if folder else {}),
    }
    if result.excluded:
        out["excluded"] = result.excluded
    # What changed in each image, old -> new: what the preset lists and what
    # ART derives from it (e.g. spelling normalization).
    changes = {i.path: profile_changes(before[i.path], profile_before(session, i.path)) for i in done}
    tables = list(changes.values())
    if tables and all(t == tables[0] for t in tables):
        # The same change to every image: said once.
        out["changed"] = rows(tables[0], ["key", "old", "new"]) if tables[0] else "nothing (the values were set)"
    elif tables:
        out["images"] = [
            {"image": label.get(p, p), "changed": rows(t, ["key", "old", "new"])} for p, t in changes.items()
        ]
    if failures:
        out["failed"] = rows(failures, ["image", "error"])
    out["help"] = ["art-axi profile <path>  (the values now)", "art-axi sheet <folder>  (look at the frames)"]
    return brief_changes(out)
