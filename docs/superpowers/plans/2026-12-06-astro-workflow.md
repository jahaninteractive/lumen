# Astro Workflow Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Astro sequences are recognised at import, stacked from a one-screen Astro tab, and the finished stack is its burst's pick, with the TIFF removable.

**Architecture:** No new module and no new stored column. `Library` gains a stack test (the `stack_catalogued` event), an exposure rule inside `astro_cue`, a sequences listing and a TIFF removal; `catalogue_stack` aims the stack at its lights' burst and picks it. The Astro panel's HTML is rearranged into two columns around the controls that exist; the server's job routes are unchanged apart from two additions.

**Tech Stack:** Python 3.13 stdlib + Pillow, SQLite, vanilla JS/HTML/CSS, `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-06-astro-workflow-design.md` (read it first; also `AGENTS.md` and `docs/HANDOFF.md`).

## Global Constraints

- Branch `astro-workflow` from `main`; never commit to `main`.
- No vendor or model names in tracked files or commit messages; no co-author or session trailers. Commit messages are one plain sentence, as in `git log`.
- Pillow is the only runtime dependency. No test contacts Siril, a model, the Keychain or the network.
- Red-green: each behaviour test fails before its code exists.
- Suite: `env -u LUMEN_OMLX_MODEL uv run python -W error -m unittest discover -s tests -v`; focused: `env -u LUMEN_OMLX_MODEL uv run python -W error -m unittest tests.test_<module> -v`; `node --check src/lumen/static/app.js`.
- Camera originals are never touched; only the derived TIFF inside the library is deleted.
- Native controls, keyboard tab behaviour and live announcements survive; colours are the charcoal, amber and cyan tokens in `styles.css`.
- `library.ASTRO_MIN_EXPOSURE_SECONDS = 1.0`; version 0.14.0.
- UI tests in `tests/test_web.py` assert on the served HTML/JS text; follow the neighbouring astro tests there (`test_astro_panel_has_explicit_confirmation_and_labeled_controls`, `test_javascript_astro_tab_confirms_includes_polls_and_retains_failure_context`) and update them when a pinned control goes.

## Review Focus

1. A burst holding a stack and one remaining light: it must not be marked astro, and Stack must be disabled (fewer than two lights). Test in Task 1.
2. A light Cleared from the catalog after stacking: a restack or `catalogue_stack` with no catalogued light must fall back to a burst of its own, not raise. Test in Task 2.
3. Remove TIFF pressed twice, or on a job whose TIFF was deleted in Finder: second call answers the same payload, no error. Test in Task 3.
4. A frame with `exposure_seconds` NULL (a PNG, a typed-time frame) in an otherwise long-exposure burst: the burst is not astro. Test in Task 1.
5. Leaving the Astro tab with a job running and the rail reopened by hand: the rail returns to its pre-Astro state and the saved `lumen-rail-hidden` value is unchanged. Test in Task 5.

---

### Task 1: Astro at import, stack frames known, seconds

**Files:**
- Modify: `src/lumen/library.py` (`astro_cue` ~1136, `straighten_auto` ~1141, group payload in `list_groups`/`_group`), `src/lumen/static/app.js` (`startTime`, `fillBurstFacts` ~404-423)
- Test: `tests/test_library.py`, `tests/test_web.py`

**Interfaces:**
- Produces: `library.ASTRO_MIN_EXPOSURE_SECONDS: float = 1.0`; `Library.stack_photo_ids() -> set[int]` (photos with a `stack_catalogued` event, one query); `Library.looks_astro(photos: Sequence[dict|Photo]) -> bool` (the exposure rule over non-stack frames); `Library.astro_cue(photo_ids) -> bool` (rule or stored triage, stack frames ignored); each group dict from `list_groups`/`_group` gains `ended_at` (ISO, latest `captured_at`, or None) and each photo dict `is_stack: bool`.

- [ ] **Step 1: Failing tests** in `tests/test_library.py`, built like the existing astro-cue tests:

```python
def test_burst_of_long_exposures_looks_astro_without_triage(self):      # two frames at 5.0 s -> astro_cue True
def test_one_short_frame_or_missing_exposure_is_not_astro(self):        # [5.0, 0.5] False; [5.0, None] False
def test_single_long_exposure_is_not_astro(self):                       # one frame at 20 s False
def test_stack_frame_is_ignored_by_the_rule(self):                      # stack + one light False; stack + two lights True
def test_group_payload_carries_ended_at_and_is_stack(self):
def test_straighten_auto_is_none_for_a_frame_in_an_astro_burst(self):   # stored horizon 2.0, burst passes rule -> None
```

A stack frame in tests is any photo with `catalog.append_event(id, "stack_catalogued", {"job_id": 1})`.

- [ ] **Step 2:** Run `tests.test_library`; the six fail.
- [ ] **Step 3:** Implement the Interfaces above. `straighten_auto` and `_develop_from_horizon`'s path return None/False when the frame's burst passes `looks_astro`.
- [ ] **Step 4:** JS: `startTime` uses `second: '2-digit'` (and `timeStyle: 'medium'` with the date); a multi-frame burst's facts read `start – end` using `group.ended_at`. Add a `test_web` assertion that `app.js` contains `second: '2-digit'` and `ended_at`.
- [ ] **Step 5:** Suite and `node --check` pass. Commit: "A burst of exposures of a second or longer is marked astro at import, and burst times show seconds."

### Task 2: The stack is its burst's pick

**Files:**
- Modify: `src/lumen/library.py` (`catalogue_stack` ~2575, `prepare_astro_job` ~2474, `astro_triage` ~1176, `_cull_plan` ~887, the burst critique frame list ~90)
- Test: `tests/test_library.py` (beside the existing `catalogue_stack` tests)

**Interfaces:**
- Consumes: `Library.stack_photo_ids()`.
- Produces: `catalogue_stack(job_id) -> int` unchanged in signature. New frame: `merged_into` = `_stable_key` of the burst holding the job's first catalogued light (`artifact.settings["light_photo_ids"]`), then `self.set_pick(photo_id)` after the regroup. No catalogued light: `Catalog.SPLIT_KEY` as before.

- [ ] **Step 1: Failing tests**

```python
def test_new_stack_joins_its_lights_burst_as_the_manual_pick(self):   # same group_id as light 1; keeper_ids has stack, no unflagged light
def test_restack_of_same_lights_leaves_a_hand_pick_alone(self):       # set_pick(light) after first stack; restack; pick still the light
def test_restack_moves_an_own_burst_stack_into_the_lights_burst(self):# earlier frame with SPLIT_KEY; after restack same group as lights, picked
def test_stack_of_other_lights_in_the_burst_becomes_the_pick(self):   # older stack stays in the burst, unpicked
def test_stack_with_no_catalogued_light_keeps_a_burst_of_its_own(self):
def test_prepare_astro_job_and_triage_skip_stack_frames(self):        # manifest lights and astro_triage()["lights"] exclude the stack
def test_cull_plan_and_critique_never_offer_a_stack_frame(self):
```

- [ ] **Step 2:** Run; they fail.
- [ ] **Step 3:** Implement. Own-burst detection for the move: the earlier frame's `merged_into` equals `Catalog.SPLIT_KEY`. In `prepare_astro_job`, drop stack ids from `photo_ids` before the exclusion check; update the existing own-burst tests to the new behaviour rather than deleting them.
- [ ] **Step 4:** Suite passes. Commit: "A finished astro stack joins its lights' burst as the pick, and is never treated as a light."

### Task 3: Remove TIFF

**Files:**
- Modify: `src/lumen/library.py` (`job_status` ~2713, new method beside `restretch_stack`), `src/lumen/web.py` (astro POST routes ~1296-1318)
- Test: `tests/test_library.py`, `tests/test_web.py`

**Interfaces:**
- Produces: `Library.remove_stack_tiff(job_id: int) -> dict` → `{"job_id": int, "removed_bytes": int}` (0 when already gone); `LookupError("astro job is unavailable")` for unknown/non-astro; `ValueError("the stack is still running")` for a queued or running job. Appends job-level event `stack_tiff_removed` `{job_id, bytes}` only when a file was deleted. `job_status()["result"]` gains `tiff_bytes: int | None` and its `name` is None when the TIFF is gone. `POST /api/astro/jobs/<id>/remove-tiff` `{}`: 200 with the dict; any key → 400 `remove-tiff takes no fields`; 404 / 400 from the exceptions.

- [ ] **Step 1: Failing tests**

```python
def test_remove_stack_tiff_deletes_only_the_tiff(self):        # JPEG, frames.json, catalogued frame remain; removed_bytes == size
def test_remove_stack_tiff_twice_answers_zero(self):           # also when the file was deleted outside Lumen
def test_remove_stack_tiff_refuses_a_running_job(self):
def test_job_status_reports_tiff_bytes_then_none(self):
def test_restretch_after_removal_is_refused(self):             # existing missing-TIFF ValueError
# test_web: route 200, extra key 400, unknown job 404, foreign Origin refused like its neighbours
```

- [ ] **Step 2:** Run; fail. **Step 3:** Implement under the mutation lock; delete only a path that resolves inside `settings.output_dir`. **Step 4:** Suite passes. Commit: "A finished stack's TIFF can be removed, and the job reports its size."

### Task 4: Sequences listing

**Files:**
- Modify: `src/lumen/library.py`, `src/lumen/web.py` (GET routes near `/api/astro/jobs/<id>/debrief` ~474)
- Test: `tests/test_library.py`, `tests/test_web.py`

**Interfaces:**
- Consumes: `looks_astro`, `stack_photo_ids`, `BELONGS_WITH_WINDOW_SECONDS`.
- Produces: `Library.astro_sequences(selected_group_id: int | None = None) -> list[dict]`, newest first, unfiltered by Review's filters. Each: `{"group_id", "started_at", "ended_at", "light_count", "exposure_seconds", "iso", "aperture", "focal_length"` (the first light's; None when unknown)`, "job_id"` (newest succeeded astro job any of whose `light_photo_ids` is in the burst, else None)`, "previous", "next"}`; `previous`/`next` are None or `{"group_id", "light_count", "started_at", "ended_at", "same_settings": bool}` for the neighbouring burst in time when it is the same camera, passes `looks_astro`, and the gap between the two bursts' nearest frames is at most `BELONGS_WITH_WINDOW_SECONDS`. `selected_group_id` is included even when it fails the rule. `GET /api/astro/sequences?group_id=<int>` → `{"sequences": [...]}`; a non-integer `group_id` is 400.

- [ ] **Step 1: Failing tests**

```python
def test_sequences_lists_astro_bursts_newest_first_with_spans(self):
def test_sequences_names_the_newest_succeeded_job_for_a_burst(self):   # includes a stack still in a burst of its own
def test_sequences_offers_neighbours_within_the_window_same_camera(self):  # 11 min gap -> None; other camera -> None
def test_sequences_includes_the_selected_burst_when_not_astro(self):
def test_sequences_neighbour_reports_same_settings_false_on_iso_change(self):
# test_web: route shape; no path or fingerprint in the payload
```

- [ ] **Step 2:** Run; fail. **Step 3:** Implement. **Step 4:** Suite passes. Commit: "The Astro tab can list the catalog's astro sequences with their neighbours and newest stack."

### Task 5: Astro tab layout A, hidden rail, one Stack button

**Files:**
- Modify: `src/lumen/static/index.html` (167-255), `src/lumen/static/app.js` (astro block ~2425-2740, `selectTab`, `showRail` ~4111), `src/lumen/static/styles.css` (`.astro-setup`, `.astro-result`, `.rail-strip`)
- Test: `tests/test_web.py`

**Interfaces:**
- Consumes: `GET /api/astro/sequences`, `POST /api/groups/merge` (the route `#merge-batches` uses), `POST /api/astro/jobs`, `/run`, `/cancel`, `/remove-tiff`, `job_status().result.tiff_bytes`, group photos' `is_stack`.
- Produces (element IDs): `#astro-sequence` (select), `#astro-add-previous`, `#astro-add-next` (buttons, hidden when no neighbour), `#astro-lights` (kept; each light a `<label>` holding a checkbox, a thumbnail `<img>` and its HH:MM:SS), `#astro-calibration` (`<details>`), `#stack-astro` (replaces `#prepare-astro`, `#run-astro`, `#astro-confirm`), `#remove-astro-tiff`, `#astro-tiff-size`, `#astro-tiff-confirm` (`<dialog>`, modelled on `#exclude-confirm`), `#astro-pick-note`, `#astro-debrief` as `<details>` holding `#astro-place`, `#astro-files` (`<details>` with warnings, paths, log, `#reveal-astro`). Kept: `#astro-recipe` (legend "Mount"; labels "Tracked", "Tripod (untracked)"), `#astro-options`, `#cancel-astro`, `#open-astro`, `#review-astro`, `#astro-job-brightness`, `#triage-astro`, `#exclude-flagged`, `#astro-status`, `#astro-progress`, `#astro-stack`.

Behaviour the tests and the reviewer check:

- `#stack-astro` text is `Stack n lights`; disabled when busy, no Siril, fewer than two ticked lights, or a job is queued/running. Click: `POST /api/astro/jobs` with `confirmed: true` and today's body, then immediately `POST …/run`, then `watchJob`. A prepare failure shows in `#astro-status` and nothing runs. Warnings from the prepared job are listed and do not stop the run.
- `#astro-sequence` change sets `state.selectedGroupId`, loads that burst's lights (stack frames left out) and, when the sequence has a `job_id`, loads that job into the result column; otherwise the result column is empty. While a job is queued or running the select is disabled.
- Add previous/next: text `Add the next burst · n frames · HH:MM:SS – HH:MM:SS · same settings|settings differ`; click merges the two group ids, reloads groups and sequences, keeps the merged burst selected, announces `n lights added to the sequence`.
- Remove TIFF: dialog text `Remove the <size> TIFF? Changing this stack's brightness will then need a new stack.`; on yes posts the route, row reads `TIFF removed`, `#astro-job-brightness` disabled with `title`/described-by text `The TIFF was removed; stack again to change brightness.`; announces `TIFF removed`.
- `#astro-pick-note` (`This stack is the pick for its burst. All keepers will tag and export it in place of a light.`) shows only when the job's catalogued frame is its burst's pick.
- Rail: a module variable holds the rail state on entering Astro; `selectTab` to Astro sets `.workspace[data-rail="hidden"]` and `aria-expanded` without calling the `localStorage` branch of `showRail` (give `showRail` a second parameter `remember = true`); leaving Astro restores the held state the same way. `#rail-show-batches` gets the amber fill in `styles.css`.
- Layout: `.astro-setup` is a 25rem left column, `.astro-result` the rest; below 900 px they stack. The image fills the column width.

- [ ] **Step 1: Failing tests** in `tests/test_web.py` (text assertions on served `index.html`, `app.js`, `styles.css`):

```python
def test_astro_panel_has_sequence_list_one_stack_button_and_no_confirm_tick(self):
def test_astro_panel_folds_calibration_debrief_and_files(self):            # three <details> ids; #astro-place inside #astro-debrief
def test_javascript_stack_button_prepares_then_runs_with_confirmed_true(self):
def test_javascript_astro_tab_hides_rail_without_touching_the_saved_choice(self):  # showRail(false, false) on entry; restore on exit
def test_javascript_remove_tiff_asks_then_disables_brightness(self):
def test_javascript_add_burst_merges_and_reloads_sequences(self):
```

- [ ] **Step 2:** Run; fail. **Step 3:** Implement; rewrite the two older astro UI tests named in Global Constraints for the new controls.
- [ ] **Step 4:** Suite and `node --check` pass.
- [ ] **Step 5:** Screenshots with the harness in the `ui-screenshot-harness` memory (headless Chromium + CDP) against a `lumen serve` on a scratch library, at 1376x1385 and 1456x900, of: no sequence, a sequence with lights, a finished stack. Read them; fix what is cramped or blank. Save them under `.superpowers/` for the photographer.
- [ ] **Step 6:** Commit: "The Astro tab is two columns with a sequence list, one Stack button and Remove TIFF, and hides the batch rail while it is open."

### Task 6: The stack stays in view after Open in Review

**Files:**
- Modify: `src/lumen/static/app.js` (`showInReview` ~3569, `applyFilters`/`load` focus restore, `focusFrame`)
- Test: `tests/test_web.py`

- [ ] **Step 1:** Reproduce in the browser harness: focus a frame in Review, stack or pick a finished job, press Open in Review, record which element is focused and `scrollTop` over two seconds. Use superpowers:systematic-debugging; write the cause in the commit body.
- [ ] **Step 2:** Failing test pinning the fix at its cause (for example, that the reload's focus restore takes a target photo id from `showInReview` instead of the remembered one).
- [ ] **Step 3:** Fix where focus is restored after a reload; no second scroll added on top. With the stack now in its lights' burst, `showInReview([photo_id])` still filters to it.
- [ ] **Step 4:** Harness run shows the stack focused and in view after two seconds; suite passes. Commit: "Opening a stack in Review leaves the stack focused and in view."

### Task 7: Version, guide, ledger

**Files:** `src/lumen/__init__.py`, `pyproject.toml`, `CHANGELOG.md`, `docs/GUIDE.md` (Astro section), `AGENTS.md` (a 0.14.0 bullet under Current tool state; fix the 0.12.0 bullet's "burst of its own"; add the spec and plan under Plans), `docs/HANDOFF.md`, `docs/BACKLOG.md` (close the night-frame straighten entry for sequences; add: existing own-burst stacks are not moved; TIFFs and job folders are never pruned automatically).

- [ ] **Step 1:** Bump to 0.14.0 in both files (the pinning test passes). **Step 2:** Write the docs; the handoff lists what is unverified on the real library: a stack from the new tab, Add next burst on real bursts, Remove TIFF, the rail, the keepers export. **Step 3:** Full suite, `node --check`. Commit: "Astro workflow is version 0.14.0, with the guide, changelog and handoff describing it."
