# Astro workflow design

Date: 2026-12-06. Status: awaiting the photographer's approval. Target version 0.14.0.

## Why

The photographer stacked real sequences and found that astro is being pushed through the daytime culling flow:

- Deciding which bursts are one sequence means opening EXIF for timestamps in Review, merging there, then going to the Astro tab.
- The Astro tab has grown one option at a time and reads as a long, messy column.
- The finished stack lands in a burst of its own. The photographer has to find it (the page scrolls back to the earlier frame), flag it, filter to flagged frames and export by filter, because "All keepers" would also take a raw light from the same sequence.
- A 200 MB TIFF is left per stack that the photographer never uses, and the astro folder keeps growing.

The stack is the best frame of its sequence. Lumen should treat it that way without being told.

## Goals

1. A sequence is recognised as astro when it is imported, with no model.
2. The Astro tab is one screen: choose and trim the sequence on the left, see the result on the right.
3. A finished stack is its sequence's pick, so "All keepers" tags and exports it and leaves the lights out.
4. The photographer can remove a stack's TIFF.
5. Times show seconds wherever a burst or light is being judged.
6. Opening a stack in Review leaves the stack in view.

## Non-goals

- Removing TIFFs automatically, or pruning old job folders.
- Stacking automatically at import.
- Moving stacks that already sit in a burst of their own (see "Existing stacks").
- Any change to the Siril scripts, the foreground mask, white balance or brightness.
- Hand correction of the foreground boundary (stays in `docs/BACKLOG.md`).

## Anti-goals

- A light must never be unchecked, merged or stacked without the photographer's action. Detection only marks and lists.
- Camera originals are never touched. Only the derived TIFF inside the library is deleted.
- The native-control, keyboard and live-announcement behaviour of the tab must survive the new layout.

## Approaches considered

**Layout.** Two were shown as mockups (`.superpowers/brainstorm/74919-1796545412/content/astro-layout.html`, `astro-layout-v2.html`):

- A: setup in a narrow left column, the picture large on the right. Everything visible at once.
- B: three steps top to bottom, finished steps shrinking to a line. Less on screen, more scrolling on the photographer's tall window.

The photographer picked A, and asked that the batch rail hide while Astro is selected, with a coloured button to reopen it.

**Detecting astro at import.** Measured on the photographer's catalog (2026-12-06, read-only):

- Shutter time: every stacked burst has all frames between 3.2 s and 20 s. Chosen.
- The star count stored at import: stacked bursts average 1 to 15, some lone frames 150. It cannot separate them. Dropped.
- Model triage: what sets the cue today; needs a loaded model and a button press. Kept only for flagging bad lights.

**Where the stack lives.** In its lights' burst as the pick (chosen), against staying in a burst of its own with a special case added to keepers, tagging and export. The first makes every existing "keepers" path right with no new rule; the second adds a rule to each.

## Design

### 1. Astro at import

- `library.ASTRO_MIN_EXPOSURE_SECONDS = 1.0`. A burst looks like astro when it has at least two frames that are not stacks and every one of them has `exposure_seconds` at or above that.
- `Library.astro_cue` answers true for that rule or, as today, for stored triage. It ignores stack frames.
- No job, no model and no new stored column: it is computed from what import already stores.
- Known limits, accepted: astro under 1 s (moon, bright aurora) is not marked; a long-exposure burst that is not sky (light trails) is. Either way the photographer can still take any burst to Astro from the rail.

### 2. The stack is its burst's pick

- A stack frame is one with a `stack_catalogued` event.
- `Library.catalogue_stack` puts a new stack frame into the burst of the job's first catalogued light (its `merged_into` aimed at that burst) and makes it the burst's manual pick, through the pick mechanism that exists. It no longer uses `Catalog.SPLIT_KEY`.
- A restack of exactly the same lights re-points the existing frame, as today. A stack of different lights from the same burst is a new frame and becomes the pick; the older stack stays in the burst, unpicked.
- The photographer can still pick another frame by hand; nothing re-asserts the stack.
- Everything that treats a burst's frames as lights or as candidates skips stack frames: the Astro lights list, `astro_triage`, `prepare_astro_job`, burst critique and the cull job's choice. A stack frame is never offered as a light.
- If no light of the job is still catalogued, the stack goes in a burst of its own, as today.
- **Existing stacks** stay where they are (my call: a one-off move of the photographer's real catalog is more risk than the handful of frames is worth). Restacking the same lights moves that stack's frame into the lights' burst, where it becomes the pick.
- A same-lights restack of a stack already in the burst leaves the pick as it is: still the stack if it was, still the photographer's hand-picked frame if they chose another since (my call).
- The stack JPEG carries its reference light's EXIF, so the `stack_catalogued` event is the only way to tell it from a light; the exposure rule, the header's span and every "n lights" count filter on it.
- "Keepers" is each burst's pick plus every flagged frame (`Library.keeper_ids`), so a light the photographer flagged is still a keeper. The pick line and its tests are worded for that.
- `Library.straighten_auto` and the cull job's measured-angle fallback also treat a frame in a burst that passes the exposure rule as astro, so no angle is offered on unstacked lights (my call; this closes the matching `docs/BACKLOG.md` entry for sequences).

### 3. Astro tab, layout A

Left column (about 400 px), two boxes:

**Sequence**
- A list of the bursts that look like astro, newest first, each "date · start – end with seconds · n lights", with "stacked" on those that have a stack. It does not depend on Review's filters. The burst selected when the tab opens is preselected, even if it is not in the list.
- The lights as thumbnails, each a labelled checkbox (native control) showing its time as HH:MM:SS; unticked ones are dimmed; triage-flagged ones are outlined in the danger colour and say why in text.
- "Add the next burst" and "Add the previous burst": offered when the neighbouring burst in time is from the same camera, within `BELONGS_WITH_WINDOW_SECONDS` of this one and also passes the exposure rule. The line shows its frame count, span and whether exposure, ISO and aperture match. Pressing it merges through the merge that exists (`Library.merge_groups`) and reloads the sequence.
- Triage lights, and Leave out flagged (n), as today.

**Stack**
- Mount: Tracked or Tripod (untracked). Sharp foreground. Camera white balance. Brightness. Same stored preferences and server keys as today.
- Calibration frames: a `<details>` whose summary says what is set ("none", "darks", ...), holding today's three folder rows.
- One primary button, "Stack n lights", which prepares and then runs the job with the routes that exist; Cancel beside it while it runs. The confirm tick and the separate Prepare and Run buttons go; pressing Stack is the photographer's explicit choice, and the server still receives `confirmed: true`. Progress and the status line sit under the button. Prepare's warnings (an empty calibration folder, trailing lights, no white balance read) never stop the run; they are listed under the button as it starts and stay after it (my call: each is advice, and Cancel is beside it).

The right column shows the selected sequence's newest succeeded stack job, found by a job whose lights are in that burst, so stacks made before this change are found too; "stacked" in the list comes from the same lookup. A sequence with no job shows an empty result. While a job runs, the tab stays on it.

Right column:
- The stack image, as large as the column allows.
- Under it, one row: Stack brightness, Look at the stack, Open in Review; at the right, "TIFF <size>" and Remove TIFF.
- One line when the stack is the pick: "This stack is the pick for its burst. All keepers will tag and export it in place of a light."
- Debrief as a `<details>` (summary: "n of m stacked · k things to try"), holding What happened, Try now, Next time, the review notes and the "Where you shot" select, which moves here because the debrief is all it affects.
- "Siril log and job folder" as a `<details>`: warnings, paths, log tail, Show job folder in Finder.
- "How this works" stays as it is, above both columns.

### 4. The rail hides on Astro

- Selecting the Astro tab hides the batch rail to the strip that exists (`.rail-strip`); leaving the tab restores whatever state the rail had. Neither touches `lumen-rail-hidden`.
- The strip's Batches button is amber, so the way back is obvious. Reopening the rail on Astro works and lasts until the tab is left.

### 5. Remove TIFF

- `POST /api/astro/jobs/<id>/remove-tiff` `{}` (strict, any key refused; 404 `astro job is unavailable`; 400 while the job is running). `Library.remove_stack_tiff(job_id)` deletes the job's TIFF, appends a provenance or job record of it, and is a no-op when the file is already gone.
- `job_status` carries `tiff_bytes` (null when there is no TIFF) and stops naming a TIFF that is gone.
- The button asks once, in the page's existing dialog style: "Remove the <size> TIFF? Changing this stack's brightness will then need a new stack." After removal the row reads "TIFF removed" and Stack brightness is disabled with that reason. `restretch_stack` already refuses a missing TIFF.
- The JPEG, the catalogued frame and the debrief are untouched.

### 6. Seconds

- A burst header's time, the Astro sequence list and each light's thumbnail show HH:MM:SS. A multi-frame burst header also shows its end time.

### 7. The stack stays in view

- After Open in Review the stack is focused and stays scrolled into view. The cause of the scroll back to the earlier frame has not been traced; find it first (the fix belongs where focus is restored after a reload, not as a second scroll on top).

## Constraints

- `AGENTS.md` applies: no vendor or model names in tracked files; Pillow the only runtime dependency; red-green tests; warning-strict suite; `node --check`; version bumped in both places with a `CHANGELOG.md` line; `docs/GUIDE.md`, `AGENTS.md` and `docs/HANDOFF.md` updated.
- No test contacts Siril, a model or the network.
- Check the layout in screenshots at 1376 x 1385 (the photographer's window) as well as a laptop size before showing it.
- Existing element IDs that tests or the guide pin should be kept where the control survives.

## Left to the builder

- The exact route or payload that feeds the sequence list.
- CSS, within the charcoal, amber and cyan workbench.
- How a job record notes the TIFF's removal.
- Wording of announcements, following the existing ones.
- Task order; suggested: detection and seconds, stack as pick, Remove TIFF, layout and rail, scroll bug.
