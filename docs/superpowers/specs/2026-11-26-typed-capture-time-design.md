# Typed capture time (short design)

Approved by the photographer 2026-11-26.

## Intent

Some files carry no capture time (a PNG, a scan, a stripped JPEG). Without one a frame sorts last, never joins a
burst by time, drops out of day filters and track geotagging, and its burst says "no capture time". The photographer
wants to type the time in.

## Goals

- When a frame has no capture time, the frame view's EXIF tab says so and offers **Add capture time**, with the
  sample format `2026-11-26 14:30:00` (camera-local time, seconds optional).
- A typed time shows as "Captured (typed)" with **Edit**. A time from the camera is never editable.
- Saving regroups bursts, so the frame lands where its time puts it and the burst's "no capture time" note clears.
- A re-import keeps a typed time while the file still has none; a time found in the file wins.
- A full, share or web export writes the typed time as EXIF `DateTimeOriginal` when the render has none.

## Non-goals

- No write to the original, ever.
- No time zone field; the stored time is camera-local and naive, like every camera time in the catalog.
- No scope beyond the one frame (no burst or day fill).
- No clearing a typed time back to none.

## Approaches

1. **Catalog value plus a `captured_at_set` provenance event (chosen).** The same shape as a typed position
   (`location_set`, `Library.location_typed`): the value lives in `photos.captured_at`, the event says who typed it,
   and "typed" means the newest such event equals the stored value. No schema change.
2. A `captured_at_typed` column. Clearer to query, but a migration for a flag the event already carries.
3. Write the time into a sidecar or the file with exiftool. Refused by the product contract for originals, and the
   catalog would still need the value.

## How

- `Library.set_captured_at(photo_id, text)`: parses `YYYY-MM-DD HH:MM[:SS]` (a `T` separator also accepted), refuses
  a frame whose time came from the camera, stores it, appends `captured_at_set`, regroups and writes sidecars.
- `Library.captured_at_typed(photo)` and `captured_at_typed` on `GET /api/photos/<id>`.
- `POST /api/photos/<id>/captured-at` `{captured_at}`, strict JSON, host and origin checked like every mutation.
- Import of an existing fingerprint with no time in the file keeps the stored typed time.
- Export: the library hands `export_jpeg(..., captured_at=)` a time only when it was typed (so the file has none), and the pipeline then writes EXIF 36867 over whatever the render carries, since darktable stamps a timeless file with the staged copy's mtime. Tag 306 (modify date) is left as the render's.
- EXIF tab: the button, an inline labelled field with the sample as hint text, Save and Cancel, a live announcement.

## Left to the builder

Wording of refusals, where the row sits in the EXIF list, test fixtures.
