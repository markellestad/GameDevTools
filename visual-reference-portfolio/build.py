#!/usr/bin/env python3
"""Rebuild catalog.js from catalog.json. Run after you edit the catalog."""
from pathlib import Path
import json

root = Path(__file__).resolve().parent
cat = json.loads((root / "catalog.json").read_text(encoding="utf-8"))
js = (
    "window.PORTFOLIO_META = "
    + json.dumps(cat["meta"], ensure_ascii=False)
    + ";\nwindow.PORTFOLIO_CLUSTERS = "
    + json.dumps(cat["clusters"], ensure_ascii=False)
    + ";\nwindow.PORTFOLIO = "
    + json.dumps(cat["items"], ensure_ascii=False)
    + ";\n"
)
(root / "catalog.js").write_text(js, encoding="utf-8")
print(f"Wrote catalog.js ({len(cat['items'])} items)")
