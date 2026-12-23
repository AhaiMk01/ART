---
name: film-negative
description: Convert colour-negative frames and rolls digitized with a film scanner or with a camera over white or RGB LED light in ART with physical NamiColor, with or without visible film base, ICC/DCP profiles, or ColorChecker calibration. Use shared capture conditions to estimate conversion, adapt individual scenes, and assess the rendered result.
---

# Converting colour negatives

Use the `art-render` / `art-axi` tools and the scripts beside this file. The aim is a coherent, plausible positive that preserves the recorded scene, not merely a recognizable inversion. Without capture or film characterization, describe colour recovery as an estimate and separate observations from assumptions.

ART inverts with physical **NamiColor**. Two ways set its parameters:

- **Workflow A, uncalibrated roll (primary)**: no ColorChecker, DCP or ICC needed. `scripts/pooled_fit.py` fits channel slopes shared by the roll and one offset per frame from neutral materials in the pictures.
- **Workflow B, calibrated (optional)**: with bracketed ColorChecker scans of the same film and rig, `scripts/calibrate_film.py` fits a reusable calibration.

Keep source images unchanged, and sidecars too unless the user asks to save them. Equations, controls and evidence limits are in [reference.md](reference.md), cited below by section name.

## A roll, in order

Everything ahead of the logarithm, and the orientation, is settled before anything is measured. What was read through a setting (base, candidates, samples) is read again when that setting changes.

Open the roll with `art-axi open <folder>` (or `open_image`); edits then change working profiles in memory, and the sidecars only when you save.

| Step | With | Leaves |
|---|---|---|
| 1. Capture check | `preflight.py <folder>` ([preflight.md](preflight.md)) | what the capture can and cannot show |
| 2. Input settings, flat-field | `edit`; [flat-field.md](flat-field.md) for linear TIFFs | the processing basis |
| 3. First look, orientation | `provisional_sheet.py <folder>` *, then `edit` | scenes, frames in direct sun, upright and unmirrored frames |
| 4. Picture boxes, film base | `frame_candidates.py <folder> --json frames.json` * | boxes and base squares, corrected by you |
| 5. Neutral picks | one file per frame, then `collect_picks.py <folder> <picks folder> --out picks.json` *, `roll_check.py squares` and `picks` * | measured picks, looked at enlarged and on marked sheets |
| 6. Fit | `pooled_fit.py picks.json --base R,G,B --json fit.json` | slopes, offsets, settings per frame |
| 7. Apply | `roll_items.py fit fit.json <folder>` and `roll_items.py crop frames.json <folder>`, each into `art-axi edit --items -`; `roll_check.py neutrals` * | converted, cropped frames that hold the fit |
| 8. Finish and exposure | `edit`, `roll_exposure.py <folder> --show <image>... --out <folder>` * | one exposure for the roll, chosen by the user, and its few exceptions |
| 9. Check and export | `sheet`, `stats`, `preflight.py <folder> --converted`, `export`, `roll_check.py edges <exports>` * | delivered files |

Run the scripts from `tools/art-mcp`: those marked * and `preflight.py` in its environment (`uv run --no-sync python skills/film-negative/scripts/<name>`; without `--no-sync`, uv may reinstall the package under a running server and break it), the others with `uv run skills/film-negative/scripts/<name>`. The text at the head of each script gives its formats and options.

Address the roll, not the frame, in every call that allows it: `art-axi stats`, `edit`, `preview`, `preset`, `inspect`, `sheet`, `save` and `export` take the folder, the MCP tools take `paths`, `source` or `items` (up to 50 images a call; split a longer roll). Values that differ per frame go in one call as well (`edit --items`). A loop of single-frame calls starts and renders once per frame.

Keep images out of the main context where possible: one contact sheet rather than many previews, and per-frame picking delegated to subagents when available, with a sample of their picks checked by you. Confirm that previews arrive as viewable images before using them as evidence ("Viewing previews").

Make a roll resumable with `scripts/roll_project.py`: `record` each step that leaves files behind, and run `check` first when picking the roll up again. A step recorded by its sidecar settings needs the sidecars saved; without the user's leave to save them, work on a copy of the roll. `scripts/step_replay.py` tests one recorded step by itself, without rerunning the roll. See "Keeping a roll resumable".

### Capture source

Every source ends at the same point: three linear band transmissions entering `-log10`. They differ in how well the bands are separated before it, and a density matrix after the logarithm cannot undo mixing that happened before. Settle the source from the files, the frames supplied, or the user, and name it in the fit's `--basis` and in the slope record. Commands are in "Capture sources and RGB LED capture".

- **Film scanner** (TIFF): a positive-mode scan with a known transfer and the scanner software's colour management, inversion and local corrections off; `color_space=input`. Its band separation is assumed, not measured; report processing you cannot rule out.
- **Camera, white light** (RAW): each camera channel integrates a wide band, so a channel density is not one dye's density, and saturated colours carry the uncertainty. `working` and `input` are both estimates.
- **Camera, RGB LED, one exposure**: given three bare single-LED frames, `scripts/rgb_led_capture.py icc` writes an input profile that separates the bands (`color_space=working`). Without them, convert as for white light in `color_space=input`, name the light as unseparated and report the uncorrected mixing.
- **Camera, RGB LED, three exposures**: `scripts/rgb_led_capture.py merge` builds one linear float TIFF (`color_space=input`).

The separation comes only from frames of the bare light, never from pictures, neutrals or a chart, and is never tuned to improve a render. It holds for the roll only when bare and roll frames pass through one recorded raw recipe and each LED keeps one exposure. Both RGB LED routes are untested on real rolls: use Workflow A with identity `Matrix` and report the result as provisional.

### Input settings

Inspect metadata first (`inspect`) and record `embedded_icc` and `resolved_input_trc`. They are diagnostics, not blockers; the table in "Input linearization" says what each value calls for.

- **RAW** works directly. With `color_space=working`, turn off a DCP's hue/saturation map and look table. `color_space=input` inverts on demosaiced sensor RGB ahead of white balance and matrix.
- **A TIFF without ICC** falls back to the sRGB curve, which is wrong for a linear or power-gamma scan. Pin its transfer, working space and neutral white balance by the recipes there. When the transfer is unknown, verify it with bracketed neutrals (`calibrate_film.py --trc auto`) or state the unverified assumption.

White balance under `color_space=working`, and any flat-field, are part of the basis: one setting for the roll. For a RAW use ART's raw flat-field, for a verified linear TIFF `scripts/flat_field.py`, unless the correction was already applied. Its reference is best shot as the bare light without film: whatever is in the gate is printed onto every frame. Only corrections that act before inversion suit a negative ("Processing order and domains").

### First look and orientation

`provisional_sheet.py` renders a positive sheet from in-memory copies and stores nothing. Use it to recognise frames, to see what lights each one and to find where neutral materials may be. Frames whose subject stands in direct sun, which hard shadows show, get `"light": "sun"` in the picks: their neutrals give the film's offset for frames that have none. Its colour is not evidence: never read a neutral, a cast or a fit quality from it, and never copy its shifts into a profile.

Settle rotation and mirroring now. Film scanned from the wrong side mirrors every frame, which readable text shows. An orientation is seen, not worked out: a frame that does not show at a glance which way is up (no ground, no people, a view straight up) goes through `provisional_sheet.py --turns <image>...`, which shows it all four ways with the `Rotate` of each, largest when given one frame alone. Choose the one in which the whole scene stands, over any single line, cable or object, and store the `Rotate` printed under it; a cut-out turned by hand misleads, because in a mirrored frame the turn goes the other way. `[Crop]`, spots and marks address the frame as it is oriented when they are read, so coordinates found before an orientation change have to be found again.

### Picture boxes and film base

`frame_candidates.py` proposes, for one roll at a time, a picture box and film-base squares per frame, and draws them on a sheet. They are candidates: look at the sheet and accept, correct or drop each one in the JSON file. How to read the sheet is in "Frame candidates". Where a holder hides the rebate or a frame shows no edges there is nothing to read; do not invent it. Verify all four edges of every exported picture on the sheets of `roll_check.py edges` ("Per-frame geometry").

The base also tests the shared setup, before frames are pooled. It is one material, so across the roll its colour (the differences between its channel densities) must agree, and its level may differ only by capture exposure; the scatter of the squares inside one frame says what agreement means. A colour that moves more means something ahead of the logarithm changed per frame, usually the as-shot white balance. A level that moves after shutter, ISO and aperture are accounted for means each frame's `s` must come from its own base ("Capture exposure normalization"). Without visible base, say that the shared setup is an assumption.

## Workflow A: uncalibrated roll

Slopes and offsets come only from `pooled_fit.py`, never from hand adjustment.

**Pick.** Follow "Choosing neutral references": clean frame, neutral by material, one light, measurable squares, independent objects and tones, active search. Choose by looking at the picture, never by how grey a spot reads or whether it agrees with a fit. Two or more brightness levels on one flat, near-neutral matte surface under one light may be added as `uniform_surface`; they inform the slope only. Pickers record places and materials and check them with `roll_check.py squares <folder> <picks file> --out <new folder>`, which shows every square enlarged and lists its density; `collect_picks.py` measures them for the fit, so no sampled value is copied by hand. A picker sees the frame larger than any sheet, so it also records, from the scene itself, which side of the picture is up; ask for it without saying how the frame was turned. `collect_picks.py` stops on a frame whose picker saw it lying wrong. That catches frames upside down; one lying on its side easily passes for a view straight up, so `up: top` does not replace the four ways of `--turns`. Then look at every square on the sheets of `roll_check.py picks` and show them to the user. Each frame also needs its capture multiplier `s`, which is 1 unless given: `--base-from frames.json` takes it from the frame's own base and prints the matching `--base`; without base, work it out from shutter, ISO and aperture ("Capture exposure normalization") and put it in the frame's file.

To see a positive while picking, put the provisional view in the working profiles, unsaved: `provisional_sheet.py <folder> --base-from frames.json --items view.json`, then `art-axi edit --items view.json`. Black lies at each frame's film base, and the film's overall cast is taken out once for the whole roll, so that a white wall can be told from a cream one; what is left of a cast is no evidence for or against a material. Keep that view the same while picking. Squares are sampled at `stage: "source"`, ahead of the inversion, so the view decides only where you look. The fit's settings replace its film terms, and the finish sets its exposure and Print Projection anew.

**Fit.** Give `--base` (the median of a uniform strip in the middle of the rebate): it puts base green at code 95 and lets each channel run into the base through a soft toe, as film does. The toe needs the true base in all three channels: the thinnest area of a picture stands in for it only with `--black-mode open_linear`. Without a base give `--green 1,0` instead, which selects `open_linear`; with neither, the file holds slopes and offsets but no settings to apply. "Pooled roll fit" explains what the script does and reports. Judge it by these:

- A roll sets its own slope only when enough frames carry it. When it does not, search the frames without `material` rows a second time, set `"searches": 2` and refit; only then use a same-basis preset (`--slopes`) or a prior (`--prior`) from the slope record; the prior is weighed against what the roll itself shows, so never pass the unset number as a preset. A single frame always needs one of the two.
- Read each frame's offset with its error, the residuals, the bootstrap interval, and any nonlinearity warning. That warning has several causes (H&D toe or shoulder, unverified TRC, mixed materials, flare); never answer it by refitting with `--flare`.
- What lies close to the base is only as good as the base: without a flat field, light that falls off across the frame puts parts of the picture under it. `--black-mode luminance_black`, which takes the base's light off instead, renders everything close to the base much darker than film recorded it; `reference.md` compares the two.
- A density `Matrix` only when saturated colours show dye cross-talk that slopes cannot fix: refit with `--matrix` and verify on reserved materials.

The fit is done when every frame has a picks entry, an unset slope has passed the second search, graded neutrals decode neutral at `stage: "converted"`, and what remains is explained by scene light. Mark conversions resting on a prior and `uncertain` picks only as provisional. When a roll sets its own slope, offer to add it to `film-slopes.json`.

**Apply.** The fit file holds the complete film-negative settings of each frame, resets included; `roll_items.py` passes them on whole. Master gain and black stay `0`, `namicolor_fit_base` stays `false`, and brightness is set with exposure. Then run `roll_check.py neutrals` with `--fit`: it reads the material squares as converted, beside what the fit left there. The two are one conversion computed twice, so a frame where they part does not hold this fit.

## Workflow B: calibrated

`calibrate_film.py` checks the scanner's TRC on the chart's greys, fits the density `Matrix`, the `HDCurve`s and the `ColorMatrix`, cross-validates across exposure brackets, and writes a `.filmcal.json` with a loadable `.arp` snippet. Apply the snippet to rolls of the same film and rig; exposure and a small `NamiColorShift` for scene light stay per frame. See "Physical ColorChecker calibration".

## Scene light, exposure and finish

Separate the shared conversion from each scene's exposure and light. Without instructions on coloured scene light (tungsten, sodium, dusk), apply one stated rule to the whole roll: neutralize each frame's own neutrals (the fitted offset), or give every frame the film's offset in direct sun so the light shows as recorded (`pooled_fit.py --keep-light`).

Frames of a roll share the film and the capture, not the light: never lend one frame's light to another. A frame without neutrals, or with none but black ones close to the film base, takes the sun offset as a default under either rule; report it as such, and where the picture shows warm lamps or mixed light, say that its colour may be off. When the roll has no sun frame with a `material` neutral either, its offset is unknown: search again and report it, do not fill it in.

Finish in one of two ways, the same for the roll, and set the exposure last, because the finish shapes how bright a picture looks:

- **Print Projection**: one target for all frames. Without a user choice use an RA-4 paper, `target: "kodak_portra_endura_v1"`, `view: "stock"`: of the built-in papers it holds the longest range between black and white. The other targets are more papers (`kodak_endura_premier_v1` has more contrast and the shortest range), cinema print films (`kodak_2383_v1`, `kodak_2393_v1`), the neutral `agx_neutral_v1`, which lowers chroma above mid grey, and custom stocks. `art-axi stocks` lists the built-in ones. It replaces ART's tone curve, log encoding and film simulation, and scene values above 1.0 are expected. Name the target in the report. Targets, views and controls are in "Stage 3 Print Projection".
- **Scene-linear export** for grading elsewhere: 32-bit float TIFF, `--intent scene_linear`, `OutputProfile=(none)`.

There is no tone-curve finish. ART's default profile leaves a curve matched to the camera's JPEG, here a picture of the negative, in `[ToneCurve] Curve`; set it linear (`tone_curve: {"curve1": {"type": "linear"}}`) before judging a positive with Print Projection off. The finish never corrects the inversion, and the inversion is never refitted to suit a finish.

**Exposure.** Brightness is `Exposure.Compensation`, one value for the whole roll. The camera has already exposed each scene; a value computed per frame takes a dark scene for an underexposed one and evens the roll out.

1. `roll_exposure.py` measures where the roll starts and shows the pictures you name in rows, half a stop darker and brighter beside it. Name pictures that stand for the roll's different scenes, people among them where there are any. A measurement reaches the right level only to about half a stop; the rest is a look at the pictures.
2. The user chooses the column that suits the roll as a whole. When the user is not there, choose yourself and report that you did, with the sheets and the value, so that one number changes the roll later. When an outer column is chosen, look again with `--level` at that value: any choice drifts towards the middle of what was shown.
3. Set it on the folder, then look at the whole roll on a sheet for frames that are plainly wrong at it, such as one misexposed when the film was shot. A dark scene that looks dark is not wrong, nor is a bright scene that looks bright. A whole roll on one sheet is small: look at the doubtful frames again, larger, before deciding.
4. See each candidate beside the roll's level before changing it: `roll_exposure.py <folder> --show <image>... --level <roll's level> --out <new folder>`. Change it when another column is better, by the amount seen there; look again with `--level` at that column's value first, as for the roll. List each change for the user with its difference from the roll and a one-sentence reason, then save the profiles. If many frames seem wrong, the roll's level is, or the exposure varied when the film was shot; say which.

Highlights roll off through the paper's shoulder, as they do in a print. So never lower the exposure only to hold highlights, and never set a frame by putting its brightest part at white.

## Reason from the result

Work from an observed problem: say what is wrong and where, separate geometry, scanner TRC, capture limits, shared conversion, scene light and display as causes, change the one at the root (picks, basis, TRC, sun frames; never slopes or offsets by eye), and verify on full renders across tones and on frames the change was not made from. A frame poor in references inherits the shared conversion with lower confidence.

Label every quoted number with its stage (`source`, `converted`, `projection_input`, `projected`, `display`), space, transfer and unit ("Observing each stage"). At `converted` check `negative_frac`, `above_one_frac` and `floor_hit_frac`, and with Print Projection on also `projection_input` and `projected`; in the final render check for crushed shadows and for highlights that end hard instead of rolling off, and look for the cause in the base, the fit or the finish before touching the exposure. Display endpoints say nothing about sensor clipping.

## Hand off

Embed the output profile in every display export (sRGB by default; 16-bit TIFF for a wide gamut), and declare the processing basis of a scene-linear one. Keep shared conversion presets apart from per-frame geometry and finish. Verify by reloading saved profiles and confirm that the sources are unchanged. Report what was compared, the output paths, `resolved_input_trc`, the finish (target, view, stock digest, suppressed tools), the roll's exposure, who chose it and the frames that differ, the output intent, and the remaining uncertainties.
