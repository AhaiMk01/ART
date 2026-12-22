# Real-roll regression replay

The harness starts at archived source-stage square measurements. It runs the existing pooled fitter on a full roll and, when configured, on a separate training split. It records density span, fit residuals, existing bootstrap and offset uncertainty, slope checks, and failures. It can carry measured results from other stages alongside the fit. Stage 1 uses this evidence to freeze a baseline for later diagnostic, flat-field, and rendering work. See [the roadmap](../cineon26-pipeline-gaps.md). Reports of real rolls stay with the rolls, outside the repository.

[Map a preflight capture](#map-a-preflight-capture) shows how to turn preflight JSON into external records.

## Run and compare

From the repository root in PowerShell, use the `art-mcp` environment and fresh output directories. The example uses synthetic data and exercises both kinds of holdout and the external measurement format.

```powershell
$python = 'tools/art-mcp/.venv/Scripts/python.exe'
$harness = 'tools/art-mcp/skills/film-negative/scripts/roll_regression.py'
& $python $harness run docs/research/film-regression/example-config.json "$env:TEMP/film-replay-a"
& $python $harness run docs/research/film-regression/example-config.json "$env:TEMP/film-replay-b"
& $python $harness compare "$env:TEMP/film-replay-a/report.json" "$env:TEMP/film-replay-b/report.json" "$env:TEMP/film-replay-diff"
```

The default is two repeats. A run writes `report.json`, a config snapshot, and one folder per roll with the source snapshot, optional split files, and the fitter’s original JSON and log for each invocation. These run directories contain private samples, frame IDs, and paths. The harness reads inputs and writes its artifacts within the newly created output directory. Exit 1 means at least one roll had an input error, a fit failure, an unset slope, or an incomplete configured holdout. It still writes the report and attempts the other rolls. Exit 2 indicates a command or overall configuration error, including an existing output directory. A comparison writes `comparison.json` and exits 0 when it can produce that report. Use its recorded outcomes and metric states to judge the candidate.

## Freeze a roll

Give each roll a stable ID and a path to its `picks.json`. Paths are relative to the configuration file unless absolute. Enter the sampling stage, capture chain, archived engine build when known, and any normalization or coordinate decisions under `provenance`. Use `artifacts` to map descriptive labels to input files such as sampling profiles, calibration matrices, measurement recipes, or originals. The report records SHA-256 fingerprints of those files, the picks, the fitter with the modules it computes through (`namicolor.py`, `namicolor_fold.py`), and the harness. It also records Python and NumPy versions. `fit_options` uses the fitter’s option names without the leading hyphens, and its values use the usual CLI syntax. See the [example configuration](example-config.json).

Choose the holdout list before comparing recipes. A `{"frame": "F", "object_id": "O"}` entry excludes every square for that object in that frame, including samples carrying another basis label. It scores the grouped material measurements at the fitted frame offset when one is available. A `{"frame": "F"}` entry excludes all square evidence from that frame and retains its capture multiplier and light label so a training light-group mean can supply the offset. The split makes a single training fit per repeat. Use consistent object IDs and a common coordinate space across squares. When center coordinates and sizes are present, the harness rejects intersecting held-out and retained boxes in the same frame. Check the original archive when geometry is absent and keep held-out materials, source regions, and calibration inputs disjoint. A preset or prior requires a declared independent `provenance.slope_reference` when holdouts are enabled. The file itself cannot establish independence.

The score is the held-out material object’s R and B density minus the prediction from its measured G density, final fitted slopes, and split-fit offset, in millidensity (mD). This measures the density fit, upstream of the engine’s color matrix, black decode, toe, and rendering. Scene light retained by `--keep-light` changes the target for affected frames, so their neutral scores are marked unavailable. No offset, unset slopes, and invalid transmission are also reported explicitly. Full-fit residuals, full-fit bootstrap intervals, and base-anchor predictions remain fit diagnostics. Independent color targets, whole-roll prior-transfer validation, and rendered comparisons require their own measurements.

## Compare measurements

The comparator shows signed deltas and observed ranges in each roll. It requires identical archived picks for fit and holdout comparisons. For split-fit metrics, it also checks the holdout selector list. For holdout residuals, it checks scoring coverage at the roll and frame levels. A changed cohort suppresses that aggregate delta and preserves the underlying failures and per-frame results for review.

The baseline repeat range, maximum minus minimum, is the comparison tolerance for repeated scalar measurements. An identical repeat gives a zero observed range for that metric under the recorded conditions. That range covers fitter replay only. It gives no estimate of annotation drift, acquisition noise, or measurement variability on a fresh capture. Residual improvement or regression is directional for the same held-out cohort. The comparator reports fit diagnostics, such as slope and offset changes, without assigning a quality direction. With one observation on a side, the report retains its value and repeat count.

Use `stage_measurements` to reference optional JSON records from capture, pre-inversion, post-inversion, rendering, or workflow measurements. A record specifies `stage`, `metric`, `region`, `channel`, `unit`, `method`, and `value`. Add a `frame` for per-frame measurements and a `direction` of `lower`, `higher`, or `observe` when relevant. A `null` value needs a `reason`. Use the same scope and method for comparisons. The harness replays the supplied records once per roll, so it cannot estimate external measurement repeat tolerance. An external directional change is reported without a repeat-based verdict. External records can carry independent black-level measurements, floor hits, non-finite fractions, ΔE2000, or manually recorded timing and corrections when those measurements exist. Keep source artifact hashes and note the test recipe. See the [example stage file](example-stage.json).

## Map a preflight capture

Use `preflight.py --report-json` (the film-negative skill script) to save the structured result for the mapper while standard output remains TOON. Use a copied input with its verified effective sidecar, or capture the exact working profile that preflight loads. Set `ART_AXI_HOME` to a fresh scratch location so an unrelated working profile cannot override the intended input. Run from the repository root and set `$preflightJson` to a new path in a scratch folder.

```powershell
$python = 'tools/art-mcp/.venv/Scripts/python.exe'
$preflight = 'tools/art-mcp/skills/film-negative/scripts/preflight.py'
$env:ART_AXI_HOME = Join-Path $scratch 'axi-state'
& $python $preflight $image --art-dir $artDir --converted --size 0 --report-json $preflightJson
if ($LASTEXITCODE -ne 0) { throw 'Preflight reported an error. Check its output before mapping.' }
& $python docs/research/film-regression/preflight_to_stage.py $preflightJson $stageJson --frame $frameId --image $image --profile $profile --engine $libArt --fit $fitJson
```

Use the picks frame key for `--frame` and the exact preflight image path for `--image`. The mapper checks that an effective ARP snapshot matches the image sidecar when preflight reports `profile_from=sidecar`. For a working profile, supply the actual snapshot used by the command. The optional `--fit` binds a fitter record with an emitted profile for that frame. Verify the typed edits against the effective ARP when attaching fitted provenance, since the mapper has only the supplied file artifacts and the preflight report.

The mapping produces `post_inversion` records for RGB floor hits, non-finite counts, negative fractions, above-reference fractions, and converted first percentiles. Each record retains the region and sampling geometry, the resolved source transfer, profile origin and hash, image and engine hashes, and the source stage. Missing converted evidence, unconfirmed inversion, and disabled inversion become `null` with a reason. A missing metric on an otherwise valid inversion remains unknown for that channel. A count of zero from the engine remains a measured zero. Use the mapped file as `stage_measurements` in the [A1 configuration](README.md). Save an additive config and replay output for each recipe. Profiles of unrelated origin belong in separate comparisons.

## Replay one recorded step

The harness above starts at the picks and tests the fit. Any other step of a roll is tested the same way, on its own, when the roll has a `roll.json` ([`roll_project.py`](../../../tools/art-mcp/skills/film-negative/scripts/roll_project.py)): what the step was recorded to read is the frozen input, and what it was recorded to write is the accepted result. [`step_replay.py`](../../../tools/art-mcp/skills/film-negative/scripts/step_replay.py) builds the first and measures against the second. It knows nothing about what a step does.

```powershell
$python = 'tools/art-mcp/.venv/Scripts/python.exe'
$scripts = 'tools/art-mcp/skills/film-negative/scripts'
& $python $scripts/step_replay.py sandbox E:/roll/roll.json fit E:/work/fit-test
& $python $scripts/pooled_fit.py E:/work/fit-test/picks.json --json E:/work/fit-test/fit.json   # with the step's own options
& $python $scripts/step_replay.py compare E:/roll/roll.json fit E:/work/fit-test
```

`sandbox` makes a new folder that holds what the step read, at the same relative paths, and nothing the step wrote. It refuses when an input no longer matches its fingerprint. A plain file is copied; `--link` hard-links the files no recorded step wrote, such as raws, which is only safe where nothing writes into them. A sidecar is built, through ART, from the settings the step named over ART's default profile, so what later steps set in the same file is absent; a file such a setting names, such as the flat field, comes along and the setting names the copy. The frames with a sidecar are left open in an art-axi state folder of the sandbox, printed as `axi_home`: run the step with `ART_AXI_HOME` set to it.

`compare` reads each recorded output in the sandbox with the roll index's own rules: bytes for a file, decoded pixels for an image, the named settings for a sidecar. A path into the sandbox counts as the path to the same place in the roll. For an output that differs it reports how much, against the accepted file: numbers in JSON by leaf, numbers in text by line, pixels by largest and mean difference and the fraction that differ, settings by value. It prints the largest difference per output and writes all of them to `.replay/comparison.json`. It sets no tolerance: exit 1 means something differs or is missing, and whether a difference is acceptable is the test's question.

A step is only as isolated as its record. An input the step read without naming it is missing from the sandbox, and an option given on the command line is known only from the step's note. On the 38-frame acceptance roll, `fit` replayed from `picks.json` alone to an identical `fit.json` once the `--basis` label, absent from the note, was given; `candidates` gave the same text and the same sheet pixels; and `export`, from sidecars holding only the ten settings it named, gave 38 exports with the same pixels. Changing one frame's exposure in the export sandbox showed as that one output, with its pixel differences.

Within the fit itself there are two halves, and each can be called without the other: `pooled_fit.fit_roll` takes loaded evidence to slopes and offsets, and `namicolor_fold.fold` takes slopes and offsets to ART's settings. ART's equations stand once, in `namicolor.py`, which `calibrate_film.py` fits through as well.

## Verification

From `tools/art-mcp`, run `.\.venv\Scripts\python.exe -m pytest tests/test_roll_regression.py tests/test_pooled_fit.py tests/test_namicolor_fold.py tests/test_step_replay.py`. The harness tests cover repeatable replay, independent object and frame splits, data and configuration failures, an unset slope, a missing light-group offset, a changed scoring cohort, a changed external measurement protocol, and comparison against observed repeat ranges.
