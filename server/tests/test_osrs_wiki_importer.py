from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api.game_ws import GameConnectionManager
from app.api.observer_api import create_observer_app
from app.config import DEFAULT_MAP_PATH, ServerConfig
from app.persistence.db import WorldDatabase
from app.sim.engine import WorldEngine
from app.sim.osrs_wiki import (
    OSRSWikiImporter,
    map_wikitext_to_item,
    map_wikitext_to_npc,
    parse_infoboxes,
)
from app.sim.pixel_art import encode_rgba_png
from app.sim.world_map import WorldMap

_TINY_PNG = encode_rgba_png(2, 2, [[(255, 0, 0, 255), (0, 255, 0, 255)], [(0, 0, 255, 255), (255, 255, 0, 255)]])

_SCIMITAR_WIKITEXT = """
{{Infobox Item
|name = Iron scimitar
|image = [[File:Iron scimitar.png]]
|stackable = No
|value = 112
|examine = A vicious, curved sword.
}}
{{Infobox Bonuses
|astab = 2
|aslash = 10
|acrush = -2
|str = 9
|slot = Weapon
|speed = 4
}}
"""

_LOBSTER_WIKITEXT = """
{{Infobox Item
|name = Lobster
|image = [[File:Lobster.png]]
|stackable = No
|value = 120
|examine = This looks tricky to eat.
}}
Eating a '''lobster''' heals 12 [[Hitpoints]].
"""

_HILL_GIANT_WIKITEXT = """
{{Infobox Monster
|name = Hill Giant
|image = [[File:Hill Giant.png]]
|combat = 28
|hitpoints = 35
|att = 18
|def = 26
|max hit = 4
|attack speed = 6
|aggressive = Yes
|examine = A very large foe.
}}
"""


def test_parse_and_map_osrs_item_and_npc() -> None:
    boxes = parse_infoboxes(_SCIMITAR_WIKITEXT)
    assert "infobox item" in boxes
    assert "infobox bonuses" in boxes

    mapped_weapon = map_wikitext_to_item("Iron scimitar", _SCIMITAR_WIKITEXT)
    wp = mapped_weapon["payload"]
    assert wp["item_id"] == "iron_scimitar"
    assert wp["category"] == "weapon"
    assert wp["equip_slot"] == "weapon"
    assert wp["attack_bonus"] == 10
    assert wp["strength_bonus"] == 9
    assert wp["speed_ticks"] == 4
    assert wp["value"] == 112
    assert mapped_weapon["image_file"] == "Iron scimitar.png"

    mapped_food = map_wikitext_to_item("Lobster", _LOBSTER_WIKITEXT)
    fp = mapped_food["payload"]
    assert fp["item_id"] == "lobster"
    assert fp["category"] == "food"
    assert fp["heal_amount"] == 12

    mapped_npc = map_wikitext_to_npc("Hill Giant", _HILL_GIANT_WIKITEXT)
    np = mapped_npc["payload"]
    assert np["type_id"] == "hill_giant"
    assert np["max_hp"] == 35
    assert np["attack_lvl"] == 18
    assert np["defense_lvl"] == 26
    assert np["max_hit"] == 4
    assert np["aggressive"] is True


@pytest.mark.asyncio
async def test_osrs_wiki_importer_caching_and_observer_api(tmp_path: Path) -> None:
    call_counts = {"opensearch": 0, "revisions": 0, "imageinfo": 0, "png": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".png"):
            call_counts["png"] += 1
            return httpx.Response(200, content=_TINY_PNG, headers={"content-type": "image/png"})
        action = request.url.params.get("action")
        if action == "opensearch":
            call_counts["opensearch"] += 1
            return httpx.Response(
                200,
                json=["iron", ["Iron scimitar", "Iron axe"], ["", ""], ["https://osrs/1", "https://osrs/2"]],
            )
        if action == "query" and request.url.params.get("prop") == "revisions":
            call_counts["revisions"] += 1
            title = request.url.params.get("titles", "")
            content_map = {
                "Iron scimitar": _SCIMITAR_WIKITEXT,
                "Lobster": _LOBSTER_WIKITEXT,
                "Hill Giant": _HILL_GIANT_WIKITEXT,
            }
            if title not in content_map:
                return httpx.Response(200, json={"query": {"pages": [{"title": title, "missing": True}]}})
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": [
                            {
                                "title": title,
                                "revisions": [{"slots": {"main": {"content": content_map[title]}}}],
                            }
                        ]
                    }
                },
            )
        if action == "query" and request.url.params.get("prop") == "imageinfo":
            call_counts["imageinfo"] += 1
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": [
                            {
                                "title": request.url.params.get("titles", ""),
                                "imageinfo": [{"thumburl": "https://oldschool.runescape.wiki/images/mock.png"}],
                            }
                        ]
                    }
                },
            )
        return httpx.Response(404, json={"error": "unexpected"})

    transport = httpx.MockTransport(_handler)
    cache_dir = tmp_path / "osrs_cache"
    importer = OSRSWikiImporter(cache_dir=cache_dir, transport=transport)

    # First preview fetches from mock transport and writes local cache
    p1 = await importer.preview("Iron scimitar", kind="item", fetch_sprite=True)
    assert p1["payload"]["item_id"] == "iron_scimitar"
    assert p1["sprite_data_url"].startswith("data:image/png;base64,")
    assert call_counts["revisions"] == 1
    assert call_counts["png"] == 1

    # Second preview serves both wikitext and PNG icon from local cache (zero extra HTTP calls)
    p2 = await importer.preview("Iron scimitar", kind="item", fetch_sprite=True)
    assert p2["payload"]["item_id"] == "iron_scimitar"
    assert call_counts["revisions"] == 1
    assert call_counts["png"] == 1

    # Now verify end-to-end Observer API routes
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "osrs_test.db",
        llm_provider="mock",
        initial_agent_count=0,
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    engine = WorldEngine(cfg, world_map, db, rng_seed=42)
    await engine.initialize()
    try:
        gm = GameConnectionManager(engine)
        app = create_observer_app(engine, gm, osrs_importer=importer)
        client = TestClient(app)

        r_search = client.get("/observer/api/admin/osrs/search?q=iron")
        assert r_search.status_code == 200
        assert len(r_search.json()["results"]) == 2

        r_prev = client.get("/observer/api/admin/osrs/preview?title=Lobster&kind=item")
        assert r_prev.status_code == 200
        assert r_prev.json()["payload"]["heal_amount"] == 12

        # Batch import 2 items
        r_imp_items = client.post(
            "/observer/api/admin/osrs/import",
            json={"kind": "item", "titles": ["Iron scimitar", "Lobster"], "assign_sprite": True},
        )
        assert r_imp_items.status_code == 200
        imp_data = r_imp_items.json()
        assert imp_data["imported_count"] == 2
        assert imp_data["error_count"] == 0
        assert engine.items.get("iron_scimitar") is not None
        assert engine.items.get("lobster") is not None
        assert "iron_scimitar" in engine.sprite_catalog["items"]
        assert "lobster" in engine.sprite_catalog["items"]

        # Import 1 NPC type
        r_imp_npc = client.post(
            "/observer/api/admin/osrs/import",
            json={"kind": "npc", "title": "Hill Giant", "assign_sprite": True},
        )
        assert r_imp_npc.status_code == 200
        assert r_imp_npc.json()["imported_count"] == 1
        assert "hill_giant" in engine.npc_types.raw_npc_types
        assert "hill_giant" in engine.sprite_catalog["npcs"]
    finally:
        await engine.shutdown()
