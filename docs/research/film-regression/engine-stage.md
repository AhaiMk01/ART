# A1 engine-stage evidence for camera-01

This supplement measures one real frame from the [frozen source-pick baseline](baseline.md) at the ART converted stage using its frozen full-fit NamiColor recipe.

## Profile and region

The archived frame was matched by its exact frame key in the baseline picks and its full-fit JSON. The original RAW and its image-specific sidecar were available. I copied both to scratch, applied the full-fit `edit_profile.adjustments` with `art-axi edit`, saved the scratch sidecar, and reopened it through preflight. All 19 fitted adjustment fields matched the saved ARP exactly. The working space was Rec2020, the resolved input transfer was `raw_linear`, and the film profile used the working basis, identity mask, and `open_linear` black mode. All eight archived material squares were resampled under the fitted sidecar in the working source space. Every channel mean was within 0.87% of its archived mean. The exact historical sampling build remains unknown.

The measurements cover the whole **5390 × 3598 working crop** at full resolution (`--size 0`). The reported stage was `converted` with `film=namicolor`, `floor_status=measured`, and `nonfinite_status=measured`. The libART build digest was `feaa6a2f6456992c1bc918eccee48dcc632403b3766e96041d5c9c23ae6a5b4e`.

| Converted-stage measurement | R | G | B |
| --- | ---: | ---: | ---: |
| Transmission floor hit fraction | 0 | 0 | 0 |
| Non-finite sample count | 0 | 0 | 0 |
| Negative value fraction | 0 | 0 | 0 |
| Fraction above linear reference white | 6.19 × 10⁻⁷ | 2.06 × 10⁻⁶ | 3.45 × 10⁻⁶ |
| First percentile, ART linear 0–65535 scale | 1334.398 | 1312.502 | 1167.845 |

The first percentile describes the crop’s dark end. The crop has no separately measured unexposed rebate or black target, so it does not establish physical black level or dark-detail accuracy. Above-reference values are open-domain scene values. The full-frame measurement does not supply chart, render, or independent holdout scores.

Two independent preflight commands produced byte-identical JSON. Each JSON replayed into A1 as 15 converted-stage records. All 15 measurements matched exactly across the replays, and the full- and split-fit JSON matched the frozen roll outputs byte for byte. A separate scratch copy with inversion disabled yielded 15 unknown values. This control was kept apart from the fitted replay and contributes no measurements to it.

## Map additional preflight captures

Use `preflight.py --report-json` (the film-negative skill script) to save the structured result for the mapper while standard output remains TOON. Use a copied input with its verified effective sidecar, or capture the exact working profile that preflight loads. Set `ART_AXI_HOME` to a fresh scratch location so an unrelated working profile cannot override the intended input. Run from the repository root and set `$preflightJson` to a new path in the existing scratch folder.

```powershell
$python = 'tools/art-mcp/.venv/Scripts/python.exe'
$preflight = 'tools/art-mcp/skills/film-negative/scripts/preflight.py'
$env:ART_AXI_HOME = Join-Path $scratch 'axi-state'
& $python $preflight $image --art-dir $artDir --converted --size 0 --report-json $preflightJson
if ($LASTEXITCODE -ne 0) { throw 'Preflight reported an error. Check its output before mapping.' }
& $python docs/research/film-regression/preflight_to_stage.py $preflightJson $stageJson --frame $frameId --image $image --profile $profile --engine $libArt --fit $fitJson
```

Use the A1 picks frame key for `--frame` and the exact preflight image path for `--image`. The mapper checks that an effective ARP snapshot matches the image sidecar when preflight reports `profile_from=sidecar`. For a working profile, supply the actual snapshot used by the command. The optional `--fit` binds a fitter record with an emitted profile for that frame. Verify the typed edits against the effective ARP when attaching fitted provenance, since the mapper has only the supplied file artifacts and the preflight report.

The mapping produces `post_inversion` records for RGB floor hits, non-finite counts, negative fractions, above-reference fractions, and converted first percentiles. Each record retains the region and sampling geometry, the resolved source transfer, profile origin and hash, image and engine hashes, and the source stage. Missing converted evidence, unconfirmed inversion, and disabled inversion become `null` with a reason. A missing metric on an otherwise valid inversion remains unknown for that channel. A count of zero from the engine remains a measured zero. Use the mapped file as `stage_measurements` in the [A1 configuration](README.md). Save an additive config and replay output for each recipe. Profiles of unrelated origin belong in separate comparisons.

## Local evidence and checks

The scratch evidence is under `E:/mcp_tmp/art-phase1-A1/engine-stage`. The converted captures are `converted-1.json`, `converted-2.json`, and `converted-cli.toon`. The matching-profile checks and A1 capture are tracked by `verify-extension.py`, `a1-stage-config-1.json`, `a1-stage-config-2.json`, the two `replay-*/report.json` files, and `compare/comparison.json`. The separate disabled records are in `disabled-stage.json`.

From `tools/art-mcp`, run `.\.venv\Scripts\python.exe -m pytest tests/test_roll_regression_preflight.py tests/test_roll_regression.py tests/test_preflight.py`. The run passed 34 tests, with two optional TIFF tests skipped because `tifffile` is absent from this environment. Ruff passed for the mapper and its test file.
