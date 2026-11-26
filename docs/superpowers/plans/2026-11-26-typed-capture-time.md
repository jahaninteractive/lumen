# Typed Capture Time Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A frame with no capture time can be given one from the frame view's EXIF tab, and a typed one corrected.

**Architecture:** The typed time is stored in `photos.captured_at` with a `captured_at_set` provenance event, the same shape as a typed position (`location_set`, `Library.location_typed`). "Typed" means the newest such event equals the stored value. No schema change.

**Tech Stack:** Python standard library, the existing vanilla JS page, `unittest`.

**Spec:** `docs/superpowers/specs/2026-11-26-typed-capture-time-design.md`

## Global Constraints

- Never write to an original.
- The stored time is naive camera-local, as every camera time in the catalog is.
- Sample format shown to the photographer, verbatim: `2026-11-26 14:30:00`.
- No vendor or model names in tracked files or commit messages; no co-author trailers.
- Version stays 0.10.1 (unreleased, uncommitted); add one line under it in `CHANGELOG.md`.
- Tests: `env -u LUMEN_OMLX_MODEL uv run python -W error -m unittest tests.test_<module> -v`; `node --check src/lumen/static/app.js`.
- Commit only when the photographer asks.

## Review Focus

1. A time typed on a frame whose time came from the camera: refused, stored time unchanged.
2. A date that does not exist (`2026-02-30 10:00`), a time zone suffix (`…+02:00`, `…Z`), or a date alone: refused with the sample format in the message; nothing stored.
3. Re-import of the same file (still no time in it) keeps the typed time and it still counts as typed; a re-import where the file now has a time takes the file's.
4. A typed time that lands the frame within the burst gap of another frame from the same camera: the two share a burst after the save.
5. An export of a frame whose render already has `DateTimeOriginal`: the camera's value is kept, never the catalog's.

Each is pinned by a test named in the task that owns the code.

---

### Task 1: Library — set, typed, and survive a re-import

**Files:**
- Modify: `src/lumen/catalog.py` (beside `update_location`, line 315)
- Modify: `src/lumen/library.py` (beside `set_location`/`location_typed`, lines 361-400; `_import_one`, line 2956)
- Test: `tests/test_library.py`

**Interfaces:**
- Produces: `Catalog.update_captured_at(photo_id: int, captured_at: datetime) -> None`
- Produces: `library.parse_capture_time(text: str) -> datetime` (module level; raises `ValueError("capture time must look like 2026-11-26 14:30:00")`)
- Produces: `Library.set_captured_at(photo_id: int, text: str) -> dict` returning `{"photo_id": int, "captured_at": "<isoformat>", "captured_at_typed": True}`; decorated `@_coordinated` like `save_develop`
- Produces: `Library.captured_at_typed(photo: Photo) -> bool`

- [ ] **Step 1: Write the failing tests** in `tests/test_library.py` (fixtures: `Image.new(...).save(root / "a.png")` has no time; a JPEG with `exif[36867]` has one):

  - `test_set_captured_at_stores_a_typed_time_and_marks_it_typed`: after `set_captured_at(id, "2026-11-26 14:30")` the photo's `captured_at == datetime(2026, 11, 26, 14, 30)`, `captured_at_typed(photo)` is True, the last event is `captured_at_set` with details `{"captured_at": "2026-11-26T14:30:00"}`, and `"2026-11-26T14:30:05"` (the `T` form, with seconds) then replaces it.
  - `test_set_captured_at_refuses_a_camera_time_and_a_malformed_one`: on the JPEG with EXIF time, `ValueError` matching `"already has a capture time from the camera"` and the time unchanged, `captured_at_typed` False; on the PNG each of `"2026-02-30 10:00"`, `"2026-11-26"`, `"2026-11-26 14:30:00+02:00"`, `"2026-11-26T14:30:00Z"`, `""`, `"yesterday"` raises `ValueError` containing `2026-11-26 14:30:00` and leaves `captured_at` None.
  - `test_a_typed_capture_time_joins_the_burst_its_time_puts_it_in`: a JPEG at `2026:11:26 14:30:00` and a PNG from the same `camera_id` (`unknown` for both: give the JPEG no Model); after typing `2026-11-26 14:30:01` both ids are in one group of `list_groups()`.
  - `test_a_reimport_keeps_a_typed_capture_time_until_the_file_has_one`: type a time, `import_path(root)` again, the time and `captured_at_typed` hold; then patch `lumen.library.read_metadata` to return a `captured_at` and re-import: the file's time is stored and `captured_at_typed` is False.

- [ ] **Step 2: Run them, expect failure** (`AttributeError: 'Library' object has no attribute 'set_captured_at'`).

- [ ] **Step 3: Implement.**
  - `parse_capture_time`: `re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?", text.strip())` then `datetime.fromisoformat`; any miss or `ValueError` raises the one message above.
  - `captured_at_typed`: False when `photo.captured_at is None`; else the newest `captured_at_set` event's `details["captured_at"] == photo.captured_at.isoformat()`.
  - `set_captured_at`: unknown id → `ValueError(f"unknown photo ID: {photo_id}")`; a time present and not typed → `ValueError("this frame already has a capture time from the camera")`; then `update_captured_at`, `append_event(photo_id, "captured_at_set", {"captured_at": iso})`, `self._regroup_and_write_sidecars()`.
  - `_import_one`: when `captured is None and previous and previous.fingerprint == fingerprint and self.captured_at_typed(previous)`, use `previous.captured_at`.

- [ ] **Step 4: Run the four tests and `tests.test_library`; expect OK.**

### Task 2: Export writes a typed time when the render has none

**Files:**
- Modify: `src/lumen/pipelines.py` (`DarktablePipeline.export_jpeg`, signature line 145 and the EXIF block near line 248)
- Modify: `src/lumen/library.py:2383` (the one `gps=` call site)
- Test: `tests/test_pipelines.py`

**Interfaces:**
- Produces: `export_jpeg(..., captured_at: datetime | None = None)`; the library passes `photo.captured_at`.

- [ ] **Step 1: Write the failing tests**, modelled on the existing typed-`gps` export test in `tests/test_pipelines.py`:
  - `test_export_writes_the_catalog_capture_time_when_the_render_has_none`: a camera JPEG with no EXIF time exported with `captured_at=datetime(2026, 11, 26, 14, 30)`; the output's Exif IFD tag 36867 is `"2026:11:26 14:30:00"`.
  - `test_export_keeps_the_cameras_capture_time`: a camera JPEG with 36867 `"2026:10:22 20:00:00"` exported with a different `captured_at`; the output still says `"2026:10:22 20:00:00"`.

- [ ] **Step 2: Run, expect failure** (`TypeError: ... unexpected keyword argument 'captured_at'`).

- [ ] **Step 3: Implement:** in the `capture` IFD dict, `if captured_at is not None and 36867 not in capture: capture[36867] = captured_at.strftime("%Y:%m:%d %H:%M:%S")`. A lossless camera-JPEG export writes its tags through the exiftool pass: follow how that pass carries the typed GPS and add `-DateTimeOriginal=` the same way, only when the source has none. Pass `captured_at=photo.captured_at` at `library.py:2383`.

- [ ] **Step 4: Run `tests.test_pipelines` and `tests.test_library`; expect OK.**

### Task 3: Route, EXIF tab, docs

**Files:**
- Modify: `src/lumen/web.py` (photo detail near line 554-569; POST routes beside `/location`, line 1198)
- Modify: `src/lumen/static/app.js` (`loadExif`, line 4364), `src/lumen/static/styles.css` only if the form needs spacing
- Modify: `CHANGELOG.md`, `AGENTS.md` (Current tool state), `docs/GUIDE.md` (frame view EXIF tab), `docs/HANDOFF.md`
- Test: `tests/test_web.py`

**Interfaces:**
- Consumes: `Library.set_captured_at`, `Library.captured_at_typed` (Task 1).
- Produces: `POST /api/photos/<id>/captured-at` body exactly `{"captured_at": <string, at most 40 chars>}` → 200 with `set_captured_at`'s dict; 400 `{"error": ...}` on any refusal. `GET /api/photos/<id>`'s `photo` gains `captured_at_typed: bool`.

- [ ] **Step 1: Write the failing tests** in `tests/test_web.py`:
  - `test_captured_at_route_stores_a_typed_time`: on a frame with no time, POST `{"captured_at": "2026-11-26 14:30"}` → `(200, {"photo_id": id, "captured_at": "2026-11-26T14:30:00", "captured_at_typed": True})`; `GET /api/photos/<id>` then has `photo["captured_at_typed"] is True`.
  - `test_captured_at_route_is_strict`: 400 for an extra key, a non-string, a 41-character string, `"2026-02-30 10:00"`, and a frame with a camera time; a camera-time frame's detail has `captured_at_typed` False.
  - Extend the existing page-text test that pins `positionEditor` strings (search `add-position` in `tests/test_web.py`) with: `app.js` contains `add-capture-time`, `Add capture time`, `Edit capture time`, `2026-11-26 14:30:00`, `Captured (typed)`, `No capture time`.

- [ ] **Step 2: Run, expect failure** (404 on the route).

- [ ] **Step 3: Implement the route and detail key** following `/location` exactly (same handler block, same error handling).

- [ ] **Step 4: Implement the EXIF tab.** `loadExif` also needs the frame's record (`request('/api/photos/<id>')`, as `positionEditor`'s caller has). After the list:
  - no `captured_at`: a `dt` "Captured" / `dd` "No capture time", then a button `#add-capture-time` "Add capture time";
  - `captured_at_typed`: relabel the term "Captured (typed)" (the EXIF read has no Captured row, so add one showing the stored time with `toLocaleString()`), then the same button reading "Edit capture time";
  - otherwise nothing new.
  The button (`aria-controls`, `aria-expanded`) reveals `form#capture-time-form`: `label[for=capture-time-text]` "Capture time", `input#capture-time-text` (`maxLength` 40, `autocomplete` off, `placeholder` and a `.quiet` hint both `2026-11-26 14:30:00`, hint text "Camera's local time, like 2026-11-26 14:30:00; seconds are optional.", `aria-describedby` the hint, pre-filled when editing), Save (submit) and Cancel. Submit posts, then `announce('Capture time saved for <name>')`, reloads groups the way the position save does, and calls `loadExif` again; a refusal goes to `#exif-status`. Build it with the same DOM calls as `positionEditor` (lines 1032-1100); no `innerHTML`.

- [ ] **Step 5: Run `tests.test_web`, `node --check src/lumen/static/app.js`, then the whole suite; expect OK.**

- [ ] **Step 6: Screenshot the EXIF tab** on a frame with no time, with the form open, and after a save, at 1376x1385 with the headless harness; show the photographer.

- [ ] **Step 7: Docs.** One `CHANGELOG.md` line under 0.10.1; one sentence in `AGENTS.md` Current tool state naming the route, `captured_at_set`, `captured_at_typed`, the re-import rule and the export rule; the guide's EXIF tab paragraph; the handoff's Resume here.
