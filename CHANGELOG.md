# Changelog

Versions follow `MAJOR.MINOR.PATCH`. The version lives in
`src/lumen/__init__.py` and `pyproject.toml`, shows in the header of the web
UI, in `lumen --version`, and as `version` in `lumen doctor --json` and
`GET /api/status`.

## 0.14.0 (2026-12-06)

- Astro workflow. A burst of two or more exposures of a second or longer is marked astro as soon as it is imported, with no model. The Astro tab is two columns: on the left a list of the sequences (whatever Review's filters say), each light as a thumbnail with its time to the second, **Add the previous/next burst** when the burst beside it is the same camera within ten minutes, and one **Stack n lights** button that prepares and runs at once (the confirm tick and the separate Prepare and Run buttons are gone); on the right the sequence's newest stack, with Stack brightness, Look at the stack, Open in Review and **Remove TIFF**. A finished stack joins its lights' burst as the pick, so All keepers tags and exports it in place of a light, and a stack is never listed or stacked as a light. Remove TIFF deletes only the stack's 16-bit TIFF (`POST /api/astro/jobs/<id>/remove-tiff`); after that a new brightness needs a new stack. The batch rail folds away while Astro is open and comes back as it was. Burst headers show seconds and the last frame's time. Choosing a sequence moves Review's keyboard focus to it.
- The Astro result sits in a box beside the setup with its own scroll bar and a fixed frame that shows the stack or says why there is none. It always shows the selected burst's own stack: a stack is matched to its lights by content, so one from frames since cleared no longer appears on another burst.

## 0.13.0 (2026-12-06)

- An astro stack's JPEG brightness is a choice: **Brightness** (Darker, Normal, Brighter; Normal by default and a little brighter than 0.12.1's) under the Astro tab's Options, and `lumen astro prepare --brightness`. A finished stack's **Stack brightness** stretches its JPEG again from the TIFF without restacking (`POST /api/astro/jobs/<id>/brightness`); a catalogued stack frame follows, keeping its tags and caption. The TIFF is unchanged.

## 0.12.1 (2026-12-05)

- An astro stack's JPEG is stretched to a darker sky with more colour: the old stretch lifted a frame that is mostly dark ground to a grey wash. The TIFF is unchanged by this.
- Sharp foreground: the ground stack's levels are matched to the sky stack's before blending, so the sky beside a building no longer shows as a tinted band. Existing stacks change only when stacked again.
- Sharp foreground: a building the stars crossed during the set (the sky moved further than it is wide) is now found by its outline, where the two stacks disagree, and kept sharp; before, it was taken for sky and came out smeared.

## 0.12.0 (2026-12-04)

- A finished astro stack's JPEG is now a frame in the catalog, in a burst of its own beside its lights, so it can be tagged, captioned, placed, found on the map and exported like any other frame; the TIFF stays in the job folder. The Astro tab's **Open in Review** button shows it, adding it first if it is not there yet (a stack made before this version). Stacking the same lights again replaces the picture and keeps its tags and caption.

## 0.11.0 (2026-12-04)

- The Astro tab has two new options beside Recipe, remembered between visits. **Camera white balance** (on by default) applies the white balance set on the camera to the stack, so stars and sky are no longer green; a light it cannot be read from (a FITS or TIFF light, a monochrome DNG) stacks unbalanced as before, with a warning. **Sharp foreground** (off by default, for tripod shots) stacks the ground separately without aligning it and blends it under the star-aligned sky, so a lighthouse or a tree stays sharp instead of smearing. The CLI takes `lumen astro prepare --no-white-balance` and `--foreground`.

## 0.10.1 (2026-11-25)

- A burst's header on the contact sheet now says **no location** when none of its frames has a GPS fix or a place name, and **no capture time** when a frame has none, in red, so you know before the map, a day filter or an export comes up short; the note goes as soon as a place or position is added.

- Batches on the Online engine (tag, problem scan, assist, sky triage, and Pick and develop every burst) now have four frames with the service at once instead of one, so a long batch finishes in roughly a quarter of the time. This Mac and Base still take one frame at a time.

- A frame whose file has no capture time (a PNG, a scan, a stripped JPEG) can be given one: the frame view's **EXIF** tab says **No capture time** and offers **Add capture time**, which takes the camera's local time like `2026-11-26 14:30:00` (seconds optional). The frame then sorts, joins a burst and filters by day like any other, and its exports carry the time. A typed time shows as **Captured (typed)** and can be corrected with **Edit capture time**; a time from the camera cannot be changed, and the original file is never written.

- Fixed: **Pick and develop every burst** no longer asks for or saves develop settings on a pick that is not a raw (a HEIC, PNG, TIFF or camera JPEG). Develop is for raws, and such a frame then refused to export with "saved develop settings need the raw developer". A frame already caught by this exports again once its develop is cleared.

## 0.10.0 (2026-11-24)

- Straighten a tilted horizon on the Develop tab: an angle from -15 to 15 degrees by slider or number, **Auto** to take the horizon Lumen measured, **Draw horizon** to drag along a line that should be level or upright, and a grid over the image while you do. The edges are trimmed to the largest rectangle of the same shape (about 5% of a 3:2 frame at 1 degree, 22% at 5), the megapixels left are shown, the export matches the preview, a crop is taken from the straightened frame, and **Apply to every frame in this burst** leaves the angle out, since each frame has its own (the section sits below that button). **Suggest settings** offers the review model the measured angle to accept or decline, and **Pick and develop every burst** saves an accepted angle with the pick's develop, or levels an untouched raw pick from the measurement alone when no advice comes back. Night-sky frames are never offered an angle.
- An existing library needs `zsh scripts/bootstrap.sh` run once to rebuild both native helpers (or the next Lumen.app); until then Straighten is disabled. Auto measures a frame the first time it is pressed; Suggest settings and Pick and develop every burst use a stored measurement, which a frame gets from Auto, when its previews are refined, its develop settings are saved without an angle or cleared, or it is imported again.

## 0.9.3 (2026-11-24)

- OpenRouter joins the Online service list in Settings (tried by the photographer on 2026-11-23 with the address typed by hand).

## 0.9.2 (2026-11-23)

- The map's viewport route frees its build lock before it answers. A second request sent the moment the first was read could be told the index was still building; the test suite hit this once on a slow CI runner.

## 0.9.1 (2026-11-23)

- Changing the Online or Base service works from Settings: replace the key, then save the new address. Before, a new address was refused while any key was saved, and with that engine in use it was refused without one too, so the only way through was to switch engine first. A key replaced since Lumen started may follow one change of address; the refusal now says so.

## 0.9.0 (2026-11-23)

- `Lumen.app` and its disk image, built by `scripts/build_app.sh`: a double-clickable app carrying its own Python, exiftool and both native helpers. It starts the server, opens the workbench in the browser, reopens it from the Dock and stops the server on Quit (or when the app crashes). The first launch shows **Set Up Lumen**, tick boxes for Places, Map, darktable and Siril that run the same pinned downloads as `scripts/bootstrap.sh`; the app offers to move itself to Applications when opened from the disk image; **Uninstall Lumen…** moves the downloads and the app to the Trash, removes the saved service keys from the Keychain (they cannot be recovered) and keeps the library unless asked. The released disk image is signed and notarized; an unsigned build runs only on the Mac that built it.
- After review: the app never runs the `swiftc` shim (which offers to install the developer tools), clears the quarantine on its copy in Applications so it is not run translocated, refuses to uninstall a folder that is relative, the home folder or an ancestor of it, or nested in the other, uses its own vendor folder unless headless, runs its Python isolated (`-I -B`), has Edit and File menus, accepts country codes with commas, and ships the Pillow `uv.lock` pins. A download whose SHA-256 does not match is removed, so the next run fetches it afresh.
- After the first clean-Mac test: the Dock icon's menu carries Open Lumen, Set Up Lumen… and Uninstall Lumen… (the browser takes the menu bar); Set Up picks countries by name instead of two-letter codes, ends its log with "Finished." and turns Not Now into a default **Done** when nothing is left to install, and no longer shows `hdiutil`'s deprecation warning; Settings names the oMLX models to download for This Mac; and the Online model list is asked for with the headers a preset service's listing needs, so its names can fill the list.
- After the second clean-Mac test: Set Up and Uninstall have a header with the icon and a title, the first launch says "Welcome to Lumen" and that the extras are optional, Set Up shows the space needed and free and warns before an install that will not fit, Uninstall ends with a message saying what went to the Trash, the Lumen menu has About Lumen, the page says "Lumen has stopped" when the server has gone instead of half-working, and the header no longer says `omlx missing` while oMLX is answering.
- After the third clean-Mac test: Set Up shows the countries already added ("Added: …"), read from the new `bootstrap.sh --countries`, so a reopened window no longer says "None chosen" over an installed Places.
- After the hands-on check: raws and camera JPEGs export without darktable (before, every export was refused when it was missing); only an export that uses a darktable profile, or starts from a PNG, TIFF or HEIC, needs it and says how to add it. The page keeps Export enabled and disables only the profile chooser.
- The built app carries no folder of the Mac that built it: `scripts/build_app.sh` compiles the bytecode under `/Lumen.app/Contents/Resources/python`, rewrites uv's prefix in `_sysconfigdata`, drops the package's `direct_url.json` and gives libpython the install name `@rpath/libpython3.13.dylib`; `scripts/smoke_app.sh` fails on any file holding the builder's home path.
- `scripts/bootstrap.sh` takes `--dest`, `--downloads-only`, `--only` and `--list`, so the app runs it; a re-run fetches a GeoNames file an earlier run missed.
- `lumen serve --exit-with-parent`; `python -m lumen`; `LUMEN_VENDOR` moves `vendor/`, `LUMEN_HELPER_DIR` moves the helpers, and darktable and Siril are also found in `/Applications`.
- Belongs with's refusal when the Vision helper gives no feature prints names both routes: reinstall the app, or run `scripts/bootstrap.sh` in a checkout.

## 0.8.0 (2026-11-22)

- Canon `.CR2` and `.CR3` raws import, cull, develop and export as the other raws do. Measured on five files: an EOS 5D Mark III at full size, mRAW and sRAW, and an EOS R5 at full size and as a compact raw in the 1.6x crop (see the guide's "Cameras measured"). Both decoders read all five, so none carries a warning; Develop greys out contrast, sharpness and noise reduction on mRAW and sRAW files, whose decoder offers none.

## 0.7.1 (2026-11-22)

- The frame view's image box is only as tall as the fitted image, so a landscape frame no longer has a dark band under it; Full size keeps the fixed box to pan in.

## 0.7.0 (2026-11-22)

- Leica `.DNG` and Nikon `.NEF` raws import, cull, develop and export as Sony `.ARW` does. Measured on one file each from the Leica M9, M (Typ 240), M11, M11 Monochrom and Q3 and the Nikon D800, Z 8 and Z 9 (see the guide's "Cameras measured"). A raw with no embedded JPEG of 1000 px or more gets its preview and full-size view rendered from the raw; a Leica serial is read, a 0°N 0°E position is treated as none, a high-efficiency Nikon raw says darktable cannot decode it, and Develop greys out the controls a file's decoder does not offer (all four numeric ones on the M11 Monochrom). Needs `zsh scripts/bootstrap.sh --no-download` to rebuild the raw developer.
- A burst whose every frame is rejected no longer shows a broken-image mark in the batch list.
- Advice wording no longer says "local" where the AI engine may be Base or Online: "AI suggests frame 3", "Asking the AI…", "AI assist". The header's "Local AI online/offline" is unchanged, since it only shows on This Mac.
- `SECURITY.md`, the README, the guide and the architecture notes say what the AI engine sends when it is switched, and that one laptop works in the field, at home on Base, and on Online.

## 0.6.0 (2026-11-21)

- Settings: a gear button at the far right of the tab row opens a Settings view with AI engine, Library, Places and map, and Server sections, each with its own Save and Discard. Saved settings live in the catalog and apply to the command line too; a setting fixed by a shell variable is shown read-only.
- AI engine: the advice can run on This Mac (the default, oMLX as before), on Base (your own model server on your network) or on Online (a service you hold a key for), chosen in Settings or in the rail's AI engine select. Any server that speaks the standard chat completions API works; the Online form offers three documented service addresses. Keys are kept in the macOS Keychain and never shown. Test asks an engine for its models, and a switch to an engine that does not answer is refused.
- On Base and Online, previews go out resized and re-encoded with no metadata, and prompts go with them; originals, source paths, fingerprints and coordinates never do. The status line says "AI: Base" or "AI: Online" while one is in use, tokens reported by the engine are counted for the session, and batches name how many frames they would send and start only once confirmed (`--yes` on the command line).
- The About dialog no longer says nothing is ever sent: it says nothing is sent unless the AI engine is switched in Settings.
- Base and Online answers get 4000 extra tokens of room, because a model that reasons before it answers otherwise spends the whole limit reasoning; an empty answer after reasoning now says so instead of "did not return valid JSON". Base is also asked not to reason first, as This Mac already is.
- Settings folds the Base and Online setup away under the engine choice, one open at a time, and shows each engine's session tokens with input, output and call counts.
- First real runs, written up in the guide: Base against LM Studio on a home PC (with the times measured beside this Mac's and how to set the server up) and Online against one service.
- A service whose model list this client cannot read (it answers 400, 404 or 405) no longer fails Test or the switch: the model names are typed instead.

## 0.5.1 (2026-11-13)

- Pick and develop every burst now saves the model's develop suggestion as each pick's develop settings, single-frame bursts included, instead of only storing it for the Develop tab. It never overwrites settings a frame already has, or a develop the photographer saved or reset after the suggestion; a rerun applies suggestions from earlier runs without asking the model again.
- A develop suggestion never asks for lens correction on a file with no lens profile (the raw developer refuses it); a suggestion stored before this fix is saved without it.
- Importing cleared frames back (Include frames cleared in earlier sessions) now restores the bursts they were merged, split or moved into, from the same path or a backup drive; before, every restored frame regrouped by time.

- Docs: the README and guide link the website, lumen.contact; the README opens with a plain-words description and ends with the licence, warranty disclaimer and photo rights; two sample `.ARW` frames now live in `Examples/`.

## 0.5.0 (2026-11-09)

- Docs: screenshots in `docs/images/` through `README.md` and `docs/GUIDE.md`, a walkthrough recording in `docs/media/`, and two sample `.ARW` frames attached to the release for trying Lumen without a Sony camera.
- Regroup by key: `G` marks or unmarks the focused frame's burst for merging (the same state as its Select for merge box, now outlined in cyan), and `Shift`+`G` marks every burst from the last one marked to this one; `M` merges them as before.
- Belongs with…: `B` on a frame opens a panel under its burst listing up to four bursts from the same camera, shot within 10 minutes, whose frames look most like it (nearest first by Vision feature print, under the sheet's current filters), each with thumbnails, its time and size, and a Move here button. Nothing moves until you choose; a move keeps the frame in its new burst through regrouping and re-import, and pins the burst it left together. `Esc`, `B` again, or moving to another burst closes it.
- The Vision helper returns a feature print (helper schema 3) and takes several images in one run; prints are kept in the catalog and never sent to the browser. Frames imported earlier get theirs the first time Belongs with asks. Rerun `zsh scripts/bootstrap.sh` to rebuild the helper; an older one is refused with that instruction.

## 0.4.1 (2026-11-07)

- Astro layout: the setup stops at reading width, with one row per light and the calibration paths and buttons lined up in one grid instead of pushed to the window's far edge. After a successful stack, its auto-stretched preview sits beside the debrief (`GET /astro/<job>/preview`), stays in view while the debrief scrolls, and opens full size in a new tab; below 980 px it drops under the text. A checkbox label in the panel no longer drops below its box at narrow widths.

## 0.4.0 (2026-11-07)

- Astro debrief: after a stack runs (succeeded or failed) the Astro tab shows What happened, Try now and Next time, written by Lumen's rules from the frames' EXIF and Siril's log, so it needs no AI; a "Where you shot" select (Dark site, City or light pollution, Ship or boat, Handheld; remembered per browser) changes only the advice. An optional "Look at the stack" asks the local review model for notes on the preview; it never changes the settings. A job keeps `frames.json` (what the converted lights' headers and EXIF say), drops Siril's multi-GB `process/` folder after a run, and names its outputs from the EXIF, e.g. `2026-10-18_2129_ILCE-7CM2_28mm_f4_4x15s_ISO3200.tif`.
- Astro debrief names a frame by its camera file name (`frame 1 (DSC02719.ARW)`), as the checklist shows it; a job refused before Siril launched (an original offline or changed) gets no debrief; a stack whose catalog record fails keeps Siril's `result.tif`/`preview.jpg` names.

## 0.3.3 (2026-11-07)

- Astro: a stack also writes `preview.jpg`, Siril's auto-stretch of the linear TIFF; both outputs carry the first light's camera EXIF and maker notes (exiftool; a missing exiftool is logged, not fatal); the Finder button selects the finished TIFF; How this works explains the linear result and how to shoot for a clean stack.

## 0.3.2 (2026-11-07)

The **Burst gap** slider reaches 30 s (it stopped at 10 s), for slow sequences such as a bird working a nest or a long run of handheld frames. A burst merged into a frame you had split off now keeps that merge through every regroup; before, the next regroup at any gap scattered it into single frames. Splitting off the frame a burst was merged into now works: the rest of the burst stays together around its earliest remaining frame, where before the split undid itself (or, in 0.3.1, broke the rest into single frames).

## 0.3.1 (2026-11-07)

Fixes from a review of 0.3.0. **Pick and develop every burst** no longer stops when a burst changes while it runs: that burst is logged as failed and the rest carry on. A frame you chose by hand is never critiqued or replaced, Redo or not, and the job's own pick is recorded as the model's (`model_pick` in the catalog, a `model_pick` event, `"model": true` in the sidecar, "(model's pick)" in the burst line), so it no longer passes for yours. Picks a 0.3.0 cull run made still count as hand picks, because nothing recorded the difference. The job no longer rewrites every sidecar at the end. Merged frames now stay with their burst when the **Burst gap** moves that burst's first frame, chains of merges included. The Burst gap slider keeps keyboard focus, and arrow steps taken during a regroup become one more request with the last value. A burst shown with only some of its frames (under Keepers, or at a page edge) keeps its frame count and best frame. A dropped Overpass download in `lumen map-region` is reported as incomplete instead of a traceback. Hiding the rail now leaves a narrow strip whose **Models** and **Batches** buttons reopen it at the model selects or the batch list (a row of full-height buttons on a phone). **More filters** opens when a folded filter becomes set and otherwise stays as you left it.

## 0.3.0 (2026-11-05)

The contact sheet gets more of the window. The rail's Find field is gone (it was the filter bar's tag text under another name) and a **Batches** button in the sheet heading hides the rail altogether, remembered per browser; **Jump to selected** sits in the heading and **Back to top** floats at the foot of the sheet. The Review model and Fast model selects sit at the top of the rail, above Batches, so the footer is one status line. Clicking the version in the masthead opens **About Lumen**: what Lumen promises, what the status call says is installed (never a path), and credits for GeoNames (CC BY 4.0), Natural Earth, OpenStreetMap (ODbL), darktable, Siril, ExifTool, Pillow, oMLX and the Qwen models. The filter bar keeps one row (tag text, Expand search, status, rating, Reset) and folds the date range, camera, **Tagged only**, **Export failed** and **Refine previews** under **More filters**, which opens itself and counts the filters set whenever one is. One-frame bursts flow side by side like tiles with a one-line header instead of each taking a header and a row. Below 680 px the whole workspace scrolls as one column, and **Back to top** now watches that scroll too, so a phone-width sheet gets the button as well. Scrolling a burst or frame into view (Jump to selected, a rail click, opening a frame) no longer nudges the whole window along with the sheet, which left a dark band under the footer strip.

A background job (tagging, assist, cull, reject scan, triage, export) reports only in the job strip with its Cancel/Clear button; the Local AI line above it no longer repeats the same sentence, so the footer says each thing once.

`lumen map-region` also fetches the OpenStreetMap coastline (`natural=coastline`), drawn as a `coastline` line over the base map, so a bay the 1:10m Natural Earth shoreline generalises away is outlined where frames were taken; the land fill underneath stays the coarse polygon. A region download cut short mid-body is reported as `Overpass answered incomplete: the connection dropped after <n> bytes` instead of a traceback, and the request asks for gzip so the body is several times smaller on a slow link.

A **Burst gap** slider beside Tiles (0.5 to 10 s, default 2 s) regroups every burst at the new gap on release; the value is saved in the catalog (`preferences` table), so imports and restarts group the same way, and merges, splits and hand picks survive as they do on import (`POST /api/burst-gap` `{seconds}`, `burst_gap_seconds` on `GET /api/groups`).

The README and `docs/GUIDE.md` now cover the Map tab (a `Map` section: frames, clusters, overlays, placing frames on a track, `lumen map-region`, the Natural Earth data) and the Assist tab's "Pick and develop every burst" job.

The Assist tab's "Pick and develop every burst" runs one job over every burst: the review model names the best frame, that frame becomes the pick, and the model then suggests develop settings for it, parked on its Develop tab. Bursts already picked and advised are skipped unless Redo is ticked, and a rerun never undoes a frame you chose by hand (`POST /api/photos/cull`, job kind `cull`).

The Map keeps a fixed height beside a side column that scrolls on its own, so ten GPX overlays no longer stretch the canvas; each overlay lists its name over a short day and time range ("Sat 1 Nov, 07:12 to 11:40") with Remove beside it.

Map thumbnails carry their preview's version, so a frame cleared and imported again never shows another frame's cached thumbnail when SQLite reuses its id.

Camera JPEGs are first-class sources. Shoot JPEG in the body and the file is published as the camera made it: export skips every renderer (decoder `camera`): a full export with no crop or watermark is lossless (the camera's bytes, `quality: "lossless"`, with Lumen's EXIF, XMP and IPTC written by exiftool), a cropped or watermarked full export re-encodes once at the camera's own quantization tables and chroma subsampling instead of quality 92 / 4:2:0, and an untagged or sRGB-tagged JPEG needs no ICC profile (a body set to AdobeRGB is refused by name). The full-size view of a JPEG is the file itself rather than its small embedded preview. Version 0.2.1.

A Map tab shows where the frames were taken, offline. Frames with a position draw over an eleven-layer Natural Earth base map (coastline, borders, rivers, lakes, roads, towns, land, seas, terrain regions and peaks), clustered when they crowd and drawn as thumbnails from zoom 9; Shown frames follows the Review filters and Whole catalog shows everything, and clicking a frame opens it (narrowing Review to that day when the frame is off the sheet), while the frame view gains a "Show on map" link. Drop a phone's GPX track into the tab (or into `<library>/map/overlays/`) to draw it with its waypoints, and Geotag places the frames that have no fix by interpolating along the track at each capture time, after a dry-run count and with the camera's clock offset shown first; a camera fix is never touched. `lumen map-region <name> --bbox S,W,N,E` adds park boundaries, roads and water for one area from Overpass, the only part that goes online, and only when run. `scripts/bootstrap.sh` fetches the eleven base layers (about 100 MB) at a pinned commit with SHA-256s into `vendor/data/map/` (`LUMEN_MAP_DIR`); Lumen indexes them with every region and overlay into `<library>/cache/map.sqlite` (4.1 s the first time, about 1 ms when nothing changed), and `lumen doctor` reports the layers it found. The canvas has keyboard panning and zoom and a side panel that lists the same frames and tracks for screen readers. Clicking a cluster fans up to 12 of its frames out on a ring of thumbnails (flagged first, then by rating and time, rejects last), so frames shot at one spot can be told apart, with a "Show all n in Review" button that narrows the Review filter to exactly those frames (a new `ids` filter). A third Frames choice, "Everything ever imported", adds frames cleared from the catalog, read from the trash snapshots, as hollow dots whose card shows the thumbnail, time, place, decision and rating and says to import the folder again with Include cleared to work on them. From zoom 9 a cluster shows its best frame with a count badge, and Frames in view lists frames in the same order. Land is filled apart from the sea, and named mountain ranges, plains, deserts, peaks (with their height from zoom 8) and seas appear as you zoom in, each name once its rank suits the zoom. A Map style select offers Workbench (the charcoal look), Natural dark and Natural light, remembered per browser; frames, clusters and tracks keep their colours in all three, with a charcoal outline so they read on light land. The frame dialog names the terrain round a frame's fix after its place, read from the map index and never stored. Version 0.3.0.

CI runs on `macos-15`: GitHub is browning out the `macos-14` image ahead of its retirement on 2026-11-02, which cancelled the 0.2.0 release run.

## 0.2.0 (2026-10-31)

The keyword list sent to the models leaves out the `learned` category (the model's own earlier words; the review model prefilled them on every request, about 2.5 s per tag), and learning now keeps the newest 30 learned words without duplicates.

`scripts/bootstrap.sh` now installs: it `brew install`s a missing `uv` or
ExifTool, starts the command-line tools installer, fetches GeoNames
(`cities500`, `countryInfo.txt`, chosen country files), darktable 5.6.2 and
Siril 1.4.4 into `vendor/` from SHA-256-pinned disk images, offers oMLX 0.7.2
and the two models, and skips anything already present. `--yes` takes every
default; `--no-download` keeps the old check, sync and compile only.
The README gains a "How it was built" section and drops a limit that the
export reply no longer has; `docs/ASSESSMENT.md` records where Lumen stands
against commercial tools and what is still missing.

## 0.1.0 (never tagged; folded into 0.2.0)

First public version. Catalogs Sony `.ARW` files in place, groups bursts with
an explained best-shot proposal, previews, crops and develops through Core
Image, writes sidecars and exports JPEGs with full metadata through darktable
and ExifTool, resolves offline place names from GeoNames, triages and stacks
night-sky frames through Siril, and offers advisory tagging, captions, burst
critique, digests and develop suggestions through a local oMLX model.
