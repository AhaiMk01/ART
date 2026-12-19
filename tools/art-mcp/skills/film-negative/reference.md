# Film negative reference

The skill gives the procedure; this file gives method equations, diagnostics, and evidence limits. ART converts colour negatives with physical **NamiColor** only.

## Viewing previews

ART can return previews as native MCP image blocks, so a client need not decode a
JPEG file through its file reader. `render_preview(inline=true)` does this for a
call; starting `art-mcp-render` with `--inline-previews` also returns contact
sheets and pass comparisons as images. Restart or reload the MCP server after
changing its launch options.

Use a successfully displayed image for visual decisions. If a file reader
returns JPEG bytes as text, use the native image response to restore viewing
before continuing. An image block confirms delivery, not correct interpretation:
check the visible content, and use larger or smaller-group views when a sheet
does not resolve the question.

## Per-frame geometry

A shared camera/light/input basis is a radiometric assumption, not registration.
Film transport can change position, scale and angle relative to the sensor.
Inspect each frame's picture boundaries and orientation before using its content
for estimation. An uninverted or temporary positive view can clarify uncertain
edges; choose the view from the question being investigated. RAW decoding and
input colour management still influence the view and the samples.
For each frame:

1. Inspect its uncropped view and locate all four picture boundaries. A common
   film format is only an aspect-ratio hint. Automatic thresholds propose a
   boundary; bright sky, white walls and dark scene edges can defeat them.
2. Set upright coarse orientation first; use people, readable text and gravity
   or building lines where available, rather than the sensor's aspect ratio.
   Apply coarse rotation in a separate edit before the crop request: crop
   bounds are checked against the active frame. Coarse rotation is the raw edit
   `[Coarse Transformation] Rotate` = `0`, `90`, `180` or `270`, in degrees
   clockwise and added to the camera's orientation tag. Render to confirm that
   orientation before measuring the rectangle.
   Identify the crop in that resulting frame. If alignment needs fine rotation,
   inspect the transformed result. Choose any inward margin from that frame's
   edge uncertainty, not a fixed pixel inset copied across the roll.
3. Apply the measured rectangle per frame with `items`. Check `failed` and
   each item's `error`, then confirm the stored rotation and crop with
   `get_profile`; a returned batch result alone does not mean the edits applied.
   Inspect all four edges and corners at adequate preview size. Correct white
   strips, holder or rebate; preserve actual scene content. Check rounded
   picture corners as well as the straight edges.
4. Keep enough geometry evidence to explain the chosen framing and revisit an
   uncertain edge. After inversion, inspect any newly visible borders and
   correct the geometry before trusting content-derived adjustments.
5. Revisit sampling locations when geometry changes; locate references
   separately in each frame. Refresh cropped statistics and neutral proposals,
   and refit adjustments derived from excluded borders. Interior pre-inversion
   samples remain usable when their material and full-frame coordinates are
   still valid.

For an unwarped cropped preview in the same coarse-rotated frame as the picker:

```
x = crop.x + px * crop.w / preview_w
y = crop.y + py * crop.h / preview_h
```

Use that frame's crop and actual preview dimensions. Fine rotation or perspective
warps invalidate this simple mapping; use an unwarped sampling view instead.
`sample_spots` ignores crop, so a verified base patch may be sampled outside the
final crop without leaving an unwanted border in the delivered picture.

## NamiColor and the processing basis

Keep input characterization, inversion, and display rendering separate:

```
RAW decode & preprocessing (or non-RAW decode)
-> input TRC linearization (`ColorSpace=0` INPUT: TRC-only / raw sensor RGB;
   `ColorSpace=1` WORKING: input profile -> working RGB)
-> InputGamma (unprofiled non-RAW scans only, default 1.0)
-> Flare subtraction & TransmissionFloor clamp
-> scan density D_c = -log10(max(t_c - Flare_c, TransmissionFloor))
-> optional density decoupling matrix M_D (`Matrix`, pivot 0.7):
     D_ana = 0.7 + M_D * (D - 0.7)
-> per-channel log10 exposure h_c relative to W (`CineonReferenceWhite`):
     * if HDCurve{R,G,B} has >= 2 knot pairs:
         h_c = (pchip_c(D_ana_c) + shift_c) / den_c
     * else (linear mid-scale NamiColor):
         q_c = (q0_c + shift_c) / den_c
         h_c = (1023 * q_c - 685) / 300
-> exposure recovery (`BlackMode`: open_linear | luminance_black | cineon_channel)
-> linear scene colorimetric matrix M_RGB (`ColorMatrix`): E_scene = ColorMatrix * E_film
-> scene exposure & upstream colour grading in working RGB
-> Stage 3 DRT: either `[Print Projection]` (suppresses `[LogEncoding]`, `[Film Simulation]`, `[ToneCurve]`)
   or legacy `[LogEncoding]` / `[Film Simulation]` / `[ToneCurve]`
-> optional display trims (`[RGB Curves]`, `[Luminance Curve]`, `[SoftLight]`, `[Local Contrast]`, `[Black & White]`)
-> destination gamut compression (when Print Projection active) & output ICC / display export
```

Three kinds of settings act in this chain; keep them apart when reasoning and
when reporting:

- **Encoding / black convention**: Cineon constants `95` and `685`, `b = 10^(-590/300)`,
  `CineonReferenceWhite` (`W`, default `0.9`), `TransmissionFloor` (default `1/65535`),
  and `BlackMode` (`open_linear`, `luminance_black`, `cineon_channel`).
- **Channel / physical conversion**:
  - Uncalibrated roll workflow (primary): `NamiColorInputGain`, `NamiColorGain`,
    `NamiColorShift` from `scripts/pooled_fit.py` (master and black terms `0`,
    `NamiColorFitBase=false`, empty `HDCurveR/G/B`, identity `Matrix` and
    `ColorMatrix` unless justified).
  - Calibrated workflow (optional): `Matrix` ($M_D$), `HDCurveR/G/B`, and
    `ColorMatrix` ($M_{\text{RGB}}$) from `scripts/calibrate_film.py` (`.filmcal.json`),
    with `NamiColorGain=0;0;0`, `NamiColorShift=0;0;0`, master/black `0`,
    `NamiColorFitBase=false`.
- **Aesthetic grading & Stage 3 display rendering**: scene `Exposure.Compensation`
  sets scene brightness; Stage 3 `[Print Projection]` (neutral `agx_neutral_v1`
  or spectral print stock) or `[ToneCurve]` handles display rendering. Brightness
  and display contrast belong here, never in NamiColor master/black sliders.

### Input linearization, `embedded_icc`, and `resolved_input_trc`

Always inspect `get-info` / `inspect_image` before fitting and record both
`embedded_icc` (`bool`) and `resolved_input_trc`:

| `resolved_input_trc` | Meaning | Guidance |
|---|---|---|
| `raw_linear` | Demosaiced linear RAW sensor data | Use `InputGamma=1`. With `ColorSpace=1` (WORKING), disable DCP hue/sat map & look table (`ApplyHueSatMap=false`, `ApplyLookTable=false`) before fitting. With `ColorSpace=0` (INPUT), ART inverts directly on demosaiced linear sensor RGB before camera WB/matrix. |
| `embedded_icc` | Non-RAW image linearized via its embedded ICC profile TRC | Use `InputGamma=1`. With `ColorSpace=0` (INPUT), ART applies ONLY the embedded ICC TRC before `-log10` (no pre-inversion RGB matrix, and does not push the inverted positive back through the input TRC). |
| `explicit_profile` | Non-RAW image linearized via an explicit input ICC profile | Use `InputGamma=1`. Verify the assigned profile matches the scanner's actual encoding. |
| `linear_icc` | Non-RAW image whose embedded or explicit ICC profile has an identity/linear TRC | Use `InputGamma=1`. Linear passthrough confirmed by ICC TRC. |
| `srgb_fallback` | **Unprofiled non-RAW scan** (e.g. TIFF with `embedded_icc: false`): ART falls back to sRGB EOTF | **Warning — unverified TRC!** Never assume an unprofiled TIFF is linear without checking. A linear 16-bit scanner TIFF (e.g. Nikon Coolscan / VueScan raw scan without ICC) will be **double-linearized** if sRGB fallback runs on top of it (`0.5 -> ~0.214`), inflating apparent film gamma (~1.3 instead of ~0.6) and distorting shadows. Conversely, a gamma/sRGB-encoded TIFF treated as linear flattens apparent film gamma by ~2.2× and bends highlights. For linear or power-gamma untagged scans, explicitly set `[Color Management] InputProfile=(none)`, `WorkingProfile=Rec2020`, `[White Balance] Enabled=true`, `Setting=CustomMult`, `Multipliers=1;1;1`, and `[Film Negative] ColorSpace=0`, `InputGamma=<1 or gamma>`. For untagged sRGB scans, keep `InputProfile=(cameraICC)` (or an explicit sRGB ICC) with `InputGamma=1` and neutral WB. |
| `none` | No input TRC applied (`InputProfile=(none)`) | Linear passthrough (`InputGamma` applies for unprofiled non-RAW scans; `1.0` for linear, numeric `gamma` for power-encoded scans). |
| `unsupported_icc_trc` | Input ICC profile lacks separable per-channel r/g/b TRCs (e.g. LUT-only profile) | Rejected on `ColorSpace=0` (INPUT) and `stage="source"`, `space="input"` spot sampling. Use `ColorSpace=1` (WORKING) with `InputGamma=1.0`, or assign a matrix/TRC profile. |
| `ocio_profile` | OpenColorIO input transform | Rejected on `ColorSpace=0` (INPUT). Use `ColorSpace=1` (WORKING) with `InputGamma=1.0`. |

These fields are honest diagnostics, never hard blockers: uncalibrated rolls
without DCP or ICC profiles work directly once the input transfer assumption is
stated.

Keep capture white balance consistent, or account for its change before sharing
conversion parameters. A per-frame camera white balance alters input channels
even when the digitization setup is unchanged.

### Linear NamiColor equations (empty `HDCurve`)

With normalized linearized input `t_c = max(linearize(I_c / 65535) - Flare_c, TransmissionFloor)`,
`D_c = -log10(t_c)`, and masked density `D_ana = 0.7 + M_D * (D - 0.7)`:

```
q0_c = 1 + NamiColorInputGain * (D_ana_c - log10(16))   # negative
q0_c = 0.8 - NamiColorInputGain * D_ana_c               # reversal
den_c = 1 - NamiColorGain_c - NamiColorMasterGain + NamiColorBlack_c
q_c = (q0_c + NamiColorShift_c + NamiColorMasterShift + NamiColorBlack_c) / den_c
h_c = (1023 * q_c - 685) / 300
```

`den_c` must be finite and positive; `NamiColorInputGain` (for negative) and
`TransmissionFloor` must be finite and positive. `q_c` is the normalized Cineon
code (`q = code / 1023`). `NamiColorFitBase` stays `false` (`FitBaseAnchor::LEGACY`
maps `q = 0` to code `85.25`, `CODE95` maps `q = 0` to code `95`).

With master and black terms `0`, relative slopes are proportional to
`NamiColorInputGain / den_c`. Never set slopes or shifts by hand; use
`scripts/pooled_fit.py` (step 7).

### Per-channel H&D curves (`HDCurveR`, `HDCurveG`, `HDCurveB`)

When `HDCurveR`, `HDCurveG`, or `HDCurveB` contains at least 2 knot pairs
(`d0;h0;d1;h1;...`, strictly increasing `d`), ART evaluates monotonic
Fritsch-Carlson PCHIP on `D_ana_c` directly (with linear endpoint extrapolation
outside `[d_0, d_{m-1}]`):

```
H_raw_c = pchip_c(D_ana_c)
h_c = (H_raw_c + shift_c) / den_c
```

At default sliders (`NamiColorGain=0;0;0`, `NamiColorShift=0;0;0`, master/black
`0`), `den_c = 1` and `shift_c = 0`, so `h_c = pchip_c(D_ana_c)` exactly
(`NamiColorInputGain` and `NamiColorFitBase` do not apply when `HDCurve` is
active).

### Optional density decoupling matrix (`Matrix`) and colorimetric matrix (`ColorMatrix`)

- **Density decoupling `Matrix` ($M_D$)**: `MatrixPreset=identity` (default),
  `status_m_reference`, or `custom` (9 semicolon-separated finite doubles,
  row-major, applied around pivot `0.7`: `D_ana = 0.7 + M_D * (D - 0.7)`).
  Every non-identity preset requires `MatrixBasis` (versioned JSON with `v=1`,
  `color_space`, `profile`, `input_gamma`, `source`, plus ICC `content` digest
  when applicable). Status M reference rows are an uncalibrated reference, not
  a universal mask. After changing `Matrix` in the uncalibrated workflow, refit
  `scripts/pooled_fit.py --matrix` and verify on reserved materials.
- **Scene colorimetric matrix `ColorMatrix` ($M_{\text{RGB}}$)**: 9
  semicolon-separated finite doubles (default identity `1;0;0;0;1;0;0;0;1`),
  applied AFTER exponential exposure recovery:

  ```
  E_scene = ColorMatrix * E_film
  ```

  Separates physical dye cross-talk in density space ($M_D$) from linear
  spectral-sensitivity-to-working-RGB mapping ($M_{\text{RGB}}$). With unit row
  sums ($M_{\text{RGB}} [1, 1, 1]^T = [1, 1, 1]^T$), neutrals stay exactly
  neutral.

## Exposure recovery, `BlackMode`, and the `L + c0` decade rule

Let `W = CineonReferenceWhite` (default `0.9`), `b = 10^((95 - 685) / 300) = 10^(-590/300)`,
and `c0 = W * b / (1 - b)` (`0.0098` at `W = 0.9`, 6.5 stops below `W`).
Recall `h_c = (1023 * q_c - 685) / 300` (or `pchip_c(D_ana_c)`).

ART supports three `BlackMode` options:

1. **`BlackMode=open_linear`** (engine default; default in `pooled_fit.py` without `--base`, default in `calibrate_film.py`):
   ```
   E_film_c = W * 10^(h_c)
   ```
   Strictly positive everywhere (`E_film > 0`), open-domain linear, zero
   negative-channel clipping or shadow hue explosion. Every 300 Cineon codes
   (`Delta h = 1.0`) is an **exact factor of 10 in `E_film`** directly, and
   `h = 0` (code 685) gives `E_film = W`. Final black point is set cleanly via
   exposure and the tone curve.

2. **`BlackMode=luminance_black`** (default in `pooled_fit.py` when `--base` is given):
   ```
   E_lifted_c = (W / (1 - b)) * 10^(h_c) = c0 * 10^(h_c + 590/300)
   Y = w_r * E_lifted_R + w_g * E_lifted_G + w_b * E_lifted_B   # working-space Y row
   scale = (Y > 0) ? max(Y - c0, 0) / Y : 0
   E_film_c = scale * E_lifted_c
   ```
   Exact `0` at `Y == c0` (code 95), exact `W` for neutral at `h = 0` (code
   685), and **hue-preserving**: all three channels scale by the same factor,
   eliminating `cineon_channel`'s deep-shadow hue explosion natively inside ART
   (no `black_curve.py` workaround needed).
   - **Honest base-anchor limits**: anchoring `--base` sets `s_G` so base **green** maps to code 95, which yields `Y == c0` (exact black) **only when the base lies on the fitted neutral line**. If base R or B deviates above the neutral line (for example, `+0.1 D` in red at unit slope lifts red light to `~1.47 c0`), working-space luminance `Y` exceeds `c0` even with green exactly at code 95, so the base will NOT decode to black. Always inspect all three channels via `pooled_fit.py`'s `diagnostics.base_anchor_check` (`predicted_Y_over_c0`) and verify the actual converted base patch in ART. Conversely, any real shadow area thinner than the base anchor (e.g. from copy-light falloff without a raw flat-field, or a mis-sampled rebate) has `Y < c0` and crushes smoothly to `0` (losing detail below `c0`). Check `stage: "converted"` shadow histograms and use a raw flat-field when backlight falloff is present.

3. **`BlackMode=cineon_channel`** (legacy compatibility only):
   ```
   L_c = c0 * expm1((h_c + 590/300) * ln(10)) = c0 * (10^((1023*q_c - 95)/300) - 1)
   ```
   - **`L + c0` decade rule**: because `c0` is subtracted per channel,
     `L_c + c0 = c0 * 10^((1023*q_c - 95)/300)`. Every 300 Cineon codes is a
     factor of 10 in **`L + c0`**, NOT in `L` itself!
   - **Shadow hue explosion & negative channels**: any small channel density
     error near code 95 becomes a large colour ratio (and can go negative in one
     channel while others stay positive, getting clamped at 0 by Exposure and
     causing strong shadow colour casts). `scripts/black_curve.py` is
     **deprecated** and retained only as a legacy workaround for explicit
     `cineon_channel` profiles.

### ToneCurve `Neutral` mode hue-shift disclosure, highlight headroom, and Stage 3 Print Projection

- **`ToneCurve` `Neutral` mode hue shifts**: ART's `ToneCurve` `Neutral` mode
  (and `FilmLike`) operates in JzCzhz and intentionally applies perceptual hue
  shifts of approximately **`+15°` in reds** and **`-5°` in blues** in addition
  to contrast shaping. Never evaluate conversion neutrality or colour accuracy
  through `ToneCurve` `Neutral` mode: check neutrality at `stage: "converted"`
  or with `ToneCurve` disabled / in `Luminance` mode first, and disclose the
  hue shifts whenever `Neutral` mode is used for display presentation.
- **Open-domain highlight headroom before `ToneCurve`**: ART's `ToneCurve`
  assumes `[ToneCurve] WhitePoint = 1.0` by default and clips channels above
  `1.0` (`65535`) before applying its shoulder! Before trusting highlight roll-off
  in `ToneCurve`, inspect `image_stats` / `stage-stats` (`stage: "converted"`)
  for **`pre_tone_any_above_one_frac`** and **`pre_tone_all_above_one_frac`**
  (evaluated at the active `Exposure.Compensation`). If real highlight detail
  has `pre_tone_any_above_one_frac > 0`, lower `Exposure.Compensation` (or raise
  `[ToneCurve] WhitePoint`) so highlights enter `ToneCurve` below `1.0`.
- **Stage 3 Print Projection (`[Print Projection]`)**:
  Consumes edited open-domain positive linear working-space RGB (accepting `> 1.0`
  highlights smoothly without clipping at `1.0`) and outputs media-relative
  display-linear RGB in the same working space, followed by destination gamut
  compression (C¹ radial knee `a = 0.90` preserving luminance `Y` for matrix/TRC
  outputs such as sRGB, Display P3, Rec.2020) and standard ICC encoding.
  - **Built-in targets** (all 5 returned by `list_print_stocks`):
    - `agx_neutral_v1`: reproducible neutral open-domain AgX Rec.2020 DRT (`view: "stock"`
      or `"fixed"` only; `0.18 -> 0.18`, equal RGB stays neutral, finite rails at `-10..+6.5`
      stops around `0.18`). Recommended over `ToneCurve Luminance` when neutral highlight
      desaturation and roll-off are wanted without film coloration or `ToneCurve Neutral`
      hue shifts.
    - `kodak_2383_v1` / `kodak_2393_v1`: derived approximations of cinema transmission
      print stocks (`default_view: "xenon"`, allowed `stock`, `xenon` ONLY — `d50`/`d65`
      are rejected).
    - `kodak_endura_premier_v1` / `fuji_crystal_archive_typeii_v1`: derived approximations
      of RA-4 reflection photo papers (`default_view: "d50"`, allowed `stock`, `d50`, `d65`
      — `xenon` is rejected).
    - `custom`: data-only `art.print-stock` v1 JSON (`stock_uri` + exact 64-char lowercase
      hex `stock_sha256`, verified via `validate_print_stock` / `art-axi validate-stock`
      within authorized local roots).
  - **Single-DRT precedence**: when `[Print Projection] Enabled=true`, ART suppresses
    `[ToneCurve]` (and `HistogramMatching`), `[LogEncoding]` (and `Auto`), and
    `[Film Simulation]` (both before/after slots) in the per-job effective snapshot while
    preserving their requested settings verbatim.
  - **Controls (print stocks only; ignored in `agx_neutral_v1`)**:
    `print_exposure_ev` (`[-8, 8]`, `+` darkens; ~`-g*beta` print EV per scene EV),
    `lights_rgb` (`[-100, 100]` printer points, `0.025` log10 exposure/point; `+12.0412`
    common points ≈ `+1` print EV; positive red adds cyan dye), `preflash` (`[0, 1]`,
    additive exposure fraction before development), `print_gamma` (`[0.25, 4.0]`, scene
    contrast around `0.18`), `viewing_flare` (`[0, 0.2]`, neutral veiling light lifting black).
  - **Discovery, validation, and scene-linear export**:
    - `list_print_stocks` / `art-axi stocks` / `art_list_print_stocks` lists all 5 built-in
      targets (4 derived spectral stocks + `agx_neutral_v1`) with `model_type`, `default_view`,
      `allowed_views`, `method`, `approximation`, `file`, `sha256`, `available`,
      `unavailable_reason`, `license`, and `attribution`.
    - `validate_print_stock` / `art-axi validate-stock <path>` / `art_validate_print_stock`
      enforces a canonical local regular-file / authorized-root boundary (rejecting UNC/network
      paths and out-of-root files), validates a custom JSON stock, and returns its SHA-256 digest.
    - `export_image` / `export_batch` (`format="tiff", render_intent="scene_linear"`,
      defaulting `bit_depth` to `32`), `art-axi export ... --intent scene_linear`, and
      `art_export(..., render_intent="scene_linear")` with `OutputProfile=(none)` write
      unbounded signed converted linear RGB bypassing Print Projection and all display trims.
      All exports surface rich audit metadata (`render_intent`, `effective_drt`,
      `suppressed_tools`, `actual_view`, `stock_sha256`, `standards_sha256`, `output_profile`,
      `gamut_compressed`).

## Processing order and domains

ART order for a film negative: pre-inversion corrections, inversion, then
positive-domain tools.
- **Vignetting**: lens-profile correction (lensfun, LCP, EXIF; RAW only,
  applied pre-inversion) and a raw flat-field are the right tools. Manual
  Vignetting Correction acts on the inverted positive and is wrong for negatives
  (ART warns when non-zero with Film Negative enabled). Scans (TIFF) have no
  pre-inversion vignetting path in ART.
- **Raw flat-field from a base frame**: `[RAW] FlatFieldEnabled=true`,
  `FlatFieldFile=<raw>`, where the raw is a frame of plain film base (unexposed
  frame/leader) or empty backlight shot on the same rig in the same session.
  Measure `--base` on the flat-fielded frame and avoid sprocket holes in the
  flat frame. Adding a flat after a fit shifts each channel by
  `NamiColorShift_c += NamiColorInputGain * log10(rebate_flat,c / rebate_before,c)`
  (or `(M_D @ log10(ratio))_c` with a digital mask).
- **Denoise**: runs on the inverted positive at full resolution and 1:1 crops
  (preview has no denoise). Check darkest and midtone areas at 1:1.
- **Flare**: `Flare` = `r;g;b` linear transmission fraction (`0..0.5`) subtracted
  before `-log10`. Estimate only from a fully opaque area (film holder, blocked
  mask) in the same frame and lighting — never from the film base, and never
  blindly from neutral-axis curvature. Subtracting excess flare reduces
  `t - Flare` most severely where `t` is smallest (the **densest** areas of the
  negative, which are **positive highlights**), pushing positive highlights
  toward `TransmissionFloor` and brightening/distorting them.

## Observing each stage

Label every quoted number with its stage, space, transfer, and unit:

| What | Tool and stage | Space / transfer | Unit |
|---|---|---|---|
| Pre-inversion samples | `sample_spots` `stage: "source"` (default), `space` `working` or `input` | working space or input/TRC-linearized space | linear `0..65535` |
| Recovered linear light | `sample_spots` / `image_stats` / `render_preview` `stage: "converted"` | working space (profile's), linear, right after film + `ColorMatrix`, before exposure and grading | linear `0..65535`; open-domain (may exceed `65535`, or `< 0` in `cineon_channel`) |
| Pre-projection scene light | `image_stats` / `art_stage_stats` `stage: "projection_input"` | working space (`domain: "scene_edited"`), linear RGB immediately entering Stage 3 Print Projection | linear `0..65535`; open-domain |
| Projected display light | `image_stats` / `art_stage_stats` `stage: "projected"` | working space (`domain: "display_linear"`), media-relative linear RGB immediately after Stage 3 Print Projection | linear `0..65535`; media-relative display-linear |
| Display statistics | `image_stats` `stage: "display"` (default) | 8-bit output after whole pipeline and output profile | `0..255`; display-encoded |

- `stage-stats` / `image_stats(stage="converted")` returns per channel (`r`, `g`, `b`):
  `min`, `max`, `mean`, `p01`, `p50`, `p99`, `below`, `above`, `nonfinite`,
  **`negative_frac`** (fraction `< 0`), **`above_one_frac`** (fraction `> 65535`),
  and **`floor_hit_frac`** (fraction clamped at `TransmissionFloor`), plus
  frame-level **`any_above_one_frac`**, **`all_above_one_frac`**, and
  exposure-scaled **`pre_tone_any_above_one_frac`** / **`pre_tone_all_above_one_frac`**
  (computed as an estimate on the downsampled buffer when `max_size > 0`; pass
  `max_size=0` for exact pixel-level highlight clipping checks, and account for
  non-zero `Exposure.Black` as well as `Exposure.Compensation`).
- `stage-stats` / `image_stats(stage="projection_input" | "projected")` (requires
  Print Projection enabled, server/Render backend only, no preview JPEG) returns
  `domain` (`scene_edited` | `display_linear`), `working_profile`, normalized `region`,
  `sampled`, wire `bins` (with raw counts under channel `hist` when `histogram=true`,
  distinct from display mode's 256-bin `histogram` + normalized `bins`),
  `any_above_one_frac`, `all_above_one_frac`, per-channel `min`/`max`/
  `mean`/`p01`/`p50`/`p99`/`negative_frac`/`above_one_frac`/`underflow_count`/
  `overflow_count`/`nonfinite`, and regional `projection_metrics` (`pixel_count`, raw
  hit counts `negative_virtual_count`/`hd_low_hits`/`hd_high_hits`/`agx_low_rail_hits`/
  `agx_high_rail_hits`, fractions, and resolved `actual_view`/`effective_drt`/
  `stock_sha256`/`standards_sha256`). Pass `max_size=0` (`art-axi stats --size 0`)
  for native-resolution checks.
- `render_preview(stage="converted")` views the converted linear buffer through
  the sRGB curve without colour management (diagnostic view only).
- `max_size` box-downscales in linear light; read `sample_spots` rather than
  downscaled histograms for exact patch values.
- Live server `image_stats` measures the 8-bit preview only; use Render server
  for `stage: "converted"`.

## Capture exposure normalization

For linear, black-level-corrected, unclipped input under a shared digitization
rig, model a frame's capture signal as `I_frame = s * I_reference`:

```
s = (t_frame * ISO_frame / N_frame^2) / (t_ref * ISO_ref / N_ref^2)
```

`t` is capture shutter time and `N` the f-number. Corroborate shared light,
aperture, and camera response before applying it; black offsets, flare,
clipping, or changed illumination invalidate a simple multiplier.

When a digital mask `M` (`Matrix`) is active, raw scan density shifts by
`-log10(s) * [1, 1, 1]`, so masked density `D_ana = 0.7 + M * (D - 0.7)` shifts
by **`-(M @ [1, 1, 1]) * log10(s)`** (a per-channel vector when rows of `M` do
not sum to 1!):

- **Sample normalization (fitting)**: add `+(M @ [1, 1, 1]) * log10(s)` to each
  frame's masked densities (`+log10(s)` when `M = I`).
- **Profile compensation (applied once to the unnormalized frame)**:
  ```
  NamiColorShift_frame,c = NamiColorShift_ref,c + NamiColorInputGain * (M @ [1, 1, 1])_c * log10(s)
  ```
  `scripts/pooled_fit.py` applies this exact vector compensation consistently to
  picks, `--base` (via `--base-frame`), and folded per-frame `NamiColorShift`.
  Never double-count by applying both sample normalization and profile shift to
  the same input.

## Pooled roll fit (NamiColor — primary uncalibrated workflow)

A roll shares film and digitization, so its channel slopes are common; each
frame adds its own offset (scene light). `scripts/pooled_fit.py` (run with
`uv run`; input format in its docstring) performs steps 2–7 and outputs a full
JSON reproducibility manifest (`basis`, `matrix`, `color_matrix`, `floor`,
`gamma`, `W`, `black_mode`, full-precision `flare`).

1. **Evidence**: table from "Choosing neutral references". Fit `material` rows
   only; compare `uncertain` rows against the fit (a frame with no `material`
   row gets a weak offset from `uncertain` rows); `C` rows only describe light.
2. **Observation model**: one observation per object per frame (average its
   squares). Compute masked density `D` with vector exposure normalization
   `+(M @ [1, 1, 1]) * log10(s)`, full 3x3 covariance `M @ diag(sd_raw^2) @ M^T`
   (with consistent object-mean variance `sum(cov_i) / m^2`), and exact
   `var = cov[c,c] + k^2 * cov[G,G] - 2*k*cov[c,G] + 0.008^2`. All numeric
   inputs (`s`, `flare`, `k`, `den_G`, `g`, `floor`, `gamma`, `W`) are
   validated positive/finite.
3. **Robust pooled regression**: per channel `D_c = k_c * D_G + o_cf` using
   within-frame Theil-Sen initialization and iterated Huber weights (`c = 1.345`)
   on studentized residuals.
4. **Nonlinearity warning (multi-cause, NOT an automatic flare diagnosis)**:
   strictly on true `material` rows with span >= `0.5 D_G`, sufficient
   multi-object frames, full numerical rank (`matrix_rank(X) == ncol`), and
   independent quadratic support orthogonal to `D_G` and frame intercepts, test
   quadratic term `q_c * (D_G - 1.2)^2`. Sparse rolls (1 object/frame),
   rank-deficient 2-level designs, and uncertain-only fallbacks are reported as
   `tested: false`. If `|q| > 2.5 * SE`, `pooled_fit.py` emits a **nonlinearity
   warning** noting all four plausible causes:
   - H&D toe/shoulder nonlinearity (differential layer curvature),
   - unverified scanner TRC (e.g. sRGB fallback on linear scan or vice versa),
   - mixed or non-neutral materials across tonal levels,
   - optical veiling flare.
   **Never blindly refit with `--flare`**: subtracting excess flare drives
   dense-negative pixels (positive highlights) toward `TransmissionFloor`,
   brightening and distorting highlights. Verify scanner TRC and materials first;
   measure flare only on an opaque mask/holder.
5. **Slope-set checks, bootstrap validity, and search gate**:
   - Whole-frame bootstrap tracks failed resample rate and requires **both** at
     least **3 informative frames** (frames with `material` span >= `0.3 D_G`,
     NOT merely 3 total frames) **and** at least **50% valid resamples** before
     computing a finite `data_se`; otherwise `data_se` is emitted as JSON `null`
     with an explicit `data_se_reason` (strict RFC-8259 JSON, `allow_nan=False`,
     never emitting `Infinity` or `NaN`).
   - Slope is NOT SET if fewer than 3 informative frames exist, bootstrap valid
     fraction < 50%, a single frame moves `k` beyond tolerance in leave-one-out,
     or `uncertain` rows in >= 3 frames disagree systematically in one direction.
   - **Search gate**: on a multi-frame roll where the slope is NOT SET, every
     frame without `material` rows must be searched a second time (`"searches": 2`)
     before the fold is printed. Falling back to `--prior` (even with zero
     `material` rows) **never** bypasses this gate; only an explicit same-basis
     `--slopes` preset skips it.
   - When the slope remains unset after the second search, use a same-basis
     `--slopes` preset or a `--prior kR,kB,sd` from `film-slopes.json` (or
     `1,1,0.15` when no record exists).
6. **Light-group shrinkage & post-shrinkage residuals**: shrink each frame's
   offset toward its scene light group (`o_final = mean + lam * (o_fit - mean)`,
   `lam = tau^2 / (tau^2 + SE^2)`, `tau^2` pooled across R and B). Never group
   by capture settings (shutter, session, frame order). Inspect **both** raw fit
   residuals and **post-shrinkage final residuals** printed by `pooled_fit.py`.
7. **Fold into physical NamiColor**: keeping green `den_G` and `s_G`,
   `a = 1 - g * log10(16)`:
   - `den_c = k_c * den_G`, `gain_c = 1 - den_c`
   - `shift_c = k_c * (a + s_G) - a - g * o_final,cf + g * (M @ [1, 1, 1])_c * log10(s)`
   - Keep `g / den_G = 500/1023 = 0.4888` (scene-linear exponent `e = 1.67`,
     Cineon spacing).
   - Default `BlackMode`: **`luminance_black`** when `--base` is given (anchoring
     base green at code 95 and checking all 3 base channels in
     `diagnostics.base_anchor_check`), or **`open_linear`** otherwise.
   - Each frame's JSON output separates a clean, strictly valid typed
     `edit_profile` (`adjustments.film_negative`: `enabled`, `film_type`,
     `input_gamma`, `namicolor_input_gain`, `namicolor_gain`, `namicolor_shift`,
     `black_mode`, `cineon_reference_white`, `transmission_floor`, `flare`,
     `color_matrix`, `matrix_preset`, explicit `hd_curve_r/g/b: []` resets,
     master/black `0`, `namicolor_fit_base=false`) from `diagnostics` (`gain`,
     `shift`, `s_G`, `den_G`, `exponent`, `base_anchor_check`).

### Slope record

Presets and priors come from `film-slopes.json`, kept beside the rolls. It lists
slopes that rolls actually set, never prior-weighted results:

```json
[{"roll": "FILM011", "film": "Kodak UltraMax 400",
  "camera": "Sony A7III", "light": "white LED panel",
  "basis": {"input_profile": "(cameraICC)", "working": "Rec2020",
            "color_space": 1, "input_gamma": 1},
  "kR": 0.781, "kB": 1.030,
  "kR_boot90": [0.772, 0.789], "kB_boot90": [1.012, 1.051]}]
```

An entry with the same film, camera, light, and basis is a preset (`--slopes`).
Otherwise the nearest entries with the same camera, light, and basis give the
prior (`--prior kR,kB,sd`), or `1,1,0.15` when none match. Ask the user before
appending a newly set roll slope.

## Physical ColorChecker calibration (optional upgrade)

When bracketed ColorChecker Classic scans (`-2..+2 EV`) are available for a
film stock and scanner/camera setup, `scripts/calibrate_film.py` fits the full
decoupled physical NamiColor model:

```bash
uv run scripts/calibrate_film.py \
  --scans CC-2.tif:-2 CC-1.tif:-1 CC0.tif:0 CC+1.tif:1 CC+2.tif:2 \
  --corners x1,y1,x2,y2,x3,y3,x4,y4 \
  --ref-bracket 0 --val-brackets=-1,1 --illuminant D65 --trc auto \
  --film "Kodak UltraMax 400" --scanner "Nikon Coolscan 5000 ED" \
  --out ultramax_5000ed.filmcal.json
```

What `calibrate_film.py` performs:
1. **Lossless 16-bit extraction & validated cross-bracket alignment**: preserves
   full 16-bit precision across uncompressed, Deflate/ZIP, PackBits, strip,
   tiled, and planar 16-bit TIFFs plus 16-bit PNGs (explicitly rejecting
   unsupported >8-bit encodings instead of silently truncating to 8-bit).
   Extracts all 24 ColorChecker patches via homography from 4 outer chart
   corners `(Patch 1 Dark Skin, Patch 6 Bluish Green, Patch 24 Black, Patch 19
   White)`, rejecting degenerate/constant ROIs, failed NCC alignment, and
   flat/clipped brackets.
2. **Unbiased multi-bracket scanner TRC verification (`scanner_trc`)**: evaluates
   candidate decodes (`linear`, `srgb`, `gamma_1.8`, `gamma_2.2`) on the 6
   neutral grey patches with configured `flare` subtracted, comparing
   cross-bracket collapse RMS in **common normalized exposure (EV) units** so
   smaller exponents cannot win on raw density scale, and reporting tied
   plausible candidates as `unverified_ambiguous_trc`.
3. **Joint Levenberg-Marquardt physical fit under exact `BlackMode`**: jointly
   optimizes density decoupling `Matrix` ($M_D$, unit diagonal, pivot `0.7`),
   per-channel strictly monotonic Fritsch-Carlson PCHIP H&D curves
   `HDCurveR/G/B` (`D_ana -> log10_H` relative to `W`), and neutral-preserving
   linear colorimetric matrix `ColorMatrix` ($M_{\text{RGB}}$, unit row sums)
   against CIE D65/D50 ColorChecker Classic linear Rec.2020 targets under the
   exact selected `BlackMode` (`open_linear`, `luminance_black`, or
   `cineon_channel`).
4. **Leak-free EV-grouped cross-validation (`validation_de2000`)**: keys scans by
   unique path ID, groups repeat captures by EV, runs auto-TRC strictly inside
   each training split, fits conditional scalar Exposure on **only the 6 neutral
   patches** (leaving the 18 chromatic patches strictly out-of-sample), and
   reports both neutral-gain-aligned and 0-DOF fixed-EV CIE $\Delta E_{2000}$
   side by side against a naive linear/identity NamiColor baseline.
5. **Reusable `.filmcal.json` & complete ART-loadable `.arp` snippet**: emits
   `[Color Management]`, `[White Balance]`, and `[Film Negative]` with exact
   `MatrixBasis` (or `MatrixPreset=identity` when $M_D \approx I$) and verifies
   that parsing the serialized `.arp` snippet reproduces scored model
   predictions to machine precision.

## Choosing neutral references

Choose by material, found by looking at the picture, never by how grey a spot
reads, by whether it agrees with a fit (that is circular), or by what the basis
makes the script do.

Principles:

- **Clean frame**: before picking, inspect the whole frame at readable size for
  contamination. Spreading light (light leaks, haze/flare bands, veiling glare,
  glass in front of the lens) fogs the whole frame — such a frame does not help
  set slopes (at most its own lower-confidence offset). Local marks (scratches,
  fibres, dust) only spoil what they cover: keep squares clear of them.
- **Neutral by material**: paint (white, grey, black), tyre rubber, dry asphalt,
  and deep shadow under an object on such a surface in a frame without direct
  sun (in a sunlit frame cast shadows are sky-lit: `uncertain` or `C`). Never
  `material`: stone, concrete, gravel, brick, roofs, bare metal, foliage, fabric,
  or anything coloured. Unlisted materials (vinyl, plastic, cardboard, plaster,
  whitewash) are `uncertain`. Cream/ivory/beige/pastel paint is coloured; demote
  a white only on evidence (offset outlier or tinted beside a sure neutral in
  the same frame). Natural surfaces (rock, soil, bark, sand) are at most
  `uncertain` when known grey rock.
- **One light**: surfaces lit by the frame's main light. Undersides, back-lit
  faces, sunlit cast shadows, and distant hazy surfaces are not `material`.
- **Measurable**: well inside one material, clear of edges, text, reflections,
  and specular sheen. Only squares beyond doubt are `material`.
- **Independent**: several objects across dark, mid, and bright bands; squares
  on one object collapse to one observation.
- **Searched**: check every object, background, and ground for its darkest and
  brightest large neutral areas before giving up.

Steps:

1. Render each frame at ~1600 px; note content, light, contamination, and
   candidate areas.
2. Place squares on every candidate area (>=10 per frame on >=4 objects across
   bands where available; doubtful ones become `uncertain`).
3. Zoom check (`render_preview`, `marks`, `zoom: true`); move squares touching
   edges or foreign material.
4. Sample (`sample_spots`, `stage: "source"`), re-sampling after moves. Check
   within-frame `D = -log10(avg/65535)`: sd <= ~2× peers, blacks not >0.08 D_G
   diluted, one material within ~15 mD, different materials at similar D_G
   within ~25 mD.
5. Record per square: frame, material, `object_id`, x, y, size, avg, sd, D_G,
   basis (`material`, `uncertain`, or `C`), and reason. Show marked previews
   (`M1`, `U1`, `C1`).
6. After `pooled_fit.py`, revise basis only with a visible scene/material reason
   and refit until stable. Promote `uncertain` only when its own doubt is
   cleared visually or by a larger clean square; lying on the fitted line never
   clears doubt. A demoted row stays demoted.
