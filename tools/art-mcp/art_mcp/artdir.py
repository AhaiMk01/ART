"""Locating an ART installation and the files ART keeps per user and per image."""

import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

from art_mcp import keyfile
from art_mcp.keyfile import KeyFile

Environ = Mapping[str, str]

# Binary names. ART's build names the executable ``ART-cli`` (``OUTPUT_NAME``
# in src/gui/CMakeLists.txt; ``art-cli`` is only the CMake target); the
# lowercase spelling is accepted on case-sensitive systems for hand-made links.
CLI_NAMES = {
    "windows": ("ART-cli.exe", "ART-cli"),
    "macos": ("ART-cli", "art-cli"),
    "linux": ("ART-cli", "art-cli"),
}
GUI_NAMES = {
    "windows": ("ART.exe", "ART"),
    "macos": ("ART",),
    "linux": ("ART",),
}
LIBART_NAMES = {
    "windows": ("libART.dll", "ART.dll"),
    "macos": ("libART.dylib",),
    "linux": ("libART.so",),
}
# Markers that identify ART's data directory (data_dir for libART in-process).
DATA_DIR_MARKERS = ("camconst.json", "iccprofiles")


def host_system() -> str:
    """``windows``, ``macos`` or ``linux`` (any other Unix) for this machine."""
    if sys.platform in ("win32", "cygwin"):
        return "windows"
    return "macos" if sys.platform == "darwin" else "linux"


def windows_install_root(env: Environ) -> Path | None:
    """The folder whose versioned subfolders hold Windows installs
    (``%ProgramFiles%\\ART``), or None on other systems."""
    if host_system() != "windows":
        return None
    return Path(env.get("ProgramFiles", r"C:\Program Files")) / "ART"


def find_cli(folder: Path, system: str | None = None) -> Path | None:
    for name in CLI_NAMES[system or host_system()]:
        if (folder / name).is_file():
            return folder / name
    return None


def find_gui(folder: Path, system: str | None = None) -> Path | None:
    for name in GUI_NAMES[system or host_system()]:
        if (folder / name).is_file():
            return folder / name
    return None


def find_libart(folder: Path, system: str | None = None) -> Path | None:
    """Locate ``libART`` (.dll / .so / .dylib) in or adjacent to ``folder``
    (handles installed layouts, macOS app bundles, and CMake build trees)."""
    names = LIBART_NAMES[system or host_system()]
    search_dirs = (
        folder,
        folder / "lib",
        folder / "libART" / "lib",
        folder / "lib64",
        folder / "Frameworks",
        folder / "src" / "libart",
        folder.parent / "lib",
        folder.parent / "libART" / "lib",
        folder.parent / "lib64",
        folder.parent / "Frameworks",
        folder.parent / "src" / "libart",
    )
    for directory in search_dirs:
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                return candidate
    return None


def _is_data_dir(folder: Path) -> bool:
    return folder.is_dir() and any((folder / marker).exists() for marker in DATA_DIR_MARKERS)


def find_data_dir(
    art_dir: Path | None,
    env: Environ,
    *,
    lib_path: Path | None = None,
    system: str | None = None,
    root: Path | None = None,
) -> Path | None:
    """ART's data directory (holding ``camconst.json``, ``iccprofiles/``, ...):
    ``ART_DATA_DIR`` if set, else derived from ``art_dir`` / ``lib_path``
    (installed share/art, macOS Resources, Windows install root, or CMake repo
    ``data/``), else standard POSIX share dirs."""
    system = system or host_system()
    if env.get("ART_DATA_DIR"):
        candidate = Path(env["ART_DATA_DIR"])
        if candidate.is_dir():
            return candidate
    anchors = [p for p in (art_dir, lib_path.parent if lib_path else None) if p is not None]
    for anchor in anchors:
        candidates = [
            anchor,
            anchor / "data",
            anchor / "Resources",
            anchor / "share" / "art",
            anchor.parent / "data",
            anchor.parent / "Resources",
            anchor.parent / "share" / "art",
            anchor.parent.parent / "data",
            anchor.parent.parent / "share" / "art",
            anchor.parent.parent.parent / "data",
        ]
        for candidate in candidates:
            if _is_data_dir(candidate):
                return candidate
    if system != "windows":
        base = root if root is not None else Path("/")
        for candidate in (base / "usr" / "local" / "share" / "art", base / "usr" / "share" / "art"):
            if _is_data_dir(candidate):
                return candidate
    return None


DEFAULT_MSYS2_DIRS = (Path(r"C:\msys64\ucrt64\bin"), Path(r"C:\msys64\usr\local\bin"))


def _is_conda_dir(path: Path) -> bool:
    """True for Conda/Mamba ``Library/bin`` (or conda-meta) runtime folders."""
    parts = [p.lower() for p in path.parts]
    if len(parts) >= 2 and parts[-2:] == ["library", "bin"]:
        return True
    return (path.parent / "conda-meta").is_dir() or (path.parent.parent / "conda-meta").is_dir()


def windows_dll_dirs(
    lib_path: Path | None,
    env: Environ,
    *,
    msys_dirs: tuple[Path, ...] = DEFAULT_MSYS2_DIRS,
) -> list[Path]:
    """Directories to register via ``os.add_dll_directory`` on Windows before
    loading ``libART.dll``.

    Prioritizes ``lib_path.parent``, explicit ``ART_DLL_DIR`` / ``ART_DIR``, and
    the matching ART install root. Only falls back to non-Conda ``PATH`` entries
    carrying ART's GTK/Exiv2 runtime and MSYS2 UCRT64 folders when ``lib_path``
    is not self-contained (i.e. ``libglib-2.0-0.dll`` is absent from those
    primary directories).
    """
    dirs: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        key = os.path.normcase(os.path.normpath(str(path)))
        if key not in seen and path.is_dir():
            seen.add(key)
            dirs.append(path)

    if lib_path is not None:
        add(lib_path.parent)
    for var in ("ART_DLL_DIR", "ART_DIR"):
        for entry in env.get(var, "").split(os.pathsep):
            if entry:
                add(Path(entry))
    if lib_path is not None:
        # Installed layout: <art_dir>/libART/lib/libART.dll -> also register <art_dir>.
        for ancestor in lib_path.parents[:3]:
            if (ancestor / "ART-cli.exe").is_file() or (ancestor / "ART.exe").is_file():
                add(ancestor)
                break

    self_contained = any((d / "libglib-2.0-0.dll").is_file() for d in dirs)
    if not self_contained:
        for entry in env.get("PATH", "").split(os.pathsep):
            if not entry:
                continue
            p = Path(entry)
            if _is_conda_dir(p):
                continue
            if (p / "libglib-2.0-0.dll").is_file() or (p / "libexiv2.dll").is_file():
                add(p)
        for msys in msys_dirs:
            add(msys)
    return dirs


def _version_key(folder: Path) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in folder.name.split("."))
    except ValueError:
        return ()


def _loose_version_key(folder: Path) -> tuple[tuple[int, ...], str]:
    """For ``ART``, ``ART-1.26.9``, ``ART_1.26.10``: the numbers in the name."""
    return tuple(int(n) for n in re.findall(r"\d+", folder.name)), folder.name


def _home(env: Environ, home: Path | None) -> Path:
    return home or Path(env.get("HOME") or Path.home())


def standard_dirs(system: str, env: Environ, home: Path | None = None, root: Path | None = None) -> list[Path]:
    """Where ART is usually installed outside PATH, most preferred first.
    ``root`` stands in for ``/`` so tests need no real install. Windows has
    none (see ``windows_install_root``).

    macOS: ``ART.app`` in /Applications and ~/Applications. The bundle script
    (tools/osx/macosx_bundle.sh) puts ART-cli in ``Contents/Frameworks`` (a
    ``cmake install`` bundle has it in ``Contents/MacOS``).

    Linux: the usual prefixes, then ``/opt/ART*`` bundles (newest first)."""
    base = root if root is not None else Path("/")
    user = _home(env, home)
    if system == "macos":
        dirs: list[Path] = []
        for apps in (base / "Applications", user / "Applications"):
            bundle = apps / "ART.app" / "Contents"
            dirs += [bundle / "Frameworks", bundle / "MacOS"]
        return dirs + [
            base / "usr" / "local" / "bin",
            base / "opt" / "homebrew" / "bin",
            base / "opt" / "local" / "bin",
            base / "usr" / "bin",
        ]
    if system == "linux":
        dirs = [base / "usr" / "local" / "bin", base / "usr" / "bin", user / ".local" / "bin"]
        opt = base / "opt"
        if opt.is_dir():
            bundles = [d for d in opt.glob("ART*") if d.is_dir()]
            dirs += sorted(bundles, key=_loose_version_key, reverse=True)
        return dirs
    return []


def _path_dirs(env: Environ) -> list[Path]:
    return [Path(entry) for entry in env.get("PATH", "").split(os.pathsep) if entry]


def find_art_dir(
    flag: str | None,
    env: Environ,
    program_files: Path | None,
    *,
    system: str | None = None,
    home: Path | None = None,
    root: Path | None = None,
) -> Path | None:
    """The folder holding ART (``libART`` or ``ART-cli``): --art-dir, else
    ``ART_DIR``, else ``PATH``, else the system's usual install locations
    (``standard_dirs``; on Windows the newest versioned folder under
    ``program_files``)."""
    system = system or host_system()
    for given in (flag, env.get("ART_DIR")):
        if given:
            return Path(given)
    for entry in _path_dirs(env):
        if find_cli(entry, system) or find_libart(entry, system):
            return entry
    if program_files is not None and program_files.is_dir():
        installs = [d for d in program_files.iterdir() if find_cli(d, system) or find_libart(d, system)]
        if installs:
            return max(installs, key=_version_key)
    for folder in standard_dirs(system, env, home, root):
        if find_cli(folder, system) or find_libart(folder, system):
            return folder
    return None


def locate_libart(
    art_dir: Path | None,
    env: Environ,
    program_files: Path | None,
    *,
    system: str | None = None,
    home: Path | None = None,
    root: Path | None = None,
) -> Path | None:
    """``libART`` shared library: ``ART_LIBRARY`` if set, else in/beside
    ``art_dir``, else on ``PATH``, else under ``program_files``, else in
    ``standard_dirs`` (and standard POSIX ``lib`` / ``lib64`` dirs)."""
    system = system or host_system()
    if env.get("ART_LIBRARY"):
        candidate = Path(env["ART_LIBRARY"])
        if candidate.is_file():
            return candidate
    if art_dir is not None:
        found = find_libart(art_dir, system)
        if found:
            return found
    for entry in _path_dirs(env):
        found = find_libart(entry, system)
        if found:
            return found
    if program_files is not None and program_files.is_dir():
        installs = [d for d in program_files.iterdir() if find_libart(d, system)]
        if installs:
            return find_libart(max(installs, key=_version_key), system)
    for folder in standard_dirs(system, env, home, root):
        found = find_libart(folder, system)
        if found:
            return found
    return None


def user_config_dir(
    env: Environ,
    art_dir: Path | None = None,
    *,
    system: str | None = None,
    home: Path | None = None,
) -> Path:
    """ART's per-user config folder (holds the ``options`` file), by ART's
    own rules (``Options::load``): ``ART_SETTINGS`` if set; else, for an
    install whose own ``options`` says ``MultiUser=false`` (portable),
    ``<art_dir>/mysettings``; else ``ART`` in the per-user config folder:
    ``%LOCALAPPDATA%`` on Windows, elsewhere GLib's ``g_get_user_config_dir``
    (``$XDG_CONFIG_HOME`` if absolute, else ``~/.config``; macOS included).
    Builds made with a ``CACHE_NAME_SUFFIX`` use ``ART<suffix>``; point
    ``ART_SETTINGS`` at it.

    On macOS the app bundle's Info.plist sets a relative ``XDG_CONFIG_HOME``
    that GLib ignores, so ART should use ``~/.config/ART`` there too; if that
    folder is missing but ``~/Library/Application Support/ART`` exists, the
    latter is used."""
    system = system or host_system()
    if env.get("ART_SETTINGS"):
        return Path(env["ART_SETTINGS"])
    if art_dir is not None and _read_options(art_dir).get("General", {}).get("MultiUser") == "false":
        return art_dir / "mysettings"
    if system == "windows" and "LOCALAPPDATA" in env:
        return Path(env["LOCALAPPDATA"]) / "ART"
    user = _home(env, home)
    xdg = env.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else user / ".config"
    config = base / "ART"
    if system == "macos" and not config.is_dir():
        support = user / "Library" / "Application Support" / "ART"
        if support.is_dir():
            return support
    return config


def _read_options(config_dir: Path) -> KeyFile:
    try:
        return keyfile.loads((config_dir / "options").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def sidecar_path(image: Path, config_dir: Path) -> Path:
    """Where ART keeps ``image``'s sidecar, honouring the user's
    "strip extension" preference (``IMG.arp`` vs ``IMG.ARW.arp``)."""
    profiles = _read_options(config_dir).get("Profiles", {})
    if profiles.get("ParamsSidecarStripExtension") == "true":
        return image.with_suffix(".arp")
    return image.with_name(image.name + ".arp")


FAST_EXPORT_DEFAULT = 1920


def fast_export_box(config_dir: Path) -> int:
    """The long edge of the user's fast-export box (the smaller of its width
    and height; ART's default is 1920x1920). ``art-cli -f`` shrinks anything
    larger into it."""
    section = _read_options(config_dir).get("Fast Export", {})
    sides = []
    # Like ART's Options::load: the current key, else the legacy one.
    for key, legacy in (("fastexport_resize_width", "MaxWidth"), ("fastexport_resize_height", "MaxHeight")):
        try:
            sides.append(int(section.get(key, section.get(legacy, FAST_EXPORT_DEFAULT))))
        except ValueError:
            sides.append(FAST_EXPORT_DEFAULT)
    return min(sides)
