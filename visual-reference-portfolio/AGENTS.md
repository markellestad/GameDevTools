# Agent recipe: fill or retarget this portfolio

Use this file when a human asks you to build, expand, or retarget a visual-reference gallery like this repo. Do the work in the repo. Do not invent stills.

## Goal

A folder someone can open with `index.html` (or GitHub Pages) containing:

- 30–80 **unique** examples (one still each unless they asked for variants)
- `catalog.json` + regenerated `catalog.js`
- `images/` files that actually match the catalog
- Updated `ATTRIBUTION.md`
- A new `meta.storageKey` if the topic changed

## Catalog contract

`catalog.json` shape:

```json
{
  "meta": {
    "title": "…",
    "subtitle": "…",
    "storageKey": "visual-ref-<topic>-v1",
    "searchPlaceholder": "Search title, tag…",
    "exportStem": "portfolio-notes",
    "footer": "Viewer code is MIT. Screenshots remain © their publishers."
  },
  "clusters": [
    {"id": "all", "label": "All"},
    {"id": "slug", "label": "Human label"}
  ],
  "items": []
}
```

Each item **must** have: `id`, `file`, `title` (or `game`), `cluster`, `cluster_label`, `tags` (array), `why` (one sentence), `source_url`, `source_page`.

Optional: `year`, `camera`.

After every catalog edit run:

```bash
python3 build.py
```

Never hand-edit `catalog.js`.

## Collecting stills

1. **One unique subject per file.** A game, a product, a poster, a building — whatever the topic is. Do not duplicate.
2. **The thing being studied must be visible.** For UI: HUD on, not a cinematic. For art: the actual layout, not a logo. Reject key art, store capsules, trailers, and mockups unless the human asked for those.
3. **Prefer official sources:** Steam store screenshot CDN, publisher press kits, Wikipedia/Wikimedia (note the page), official docs. Record both the image URL and the page URL.
4. **Download the real file.** `images/NN_slug.jpg` (zero-padded id). Verify it opens, is >20KB, and is actually that subject. Replace failures; do not leave broken files.
5. **Cap long edge ~1600px, JPEG quality ~80** so GitHub stays small. Do not commit 4K PNGs.
6. **Cast a wide net:** different eras, densities, and both celebrated and messy examples. Note gaps in the PR/commit message instead of padding with junk.

## What you must not do

- Do not scrape login-walled, paywalled, or ripped gameplay captures when an official still exists.
- Do not claim the screenshots are MIT or free to ship in a game.
- Do not change `meta.storageKey` on an existing topic (that wipes people’s local notes). **Do** change it when the topic is new.
- Do not mix two topics in one catalog.
- Do not write a “why” that is marketing copy. Describe what the still is *doing*.

## Suggested cluster split

Pick 2–4 clusters that match the topic (not these unless you are still on HUDs):

- HUD example: `grid` / `space` / `rts`
- Other topics: by era, by platform, by layout pattern, by camera

Always keep `{id:"all", label:"All"}` first in `clusters`.

## ATTRIBUTION.md

Rebuild it from the catalog: one line per item, `title — source_page`. No orphan images, no catalog rows without a file.

## Optional brief

If the human wants a write-up after the gallery exists, put it in `examples/<topic>-brief.md`. Keep it under ~900 words. Cite real sources for UX claims. Do not invent quotes or numbers.

## Done when

- `python3 build.py` has been run
- `index.html` shows every item
- Image count == item count
- `ATTRIBUTION.md` matches
- README still describes the *current* topic in the first paragraph
