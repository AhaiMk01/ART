"""Print Projection stock discovery and validation operations:
``list_print_stocks`` and ``validate_print_stock``."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from art_mcp.render.errors import RenderError, render_error
from art_mcp.render.session import RenderSession

UNSUPPORTED_STOCKS = "needs an ART build with Print Projection support (list-print-stocks / validate-print-stock)"


def _is_unc_or_device_path(raw: str) -> bool:
    """True for UNC/network shares, Windows device namespaces, or remote file URIs."""
    if not raw or "\x00" in raw:
        return True
    if raw.startswith(("\\\\", "//")):
        return True
    lower = raw.lower()
    if lower.startswith("file://") and not lower.startswith("file:///"):
        return True
    return False


def _canonical_dir(candidate: Path) -> Path | None:
    raw = str(candidate)
    if _is_unc_or_device_path(raw):
        return None
    try:
        resolved = Path(os.path.realpath(raw))
    except OSError:
        return None
    if _is_unc_or_device_path(str(resolved)):
        return None
    return resolved


def authorized_print_stock_roots(
    session: RenderSession, *, active_image: Path | None = None
) -> list[Path]:
    """Authorized local root directories for custom print-stock validation,
    aligned with C++ ``buildPrintStockAccessPolicy``: built-in ``print_stocks``
    dirs, the specific active image's directory (when deterministically known),
    and ``ART_PRINT_STOCK_ROOTS``."""
    candidates: list[Path] = []

    for entry in os.environ.get("ART_PRINT_STOCK_ROOTS", "").split(os.pathsep):
        if entry.strip():
            candidates.append(Path(entry.strip()))

    if os.environ.get("ART_PRINT_STOCKS_DIR", "").strip():
        candidates.append(Path(os.environ["ART_PRINT_STOCKS_DIR"].strip()))

    data_dir = getattr(session.backend, "data_dir", None)
    if data_dir is not None:
        candidates.append(Path(data_dir) / "print_stocks")
    if os.environ.get("ART_DATA_DIR", "").strip():
        candidates.append(Path(os.environ["ART_DATA_DIR"].strip()) / "print_stocks")

    if active_image is not None:
        candidates.append(active_image.parent)

    roots: list[Path] = []
    seen: set[str] = set()
    for cand in candidates:
        canon = _canonical_dir(cand)
        if canon is None:
            continue
        key = os.path.normcase(str(canon))
        if key not in seen:
            seen.add(key)
            roots.append(canon)
    return roots


def _attached_stock_files(session: RenderSession) -> list[Path]:
    """Canonical exact-file grants from ``session.attached_stock_files`` and
    ``ART_PRINT_STOCK_ATTACHED`` (never widened to parent directories)."""
    files: list[Path] = []
    seen: set[str] = set()
    entries: list[str] = [str(p) for p in getattr(session, "attached_stock_files", ())]
    for item in os.environ.get("ART_PRINT_STOCK_ATTACHED", "").split(os.pathsep):
        if item.strip():
            entries.append(item.strip())
    for raw in entries:
        if _is_unc_or_device_path(raw):
            continue
        try:
            canon = Path(os.path.realpath(raw, strict=True))
        except OSError:
            continue
        if _is_unc_or_device_path(str(canon)):
            continue
        key = os.path.normcase(str(canon))
        if key not in seen:
            seen.add(key)
            files.append(canon)
    return files


def _attached_stock_keys(session: RenderSession) -> set[str]:
    return {os.path.normcase(str(p)) for p in _attached_stock_files(session)}


def _resolve_active_image(session: RenderSession, image: str | None) -> Path | None:
    """Resolve deterministic image context for ``validate_print_stock``.

    When ``image`` is given it must be an open image in ``session.store``.
    When omitted, uses the sole open image if exactly one is open; otherwise
    returns ``None`` rather than guessing an arbitrary pooled engine slot.
    """
    if image is not None:
        if not isinstance(image, str) or not image.strip():
            raise render_error("out_of_range", "image path must be a non-empty local file path")
        if _is_unc_or_device_path(image):
            raise render_error("out_of_range", f"access denied: UNC/network/device image path is not allowed: {image}")
        resolved = Path(image).resolve()
        wp = session.store.get(resolved)
        if wp is None:
            raise render_error("not_open", f"{image} is not open; call open_image first")
        return wp.image
    opened = session.store.all()
    if len(opened) == 1:
        return opened[0].image
    return None


def _is_within_root(target: Path, root: Path) -> bool:
    t = os.path.normcase(str(target))
    r = os.path.normcase(str(root))
    try:
        return os.path.commonpath([t, r]) == r
    except ValueError:
        return False


def validate_stock_access(
    session: RenderSession, path: str, *, active_image: Path | None = None
) -> Path:
    """Enforce canonical local regular-file access boundary BEFORE stat/open
    or forwarding to the backend: reject UNC/network/device paths, non-regular
    files, and files outside authorized roots (unless explicitly attached)."""
    if not isinstance(path, str) or not path.strip():
        raise render_error("out_of_range", "print stock path must be a non-empty local file path")
    if "\x00" in path:
        raise render_error("out_of_range", "print stock path must not contain NUL bytes")
    if _is_unc_or_device_path(path):
        raise render_error("out_of_range", f"access denied: UNC/network/device print stock path is not allowed: {path}")

    # Inspect symlink target before following so a local symlink to a UNC share
    # is rejected without triggering network I/O.
    try:
        if os.path.islink(path):
            link_target = os.readlink(path)
            if _is_unc_or_device_path(link_target):
                raise render_error(
                    "out_of_range",
                    f"access denied: print stock symlink target is a disallowed UNC/network path: {path}",
                )
    except OSError:
        pass

    try:
        canonical = Path(os.path.realpath(path, strict=True))
    except FileNotFoundError as e:
        raise render_error("not_found", f"print stock file {path} does not exist") from e
    except OSError as e:
        raise render_error("out_of_range", f"cannot resolve print stock path {path}: {e}") from e

    if _is_unc_or_device_path(str(canonical)):
        raise render_error(
            "out_of_range",
            f"access denied: canonical print stock path is a disallowed UNC/network path: {canonical}",
        )

    try:
        st = os.stat(canonical)
    except FileNotFoundError as e:
        raise render_error("not_found", f"print stock file {canonical} does not exist") from e
    except OSError as e:
        raise render_error("out_of_range", f"cannot stat print stock path {canonical}: {e}") from e

    if not stat.S_ISREG(st.st_mode):
        raise render_error("out_of_range", f"print stock path {canonical} is not a regular file")

    canon_key = os.path.normcase(str(canonical))
    if canon_key not in _attached_stock_keys(session):
        roots = authorized_print_stock_roots(session, active_image=active_image)
        if not any(_is_within_root(canonical, root) for root in roots):
            raise render_error(
                "out_of_range",
                f"access denied: print stock path {canonical} is outside authorized roots "
                "(set ART_PRINT_STOCK_ROOTS, attach the file, or pass image for an open image's folder)",
            )
    return canonical


def list_print_stocks(session: RenderSession) -> dict[str, Any]:
    """List built-in Print Projection stocks reported by ART (derived spectral stocks + agx_neutral_v1)."""
    with session.backend.session() as eng:
        try:
            reply = session.run_on(eng, "list-print-stocks")
        except RenderError as e:
            if e.code == "unsupported":
                raise render_error("unsupported", UNSUPPORTED_STOCKS) from e
            raise
    if isinstance(reply, dict) and isinstance(reply.get("stocks"), list):
        return reply
    if isinstance(reply, dict) and isinstance(reply.get("result"), list):
        return {"stocks": reply["result"]}
    raise render_error("render_failed", f"unexpected list-print-stocks reply: {reply!r:.300}")


def validate_print_stock(
    session: RenderSession, path: str, image: str | None = None
) -> dict[str, Any]:
    """Validate a custom ``art.print-stock`` v1 JSON file via ART and return its
    metadata and SHA-256 digest."""
    active_image = _resolve_active_image(session, image)
    stock_path = validate_stock_access(session, path, active_image=active_image)
    cmd_args: list[str] = [str(stock_path)]
    if active_image is not None:
        cmd_args += ["--image", str(active_image)]
    for attached in _attached_stock_files(session):
        cmd_args += ["--attach", str(attached)]
    with session.backend.session(active_image) as eng:
        try:
            reply = session.run_on(eng, "validate-print-stock", *cmd_args)
        except RenderError as e:
            if e.code == "unsupported":
                raise render_error("unsupported", UNSUPPORTED_STOCKS) from e
            raise
    if not isinstance(reply, dict):
        raise render_error("render_failed", f"unexpected validate-print-stock reply: {reply!r:.300}")
    return reply
