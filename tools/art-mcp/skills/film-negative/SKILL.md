---
name: film-negative
description: Convert camera-captured or scanned colour-negative frames and rolls in ART with physical NamiColor, with or without visible film base, ICC/DCP profiles, or ColorChecker calibration. Use shared capture conditions to estimate conversion, adapt individual scenes, and assess the rendered result.
---

# Converting colour negatives

Use the existing `art-render` / `art-axi` tools. The aim is a coherent, plausible positive that preserves the recorded scene, not merely a recognizable inversion. Without capture/film characterization, describe colour recovery as an estimate and distinguish observations from assumptions.

ART's film-negative engine is physical **NamiColor**. Two workflows share the same engine:
- **Primary (uncalibrated roll workflow — no ColorChecker, no DCP, no ICC required)**: fit roll-pooled channel slopes and light-group-shrunk per-frame offsets with `scripts/pooled_fit.py` using `BlackMode=luminance_black` (with `--base`) or `BlackMode=open_linear` (without `--base`). Empty `HDCurveR/G/B` and identity `Matrix`/`ColorMatrix` work seamlessly out of the box, and `scripts/black_curve.py` is no longer needed.
- **Optional upgrade (calibrated physical workflow — when bracketed ColorChecker scans are available)**: run `scripts/calibrate_film.py` to verify scanner TRC and fit a reusable `.filmcal.json` with density decoupling (`Matrix` $M_D$), per-channel PCHIP sensitometric curves (`HDCurveR/G/B`), linear colorimetric matrix (`ColorMatrix` $M_{\text{RGB}}$), and `BlackMode=open_linear` (or `luminance_black`).

Keep source images and sidecars unchanged unless the user asks to save them. Consult "NamiColor and the processing basis" in [reference.md](reference.md) before selecting controls.

## Establish usable evidence

Understand the requested result, available profiles and capture conditions before choosing adjustments. A roll normally shares its digitization setup; individual frame exposure, placement and scene lighting can still differ. Separate evidence of a changed setup from ordinary scene variation.

Inspect input metadata first (`inspect_image` / `art-axi inspect`) and record `embedded_icc` and `resolved_input_trc` (`raw_linear`, `embedded_icc`, `explicit_profile`, `linear_icc`, `srgb_fallback`, `none`, `unsupported_icc_trc`, or `ocio_profile`). These are honest diagnostics, never hard blockers:
- **RAW files without DCP/ICC**: work directly (`raw_linear`). When using `color_space=working`, turn off a DCP's hue/saturation map and look table (`[Color Management] ApplyHueSatMap=false`, `ApplyLookTable=false`) before fitting. Alternatively, `color_space=input` inverts on true demosaiced linear sensor RGB before camera WB/matrix.
- **Unprofiled non-RAW scans (TIFF without embedded ICC) — explicit no-ICC recipes**: ART defaults to `InputProfile=(cameraICC)`, which reports `embedded_icc: false` and `resolved_input_trc: "srgb_fallback"` (sRGB EOTF decoding, e.g. `0.5 -> ~0.214`) and rejects `InputGamma != 1`. Pin the scan's transfer, working space, and neutral WB explicitly:
  - **Linear 16-bit scan (no ICC)** (e.g. Nikon Coolscan / VueScan linear TIFF): set `[Color Management] InputProfile=(none)`, `WorkingProfile=Rec2020`; `[White Balance] Enabled=true`, `Setting=CustomMult`, `Multipliers=1;1;1`, `Equal=1`; `[Film Negative] ColorSpace=0` (`input`), `InputGamma=1`.
  - **Power-gamma scan (no ICC)** (e.g. gamma `1.8` or `2.2`): same `[Color Management] InputProfile=(none)`, `WorkingProfile=Rec2020`, and neutral WB (`Setting=CustomMult`, `Multipliers=1;1;1`), with `[Film Negative] ColorSpace=0` (`input`) and exact numeric `InputGamma=<gamma>` (e.g. `1.8` or `2.2`).
  - **Untagged sRGB-encoded scan**: keep `InputProfile=(cameraICC)` (or assign an explicit sRGB ICC profile), `WorkingProfile=Rec2020`, neutral WB (`Setting=CustomMult`, `Multipliers=1;1;1`), and `[Film Negative] ColorSpace=0` (`input`), `InputGamma=1`.
  - **LUT-only ICC (`unsupported_icc_trc`) or OCIO (`ocio_profile`)**: rejected on `color_space=input` (no separable per-channel TRC); use `color_space=working` with `InputGamma=1` instead.
  - When a scan's transfer curve is unknown, verify it with bracketed neutrals (`calibrate_film.py --trc auto`) or state the unverified-TRC caveat explicitly. With `color_space=input`, ART linearizes non-RAW scans using only the input TRC before `-log10` without applying an RGB colour matrix prior to inversion.

For a whole roll, keep images out of main context where possible: prefer one contact sheet over many single previews, and delegate per-frame visual picking to subagents when available, verifying a sample of picks yourself.

Confirm that previews arrive as viewable images before using them as evidence ("Viewing previews" in [reference.md](reference.md)). Inspect each frame's orientation and picture boundaries before estimation; derive geometry per frame and verify all four edges in an enlarged crop of the final render ("Per-frame geometry" in [reference.md](reference.md)).

Turn off ART's default tone-curve histogram matching (`tone_curve.histogram_matching=false`) before judging any positive. Keep the diagnostic viewing response consistent during fitting.

## Workflow A: Uncalibrated roll conversion (primary path)

Use this workflow whenever no ColorChecker calibration exists (including unprofiled TIFFs and RAWs without DCP/ICC). Channel slopes and offsets come only from `scripts/pooled_fit.py`; master and black terms stay `0`, `namicolor_fit_base` stays `false`, and brightness is set with scene exposure and the tone curve. Give the script `--base` (median of a uniform strip in the middle of the rebate, away from holes and picture edges, or the thinnest on-film area at a low percentile) so it anchors base green at code 95 with native `BlackMode=luminance_black` (or omit `--base` and pass `--green den_G,s_G` for `BlackMode=open_linear`). Apply the script's clean typed `edit_profile` payload (`frames.<f>.edit_profile.adjustments.film_negative`), which includes `namicolor_input_gain`, `input_gamma`, `black_mode`, `transmission_floor`, `cineon_reference_white`, `flare`, and explicit `hd_curve_r/g/b: []` and matrix resets (separate from `frames.<f>.diagnostics`).

1. **Align channels with a pooled roll fit**: pick neutral squares per frame by "Choosing neutral references" in [reference.md](reference.md) (clean frame check, neutral by material, one light, measurable squares, independent objects and tones, active search, zoom & numeric checks, explicit `material`/`uncertain`/`C` basis). Run `scripts/pooled_fit.py` (steps 2–7 of "Pooled roll fit" in [reference.md](reference.md)):
   - Fits one robust set of roll slopes and one offset per frame, shrinking each frame toward its light group by its evidence.
   - Reports bootstrap uncertainty only when >=3 informative frames (D_G span >= 0.3) and >=50% valid resamples exist (`data_se = inf` otherwise, preventing false certainty).
   - Never bypasses the `searches < 2` gate when falling back to `--prior`: on a multi-frame roll where the slope is not set, search frames without `material` rows a second time, set `"searches": 2`, and refit before using `--prior`.
   - When too few frames carry the slope (including single-frame jobs), pass a same-basis preset (`--slopes`) or a prior (`--prior`) from the slope record ("Slope record" in [reference.md](reference.md)); never set slopes or offsets by hand.
   - Check both raw fit residuals and post-shrinkage final residuals in the script's output, plus any **nonlinearity warning** (multi-cause: H&D toe/shoulder, unverified scanner TRC, mixed materials, or optical flare — **never** blindly refit with `--flare`, because subtracting excess flare pushes dense-negative positive highlights toward `TransmissionFloor` and distorts highlights).
   - Done when every frame has a picks entry, any unset multi-frame slope passed the second-search gate, graded neutrals decode neutral at `stage: "converted"` within tolerance, bootstrap interval / prior and shrinkage are explained by scene light, and the reproducibility manifest is recorded. Mark prior-only + `uncertain`-only conversions as provisional. When a roll sets its own slope, offer to add it to `film-slopes.json`.
2. **Optional digital mask**: only if saturated colours show dye cross-talk that slopes cannot fix, try a Custom `Matrix` (ART applies `0.7 + M*(D - 0.7)` before channel alignment), then refit step 1 with `pooled_fit.py --matrix` (which applies exact per-channel `(M @ [1,1,1]) * log10(s)` capture exposure compensation even when mask rows do not sum to 1) and verify on reserved materials.
3. **Exposure, open-domain headroom, and tone curve**:
   - Native `BlackMode=luminance_black` subtracts the Cineon black floor `c0` from exact working-space luminance `Y` and scales `(R, G, B)` uniformly, eliminating per-channel shadow hue explosion without `black_curve.py`. Note that anchoring `--base` green at code 95 puts `Y == c0` only when the base lies on the fitted neutral line: check `diagnostics.base_anchor_check.predicted_Y_over_c0` (all 3 base channels after final offsets) and verify the actual converted base patch in ART. `BlackMode=open_linear` outputs strictly positive open-domain linear light (`E = W * 10^h`) with no black-floor subtraction in `FilmNegative`. (`scripts/black_curve.py` is deprecated and legacy-only for `BlackMode=cineon_channel`.)
   - **Pre-tone highlight headroom check**: before trusting `ToneCurve`, inspect `image_stats` / `stage-stats` (`stage: "converted"`) for **`pre_tone_any_above_one_frac`** and **`pre_tone_all_above_one_frac`** (alongside `any_above_one_frac`, `all_above_one_frac`, and per-channel `negative_frac`, `above_one_frac`, `floor_hit_frac`). Remember that `stage-stats` computes those fractions on box-downsampled values when `max_size > 0` (which can average away small specular/highlight peaks), and note `Exposure.Black` can also shift pre-tone levels; pass `max_size=0` for exact pixel-level highlight checks, and lower `Exposure.Compensation` (or raise `[ToneCurve] WhitePoint`) whenever real highlight detail exceeds `1.0`.
   - **Tone-curve mode disclosure**: ART's `ToneCurve` `Neutral` mode applies **JzCzhz hue shifts (`+15°` red, `-5°` blue)** in addition to contrast/roll-off. Always verify colour balance at `stage: "converted"` or with `ToneCurve` disabled / in `Luminance` mode first; if `Neutral` mode is used for print-like aesthetic finish, disclose its hue shifts explicitly in the report.

## Workflow B: Calibrated physical conversion (optional upgrade)

When bracketed ColorChecker Classic scans (e.g. `-2..+2 EV`) are available for the film stock and digitization rig, run `scripts/calibrate_film.py`:
1. Verifies scanner TRC on the 6 neutral grey patches across exposure brackets in common normalized exposure (EV) units (accounting for configured `flare` and flagging indistinguishable power exponents as `unverified_ambiguous_trc`).
2. Jointly fits density decoupling $M_D$ (`Matrix`, `MatrixPreset=custom` with valid `MatrixBasis`, or `identity` when $M_D \approx I$), per-channel monotonic Fritsch-Carlson PCHIP H&D curves (`HDCurveR`, `HDCurveG`, `HDCurveB`), and neutral-preserving linear scene colorimetric matrix $M_{\text{RGB}}$ (`ColorMatrix`) against CIE D65/D50 ColorChecker Classic Rec.2020 targets under the exact selected `BlackMode` (`open_linear`, `luminance_black`, or `cineon_channel`).
3. Performs leak-free EV-grouped cross-validation (unique path IDs, auto-TRC selected strictly inside each training split, scalar exposure aligned on the 6 neutral patches only, reporting fixed-EV 0-DOF and neutral-gain-aligned independent chromatic CIE $\Delta E_{2000}$ side by side against a naive linear/identity NamiColor baseline), verifies serialized `.arp` prediction parity, and writes a reusable `.filmcal.json` containing a complete ART-loadable `.arp` snippet (`[Color Management]`, `[White Balance]`, and `[Film Negative]` with valid `MatrixBasis`).
4. Apply the `.filmcal.json` `.arp` snippet (`[Color Management]`, `[White Balance]`, and `[Film Negative]`) to rolls shot on the same film + rig, adjusting per-frame exposure via `Exposure.Compensation`, optional small per-frame scene-light trim via `NamiColorShift`, and final display rendering via `ToneCurve` (still performing the `max_size=0` `pre_tone_any_above_one_frac` headroom check!).

## Estimate jointly, reason from the result

Choose complementary representative frames and keep other frames for checking transfer. Treat capture-exposure differences separately from original-scene exposure and illumination ("Capture exposure normalization" in [reference.md](reference.md)).

Use image content and samples together. Inspect full sampling footprints at readable size inside the intended material, clear of dust, text, edges and reflections. A credible film-base patch is optional evidence; its absence does not block estimation. Reference-poor frames inherit a supported shared conversion with lower confidence.

Iterate from an observed problem: state what is wrong and where, separate geometry / scanner TRC / capture limitations / shared conversion / scene lighting / display tone-mapping causes, act on the root cause (picks, basis, TRC, or light groups — never eye-nudging channel slopes or offsets), and verify on full renders across tonal levels and other frames.

## Processing order and domains

Correct negative defects before inversion and positive defects after it:
- **Pre-inversion**: lens-profile vignetting (RAW only) and raw flat-field (`[RAW] FlatFieldEnabled=true` from a blank base or empty-light frame) act before inversion. Copy-light falloff makes rebates read denser than frame centres so thin shadows crush below the base anchor; use a raw flat-field before measuring `--base` and sampling ("Raw flat-field from a base frame" in [reference.md](reference.md)). Manual Vignetting Correction acts post-inversion and is wrong for negatives.
- **Post-inversion**: Denoise runs on the inverted positive (check darkest and midtone regions at 1:1).
- **Flare**: `flare` is a linear transmission fraction (`0..0.5`) subtracted before `-log10`. Estimate it only from a fully opaque area (holder/mask) in the same frame and lighting, never from film base or from curvature alone; subtracting excess flare pushes dense negative highlights toward `TransmissionFloor` and distorts positive highlights.

## Adapt scenes and finish the positive

Separate shared conversion from scene-specific exposure and illumination. Keep low-key scenes low-key. Without user instructions on coloured scene light (tungsten, sodium, dusk), apply one stated rule across the roll: either neutralize each frame's own neutrals (fitted offset) or keep the roll's daylight group mean so the light shows as recorded. Never mix partially.

Assess final display contrast separately from inversion. Check every final render for clipped highlights beyond emitters/speculars and crushed shadows; recover detail with exposure or tone-curve shoulder/toe before delivery.

## Verify and hand off

Label every quoted number with its stage (`source`, `converted`, or `display`), space, transfer, and unit ("Observing each stage" in [reference.md](reference.md)). Check `pre_tone_any_above_one_frac`, `pre_tone_all_above_one_frac`, per-channel `negative_frac`, `above_one_frac`, and `floor_hit_frac` at `stage: "converted"`, plus display clipping at `stage: "display"`.

Embed the output ICC profile on every display export (sRGB `RTv2_sRGB` by default; 16-bit TIFF for wide-gamut Adobe RGB / ProPhoto). For a linear intermediate, export 32-bit float TIFF with output profile `(none)` and declare its processing basis. Keep shared conversion presets separate from per-frame geometry and grading, verify by reloading saved profiles, confirm source preservation, and report what was compared, exact output paths, `resolved_input_trc`, any `ToneCurve` `Neutral` hue-shift disclosure, and remaining uncertainties.
