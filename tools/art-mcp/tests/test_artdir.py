import os
from pathlib import Path

from art_mcp import artdir


def make_art(folder: Path) -> Path:
    folder.mkdir(parents=True)
    (folder / "ART-cli.exe").write_bytes(b"")
    return folder


def test_newest_install_by_version_not_by_name(tmp_path):
    program_files = tmp_path / "ART"
    make_art(program_files / "1.26.9")
    newest = make_art(program_files / "1.26.10")

    assert artdir.find_art_dir(None, {}, program_files) == newest


def test_flag_then_env_then_path_then_install(tmp_path):
    flag = make_art(tmp_path / "flag")
    env_dir = make_art(tmp_path / "env")
    on_path = make_art(tmp_path / "path")
    program_files = tmp_path / "ART"
    installed = make_art(program_files / "1.26.9")
    path_var = os.pathsep.join([str(tmp_path / "nothing"), str(on_path)])

    assert artdir.find_art_dir(str(flag), {"ART_DIR": str(env_dir)}, program_files) == flag
    assert artdir.find_art_dir(None, {"ART_DIR": str(env_dir), "PATH": path_var}, program_files) == env_dir
    assert artdir.find_art_dir(None, {"PATH": path_var}, program_files) == on_path
    assert artdir.find_art_dir(None, {}, program_files) == installed
    assert artdir.find_art_dir(None, {}, tmp_path / "missing") is None


def test_sidecar_name_follows_strip_extension_option(tmp_path):
    image = tmp_path / "IMG_1.ARW"
    config = tmp_path / "config"
    config.mkdir()

    assert artdir.sidecar_path(image, config) == tmp_path / "IMG_1.ARW.arp"

    (config / "options").write_text("[Profiles]\nParamsSidecarStripExtension=true\n")
    assert artdir.sidecar_path(image, config) == tmp_path / "IMG_1.arp"

    (config / "options").write_text("[Profiles]\nParamsSidecarStripExtension=false\n")
    assert artdir.sidecar_path(image, config) == tmp_path / "IMG_1.ARW.arp"


def test_fast_export_box_is_the_smaller_side_of_the_users_box(tmp_path):
    assert artdir.fast_export_box(tmp_path) == 1920  # no options file: ART's default

    (tmp_path / "options").write_text(
        "[Fast Export]\nfastexport_resize_width=1600\nfastexport_resize_height=1200\n"
    )
    assert artdir.fast_export_box(tmp_path) == 1200

    (tmp_path / "options").write_text("[Fast Export]\nfastexport_resize_width=1600\n")
    assert artdir.fast_export_box(tmp_path) == 1600


def test_fast_export_box_falls_back_to_the_legacy_keys_like_art(tmp_path):
    (tmp_path / "options").write_text("[Fast Export]\nMaxWidth=1500\nMaxHeight=1000\n")
    assert artdir.fast_export_box(tmp_path) == 1000

    (tmp_path / "options").write_text(
        "[Fast Export]\nfastexport_resize_width=1600\nMaxWidth=900\nMaxHeight=1700\n"
    )
    assert artdir.fast_export_box(tmp_path) == 1600


def test_config_dir_follows_arts_own_rules(tmp_path):
    local = {"LOCALAPPDATA": str(tmp_path / "local")}
    assert artdir.user_config_dir(local) == tmp_path / "local" / "ART"

    settings = str(tmp_path / "elsewhere")
    assert artdir.user_config_dir({**local, "ART_SETTINGS": settings}) == tmp_path / "elsewhere"

    portable = make_art(tmp_path / "portable")
    (portable / "options").write_text("[General]\nMultiUser=false\n")
    assert artdir.user_config_dir(local, art_dir=portable) == portable / "mysettings"
    # ART_SETTINGS still wins over a portable install
    assert artdir.user_config_dir({**local, "ART_SETTINGS": settings}, art_dir=portable) == tmp_path / "elsewhere"

    (portable / "options").write_text("[General]\nMultiUser=true\n")
    assert artdir.user_config_dir(local, art_dir=portable) == tmp_path / "local" / "ART"


def test_find_libart_probes_nested_libart_lib_from_root(tmp_path):
    root = make_art(tmp_path / "ART-install")
    nested = root / "libART" / "lib" / "libART.dll"
    nested.parent.mkdir(parents=True)
    nested.write_bytes(b"")

    assert artdir.find_libart(root, "windows") == nested
    assert artdir.locate_libart(root, {}, None, system="windows") == nested


def test_windows_dll_dirs_prioritizes_explicit_and_skips_fallbacks_when_self_contained(tmp_path):
    msys_ucrt = tmp_path / "msys64" / "ucrt64" / "bin"
    msys_ucrt.mkdir(parents=True)
    (msys_ucrt / "libglib-2.0-0.dll").write_bytes(b"")

    conda_bin = tmp_path / "miniconda3" / "Library" / "bin"
    conda_bin.mkdir(parents=True)
    (conda_bin / "libglib-2.0-0.dll").write_bytes(b"")

    other_gtk = tmp_path / "gtk-runtime" / "bin"
    other_gtk.mkdir(parents=True)
    (other_gtk / "libglib-2.0-0.dll").write_bytes(b"")

    env_path = os.pathsep.join([str(conda_bin), str(other_gtk)])

    # 1. Self-contained install root: <art_dir>/ART-cli.exe + libglib-2.0-0.dll + libART/lib/libART.dll
    install_root = make_art(tmp_path / "install")
    (install_root / "libglib-2.0-0.dll").write_bytes(b"")
    install_lib = install_root / "libART" / "lib" / "libART.dll"
    install_lib.parent.mkdir(parents=True)
    install_lib.write_bytes(b"")

    got_install = artdir.windows_dll_dirs(install_lib, {"PATH": env_path}, msys_dirs=(msys_ucrt,))
    assert got_install == [install_lib.parent, install_root]

    # 2. Self-contained beside libART.dll with explicit ART_DLL_DIR / ART_DIR priority order
    standalone = tmp_path / "standalone"
    standalone.mkdir()
    standalone_lib = standalone / "libART.dll"
    standalone_lib.write_bytes(b"")
    (standalone / "libglib-2.0-0.dll").write_bytes(b"")
    explicit_dll = tmp_path / "explicit_dll"
    explicit_dll.mkdir()
    explicit_art = tmp_path / "explicit_art"
    explicit_art.mkdir()

    got_standalone = artdir.windows_dll_dirs(
        standalone_lib,
        {"ART_DLL_DIR": str(explicit_dll), "ART_DIR": str(explicit_art), "PATH": env_path},
        msys_dirs=(msys_ucrt,),
    )
    assert got_standalone == [standalone, explicit_dll, explicit_art]

    # 3. Non-self-contained build tree: skips Conda Library/bin, falls back to non-Conda PATH + MSYS2
    build_lib = tmp_path / "build" / "src" / "libart" / "libART.dll"
    build_lib.parent.mkdir(parents=True)
    build_lib.write_bytes(b"")

    got_build = artdir.windows_dll_dirs(build_lib, {"PATH": env_path}, msys_dirs=(msys_ucrt,))
    assert got_build == [build_lib.parent, other_gtk, msys_ucrt]
    assert conda_bin not in got_build
