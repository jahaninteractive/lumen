# Astro colour and sharp foreground Implementation Plan

> **For agentic workers:** one implementer per task on branch `astro-colour-foreground`; each diff is reviewed before the next task starts. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An astro stack can carry the camera's white balance and a sharp, separately stacked ground, each switched by a tick box on the Astro tab.

**Architecture:** `astro.siril_script` grows two options. White balance is per-channel arithmetic in the Siril script with numbers read by exiftool at prepare time. A foreground job writes a second script, `blend.ssf`; `execute_job` runs `stack.ssf`, builds an 8-bit mask with Pillow from two preview JPEGs, then runs `blend.ssf`. Both scripts are written and hashed at prepare time.

**Tech Stack:** Python 3.13 standard library, Pillow, Siril 1.4.x scripts, exiftool, plain JavaScript.

**Spec:** `docs/superpowers/specs/2026-12-04-astro-colour-foreground-design.md` (read it first; this plan argues from it).

## Global Constraints

- Read `AGENTS.md` and `docs/HANDOFF.md` before changing code.
- Both options off must give today's `stack.ssf` byte for byte.
- Pillow is the only runtime dependency. No test runs Siril, exiftool, a model or a network; inject runners and `popen`.
- Originals are only read, through the job's symlinks.
- No AI vendor or model-family names in tracked files or commit messages; no co-author or session trailers.
- Tests: `env -u LUMEN_OMLX_MODEL uv run python -W error -m unittest tests.test_astro -v` (warning-strict); the whole suite with `discover -s tests`; `node --check src/lumen/static/app.js`.
- Commit messages are one plain sentence saying what now happens, in the style of `git log`.
- Red-green: write each test, see it fail, then implement.

## Facts measured on real files (2026-12-04; do not re-derive)

- Siril keeps the camera's black level in converted frames; in `pm` an image is 0...1, so black is `BlackLevel / 65535` (512 gives `0.0078126`).
- Siril refuses to stack the unaligned sequence after `register` has run on it, so the ground stack comes first.
- `seqapplyreg <seq> -framing=current` keeps the reference frame's size (7028x4688 stayed 7028x4688) and is in Siril 1.4.4's help.
- With `-rgb_equal` on both stacks and no white balance their medians agree within 2 of 65535, so no level matching is needed.
- An 8-bit grey TIFF written by Pillow, loaded with `load mask` and saved as FITS, works as a 0...1 factor in `pm`, the right way up, when the previews it was built from were saved without `mirrorx`.
- `pm` accepts names with underscores (`$sky_r$`).
- exiftool tags by maker: `WB_RGGBLevels` (Sony, Canon: four numbers R G G B), `WB_RBLevels` (Nikon: red then blue, green 1), `AsShotNeutral` (Leica DNG: three numbers, multiplier is green over each); black is the first number of `BlackLevel`, else of `PerChannelBlackLevel`. A monochrome DNG and a FITS or TIFF light have none.

## Review Focus

1. A light with no readable white balance (FITS, monochrome DNG, exiftool missing): the job still prepares, with the warning and today's unbalanced colour. Task 1.
2. A sky-only set with Sharp foreground on: the result is the aligned stack, and the log says no ground was found. Task 2.
3. Cancel or a Siril failure in the first pass: the second pass never starts; a failure in either pass names `siril.log`. Task 2.
4. A manifest written before this change loads and runs as one pass. Task 1.
5. `blend.ssf` edited after prepare: `load_manifest` refuses it, as it does `stack.ssf`. Task 1.

---

### Task 1: Scripts, white balance and the manifest

**Files:**
- Modify: `src/lumen/astro.py`, `src/lumen/pipelines.py` (`SirilPipeline.job_command`)
- Test: `tests/test_astro.py`

**Interfaces produced:**

```python
# astro.py
def read_white_balance(path: Path, *, runner=subprocess.run) -> tuple[float, float, float] | None
    # (red, blue, black) : multipliers relative to green, black level in camera units; None when any is unreadable
def siril_script(siril, *, darks, flats, biases, recipe="tracked",
                 white_balance: tuple[float, float, float] | None = None, foreground: bool = False) -> str
def blend_script(siril) -> str
def prepare_siril_job(..., white_balance: bool = False, foreground: bool = False,
                      wb_reader=read_white_balance) -> AstroManifest
# AstroManifest gains, after recipe, all defaulted so old manifests load:
#   white_balance: tuple[float, float, float] | None = None
#   foreground: bool = False
#   blend_sha256: str | None = None
# pipelines.py
def job_command(self, job_dir: Path, script: str = "stack.ssf") -> list[str]
```

**Script text.** `sequence` is `pp_light` or `light` as today. With both options off nothing changes. With either on, from the point where today's script registers:

```
[foreground]            stack {sequence} rej w 3 3 -norm=addscale{eq} -out={ground}
(tracked)               register {sequence}
(untracked)             register {sequence} -2pass
(untracked)             seqapplyreg {sequence} -framing={min, or current when foreground}
                        stack r_{sequence} rej w 3 3 -norm=addscale{eq} -filter-wfwhm=3k -filter-round=3k -out={sky}
```

`{eq}` is ` -rgb_equal` when `white_balance is None`, else empty. `{sky}`/`{ground}` are `sky`/`ground`, or `sky_raw`/`ground_raw` when white balance is on, in which case each is then balanced (sky first, then ground if present):

```
load {name}_raw
split {name}_r {name}_g {name}_b
pm "(${name}_r$ - {black}) * {red} + {black}"
save {name}_r
pm "(${name}_b$ - {black}) * {blue} + {black}"
save {name}_b
rgbcomp {name}_r {name}_g {name}_b -out={name}
```

`{red}` and `{blue}` are `f"{value:.4f}"`. `{black}` is `f"{black / 65535:.7f}"` when the job has neither darks nor biases, else `0.0000000`.

Ending without foreground: `load sky`, then today's five lines from `mirrorx -bottomup` to `close`. Ending with foreground:

```
load sky
autostretch -linked
savejpg sky_preview 90
load ground
autostretch -linked
savejpg ground_preview 90
cd ..
close
```

`blend_script` (starts with the same `requires` line):

```
cd process
load mask
save maskf
load sky
split sky_r sky_g sky_b
load ground
split ground_r ground_g ground_b
pm "$sky_r$ * $maskf$ + $ground_r$ * (1 - $maskf$)"
save blend_r
(the same for g and b)
rgbcomp blend_r blend_g blend_b -out=result
load result
mirrorx -bottomup
savetif ../result
autostretch -linked
savejpg ../preview 90
cd ..
close
```

**Behaviour to pin with tests (names are yours; one assertion group each):**

- [ ] `siril_script` with defaults equals the current output for every existing combination (the existing tests already pin this; they must pass untouched).
- [ ] White balance only, no calibration, `(2.0518, 2.0029, 512)`: no `-rgb_equal`, no `-output_norm`; contains `pm "($sky_r$ - 0.0078126) * 2.0518 + 0.0078126"`; ends with the five lines; `savetif ../result` comes after `rgbcomp sky_r sky_g sky_b -out=sky`.
- [ ] White balance with darks: black is `0.0000000`.
- [ ] Foreground only: the `stack light … -rgb_equal -out=ground` line comes before `register`; no `savetif`; ends with the two previews.
- [ ] Foreground with `recipe="untracked"`: `-framing=current`, never `-framing=min`.
- [ ] Both on: `ground_raw` and `sky_raw` are each balanced; previews saved.
- [ ] `blend_script` is the text above.
- [ ] `read_white_balance` with an injected runner returning exiftool `-j` JSON: Sony `WB_RGGBLevels "2101 1024 1024 2051"`, `BlackLevel "512 512 512 512"` gives `(2.0518, 2.0029, 512.0)` to four places; Nikon `WB_RBLevels "1.8515625 1.42578125 1 1"`, `BlackLevel "1008 1008 1008 1008"`; Leica `AsShotNeutral "0.3164400494 1 0.5079365079"`, `BlackLevel 1023`; Canon `PerChannelBlackLevel`; no tags, a non-zero exit, an `OSError`, unparsable or non-positive numbers all give `None`. It finds exiftool with `find_tool("exiftool")` and returns `None` without it.
- [ ] `prepare_siril_job(white_balance=True, wb_reader=lambda path: (2.0, 1.5, 512.0))`: the manifest's `white_balance` is that tuple, the script holds the numbers, the reader was given the first selected light.
- [ ] Reader returns `None`: `white_balance` is `None`, the script is the unbalanced one for that `foreground` value, and the warnings include `No white balance could be read from <name>; colour was left unbalanced.`
- [ ] `foreground=True`: `blend.ssf` exists, read-only like `stack.ssf`, and `blend_sha256` matches it; `foreground=False`: no `blend.ssf`, `blend_sha256` is `None`.
- [ ] `load_manifest` round-trips the new fields (a JSON list becomes the tuple); a manifest JSON with the three keys removed loads with the defaults; an edited `blend.ssf` is refused with `Siril script no longer matches its manifest`; `foreground` true with no `blend_sha256` is refused as malformed.
- [ ] `job_command(job, "blend.ssf")` ends with that script's path; any name other than `stack.ssf` or `blend.ssf` raises `ValueError`.

- [ ] Commit.

### Task 2: The mask and the two-pass run

**Files:**
- Modify: `src/lumen/astro.py` (`foreground_mask`, `execute_job`, `STAGES`)
- Test: `tests/test_astro.py`

**Interfaces:**
- Consumes: `AstroManifest.foreground`, `SirilPipeline.job_command(job, "blend.ssf")`, the preview names `process/sky_preview.jpg` and `process/ground_preview.jpg`, the mask name `process/mask.tif`.
- Produces: `foreground_mask(sky: Path, ground: Path) -> Image.Image | None` (mode `L`, the previews' size, sky 255, ground 0, feathered; `None` when ground covers under `FOREGROUND_MIN_GROUND = 0.01` of the frame).

**The mask algorithm** (this is the tested throwaway, with its cell counts turned into fractions of the grid width; keep the shape, name the constants):

```python
sky_l, ground_l = (Image.open(p).convert("L") for p in (sky, ground))
W, H = sky_l.size
half = sky_l.resize((W // 2, H // 2), Image.BOX)
stars = ImageChops.subtract(half, half.filter(ImageFilter.MedianFilter(7))).point(lambda v: 255 if v > 18 else 0)
grid = (W // 8, H // 8)
cells = lambda fraction: max(1, round(grid[0] * fraction))
stars = stars.resize(grid, Image.BOX).point(lambda v: 255 if v else 0)
border = cells(0.005)                       # the aligned stack's edges are junk where frames do not overlap
for box in (top, bottom, left, right strips of that width): stars.paste(0, box)
close = 2 * cells(0.01) + 1
sky_cells = stars.filter(ImageFilter.MaxFilter(close)).filter(ImageFilter.MinFilter(close))
land = ImageChops.invert(sky_cells)
land.paste(255, (0, grid[1] - 1, grid[0], grid[1]))
ImageDraw.floodfill(land, (0, grid[1] - 1), 128)        # only ground joined to the bottom edge
land = land.point(lambda v: 255 if v == 128 else 0)
small = ground_l.resize(grid, Image.BOX)                 # thin dark detail near the ground: poles, railings
dark = ImageChops.subtract(small.filter(ImageFilter.GaussianBlur(cells(0.014))), small).point(lambda v: 255 if v > 10 else 0)
near = land.filter(ImageFilter.MaxFilter(2 * cells(0.023) + 1))
land = ImageChops.lighter(land, ImageChops.multiply(dark, near))
# ground fraction is measured here, before the margin; under FOREGROUND_MIN_GROUND return None
land = land.filter(ImageFilter.MaxFilter(2 * cells(0.008) + 1))      # margin wider than the smear
mask = ImageChops.invert(land).filter(ImageFilter.GaussianBlur(cells(0.005)))
return mask.resize((W, H), Image.BICUBIC)
```

`MaxFilter` and `MinFilter` need odd sizes. Do not use `Image.getdata` (deprecated; the suite is warning-strict): count with `histogram()`.

**`execute_job`.** Move the launch-pump-wait block into an inner function that runs one command and reports its return code and whether it timed out; one deadline covers the whole job. Without `manifest.foreground` behaviour is unchanged. With it:

1. Run `manifest.command`. Cancelled, timed out or non-zero: exactly today's handling, and the second pass does not start.
2. Both previews must exist, else `RuntimeError("Siril exited successfully but did not produce the foreground previews")`.
3. `foreground_mask`; on `None` note `No ground was found; the stack was left as it was.` and use an all-white `L` image of the preview's size; otherwise note `foreground mask: ground covers <n>% of the frame`. Save as `process/mask.tif`.
4. Note and run `job_command(job, "blend.ssf")` with the same handling.
5. Then today's verification, metadata copy, and the `finally` clean-up (which still runs once, after whichever pass was last).

Add `("Running command: seqapplyreg", 0.55)`-style markers only if they keep `STAGES` monotonic; the blend pass may simply report 0.9 at `savetif` as now.

**Behaviour to pin with tests** (build synthetic previews with Pillow, at least 1760 px wide so the grid is meaningful):

- [ ] Grey sky with a few hundred bright 3 px dots over the top 60%, plain darker ground below with a tower rising into the sky: a pixel in open sky is 255, in the ground 0, in the tower 0, and a sky pixel one tower-width away from the tower is 255.
- [ ] The same sky with a star-free patch in one upper corner (not touching the bottom): that patch is 255.
- [ ] Stars over the whole frame: `None`.
- [ ] A thin dark pole (4 px wide) standing on the ground into the sky, present only in the ground preview: a pixel on the pole is under 128.
- [ ] `execute_job` on a foreground manifest with a fake `popen` whose first process writes the two previews and whose second writes a 16-bit `result.tif`: two commands ran in order (`stack.ssf` then `blend.ssf`), `process/mask.tif` existed when the second started, the result is returned, `process/` is gone afterwards.
- [ ] Sky-only previews: the second pass still runs, the log holds the no-ground line, and the mask the second pass saw is all 255.
- [ ] First pass exits 1: one command ran; the error is today's `Siril failed with exit code 1; see siril.log`.
- [ ] Cancel during the first pass: one command ran; `None` returned.
- [ ] A non-foreground manifest: one command, as the existing tests already pin.

- [ ] Commit.

### Task 3: Options from the page to the job, and the paperwork

**Files:**
- Modify: `src/lumen/library.py` (`prepare_astro_job`, the astro counts in `job_status`), `src/lumen/web.py` (`_prepare_astro`), `src/lumen/cli.py`, `src/lumen/static/index.html`, `src/lumen/static/app.js`, `src/lumen/__init__.py`, `pyproject.toml`, `CHANGELOG.md`, `docs/GUIDE.md`, `AGENTS.md`, `docs/HANDOFF.md`, `docs/BACKLOG.md`
- Test: `tests/test_library*.py`, `tests/test_web*.py`, `tests/test_cli.py` (wherever the recipe option is tested today; follow it)

**Interfaces consumed:** `prepare_siril_job(..., white_balance: bool, foreground: bool)`; `AstroManifest.white_balance` (tuple or `None`) and `.foreground`.

- [ ] `Library.prepare_astro_job(..., white_balance: bool = False, foreground: bool = False)` passes both through. The astro counts gain `white_balance` (true when the manifest holds numbers) and `foreground`.
- [ ] `POST /api/astro/jobs`: `white_balance` (default `True`) and `foreground` (default `False`) are allowed keys; anything but a real boolean is refused with `white_balance must be true or false` / `foreground must be true or false`. Test: both forwarded; defaults; a string `"true"` refused; an unknown key still refused.
- [ ] `lumen astro prepare`: `--no-white-balance` and `--foreground`; the default prepares with white balance on. Update the `--recipe` help: untracked crops to the common area unless `--foreground`.
- [ ] Astro tab, directly after `#astro-recipe`: `<fieldset id="astro-options"><legend>Options</legend>` with two native tick boxes, `#astro-white-balance` "Camera white balance" and `#astro-foreground` "Sharp foreground (stacks the ground separately; for tripod shots)". Remembered in `localStorage` as `lumen-astro-white-balance` and `lumen-astro-foreground` (`'1'`/`'0'`, same try/catch as `lumen-astro-place`); first visit: white balance ticked, foreground not. Sent with Prepare stack. Disabled while a job is active, on the same line that disables the recipe radios. `#astro-summary` appends ` · Camera white balance` and ` · Sharp foreground` when the job's counts say so.
- [ ] Version 0.11.0 in `src/lumen/__init__.py` and `pyproject.toml`; a `CHANGELOG.md` entry.
- [ ] `docs/GUIDE.md` Astro section: what each option does; the limit (a band of sky hugging the ground has faint or missing stars); a foreground stack keeps the full frame, so the untracked recipe's edge strip is not cropped; a file with no readable white balance stacks unbalanced with a warning; darks, flats and biases in one short paragraph each (lens cap on at the lights' exposure and ISO; an evenly lit target at the lights' aperture and focus; lens cap on at the fastest shutter speed).
- [ ] `AGENTS.md` tool state: one paragraph, in the file's own style, covering the options, `read_white_balance`'s tags, the two scripts, the mask and its constants, the no-ground rule, and what was verified on real files (job 300's six frames, 2026-12-04) and what was not (other makers' black level scale in Siril, saturated star colour, a tracked-mount set). Add the spec and this plan under Plans.
- [ ] `docs/BACKLOG.md`: hand correction of the foreground boundary; clipping saturated stars to the green ceiling after balancing.
- [ ] `docs/HANDOFF.md`: state and the open by-hand checks.
- [ ] Whole suite and `node --check` pass. Commit.

### By hand, after Task 3 (the reviewer, not an implementer)

Restart `lumen serve`, then on the lighthouse set from the Astro tab: each option alone and both, tracked and untracked; compare with the 2026-12-04 test images.
