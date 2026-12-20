# Spatial flat-field for linear TIFF

Run [flat_field.py](scripts/flat_field.py) on the linear negative before sampling film base, fitting the roll, or inverting. Use a separate uniform bare-light or scanner reference captured in the same pixel coordinates as the negative. A verified uniform blank-base frame can serve when its film base covers the entire corrected raster evenly. If a documented matching reference is missing, record the risk and keep the source values. Picture content and sparse sprocket-hole readings cannot establish the response across the image.

## Capture and correction

- Verify linear transfer, channel basis, illumination, optics, focus, orientation, and pixel alignment from the acquisition and export records. Keep the source and references at the same crop and raster coordinates. The CLI compares dimensions and the shared camera, lens, aperture and focal-length tags, and requires explicit confirmation for the rest. Exposure time and ISO may differ between the negative and the flat, because the flat is divided by its own median: a bare light that would clip at the negative's shutter time can be shot shorter. With `--dark` they must agree for every input, since the one dark is subtracted from all of them.
- It accepts single-page grayscale or RGB TIFFs with top-left orientation that are untagged or carry an ICC profile whose tone curves are all the identity, as ART's scene-linear export does. A transfer table, an EXIF color-space declaration, or a profile with any other curve stops processing. An untagged TIFF still needs independent evidence of its transfer. The output is untagged and keeps the source's channel basis; the report records the source profile's hash.
- Use `--flat` with a grayscale or RGB reference in the same sample layout as the source, or `--flat-rgb R G B` with three matching grayscale references for an already separated RGB raster in native coordinates. For sequential RGB LED captures, correct each exposure with its own LED reference before shifts and merging in [rgb_led_capture.py](scripts/rgb_led_capture.py). The merge option `--bare` separately sets per-band exposure scale. For simultaneous RGB illumination, a matching all-on flat can correct camera-channel response for that capture setup. Compare center and corner R/G and B/G ratios and validate any demixing with separate LED measurements. A single all-on flat cannot identify the spatial responses of the three individual LEDs.
- Use `--prior-flat none` only after checking the TIFF export and any RAW processing for prior spatial correction. `applied` and `unknown` stop processing. The output TIFF carries a marker so reusing it as a source or reference also stops processing. Preserve the TIFF and JSON together when transferring the result.
- Set `--black-level pre-subtracted` if the export already removed the black offset, or `negligible` if the offset is known to be negligible. For an uncorrected offset use `--black-level subtract-dark --dark dark.tif` with a matched electrical dark in the source layout. The script subtracts it from both the source and flat. Record optical stray-light handling as `untreated`, `pre-subtracted`, or `unknown`. A dark exposure measures electrical offset. If optical stray light was already subtracted, carry that information into the later inversion so it is subtracted only once.

For each channel, the script computes `F = flat − dark`, `M = median(F in the fixed reference rectangle)`, and `corrected = (source − dark) × M / F`. Without a supplied dark, the offset in the formula is zero. Keep the same flat, dark, and rectangle for every frame in the roll. `--region X,Y,W,H` uses zero-based stored pixel coordinates. The default is the central tenth of the image width and height. A constant flat leaves spatial gain at one. The source never enters the normalization estimate.

Unsigned integer samples are divided by their file full scale. Float inputs keep their supplied scale. All inputs must use compatible linear units. Integer saturation defaults to the maximum TIFF code, which measures file endpoints. Set `--clip-level` when the actual clipping threshold is lower. Float references require a verified `--clip-level` on their scale. A clip level is also used to report affected source samples. The correction stops before writing when a reference contains saturated, nonfinite, or inadequately illuminated pixels. Error JSON includes counts and a bounding rectangle for each detected problem. The default dark-subtracted flat limits are `1e-6` in linear units and `0.05` of the channel's reference median. Files with inadequate or obstructed reference areas need a better capture or a documented identical crop of every input.

## Run and check

Run from `tools/art-mcp` with `uv`. The script declares its own dependencies.

```bash
uv run skills/film-negative/scripts/flat_field.py negative.tif \
  --flat bare.tif --uniform independent-uniform.tif \
  --out negative-flat.tif --capture-id scanner-A-roll-12-linear \
  --confirm-matched-linear --prior-flat none \
  --black-level pre-subtracted --stray-light untreated
```

Replace `--flat bare.tif` with `--flat-rgb r-flat.tif g-flat.tif b-flat.tif` for a separated RGB raster. Use `--clip-level` with float references. The command writes a new float32 TIFF and a JSON report beside it, or at `--report`. Existing destinations are protected. The TIFF preserves signed values and values above one. The JSON records file hashes, available capture metadata, reference and multiplier bounds, clip counts, and nonpositive and above-one counts before and after spatial correction. Load corrected RGB TIFFs with the untagged linear TIFF settings in [the film-negative workflow](SKILL.md) and resample the base from them. If working with grayscale float output, pack the data into RGB first for ART's float TIFF reader.

Supply `--uniform` only for a genuinely independent uniform exposure. It is evaluated with the source's flat, dark, and rectangle. The report gives the exact center and corner patch geometry, medians, and `log10(center / corner)` in density units per channel before and after correction. A positive value means the corner is dimmer. Nonpositive medians produce unavailable density values. Compare all four corners, then verify base-anchor consistency and near-base shadow detail with real negatives. Improvement measured on the flat used to build the correction cannot demonstrate transfer.

## Phase 1 evidence

The independent synthetic uniform frame reaches less than 0.0002 D absolute corner residual in each channel after correction. Synthetic near-base steps at 0.015 D and 0.045 D above base remain distinct at the center and edge, and a second synthetic negative retains its known 0.7 exposure ratio with the same normalization.

The RGB AIR 64/100/7 `rgb_chart_raw.tif` and `rgb_flat_raw.tif` are native 4024×6024 RGB TIFFs at 1/10 s and ISO 100. At corresponding Bayer sites, both TIFFs were proportional to their black-subtracted ARW values, about 4.129 TIFF codes per RAW code. The corrected chart was compared with the existing `rgb_chart_ff.tif` processing reference. After removing each channel's median scale difference, the 95th-percentile absolute density differences were 0.00706, 0.00423, and 0.00710 D in RGB. The reference uses the same pair. In the 64/100/7 flat, camera-channel ratios varied spatially, with R/G from 0.4144 to 0.4223 and B/G from 0.6676 to 0.6821 across the center and four corners. The directory supplied no verified independent repeat at that preset.

The earlier `blank_02.ARW` and `blank_03.ARW` provided an independent exercise with undocumented LED settings. Black-subtracted Bayer values were decoded in the same coordinates, grouped into native 2×2 RGB cells, and checked for RAW clipping before scaling. The 1/15 s blank was scaled by 0.25 to the 1/60 s basis and used as the flat for the other capture. Corner-minus-center density differences are in D, with RGB in each cell.

| Corner | Before | After |
|---|---|---|
| Top left | 0.02978 / 0.02965 / 0.02318 | 0.00335 / 0.00318 / 0.00330 |
| Top right | 0.03202 / 0.02454 / 0.01721 | 0.00323 / 0.00325 / 0.00322 |
| Bottom left | 0.03034 / 0.02615 / 0.02102 | −0.00162 / −0.00144 / −0.00126 |
| Bottom right | 0.02310 / 0.01682 / 0.00782 | −0.00176 / −0.00139 / −0.00146 |

Real near-base and roll transfer validation remain open. The RGB AIR negatives at 1/4 s lack a verified matching bare reference. `film_test_01` shares the 1/10 s shutter and ISO but was captured the next day, with unverified holder and pixel mapping, and its existing TIFF has half the chart raster dimensions. The documented `11152600043.ARW` blank-base capture is the only 1/160 s RAW in that directory. The `escanA` records contain estimates from sprocket holes. None of those materials was used to derive a corrective flat for real negatives.
