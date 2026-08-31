# Visual Reference Portfolio

A static gallery for collecting visual references, tagging them, and writing like/dislike notes in the browser. No build step, no server, no account.

This repo ships with a **tactical HUD** dataset (58 in-game stills from grid tactics, space/ship games, and RTS) as a worked example. The viewer and the agent recipe are topic-agnostic.

## Use it

1. Clone or download.
2. Open `index.html` in a browser (double-click, or VS Code / Cursor Live Preview).
3. Filter by cluster, click a still to enlarge, like/dislike, type notes.
4. **Export notes JSON** or **MD** when you want them out of the browser. Notes live in `localStorage` under the key in `catalog.json` → `meta.storageKey`.

GitHub Pages works too: Settings → Pages → deploy from `main` / root. The site is the folder as-is.

## What’s in here

| Path | What |
| --- | --- |
| `index.html` | Viewer |
| `catalog.json` | Source of truth: meta, clusters, items |
| `catalog.js` | Generated from the JSON (the page loads this) |
| `build.py` | Regenerates `catalog.js` after you edit the JSON |
| `images/` | One still per item |
| `AGENTS.md` | Instructions for an AI agent (or a human) to retarget this to a new topic |
| `ATTRIBUTION.md` | Per-still source URLs |
| `examples/tactical-hud-brief.md` | Example write-up produced from *this* dataset |

## Adapt it to another topic

Short version:

1. Change `catalog.json` `meta` (title, subtitle, **new `storageKey`** so notes don’t collide).
2. Replace `clusters` and `items`.
3. Drop new images in `images/` (`NN_slug.jpg`).
4. Run `python3 build.py`.
5. Rewrite `ATTRIBUTION.md`.

The item schema is small:

```json
{
  "id": "01",
  "file": "01_example.jpg",
  "title": "Display name",
  "game": "optional alias of title",
  "year": 2024,
  "camera": "top-down 2D",
  "cluster": "space",
  "cluster_label": "Space & ships",
  "tags": ["weapon groups", "reticle"],
  "why": "One sentence on what this still is doing.",
  "source_url": "https://…/the-image.jpg",
  "source_page": "https://…/the-page"
}
```

`AGENTS.md` is the full recipe: how to collect stills, what to reject, how not to wreck Git history.

## Screenshot copyright

**The HTML/CSS/JS and docs are MIT.** The stills are not. Each image remains copyright of its publisher / screenshot author. They are here as a compact research set for criticism and study of interface design. That is not a license to reuse them in a shipped game, a store page, or a commercial asset pack.

If you are a rights holder and want a still removed, open an issue or email the maintainer — it will come down.

If you fork this for a new topic, **do not copy this `images/` folder unless your use is also commentary/research.** Collect your own stills and keep `source_url` / `source_page` on every item. Prefer official press / store screenshots over rips of the running game.

## License

[MIT](LICENSE) for viewer code, `build.py`, and markdown. Screenshots: all rights reserved by their respective owners.
