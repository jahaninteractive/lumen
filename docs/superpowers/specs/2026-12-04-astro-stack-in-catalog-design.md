# Astro stack as a catalogued frame: design

Date: 2026-12-04. Status: awaiting the photographer's approval. Size: a small change (short design).

## Why

A finished stack is recorded only as a job output (`astro_tiff` artifact, no photo). Tags, caption, alt text, place, the map, crop and export all hang off photos, so the stack gets none of them. The photographer treats the stack's JPEG as the finished picture and does not edit the TIFF.

## What is built

When a stack succeeds, its JPEG (the renamed `preview.jpg` in `<library>/outputs/astro/<job>/`) becomes an ordinary frame in the catalog.

- **Where it sits:** in a burst of its own, next to its lights' burst on the contact sheet (it carries the reference light's capture time). Changed while planning, from "inside the lights' burst": every frame of a burst is offered as a light, critiqued and culled together, so a stack inside it would have to be filtered out of each of those; alone it needs none of that and the lights' burst is untouched. It is catalogued where it lies; no second copy is made.
- **Metadata:** `astro.copy_metadata` already copies the reference light's EXIF onto the JPEG, so capture time, camera and any GPS fix come from the file through the normal import path. A position or place name typed on the first catalogued light (which the file cannot carry) is copied to the frame when the frame has none.
- **Everything else is existing behaviour:** tags, caption, alt text, place, map, crop, and export through the camera-JPEG route (lossless with no crop or watermark; one re-encode otherwise; no darktable).
- **Astro tab:** an "Open in Review" button beside the debrief, enabled for a succeeded job with a JPEG. It opens the stack's frame, cataloguing it first if it is not there yet, which also covers stacks made before this change.
- **Stacking again:** a new stack of exactly the same lights re-points the existing frame at the new JPEG and keeps its tags, caption and place; a saved crop is dropped, as for any replaced source, because the new stack may be a different size. A stack of a different set of lights is a new frame beside the old one.
- **The TIFF** stays in the job folder, is never catalogued, and "Show job folder in Finder" still finds it.

## Not built

- Develop on a stack (the Develop tab is raw-only). A different look means stacking again with other options.
- Any tagging or caption controls on the Astro tab itself.
- Automatic tagging or captioning when a stack finishes; the photographer asks, as for any frame.

## Must not happen

- The stack frame offered as a light, or counted as one, in the Astro tab's "Lights to include" or in triage.
- The stack frame splitting away from its lights' burst, or changing which lights are grouped together.
- A failed catalogue step failing the stack: the job still succeeds, with a log line, and "Open in Review" tries again.
- Remove or Clear on the frame deleting the JPEG from the job folder.

## Approaches considered

1. **Catalogue the JPEG as a frame (chosen).** Reuses every existing feature; the JPEG is already full size, stretched and carrying the lights' metadata; export needs no renderer.
2. **Catalogue the TIFF.** Keeps full bit depth, but it is linear (looks dark until stretched), exports need darktable, and the photographer does not work on it.
3. **Tag and caption boxes on the Astro tab.** A second copy of the tagging interface, and the stack would still be missing from the map and from export.
4. **Tag the lights and treat the stack as their export.** The model would describe one noisy frame, not the finished picture.

## Left to the builder (my calls, not the photographer's)

- How the frame is marked as a stack (a provenance event naming the job is the likely fit) and how the lights lists and triage skip it.
- How it is held in the lights' burst (`merged_into`, as `Library.move_photo` does) if time grouping or the near-duplicate split would separate it.
- Import normally refuses files inside the library; this frame goes through `_import_one` directly or a narrow exception.
- Check on a real job that the JPEG's copied orientation tag matches its pixels (the script flips with `mirrorx -bottomup`), and that the straighten Auto stays off for it.
- Version 0.12.0, a `CHANGELOG.md` line, red-green tests, `AGENTS.md` and `docs/HANDOFF.md` updated.
