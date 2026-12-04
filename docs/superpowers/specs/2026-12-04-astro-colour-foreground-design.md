# Astro stacks: camera white balance and a sharp foreground

Date: 2026-12-04. Status: awaiting the photographer's approval.

## Why

Two faults in the stacks of 2026-12-03 (jobs 298-309, a lighthouse under stars, tripod, 28 mm, 20 s):

1. **Green tinge.** The stack applies no white balance. Job 300's preview has a neutral background (median 64/65/66) but green highlights (brightest 1%: 94/104/96). The sensor is most sensitive to green and `-rgb_equal` only evens out the three backgrounds.
2. **Blurred ground.** Frames are aligned on the stars, which moved during the set, so the lighthouse and grass smear.

The photographer wants both fixed inside Lumen, each as an option on the Astro tab that can be turned on or off.

## Goals

- A stack whose TIFF and JPEG carry the white balance set on the camera.
- A stack whose ground is as sharp as its stars, with no work from the photographer.
- Two options on the Astro tab, remembered between visits.

## Non-goals

- No hand-drawn or editable mask. If the automatic boundary proves poor on other scenes, that is a later change (`docs/BACKLOG.md`).
- No star-catalogue colour calibration (it needs a network service).
- No change to darks, flats, biases, the debrief rules or the review model.
- No new runtime dependency: Siril does the pixel arithmetic at full depth, Pillow only builds an 8-bit mask.

## Anti-goals

- A job with both options off must produce the same script as today.
- The originals are still only read through the job's symlinks.
- A set with no ground in it must not be damaged by the foreground option.

## What the test showed (throwaway, in the session scratchpad, on job 300's six frames)

- Unaligned stack then aligned stack, same normalisation: levels match (medians 539/566/539 against 539/568/540), so no level matching is needed between them.
- The converted frames still hold the camera's black level (512 on this body; sky signal only about 27/54/27 above it). White balance therefore has to be `(x - black) * multiplier + black`; multiplying the raw value would tint the background magenta.
- With the camera's as-shot multipliers (exiftool `WB_RGGBLevels` 2101 1024 1024 2051) the stack's medians became 567/566/567.
- Siril refuses to stack the unaligned sequence once `register` has written registration data to it ("registration data … more than simple shifts"). The ground stack must come before `register`.
- A mask built from where the stars are, blended in Siril with `pm`, gave a sharp lighthouse, railing and poles with the aligned sky above. A TIFF mask written by Pillow loads in Siril the right way up with no mirror step.
- Both stacks plus the blend took about 20 s for six 33 MP frames, against about 8 s for the aligned stack alone.

## Approaches considered

**Boundary between sky and ground**

1. *Automatic, from the stars* (chosen by the photographer, subject to the test, which passed). No work per stack. The edge is coarse, which the design absorbs by putting the join in the sky, not on the ground's edge (see Limit).
2. *The photographer traces the horizon.* Exact, but a minute per stack and a new drawing tool. Kept as the fallback if (1) fails on other scenes.

**Colour**

1. *The camera's as-shot white balance* (chosen; my call, the photographer set 4000 K deliberately). Deterministic, offline, matches the camera's own JPEG.
2. *Fixed daylight balance.* The astrophotography convention, but ignores the photographer's setting.
3. *Unlinked stretch or green removal on the preview only.* Leaves the TIFF tinted.

**Running a job in two Siril passes**

The mask is made by Lumen between the stacking and the blend, so a foreground job runs Siril twice. Both scripts are written and hashed when the job is prepared (the blend script names files, it does not depend on the mask's contents), so the manifest still pins everything Siril is told to do. The alternative, Siril's own embedded scripting for the mask, would add a second Python environment to depend on.

## Design

### Options

- `POST /api/astro/jobs` accepts two more keys, both strict booleans: `white_balance` (default `true`) and `foreground` (default `false`). `lumen astro prepare` gets `--no-white-balance` and `--foreground`.
- Astro tab, beside Recipe: two tick boxes, "Camera white balance" and "Sharp foreground (stack the ground separately)". Remembered in `localStorage` like `lumen-astro-place`; first visit: white balance ticked, foreground not. Disabled while a job is active, as the recipe is. The job summary line names the ones that were on.
- The manifest records both (`MANIFEST_SCHEMA` stays 1; a manifest without the fields means both off, as `recipe` was added).

### White balance (when on)

- At prepare, exiftool reads the as-shot multipliers and black level from the first selected light. Tags differ by maker (`WB_RGGBLevels`, `WB_RBLevels`, `AsShotNeutral`, `BlackLevel`); the builder settles the list against the raws in `Examples/` and the measured cameras in `docs/GUIDE.md`.
- When they cannot be read (FITS or TIFF lights, an unknown maker), the job is prepared as today with `-rgb_equal` and a warning: "No white balance could be read from <name>; colour was left unbalanced."
- Otherwise the stack drops `-rgb_equal`, and after stacking each of red and blue becomes `(x - black) * multiplier + black` by `split`, `pm`, `rgbcomp`. `black` is the camera's black level when the job has neither darks nor biases, and 0 when it has either (calibration has already removed it).
- The multipliers and black level are written into the script as numbers, so the script hash covers them.
- The preview stays `autostretch -linked`.

### Sharp foreground (when on)

1. Script one (`stack.ssf`): before `register`, `stack <sequence> rej w 3 3 -norm=addscale -out=ground` (no star filters). Then the aligned stack as today into `sky`. White balance, if on, is applied to both. It ends by saving a stretched 8-bit JPEG of each into `process/`.
2. Lumen builds `process/mask.tif` with Pillow (`astro.foreground_mask(sky_jpeg, ground_jpeg) -> Image | None`):
   - stars are small points well above a median-filtered copy of the aligned preview;
   - the outer strip of the frame is ignored (the aligned stack's edges are junk where frames do not overlap);
   - sky is the closing of the star map; ground is whatever is not sky **and is joined to the bottom edge** (this removes false holes in a sparse corner of sky);
   - thin dark detail in the unaligned preview near that ground (poles, railings) is added;
   - the ground is grown by a margin wider than the smear, and the edge feathered.
   Sizes are fractions of the frame, taken from the test (closing about 1% of the width, margin about 0.8%, feather about 0.5%).
3. If the ground is under 1% of the frame, there is nothing to blend: the aligned stack is the result and the log says "No ground was found; the stack was left as it was."
4. Script two (`blend.ssf`): `sky * mask + ground * (1 - mask)` per channel with `pm`, then today's ending (`mirrorx -bottomup`, `savetif ../result`, `autostretch -linked`, `savejpg ../preview 90`).

`execute_job` runs script one, the mask, then script two under the same log, progress, cancel and timeout. Without the option there is one script and one run, as today.

The untracked recipe's `seqapplyreg -framing=min` crops the aligned stack to the common area, which would no longer match the ground stack pixel for pixel. With the foreground option on, the aligned stack must keep the reference frame's geometry; the builder confirms the flag against Siril 1.4.4's built-in help (as the recipe's flags were).

### Limit the photographer will see

A band of sky hugging the ground (about 110 px on these frames) comes from the unaligned stack, so stars in that band are faint trails or missing. That is the price of an automatic edge: the join sits in plain sky, where the two stacks agree, and not on the lighthouse's outline, where a small error would show as a ghost.

### Stack flags (my call, after the design review)

The test ran both stacks without `-output_norm` and without `-rgb_equal`, and its findings hold only for that.

- Both options off: `STACK_OPTIONS` exactly as today.
- Either option on: no `-output_norm` on any stack. The black-level arithmetic and the level match between the two stacks both need unrescaled data. The TIFF's levels barely move: job 300's background sits near 1.2% of range with the flag and 0.9% without.
- White balance off, foreground on: both stacks keep `-rgb_equal`. This pairing was not run in the test; the builder checks on the lighthouse set that the join does not show and, if it does, matches the ground to the sky with `linear_match` before the blend.

### Frame edges with the untracked recipe (my call)

Keeping the reference frame's geometry means a foreground job on the untracked recipe has the same uneven strip at the edges that the tracked recipe has today (jobs 298-309 were all tracked and have it), where today's untracked stack would have cropped it away. Accepted for this version: the photographer crops it, as now. The guide says so.

## Left to the builder

- The exact exiftool tags per maker, and whether Siril keeps every maker's black level in the same scale as this Sony's (512 of 65535 worked here; verify on a Nikon, Leica and Canon raw).
- Whether saturated stars turn magenta after balancing, and if so clipping all three channels to the green ceiling. Not looked at in the test.
- The framing flag above.
- Mask constants, within the shape described.
- Progress stages for the second pass.

## Tests

No test runs Siril or exiftool. Script text for every combination of the two options with and without calibration frames, including "both off equals today's script" byte for byte; the mask on synthetic images (stars above a plain ground with a tower, a sky-only frame, a sparse corner); manifest round trip and an old manifest; the route's strict keys; the CLI flags. By hand: a real job from the Astro tab on the lighthouse set with each option alone and both.

## Housekeeping

Version 0.11.0, `CHANGELOG.md`, `docs/GUIDE.md` (Astro section), the tool-state note in `AGENTS.md`, `docs/HANDOFF.md`.
