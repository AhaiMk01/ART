"""The Render server: open images and render previews headlessly via in-process libART.

Edits live in a per-image *working profile* held in memory, seeded from the
image's sidecar (or ART's default profile) and never written back by renders.

This module only wires things up: ``RenderSession`` (session.py) holds the
state and the shared operations, and each feature module registers its tools
against it.
"""

import argparse
import os
import sys
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from art_mcp import artdir, calllog
from art_mcp.backend import ArtBackend, LibArtBackend
from art_mcp.compactschema import CompactToolSchemas
from art_mcp.metadata import Exiftool
from art_mcp.preview import PreviewFolder, default_root, sweep_stale
from art_mcp.render import (
    export_tools,
    metadata_tools,
    preset_tools,
    preview_tools,
    profile_tools,
    sampling_tools,
    save_tools,
    sheet_tools,
)
from art_mcp.render.session import RenderSession


def build_server(
    backend: ArtBackend,
    config_dir: Path,
    previews: PreviewFolder,
    *,
    exiftool: Exiftool | None = None,
    inline_previews: bool = False,
    open_editor_files: Callable[[], Sequence[str]] | None = None,
) -> MCPServer:
    session = RenderSession(
        backend,
        config_dir,
        previews,
        exiftool,
        inline_previews,
        open_editor_files=open_editor_files,
    )

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[None]:
        try:
            yield
        finally:
            session.close()
            previews.remove()

    server = MCPServer(
        "art-render",
        instructions=(
            "Process raw images with ART without its editor. Call open_image "
            "first; render_preview returns a JPEG path to open and look at. To look at several "
            "frames at once, contact_sheet(record=false) renders them into one image."
        ),
        lifespan=lifespan,
    )
    for feature in (
        profile_tools, preset_tools, preview_tools, export_tools, save_tools, metadata_tools, sampling_tools,
        sheet_tools,
    ):
        feature.register(server, session)
    calllog.install(server)
    server.middleware.append(CompactToolSchemas())
    return server


def main() -> None:
    parser = argparse.ArgumentParser(prog="art-mcp-render", description=__doc__)
    parser.add_argument("--art-dir", help="folder holding ART / libART (default: ART_DIR, PATH, newest install)")
    parser.add_argument("--library", help="path to libART shared library (default: ART_LIBRARY or discovered)")
    parser.add_argument("--data-dir", help="path to ART data directory (default: ART_DATA_DIR or discovered)")
    parser.add_argument("--workers", type=int, default=2, help="concurrent in-process libART engines (default 2)")
    parser.add_argument(
        "--inline-previews",
        action="store_true",
        help="return preview images inline (base64) as well as by path; "
        "render_preview's `inline` argument overrides this per call",
    )
    args = parser.parse_args()

    program_files = artdir.windows_install_root(os.environ)
    folder = artdir.find_art_dir(args.art_dir, os.environ, program_files)
    env = dict(os.environ)
    if args.library:
        env["ART_LIBRARY"] = args.library
    if args.data_dir:
        env["ART_DATA_DIR"] = args.data_dir
    try:
        backend = LibArtBackend.from_art_dir(args.art_dir, env=env, max_workers=args.workers)
    except FileNotFoundError as e:
        sys.exit(f"art-mcp-render: {e}")

    sweep_stale()
    exiftool_path = artdir.locate_exiftool(folder, os.environ, program_files)
    server = build_server(
        backend,
        backend.config_dir or artdir.user_config_dir(os.environ, art_dir=folder),
        PreviewFolder(default_root()),
        exiftool=Exiftool((str(exiftool_path),)) if exiftool_path else None,
        inline_previews=args.inline_previews,
    )
    server.run()
