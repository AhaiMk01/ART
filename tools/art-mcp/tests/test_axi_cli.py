import io
import json
import re
import sys
from pathlib import Path

import pytest
from fake_backend import DEFAULT_PROFILE, FakeArtBackend

from art_mcp.axi import cli, core
from art_mcp.axi.state import DiskStore, FileImageLocks, StatePreviews
from art_mcp.render.session import RenderSession


@pytest.fixture
def backend():
    return FakeArtBackend()


@pytest.fixture
def image(tmp_path):
    img = tmp_path / "photos" / "IMG_1.ARW"
    img.parent.mkdir()
    img.write_bytes(b"raw")
    return img


@pytest.fixture
def axi(tmp_path, monkeypatch, capsys, backend):
    """Runs `art-axi <args>` against the fake backend, each run a fresh session
    over one state folder (as separate processes would be)."""
    home = tmp_path / "state"
    monkeypatch.setenv("ART_AXI_HOME", str(home))
    config = tmp_path / "config"
    config.mkdir()

    def factory(ctx):
        return RenderSession(
            backend, config, StatePreviews(ctx.home / "previews"),
            inline_previews=False,
            store=DiskStore(ctx.home), locks=FileImageLocks(ctx.home / "locks"),
            open_editor_files=lambda: [],
        )  # fmt: skip

    def run(*args):
        code = cli.run([str(a) for a in args], factory)
        return code, capsys.readouterr().out

    return run


def test_home_with_nothing_open_says_so(axi):
    code, out = axi()

    assert code == 0
    assert "images: 0 open" in out
    assert "description:" in out and "art-axi open <path>" in out


def test_open_persists_between_runs(axi, image):
    code, out = axi("open", image)
    assert code == 0, out
    assert "from: default" in out

    code, out = axi()
    assert "images[1]{path,edits}:" in out
    assert image.as_posix().split("/")[-1] in out and "\\" not in out


def test_edit_in_one_run_is_seen_by_the_next(axi, image):
    axi("open", image)
    code, out = axi("edit", image, "--set", "Exposure/Compensation=1.5")
    assert code == 0, out
    assert "Compensation" in out

    code, out = axi("profile", image, "--groups", "Exposure")
    assert code == 0, out
    assert "unsaved_edits: 1" in out
    assert '"1.5"' in out or "1.5" in out


def test_same_value_again_is_a_no_op(axi, image):
    axi("open", image)
    axi("edit", image, "--set", "Exposure/Compensation=1.5")
    code, out = axi("edit", image, "--set", "Exposure/Compensation=1.5")

    assert code == 0
    assert "no change" in out


def test_not_open_is_an_error_with_the_fix(axi, image):
    code, out = axi("preview", image)

    assert code == 1
    assert "code: not_open" in out
    assert "call `art-axi open` first" in out
    assert f"art-axi open {image}" in out.replace('"', "").replace("\\\\", "\\")


def test_unknown_flag_lists_the_valid_ones(axi, image):
    code, out = axi("preview", image, "--siz", "100")

    assert code == 2
    assert "unknown flag --siz for `preview`" in out
    assert "--size" in out


def test_renamed_flag_points_at_its_replacement(axi, image):
    code, out = axi("preview", image, "--max-size", "100")

    assert code == 2
    assert "use --size" in out


def test_unknown_command(axi):
    code, out = axi("frobnicate")

    assert code == 2
    assert "unknown command frobnicate" in out


def test_preview_file_outlives_the_run(axi, image, tmp_path):
    axi("open", image)
    code, out = axi("preview", image, "--size", "64")

    assert code == 0, out
    line = next(line for line in out.splitlines() if line.strip().startswith("file:"))
    jpeg = Path(line.split(":", 1)[1].strip().strip('"'))
    assert jpeg.is_file() and jpeg.parent == tmp_path / "state" / "previews"
    assert jpeg.name.startswith("IMG_1.ARW-")


def test_save_takes_several_images(axi, tmp_path):
    images = []
    for name in ("A.ARW", "B.ARW"):
        img = tmp_path / name
        img.write_bytes(b"raw")
        images.append(img)
    axi("open", *images)
    axi("edit", *images, "--set", "Exposure/Compensation=1")
    code, out = axi("save", *images)

    assert code == 0, out
    assert "saved: 2 of 2" in out
    assert all(img.with_name(img.name + ".arp").is_file() for img in images)


def test_extra_argument_error_shows_the_usage(axi, image):
    code, out = axi("profile", image, image)

    assert code == 2
    assert "art-axi profile [-h]" in out


def test_sample_rows_carry_the_size(axi, image):
    axi("open", image)
    code, out = axi("sample", image, "--spot", "100,100,16", "--spot", "200,200")

    assert code == 0, out
    assert "\nsize:" not in out
    assert "100,100,16," in out and "200,200,32," in out


def test_export_creates_its_folder(axi, image, tmp_path):
    axi("open", image)
    target = tmp_path / "new" / "deeper" / "out.jpg"
    code, out = axi("export", image, "--out", target)

    assert code == 0, out
    assert target.is_file()


def test_top_help_has_every_usage(axi):
    code, out = axi("--help")

    assert code == 0
    assert "workflow:" in out and "art-axi sample [-h] --spot" in out


def test_close_is_idempotent(axi, image):
    axi("open", image)
    _, first = axi("close", image)
    _, second = axi("close", image)

    assert "closed: 1 of 1" in first
    assert "closed: 0 of 1" in second and "IMG_1.ARW (no-op)" in second


def test_edit_needs_something_to_change(axi, image):
    code, out = axi("edit", image)

    assert code == 2
    assert "nothing to change" in out


def test_help_is_per_command(axi):
    code, out = axi("sample", "--help")

    assert code == 0
    assert "--spot" in out and "examples:" in out
    assert "--on-conflict" not in out


def test_describe_lists_tools(axi):
    code, out = axi("describe")

    assert code == 0
    assert "tools[" in out and "{name,group,fields}:" in out


def test_version_fast_path(capsys, monkeypatch):
    from art_mcp.axi import main

    monkeypatch.setattr(sys, "argv", ["art-axi", "--version"])
    main.main()

    assert capsys.readouterr().out.strip()


def test_messages_use_the_cli_names():
    assert core.in_cli_terms("x is not open; call open_image first") == "x is not open; call `art-axi open` first"
    assert core.in_cli_terms("y already exists; pass overwrite=true to replace it") == (
        "y already exists; pass --overwrite to replace it"
    )


def two_images(tmp_path):
    images = []
    for name in ("A.ARW", "B.ARW"):
        img = tmp_path / name
        img.write_bytes(b"raw")
        images.append(img)
    return images


def test_edit_of_several_images_says_what_changed(axi, tmp_path):
    images = two_images(tmp_path)
    axi("open", *images)
    code, out = axi("edit", *images, "--set", "Exposure/Compensation=1.5")

    assert code == 0, out
    # The same change to both: listed once, old and new value as numbers.
    assert out.count("Exposure/Compensation,0,1.5") == 1
    assert "edited: 2 of 2" in out


def test_edit_of_several_images_with_one_failing(axi, tmp_path):
    images = two_images(tmp_path)
    axi("open", images[0])
    code, out = axi("edit", *images, "--set", "Exposure/Compensation=1.5")

    assert code == 1, out  # some images failed
    assert "edited: 1 of 2" in out and "failed[1]{image,error}:" in out and "not_open" in out
    assert "Exposure/Compensation,0,1.5" in out


def items_file(tmp_path, items):
    file = tmp_path / "items.json"
    file.write_text(items if isinstance(items, str) else json.dumps(items), encoding="utf-8")
    return file


def compensation(axi, image):
    return re.search(r"Exposure/Compensation,([^,\n]+)", axi("profile", image)[1])


def test_edit_items_gives_each_image_its_own_edit(axi, tmp_path):
    a, b = two_images(tmp_path)
    axi("open", a, b)
    items = [
        {"path": str(a), "adjustments": {"exposure": {"compensation": 0.5, "black": 0.1}}},
        {"path": str(b), "adjustments": {"exposure": {"compensation": 1.5}},
         "raw_edits": [{"group": "Exposure", "key": "Black", "value": "0.1"}]},
    ]  # fmt: skip
    code, out = axi("edit", "--items", items_file(tmp_path, items))

    assert code == 0, out
    assert "edited: 2 of 2" in out
    # What both got is said once, each image's own under its name.
    assert out.count("Exposure/Black") == 1 and "changed_in_every_image" in out
    of_a, of_b = out[out.index("image: A.ARW"):].split("image: B.ARW")
    assert "Exposure/Compensation,0,0.5" in of_a and "Exposure/Compensation,0,1.5" in of_b
    assert compensation(axi, a)[1] == "0.5" and compensation(axi, b)[1] == "1.5"


CURVE = ";".join(str(i / 7) for i in range(28)) + ";"


@pytest.fixture
def curved(tmp_path):
    """Two images whose profile has a tone curve."""
    images = two_images(tmp_path)
    for img in images:
        Path(f"{img}.arp").write_text(DEFAULT_PROFILE + "\n[ToneCurve]\nEnabled=true\nCurve=0;\n", encoding="utf-8")
    return images


def test_edit_shows_a_long_list_by_its_ends_and_stores_it_whole(axi, curved, tmp_path):
    a, b = curved
    axi("open", a, b)
    items = [
        {"path": str(p), "raw_edits": [
            {"group": "ToneCurve", "key": "Curve", "value": f"{first};{CURVE}"},
            {"group": "Exposure", "key": "Compensation", "value": f"{first}.12345678901"},
        ]}
        for p, first in ((a, 1), (b, 2))
    ]  # fmt: skip
    code, out = axi("edit", "--items", items_file(tmp_path, items))

    assert code == 0, out
    assert "1;0;...;3.714286;3.857143 (29 values)" in out and "2;0;...;3.714286;3.857143 (29 values)" in out
    assert "1.123457" in out and "1.12345678" not in out
    assert "art-axi profile <path>" in out
    assert f"1;{CURVE}" in axi("profile", a, "--all")[1]


def test_lists_that_only_differ_in_the_middle_are_not_called_the_same(axi, curved, tmp_path):
    a, b = curved
    axi("open", a, b)
    items = [
        {"path": str(p), "raw_edits": [
            {"group": "ToneCurve", "key": "Curve", "value": CURVE.replace("2.0;", f"{middle};")}]}
        for p, middle in ((a, 2.1), (b, 2.2))
    ]  # fmt: skip
    code, out = axi("edit", "--items", items_file(tmp_path, items))

    assert code == 0, out
    assert "in_every_image" not in out and out.count("(28 values)") == 2


def test_edit_full_prints_one_image_s_list_whole(axi, curved):
    image = curved[0]
    axi("open", image)
    _, brief = axi("edit", image, "--set", f"ToneCurve/Curve={CURVE}")
    axi("reset", image)
    _, full = axi("edit", image, "--set", f"ToneCurve/Curve={CURVE}", "--full")

    assert "(28 values)" in brief and "3.142857142857143" not in brief
    assert "3.142857142857143" in full and "(28 values)" not in full


def test_a_warning_every_image_gets_is_said_once(axi, curved, tmp_path):
    a, b = curved
    axi("open", a, b)
    items = [
        {"path": str(p), "adjustments": {"exposure": {"compensation": v}, "print_projection": {"enabled": True}}}
        for p, v in ((a, 0.5), (b, 1.5))
    ]
    code, out = axi("edit", "--items", items_file(tmp_path, items))

    assert code == 0, out
    assert out.count("suppresses active competing") == 1 and "warnings_in_every_image" in out


def test_edit_items_reads_stdin(axi, image, monkeypatch):
    axi("open", image)
    items = [{"path": str(image), "adjustments": {"exposure": {"compensation": 0.5}}}]
    monkeypatch.setattr(sys, "stdin", io.StringIO("\ufeff" + json.dumps(items)))
    code, out = axi("edit", "--items", "-")

    assert code == 0, out
    assert "Exposure/Compensation,0,0.5" in out


def test_edit_items_applies_two_edits_of_one_image_in_order(axi, image, tmp_path):
    axi("open", image)
    items = [{"path": str(image), "adjustments": {"exposure": {"compensation": v}}} for v in (0.5, 1.5)]
    code, out = axi("edit", "--items", items_file(tmp_path, items))

    assert code == 0, out
    assert "Exposure/Compensation,0,0.5" in out and "Exposure/Compensation,0.5,1.5" in out


def test_edit_items_with_one_failing_still_edits_the_others(axi, tmp_path):
    a, b = two_images(tmp_path)
    axi("open", a, b)
    items = [
        {"path": str(a), "adjustments": {"exposure": {"compensation": 999}}},
        {"path": str(b), "adjustments": {"exposure": {"compensation": 1.5}}},
    ]
    code, out = axi("edit", "--items", items_file(tmp_path, items))

    assert code == 1, out
    assert "edited: 1 of 2" in out and "A.ARW" in out and "out_of_range" in out
    assert compensation(axi, a) is None and compensation(axi, b)[1] == "1.5"


@pytest.mark.parametrize(
    ("items", "says"),
    [
        ("not json", "JSON"),
        ("[]", "no images"),
        ([{"adjustments": {}}], "--items[0].path"),
        ([{"path": "A.ARW", "set": {}}], "--items[0].set"),
    ],
)
def test_edit_items_refuses_a_list_it_cannot_read_before_changing_anything(axi, tmp_path, items, says):
    a, _ = two_images(tmp_path)
    axi("open", a)
    if isinstance(items, list) and items:
        items = [{"path": str(a), "adjustments": {"exposure": {"compensation": 1.5}}}] + items
        says = says.replace("[0]", "[1]")
    code, out = axi("edit", "--items", items_file(tmp_path, items))

    assert code == 2 and says in out
    assert compensation(axi, a) is None


def test_edit_items_stands_alone(axi, image, tmp_path):
    axi("open", image)
    file = items_file(tmp_path, [{"path": str(image), "adjustments": {"exposure": {"compensation": 0.5}}}])
    for more in ([image], ["--all"], ["--set", "Exposure/Black=0.1"], ["--adjust", "{}"]):
        code, out = axi("edit", "--items", file, *more)
        assert code == 2 and "--items names its images" in out
    assert compensation(axi, image) is None
    code, out = axi("edit", "--items", tmp_path / "gone.json")
    assert code == 1 and "cannot read --items" in out


def test_reset_says_what_it_discarded(axi, image):
    axi("open", image)
    axi("edit", image, "--set", "Exposure/Compensation=1.5", "--set", "Exposure/Black=0.1")
    code, out = axi("reset", image, "--to", "default")

    assert code == 0, out
    assert "discarded[2]{key,edited,now}:" in out
    assert "Exposure/Compensation,1.5,0" in out and "unsaved_edits: 0" in out


@pytest.fixture
def rendered_png(tmp_path, backend):
    """What the fake backend renders for stats: a real 8-bit PNG."""
    from PIL import Image

    png = tmp_path / "render.png"
    Image.new("RGB", (64, 48), (120, 130, 140)).save(png)
    backend.png_source = png


def test_stats_set_measures_without_storing(axi, image, rendered_png):
    axi("open", image)
    code, out = axi("stats", image, "--set", "Exposure/Compensation=2")
    assert code == 0, out

    _, profile = axi("profile", image, "--groups", "Exposure")
    assert "unsaved_edits: 0" in profile


def test_stats_sweep_measures_each_value(axi, image, rendered_png):
    axi("open", image)
    code, out = axi("stats", image, "--sweep", "Exposure/Compensation=0.5,1")

    assert code == 0, out
    assert "results[2]{value,clipped_high_r," in out
    assert "\n  0.5," in out and "\n  1," in out and "render:" in out
    _, profile = axi("profile", image, "--groups", "Exposure")
    assert "unsaved_edits: 0" in profile


def test_sweep_range(axi, image, rendered_png):
    axi("open", image)
    code, out = axi("stats", image, "--sweep", "Exposure/Compensation=0:0.3:0.1")

    assert code == 0, out
    assert "results[4]" in out
    assert all(f"\n  {v}," in out for v in ("0", "0.1", "0.2", "0.3"))


def test_sweep_range_too_long(axi, image):
    code, out = axi("stats", image, "--sweep", "Exposure/Compensation=0:10:0.1")

    assert code == 2
    assert "at most 50" in out


def test_profile_rows_carry_the_key_to_set(axi, image):
    axi("open", image)
    axi("edit", image, "--set", "Exposure/Compensation=0.5")
    code, out = axi("profile", image)

    assert code == 0, out
    assert "values[1]{key,stored,name,value}:" in out
    assert "Exposure/Compensation,0.5,exposure.compensation,0.5" in out


def test_paths_come_back_absolute(axi, image, monkeypatch):
    monkeypatch.chdir(image.parent)
    _, out = axi("open", image.name)

    assert f"path: {image.as_posix()}" in out.replace('"', "")


def test_sweep_of_several_images_is_one_row_per_value(axi, tmp_path, rendered_png):
    images = two_images(tmp_path)
    axi("open", *images)
    code, out = axi("stats", *images, "--sweep", "Exposure/Compensation=0.5,1")

    assert code == 0, out
    assert "results[2]{value,clipped_high_r," in out and "worst_high" in out
    assert "no_clipping_high[2]: 0.5,1" in out
    assert f"folder: {tmp_path.as_posix()}" in out.replace('"', "")


def test_stats_of_several_images_is_one_row_each(axi, tmp_path, rendered_png):
    images = two_images(tmp_path)
    axi("open", *images)
    code, out = axi("stats", *images)

    assert code == 0, out
    assert "images[2]{image,clipped_high_r," in out
    assert "\n  A.ARW," in out and "\n  B.ARW," in out
    assert "clipped_high: 0 of 2" in out


def test_edit_and_save_of_several_images_summarise(axi, tmp_path):
    images = two_images(tmp_path)
    axi("open", *images)
    _, edited = axi("edit", *images, "--set", "Exposure/Compensation=1")
    _, saved = axi("save", *images)

    assert "edited: 2 of 2" in edited and "A.ARW" not in edited
    assert "saved: 2 of 2" in saved and "written: 2" in saved


def test_export_of_several_images_into_a_folder(axi, tmp_path):
    images = two_images(tmp_path)
    axi("open", *images)
    out_dir = tmp_path / "out" / "jpg"
    code, out = axi("export", *images, "--out-dir", out_dir, "--quality", "85")

    assert code == 0, out
    assert "exported: 2 of 2" in out
    assert sorted(p.name for p in out_dir.iterdir()) == ["A.jpg", "B.jpg"]


def test_export_needs_out_or_out_dir(axi, image):
    code, out = axi("export", image)

    assert code == 2
    assert "--out-dir" in out


def test_sheet_of_open_images(axi, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_REAL_JPEG", "1")
    images = two_images(tmp_path)
    axi("open", *images)
    code, out = axi("sheet", *images)

    assert code == 0, out
    assert "frames[2]: A.ARW,B.ARW" in out
    sheet = next(line for line in out.splitlines() if line.startswith("sheet:")).split(":", 1)[1].strip().strip('"')
    assert Path(sheet).is_file()


def test_describe_shows_field_names_and_art_default(axi):
    _, listing = axi("describe")
    _, exposure = axi("describe", "exposure")

    assert "compensation" in listing
    assert "art_default" in exposure and "note:" in exposure


def test_all_means_every_open_image(axi, tmp_path):
    images = two_images(tmp_path)
    axi("open", *images)
    code, out = axi("edit", "--all", "--set", "Exposure/Compensation=1")

    assert code == 0, out
    assert "edited: 2 of 2" in out


def test_all_with_nothing_open(axi):
    code, out = axi("save", "--all")

    assert code == 1
    assert "no images are open" in out and "code: not_open" in out


def test_all_and_paths_together_is_usage(axi, image):
    code, out = axi("save", image, "--all")

    assert code == 2
    assert "not both" in out


def test_sidecars_among_the_paths_are_skipped(axi, tmp_path):
    images = two_images(tmp_path)
    axi("open", *images)
    axi("save", *images)
    globbed = sorted(tmp_path.glob("*.ARW*"))
    code, out = axi("edit", *globbed, "--set", "Exposure/Compensation=1")

    assert len(globbed) == 4
    assert code == 0, out
    assert "edited: 2 of 2" in out and "skipped: 2 sidecar file(s)" in out


def test_batch_errors_use_cli_names(axi, tmp_path):
    images = two_images(tmp_path)
    axi("open", images[0])
    code, out = axi("export", *images, "--out-dir", tmp_path / "out")

    assert code == 1
    assert "open_image" not in out and "art-axi open" in out


def test_a_folder_stands_for_its_open_images(axi, tmp_path):
    images = two_images(tmp_path)
    other = tmp_path / "other" / "C.ARW"
    other.parent.mkdir()
    other.write_bytes(b"raw")
    axi("open", *images, other)
    code, out = axi("edit", tmp_path, "--set", "Exposure/Compensation=1")

    assert code == 0, out
    assert "edited: 2 of 2" in out
    _, profile = axi("profile", other)
    assert "unsaved_edits: 0" in profile


def test_all_refuses_to_change_images_in_several_folders(axi, tmp_path):
    images = two_images(tmp_path)
    other = tmp_path / "other" / "C.ARW"
    other.parent.mkdir()
    other.write_bytes(b"raw")
    axi("open", *images, other)

    code, out = axi("save", "--all")
    assert code == 2
    assert "2 folders" in out and "<roll folder>" in out
    assert not list(tmp_path.glob("*.arp"))

    code, out = axi("close", "--all")
    assert code == 0 and "closed: 3 of 3" in out


def test_partial_then_preset_round_trip(axi, tmp_path):
    images = two_images(tmp_path)
    axi("open", *images)
    axi("edit", images[0], "--set", "Exposure/Compensation=1.5", "--set", "Exposure/Black=0.1")
    arp = tmp_path / "presets" / "look.arp"
    code, out = axi("partial", images[0], "--out", arp, "--exclude", "Exposure/Black")

    assert code == 0, out
    assert arp.is_file() and "total: 1" in out
    assert "Black" not in arp.read_text()

    code, out = axi("preset", images[1], "--profile", arp)
    assert code == 0, out
    assert "applied: 1 of 1" in out
    _, profile = axi("profile", images[1], "--groups", "Exposure")
    assert "Exposure/Compensation,1.5" in profile


def test_partial_with_nothing_to_write(axi, image, tmp_path):
    axi("open", image)
    code, out = axi("partial", image, "--out", tmp_path / "x.arp")

    assert code == 0, out
    assert "nothing written" in out and not (tmp_path / "x.arp").exists()


def test_preset_all_refuses_several_folders(axi, tmp_path):
    images = two_images(tmp_path)
    other = tmp_path / "other" / "C.ARW"
    other.parent.mkdir()
    other.write_bytes(b"raw")
    axi("open", *images, other)
    arp = tmp_path / "p.arp"
    arp.write_text("[Exposure]\nCompensation=1\n")
    code, out = axi("preset", "--all", "--profile", arp)

    assert code == 2 and "2 folders" in out


def test_compare_two_recorded_passes(axi, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_REAL_JPEG", "1")
    images = two_images(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    axi("open", *images)
    code, out = axi("sheet", *images, "--record", work, "--label", "before")
    assert code == 0, out
    axi("edit", *images, "--set", "Exposure/Compensation=1")
    code, out = axi("sheet", *images, "--record", work)
    assert code == 0, out
    assert "pass: 2" in out

    code, out = axi("compare", "1", "2", "--folder", work)
    assert code == 0, out
    assert "pass 1 left, pass 2 right" in out
    jpeg = next(line for line in out.splitlines() if line.startswith("compare:")).split(":", 1)[1].strip().strip('"')
    assert Path(jpeg).is_file()


def test_open_a_folder_opens_its_images(axi, tmp_path):
    two_images(tmp_path)
    (tmp_path / "notes.txt").write_text("x")
    code, out = axi("open", tmp_path)

    assert code == 0, out
    assert "opened: 2 of 2" in out


def test_preset_lists_what_it_changed(axi, tmp_path):
    images = two_images(tmp_path)
    axi("open", *images)
    arp = tmp_path / "p.arp"
    arp.write_text("[Exposure]\nCompensation=1\n")
    code, out = axi("preset", tmp_path, "--profile", arp)

    assert code == 0, out
    assert "changed[" in out and "Exposure/Compensation,0,1" in out


def test_server_status_and_stop_when_stopped(axi):
    from test_backend import _short_socket_dir

    with _short_socket_dir() as sock_dir:
        sock = Path(sock_dir) / "m.sock"
        code, out = axi("server", "status", "--socket", sock)
        assert code == 0, out
        assert "server: stopped" in out
        assert "art-axi server start" in out

        code, out = axi("server", "stop", "--socket", sock)
        assert code == 0, out
        assert "not running (no-op)" in out


def test_server_start_status_stop_lifecycle(tmp_path, monkeypatch, capsys):
    import json

    from test_backend import _MockAfUnixServer, _short_socket_dir

    from art_mcp.axi import server as axi_server
    from art_mcp.backend import ServerBackend

    with _short_socket_dir() as sock_dir:
        sock = Path(sock_dir) / "l.sock"
        monkeypatch.setenv("ART_AXI_HOME", str(tmp_path / "state"))
        monkeypatch.setenv("ART_SERVER_SOCKET", str(sock))

        opened_file = str((tmp_path / "IMG_1.ARW").resolve())
        servers: list[_MockAfUnixServer] = []

        def handler(_cwd: str, args: list[str]) -> tuple[str, str, int, bool]:
            verb = args[0]
            if verb == "ping":
                return json.dumps({"ok": True, "result": "pong"}) + "\n", "", 0, False
            if verb == "get-version":
                return json.dumps({"ok": True, "result": {"version": "1.26.mock"}}) + "\n", "", 0, False
            if verb == "get-files":
                return json.dumps({"ok": True, "result": [opened_file]}) + "\n", "", 0, False
            if verb == "quit":
                return json.dumps({"ok": True}) + "\n", "", 0, True
            return json.dumps({"ok": True}) + "\n", "", 0, False

        class _FakeProc:
            pid = 42424

            def poll(self) -> int | None:
                return None

            def terminate(self) -> None:
                for s in servers:
                    s.stop()

        def fake_spawn(cmd: list[str], env: dict[str, str]) -> _FakeProc:
            # Verify servermode.cc ordering: --socket PATH before --server
            assert "--socket" in cmd and "--server" in cmd
            assert cmd.index("--socket") < cmd.index("--server")
            srv = _MockAfUnixServer(sock, handler)
            srv.start()
            servers.append(srv)
            return _FakeProc()

        monkeypatch.setattr(axi_server, "find_art_cli", lambda *a, **kw: tmp_path / "ART-cli")
        monkeypatch.setattr(axi_server, "_spawn_detached", fake_spawn)

        try:
            code = cli.run(["server", "start"])
            out = capsys.readouterr().out
            assert code == 0, out
            assert "server: started" in out and "pid: 42424" in out

            # Idempotent second start
            code = cli.run(["server", "start"])
            out = capsys.readouterr().out
            assert code == 0, out
            assert "already running (no-op)" in out

            # Status reports version and open file
            code = cli.run(["server", "status"])
            out = capsys.readouterr().out
            assert code == 0, out
            assert "server: running" in out and "version: 1.26.mock" in out and "IMG_1.ARW" in out

            # Context.session() auto-connects to the running server
            ctx = core.Context(tmp_path / "state", None, None, socket=str(sock))
            try:
                sess = ctx.session()
                assert isinstance(sess.backend, ServerBackend)
                assert sess.backend.socket_path == sock
            finally:
                ctx.close()

            # Stop shuts it down cleanly via quit
            code = cli.run(["server", "stop"])
            out = capsys.readouterr().out
            assert code == 0, out
            assert "server: stopped" in out
            assert not ServerBackend.is_running(sock)
        finally:
            for s in servers:
                s.stop()


def test_server_status_and_stop_distinguish_busy_from_stopped(tmp_path, monkeypatch, capsys):
    import json
    import time

    from test_backend import _MockAfUnixServer, _short_socket_dir

    with _short_socket_dir() as sock_dir:
        sock = Path(sock_dir) / "b.sock"
        monkeypatch.setenv("ART_AXI_HOME", str(tmp_path / "state"))
        monkeypatch.setenv("ART_SERVER_SOCKET", str(sock))

        def slow_handler(_cwd: str, args: list[str]) -> tuple[str, str, int, bool]:
            verb = args[0]
            if verb == "ping":
                time.sleep(0.35)
                return json.dumps({"ok": True, "result": "pong"}) + "\n", "", 0, False
            if verb == "quit":
                time.sleep(0.35)
                return json.dumps({"ok": True}) + "\n", "", 0, False
            return json.dumps({"ok": True}) + "\n", "", 0, False

        srv = _MockAfUnixServer(sock, slow_handler)
        srv.start()
        try:
            # Busy server (ping times out) reports `busy`, NOT `stopped`.
            code = cli.run(["server", "status", "--timeout", "0.15"])
            out = capsys.readouterr().out
            assert code == 0, out
            assert "server: busy" in out and "server: stopped" not in out

            # Stop on a server too busy to answer quit reports `busy` error, NOT `stopped`/`not running`.
            code = cli.run(["server", "stop", "--timeout", "0.15"])
            out = capsys.readouterr().out
            assert code == 1, out
            assert "code: busy" in out and "not running" not in out
        finally:
            srv.stop()

        # When initial ping times out (0.65s > 0.5s probe) so server appears busy,
        # `stop --timeout 2.0` still sends `quit` and shuts it down cleanly.
        sock2 = Path(sock_dir) / "b2.sock"
        monkeypatch.setenv("ART_SERVER_SOCKET", str(sock2))

        def busy_ping_fast_quit(_cwd: str, args: list[str]) -> tuple[str, str, int, bool]:
            verb = args[0]
            if verb == "ping":
                time.sleep(0.65)
                return json.dumps({"ok": True, "result": "pong"}) + "\n", "", 0, False
            if verb == "quit":
                return json.dumps({"ok": True}) + "\n", "", 0, True
            return json.dumps({"ok": True}) + "\n", "", 0, False

        srv2 = _MockAfUnixServer(sock2, busy_ping_fast_quit)
        srv2.start()
        try:
            code = cli.run(["server", "stop", "--timeout", "2.0"])
            out = capsys.readouterr().out
            assert code == 0, out
            assert "server: stopped" in out
        finally:
            srv2.stop()


def test_server_start_reaps_child_on_timeout_early_exit_and_race_loss(tmp_path, monkeypatch, capsys):
    import json

    from test_backend import _MockAfUnixServer, _short_socket_dir

    from art_mcp.axi import server as axi_server

    with _short_socket_dir() as sock_dir:
        sock = Path(sock_dir) / "r.sock"
        monkeypatch.setenv("ART_AXI_HOME", str(tmp_path / "state"))
        monkeypatch.setenv("ART_SERVER_SOCKET", str(sock))
        monkeypatch.setattr(axi_server, "find_art_cli", lambda *a, **kw: tmp_path / "ART-cli")

        class _TrackedProc:
            def __init__(self, rc: int | None) -> None:
                self.pid = 51515
                self._rc = rc
                self.terminated = False
                self.waited = False

            def poll(self) -> int | None:
                return self._rc

            def terminate(self) -> None:
                self.terminated = True
                self._rc = -15

            def wait(self, timeout: float | None = None) -> int:
                self.waited = True
                return self._rc if self._rc is not None else 0

        # 1. Startup timeout -> terminate() AND wait() called so no zombie/orphan remains.
        stuck = _TrackedProc(None)
        monkeypatch.setattr(axi_server, "_spawn_detached", lambda _cmd, _env: stuck)
        code = cli.run(["server", "start", "--timeout", "0.12"])
        out = capsys.readouterr().out
        assert code == 1 and "code: timeout" in out
        assert stuck.terminated and stuck.waited

        # 2. Early exit with no other server -> server_failed AND wait() reaps child.
        dead = _TrackedProc(2)
        monkeypatch.setattr(axi_server, "_spawn_detached", lambda _cmd, _env: dead)
        code = cli.run(["server", "start", "--timeout", "0.5"])
        out = capsys.readouterr().out
        assert code == 1 and "code: server_failed" in out and "status 2" in out
        assert dead.waited

        # 3. Race loss: child exits while another server wins the socket -> reaped & already running.
        def handler(_cwd: str, args: list[str]) -> tuple[str, str, int, bool]:
            if args[0] == "ping":
                return json.dumps({"ok": True, "result": "pong"}) + "\n", "", 0, False
            return json.dumps({"ok": True}) + "\n", "", 0, False

        winner: list[_MockAfUnixServer] = []
        loser = _TrackedProc(1)

        def race_spawn(_cmd: list[str], _env: dict[str, str]) -> _TrackedProc:
            srv = _MockAfUnixServer(sock, handler)
            srv.start()
            winner.append(srv)
            return loser

        monkeypatch.setattr(axi_server, "_spawn_detached", race_spawn)
        try:
            code = cli.run(["server", "start", "--timeout", "1.0"])
            out = capsys.readouterr().out
            assert code == 0, out
            assert "already running (no-op)" in out
            assert str(loser.pid) not in out
            assert loser.waited
        finally:
            for s in winner:
                s.stop()


def test_server_start_concurrent_calls_serialize_and_never_report_losing_pid(tmp_path, monkeypatch):
    import json
    import threading
    import time

    from test_backend import _MockAfUnixServer, _short_socket_dir

    from art_mcp.axi import server as axi_server

    with _short_socket_dir() as sock_dir:
        sock = Path(sock_dir) / "c.sock"
        monkeypatch.setenv("ART_AXI_HOME", str(tmp_path / "state"))
        monkeypatch.setenv("ART_SERVER_SOCKET", str(sock))
        monkeypatch.setattr(axi_server, "find_art_cli", lambda *a, **kw: tmp_path / "ART-cli")

        def handler(_cwd: str, args: list[str]) -> tuple[str, str, int, bool]:
            if args[0] == "ping":
                return json.dumps({"ok": True, "result": "pong"}) + "\n", "", 0, False
            return json.dumps({"ok": True}) + "\n", "", 0, False

        servers: list[_MockAfUnixServer] = []
        spawn_pids: list[int] = []
        spawn_lock = threading.Lock()

        class _FakeProc:
            def __init__(self, pid: int) -> None:
                self.pid = pid

            def poll(self) -> int | None:
                return None

            def terminate(self) -> None:
                pass

            def wait(self, timeout: float | None = None) -> int:
                return 0

        def slow_spawn(_cmd: list[str], _env: dict[str, str]) -> _FakeProc:
            with spawn_lock:
                pid = 60000 + len(spawn_pids) + 1
                spawn_pids.append(pid)
            time.sleep(0.15)
            srv = _MockAfUnixServer(sock, handler)
            srv.start()
            servers.append(srv)
            return _FakeProc(pid)

        monkeypatch.setattr(axi_server, "_spawn_detached", slow_spawn)

        barrier = threading.Barrier(2)
        results: list[dict[str, object]] = []
        errors: list[BaseException] = []
        res_lock = threading.Lock()

        def worker() -> None:
            try:
                ctx = core.Context(tmp_path / "state", None, 5.0, socket=str(sock))
                barrier.wait(timeout=2.0)
                out = axi_server._run_start(ctx, sock)
                with res_lock:
                    results.append(out)
            except BaseException as exc:  # pragma: no cover
                with res_lock:
                    errors.append(exc)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        try:
            assert not errors
            assert len(spawn_pids) == 1
            assert len(results) == 2
            started = [r for r in results if r["server"] == "started"]
            noop = [r for r in results if r["server"] == "already running (no-op)"]
            assert len(started) == 1 and started[0]["pid"] == spawn_pids[0]
            assert len(noop) == 1 and "pid" not in noop[0]
        finally:
            for s in servers:
                s.stop()


def test_stats_converted_single_and_batch(axi, tmp_path):
    images = two_images(tmp_path)
    axi("open", *images)

    code, out = axi("stats", images[0], "--stage", "converted")
    assert code == 0, out
    assert "channels[3]{ch," in out
    assert "histogram:" not in out

    code, out_hist = axi("stats", images[0], "--stage", "converted", "--histogram")
    assert code == 0, out_hist
    assert "histogram:" in out_hist

    code, out_batch = axi("stats", "--all", "--stage", "converted")
    assert code == 0, out_batch
    assert "p01_r,p01_g,p01_b,p50_r,p50_g,p50_b,p99_r,p99_g,p99_b,below,above,nonfinite" in out_batch
    assert "null" not in out_batch
    assert "clipped_high:" not in out_batch


def test_sheet_record_creates_missing_folder(axi, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_REAL_JPEG", "1")
    images = two_images(tmp_path)
    work = tmp_path / "nested" / "passes"
    assert not work.exists()
    axi("open", *images)

    code, out = axi("sheet", *images, "--record", work, "--label", "init")
    assert code == 0, out
    assert work.is_dir()
    assert "pass: 1" in out


def test_official_mcp_sample_spots_per_spot_size(monkeypatch):
    import importlib.util
    import json

    mcp_path = Path(__file__).resolve().parents[2] / "mcp" / "art_mcp_server.py"
    spec = importlib.util.spec_from_file_location("art_mcp_server_test_mod", mcp_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    calls: list[tuple[object, ...]] = []

    def fake_run_cmd(*args):
        calls.append(args)
        sz = args[1]
        coords = args[3:]
        if "--stage" in coords:
            coords = coords[: coords.index("--stage")]
        spots = [{"x": coords[i], "y": coords[i + 1], "avg": [sz, sz, sz]} for i in range(0, len(coords), 2)]
        return {"width": 100, "height": 100, "size": sz, "spots": spots}

    monkeypatch.setattr(mod, "run_cmd", fake_run_cmd)
    res = mod.t_sample_spots(
        {
            "size": 32,
            "space": "working",
            "stage": "converted",
            "spots": [
                {"x": 10, "y": 20, "size": 16},
                {"x": 30, "y": 40},
                {"x": 50, "y": 60, "size": 16},
            ],
        }
    )
    payload = json.loads(res[0]["text"])
    assert len(calls) == 2
    assert calls[0] == ("sample-spots", 16, "working", 10, 20, 50, 60, "--stage", "converted")
    assert calls[1] == ("sample-spots", 32, "working", 30, 40, "--stage", "converted")
    assert "size" not in payload
    assert [(s["x"], s["y"], s["size"]) for s in payload["spots"]] == [
        (10, 20, 16),
        (30, 40, 32),
        (50, 60, 16),
    ]


def test_axi_inspect_surfaces_embedded_icc_and_resolved_input_trc(axi, tmp_path, backend):
    images = two_images(tmp_path)
    backend.embedded_icc = True
    backend.resolved_input_trc = "embedded_icc"
    for img in images:
        backend.metadata_by_path[str(img.resolve())] = {"Exif.Image.Make": "Nikon"}
    axi("open", *images)

    code, single = axi("inspect", images[0])
    assert code == 0, single
    assert "embedded_icc: true" in single
    assert "resolved_input_trc: embedded_icc" in single

    code, batch = axi("inspect", *images)
    assert code == 0, batch
    assert "embedded_icc" in batch and "resolved_input_trc" in batch
    assert "true,embedded_icc" in batch


def test_axi_stats_converted_surfaces_clipping_and_headroom_single_and_batch(axi, tmp_path, backend):
    images = two_images(tmp_path)
    backend.stage_stats_overrides = {
        "film": "namicolor",
        "any_above_one_frac": 0.045,
        "all_above_one_frac": 0.012,
        "pre_tone_any_above_one_frac": 0.08,
        "pre_tone_all_above_one_frac": 0.025,
        "channels": [
            {"negative_frac": 0.01, "above_one_frac": 0.04, "floor_hit_frac": 0.001},
            {"negative_frac": 0.0, "above_one_frac": 0.02, "floor_hit_frac": 0.0},
            {"negative_frac": 0.02, "above_one_frac": 0.01, "floor_hit_frac": 0.002},
        ],
    }
    axi("open", *images)

    code, single = axi("stats", images[0], "--stage", "converted")
    assert code == 0, single
    for needle in (
        "any_above_one_frac: 0.045",
        "all_above_one_frac: 0.012",
        "pre_tone_any_above_one_frac: 0.08",
        "pre_tone_all_above_one_frac: 0.025",
        "negative_frac,above_one_frac,floor_hit_frac",
        "0.01,0.04,0.001",
    ):
        assert needle in single, (needle, single)

    code, batch = axi("stats", "--all", "--stage", "converted")
    assert code == 0, batch
    for needle in (
        "negative_frac_r,negative_frac_g,negative_frac_b",
        "above_one_frac_r,above_one_frac_g,above_one_frac_b",
        "floor_hit_frac_r,floor_hit_frac_g,floor_hit_frac_b",
        "any_above_one_frac,all_above_one_frac,pre_tone_any_above_one_frac,pre_tone_all_above_one_frac",
        "0.045,0.012,0.08,0.025",
    ):
        assert needle in batch, (needle, batch)
