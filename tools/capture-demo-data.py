#!/usr/bin/env python3
"""Capture browse data from the running MA / Beotone source services.

Companion to tools/gen-demo-data.py, which *synthesises* demo content for the
sources upstream ships. Music Assistant and Beotone browse a real library, and
their arc lists only exercise the interesting code paths (Discover headers,
cover-less albums, three-level genres) when the data has the same shape and
messiness as the device's. So this tool dumps the real thing instead:

    python3 tools/capture-demo-data.py               # both sources
    python3 tools/capture-demo-data.py --source ma   # just one

Output is one file per source in web/json/demo/, keyed by browse path — the
shape web/js/demo-backend.js expects for a `/browse?path=` endpoint:

    { "": {...root level...}, "artists": {...}, "artists/1678": {...} }

Run it on the device (or anywhere the services are reachable via --host). A
service that is down is skipped with a warning, leaving any existing file
alone; the checked-in beotone file is hand-written for exactly that reason and
gets replaced the first time this runs with beo-source-beotone up.

Images keep their real URLs. They point at the providers' CDNs, which is what
the device renders too — the demo is for developing the UI, not for running
offline.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "web" / "json" / "demo"

SOURCES = {
    "ma": {"port": 8780, "file": "music_assistant_browse.json"},
    "beotone": {"port": 8783, "file": "beotone_browse.json"},
}

# Enough rows to fill several screens of arc list without committing an entire
# library, and enough drill-downs to reach a track list from the root.
MAX_ITEMS = 40
MAX_DRILL = 6      # sub-levels captured per category
MAX_DEPTH = 3      # root -> category -> item -> item's children


def fetch(host: str, port: int, path: str, timeout: float) -> dict | None:
    url = f"http://{host}:{port}/browse?path={urllib.parse.quote(path)}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.load(resp)
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        print(f"  ! {path or '(root)'}: {exc}", file=sys.stderr)
        return None


def capture(host: str, port: int, timeout: float) -> dict[str, dict]:
    """Walk the browse tree breadth-first, trimming each level."""
    levels: dict[str, dict] = {}
    queue: list[tuple[str, int]] = [("", 0)]

    while queue:
        path, depth = queue.pop(0)
        if path in levels:
            continue
        level = fetch(host, port, path, timeout)
        if level is None:
            continue
        items = level.get("items", [])
        level["items"] = items[:MAX_ITEMS]
        levels[path] = level
        print(f"  {path or '(root)':<28} {len(level['items']):>3} items")

        if depth >= MAX_DEPTH:
            continue
        # Only containers drill in; tracks are leaves. Header rows carry no
        # path at all, so the `child` guard also filters those out.
        drilled = 0
        for item in level["items"]:
            child = item.get("path")
            if not child or item.get("type") != "category":
                continue
            if child in levels:
                continue
            queue.append((child, depth + 1))
            drilled += 1
            if drilled >= (MAX_DRILL if depth else len(level["items"])):
                break

    return levels


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="localhost", help="host running the services")
    ap.add_argument("--source", choices=sorted(SOURCES), action="append",
                    help="capture only this source (repeatable)")
    ap.add_argument("--timeout", type=float, default=15.0)
    args = ap.parse_args()

    wanted = args.source or sorted(SOURCES)
    OUT.mkdir(parents=True, exist_ok=True)
    captured = 0

    for name in wanted:
        spec = SOURCES[name]
        print(f"{name} (:{spec['port']})")
        levels = capture(args.host, spec["port"], args.timeout)
        if not levels:
            print(f"  skipped — nothing answered on :{spec['port']}\n", file=sys.stderr)
            continue
        dest = OUT / spec["file"]
        dest.write_text(json.dumps(levels, indent=1, ensure_ascii=False) + "\n")
        print(f"  → {dest.relative_to(OUT.parents[2])} "
              f"({dest.stat().st_size / 1024:.1f} KB, {len(levels)} levels)\n")
        captured += 1

    return 0 if captured else 1


if __name__ == "__main__":
    sys.exit(main())
