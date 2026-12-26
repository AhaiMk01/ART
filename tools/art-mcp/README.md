# ART MCP server (`art-mcp-render`) and CLI (`art-axi`)

MCP server and agent CLI that let AI agents (Claude Code, Claude Desktop) work
with ART headlessly. Design: [`docs/specs/mcp-servers.md`](../../docs/specs/mcp-servers.md).

- **`art-mcp-render`**: opens images and renders previews headlessly in-process
  through official `libART` (`ServerCore` / `EditSession`), reusing RAW decodes
  and pipeline caches across calls. Changes stay in an in-memory working profile;
  renders never write sidecars.
- **`art-axi`**: shell CLI exposing the same Render operations (auto-connecting
  to `ART-cli --server` over `AF_UNIX` when running, with in-process `libART`
  fallback).
- **Live GUI server (`art-mcp-live` retired)**: our earlier custom `art-mcp-live`
  server has been retired in favour of the official zero-dependency Live server
  at [`tools/mcp/art_mcp_server.py`](../mcp/art_mcp_server.py), extended with
  fork verbs `art_sample_spots`, `art_stage_stats`, `art_queue_start`, and
  `art_queue_status`. `art_mcp/backend.py` retains `GuiCmdBackend` solely for
  `art-mcp-render`'s `save_sidecar` `open_in_editor` safety guard.

Requires Python 3.11+, [uv](https://docs.astral.sh/uv/) and an ART build or
install with `libART` (found via `--art-dir`, `ART_DIR`, `ART_LIBRARY`, `PATH`,
then the usual install location:
the newest `C:\Program Files\ART\<version>` on Windows, `ART.app` in
`/Applications` or `~/Applications` on macOS, `/usr/local/bin`, `/usr/bin`,
`~/.local/bin` or `/opt/ART*` on Linux; details in spec section 5).

## Install

Claude Code picks the servers up from the repo's `.mcp.json` when you open the
fork (approve them on first use). Elsewhere:

```sh
claude mcp add art-render -- uv run --directory <repo>/tools/art-mcp art-mcp-render
# For Live GUI control, register the official server (with fork verbs):
claude mcp add art-live -- python3 <repo>/tools/mcp/art_mcp_server.py
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "art-render": {
      "command": "uv",
      "args": ["run", "--directory", "C:/path/to/ART/tools/art-mcp", "art-mcp-render"]
    }
  }
}
```

## Tools

The tools below belong to `art-mcp-render` (and are mirrored by `art-axi`). For
Live GUI control of a running ART editor, use the official zero-dependency
server at [`tools/mcp/art_mcp_server.py`](../mcp/art_mcp_server.py) (`art_*`
tools, including fork verbs `art_sample_spots`, `art_stage_stats`,
`art_queue_start`, and `art_queue_status`).

| Tool | Does |
|---|---|
| `open_image(path?, profile?, paths?)` | Loads the image's processing profile (sidecar, else ART's default profile) as its working profile (`profile_from`: `sidecar` or `default`). The default profile is held as ART reads it back from a file, like every other working profile: histogram matching reads off once its matched curve is in `[ToneCurve] Curve`, and a `Camera` white balance shows the frame's own temperature and green, so a later save or preset reports only what was changed. It also returns a short `metadata` summary (camera, lens, capture date, pixel size) read via ART's `get-metadata` / `get-info`, or null if ART can't read the file. `profile`: an `.arp` file, complete or partial, to start from instead (`profile_from` `profile`; `not_found` if there is no such file): its keys are written over ART's default profile key by key, as the editor applies a partial profile (so a complete profile gives all its values, a partial one only its own, and `export_batch`'s `profiles` render the same), for opening every image of a set from its preset. The image's own sidecar is neither read nor written; a later `save_sidecar` therefore finds an existing sidecar changed and asks (`conflict`). `paths` (1 to 50 images, instead of `path`; both or neither is `out_of_range`) opens each one the same way, with the same `profile` for all, and returns `{items, failed}`: per image, in request order, `{path, profile_from, metadata}` (`path` as given; `metadata` as for one image, left out when there is none; no `art_version`: it is one value per session, from a single-image call) or `{path, error}` (`not_found`, a render failure), the others still open; a `profile` that is no file fails the call (`not_found`) before any image opens. Runs across the in-process `libART` pool (`--workers`, default 2), progress per image. For a roll: one call instead of one per frame |
| `inspect_image(path, tags?)` | Metadata of an opened image read directly through ART (`get-metadata` + `get-info` with the active working profile applied; no external `exiftool` subprocess): make, model, lens, ISO, `shutter_seconds`, `aperture`, `focal_length_mm`, `capture_date` (local, ISO 8601), `width`, `height` (the size the file records, e.g. 6048x4024 for a Sony ARW), `orientation` (EXIF 1-8), `embedded_icc` (bool), `resolved_input_trc` (`raw_linear`, `none`, `srgb_fallback`, `embedded_icc`, `explicit_profile`, `linear_icc`, `unsupported_icc_trc`, or `ocio_profile`, reflecting active in-memory edits), each null when absent; `frame_width`, `frame_height` are the frame ART works in (6016x4016 for that ARW: after coarse rotation and the raw border), the space `crop` and `sample_spots` coordinates are in, so size a crop from these (read from `libART` `get-info` and cached per image, null if that fails); `tags` adds named metadata tags (e.g. `Software`, `EXIF:Software`, or full Exiv2 keys like `Exif.Image.Software`) that the file has, under `tags`. ISO, shutter, aperture and focal length are those of the camera that took THIS file: for a negative digitised on a light table, the scanning camera's, not the film's original exposure (the file does not carry that); a manual lens records aperture 0, reported as null |
| `inspect_images(paths, tags?, frame=false)` | `inspect_image` for 1 to 100 images in one call via ART's `get-metadata` + `get-info` (with each image's active working profile applied so `resolved_input_trc` reflects in-memory edits): `items`, one `{path, metadata, error}` per path in request order (`metadata` as `inspect_image` returns it; an image that is not open, or whose metadata ART can't read, is its own `error` while the others still come back) and `failed`. Every path must be an opened image; `frame_width`, `frame_height` are fetched via `get-info` (cached, up to `--workers` at once, progress per image) only when `frame=true`, else null |
| `render_preview(path?, max_size=1024, region?, inline?, output?, overwrite=false, marks?, paths?, stage?, zoom?)` | Renders the working profile to a JPEG and returns its path with `width`, `height` and `shown` `{x, y, w, h}` (the frame pixels the JPEG shows, crop and `region` included; per item with `paths`, and for `stage` views too), so `frame_x = shown.x + px * shown.w / width` and likewise y;  `output` (an absolute `.jpg` path, folder must exist) writes it there instead of the server's temp folder, `exists` unless `overwrite`; see [Previews](#previews). `marks` (up to 64 `{x, y, size?, label?}`, in frame pixels like `sample_spots` and `crop`) boxes and numbers those positions on the picture, so one call shows where the spots you are about to sample sit. `zoom` (one `path`, needs `marks`, else `out_of_range`) returns one sheet instead: a 320 px tile per mark in request order (4 per row), its neighbourhood (about 8 x size, at least 160 frame pixels, moved inside the cropped area) enlarged with nearest neighbour and the mark's square drawn, to check that the square lies wholly in the intended material; rendered at full size, only the tiles' windows when no enabled tool looks further than them. `tiles` has per mark `label`, `window` `{x, y, w, h}` (frame pixels) and `left`, `top`, `size` (the tile in the JPEG). To look at many frames at once, `contact_sheet(record=false)` is one image instead of one preview each. `paths` (1 to 16 open images, instead of `path`) renders each the same way (the same `max_size`, `region`, `inline`), two at a time with progress per image, and returns `{items, failed}`: per image, in request order, `{path, preview_path}` or `{path, error}` (`not_open`, a render failure) while the others still render; inline, each rendered image also comes back as an image block, in that order. `marks`, `output` and `overwrite` go with one `path` and are `out_of_range` with `paths`; so is `path` together with `paths`, or neither, an empty list or more than 16 |
| `get_profile(path, groups?, changed_only=false)` | The working profile: curated tools typed under `adjustments`, every other value as a string under `raw` (each value once). A whole profile is about 15k tokens: `groups` (`[Group]` names as in `raw`, e.g. `["Film Negative", "ToneCurve"]`; an unknown one is `unknown_key` listing the valid ones) reads only those, `changed_only` only the values that differ from ART's default profile for the image (details below the table) |
| `edit_profile(path?, adjustments?, raw_edits?, full=false, paths?, items?)` | Changes the working profile of one image (`path`), the same change to several (`paths`: 1 to 50 open images) or a different change to each (`items`: 1 to 50 `{path, adjustments?, raw_edits?}`); exactly one of the three, else `out_of_range` (see below the table). Takes typed, range-checked `adjustments` (`exposure`, `white_balance`, `crop`, `rotation`, `local_contrast`, `sharpening`, `denoise`, `vignetting`, `lens_profile`, `tone_curve`, `color_correction`, `film_negative`, `print_projection`; `crop` is checked against the image's size; a free rectangle needs `fixed_ratio: false`, see the crop entry of `describe_adjustments`) and/or `[Group] Key` raw edits; all or nothing. Returns the change set only (`changed`, `implied`, `created`, `drawn`, `warnings`; `full` adds the touched groups, and only then is there a `profile` field); `implied` lists the changes not asked for (a disabled tool gets enabled; White Balance switches to `CustomTemp`; `histogram_matching` turned off when a curve is set; incompatible `print_projection.view` reset to `stock` on target change); `warnings` includes active competing DRT tools (`ToneCurve`, `Log Tone Mapping`, `FilmSimulation`) suppressed when `print_projection` is enabled; `created` names a new Color Correction region or mask shape with the number of its keys ART filled in at their defaults (`{"ColorCorrection": ["region 2 (78 keys at their defaults)"]}`), which `changed` doesn't list. The input schema is compact (no titles, defaults or ART keys, units folded into the descriptions, repeated shapes under `$defs`); `describe_adjustments` has the full documentation |
| `describe_adjustments()` | The curated adjustments with their full documentation: fields, ranges, units, defaults, the `[Group] Key` each sets, and the `PPVERSION` the schema targets |
| `reset_profile(path?, to, paths?)` | Reloads the working profile from the `sidecar` or ART's `default` profile. `paths` (1 to 50 open images, instead of `path`; both or neither is `out_of_range`) resets each the same way, up to two at once, progress per image, and returns `{items, failed}`: per image, in request order, `{path, profile_from}` or `{path, error}` (`not_open`; `not_found` when `to` is `sidecar` and the image has none), the others still reset |
| `apply_preset(paths, profile, exclude?)` | Lays the `.arp` at `profile` (partial or complete) over the working profile of each image in `paths` (all open): the file's keys win and every other value (crop, rotation, earlier edits) stays, which `open_image`'s `profile` doesn't do (it starts over from the file). The file's keys are written over the working profile key by key, as the editor applies a partial profile, and `libART` loads the one merged profile (`apply` + `get-params`): a key the file doesn't list keeps its value even in a group the file has (ART's loader, given the file as a layer of its own, would reset some, such as `[Exposure] HLRecovery`). `[ColorCorrection]` is replaced whole (its regions are a list). A complete profile sets every key it has, its `[Crop]` included. The changes count as the agent's, like `edit_profile`'s: `save_sidecar` still compares with the sidecar the image was loaded from, and `save_partial_profile` includes them. Per image, in request order: `path`, `keys_changed`, the `groups` they are in (the values are not listed: `get_profile` reads them) or an `error` (`not_open`, a render failure) while the others still apply; counts `applied` and `failed`. A missing or unreadable `profile` is `not_found`, empty `paths` `out_of_range`. `exclude`: `"Group"` or `"Group/Key"` entries (the same as `save_partial_profile`'s) dropped from the preset before it is laid over the frames, so a preset made on a representative can go to the others without its per-frame settings (its `Exposure/Compensation`, its tone curve): the frames keep theirs. The file itself is not touched. The result's `excluded` says what each entry took out of the preset (0: it had none of that); an entry that is in neither the preset nor the image's profile is that image's `unknown_key`. Runs across up to `--workers` in-process `libART` engines (default 2), progress per image; for a roll, see the `film-negative` skill |
| `export_image(path, output, format, quality?, bit_depth?, write_profile=false, profile_name="output", overwrite=false, render_intent="display")` | Renders the working profile at full size as `jpeg` (quality 1..100, 8 bit), `png` (8/16 bit) or `tiff` (8/16/16f/32 bit) to `output` (its folder must exist); `render_intent="scene_linear"` (32-bit float TIFF, defaulting `bit_depth` to `32` when omitted, with `OutputProfile=(none)`) writes unbounded signed converted linear RGB bypassing DRTs and display trims; returns rich audit metadata (`render_intent`, `effective_drt`, `suppressed_tools`, `actual_view`, `stock_sha256`, `standards_sha256`, `output_profile`, `gamut_compressed`); an existing `output` is refused unless `overwrite`; `write_profile` also saves `<output>.arp`, otherwise none is written; `profile_name="source"` names that profile after the image instead (`IMG.ARW.arp`, or `IMG.arp` with ART's strip-extension option) in the output's folder, ready to reopen the image with; the image's own sidecar is never written (an output in the image's own folder is `out_of_range`, even with `overwrite`) |
| `export_batch(items?, source?, pattern?, profiles?, folder, format, quality?, bit_depth?, name="{stem}", write_profile=false, profile_name="output", overwrite=false, render_intent="display")` | Exports many images into `folder` as `<name>` (`{stem}` = image file name without extension). Give `items` or `source`. Each item `{path, profiles?}` exports its working profile (must be open), or the `profiles` `.arp` files laid over ART's default key by key, as `apply_preset` lays them (no need to open). `source` is a folder: every raw, jpeg or tiff image directly in it (ART's default parsed extensions; not subfolders), in file name order, narrowed by `pattern` (a glob on the file name, any case); the top-level `profiles` are layered over ART's default for each, else each is exported with its working profile (must be open). `render_intent` (`"display"` or `"scene_linear"`, defaulting `bit_depth` to `32` for 32-bit float TIFF with `OutputProfile=(none)`) and rich per-item export metadata work identically to `export_image`. Per-image results: one failing image doesn't stop the others; colliding names fail the call before rendering; an image is never exported over itself (`exists`). With `write_profile` and `profile_name="source"` the folder ends up holding a ready-to-use sidecar set (`IMG.ARW.arp` beside each image's export); an image that lives in `folder` itself fails on its own (its real sidecar is never written). Runs across up to `--workers` in-process `libART` engines (default 2) via `ServerCore` `export` and reports progress per image; a full-size render takes about a second, so where the client's tool timeout is short (30 s) export 10 to 15 images per call (a call the client gave up on keeps running and writes its files) |
| `contact_sheet(images, folder?, label?, columns?, thumb_size=400, record=true)` | `record=false`: a quick look at several frames, one image to read instead of a preview per frame: the same sheet saved as no pass (no number, JSON, `profiles.json` update or comparison; `folder` not needed or used) as a JPEG in the server's temp folder; `columns` defaults to a near-square grid (2 for 2 to 4 frames, 3 for 5 to 9, as wide as the 2576 px Claude shows allow), `index`, `json_path` and `changes` are null. Otherwise renders the open `images` (paths, or a folder standing for the open images in it) from their working profiles as small thumbnails and saves a labelled grid (file name under each frame) as the next numbered pass, `<folder>/sheets/pass-NN[-label].jpg`, with `pass-NN[-label].json` beside it: the images, label, time and per image the profile keys changed since the last pass it was in (numbers with at most 7 significant digits; the same 32-bit float, `6450.7` and `6450.7001953125`, is no change). The result carries a summary of those changes, not the per-frame lists: per image `changed` (a count) and `changes`, grouped by identical change with the frames it was made on. Earlier passes are never overwritten, so any two can be compared. `folder` is where the `sheets` subfolder is created: any existing folder you choose, for example your work folder; do not use the exports folder (the passes would mix with the exports). Without `folder` the call is `out_of_range`, unless an earlier `contact_sheet` call in this session used one (then that is the default); never an export folder; the result's `path` is the sheet to open (with `--inline-previews` the sheet also comes back as an image block). One failing image is a placeholder and an error in its entry. Same render pool and progress as `export_batch`; see [Contact sheets](#contact-sheets) |
| `compare_passes(first, second, folder?, images?, columns=2)` | Puts the same frames of two passes side by side (cut from their sheets; `images`: paths or file names, default every frame rendered in both) and saves `compare-NN-MM.jpg` beside the passes (a repeat gets `-2`, `-3`); returns its `path`. `folder` is the folder that holds the `sheets` subfolder (the one given to `contact_sheet`, not `sheets` itself); default: the folder the last `contact_sheet` call in this session used, else `out_of_range`; with `--inline-previews` the image also comes back as an image block |
| `save_sidecar(path, on_conflict?)` | The only tool that writes the sidecar (named per ART's strip-extension option): atomic, previous one kept as `<sidecar>.bak`. The file holds the profile as ART reads it and writes it back (its own spelling of numbers, file names and setting names; one ART round trip per image), so opening it and saving again leaves it as it is, and the working profile holds the same afterwards. If the sidecar changed on disk since it was loaded, asks the user (merge / overwrite / cancel) when the client supports elicitation; else fails with `conflict` listing the changed keys, and the agent calls again with `on_conflict`. `merge` applies only the agent's changed keys onto the current sidecar. Afterwards the saved file is the new baseline |
| `save_partial_profile(path, dest, overwrite?, exclude?, vs?, verbose=false)` | Writes a partial profile to `dest`; `exists` error if `dest` exists unless `overwrite`; writes nothing if there is nothing to write. The result's `keys` is compact: `{Group: number of keys written}` in file order, plus `total` (a frame with a Color Correction region has about 95 keys, about 7 KB as a list); `verbose=true` makes `keys` the list of every `[Group] Key` instead. `vs` (the result says which was used): `"opened"` (default) writes only the keys the agent changed since load or the last save, so keys the profile came with (its sidecar, or `open_image`'s `profile`) are not in it; `"default"` writes every key that differs from ART's default profile for the image (not `[Version]`), so a preset saved from a frame opened from another preset carries that preset's settings too (any other value: `out_of_range`). `exclude`: `"Group"` or `"Group/Key"` entries left out (unknown name: `unknown_key`); settings that belong to one image (e.g. `Crop`) are usually excluded from a preset for other images; set-wide presets: see the skills below |
| `sample_spots(path, spots, size=32, space="working", stage="source")` | What ART's own spot pickers read: for 1 to 64 `{x, y}` frame pixels per call (the coordinates of `[Crop]`), `avg` and `max` `[r, g, b]` of the `size` x `size` square (2 to 256; a spot's own `size` overrides the call's, and one `sample-spots` call reads one size per run, so spots are grouped by size into runs and come back in request order, each with its `size`), linear 0..65535 before film inversion and `InputGamma`; `space` `working` (white-balanced working profile space) or `input` (pre-matrix input space — RAW bypasses WB, non-RAW linearises input TRC only). Out-of-frame spots are `out_of_range`; more than 16 spots are sampled in runs of at most 16 (one after another, on one engine) and come back as one result in request order, the frame measured once; a failing run fails the call (no partial result) with its error, which says which spots it covered. Step-by-step workflows (film negatives, faded slides): see the skills below. For Live GUI sampling, use `art_sample_spots` in [`tools/mcp/art_mcp_server.py`](../mcp/art_mcp_server.py). Needs an ART build with `ServerCore` / `remotecmd` `sample-spots` (an upstream build without it gives `unsupported`: point `--art-dir` / `ART_DIR` / `ART_LIBRARY` at the fork) |
| `list_print_stocks()` | Lists the built-in Stage 3 Print Projection targets (derived spectral approximations: print films `kodak_2383_v1`, `kodak_2393_v1`; RA-4 papers `kodak_endura_premier_v1`, `fuji_crystal_archive_typeii_v1`, `kodak_portra_endura_v1`, `kodak_supra_endura_v1`, `kodak_ultra_endura_v1`, `kodak_ektacolor_edge_v1`; plus analytic `agx_neutral_v1`) with `id`, `name`, `medium`, `model_type`, `default_view`, `allowed_views`, `method`, `approximation`, `file`, `sha256`, `available`, `unavailable_reason`, `license`, and `attribution` (mirrored by `art-axi stocks` and `art_list_print_stocks`) |
| `validate_print_stock(path)` | Validates a local regular custom `art.print-stock` v1 JSON file inside an authorized root (built-in `print_stocks`, active open image directories, workspace directory, `ART_PRINT_STOCK_ROOTS`, or explicitly attached files; UNC/network paths and non-regular files are rejected before stat/open) via ART and returns its metadata and lowercase `sha256` digest for `[Print Projection] StockSHA256` (mirrored by `art-axi validate-stock` and `art_validate_print_stock`) |
| `image_stats(path?, paths?, max_size=1024, histogram=false, detail?, region?, bins?, lum_min?, lum_max?, stage="display")` | Renders like a whole-image preview (8-bit PNG, crop applied; a holder, a border or bright lamps in the image count in clipping and percentiles, so crop first, or give a `region`) and returns per channel `r`, `g`, `b`, `lum` (0.2126 R + 0.7152 G + 0.0722 B, rounded to the nearest 8-bit value): `clipped_high`/`clipped_low` (fraction at 255/0) and `percentiles` (nearest rank on the 256-bin histogram), as many numbers as `detail` says: `"compact"` (percentiles 0.1, 50, 99.9 %; about 450 characters), `"standard"` (the default for one `path`: adds `mean` and percentiles 1, 5, 95, 99; about 700) or `"full"` (adds `std`, `min`/`max` (lowest/highest value present) and `mode` (most frequent value, the lowest on a tie)). `bins` (only when asked: 8, 16, 32 or 64 fractions of pixels in equal groups of values, dark to light; 16 shows the shape, e.g. a clipped end or a second hump) and `histogram` (256 counts, only when asked) add their fields at any detail; a field that carries nothing (`bins`, `histogram`, `region`) is left out, never null. Also the rendered image's `width`/`height`. `region` `{x, y, w, h}` (fractions of the image as the tool shows it, the same rectangle as `render_preview`'s) measures just that part of the same render; the result's `region` is its pixel rectangle (at least 16 pixels, else `out_of_range`). `lum_min`/`lum_max` (0 to 255, the scale of `lum`; either alone is fine) limit every number to the pixels whose `lum` lies in that band, ends included, within the `region` when one is given: `lum_max` leaves out lamps and speculars so `clipped_high` judges the rest, `lum_min` a black border, and a band of the shadows or the mid-tones gives the colour cast of just that range; `in_band` is the fraction of the measured pixels that the band holds (left out without a band; at least 16 pixels, else `out_of_range`, as for a limit outside 0 to 255 or `lum_min` above `lum_max`). `paths` (1 to 50 images, instead of `path`: neither or both is `out_of_range`) measures many images in one call, the other arguments the same for all, and returns `{items: [{path, stats | error}], failed}` in request order; an image that fails (not open, a render error) is its item's error and the others still come back; `detail` then defaults to `"compact"`. The result's shape differs: with `path` the statistics are the result's top level (`r`, `g`, `b`, `lum`, `width`, `height`, ...); with `paths` they are under `items[i].stats` (each item `{path, stats}` or `{path, error}`). Renders across the in-process `libART` pool (default 2 workers) with progress per image |

`image_stats(..., histogram_image=true)` also returns a viewable native PNG:
overlaid RGB histograms and a separate encoded-value luminance histogram. This
explicit option works without `--inline-previews`. It uses
the same render, region and luminance-filtered pixels as the numerical stats;
there is no additional ART render. Raw 256-bin arrays remain omitted unless
`histogram=true` is also requested.

The horizontal axis is the 8-bit encoded output value (0–255), not linear light
or film density. The vertical axis is percentage of measured pixels per bin,
linear and shared by RGB and luminance within each chart; its maximum can differ
between images, so compare the labelled scales rather than peak heights alone.
Batch calls return one filename-labelled chart per successful item in request
order; failed items have only their usual error. Defaults and structured result
shapes are unchanged. Reload the MCP server after updating to expose the option.
Histograms support visual comparisons, not automatic quality verdicts.

### Film pipeline stages

`sample_spots` and `image_stats` take a `stage` so one film conversion can be
read at different points without extra tools:

- `sample_spots(stage=...)`: `source` (default; linear 0..65535 before any
  film inversion, in `space` working or input) or `converted` (linear
  working-space RGB right after film and colour conversion, before exposure
  and grading; may be negative or above 65535). The result carries `stage`,
  `unit` (`linear_65535`) and, for `converted`, `film` and `w`. `space` is for
  `source` only. `art-mcp-render` calls `ServerCore` `sample-spots <size> <space> <x1>
  <y1> ... --stage <stage>` via `libART` (for Live GUI sessions, use
  `art_sample_spots` in [`tools/mcp/art_mcp_server.py`](../mcp/art_mcp_server.py),
  which calls `ART --cmd sample-spots`). An older ART build without these
  verbs or stages gives `unsupported`.
- `image_stats(stage=...)`: `display` (default, everything above), `converted`,
  `projection_input`, or `projected`: `ServerCore` `stage-stats --stage <stage>
  --bins <n> --maxsize <n> [--region x0,y0,x1,y1]` (and `--preview <out.jpg>`
  for `render_preview(stage="converted")` only; with `--file <image> --profile
  <arp>` where `get-version` reports `stage_stats_file`, so that the image is
  decoded once and not opened) returns per channel `min`, `max`,
  `mean`, `p01`, `p50`, `p99`, `negative_frac`, `above_one_frac`, `nonfinite`,
  underflow/overflow (`below`/`above` for `converted`; `underflow_count`/
  `overflow_count` for `projection_input`/`projected`), and (with `histogram`)
  `bins` counts (2..1024, default 256, carried on the wire under top-level `bins`
  and per-channel `hist`, with `histogram` accepted as a backward-compatible alias;
  display mode uses channel `histogram` for 256 raw counts and `bins` for normalized
  fractions) over the fixed `range` [-6553.5, 131070],
  plus top-level `unit`, `width`/`height`, `source_width`/`source_height`,
  `any_above_one_frac`, and `all_above_one_frac`. `converted` adds `w`,
  `floor_hit_frac`, and `pre_tone_*`; `projection_input` (`domain: "scene_edited"`)
  and `projected` (`domain: "display_linear"`, requiring Print Projection enabled)
  add `domain`, `working_profile`, `region`, `sampled`, and regional
  `projection_metrics` (`pixel_count`, raw hit counts `negative_virtual_count`,
  `hd_low_hits`, `hd_high_hits`, `agx_low_rail_hits`, `agx_high_rail_hits`,
  fractions, and resolved `actual_view`, `effective_drt`, `stock_sha256`,
  `standards_sha256`).
  `max_size` box-downscales in linear light (0 = full size; `art-axi stats --size 0`);
  `region` is fractions of the cropped frame. `detail`, `lum_min` and `lum_max` are
  display-only. `histogram_image` draws R/G/B over the stage range. For headless
  `ART-cli --server` sessions through
  [`tools/mcp/art_mcp_server.py`](../mcp/art_mcp_server.py), use `art_stage_stats`
  directly.

See the film-negative skill's "Observing each stage".

A whole `get_profile` is about 15k tokens (over 500 keys), which adds up over a
roll. `groups` returns only the named `[Group]`s (a curated tool is in when a
group its fields live in is), and `changed_only` only what differs from ART's
default profile for the image (the one `open_image` starts from without a
sidecar; whatever is not listed equals it); together they combine. The default
is resolved once the first time `changed_only` needs it for an opened image,
then cached (via `libART` `apply :default` + `get-params`, kept until
the image is reopened or reset).

`edit_profile` returns the change set, not the profile:

```json
{"changed": {"Film Negative": {"BlackMode": "luminance_black"}, "RAW Bayer": {"Method": "amaze"}},
 "implied": {"Film Negative": {"Enabled": "true"}},
 "drawn": {"curve1": [[0, 0], [0.125, 0.0112], "...", [1, 1]]},
 "warnings": []}
```

`changed` and `implied` are `[Group]` -> `Key` -> new value (the shape of
`raw`); a key is in one of them, never both (`implied`: not asked for; re-setting
a value is not a change). `created` is `[Group]` -> descriptions of what the
call created, each with the number of keys ART filled in at their defaults:
`region 2 (78 keys at their defaults)`, `region 2 mask shape 0 (5 keys at their
defaults)` (regions count from 1, shapes from 0, as the request's lists do);
those keys are in the profile but not in `changed`, which has only the ones the
request set (and `implied` the ones it caused). `drawn` is the line ART draws for each tone curve the
call set (as `get_profile` reads it back, so no read is needed after a curve).
`full=true` adds `profile`, the groups the call touched in the `get_profile`
format; it is several times the rest of the result (without it the field is
left out, not sent as `null`).

With `paths` (1 to 50 open images, instead of `path`; both or neither is
`out_of_range`, as is `full`) the same edit goes to every image, each its own
change, and the
result is one compact entry per image instead of a change set each:

```json
{"items": [{"path": "A.ARW", "changed": 2, "implied": {"Film Negative": {"Enabled": "true"}}, "warnings": [], "error": null},
           {"path": "B.ARW", "changed": null, "implied": {}, "warnings": [], "error": "not_open: B.ARW is not open; call open_image first"}],
 "failed": 1}
```

`changed` counts the values asked for that changed in that image (0: it had
them already); the values are not listed, so
use one image's call to see them. An image that can't take the edit (not open,
a key it lacks, a crop outside its frame, any error a single-image edit has)
is its own `error`, `<code>: <message>`, its profile is untouched and the
others still change. Runs
up to two images at once. For a set (a roll's base settings, its ratios, a
group's output level): one call instead of one per frame.

With `items` (1 to 50 entries `{path, adjustments?, raw_edits?}`, instead of
`path` or `paths`; more than one of the three, or none, is `out_of_range`, as is
`full`, and an `adjustments` or `raw_edits` beside `items`: they go in each
item) each image gets its own edit, for the values that differ per frame (its
white balance, its reference and level, its black point), and the result is the
same compact `{items, failed}`: one entry per item, in request order, with the
path as given. Each item is its own change as for `paths`, and one that fails is its own `error` while the others still change.
Two items for the same image are applied in order, each as its own change, so the second sees what the first set; items for
different images run as above (up to two images at once). The item has
exactly `path`, `adjustments` and `raw_edits`; any other field is a schema error
before anything changes.

`color_correction` grades RGB-mode regions (`regions[0]` is ART's region 1; a
`null` entry is a region that isn't typed, other modes and non-area masks stay
under `raw`): each region has `r`/`g`/`b` `{slope, offset, power}` and an
optional `mask` (area mask: `inverted`, `feather`, `blur`, `shapes` of
`rectangle` or `gradient` in ART's own coordinates: position -100..100 from edge to edge,
0 = image centre; width/height 100 = the image's size). Values are linear working-space: per channel
`v = v*slope + offset/2`, then `v = (v/pivot)^(1/power)*pivot`: the slope acts
before the power and the stored `power` is the inverse of the exponent (0.5
squares the channel). An inverted mask affects everything outside its shapes.
Regions and shapes are matched by position and the first one past the end
appends; a new region or shape is written with every key ART saves (ART's loader
would skip an incomplete one), the ones the request doesn't set at ART's
defaults, which the result counts under `created` instead of listing. Setting `r`/`g`/`b` switches the region to RGB mode
and turns the tool on (listed as `implied`).

`film_negative` uses the upgraded physical **NamiColor** log-density engine as its
sole inversion model (legacy power-law keys such as `Method`, `RedRatio`,
`GreenExponent`, `BlueRatio`, `RefInput`, `RefOutput`, `BackCompat`, and
`RedBase`/`GreenBase`/`BlueBase` were removed and are safely ignored when present
in older `.arp` files). `film_type` is `negative` or `reversal`; `color_space`
(`working`/`input`) selects the conversion basis (`sample_spots` reads linear
values in that basis).

After pre-log veiling-flare subtraction (`flare`, `[r,g,b]` in `0..0.5`),
transmission clamping (`transmission_floor`, `> 0` and `<= 0.5`, default
`1/65535`, stored in `TransmissionFloor`), `-log10`, and optional 3x3 density
decoupling (`matrix_preset` = `identity` | `status_m_reference` | `custom`,
`matrix`: nine row-major coefficients in `-10..10`, with `matrix_basis` binding
required for non-identity presets), each channel computes `log10` exposure `h`
relative to `cineon_reference_white` (`W`, `1e-6..1e6`, default `0.9`):

- When `hd_curve_r`/`hd_curve_g`/`hd_curve_b` is non-empty (at least 2 `[d, h]`
  pairs with strictly increasing `d`; `[]` = linear mid-scale), Fritsch-Carlson
  PCHIP maps analytical density `D_ana` directly to `h` (with optional affine
  trim via NamiColor shift/gain).
- When `hd_curve_*` is empty (the default for uncalibrated rolls), NamiColor
  computes `q` from `namicolor_input_gain` (`0..2`, strictly `> 0` when
  `film_type` is `negative`, default `1`),
  `namicolor_master_gain` (`-0.5..0.5`, default `0`), `namicolor_master_shift`
  (`-1..1`, default `0`), `namicolor_black` (`[r,g,b]`, `-0.5..0.5`),
  `namicolor_gain` and `namicolor_shift` (`[r,g,b]`, `-1..1`), and optional
  `namicolor_fit_base` / `fit_base_anchor` (`code95`: `q=0 -> 95`; `legacy`:
  `q=0 -> 85.25`), then `h = (1023*q - 685)/300`.

Exposure recovery is controlled by `black_mode`:

- `open_linear` (default for new profiles): `E_film = W * 10^h` (strictly positive open-domain
  linear).
- `luminance_black`: hue-preserving working-space luminance black subtraction
  (exact zero at `Y == c0`).
- `cineon_channel`: per-channel Cineon black subtraction (also preserved as the
  default when loading or overlaying legacy profiles that explicitly contain
  `Method=namicolor` without `BlackMode`).

Finally, optional `color_matrix` (nine finite row-major floats, default identity)
applies the linear scene-referred 3x3 colorimetric matrix `E_scene = color_matrix * E_film`.

Typed edits validate the complete effective NamiColor settings atomically: all
numbers must be finite and every denominator `1 - gain - master_gain + black`
strictly positive. `input_gamma` (`0.5..2.8`, default `1`) is a source decoding
override for explicitly unprofiled non-RAW scans (`InputProfile=(none)`).
`calibration_note` is optional free text kept with the profile.

All new physical fields (`black_mode`, `color_matrix`, `hd_curve_r/g/b`) are
strictly optional with clean defaults, keeping uncalibrated roll workflows
minimal and ergonomic. Use the rebuilt ART and restart existing MCP server
processes to load the updated typed schema.

`tone_curve` takes `mode`, `mode2` (omitted = same as `mode`; `get_profile`
always reports the effective one), `histogram_matching`, `contrast` (-100..100: ART's
analytic contrast curve, a power curve pivoting on middle grey 0.18 or Log
Encoding's target grey, never overshooting; use it for an S-curve instead of
curve points), and `curve1`/`curve2` as `{"type": "spline"|"catmull_rom"|"nurbs", "points": [[x, y], ...]}` (2 to 32
points in 0..1, x strictly increasing) or `{"type": "linear"}`. x and y are sRGB-gamma-encoded
0..1, roughly `image_stats` 8-bit values / 255. Curves read back as
`{"type", "points", "drawn"}`; parametric or unparseable curves stay under `raw`.
`drawn` is the line ART's curve editor draws through the points (a port of ART's
own `DiagonalCurve`): `[x, y]` at x = 0, 0.125, ..., 1, y to 4 decimals (`null`
for a NURBS with 3+ points, which isn't computed; omitted for `linear`). It is
read-only: sending it back is allowed and ignored, so `get_profile` output
round-trips; `edit_profile` returns the `drawn` line of each curve it set. A
spline can wiggle or overshoot, so `edit_profile` warns for a
curve it set that clips to 0 or goes above 1 (ART clamps only below 0) or
reverses, with the x range (e.g. `curve2 reverses for x 0.86-0.95`). ART
resamples the curve before applying it, so `drawn` is close, not bit-exact, to
what the image gets.

Errors come back as tool errors whose text starts with a code: `not_open`,
`not_found`, `unknown_key`, `render_failed`, `timeout`, `conflict`, `exists`,
`out_of_range` (adjustment value outside its range, or a spot outside the frame; nothing is clamped), `unsupported` (the ART build lacks a fork verb or stage such as `sample-spots` / `stage-stats`), and
for metadata `metadata_unavailable` (ART build lacks `get-metadata`), `metadata_failed`, `invalid_tag`.

`render_failed` carries ART's error message when `libART` (`ServerCore`) fails a
command or fails to produce the expected output file.

Robustness: calls about one image run one at a time (per-image lock), and Render
pools up to `--workers` in-process `libART` engines (default 2), reusing RAW
decodes and incremental pipeline caches across calls. On startup the server deletes `art-mcp-<pid>`
folders in the temp folder whose process is gone.

Results of `get_profile`, `edit_profile` and `describe_adjustments` carry a
`warnings` list when ART's profile version is newer than the schema's
(`PPVERSION` 1047); edits keep working. A film-negative edit never raises a
sidecar's `[Version]`.

## Previews

`render_preview` writes a JPEG (quality 85) into `%TEMP%/art-mcp-<pid>/` and returns its path.

- `max_size` (1 to 2576, default 1024): long edge in pixels. 2576 is the most Claude
  displays without downscaling. Anything else is `out_of_range`.
- `region` `{x, y, w, h}`: fractions (0 to 1) of the image; renders just that area
  via `ServerCore` `preview --scale ... --crop x,y,w,h`, shrunk only to fit
  `max_size`. The working profile is untouched. Fractions are of the image as
  previewed: of the working profile's crop when it has an enabled one, else of
  the whole frame (the raw image after coarse rotation and the raw border). The
  frame size is read once via `libART` `get-info` and cached per image file and
  frame-defining profile groups.
- `output`: an absolute path to a `.jpg` (its folder must exist) to write the
  preview to instead of the temp folder; the result's `path` is that file and the
  server keeps no copy. An existing file is `exists` unless `overwrite=true`; the
  image itself is never replaced (`exists`), a relative path or another extension is
  `out_of_range`. Checked before anything renders.
- `inline`: true also returns the image as an MCP image block, next to the path (it is
  shown directly, no file read); false returns the path only. Default: the
  `--inline-previews` launch flag (off unless given), so `claude mcp add art-render --
  uv run --directory <repo>/tools/art-mcp art-mcp-render --inline-previews` turns it on for
  every call.
  It also returns `contact_sheet` and `compare_passes` images directly. Enable this
  flag for clients whose file reader does not display JPEGs reliably, then reload
  the MCP server. A saved path or JPEG bytes returned as text are not a visual review.
- `marks` `[{x, y, size?, label?}]`, up to 64: draws a box on the preview at
  each FRAME-pixel position, the coordinates `sample_spots` and `crop` use.
  `size` (2 to 256, default 32)
  is the square `sample_spots` would read; the box is a light ring just outside it and a
  dark one outside that (readable on dark and on light content; what is inside the square
  stays as it is) with a tab on its top left corner that says the mark's number, 1..n in
  request order, or its `label` (at most 4 characters). A square is at least one preview
  pixel, so its centre is where the spot is at any preview size. A mark outside the
  frame is `out_of_range`. Marks are placed on what the preview shows, so with a
  crop or a `region` the positions shift and scale with it, and a mark wholly outside
  it is not drawn (`warnings` counts them and says which). The picture is re-saved as a
  JPEG (quality 92, colour profile kept); the result carries `warnings` only when there
  is something to say, among them that the picture is not the shape of the area it should
  show (then the marks may be misplaced).
- Looking at several frames: one `contact_sheet(record=false)` (see below) is one image
  to read instead of a preview and a read per frame.
- In-process `libART` previews (`ServerCore` `preview --scale ... --crop ...`)
  reuse each pooled `EditSession`'s decoded RAW and incremental pipeline caches,
  so repeated edits and previews of an open image avoid re-decoding from disk.

## Contact sheets

`contact_sheet` is for judging a whole roll at a glance and keeping a record of
how it got there. Each call is one *pass*:

```
<folder>/sheets/
  pass-01-first-inversion.jpg      the grid (JPEG, quality 85)
  pass-01-first-inversion.json     what the pass holds
  pass-02-roll-ratios.jpg / .json
  compare-01-02.jpg                compare_passes(1, 2)
  profiles.json                    bookkeeping (below)
```

- Frames are rendered like a whole-image preview (in-process `libART` `preview
  --scale --crop`, long edge `thumb_size`, 32 to 1024, default 400) from the
  working profiles as they are when the call starts, across up to `--workers`
  engines (default 2). `columns` frames per row (default
  6, at most 20); the sheet gets a title line (pass, label, time) and each frame
  its file name. Claude shows at most 2576 px on the long edge: a bigger sheet
  carries a `warnings` entry, and fewer images or a smaller `thumb_size` keeps
  the frames full size.
- `record=false` makes the same sheet as a quick look and keeps nothing of a
  pass: no number, no JSON, no `profiles.json` update, no comparison with
  earlier passes (`changes`, `index` and `json_path` are null; `changed` and
  `since_pass` null on every image), and `folder` is neither needed nor used.
  The JPEG is a new file in the server's own temp folder, named and removed
  like a preview (`%TEMP%/art-mcp-<pid>/sheet-NNNN.jpg`). `columns` then
  defaults to a grid about as wide as high, `ceil(sqrt(frames))`, narrowed so
  the sheet is at most 2576 px wide: 2 to 4 frames in 2 columns, 5 to 9 in 3
  (2 at `thumb_size` above 848), so 2 to 6 frames at `thumb_size` 700 to 1000
  read as one image with one file read. Pass `columns` to choose.
- Numbers come from the files already in `sheets` (highest + 1), so a new
  server process carries on. The label becomes part of the file name
  (letters, digits and `_`; anything else turns into `-`) and is kept as given
  in the JSON.
- The JSON: `index`, `label`, `time` (local, ISO 8601), `sheet`, `thumb_size`,
  `columns`, `width`, `height` and `images`, each with `path`, `name`, `box`
  (`[x, y, w, h]` of its frame on the sheet), `error`, `since_pass` and
  `changes`: the `{group, key, before, after}` of every profile value that
  differs from the last pass this image was in (`[]` when none, null the first
  time). Values are shown normalised: a decimal (also each `;`-separated
  token of a curve or `r;g;b;` list) with at most 7 significant digits (what a
  32-bit float holds), so ART's `1.3700000000000001` and `6450.7001953125`
  read `1.37` and `6450.7`; integers and other text as they are. ART keeps
  many numbers as 32-bit floats and writes back a different spelling of the
  number typed (`6450.7` comes back as `6450.7001953125`), which is not a
  change: two numbers that differ by less than a millionth of the larger one
  are the same value (integers are compared exactly; a zero is only the same
  as a zero), and so are two lists of equal tokens with or without the final
  `;`. `profiles.json` holds each image's complete
  working profile as of that pass, as ART wrote it, which is what the next
  pass is compared with; it is rewritten each pass and is not a pass record.
- The tool result is smaller than that JSON: the images carry `changed`
  (the number of `changes` they have, null when there is nothing to compare
  with) instead of the lists, and the result's `changes` groups the identical
  change made on several frames into one entry,
  `{group, key, before, after, images: [file names]}` (`images` null for a change made on every
  frame of a pass of more than 4 frames: the names would only repeat), the most shared first
  (then by group and key), at most 25 entries with `more` counting the rest
  (a `warnings` entry then names the JSON, which has every change per frame).
  A first pass (or one where no image had an earlier pass) has `changes` null
  and `changed` null on every image; with earlier passes but no difference it
  is `{"groups": [], "more": 0}`. A frame new to the roll counts for nothing
  in it.
- A pass is never overwritten: files are created exclusively and an
  unwritable pass leaves nothing behind. Two overlapping calls get different
  numbers.
- Where: `folder` is where the `sheets` subfolder is created: any existing
  folder you choose, for example your work folder. Do not use the exports
  folder: the passes would mix with the exports. Without `folder` the call
  fails with `out_of_range` and says so, unless an earlier `contact_sheet`
  call in this session saved a pass in one (then that folder is the default,
  for `compare_passes` too); the folder of an `export_batch`, the source
  images' folder and the temp folder are never a default.

## Command line (`art-axi`)

`art-axi` runs the Render operations from a shell, for agents that call
commands instead of MCP tools. It follows [AXI](https://axi.md): output is
[TOON](https://toonformat.dev) on stdout, errors too (`error`, `code`, a `help`
line with the command that fixes it), exit code 0 / 1 (the operation failed) /
2 (bad usage: an unknown flag is rejected by name with the valid ones listed),
progress on stderr, no prompts. `art-axi` alone lists the open images;
`art-axi --help` the commands; `art-axi <command> --help` one command with
examples; `--version` answers without loading the CLI.

```sh
uv run --directory tools/art-mcp art-axi open /raw/IMG_1.ARW
uv run --directory tools/art-mcp art-axi edit /raw/IMG_1.ARW --set Exposure/Compensation=0.5
uv run --directory tools/art-mcp art-axi preview /raw/IMG_1.ARW --size 800   # prints the JPEG's path
uv run --directory tools/art-mcp art-axi save /raw/IMG_1.ARW
```

Commands: `open`, `close`, `reset`, `profile` (default: only values that
differ from ART's default; `--all` for every one), `edit` (`--set
Group/Key=value`, `--adjust '<json>'`, or `--items <file>` for a different edit
per image: the JSON list `edit_profile` takes as `items`, `-` for stdin), `describe`, `preview`, `stats`,
`sample`, `save`, `export` (one `--out` file, or several images into
`--out-dir`), `inspect`, `sheet` (a contact sheet to look at; `--record
<folder>` saves it as a numbered pass), and `server` (`start`, `stop`, `status`
for managing a persistent `ART-cli --server` process). `stats --set` measures values without
storing them, and `stats --sweep Group/Key=0:1:0.1` measures a range in one call,
over several images taking the worst one per value. `partial` writes an
image's values as a partial profile and `preset` lays one over open images,
listing every value that changed (ART's loader can reset keys of a group the
preset doesn't list); `compare` puts two recorded `sheet` passes side by side.
`open <folder>` opens the images in it. Every MCP tool has a command
(`tests/test_axi_parity.py` keeps it so).

Working profiles live on disk in a state folder (`ART_AXI_HOME`, default
`%LOCALAPPDATA%\art-axi` or `~/.local/state/art-axi`), so an image stays open
across runs until `close`, runs about one image wait for each other (a lock file
per image), and previews stay a day. To keep decoded RAWs and pipeline caches
warm across shell invocations, run `art-axi server start` (which detaches an
official `ART-cli --server`; check or stop it with `art-axi server status` and
`art-axi server stop`): `art-axi` automatically connects to a running
`ART-cli --server` over its Unix domain socket (`ART_SERVER_SOCKET`, or the
platform default) and falls back cleanly to in-process `libART` when no server
is running. `--art-dir <folder>` works on every command; `libART` and `ART-cli`
are found as for the Render server (`ART_DIR`, `ART_LIBRARY`, `PATH`, newest
install).

Commands that work on open images take paths, a folder (the open images
directly in it: one roll), or `--all`. `--all` is every image open in the state
folder, whatever roll or session opened it, so `edit`, `reset`, `save` and
`export` refuse it when the open images are in more than one folder; give the
roll's folder instead. Close a roll when done with it (`close <folder>`), and
give jobs that must not see each other their own `ART_AXI_HOME`.

## Skills

`skills/` holds Claude skills that teach an agent a workflow with these tools
(workflow knowledge that stays out of the tool descriptions, which describe the tools generically):

| Skill | For |
|---|---|
| `film-negative` | Agent-led, physical NamiColor negative conversion: uncalibrated pooled roll-fit workflow with a soft toe at the film base, optional ColorChecker calibration (`HDCurve*` + `Matrix` + `ColorMatrix`), exposure-normalized comparisons, scene adaptation and final positive rendering |
| `faded-slide` | Restoring faded colour slides: per-channel power-law fit against neutrals with `color_correction`, edge fading with masked regions |

The negative skill provides a general observation-and-comparison workflow
using the existing ART tools. Detailed equations, coordinate conventions and
encoding constraints live in its `reference.md` for consultation as needed.
Adjustment choices and completion depend on the actual images and requested
output, not a fixed parameter recipe or automatic quality verdict.

Install for Claude Code by copying or symlinking the skill folder into your
user skills (all projects) or a project's skills:

```sh
# user level
mkdir -p ~/.claude/skills
cp -r <repo>/tools/art-mcp/skills/<skill> ~/.claude/skills/
# or: ln -s <repo>/tools/art-mcp/skills/<skill> ~/.claude/skills/<skill>

# one project
mkdir -p <project>/.claude/skills
cp -r <repo>/tools/art-mcp/skills/<skill> <project>/.claude/skills/
```

On Windows (PowerShell) use `Copy-Item -Recurse` into `$HOME\.claude\skills`
(a symlink needs developer mode or an admin shell). Restart Claude Code; the
skill loads when a request matches its description (e.g. "invert this negative
scan", "fix the colour of this faded slide"). The skills need the `art-render` server above (and an ART build with
`sample_spots`).

## Measuring a run

To see what an agent really did with `art-mcp-render`, whatever client drove it (Claude Code, omp,
another), set `ART_MCP_CALL_LOG` to a file in the environment the client starts the server
with (`claude mcp add -e ART_MCP_CALL_LOG=<file> ...`, or `env` in the server's `.mcp.json`
entry). The server then appends one JSON line per tool call, when the call ends; multiple
processes can share one file. Without the variable nothing is logged and nothing is added to the server.

```json
{"t":"2026-10-05T10:00:02.500Z","server":"art-render","tool":"edit_profile","ms":31.4,"ok":false,"error":"out_of_range","args":{"path":"C:\\raws\\a.ARW","raw_edits":[["group","key","value"],["group","key","value"],"...+10"]},"result_chars":212,"images":0,"in_flight":2}
```

- `t` is when the call arrived (UTC, milliseconds); `ms` how long it took, to completion
  (an async tool such as `export_batch` or `contact_sheet` included); `in_flight` how many
  tool calls were being handled when it started, itself included, so parallel calls show up.
- `ok` and `error`: the leading code of a tool error (`not_open`, `out_of_range`, ...), or
  `invalid_arguments` (the schema refused the arguments), `unknown_tool`, `exception` (the
  tool crashed), `cancelled`; null when `ok`.
- `result_chars` is the length of the result's text as the client gets it (the compact JSON
  of the structured result, else the text content), `images` the number of image contents:
  what each call cost the agent to read.
- `args`: the argument names with their values cut down: strings to 120 characters, lists to
  their first two items and `"...+<more>"`, dicts to their key names. Nothing from the
  environment is logged.
- A log that can't be written (an unwritable path) is reported once on stderr and the
  calls carry on; a missing folder is created.

```sh
uv run --directory <repo>/tools/art-mcp python -m art_mcp.calllog summarise <file>
```

prints the calls and wall time (first arrival to last completion), the number of tools used,
the most calls in flight at once, the images, calls, errors, result characters and time per
tool (most calls first), the largest results, the first five errors with their codes, and
the SEQUENCE of tools in order of arrival with runs collapsed
(`open_image x12, edit_profile x12, ...`). `--json` prints the summary as JSON.

To compare two runs, summarise each and read the reports side by side: the totals line, the
per-tool table and the sequence show at a glance which tools one agent used that the other
did not, how often it looked (`render_preview`, `contact_sheet`), what it asked for and
where it failed, and whether it overlapped calls.

## Development

The typed curated-tool modules (`curves.py`, `colorcorrection.py`, `filmnegative.py`)
live at the package root next to `schema.py`/`profile.py` and hold the tool-specific
compile/read/maths, while `profile.py` stays pure. `contactsheet.py` composes the
sheets and `marks.py` draws the marks of `render_preview` (both Pillow only).

Layout of the Render server (`art_mcp/render/`), in three layers:

- **Operations** (plain Python, no MCP): `session.py` holds `RenderSession`
  (per-image locks, pooled `ArtBackend` / `LibArtBackend` calls, `get-info`
  frame measurement) over a
  `ProfileStore` (`store.py`; `MemoryStore` keeps the working profiles, the
  loaded baseline for save's conflict check and the frame-size cache in the
  process, another store can keep them elsewhere). The `*_ops.py` modules
  (`profile_ops`, `preset_ops`, `preview_ops`, `export_ops`, `save_ops`, `metadata_ops`,
  `sampling_ops`, `sheet_ops`) hold one function per tool, taking the session first and the
  tool's arguments, returning the tool's Pydantic result and raising
  `RenderError(code, message)` (`errors.py`). Callable without MCP.
- **Tools**: the `*_tools.py` modules each have a `register(server, session)`
  adding thin MCP adapters over those operations (`adapter.py` turns a
  `RenderError` into the tool error `<code>: <message>`). What only MCP can
  do stays here: inline preview images, asking the user about a save
  conflict.
- **Wiring**: `server.py` builds the session and registers the tools.

An operation reaches a working profile only through `with session.image(path)
as wp:`, which holds that image's lock; after changing one it calls
`session.commit(wp)`.

```sh
uv run pytest                      # unit + fake-backend tests
uv run ruff check art_mcp tests    # lint (rules in pyproject.toml)
ART_MCP_TEST_RAW=/path/to/raw uv run pytest tests/test_integration_art.py
```

The integration tests copy the raw to a temp folder, exercise real `libART`
(`ServerCore` / `EditSession`), and are skipped when `libART` or
`ART_MCP_TEST_RAW` is missing.
