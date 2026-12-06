# Gallery Journey Page Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a gallery page to the website that tells the trip as a scrolling story beside a map, with subject chips, built from the photographer's featured picks.

**Architecture:** A build script on the photographer's Mac turns the picker's index and picks into one data file, one land-outline file and two sizes of each featured photograph, all written into the site's repo. The page itself is three hand-written static files (`gallery.html`, `gallery/gallery.css`, `gallery/gallery.js`) that fetch that data; there is no templating step. The approved mock-up is the starting point for the page's markup, style and script.

**Tech Stack:** Python 3.13 standard library plus Pillow (run through the Lumen checkout's `uv` environment), exiftool, hand-written HTML/CSS/JavaScript with no libraries, `unittest`.

**Spec:** `docs/superpowers/specs/2026-11-25-gallery-journey-design.md` (in the Lumen repo). One deliberate difference: the spec's table lists `gallery.html` as written by the build from a template; this plan makes it a static committed file because nothing in it varies with the data.

## Where things are

| Path | What |
|---|---|
| `~/Developer/lumen-site/` | The website's repo. All code in this plan lives here. Deploys from its root. |
| `~/Developer/lumen-site/gallery_picker.py` | Existing picker (ignored by Git). `build_index()`, `chapter_for()`, `CHAPTERS`, `OUTPUTS`, `GALLERY`. |
| `~/Pictures/Lumen Library/gallery/` | `index.json`, `picks.json`, `thumbs/`, `view/`; this plan adds `subjects.json` and `story.json`. |
| `~/Pictures/Lumen Library/gallery/mock/` | The approved mock-up's sources: `make_mock.py`, `mock_template.html`, and `shoot.py` (headless-browser screenshot driver: `python3 shoot.py URL OUT.png [JS] [WxH]`). |
| `~/Developer/localimagemanip/vendor/data/map/ne_10m_land.geojson` | Land polygons. |

Run every Python command from `~/Developer/lumen-site` as `uv run --project ~/Developer/localimagemanip python -W error ...`.

## Global Constraints

- No original or full-size file is written into the site's repo; only 480 px and 2000 px re-encoded copies.
- Published images carry no EXIF, GPS, serial number or MakerNote from the original.
- Published positions are rounded before anything else is derived from them: 0.1 degree for the `Madikwe` chapter, 0.01 degree elsewhere. Route points are rounded to 0.1 degree.
- The page requests nothing from any other host: no fonts, tiles, scripts or analytics.
- Only featured photographs are published. File names are never published; the id is the picker's 12-character hash.
- Pillow and exiftool are the only tools beyond the standard library. No JavaScript library.
- Native controls, keyboard reachable, visible focus, alt text on every image, `prefers-reduced-motion` honoured.
- Colours come from `site.css`'s existing variables (`--charcoal`, `--graphite`, `--line`, `--paper`, `--muted`, `--amber`, `--cyan`, `--black`).
- No AI vendor or model names in any file or commit message, and no co-author or session trailers.
- `gallery_*` and `test_gallery_*` at the site repo's root are ignored by Git (already in `.gitignore`); the build script and its tests therefore stay untracked.
- **Do not commit or push in `lumen-site`.** The photographer looks first. Each task ends by running its checks, not by committing.

## Review Focus

1. **A featured photograph with no GPS.** It must appear in its chapter and subject grids with no dot, and must not move the chapter's frame. Test in Task 1.
2. **A pick whose file has gone** (path in `picks.json` but not in `index.json`). The build skips it and names it in the summary; it does not crash. Test in Task 1.
3. **A caption containing markup or quotes** (`<b>"x"</b> & </script>`). It is shown as text, never parsed as HTML, in the grid alt text and the viewer. Test in Task 4.
4. **A portrait photograph.** As lead it must not be taller than the window; in a grid it is cropped to the 3:2 cell; in the viewer it is shown whole. Checked by screenshot in Task 4; `w` and `h` in `data.json` come from Task 1.
5. **A chapter with exactly one featured photograph, and a run with none at all.** One: the lead shows and there is no empty grid or "Show all" button. None: the build stops with "Nothing is featured yet." and writes nothing. Tests in Tasks 1 and 4.

---

### Task 1: The data the page reads

**Files:**
- Modify: `gallery_picker.py` (`build_index`: add two fields)
- Create: `gallery_build.py`
- Test: `test_gallery_build.py`

**Interfaces:**
- Produces, in `gallery_build.py`:
  - `GLOBE = (-22.0, -45.0)`, `R = 1000`, `SHIP = ("2026:10:25", "2026:11:11")`
  - `project(lon: float, lat: float) -> tuple[float, float]`: orthographic about `GLOBE`, scaled by `R`, y pointing down, one decimal; a point on the far side is pinned to the rim (distance exactly `R` from the origin).
  - `build_data(index: list[dict], picks: dict, subjects: dict[str, list[str]], story: dict) -> tuple[dict, list[dict], list[str]]` returning `(data, published, notes)`. `published` is the index rows to make images for. `notes` are lines for the summary.
  - `data` shape:
    ```
    {"title": str, "intro": str, "dates": str,
     "chapters": [{"name", "dates", "text", "lead": id}],
     "photos":   [{"id", "ch", "date", "cap", "place", "w", "h", "sub": [str], "x"?, "y"?}],
     "route":    [{"day": "YYYY:MM:DD", "x", "y", "len": float, "ship": bool}],
     "subjects": [str]}
    ```

- [ ] **Step 1: Add place fields to the picker's index.** In `build_index`, add `-Location` and `-Country` to the exiftool call and `"location"` and `"country"` (strings, empty when absent) to each row. Extend the picker's `check()` only if it has a natural place; otherwise leave it.

- [ ] **Step 2: Write the failing tests** in `test_gallery_build.py`, using small hand-made index rows (no files on disk):

```python
def row(id, chapter, date, path=None, lat=None, lon=None, keywords=(), caption="", location="", country=""): ...

class BuildData(unittest.TestCase):
    def test_only_featured_are_published(self): ...        # 3 rows, 2 featured -> 2 photos
    def test_missing_pick_is_skipped_and_noted(self): ...  # "gone.jpg" in picks -> notes has "gone.jpg", no crash
    def test_nothing_featured_stops(self): ...             # raises SystemExit("Nothing is featured yet.")
    def test_chapter_without_featured_is_dropped(self): ...
    def test_lead_falls_back_to_first_featured(self): ...
    def test_madikwe_rounds_to_a_tenth_others_to_a_hundredth(self):
        # Madikwe (26.2326, -24.778) -> x, y == project(26.2, -24.8)
        # South Georgia (-36.3012, -54.3649) -> project(-36.3, -54.36)
    def test_photo_without_position_has_no_x(self): ...    # "x" not in photo; chapter still published
    def test_place_is_location_then_country_else_chapter(self):
        # "St Andrews Bay, South Georgia and the South Sandwich Islands"; neither -> chapter name
    def test_caption_falls_back_to_chapter_and_date(self): ... # "" -> "Ushuaia, 11 November 2026"
    def test_subject_matches_keyword_exactly_ignoring_case(self):
        # {"Icebergs & ice": ["iceberg", "ice"]}: keyword "Sea Ice" does not match; "Ice" does
    def test_subject_needs_three_photographs(self): ...    # 2 matches -> not in data["subjects"], and not in any photo's "sub"
    def test_route_is_one_point_per_day_from_every_indexed_frame(self):
        # unfeatured frames count; point is the mean rounded to 0.1; "len" is cumulative and starts at 0
    def test_route_ship_flag(self):
        # a point is ship=True when its day and the previous point's day are both within SHIP inclusive
    def test_empty_chapter_text_stops(self): ...           # SystemExit naming the chapter
    def test_file_names_are_not_in_the_data(self): ...     # "DSC" not in json.dumps(data)

class Project(unittest.TestCase):
    def test_centre_is_origin(self): ...                   # project(-22, -45) == (0.0, 0.0)
    def test_far_side_is_pinned_to_the_rim(self): ...      # hypot(*project(158, 45)) == approx 1000
```

- [ ] **Step 3: Run them and see them fail.** `... python -W error -m unittest test_gallery_build -v`. Expected: import error for `gallery_build`.

- [ ] **Step 4: Implement `project` and `build_data`.** `project` is the formula in `mock/make_mock.py`. `story` is `{"title", "intro", "dates", "chapters": {name: {"dates", "text"}}}`. Photographs are ordered by the index's `sort` key; chapters by `gallery_picker.TITLES`. Rounding uses the chapter name `"Madikwe"` exactly.

- [ ] **Step 5: Run the tests.** Expected: all pass, no warnings.

---

### Task 2: The images

**Files:**
- Modify: `gallery_build.py`
- Test: `test_gallery_build.py`

**Interfaces:**
- Consumes: `published` rows from `build_data` (`id`, `path`), `gallery_picker.OUTPUTS`.
- Produces: `write_images(published: list[dict], site: Path, outputs: Path) -> tuple[int, int, int]` returning `(written, removed, total_bytes)`. Writes `site/gallery/t/<id>.jpg` (480 px long edge, quality 80) and `site/gallery/v/<id>.jpg` (2000 px, quality 88).
- `COPYRIGHT = "© 2026 Nasir David. All rights reserved."`, `CREATOR = "Nasir David"`.

- [ ] **Step 1: Write the failing tests.** Each makes a 3000×2000 JPEG with Pillow in a temporary folder, writes GPS and a camera serial into it with exiftool, and runs `write_images` into a temporary site folder. Skip the class with a clear message when exiftool is not on `PATH`.

```python
class WriteImages(unittest.TestCase):
    def test_sizes(self): ...                 # v long edge 2000, t long edge 480, both RGB JPEG
    def test_small_original_is_not_enlarged(self): ...  # 1200 px original -> v is 1200 px
    def test_no_gps_or_serial_survives(self): ...       # exiftool -GPSLatitude -SerialNumber on v and t: both absent
    def test_copyright_and_no_training_are_written(self):
        # exiftool -j -Copyright -Creator -XMP-plus:DataMining -n on v:
        # Copyright == COPYRIGHT, Creator == CREATOR,
        # DataMining == "http://ns.useplus.org/ldf/vocab/DMI-PROHIBITED-AIMLTRAINING"
    def test_unfeatured_files_are_removed(self): ...    # a stray gallery/v/aaaaaaaaaaaa.jpg and its t are deleted; removed == 1
    def test_second_run_writes_nothing(self): ...       # written == 0, and both files' mtimes unchanged
    def test_exif_orientation_is_applied(self): ...     # Orientation 6 original -> v is taller than wide
```

- [ ] **Step 2: Run and see them fail.**

- [ ] **Step 3: Implement `write_images`.** Re-encode from pixels as the picker's `resized()` does (`draft`, `exif_transpose`, `convert("RGB")`, `thumbnail`, save to a temporary name then replace). Convert a non-sRGB image through its embedded profile with `ImageCms` to sRGB before saving; with no profile, save as is. Then one exiftool run over all newly written files (`-overwrite_original`, `-Copyright`, `-XMP-dc:Rights`, `-Creator`, `-XMP-plus:DataMining`). Before relying on the data-mining tag, confirm the installed exiftool writes it (`exiftool -XMP-plus:DataMining=DMI-PROHIBITED-AIMLTRAINING` on a scratch file and read it back with `-n`); if the tag name or value differs in this exiftool version, use what it accepts and make the test assert the read-back value. A file already present is left alone. Only files matching `[0-9a-f]{12}.jpg` in `t/` and `v/` are ever removed.

- [ ] **Step 4: Run the tests.** Expected: all pass.

---

### Task 3: The land outline and the command

**Files:**
- Modify: `gallery_build.py`
- Test: `test_gallery_build.py`

**Interfaces:**
- Consumes: `project`, `build_data`, `write_images`.
- Produces:
  - `land_paths(geojson: dict) -> str`: one SVG path string of every kept ring.
  - `main(argv=None) -> int`: the command.
  - Files: `gallery/data.json`, `gallery/land.json` (`{"land": str, "graticule": str}`).

- [ ] **Step 1: Write the failing tests.**

```python
class Land(unittest.TestCase):
    def test_ring_in_the_trip_box_is_kept_and_closed(self): ...   # a 1-degree square at (-36, -54): path starts "M", ends "Z"
    def test_speck_is_dropped(self): ...                          # a 0.01-degree square -> ""
    def test_far_ring_is_coarse(self): ...                        # a 200-point ring at lon 120: fewer than 40 points kept
    def test_real_file_is_under_budget(self): ...                 # skipUnless the vendor file exists: len(land_paths(real)) < 500_000

class Main(unittest.TestCase):                                    # temp library + temp site, patched paths
    def test_writes_data_and_land(self): ...
    def test_second_run_changes_nothing(self): ...                # data.json bytes identical, mtime unchanged
    def test_warns_above_200_mb(self): ...                        # patch write_images to return (1, 0, 201 * 2**20); "200 MB" in output
    def test_init_drafts_story_and_subjects_once(self): ...       # --init writes both; a second --init leaves an edited file alone
    def test_summary_names_counts_per_chapter(self): ...          # "Madikwe 2" in output
```

- [ ] **Step 2: Run and see them fail.**

- [ ] **Step 3: Implement.**
  - `land_paths`: as `mock/make_mock.py`, with the trip box 80°W to 35°E, 75°S to 15°S. Rings touching the box keep a point every 0.06 degree and are dropped under 0.03 degree across; other rings keep one every 0.6 degree and are dropped under 1.5 degrees. Land is drawn filled with no stroke (the source's Antarctica ring has seam edges a stroke would show).
  - Graticule: as the mock, every 15 degrees, near side only.
  - `main`: reads the four library files (running `gallery_picker.build_index()` first so the index is current), calls `build_data`, `write_images`, writes `data.json` and `land.json` only when their bytes differ, prints photographs per chapter, megabytes, files removed and the notes, and warns without stopping above 200 MB. JSON is written with sorted keys and `ensure_ascii=False`.
  - `--init`: writes `story.json` (title "From the bush to the ice", the intro, dates and seven chapter texts from `mock/make_mock.py`'s `TEXT`) and `subjects.json` when absent. Draft `subjects.json` by expanding the mock's `SUBJECTS` substrings into the exact keywords present in `index.json` (for example Penguins becomes every keyword containing "penguin"), dropping weather and light words and `none identified`.
  - The site folder is the script's own folder; the library is `gallery_picker.LIBRARY`.

- [ ] **Step 4: Run the tests.** Expected: all pass.

- [ ] **Step 5: Run it for real.** `... python gallery_build.py --init`, then `... python gallery_build.py`. Expected: a per-chapter count matching the picker's featured counts, `gallery/land.json` under 500 KB, and `du -sh gallery` in line with the printed total. Run it again: "0 written, 0 removed".

---

### Task 4: The page

**Files:**
- Create: `gallery.html`, `gallery/gallery.css`, `gallery/gallery.js`
- Test: no test file; the checks are `node --check` and the driven screenshots in Steps 5 to 7.

**Interfaces:**
- Consumes: `gallery/data.json` and `gallery/land.json` as Task 1 and Task 3 define them; images at `gallery/t/<id>.jpg` and `gallery/v/<id>.jpg`.

Start from `mock/mock_template.html`, which the photographer approved, and change only what follows.

- [ ] **Step 1: Split the mock into the three files.** `gallery.html` takes the site's real `<head>` pattern, header, menu and footer from `index.html` (with `site.css` linked first, then `gallery/gallery.css`), `<meta name="robots" content="noai, noimageai">`, a description, and the title "Gallery: from the bush to the ice". The mock's `:root` colours are deleted in favour of `site.css`'s. Remove the MOCK-UP badge, the sample-frames label and the `?c=`/`?s=` screenshot hook.

- [ ] **Step 2: Load data instead of embedding it.** `gallery.js` fetches both JSON files, builds the land and graticule paths from `land.json`, and takes the title, intro and dates from `data.json`. A failed fetch shows "The gallery could not be loaded." in the story column. Image URLs become `gallery/t/` and `gallery/v/`; every `<img>` gets `width` and `height` from `w` and `h`.

- [ ] **Step 3: Behaviour the mock lacks.**
  - Route: segments whose point has `ship: true` are solid at the mock's width; the others are thinner and dashed. The amber progress line is kept as in the mock.
  - Viewer: shows `place` between the chapter and the date; sets `location.hash` to `#p=<id>` while open and clears it on close; on load, a `#p=<id>` hash scrolls to that photograph's chapter and opens it; an unknown id is ignored. Focus returns to the control that opened it.
  - A merged dot (several photographs at one rounded position) opens the viewer on the first with the whole group as its previous/next list, as the mock does; its `<title>` is "<n> photographs".
  - Lead: `max-height` of the window less the header and chip bar, `object-fit: cover`, so a portrait lead is cropped, not taller than the screen. A chapter with only its lead has no grid element and no button.
  - Minimum map view 90 units (about 570 km); chapter marker on the route at the chapter's last day, as in the mock's latest version.
  - All text from the data (captions, places, chapter text, subject names) is set with `textContent`, never `innerHTML`.
  - Escape in the subject view returns to the journey; the chip bar is a `<nav>` of `<button aria-pressed>`.

- [ ] **Step 4: Narrow layout.** Under 800 px: map strip pinned under the header at 34 vh, story below, two-column grids, chips in one sideways-scrolling row. The shared menu behaves as it does on the other pages.

- [ ] **Step 5: Check the script parses.** `node --check gallery/gallery.js`. Expected: no output.

- [ ] **Step 6: Drive it.** Serve the site folder with `python3 -m http.server 8771 --bind 127.0.0.1` and use `mock/shoot.py` at `1376x1385` and `390x844`. Capture and look at each: the opening; a chapter mid-scroll (route drawn to it, dots present, marker on the route); a subject view; the viewer on a landscape and on a portrait photograph; `gallery.html#p=<a real id>` opening that photograph. Then, with a scratch copy of `data.json` served from a temporary folder, confirm: a caption of `<b>"x"</b> & </script>` appears literally in the viewer and creates no `<b>` element; a chapter holding only its lead shows no grid and no button; a photograph without `x` is in its grid and has no dot. Check the browser console is empty of errors in each run (`Runtime.evaluate` returning collected `window.onerror` messages is enough).

- [ ] **Step 7: Reduced motion.** With `Emulation.setEmulatedMedia` `prefers-reduced-motion: reduce`, the map's view box equals the chapter's target immediately after scrolling and nothing fades in.

---

### Task 5: Join it to the site

**Files:**
- Modify: `index.html`, `features.html`, `ai.html`, `guide.html`, `install.html` (menu), `sitemap.xml`, `llms.txt`
- Modify (Lumen repo): `docs/HANDOFF.md`, `AGENTS.md` Plans list

- [ ] **Step 1: Menu.** Add `<a href="gallery.html">Gallery</a>` after Install in the `<nav aria-label="Pages">` of all five pages and of `gallery.html`, which marks its own link the way the other pages mark theirs.
- [ ] **Step 2: `sitemap.xml` and `llms.txt`.** Add the page, following each file's existing entries. In `llms.txt` describe it as the photographer's photographs, © Nasir David, not covered by the MIT License and not for AI training.
- [ ] **Step 3: Site version.** Bump the "Site version" stamp on every page to today's date with the next suffix, the same on all six.
- [ ] **Step 4: Whole-site check.** With the local server from Task 4, all six pages answer 200, the menu shows the same five links and the GitHub button on each, and `grep -R "http" gallery.html gallery/gallery.js gallery/gallery.css` shows no host other than lumen.contact and the links the other pages' footers already carry.
- [ ] **Step 5: Size and privacy check.** `du -sh gallery`; `exiftool -r -GPSLatitude -SerialNumber -if '$GPSLatitude or $SerialNumber' gallery` prints no file; `grep -c DSC gallery/data.json` is 0.
- [ ] **Step 6: Record it.** In the Lumen repo's `docs/HANDOFF.md`, add what was built, that it is edited in the site's repo and not committed, how to rebuild after new picks (`gallery_build.py`), and what was not checked. Add the spec and this plan to the Plans list in `AGENTS.md`.
- [ ] **Step 7: Stop for the photographer.** Open `http://127.0.0.1:8771/gallery.html` for them. Do not commit or push the site.
