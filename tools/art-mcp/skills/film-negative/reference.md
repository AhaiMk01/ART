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
   When they leave doubt, compare the four orientations of
   `provisional_sheet.py --turns` instead of turning the frame in your head.
   Apply coarse rotation in a separate edit before the crop request: crop
   bounds are checked against the active frame. Coarse rotation is the raw edit
   `[Coarse Transformation] Rotate` = `0`, `90`, `180` or `270`, in degrees
   clockwise and added to the camera's orientation tag. Mirroring is
   `[Coarse Transformation] HorizontalFlip` (or `VerticalFlip`), applied after
   the rotation, in the rotated frame. Film scanned from the wrong side is
   mirrored in every frame of the strip: decide it once from readable text or
   a known scene, not frame by frame. Render to confirm that
   orientation before measuring the rectangle.
   Identify the crop in that resulting frame. If alignment needs fine rotation,
   inspect the transformed result. Choose any inward margin from that frame's
   edge uncertainty, not a fixed pixel inset copied across the roll.
3. Apply the measured rectangle per frame with `items`. Check `failed` and
   each item's `error`, then confirm the stored rotation and crop with
   `get_profile`; a returned batch result alone does not mean the edits applied.
   Inspect all four edges and corners at adequate preview size. Correct white
   strips, holder or rebate; preserve actual scene content. Check rounded
   picture corners as well as the straight edges. `scripts/roll_check.py edges`
   lays out the four sides of every exported picture, outer edge up.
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

Crop does not move the pixel grid; rotation and mirroring do. A box or square
found before an orientation change is in the old grid: values already sampled
there stay valid, the coordinates do not. Find them again in the new
orientation (`frame_candidates.py` reads each frame as its profile turns and
mirrors it) rather than converting by hand.

## Frame candidates

`scripts/frame_candidates.py` reads un-inverted copies of the frames, with
exposure compensation and Print Projection off, so a finished roll reads as it
did before the fit. It keeps each frame's rotation and mirroring. For each
frame it gives:

- `crop`: the candidate picture box in frame pixels, as `[Crop]` uses them, and
  `inset`, the width of its edge transition. `roll_items.py crop` moves every
  side in by that frame's own `inset`.
- `clean`: where the frame's flat field corrects the light alone; null without a
  flat field. Outside it, film that lay in the gate when the flat was shot (its
  holes, its edge) is divided into the frame. No base square lies there and
  `roll_items.py crop` stays inside; keep picks inside the orange lines too.
- `from_roll`: box sides that were not visible in the frame and were placed by
  the picture size the roll shares. A magenta line on the sheet marks where the
  frame's own pair of edges disagrees with the box.
- `base`: film-base squares beside the picture with their source-stage values.
  `d_vs_frame_mD` is how far a square lies from the others of its frame. One
  that does not agree with them, or that touches a hole, edge print or the
  picture, is not base.

A holder that hides the rebate gives no squares, and a frame without edges no
box. `--json` keeps all of it in one file: correct a `crop`, set it to null, or
delete a `base` row there, and the later steps read the corrected file.

## Keeping a roll resumable

`scripts/roll_project.py record <roll.json> <step> --in ... --out ...` notes
what a step read and wrote; `check` names what is missing, which steps are
stale, the settings that changed and the frames they reach. Redo and record
those, and leave the current ones alone. `roll.json` holds fingerprints only:
parameters stay in the sidecars, picks and reports. The script expands patterns.

- Record every step that leaves files behind: flat-field, picks, fit, applying
  it, export. Name everything the step read, and put its options in `--note`.
- A sidecar is named by settings, never whole, because ART rewrites the file
  whenever it saves: `"*.arp#Film Negative"` for applying a fit,
  `"*.arp#Film Negative+Crop+Print Projection"` for an export, `#Group.Key` for
  one key. Only their values are compared.
- `unnamed_changes` lists groups that changed in a sidecar outside what any step
  names. They make nothing stale. When one is a decision to keep, such as a hand
  correction, record it as a step naming that setting.
- `art-axi open <folder>` restores the frames from the saved sidecars.

To test one step (a changed script, another option), leave the roll alone:
`scripts/step_replay.py sandbox <roll.json> <step> <new folder>` builds a folder
holding only what the step was recorded to read, you run the step there with
`ART_AXI_HOME` set to the `axi_home` it prints, and `compare <roll.json> <step>
<folder>` measures what it wrote against the accepted outputs. A step is only as
isolated as its record.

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
   (ART's own `[LogEncoding]` / `[Film Simulation]` / `[ToneCurve]` run only when it is off; this skill
   does not finish with them)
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
    `NamiColorMasterShift` and `NamiColorShift` from `scripts/pooled_fit.py`
    (master gain and black terms `0`, `NamiColorFitBase=false`, empty
    `HDCurveR/G/B`, identity `Matrix` and `ColorMatrix` unless justified).
  - Calibrated workflow (optional): `Matrix` ($M_D$), `HDCurveR/G/B`, and
    `ColorMatrix` ($M_{\text{RGB}}$) from `scripts/calibrate_film.py` (`.filmcal.json`),
    with `NamiColorGain=0;0;0`, `NamiColorShift=0;0;0`, master/black `0`,
    `NamiColorFitBase=false`.
- **Aesthetic grading & Stage 3 display rendering**: scene `Exposure.Compensation`
  sets scene brightness; Stage 3 `[Print Projection]` (neutral `agx_neutral_v1`
  or spectral print stock) handles display rendering, or the positive is exported
  scene-linear and graded in other software. Brightness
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

For the pinned recipes leave `White Balance/Equal` out of `--set`: ART omits it
at its default on a TIFF (use `--adjust` if `white_balance.equal` ever has to
change).

The default `InputProfile=(cameraICC)` refuses an `InputGamma` other than 1.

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

With master gain and black terms `0`, relative slopes are proportional to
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

1. **`BlackMode=open_linear`** (engine default; default in `pooled_fit.py`, with a soft toe when `--base` is given, and in `calibrate_film.py`):
   ```
   E_film_c = W * 10^(h_c)
   ```
   Strictly positive everywhere (`E_film > 0`), open-domain linear, zero
   negative-channel clipping or shadow hue explosion. Every 300 Cineon codes
   (`Delta h = 1.0`) is an **exact factor of 10 in `E_film`** directly, and
   `h = 0` (code 685) gives `E_film = W`. The final black point belongs to the
   display stage (Print Projection or the external grade).

2. **`BlackMode=luminance_black`** (`pooled_fit.py --base ... --black-mode luminance_black`):
   ```
   E_lifted_c = (W / (1 - b)) * 10^(h_c) = c0 * 10^(h_c + 590/300)
   Y = w_r * E_lifted_R + w_g * E_lifted_G + w_b * E_lifted_B   # Y row of ART's D50 working space (Rec2020: 0.2790, 0.6753, 0.0456)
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

### Stage 3 Print Projection

The positive is finished with Print Projection or exported scene-linear; this
skill has no tone-curve finish. The curve ART's default profile matches to the
camera's JPEG stays in `[ToneCurve] Curve` whatever `HistogramMatching` reads
afterwards; set `tone_curve.curve1` linear so that it never shapes a preview
taken with Print Projection off.

- **Stage 3 Print Projection (`[Print Projection]`)**:
  Consumes edited open-domain positive linear working-space RGB (accepting `> 1.0`
  highlights smoothly without clipping at `1.0`) and outputs media-relative
  display-linear RGB in the same working space, followed by destination gamut
  compression (C¹ radial knee `a = 0.90` preserving luminance `Y` for matrix/TRC
  outputs such as sRGB, Display P3, Rec.2020) and standard ICC encoding.
  - **Built-in targets** (all returned by `list_print_stocks`):
    - `agx_neutral_v1`: reproducible neutral open-domain AgX Rec.2020 DRT (`view: "stock"`
      or `"fixed"` only; `0.18 -> 0.18`, equal RGB stays neutral, finite rails at `-10..+6.5`
      stops around `0.18`). Its per-channel curve lowers chroma above mid grey, in ordinary
      light tones as well as clipped highlights: distance from white in u'v' is about
      0.55x at scene `Y = 0.5` and 0.4x at `Y = 1.0`, within 0.85-1.05x at and below `0.18`
      (evaluated from the transform for colours with one or two channels raised 20-50%).
    - `kodak_2383_v1` / `kodak_2393_v1`: derived approximations of cinema transmission
      print stocks (`default_view: "xenon"`, allowed `stock`, `xenon` ONLY — `d50`/`d65`
      are rejected).
    - `kodak_endura_premier_v1` / `fuji_crystal_archive_typeii_v1` /
      `kodak_portra_endura_v1` / `kodak_supra_endura_v1` / `kodak_ultra_endura_v1` /
      `kodak_ektacolor_edge_v1`: derived approximations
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
  - **Use**: freeze the roll's conversion first. Neither the negative's slopes and
    offsets nor the printer lights make up for each other. Scene values above
    `1.0` are handled smoothly, so do not lower the scene exposure only to fit
    `[0, 1]`; `agx_neutral_v1` is graded with `Exposure.Compensation` alone.
    `scripts/roll_exposure.py` finds and shows the roll's one value ("One exposure
    for a roll").
    A digital RAW can go through the same targets: leave `[Film Negative]` off
    and use its normal white balance and camera characterization.
  - **Discovery, validation, and scene-linear export**:
    - `list_print_stocks` / `art-axi stocks` / `art_list_print_stocks` lists the built-in
      targets (derived spectral stocks + `agx_neutral_v1`) with `model_type`, `default_view`,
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

## One exposure for a roll

`scripts/roll_exposure.py <folder>` reads green at `stage: "converted"`, ahead of
exposure and finish, so what a profile holds there does not matter. A frame's own
exposure is

    ev = (log2(0.18 / p50) + log2(1 / p99)) / 2

with `p50` and `p99` as fractions of 1.0, and the roll's `level` is the median of
`ev`. Neither half serves alone: the median takes a dark scene for an underexposed
one, and the 99th percentile takes any lamp or window for white. On two rolls of
different film they disagreed by up to 2.5 EV on a frame; their mean had a
standard deviation of 0.2 to 0.4 EV over the roll.

What was seen on those two rolls, with one viewer and Print Projection on:

- Side by side, the per-frame values looked slightly better than one value on one
  roll, and one value looked better on the other: computing per frame gains nothing
  to rely on.
- The chosen value lay 0.1 and 0.4 EV above `level`. That is why the level is a
  start and the choice is made by looking.
- Choices followed the range that was shown: move the range by 1 EV and the choice
  moved by about 0.75. That is why an outer column is looked at again from its own
  middle.

A roll from a camera whose exposure wandered has more exceptions; two rolls say
nothing about how many.

## Processing order and domains

ART order for a film negative: pre-inversion corrections, inversion, then
positive-domain tools.
- **Vignetting**: lens-profile correction (lensfun, LCP, EXIF; RAW only,
  applied pre-inversion) and a raw flat-field are the right tools. Manual
  Vignetting Correction acts on the inverted positive and is wrong for negatives
  (ART warns when non-zero with Film Negative enabled). Scans (TIFF) have no
  pre-inversion vignetting path in ART.
- **Raw flat-field from a base frame**: `[RAW] FlatFieldEnabled=true`,
  `FlatFieldFile=<raw>`, where the raw is the bare light without film, shot on
  the same rig in the same session with the same position, focal length, focus
  and aperture. A frame of plain film base (unexposed frame/leader) also serves,
  but its sprocket holes and film edge are divided into every frame, as far in
  as they lie plus ART's blur of the flat; `frame_candidates.py` measures what is
  left (`clean`). Measure `--base` on the flat-fielded frame. Adding a flat
  after a fit shifts each channel by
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

## Capture sources and RGB LED capture

What a camera channel `c` records through film is a sum over the light's bands
`j`:

```
y_c = sum_j A_cj * t_j        A_cj = camera channel c's reading of bare band j
```

`t_j` is the film's transmission in band `j`, the quantity `-log10` needs.
`log(y_c)` is a log of a sum, so a matrix on densities cannot take the bands
apart: the separation has to act on linear values. The sources differ in `A`:

| Source | `A` | Before the logarithm |
|---|---|---|
| Film scanner | assumed close to diagonal; the scanner's own bands, not measured here | nothing |
| Camera + RGB LED, one LED per exposure | diagonal by construction: the other LEDs are off | pick one camera channel per exposure (`merge`) |
| Camera + RGB LED, all LEDs on | full 3x3, measured from three bare single-LED frames | `t = inv(A) y` (`icc`) |
| Camera + white light | the bands are the camera's own wide filters; frames of the bare light do not isolate them | nothing in this skill (it would take spectral data of camera, light and dyes) |

A scanner file fits its row when it is a positive-mode scan of the negative
with a known transfer and the scanner software's colour management, inversion
and local corrections off. What the file type alone cannot show (a colour
matrix already applied, broad filters) is reported as unknown.

A separation is exact for single-wavelength bands, a linear sensor, LEDs that
add up and no offset. A real LED has width, and dye absorption and sensor
response change across it, so a residual remains that no 3x3 removes. Dye
overlap (one dye absorbing in another dye's band) is a property of the film,
not of the capture: the density `Matrix` approximates that, from chart
calibration or as an empirical mask validated on reserved materials.

Both RGB LED routes run on Workflow A with identity `Matrix` and
`ColorMatrix`. A custom density matrix is not supported on them yet: its
binding does not record the separation, and `calibrate_film.py` writes
`color_space=0` (which bypasses the profile) and does not read the merged
float TIFF.

No RGB LED roll has been converted with this skill. Checked so far: the script
on synthetic data, and on one real raw that ART applies the profile's matrix
to within its fixed-point rounding (about `2e-5`) and carries negative
separated values through the working conversion. The editor's preview and
detail views were not run. Report the first roll from a new setup as
provisional, and ask for both capture modes of a few frames when the user can
shoot them: one-LED exposures are the reference an all-on separation is
checked against.

### One raw recipe for the bare frames and the roll

Bare frames stand for the roll only if both pass through the same raw
processing and the same light. Anything that scales one channel, one region or
one frame by itself changes `A` between measurement and use, and the check in
step 3 below cannot see it (it confirms the profile is applied, not that `A`
is right). Fix one recipe, apply it unchanged to every bare frame and every
roll frame, and keep it with the setup's files:

- white balance `CustomMult` `1;1;1`, `[Exposure] HLRecovery=Off`,
  `[RAW] PreExposure` and raw black/white points untouched, the same demosaic
  and CA setting, `[Spot Removal] Enabled=false`, no crop or geometry edit on
  frames that are measured or exported for merging;
- flat-field: the same `FlatFieldFile` for every frame or none, with
  `FlatFieldAutoClipControl=false` (it scales each image from its own maxima);
- no clipped channel in any bare frame;
- an offset is not removable afterwards: `y = A t + d` gives `t + M d`, and a
  profile has no constant term. ART removes the sensor black level; ambient and
  stray light have to be excluded at capture. A frame with the light off at
  the roll's exposure shows what is left, to compare with the densest film
  reading. The script takes no `dark` value for this reason.

A setup is one light, one camera and lens position, one raw recipe and one
set of LED exposures. Give it a name that no other setup shares (`"setup"` in
the measurements, `--setup` for `merge`); that name is the `light` of the
basis.

### One exposure, all LEDs on

Frames needed, without film: the red LED alone, the green LED alone, the blue
LED alone. Their shutter times may differ from each other and from the roll:
only the ratios inside each frame matter. A bare all-on frame at the roll's
light setting is optional and sets unity.

1. Open the three (or four) frames with the raw recipe and
   `[Color Management] InputProfile=(none)`. Read an unclipped central square
   of each (up to 256 pixels a side) with
   `sample_spots(stage="source", space="input")`.
2. Write the readings to a measurements file and run the script. Keep the
   three files in the setup's own folder: one setup serves many rolls.
   ```json
   {"setup": "<camera> + <light> + <recipe>", "unit": 65535,
    "red": [R, G, B], "green": [R, G, B], "blue": [R, G, B],
    "all_on": [R, G, B]}
   ```
   ```
   uv run scripts/rgb_led_capture.py icc rig.measurements.json --out rig.icc --json rig.report.json
   ```
3. Apply the report's `set` values to every frame of the roll on top of the
   raw recipe. `InputProfile` must be the `file:///...` URI the report prints:
   ART resolves the stored value as a URI, and a plain `file:C:/...` silently
   falls back to the camera matrix. Confirm on one frame that
   `sample_spots(stage="source", space="working")` equals `matrix @` the
   `space="input"` reading, on a spot whose three separated values are well
   above zero (a spot mean never reads below one code). Repeat the check after
   the sidecars have been saved and reopened, before any batch: a profile ART
   cannot find is replaced by the camera matrix without an error.
4. Continue with Workflow A on `space="working"` samples, passing the report's
   `basis` to `pooled_fit.py --basis`.

The profile is a carrier for a signed matrix, valid in ART. Its colorants can
be negative, which the ICC specification does not allow; do not hand it to
other software as a camera profile, and never clamp it.

Reading the report:

- `leak[c][j]`: camera channel `c`'s reading of LED `j` relative to LED `j`'s
  own channel. This is the mixing the profile removes.
- `condition_number`: the worst-case sensitivity of the solve. `noise_gain`:
  per band, what the separation would do to noise if the three camera channels
  had equal independent noise. Neither is a noise measurement; the spread of
  repeat readings is.
- `unity` and `led_scale`: what a separated value of 1 stands for. `led_scale`
  moves with the single-LED shutter times as much as with the LED drive, so
  its values mean nothing by themselves. Any positive all-on reading is
  reproduced exactly by three independent columns, so the all-on frame sets
  unity and does not test that the LEDs add up; a bare two-LED frame or the
  paired one-LED exposures do.

A separated value can fall to zero or below where one band is very dense and a
neighbour is bright; ART clamps it at `TransmissionFloor` per pixel. Floor hits
(`floor_hit_frac` at `stage: "converted"`, `max_size=0`) have several causes:
real density, noise the separation amplifies, a leftover offset, band width, a
wrong or unapplied profile. Repeats and paired one-LED exposures tell them
apart; say which were available. Never raise `flare` or edit the matrix to
hide them.

The profile is one matrix for the whole frame. Read each bare single-LED frame
at the centre and toward the corners as well. Channel ratios that change with
position mean one matrix does not hold across the gate. LED levels that fall
off differently from each other mean the light's colour changes across the
gate, which a flat-field from the all-on frame (it equalizes only their sum)
does not remove. Report either with its measured size against repeat readings.

### Three exposures, one LED each

Frames needed per negative: one exposure under each LED with film and camera
unmoved.

1. Open the three exposures with the raw recipe, `InputProfile=(none)`,
   `OutputProfile=(none)` and `[Film Negative]` disabled. A raw flat-field, if
   used, is the bare frame of the same LED for every negative. Export each with
   `render_intent="scene_linear"` (32-bit float TIFF).
2. Merge:
   ```
   uv run scripts/rgb_led_capture.py merge --r R.tif --g G.tif --b B.tif --out <frame>.tif --setup "<setup>" --json <frame>.report.json
   ```
   `--channels` names the camera channel read from each exposure (default
   `R,G,B`); choose another only when the bare frames show a different channel
   reads that LED more strongly.
3. Apply the report's `set` values to the merged TIFF (the linear-scan recipe)
   and continue with Workflow A on `space="input"` samples, passing the
   report's `basis` to `pooled_fit.py --basis`. ART reads negative values in a
   float TIFF as zero.

Each band keeps the level of its own exposure: the merged value is `b_j * t_j`
with `b_j` the bare level of LED `j`. A `b_j` that is the same for every frame
goes into the fit's channel offsets. One that changes between frames does not:
doubling only the blue exposure of one frame moves its blue density by `0.301`,
and the fit reads that as scene colour. Keep shutter, aperture, ISO and drive
of each LED fixed for the roll and record them with the setup; a frame that
needs more exposure gets the same factor on all three, which the capture
exposure normalization below handles. With a bare frame of each LED at those
settings, pass `--bare R,G,B` (the read channel's level in each, read as in
step 1 above) so unity is the bare light. Without it the bands are relative:
`flare` and floor values are then in each band's own units, and the result is
not an absolute transmission.

`shift_to_green` measures the whole-pixel shift of the red and blue bands
against green in five windows (centre and four quadrants) on the image's own
edges. `agreed` is true only when at least two windows have edges and all of
them give the same shift:

- agreed and zero: the triplet is still.
- agreed and not zero: film or camera moved. Reshoot when possible; otherwise
  `--align` applies the shift and trims the frame. Keep the unaligned merge and
  compare enlarged crops at the centre and corners of both.
- not agreed: there is no measurement, and `--align` refuses. The frame may be
  smooth, hold a repeating pattern, or be displaced differently across the
  field (rotation, film curl, lateral chromatic aberration). Look at enlarged
  crops across the field; pass `--red-shift=DY,DX` / `--blue-shift=DY,DX` only
  for a shift that is visibly the same everywhere.

A correlation always has a highest point, so a single window's shift proves
nothing, and a move by whole periods of a repeating pattern is invisible.

On a conventional Bayer sensor with the default channels, the red and blue
bands come from a quarter of the sites and green from half; the demosaic
interpolates the rest.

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
  - **Linear NamiColor (`HDCurve` empty)**:
    ```
    NamiColorShift_frame,c = NamiColorShift_ref,c + NamiColorInputGain * (M @ [1, 1, 1])_c * log10(s)
    ```
    `scripts/pooled_fit.py` applies this exact vector compensation consistently to
    picks, `--base` (via `--base-frame`), and the folded per-frame shifts.
  - **Active `HDCurveR/G/B` (calibrated `.filmcal.json` or `--soft-toe`)**:
    translate the **density knot abscissae `d`** (NOT `NamiColorShift`, which
    acts post-curve on `h`!):
    ```
    d_knot_frame,c = d_knot_ref,c - (M @ [1, 1, 1])_c * log10(s)
    # or equivalently, across scanner gain sessions using measured unexposed rebate:
    d_knot_frame = d_knot_cal + M @ (D_base_frame - D_base_cal)
    ```
    `scripts/pooled_fit.py --soft-toe` applies this per-frame density translation
    automatically for every frame's `s`.
  Never double-count by applying both sample normalization and profile shift to
  the same input.

The formula is a model of the light that reached the sensor; the unexposed film
base is a measurement of it. Where the frames show base, check the model before
fitting, using the squares inside one frame (`d_vs_frame_mD` of
`frame_candidates.py`) as the measure of what agreement means:

- **Base colour** (`D_R - D_G`, `D_B - D_G` of the base) must be the same in
  every frame; no exposure multiplier can change it. If it moves between frames,
  a setting ahead of the logarithm differs per frame. Under
  `color_space=working` the white balance is one: a camera on automatic white
  balance stores a different one in each frame. Set one `[White Balance]` for
  the roll (`Setting=CustomTemp` with one `Temperature` and `Green`, near what
  the camera read, such as the median of the frames' readings), name it in the
  fit's basis, and read the base and the candidates again. An opened frame
  still on `Setting=Camera` shows its own reading:
  `art-axi profile <frame> --groups "White Balance" --all`.
- **Base level**, after dividing by the model's `s`, must then be the same in
  every frame too. If it still moves, and the bare light in the perforations
  moves with it, the light or the exposure varied in a way the metadata does not
  record. Take `s_frame = base_G,frame / base_G,reference` from each frame's own
  base instead, and give `--base` as the reference frame's (`s = 1`).
  `collect_picks.py --base-from` does this against the roll's median base.

Without visible base neither check exists: say so, and treat the shared setup
as an assumption.

## Pooled roll fit (NamiColor — primary uncalibrated workflow)

A roll shares film and digitization, so its channel slopes are common; each
frame adds its own offset (scene light). `scripts/pooled_fit.py` (run with
`uv run`; input format in its docstring) performs steps 2–7 and outputs a full
JSON reproducibility manifest (`basis`, `matrix`, `color_matrix`, `floor`,
`gamma`, `W`, `black_mode`, full-precision `flare`).

1. **Evidence**: table from "Choosing neutral references". Fit `material` rows
   for slopes and frame neutral offsets; optional `uniform_surface` rows
   contribute slope evidence only via an independent per-surface intercept
   `("surface", frame, object_id)` without ever affecting frame neutral offsets;
   compare `uncertain` rows against the fit (a frame with no `material` row
   gets a weak offset from `uncertain` rows); `C` rows only describe light.
2. **Observation model**: for `material`, `uncertain`, and `C`, squares sharing
   `(basis, frame, object_id)` average into one observation. For
   `uniform_surface`, distinct brightness levels on one surface `(frame, object_id)`
   stay separate observations (grouped by optional `level` if given, otherwise
   one observation per square). Compute masked density `D` with vector exposure
   normalization `+(M @ [1, 1, 1]) * log10(s)`, full 3x3 covariance
   `M @ diag(sd_raw^2) @ M^T` (with consistent object-mean variance
   `sum(cov_i) / m^2`), and exact
   `var = cov[c,c] + k^2 * cov[G,G] - 2*k*cov[c,G] + 0.008^2`. All numeric
   inputs (`s`, `flare`, `k`, `den_G`, `g`, `floor`, `gamma`, `W`) are
   validated positive/finite.
3. **Robust pooled regression**: per channel `D_c = k_c * D_G + o_group` using
   within-group Theil-Sen initialization and iterated Huber weights (`c = 1.345`)
   on studentized residuals (`o_group` is `o_cf` for a frame's `material` rows
   and an independent nuisance intercept `o_{c,f,obj}` for each
   `uniform_surface`). When both `material` and `uniform_surface` carry slope
   evidence, inspect the `slope by basis` cross-check and any disagreement
   warning (`> 0.08` between `material` and `uniform_surface`).
   With `--base`, a frame's own offset weighs each neutral by what its density
   says about light. Near the base the film's curve is flat, so a small density
   error is a large error in light, and at the base itself every material shows
   the base's colour. `error in light, times` in the report is that factor. With
   the soft toe on, a neutral's offset is the one that renders it neutral through
   that toe, not the straight line's; the residuals are read the same way. The
   slopes are neither read nor weighted this way. Step 6 says when a neutral is
   too close to the base to count.
4. **Nonlinearity warning (multi-cause, NOT an automatic flare diagnosis)**:
   strictly on true slope rows (`material` + `uniform_surface`) with span >= `0.5 D_G`, sufficient
   multi-observation groups, full numerical rank (`matrix_rank(X) == ncol`), and
   independent quadratic support orthogonal to `D_G` and group intercepts, test
   quadratic term `q_c * (D_G - 1.2)^2`. Sparse rolls (1 observation/group),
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
     least **3 informative frames** (frames carrying at least one intercept
     group — `material` frame or one `uniform_surface` — with within-group span
     >= `0.3 D_G`, NOT merely 3 total frames or cross-group span) **and** at
     least **50% valid resamples** before computing a finite `data_se`;
     otherwise `data_se` is emitted as JSON `null` with an explicit
     `data_se_reason` (strict RFC-8259 JSON, `allow_nan=False`, never emitting
     `Infinity` or `NaN`).
   - Slope is NOT SET if fewer than 3 informative frames exist, bootstrap valid
     fraction < 50%, a single frame moves `k` beyond tolerance in leave-one-out
     (dropping all `material` and `uniform_surface` rows of that frame together),
     or `uncertain` rows in >= 3 frames disagree systematically in one direction.
   - **Search gate**: on a multi-frame roll where the slope is NOT SET, every
     frame without `material` rows or a multi-spot `uniform_surface` must be
     searched a second time (`"searches": 2`) before the fold is printed.
     Falling back to `--prior` (even with zero `material` rows) **never**
     bypasses this gate; only an explicit same-basis `--slopes` preset skips it.
   - With the slope NOT SET and neither `--slopes` nor `--prior` given, the
     script reports what the roll alone gives (JSON `roll_k`, `k: null`) and
     stops: no offsets, residuals, uncertain-row comparisons or NamiColor.
   - When the slope remains unset after the second search, use a same-basis
     `--slopes` preset or a `--prior kR,kB` from `film-slopes.json` (or `1,1`
     when no record exists). The prior does not replace what the roll shows:
     the two are averaged, each by its error, and the report gives both. The
     roll's error is `sqrt(a^2 / S + t^2 * sum((S_f / S)^2))`, with `S_f` the
     squared `D_G` spread of frame `f`'s neutrals about their mean and `S` their
     sum. `a` is one neutral's miss of its frame's line (11 mD in red, 21 in
     blue) and `t` one frame's miss of the film's slope (0.042, 0.065). On 10
     pick sets of 5 rolls it matched what 1 to 4 frames really missed the slope
     of the roll's other frames by; the bootstrap, where it gave a number, said a
     third of it. The prior's is 0.15 unless given. There the average was about as good as a
     prior from similar rolls, and far better than one that is off (red error
     0.06 against 0.24 for `1,1`). Never pass an unset roll's own number
     (`roll_k`) as `--slopes`: that hides that it is not settled.
6. **Each frame's offset**: frames of a roll share the film and the capture, not
   the light, so no frame says anything about the light of another.
   - A frame with neutrals keeps the offset they give (`final` equals `fit`),
     with its error `se`. From `uncertain` rows only, the error includes the
     doubt about the material and the offset is marked weak.
   - A frame without neutrals takes the **sun offset**: the offset of a neutral
     in direct sun, the light daylight film is made for. It belongs to the film,
     the capture and the slopes, and is measured on this roll from the
     `material` rows of the frames marked `"light": "sun"`. The report gives its
     error and how much those frames differ. For the frame that takes it, it is
     a default and no evidence: under warm lamps or mixed light it can be far
     off, so say so for such a frame.
   - A frame whose neutrals all lie too close to the film base takes it as well
     (`near_base` in the JSON; its own `fit` is still listed). Two measured errors
     decide it. One well exposed neutral lies 8 mD in red and 13 in blue from the
     others of its frame, and `error in light, times` as much near the base. The
     sun offset lies 30 and 47 mD from what a frame in other light gets from its
     own good neutrals. Where the first passes the second in either channel, the
     neutral tells less than the default: with the soft toe that is within about
     35 mD of the base. On 8 pick sets of 5 rolls such neutrals were off by 59 mD
     and the sun offset by 36; above that, the frame's own neutrals were better.
     Such a frame is often a dark object chosen for want of another: look for a
     denser neutral in it. Without a sun offset it keeps its own and is noted
     `no basis for its colour`.
   - Without a sun frame that has `material` rows there is no sun offset, and a
     frame without neutrals has none: search it, or the sun frames, again.
     Never fill in a value.
   - `from the sun offset` is what a frame's neutrals say about its light. A
     large value is either coloured light or an object that is not neutral;
     look at the picture to tell which.
   - `--keep-light` gives every frame the sun offset, the "light as recorded"
     rule. Each frame's own fit is still listed.

   Mark a frame `sun` when the subject itself is lit by direct sun: hard
   shadows, lit and shaded sides. Judge by the shadows, never by colour. Any other
   wording of `light` is for the reader. A colour temperature guessed from the
   picture is no substitute for a neutral: tested against measured offsets it
   did worse than one constant for the roll.
7. **Fold into physical NamiColor**: keeping green `den_G` and `s_G`,
   `a = 1 - g * log10(16)`:
   - `den_c = k_c * den_G`, `gain_c = 1 - den_c`
   - `shift_c = k_c * (a + s_G) - a - g * o_final,cf + g * (M @ [1, 1, 1])_c * log10(s)`
   - The engine adds the master shift to every channel's, and each slider spans
     `-1..1`. Green is the reference (`k_G = 1`, `o_G = 0`), so its shift is
     where the film sits in the capture's range:
     `NamiColorMasterShift = shift_G`, `NamiColorShift_c = shift_c - shift_G`
     (green `0`; red and blue hold the colour). A part outside the span means
     the film base is far down the capture's range: the script warns, and the
     scan needs more exposure.
   - `s_G` comes from `--base`, or from `--green den_G,s_G` when there is none;
     without either the script folds nothing. Under `open_linear` it multiplies
     all three channels by the same factor, `10^(1023 * s_G / (300 * den_G))`,
     so any value within the sliders' span (`--green 1,0`) gives the same
     colour and exposure sets the brightness.
   - Keep `g / den_G = 500/1023 = 0.4888` (scene-linear exponent `e = 1.67`,
     Cineon spacing).
   - `BlackMode` is **`open_linear`**. `--base` anchors base green at code 95,
     checks all 3 base channels in `diagnostics.base_anchor_check`, and adds the
     soft toe below. `--black-mode luminance_black` takes the base's light off
     instead of the toe, never on top of it; `--black-mode open_linear` with
     `--base` does neither.
   - **Base-anchored soft toe (default with `--base`; `--soft-toe P` sets its sharpness)**:
     replaces the sharp linear extension near film base with per-channel
     14-knot monotonic PCHIP `HDCurveR/G/B` curves (including a bounded-slope
     anchor knot right at `D_base` capping sub-base grain extrapolation to
     `<= 12 dex/D`, i.e. `<= 0.40 EV / 0.01 D`)
     `h_soft(D) = h_lin(D) + ln(-expm1(-P * ln(10) * (h_lin(D) - h_lin(D_base)))) / (P * ln(10))`
     (default `P = 2.5`, valid `0.5..20.0`), baking linear gain and shift into
     the curves (`namicolor_gain = [0, 0, 0]`, `namicolor_shift = [0, 0, 0]`,
     `black_mode = "open_linear"`). Midtones/highlights match linear NamiColor
     asymptotically (`< 0.002` dex above `D_base + 0.75 D`), while near-base
     shadows roll off smoothly to neutral zero exposure per channel.
   - Why the toe is the default: against a published characteristic curve
     (spektrafilm's Kodak UltraMax 400), its light is within `0.04` log10 from
     `0.04 D` above the base upward and `0.06` at `0.02 D`. `luminance_black` is
     the same formula with `P = 1` on luminance: at `0.07 D` it reads `0.46` too
     dark (1.5 stops), at `0.2 D` still `0.2`, which blocks the shadows of thin
     negatives. Plain `open_linear` reads `0.3` too light at `0.02 D` and leaves
     the base grey. One stock's curve was compared, not a measurement of the
     roll in hand.
   - The toe acts per channel, so it can move the colour of what lies close to
     the base either way; `diagnostics.toe_neutral_shifts_ev` gives the move at
     each neutral.
   - Each frame's JSON output separates a clean, strictly valid typed
     `edit_profile` (`adjustments.film_negative`: `enabled`, `film_type`,
     `input_gamma`, `namicolor_input_gain`, `namicolor_gain`,
     `namicolor_master_shift`, `namicolor_shift`, `black_mode`,
     `cineon_reference_white`, `transmission_floor`, `flare`, `color_matrix`,
     `matrix_preset`, explicit `hd_curve_r/g/b` resets or soft-toe knots, master
     gain and black `0`, `namicolor_fit_base=false`) from
     `diagnostics` (`gain`, `shift`, `s_G`, `den_G`, `exponent`,
     `base_anchor_check`, and `soft_toe_p` / `d_base_frame` when enabled).

### Slope record

Presets and priors come from `film-slopes.json`, kept beside the rolls. It lists
slopes that rolls actually set, never prior-weighted results:

```json
[{"roll": "roll-01", "film": "Kodak UltraMax 400",
  "camera": "<camera>", "light": "white LED panel",
  "basis": {"input_profile": "(cameraICC)", "working": "Rec2020",
            "color_space": 1, "input_gamma": 1},
  "kR": 0.80, "kB": 1.00,
  "kR_boot90": [0.79, 0.81], "kB_boot90": [0.98, 1.02]}]
```

An entry with the same film, camera, light, and basis is a preset (`--slopes`).
Otherwise the nearest entries with the same camera, light, and basis give the
prior (`--prior kR,kB`), or `1,1` when none match. Ask the user before
appending a newly set roll slope.

For an RGB LED roll, record the `basis` object `rgb_led_capture.py` reports
(the setup's name, capture mode, and the separation profile's digest or the
channels read) as the entry's `light` and `basis`. Entries from white light,
from a scanner, from another setup, or from the other RGB capture mode do not
match it. An all-on roll converted without a separation is its own basis: name
its light `<setup>, unseparated`.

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
   `cineon_channel`). When `--base R,G,B` (raw transmittance in `(0, 1]`, decoded
   with the active TRC) or `--base-density R,G,B` is provided under
   `BlackMode=open_linear`, appends a 6-knot base-anchored soft-toe tail
   (`--soft-toe [P]`, default `2.5`) below the darkest fitted knot so deep
   shadows below the darkest ColorChecker bracket roll off smoothly to film base
   instead of extrapolating linearly.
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

To use the result, apply the `.arp` snippet of the `.filmcal.json`
(`[Color Management]`, `[White Balance]`, `[Film Negative]` with its
`MatrixBasis`) to rolls of the same film and rig. Per frame, set
`Exposure.Compensation` and, for scene light, a small `NamiColorShift`; finish
as for any roll.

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
- **Uniform-surface shading pairs (`uniform_surface`, slope-only)**: when
  graded neutral materials are scarce, two or more spots at distinct brightness
  levels on **one flat, single-normal, near-neutral / very low-saturation matte
  surface** (plaster wall/ceiling, concrete, off-white/beige drywall, grey
  stone, dry pavement) under **one illuminant** with pure geometric/distance
  falloff (e.g. flash falloff, single-window interior falloff) may be tagged
  `basis: "uniform_surface"` sharing `object_id` (and optional `level`).
  Because narrow spans magnify any illuminant colour difference as
  `Delta_light / Delta_D_G`, and chromatic surfaces place R, G, and B on
  different parts of their H&D curves (plus dye cross-talk), **never** use:
  - visibly coloured/chromatic surfaces (even in single-illuminant bracketed
    ColorChecker tests on linear scans, chromatic patches bias `k_R`/`k_B` by
    `+-0.10` to `+-0.28`),
  - curved/angled outdoor surfaces whose top faces sky and whose side/underside
    faces green grass, warm earth, or coloured ground (inflates `k_B` by ~+0.20),
  - sunlit-vs-blue-sky-shadow pairs (depresses `k_B` by ~-0.30),
  - multi-illuminant interiors.
  Keep `SPAN = 0.3 D_G` unchanged for setting a slope; always inspect the
  `slope by basis` cross-check and leave-one-frame-out diagnostics.
- **Measurable**: well inside one material, clear of edges, text, reflections,
  and specular sheen. Only squares beyond doubt are `material`.
- **Independent**: several objects across dark, mid, and bright bands; squares
  on one object collapse to one observation.
- **Searched**: check every object, background, and ground for its darkest and
  brightest large neutral areas before giving up.

Steps:

1. Render each frame whole at 1600 px, in the view that `provisional_sheet.py --items`
   put in its working profile; note on which side of the picture the top of
   the scene lies (what is ceiling or sky, what is floor, which way things hang
   and stand), then content, light, contamination, and candidate areas.
2. Place squares on every candidate area (>=10 per frame on >=4 objects across
   bands where available; doubtful ones become `uncertain`).
3. Write the frame's picks file (step 5) and run `roll_check.py squares` on it:
   every square enlarged, with its green density `d`, red and blue against it
   (`r`, `b`) and its spread `sd`. Move squares touching edges or foreign
   material, and run it again after moves, into a new `--out` folder.
4. Compare those numbers within the frame: sd <= ~2× peers, blacks not >0.08 D_G
   diluted, `r` and `b` of one material within ~15 mD, of different materials at
   similar `d` within ~25 mD. `material` squares that part further than that
   cannot all be neutral in one light: compare them side by side and make the
   doubtful ones `uncertain`.
5. Record per square: material, `object_id`, x, y, size, basis (`material`,
   `uniform_surface`, `uncertain`, or `C`) and reason, and per frame `up`, its
   light and `searches`, in one JSON file per frame (format in `collect_picks.py`,
   which measures the squares again and merges the files). Write positions as you
   read them on the preview and its long edge as `"preview": 1600`; the scripts
   convert them to frame pixels. Show marked previews
   (`M1`, `U1`, `C1`).
6. After `pooled_fit.py`, revise basis only with a visible scene/material reason
   and refit until stable. Promote `uncertain` only when its own doubt is
   cleared visually or by a larger clean square; lying on the fitted line never
   clears doubt. A demoted row stays demoted.
