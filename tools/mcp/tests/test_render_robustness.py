"""The Render server against a slow, timing-out or failing backend."""

import threading
import time

import anyio
import pytest
from fake_backend import FakeArtBackend
from mcp.client.client import Client

from art_mcp.backend import BackendCommandError, BackendTimeout
from art_mcp.preview import PreviewFolder
from art_mcp.render import save_ops
from art_mcp.render.server import build_server

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def image(tmp_path):
    img = tmp_path / "photos" / "IMG_1.ARW"
    img.parent.mkdir()
    img.write_bytes(b"raw")
    return img


@pytest.fixture
def backend():
    return FakeArtBackend()


@pytest.fixture
def server(tmp_path, backend):
    config = tmp_path / "config"
    config.mkdir()
    return build_server(backend, config, PreviewFolder(tmp_path / "previews"), open_editor_files=lambda: [])


def error_text(result):
    return result.content[0].text.split("Error executing tool ")[-1].split(": ", 1)[-1]


async def test_a_hung_render_is_reported_as_timeout(server, backend, image):
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        backend.fail_verbs["preview"] = BackendTimeout("timeout while rendering the preview")
        result = await client.call_tool("render_preview", {"path": str(image)})

    assert result.is_error
    assert error_text(result).startswith("timeout")


async def test_a_save_waiting_for_a_render_does_not_stall_the_server(server, backend, image, monkeypatch):
    # save_sidecar takes the image's lock, which a render holds; waiting for it must leave the event
    # loop (pings, other calls) running.
    monkeypatch.setattr(save_ops, "check_not_in_editor", lambda session, path: None)
    started = threading.Event()
    gaps: list[float] = []

    def slow_preview(verb, args, handle):
        if verb == "preview":
            started.set()
            time.sleep(0.5)
        return None

    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        backend.on_call = slow_preview

        async def render():
            result = await client.call_tool("render_preview", {"path": str(image)})
            assert not result.is_error, result.content

        async def tick():
            while True:
                before = time.monotonic()
                await anyio.sleep(0.02)
                gaps.append(time.monotonic() - before)

        async def save():
            with anyio.fail_after(10):
                while not started.is_set():
                    await anyio.sleep(0.01)
            async with anyio.create_task_group() as ticking:
                ticking.start_soon(tick)
                result = await client.call_tool("save_sidecar", {"path": str(image)})
                ticking.cancel_scope.cancel()
            assert not result.is_error, result.content

        async with anyio.create_task_group() as tg:
            tg.start_soon(render)
            tg.start_soon(save)

    assert gaps and max(gaps) < 0.3, f"the event loop ran at these intervals: {gaps}"


async def test_a_skipped_output_is_render_failed(server, backend, image):
    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        backend.skip_output = True
        result = await client.call_tool("render_preview", {"path": str(image)})

    assert result.is_error
    assert error_text(result).startswith("render_failed")
    assert "no preview" in error_text(result)


async def test_a_failing_backend_explains_its_error(server, backend, image):
    backend.fail_verbs["open"] = BackendCommandError("open", "cannot load the image")
    async with Client(server) as client:
        result = await client.call_tool("open_image", {"path": str(image)})

    assert result.is_error
    assert error_text(result).startswith("render_failed")
    assert "cannot load" in error_text(result)


EDITS = [
    {"group": "Exposure", "key": "Compensation", "value": "1.5"},
    {"group": "Exposure", "key": "Black", "value": "0.5"},
]


async def test_an_edit_during_a_render_waits_and_never_shows_half_of_itself(server, backend, image):
    done: dict[str, float] = {}
    rendered_paths: list[str] = []
    started = threading.Event()

    def slow_preview(verb, args, handle):
        if verb == "preview":
            started.set()
            time.sleep(0.3)
        return None

    async with Client(server) as client:
        await client.call_tool("open_image", {"path": str(image)})
        backend.on_call = slow_preview

        async def render():
            result = await client.call_tool("render_preview", {"path": str(image)})
            assert not result.is_error, result.content
            done["render"] = time.monotonic()
            rendered_paths.append(result.structured_content["path"])

        async def edit():
            with anyio.fail_after(10):
                while not started.is_set():
                    await anyio.sleep(0.01)
            result = await client.call_tool("edit_profile", {"path": str(image), "raw_edits": EDITS})
            assert not result.is_error, result.content
            done["edit"] = time.monotonic()

        async with anyio.create_task_group() as tg:
            tg.start_soon(render)
            tg.start_soon(edit)

        backend.on_call = None
        after = await client.call_tool("render_preview", {"path": str(image)})
        rendered_paths.append(after.structured_content["path"])

    assert done["edit"] >= done["render"]
    during = backend.preview_profiles[rendered_paths[0]]["Exposure"]
    later = backend.preview_profiles[rendered_paths[1]]["Exposure"]
    assert during["Compensation"] == "0" and during["Black"] == "0"
    assert later["Compensation"] == "1.5" and later["Black"] == "0.5"
