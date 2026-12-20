# Stage 1 baseline evidence

Captured December 19, 2026 using the archived source-stage picks for four real color-negative rolls. The pooled fitter was the repository version at `59220466a372a5328cc1346faecf469c7e295e93`. Its SHA-256 was `e1b043fd9214a6dc71753c85969e1c885794bcf3ee42a4f83da8ccfe140e5bc0`. The replay used Python 3.13.12 and NumPy 2.5.4. Each of the eight baseline fitter outputs, four full and four split, was byte-identical across two repeats. The candidate repeated identically as well. This measures replay of frozen picks on one toolchain.

## Roll replay

| Roll alias and evidence | Frames / squares | Full material objects | Checked green density (D) | Full slope gate | Baseline held-out scores |
| --- | ---: | ---: | --- | --- | --- |
| camera-01 · film011 manual gold picks | 5 / 45 | 23 | 0.653–1.463 | Set | 1/1 object |
| camera-02 · film074 dusk and hangar picks | 9 / 89 | 29 | 0.796–1.588 | B slope sensitive to omitting one frame | 7/7 objects across an object and frame split |
| camera-03 · Hawaii daylight picks | 6 / 20 | 11 | unavailable | Zero frames meet the in-frame 0.30 D span criterion | 0/2 objects |
| camera-04 · escanA white LED with a sampled rebate | 6 / 32 | 11 | 0.966–1.701 | Two frames meet the in-frame span criterion | 0/2 objects |

Each square count includes all archived bases. The fit groups repeated material squares into object observations. Camera-01 also contains a frame with no neutral squares. Camera-03 has no checked green range despite a total observed green range of 1.204–1.704 D. The slope check depends on within-frame evidence. Camera-04 has an archived rebate anchor, but the slope gate prevented generating its full or split profiles and model-predicted anchor check.

| Roll | Full R / B slope diagnostic | Full frame-bootstrap 90% R / B intervals | Full in-sample RMS R / B (mD) | Independent split RMS R / B (mD) |
| --- | --- | --- | --- | --- |
| camera-01 | 0.796 / 0.984 | 0.789–0.799 / 0.970–0.995 | 7.17 / 17.03 | 16.85 / 61.03 |
| camera-02 | 0.712 / 1.002, unset | 0.707–0.718 / 0.986–1.068 | unavailable | 8.24 / 21.79 |
| camera-03 | 0.841 / 1.005, unset | 0.825–1.525 / 0.319–1.143 | unavailable | unavailable |
| camera-04 | 0.754 / 1.087, unset | 0.747–0.769 / 1.038–1.227 | unavailable | unavailable |

Camera-02’s recorded archive replay split excluded five objects from sampled frames and all evidence from one frame. That whole frame supplied two scored material objects and received its offset from the retained light group. The slope was set on the smaller training split. The full fit and the split therefore have separate statuses. Camera-01’s first exploratory four-object split hit the B slope stability gate. The reported repeat uses the first preordered selector from that wider split and is based on a single held-out object. Both split choices followed archive object labels and geometry where available. Archive picks were selected for previous experiments and did not come from a calibrated target or a prospective blinded exercise.

### Recipe comparison

The candidate turned on the existing `--keep-light dusk` option for camera-02. The candidate scored four matched dusk objects and marked three hangar objects as intentionally preserving scene light. The four paired R/B residuals were identical. The report suppresses the roll-wide residual delta because the scored population changed. Twenty split-fit diagnostic scalars changed and eight per-frame scores became unavailable. The other roll recipes were identical across captures and had zero deltas for all available comparable metrics. Camera-04 also carried one explicitly missing measurement.

Camera-04’s external rebate measurement found a maximum sampled green density span of **0.01509 D** across the available per-frame rebate strips. The measurement uses the log ratio of the highest and lowest patch means in a strip, then takes the largest result over the archived strips. It is a pre-inversion spatial observation. Post-inversion black level remains unmeasured. The reports also have no independent engine-rendered dark-detail, floor-hit, non-finite, or color-target results for these archives. The fitter’s run time measures replay rather than manual roll workload.

## RGB AIR capture-only baseline

The separate AIR session contains a bare light panel, a transmitted calibration chart, and nine real negative test/exposure RAW files. The calibration reference and profiles were inventoried and hashed. Two LibRaw 0.22.3 conversions of a local copy of the bare-panel RAW produced byte-identical 3012 × 2012 linear camera-RGB images. In the center 10% per axis, R/G was **0.99685** and B/G was **1.02230**. The full converted image had **0%** of values at or above 99% of the output scale in each channel. The endpoint result refers to this converted RGB image. The replay used as-shot WB, half-size RGB conversion, disabled auto-bright scaling, and camera color space.

The AIR archive’s chart profile test is calibration evidence. The separate capture baseline has no validated negative neutral boxes, independent chart validation set, or matched single-exposure and three-shot roll measurements. No AIR data contributes to the pooled roll fit or its holdout scores.

## Replay provenance

The local experiment folder is `E:/mcp_tmp/art-phase1-A1`. It contains the archive preparation script and the resolved recipe inputs. The real configuration points to `film011/gold2/gold.json`, `film074/eval_opus5.json`, `hawaii/spots2.py`, and `escanA/gold.py` under the local pooled-fit experiment archive. The earlier fitbench was used to inspect object grouping and score design. The replay uses the current pooled fitter and historical square averages. The original sampling build and calibrated relative-exposure inputs are unavailable in these archived picks. This replay records the corresponding sampling notes and available profile fingerprints, and uses the fitter’s capture multiplier default of 1.

With the local inputs available, reproduce the capture with `roll_regression.py run` on `baseline-v2.json` and `candidate-v2.json`, both with the default two repeats, then pass the resulting reports to `compare`. The two runs exit 1 to flag the expected incomplete roll results. The final local reports are `verified-baseline/report.json`, `verified-candidate/report.json`, and `verified-comparison/comparison.json`. The separate AIR record is `rgb-air-capture/capture.json`. The [checked-in example](example-config.json) exercises the same commands with synthetic picks and stage records.
