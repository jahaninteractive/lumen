# Gallery: the journey page

Date: 2026-11-25. Status: approved by the photographer, 2026-11-25.

## Intent

The website gets a gallery page that takes a visitor through the photographer's five weeks of travel (16 October to 17 November 2026) as a story they follow, not a folder of files they sort through. The photographs were all processed in Lumen, so the page is also the proof of what Lumen produces: its exports, its captions, its keywords and its GPS positions drive everything on the page.

The photographer's words: "make it look good and interact for the user to follow to bring them into the story of the travel", with tags and a map as the way to find things ("click on element and show all elephant photos on the map, same with iceberg, people") "instead of just files in libraries where I have to do the sorting".

## What exists today

- **The exports.** `<library>/outputs/jpeg/` holds full-size JPEGs in `Oct-*` and `Nov-*` folders plus loose files. `old/` and `Sep-*` are excluded by the photographer's decision. That is 1,744 photographs after dropping duplicate exports. 136 have no GPS and about 130 have no keywords.
- **The picker.** `gallery_picker.py` in the site's repo (`~/Developer/lumen-site`, ignored by Git) indexes those files with exiftool into `<library>/gallery/index.json`, makes 480 px thumbnails and 2000 px views, and serves a local page where the photographer marks photographs **featured** and one **lead** per chapter. Picks are saved to `<library>/gallery/picks.json` as `{"featured": [path, ...], "lead": {chapter: path}}`, paths relative to `outputs/`.
- **Chapters.** The picker assigns each photograph to a chapter by capture date (`CHAPTERS` in the picker): Madikwe (561), South Atlantic crossing (173), South Georgia (366), Antarctic Peninsula (400), Ushuaia (133), Buenos Aires (89), Santiago (22).
- **The site.** Five static pages sharing `site.css` (charcoal `#13171c`, amber `#f5ad42`, cyan `#55c7d7`) and one four-link menu, deployed from the site's Git repo to lumen.contact. No build step, no scripts from other hosts. The footer carries "Photographs © Nasir David" and a "Site version" stamp bumped on every change.
- **Map data.** `vendor/data/map/ne_10m_land.geojson` (Natural Earth, public domain) is already on this Mac.

## Goals

1. A visitor who knows nothing can scroll from the first chapter to the last and feel the trip: where it went, in what order, what was seen.
2. A visitor who cares about one thing (albatrosses, icebergs, lions) can pick it and see every published photograph of it, and where each was taken.
3. The photographer does no sorting beyond marking featured and lead frames in the picker and editing a few lines of chapter text.
4. Republishing after more picks is one command and a commit.

## Non-goals

- No visitor accounts, comments, downloads, print sales or search box.
- No editing of tags or captions on the site; they come from the exports.
- The gallery is not a Lumen feature. Nothing changes in the `lumen` package, and Lumen's own server gains no routes.

## Anti-goals

- **No original or full-size file leaves the Mac.** The site holds only resized copies.
- **No exact wildlife positions.** A published coordinate must not lead anyone to an animal in a reserve.
- **No request to any other host** from the page: no map tiles, fonts, analytics or script libraries.
- **No wall of near-identical frames.** The exports include long runs of the same zebra or the same albatross; publishing them all would bury the story.

## Constraints

- The photographer's connection is about 400 KB/s. Every megabyte published is uploaded over it.
- The site's repo is 21 MB today and deploys from Git, so the gallery's images must stay small enough to live in it.
- Static files only. Pillow and exiftool are available for the build; the published page uses no library.
- Accessible in the same way as the rest of the site: native controls, keyboard reachable, visible focus, alt text, and `prefers-reduced-motion` honoured.
- No visible watermark. Published images carry a copyright notice and a no-AI-training request in their metadata (decided 2026-11-23).

## Approaches

**A. Publish only the featured photographs (chosen).** The picker's featured mark is the one dial: featured photographs are published, the rest are not. About 100 to 200 photographs at 2000 px is 70 to 130 MB, which fits in the site's repo and uploads in a few minutes. The tag chips and the map then work over a set where every frame was chosen. Cost: "show all elephant photos" means all the *published* ones, not all 42 on disk.

**B. Publish all 1,744.** Every tag is complete, but it is about 1.2 GB (roughly 50 minutes of upload, and too large for the Git repo, so the images would need separate storage and a second deploy path), and the visitor meets forty near-identical frames in a row. Works against the story.

**C. Featured at 2000 px, everything else as thumbnails only.** Complete tags at about 50 MB extra, but a grid of photographs that will not open is a dead end for the visitor.

The photographer confirmed A on 2026-11-25 ("lets just use featured as there will be plenty of photos"). If they want more of a subject shown, they feature more of it in the picker.

## The page

One new page, `gallery.html`, added to the shared menu as a fifth link ("Gallery").

### Layout

Wide screens: a map fixed on the left (about 40% of the width), the story scrolling on the right, and a bar of subject chips fixed along the bottom.

```
┌──────────────────────────┬─────────────────────────────┐
│  MAP (stays put)         │  3 · South Georgia          │
│                          │  2–3 November               │
│   Africa ●━━━━━━━┓       │  ┌───────────────────────┐  │
│                  ┃       │  │   lead photograph     │  │
│      Tristan ●━━━┛       │  └───────────────────────┘  │
│        ┃                 │  A few lines of text.       │
│   S. Georgia ◉           │  ┌─────┐┌─────┐┌─────┐      │
│                          │  └─────┘└─────┘└─────┘      │
├──────────────────────────┴─────────────────────────────┤
│ Penguins · Albatrosses · Icebergs · Lions · People  …  │
└────────────────────────────────────────────────────────┘
```

Narrow screens (under about 800 px): the map becomes a strip pinned to the top, about a third of the screen high; the story scrolls beneath it; the chips become one sideways-scrolling row.

### The story

- An opening screen: the title, the dates, one line of introduction, and the whole route on the map.
- Then one section per chapter, in date order. Each has its number and name, its dates, the lead photograph at full column width, the chapter's text, and its featured photographs as a grid in capture order. A chapter with more than 12 featured shows the first 12 and a "Show all <n>" button that expands the grid in place.
- A chapter with no featured photographs is left out of the page and the route simply passes through it. A chapter with featured photographs but no lead uses its first featured photograph as the lead.
- The page ends with the copyright line and a link to how the gallery was made (the features page).

### The map

- Drawn by the page itself as SVG from one small land-outline file, in an orthographic (globe) projection centred on the South Atlantic, so southern Africa, Antarctica and South America all show. Land is graphite on charcoal; no labels except the chapter names.
- **The route** is a line through the chapters' positions in date order. As a chapter scrolls into view the line draws up to it in amber, the chapter's marker becomes the active one, and the map eases to frame that chapter's photographs (the whole ocean for the crossing, a few kilometres for a landing). With reduced motion set, the map jumps without easing and the line appears without drawing.
- **Dots**: each published photograph with a position is a cyan dot, shown for the active chapter. Dots at the same rounded position merge into one dot with a count.
- Clicking a chapter marker scrolls to that chapter. Clicking a dot opens its photograph, or for a merged dot the grid of those photographs.
- The legs off the ship (Madikwe to the first day at sea; Ushuaia to Buenos Aires to Santiago) are drawn as a thinner dashed line, so the sea voyage reads as the heart of it. The flight into Africa is not shown.
- **Where the route comes from.** Nothing is hand-kept. The build takes every indexed photograph with a position (featured or not), averages them per capture day, rounds each day's point to 0.1 degree and writes the points in date order to `data.json`. The line is solid between consecutive days from 25 October to 11 November (the ship) and dashed elsewhere. Tristan da Cunha is therefore a bend in the line on 29 October, not a chapter or a label.
- **Framing.** A chapter's view is the box around its published dots, padded, and never closer than about 570 km across (300 km was tried in the mock-up and left South Georgia floating in empty sea); a chapter's marker sits on the route at the chapter's last day. The crossing's box is the ocean it spans. At that scale a dot rounded to a kilometre cannot be told from its true place, and the land outline does not need bay-level detail.

### Subjects

- The chip bar lists a hand-kept set of subjects, each mapping to a list of the exports' keywords (for example Penguins: `gentoo penguin`, `king penguin`, `adelie penguin`, `chinstrap penguin`, `emperor penguin`, `penguin`). Weather and light keywords (`overcast`, `wind`, `golden hour`) and `none identified` never become chips. A chip is shown only when at least 3 published photographs match, with its count.
- Choosing a chip switches the right-hand side from the story to a **subject view**: the chip's name, its count, and a grid of every published match in date order under small chapter headings. The map shows the whole route with those photographs' dots lit. "Back to the journey" (and Escape) returns to the story at the chapter the visitor left.
- One chip at a time. The mapping lives in `<library>/gallery/subjects.json`, drafted by the builder from the keyword counts and edited by the photographer.

### One photograph

- Any thumbnail opens a viewer (a native `<dialog>`): the 2000 px image, its caption, place name, date, and previous/next within whatever grid it was opened from (a chapter, a subject, a merged dot). Arrow keys step, Escape closes, focus returns to the thumbnail.
- The address gains `#p=<id>` so a photograph can be linked; opening such a link shows the photograph over its chapter.

## The data and the build

One script, `gallery_build.py`, beside the picker in the site's repo and sharing its indexing code. It reads `index.json`, `picks.json`, `subjects.json` and `story.json` from `<library>/gallery/` and writes into the site's repo:

| Written | What it is |
|---|---|
| `gallery.html` | The page, from a template in the script's folder |
| `gallery/data.json` | Chapters (name, dates, text, lead, centre) and published photographs (id, chapter, date, rounded position, caption, subjects, width, height) |
| `gallery/land.json` | The land outline, clipped to the box the trip covers (about 80°W to 35°E, 75°S to 15°S) and simplified to suit a 570 km view, target under 500 KB |
| `gallery/t/<id>.jpg` | 480 px thumbnails |
| `gallery/v/<id>.jpg` | 2000 px views, quality 88, sRGB |

Rules:

- **Only featured photographs are written.** A photograph un-featured since the last build has its two files removed.
- **Images are re-encoded from pixels**, so no EXIF, GPS, serial number or MakerNote survives. The build then writes, with exiftool, the copyright notice ("© 2026 Nasir David. All rights reserved."), the creator, and the IPTC/PLUS data-mining property set to prohibit AI and machine-learning training. `gallery.html` carries the matching `noai, noimageai` robots meta tag.
- **Positions are rounded** before they are written to `data.json`: to 0.1 degree (about 11 km) for the Madikwe chapter, to 0.01 degree (about 1 km) elsewhere. The exact position is never published.
- **Photographs with no position** appear in the story and subject grids but have no dot.
- **Captions** are the exports' IPTC captions, used as the viewer text and as alt text. A photograph with none uses "<chapter>, <date>".
- **Place names** are the exports' own `Location` and `Country` tags (for example "St Andrews Bay, South Georgia and the South Sandwich Islands"); the picker's index gains those two fields. Madikwe's is "Madikwe Game Reserve", which is as coarse as its rounding. A photograph with neither shows its chapter name.
- **Captions are trusted as written.** The photographer sees each one in the picker's viewer when featuring the frame; the build does not rewrite them.
- **Size.** The build prints the total it will publish and warns, without stopping, above 200 MB.
- **Where the tools live.** `gallery_build.py` and its page template sit beside the picker in the site's repo and are ignored by Git, as `make_placeholders.py` already is, because the site deploys from the repo's root and a committed script would be served. Only their output is committed. The build can only run on the Mac that holds the library anyway.
- **File names are not published.** The id is the picker's 12-character hash.
- `story.json` holds, per chapter, the display name, the date line and the text. The builder drafts it from the captions and places; the photographer rewrites it. The build refuses to run while any published chapter's text is empty.
- The build is repeatable: run twice with no changes, it writes nothing new.
- The script prints what it will publish (photographs per chapter, total megabytes) and what it removed. It never commits or pushes; publishing stays the photographer's `git push`.

The site's `sitemap.xml`, `llms.txt`, menu on all pages and the "Site version" stamp are updated by hand once, when the page first ships.

## Decided by the photographer

- A story of the travel that the visitor follows, interactive, good-looking.
- Only featured photographs are published (Approach A).
- The look and behaviour of the mock-up (`<library>/gallery/mockup.html`, made 2026-11-25) is the reference: "good well done".
- Tags and a map as the way to browse, in place of folders.
- Featured and lead frames marked by the photographer in the picker.
- `old/` and the September folders are excluded.
- No visible watermark; copyright and no-AI-training in the metadata; about 2000 px (2026-11-23).

## The builder's calls (to check)

- The 12-photograph fold per chapter.
- The coordinate rounding, and the coarser rounding for Madikwe.
- A globe projection, and the page drawing its own map with no tile service.
- One subject at a time, and subjects as a hand-kept mapping.
- The page name `gallery.html` and the menu label "Gallery".
- Cape Town has no chapter, because its photographs were all in `old/` (the picker still lists the name; a chapter with no photographs is dropped).
- The route is worked out from the photographs' positions, one point per day, not hand-drawn.
- The map never zooms closer than about 570 km across.
- The build and picker scripts stay out of Git; only the page, data and images are committed.
- Captions are published as Lumen wrote them.

## Left to the builder

- The exact look: type sizes, spacing, the easing of the map, how the route line draws. A first build is shown to the photographer at their window size (about 1376 by 1385) before anything is published.
- How the land outline is simplified.
- How the page's script is organised, and its checks.
- The first draft of `subjects.json` and `story.json`.
