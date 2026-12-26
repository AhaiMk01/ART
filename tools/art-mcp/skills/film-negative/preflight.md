# Capture preflight

[preflight.py](scripts/preflight.py) collects, per frame and by stage, the evidence about a capture that the film-negative workflow needs before picking and again after fitting. It checks one image, several paths, the images directly in a roll folder, or the images open in art-axi with `--all`. An image open in art-axi is measured with a snapshot of its working profile; any other with its sidecar or ART's default, loaded into memory. Source files, sidecars and open profiles are not changed.

The script runs on art-mcp's own modules, so use that project's environment. From `tools/art-mcp`:

```sh
uv run --no-sync python skills/film-negative/scripts/preflight.py scan.tif --file-region 240,180,5000,3300 --spot 3000,2000,64
uv run --no-sync python skills/film-negative/scripts/preflight.py /photos/roll/
uv run --no-sync python skills/film-negative/scripts/preflight.py flat.ARW --uniform-spot 3000,2000,64 --uniform-spot 400,400,64
uv run --no-sync python skills/film-negative/scripts/preflight.py scan.tif --converted --region 0.1,0.15,0.8,0.7 --size 0
uv run --no-sync python skills/film-negative/scripts/preflight.py scan.tif --display --size 1024
uv run --no-sync python skills/film-negative/scripts/preflight.py --all --converted --size 0 --report-json preflight.json
```

`--art-dir`, `--socket` and `--timeout` mean what they mean for art-axi, and `ART_AXI_HOME` selects the same state folder.

Each frame reports its profile source and evidence by stage. Warnings name the affected channels where applicable and give an action. Warnings and unavailable measurements can coexist with a successful run. A read or measurement error is recorded on its frame, other frames and available stages still return, and the script exits 1. Unsupported engine measurement verbs report `unknown`. Invalid arguments exit 2.

`--report-json PATH` also saves the full batch as UTF-8 JSON, including per-frame failures. Standard output stays in TOON. Choose a new filename in an existing directory. An existing destination or a write failure exits 1 with a TOON error. On POSIX, publishing the completed report requires a filesystem with hard links.

| Evidence | Region, method and limits |
| --- | --- |
| RAW capture | ART does not expose the sensor samples and reliable black and white levels required here. Sensor saturation and low-end margin are `unknown`. SNR stays `unknown`, since spot variation can include film grain, texture, and illumination. |
| TIFF file codes | Counts and fractions at both integer endpoints use native decoded values of a supported single-page, lossless unsigned grayscale or RGB TIFF. Whole image by default. Use `--file-region X,Y,W,H` for a rectangle in stored TIFF pixels (requires orientation 1), for example to exclude sprocket holes. File endpoints describe the export encoding. Sensor clipping cannot be recovered from them. Floating-point TIFF has no fixed upper endpoint at 1.0. Native 16-bit RGB counts use `tifffile`, which is in art-mcp's dev dependency group; without it that check reports `unknown`. |
| Source | The resolved input TRC, ICC presence, configured profiles, film input gamma, and available capture settings describe how ART interprets the input. An sRGB fallback or absent transfer curve leaves the source encoding unverified. Use repeatable `--spot X,Y[,SIZE]` for local RGB means, maxima and spatial standard deviations, at most 64 squares of side 2–256 px total (default 32 px). Coordinates are the uncropped ART frame pixels shown by `inspect`, after coarse rotation and the RAW border. `--space input` (default) samples before the colour matrix. `--space working` uses ART's working space. Values in `linear_65535` are source-scale RGB, so 65535 alone gives no sensor endpoint. |
| Known uniform reference | Mark at least two distinct source squares with `--uniform-spot` on the same known uniform flat or film-base reference. The per-channel span is `log10(max square mean / min square mean)` in density units. It is reported as a measurement. Give `--density-tolerance D` to get a warning above a span you have a reason for, such as the spread of repeated captures of the same reference. The result applies to the selected squares and their transfer curve. Generic spots, natural scene gradients and perforations cannot establish illumination uniformity. |
| Converted | `--converted` measures channel distributions and nonfinite counts after conversion. With inversion active it also checks `floor_hit_frac`, the fraction of selected pixels hitting the pre-log transmission floor after flare subtraction, counted before any resizing. Above-one fractions are descriptive because open-domain highlights can exceed 1.0. `--size 0` uses full resolution for the nonfinite counts and distributions. |
| Display | `--display` reports the fraction at code 0 or 255 of the 8-bit render. These are render endpoints. `--size` caps the long edge of the rendered image (default 1024). |

`--region X,Y,W,H` sets crop-relative fractions for converted and display checks. Converted stats crop before linear box averaging, while display stats select from the resized render. Both default to the whole working crop. Measure the picture area and the perforations in separate runs: bare light in the holes would otherwise pass for picture highlights. The same regions and spots are applied to each frame in a roll. Source spots and converted stats require the corresponding ART engine verbs.
