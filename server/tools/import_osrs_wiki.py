#!/usr/bin/env python3
"""
CLI tool to search, preview, or import OSRS items and NPCs from the Old School RuneScape Wiki
into Agent's Escape (with local caching under server/data/osrs_cache/).

Examples:
  # Preview an item mapped to Agent's Escape JSON:
  python3 server/tools/import_osrs_wiki.py --kind item "Iron scimitar" "Lobster"

  # Preview a monster mapped to Agent's Escape NPC type JSON:
  python3 server/tools/import_osrs_wiki.py --kind npc "Hill Giant" "Lesser demon"

  # Write imported items directly into shared/world_data/items.json:
  python3 server/tools/import_osrs_wiki.py --kind item --write-json "Iron scimitar" "Lobster" "Mithril axe"
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app.config import DEFAULT_DB_PATH, DEFAULT_ITEMS_PATH
from app.sim.osrs_wiki import OSRSWikiImporter


async def _run(args: argparse.Namespace) -> int:
    cache_dir = Path(args.cache_dir) if args.cache_dir else (DEFAULT_DB_PATH.parent / "osrs_cache")
    importer = OSRSWikiImporter(cache_dir=cache_dir)

    if args.search:
        hits = await importer.search(args.search, limit=args.limit)
        print(json.dumps(hits, indent=2))
        return 0

    titles: list[str] = list(args.titles or [])
    if args.file:
        for line in Path(args.file).read_text(encoding="utf-8").splitlines():
            for part in line.split(","):
                p = part.strip()
                if p and not p.startswith("#"):
                    titles.append(p)

    if not titles:
        print("Provide one or more OSRS Wiki titles, --file, or --search.", file=sys.stderr)
        return 2

    results = await importer.preview_batch(
        titles,
        kind=args.kind,
        fetch_sprite=not args.no_sprite,
        delay_seconds=args.delay,
    )

    if args.write_json:
        if args.kind != "item":
            print("--write-json currently supports --kind item (use the Observer API/UI to register NPC types live).", file=sys.stderr)
            return 2
        items_path = Path(args.items_path) if args.items_path else DEFAULT_ITEMS_PATH
        raw_doc = json.loads(items_path.read_text(encoding="utf-8"))
        items_map = raw_doc.setdefault("items", {})
        added = 0
        for res in results:
            if not res.get("ok"):
                print(f"[ERROR] {res.get('query')}: {res.get('error')}", file=sys.stderr)
                continue
            payload = dict(res["payload"])
            item_id = str(payload.pop("item_id"))
            items_map[item_id] = payload
            added += 1
            print(f"[OK] {item_id} ({payload['name']}) — sprite={'yes' if res.get('sprite_data_url') else 'no'}")
        items_path.write_text(json.dumps(raw_doc, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote {added} item(s) to {items_path}")
        return 0

    # Pretty-print previews without giant base64 strings unless --include-data-url is passed
    printable = []
    for res in results:
        entry = dict(res)
        if not args.include_data_url and entry.get("sprite_data_url"):
            entry["sprite_data_url"] = f"<png data url: {len(entry['sprite_data_url'])} chars>"
        printable.append(entry)
    print(json.dumps(printable, indent=2))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Import OSRS items and NPCs from the OSRS Wiki API.")
    parser.add_argument("titles", nargs="*", help="OSRS Wiki page titles (e.g. 'Iron scimitar' 'Lobster')")
    parser.add_argument("--kind", choices=["item", "npc", "resource"], default="item", help="Entity type to map to")
    parser.add_argument("--search", help="Search the OSRS Wiki and print matching page titles")
    parser.add_argument("--limit", type=int, default=12, help="Search result limit")
    parser.add_argument("--file", help="Path to a text file with comma/newline-separated titles")
    parser.add_argument("--write-json", action="store_true", help="Merge imported items into shared/world_data/items.json")
    parser.add_argument("--items-path", help="Override path to items.json when using --write-json")
    parser.add_argument("--cache-dir", help="Override local cache directory (default: server/data/osrs_cache)")
    parser.add_argument("--no-sprite", action="store_true", help="Skip downloading PNG icons")
    parser.add_argument("--include-data-url", action="store_true", help="Print full base64 PNG data URLs in preview output")
    parser.add_argument("--delay", type=float, default=0.15, help="Polite delay (seconds) between batch requests")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()
