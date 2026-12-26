"""Print Projection stock discovery and validation commands: ``stocks`` and
``validate-stock``."""

import argparse
import json
import shlex
from typing import Any

from art_mcp.axi.core import Context, Parser, call
from art_mcp.axi.output import prune, rows, shown


def build_stocks(p: Parser) -> None:
    del p


def run_stocks(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    from art_mcp.render import print_stock_ops

    del a
    session = ctx.session()
    result = call(lambda: print_stock_ops.list_print_stocks(session))
    stock_list = result.get("stocks", [])
    table: list[dict[str, Any]] = []
    for entry in stock_list:
        if not isinstance(entry, dict):
            continue
        row: dict[str, Any] = {}
        for key, value in entry.items():
            if isinstance(value, list):
                row[key] = "|".join(str(v) for v in value)
            elif value is not None:
                row[key] = value
        table.append(row)
    out: dict[str, Any] = {}
    if table:
        columns = list(dict.fromkeys(k for row in table for k in row))
        out["stocks"] = rows(table, columns)
    else:
        out["stocks"] = []
    out["help"] = [
        'art-axi edit <path> --adjust \'{"print_projection":{"enabled":true,"target":"kodak_2383_v1"}}\'',
        "art-axi validate-stock <stock.json>",
    ]
    return out


def build_validate_stock(p: Parser) -> None:
    p.add_argument("path", metavar="JSON", help="path to a custom art.print-stock v1 JSON file")
    p.add_argument("--image", metavar="PATH", help="open image whose folder authorizes sibling stocks")


def run_validate_stock(ctx: Context, a: argparse.Namespace) -> dict[str, Any]:
    from art_mcp.render import print_stock_ops

    session = ctx.session()
    result = call(lambda: print_stock_ops.validate_print_stock(session, a.path, image=a.image), a.path)
    out = prune(dict(result))
    out["path"] = shown(a.path)
    if out.get("valid") and out.get("sha256"):
        payload = json.dumps(
            {
                "print_projection": {
                    "enabled": True,
                    "target": "custom",
                    "stock_uri": shown(a.path),
                    "stock_sha256": out["sha256"],
                }
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        out["help"] = [f"art-axi edit <image> --adjust {shlex.quote(payload)}"]
    return out
