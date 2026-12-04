# Astro Stack in the Catalog Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A finished astro stack's JPEG becomes an ordinary catalogued frame, so tags, caption, place, map, crop and export work on it.

**Architecture:** One new `Library.catalogue_stack(job_id)` finds the job's JPEG through its `astro_tiff` artifact and sends it through the existing `_import_one`, then pins it in a burst of its own. The astro worker calls it after a successful stack; one new route calls it from an "Open in Review" button. Nothing else in tagging, place, map or export changes.

**Tech Stack:** Python stdlib, SQLite catalog, the existing static page. No new dependency.

**Spec:** `docs/superpowers/specs/2026-12-04-astro-stack-in-catalog-design.md`

## Global Constraints

- Read `AGENTS.md` and `docs/HANDOFF.md` first. No AI vendor or model names in tracked files or commit messages; no co-author trailers.
- The JPEG is catalogued where it lies in `<library>/outputs/astro/<job>/`; no copy. The TIFF is never catalogued.
- Nothing may delete or rewrite the JPEG or TIFF in the job folder.
- Browser responses carry no paths or fingerprints. The new route is strict JSON (`{}` only) behind the existing host/origin checks.
- Red-green tests; suite run as `env -u LUMEN_OMLX_MODEL uv run python -W error -m unittest discover -s tests -v`; `node --check src/lumen/static/app.js`.
- Version 0.12.0 in `src/lumen/__init__.py` and `pyproject.toml` together; a `CHANGELOG.md` line.
- Work on a branch (`astro-stack-in-catalog`), not `main`.

## Review Focus

1. The job's JPEG is gone from disk (folder tidied by hand): `catalogue_stack` raises `ValueError("this stack has no JPEG to open")`, the route answers 400, nothing is added. (Task 1 test, Task 2 test.)
2. Cataloguing fails after a good stack (import raises): the job still ends `succeeded` with a `lumen: could not add the stack to the catalog: <reason>` log line, and a later `catalogue_stack` works. (Task 1 test.)
3. A second stack of the same lights after the first frame was tagged and captioned: one frame, same id, tags and caption kept, path now the new JPEG. A stack of a different set of lights: a second frame. (Task 1 tests.)
4. The lights are no longer in the catalog: the stack is still catalogued, with only what its file carries. (Task 1 test.)
5. Removing the stack's frame (the existing Remove) leaves the JPEG in the job folder. (Task 1 test.)

---

### Task 1: `Library.catalogue_stack` and the automatic call

**Files:**
- Modify: `src/lumen/library.py` (`_import_one` near line 2994, `run_astro_job` near 2509, new method beside `astro_preview` near 2560)
- Modify: `src/lumen/catalog.py` (new `repoint_photo` beside `photo_by_path`)
- Test: the file holding the existing `run_astro_job` library tests (find with `grep -ln run_astro_job tests/`); reuse its fake-Siril helpers.

**Interfaces:**
- Produces: `Library.catalogue_stack(job_id: int) -> int` (the frame's photo id; `LookupError` for an unknown or non-astro job, `ValueError` for a job with no JPEG on disk). Idempotent.
- Produces: `Catalog.repoint_photo(photo_id: int, path: str) -> None` (`UPDATE photos SET path = ?`, committed).
- Produces: provenance event `stack_catalogued` `{job_id}` on the frame, appended each time a job's JPEG becomes that frame's source.

- [ ] **Step 1: Write the failing tests** (names and what each asserts)

  - `test_a_finished_stack_is_catalogued_alone_beside_its_lights`: after a fake successful job, `catalog.photo_by_path(<job>/…jpg)` exists; `format == "JPG"`; its group holds only itself; the lights' `group_photo_ids` are the same list as before the stack; a `stack_catalogued` event with the job id is on the frame; `astro_triage(lights_group)["lights"]` has the same length as before.
  - `test_catalogue_stack_is_idempotent`: two calls return the same id and the photo count does not change.
  - `test_a_restack_of_the_same_lights_keeps_the_frame_and_its_tags`: stack, save tags and a caption on the frame, stack the same lights again; `catalogue_stack(second)` returns the first id, the frame's `path` is the second job's JPEG, tags and caption are unchanged, photo count unchanged, and a saved crop is gone (the existing `crop_invalidated_source_replaced` event).
  - `test_a_stack_of_other_lights_is_a_second_frame`: second job excludes one light; two distinct frames.
  - `test_the_stack_takes_a_typed_position_and_place_from_its_first_light`: the first light has a typed position (`set_location`) and place (`set_place`), the JPEG has no GPS; the frame's `latitude`/`longitude` equal the light's and `place`/`place_country` equal the light's. With a GPS fix in the JPEG the file's fix wins.
  - `test_a_stack_whose_lights_left_the_catalog_is_still_catalogued`.
  - `test_a_missing_jpeg_is_refused`: delete the JPEG; `ValueError` with exactly `this stack has no JPEG to open`; no photo added.
  - `test_a_catalogue_failure_does_not_fail_the_stack`: patch `Library._import_one` to raise during the job; job status `succeeded`; log tail contains `lumen: could not add the stack to the catalog:`; unpatched, `catalogue_stack(job_id)` then returns an id.
  - `test_removing_the_stack_frame_keeps_the_jpeg`: run the existing Remove on the frame; the JPEG file still exists.

- [ ] **Step 2: Run them; expect failures** (`AttributeError: catalogue_stack`).

- [ ] **Step 3: Implement**

  - `_import_one(..., keep_tags: bool = False)`: when true, skip only the `self.catalog.clear_tags(previous.id)` call for a replaced source. Crop invalidation, the `source_replaced` event and sidecar cleanup stay.
  - `catalogue_stack`, decorated `@_coordinated` like `move_photo`:
    1. The job's `astro_tiff` artifact (`settings["job_id"] == job_id`) and its JPEG `Path(artifact.path).parent / _astro_preview_name(artifact)`; none or not a file → the `ValueError` above.
    2. `photo_by_path(str(jpeg))` exists → return its id.
    3. Earlier frame: among other `astro_tiff` artifacts whose `settings["light_fingerprints"]` equals this one's, newest first, the first whose JPEG path is a catalogued photo. Found → `catalog.repoint_photo(id, str(jpeg))`.
    4. `photo_id = self._import_one(jpeg, keep_tags=True)`.
    5. New frame only: `catalog.set_merged_into([(photo_id, Catalog.SPLIT_KEY)])`; then from the first id in `settings["light_photo_ids"]` still in the catalog, when the frame has no fix and the light has one, `self.set_location(photo_id, f"{lat}, {lon}", scope="frame")`; when the frame has no place and the light has one, `self.set_place(photo_id, place, place_country or "", scope="frame", remember=False)`.
    6. `self._regroup_and_write_sidecars()`, append `stack_catalogued`, return the id.
  - `run_astro_job.work`: after `_record_astro_result` returns for a non-cancelled run, open `with Library(self.settings, job_runner=runner) as worker:` (the pattern at line 715; a catalog connection belongs to one thread) and call `worker.catalogue_stack(job_id)` inside `try/except Exception`, appending the `lumen: could not add the stack to the catalog: <reason>` line to the job log on failure (use `public_message` so no path leaks).

- [ ] **Step 4: Run the new tests, then the whole suite; all pass.**

- [ ] **Step 5: Commit** — "A finished astro stack's JPEG is catalogued as a frame in a burst of its own."

### Task 2: Route, "Open in Review" button, version and docs

**Files:**
- Modify: `src/lumen/web.py` (beside the `/api/astro/jobs/(\d+)/review` route near 1283)
- Modify: `src/lumen/static/index.html` (beside `#review-astro`), `src/lumen/static/app.js` (beside the `#review-astro` handler near 2563 and its enabling near 2716)
- Modify: `src/lumen/__init__.py`, `pyproject.toml`, `CHANGELOG.md`, `AGENTS.md` (Current tool state and Plans), `docs/GUIDE.md` (Astro), `docs/HANDOFF.md`
- Test: `tests/test_web.py` (`AstroWebTests`, the HTML test, the JS scenarios list near 6979)

**Interfaces:**
- Consumes: `Library.catalogue_stack(job_id) -> int`.
- Produces: `POST /api/astro/jobs/<id>/catalogue`, body `{}` (any key refused with 400 `catalogue takes no fields`), answers `{"photo_id": <int>}`; 404 `{"error": "astro job is unavailable"}` on `LookupError`; 400 with the message on `ValueError`.

- [ ] **Step 1: Write the failing tests**

  - `test_catalogue_route_answers_the_stack_frame_id`: 200 `{"photo_id": n}`, the same `n` on a second post; the body holds no path.
  - `test_catalogue_route_refuses_fields_unknown_jobs_and_a_missing_jpeg`: `{"x": 1}` → 400; job 9999 → 404; JPEG deleted → 400 `this stack has no JPEG to open`.
  - HTML test: `<button type="button" id="open-astro" class="secondary" disabled>Open in Review</button>` directly before `#review-astro`.
  - JS scenario `astro-open` (added to the scenario tuple): the button is disabled for a queued job and enabled for a succeeded job with `result.preview`; a click posts to `/api/astro/jobs/<id>/catalogue` and then the Review tab is selected with the group filter `ids=<photo_id>` and `show_rejected=1`, focus on that frame, and the live region says `Stack opened in Review`.

- [ ] **Step 2: Run them; expect failures.**

- [ ] **Step 3: Implement**

  - The route, following the review route's shape.
  - The button and its handler through `astroAction('Open in Review', …)`; enabled when `!state.busy && job?.status === 'succeeded' && job.result?.preview`. To show the frame, reuse the function behind the Map tab's "Show all n in Review" with the one id; do not write a second way to filter Review.
  - Version 0.12.0, changelog line, guide paragraph (the stack's JPEG appears in Review beside its lights; tag, caption and export it like any frame; the TIFF stays in the job folder), `AGENTS.md` entry, handoff.

- [ ] **Step 4: Run** the suite warning-strict and `node --check src/lumen/static/app.js`; all pass.

- [ ] **Step 5: By hand, on the real library after a server restart:** press "Open in Review" on an existing succeeded job; check the frame's capture time and orientation against the stack image (the script flips with `mirrorx -bottomup` and the JPEG carries the light's orientation tag), that it sits beside its lights, that tagging and a caption work, that it shows on the map when the lights have a position, and that a full export is lossless and carries the caption. Record what was seen in `docs/HANDOFF.md`.

- [ ] **Step 6: Commit** — "The Astro tab opens a finished stack in Review, as version 0.12.0."
