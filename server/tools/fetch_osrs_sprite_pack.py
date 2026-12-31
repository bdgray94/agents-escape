#!/usr/bin/env python3
"""
One-command OSRS Wiki Sprite Pack Fetcher for Agent's Escape.

Downloads curated Old School RuneScape Wiki PNG sprites (trees, ore veins, stations,
NPCs, adventurer skins, and optionally starter ground-loot items), caches them locally
under server/data/osrs_cache/, and assigns them directly into the world's sprite catalog.

Examples:
  # Populate Ashbrook's core world assets, NPCs, and adventurer skins into the local SQLite DB:
  python3 server/tools/fetch_osrs_sprite_pack.py

  # Populate everything including all starter ground-loot item icons:
  python3 server/tools/fetch_osrs_sprite_pack.py --pack full

  # Push live into a running Agent's Escape server (updates connected /play and /observer tabs immediately):
  python3 server/tools/fetch_osrs_sprite_pack.py --server-url http://127.0.0.1:8766

  # Preview what would be fetched without writing anything:
  python3 server/tools/fetch_osrs_sprite_pack.py --dry-run
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app.config import DEFAULT_DB_PATH
from app.sim.osrs_wiki import ASHBROOK_SPRITE_PACK, OSRSWikiImporter, list_sprite_pack_specs

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS sprite_assignments (
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    data_url TEXT NOT NULL,
    archetype TEXT NOT NULL DEFAULT '',
    primary_color TEXT NOT NULL DEFAULT '#ef4444',
    secondary_color TEXT NOT NULL DEFAULT '#f59e0b',
    PRIMARY KEY (target_kind, target_id)
);
"""


def _load_existing_from_db(db_path: Path) -> dict[str, set[str]]:
    existing: dict[str, set[str]] = {"asset": set(), "npc": set(), "item": set(), "agent_skin": set()}
    if not db_path.is_file():
        return existing
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(_CREATE_TABLE_SQL)
        for tk, tid in conn.execute("SELECT target_kind, target_id FROM sprite_assignments"):
            existing.setdefault(str(tk), set()).add(str(tid))
    finally:
        conn.close()
    return existing


def _write_entries_to_db(db_path: Path, fetched: list[dict[str, Any]]) -> int:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(_CREATE_TABLE_SQL)
        count = 0
        for entry in fetched:
            if entry.get("status") != "fetched" or not entry.get("data_url"):
                continue
            conn.execute(
                """
                INSERT INTO sprite_assignments (
                    target_kind, target_id, data_url, archetype, primary_color, secondary_color
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(target_kind, target_id) DO UPDATE SET
                    data_url = excluded.data_url,
                    archetype = excluded.archetype,
                    primary_color = excluded.primary_color,
                    secondary_color = excluded.secondary_color
                """,
                (
                    str(entry["target_kind"]),
                    str(entry["target_id"]),
                    str(entry["data_url"]),
                    "osrs_wiki",
                    "#ef4444",
                    "#f59e0b",
                ),
            )
            count += 1
        conn.commit()
        return count
    finally:
        conn.close()


async def _run_against_live_server(args: argparse.Namespace, categories: list[str] | None) -> int:
    import httpx

    base = args.server_url.rstrip("/")
    url = f"{base}/observer/api/admin/osrs/fetch_sprite_pack"
    payload: dict[str, Any] = {
        "pack": args.pack,
        "overwrite": bool(args.overwrite),
        "delay_seconds": float(args.delay),
    }
    if categories:
        payload["categories"] = categories

    print(f"Requesting live sprite pack fetch from {url} ...")
    async with httpx.AsyncClient(timeout=180.0) as client:
        resp = await client.post(url, json=payload)
        if resp.status_code >= 400:
            print(f"Server error ({resp.status_code}): {resp.text}", file=sys.stderr)
            return 1
        data = resp.json()

    if args.json:
        print(json.dumps(data, indent=2))
        return 0

    print(
        f"Live pack '{data.get('pack')}' complete: "
        f"{data.get('assigned_count', 0)} assigned, "
        f"{data.get('skipped_count', 0)} skipped, "
        f"{data.get('failed_count', 0)} failed."
    )
    for item in data.get("assigned", []):
        print(f"  [OK]   {item['target_kind']:10s} {item['target_id']:18s} <- {item.get('source', '')}")
    for item in data.get("failed", []):
        print(f"  [FAIL] {item.get('target_kind', ''):10s} {item.get('target_id', ''):18s} ({item.get('error', '')})")
    return 0


async def _run_local(args: argparse.Namespace, categories: list[str] | None) -> int:
    db_path = Path(args.db) if args.db else DEFAULT_DB_PATH
    cache_dir = Path(args.cache_dir) if args.cache_dir else (db_path.parent / "osrs_cache")
    specs = list_sprite_pack_specs(pack=args.pack, categories=categories)

    if args.dry_run:
        existing = _load_existing_from_db(db_path)
        print(f"Dry run for pack '{args.pack}' ({len(specs)} entries; db={db_path}):")
        for spec in specs:
            tk = spec["target_kind"]
            tid = spec["target_id"]
            already = tid in existing.get(tk, set())
            action = "SKIP (exists)" if (already and not args.overwrite) else "FETCH"
            src = ", ".join(spec.get("file_candidates") or spec.get("wiki_titles") or ())
            print(f"  [{action:13s}] {tk:10s} {tid:18s} ({spec['thumb_width']}px) <- {src}")
        return 0

    existing = _load_existing_from_db(db_path)
    importer = OSRSWikiImporter(cache_dir=cache_dir)
    print(f"Fetching OSRS Wiki sprite pack '{args.pack}' ({len(specs)} entries) -> {db_path} ...")
    entries = await importer.fetch_sprite_pack(
        pack=args.pack,
        categories=categories,
        existing_by_kind=existing,
        overwrite=bool(args.overwrite),
        delay_seconds=float(args.delay),
    )

    assigned_count = _write_entries_to_db(db_path, entries)
    skipped = [e for e in entries if e.get("status") == "skipped"]
    failed = [e for e in entries if e.get("status") == "failed"]

    if args.json:
        summary = {
            "pack": args.pack,
            "db": str(db_path),
            "assigned_count": assigned_count,
            "skipped_count": len(skipped),
            "failed_count": len(failed),
            "assigned": [
                {k: e[k] for k in ("target_kind", "target_id", "label", "source") if k in e}
                for e in entries
                if e.get("status") == "fetched"
            ],
            "failed": failed,
        }
        print(json.dumps(summary, indent=2))
        return 0

    for entry in entries:
        st = entry.get("status")
        if st == "fetched":
            print(f"  [OK]   {entry['target_kind']:10s} {entry['target_id']:18s} <- {entry.get('source', '')}")
        elif st == "skipped":
            print(f"  [SKIP] {entry['target_kind']:10s} {entry['target_id']:18s} (already assigned)")
        else:
            print(f"  [FAIL] {entry['target_kind']:10s} {entry['target_id']:18s} ({entry.get('error', '')})")

    print(
        f"\nDone! {assigned_count} assigned, {len(skipped)} skipped, {len(failed)} failed. "
        f"Restart the server (or pass --server-url http://127.0.0.1:8766 when running) to push live."
    )
    return 0


def main() -> int:
    valid_cats = ", ".join(ASHBROOK_SPRITE_PACK.keys())
    parser = argparse.ArgumentParser(
        description="Fetch a curated OSRS Wiki PNG sprite pack into Agent's Escape."
    )
    parser.add_argument(
        "--pack",
        choices=("ashbrook_core", "ashbrook_full", "core", "full"),
        default="ashbrook_core",
        help="Sprite pack preset: core (world assets, NPCs, skins) or full (+ starter items).",
    )
    parser.add_argument(
        "--categories",
        default="",
        help=f"Optional comma-separated subset of categories ({valid_cats}). Overrides --pack.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite sprites that are already assigned in sprite_assignments.",
    )
    parser.add_argument(
        "--server-url",
        default="",
        help="Optional running Observer API base URL (e.g. http://127.0.0.1:8766) to update live clients immediately.",
    )
    parser.add_argument(
        "--db",
        default="",
        help=f"Path to SQLite world database (default: {DEFAULT_DB_PATH}).",
    )
    parser.add_argument(
        "--cache-dir",
        default="",
        help="Local OSRS Wiki cache directory (default: <db-dir>/osrs_cache).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.12,
        help="Polite delay in seconds between wiki requests (default: 0.12).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what sprites would be fetched without making network calls or DB writes.",
    )
    parser.add_argument("--json", action="store_true", help="Output summary as JSON.")
    args = parser.parse_args()

    categories = [c.strip().lower() for c in args.categories.split(",") if c.strip()] or None
    if args.server_url:
        return asyncio.run(_run_against_live_server(args, categories))
    return asyncio.run(_run_local(args, categories))


if __name__ == "__main__":
    raise SystemExit(main())
