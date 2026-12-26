"""Print stock importer: DiVERE curve axis and the built-in stock map."""

from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "film-negative" / "scripts" / "import_print_stock.py"
MANIFEST = ROOT.parents[1] / "data" / "print_stocks" / "manifest.json"
L = math.log10(65536.0)


@pytest.fixture(scope="module")
def ips():
    spec = importlib.util.spec_from_file_location("import_print_stock_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _divere_files(tmp_path: Path, points: list[list[float]]) -> tuple[str, str]:
    curve = tmp_path / "paper.json"
    curve.write_text(
        json.dumps(
            {
                "name": "Test Paper",
                "curves": {"RGB": [[0.0, 0.0], [1.0, 1.0]], "R": points, "G": points, "B": points},
            }
        ),
        encoding="utf-8",
    )
    cs = tmp_path / "cs.json"
    cs.write_text(
        json.dumps(
            {
                "name": "TestPrimaries",
                "primaries": {"R": [0.66, 0.32], "G": [0.26, 0.67], "B": [0.15, 0.05]},
                "white_point": [0.32168, 0.33767],
            }
        ),
        encoding="utf-8",
    )
    return str(curve), str(cs)


def _paper_points(gamma: float) -> list[list[float]]:
    """A paper whose density falls `gamma` per unit of log exposure, as DiVERE stores it."""
    xs = np.linspace(0.5, 0.75, 6)
    return [[0.0, 0.5]] + [[float(x), float(0.5 + gamma * (x - 0.5))] for x in xs] + [[1.0, 0.5 + gamma * 0.25]]


def test_divere_abscissa_is_paper_log_exposure(ips, tmp_path):
    gamma = 2.0
    stock, _ = ips.import_from_divere(*_divere_files(tmp_path, _paper_points(gamma)))
    knots = np.asarray(stock["curves"][0]["knots"])
    span = L * gamma * 0.25
    inside = (knots[:, 1] > 0.2 * span) & (knots[:, 1] < 0.8 * span)
    slope = np.polyfit(knots[inside, 0], knots[inside, 1], 1)[0]
    assert slope == pytest.approx(gamma, rel=1e-3)


def test_divere_point_order_does_not_matter(ips, tmp_path):
    pts = _paper_points(2.0)
    up = tmp_path / "up"
    down = tmp_path / "down"
    up.mkdir()
    down.mkdir()
    a, _ = ips.import_from_divere(*_divere_files(up, pts))
    b, _ = ips.import_from_divere(*_divere_files(down, pts[::-1]))
    assert a["curves"] == b["curves"]


def test_every_built_in_stock_has_an_importer_entry(ips):
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    mapped = {entry["id"]: entry["name"] for entry in ips.KNOWN_SPEKTRAFILM_MAP.values()}
    for stock in manifest["stocks"]:
        assert mapped.get(stock["id"]) == stock["name"], stock["id"]
