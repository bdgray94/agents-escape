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

    # Regression: 'forest' / 'more' in Oak tree intro must NOT trigger 'ore' / mining!
    from app.sim.osrs_wiki import map_wikitext_to_resource

    oak_wikitext = """
    {{Infobox Scenery
    |name = Oak
    |image = [[File:Oak.png]]
    |examine = A beautiful old oak.
    }}
    An '''Oak tree''' is found in many forests and gives more logs than a regular tree.
    Cutting it requires level 15 [[Woodcutting]] and grants 37.5 Woodcutting experience.
    """
    mapped_oak = map_wikitext_to_resource("Oak tree", oak_wikitext)
    op = mapped_oak["payload"]
    assert op["asset_category"] == "tree"
    assert op["skill"] == "woodcutting"
    assert op["tool_tag"] == "axe"
    assert op["req_level"] == 15
    assert op["yield_item"] == "oak_logs"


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


_ADAMANT_ROCK_WIKITEXT = """
{{Infobox Rock
|name = Adamantite rocks
|image = [[File:Adamantite rocks.png]]
|level = 70
|exp = 95
|respawn = 120
|examine = This rock contains adamantite.
}}
Mining '''adamantite rocks''' requires level 70 [[Mining]] and yields [[Adamantite ore]].
"""

_ADAMANT_ORE_WIKITEXT = """
{{Infobox Item
|name = Adamantite ore
|image = [[File:Adamantite ore.png]]
|stackable = No
|value = 400
|examine = This needs refining.
}}
"""

_BLACK_DRAGON_WIKITEXT = """
{{Infobox Monster
|name = Black dragon
|image = [[File:Black dragon.png]]
|combat = 227
|hitpoints = 190
|att = 200
|def = 200
|max hit = 21
|attack speed = 6
|aggressive = Yes
|examine = A fierce black dragon.
}}
{{DropsLine|name=Dragon bones|quantity=1|rarity=Always}}
{{DropsLine|name=Black dragonhide|quantity=1|rarity=Always}}
{{DropsLine|name=Coins|quantity=196|rarity=Common}}
{{DropsLine|name=Clue scroll (hard)|quantity=1|rarity=1/128}}
"""

_DRAGON_BONES_WIKITEXT = """
{{Infobox Item
|name = Dragon bones
|image = [[File:Dragon bones.png]]
|stackable = No
|value = 150
|examine = These are the remains of a mighty dragon.
}}
"""

_BLACK_DHIDE_WIKITEXT = """
{{Infobox Item
|name = Black dragonhide
|image = [[File:Black dragonhide.png]]
|stackable = No
|value = 300
|examine = The scaly rough hide from a black dragon.
}}
"""


@pytest.mark.asyncio
async def test_resource_and_monster_auto_dependency_import_and_progression_horizon(
    tmp_path: Path,
) -> None:
    from app.agents.context_builder import FORBIDDEN_META_TERMS
    from app.agents.manager import AgentManager
    from app.llm.provider import HeuristicMockLLMProvider

    pages = {
        "Adamantite rocks": _ADAMANT_ROCK_WIKITEXT,
        "Adamantite ore": _ADAMANT_ORE_WIKITEXT,
        "Black dragon": _BLACK_DRAGON_WIKITEXT,
        "Dragon bones": _DRAGON_BONES_WIKITEXT,
        "Black dragonhide": _BLACK_DHIDE_WIKITEXT,
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".png"):
            return httpx.Response(200, content=_TINY_PNG, headers={"content-type": "image/png"})
        action = request.url.params.get("action")
        if action == "query" and request.url.params.get("prop") == "revisions":
            title = request.url.params.get("titles", "")
            if title not in pages:
                return httpx.Response(200, json={"query": {"pages": [{"title": title, "missing": True}]}})
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": [
                            {
                                "title": title,
                                "revisions": [{"slots": {"main": {"content": pages[title]}}}],
                            }
                        ]
                    }
                },
            )
        if action == "query" and request.url.params.get("prop") == "imageinfo":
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
        return httpx.Response(404)

    importer = OSRSWikiImporter(cache_dir=tmp_path / "osrs_cache", transport=httpx.MockTransport(_handler))
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "osrs_deps.db",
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

        # 1. Import Adamantite rocks -> auto-creates adamantite_ore + sets Mining L70
        assert engine.items.get("adamantite_ore") is None
        r_res = client.post(
            "/observer/api/admin/osrs/import",
            json={"kind": "resource", "title": "Adamantite rocks", "assign_sprite": True, "auto_import_deps": True},
        )
        assert r_res.status_code == 200
        res_data = r_res.json()
        assert res_data["imported_count"] == 1
        assert res_data["auto_created_items_count"] == 1
        assert engine.items.get("adamantite_ore") is not None
        assert "adamantite_rocks" in engine.resource_types
        assert engine.resource_types["adamantite_rocks"].req_level == 70
        assert engine.resource_types["adamantite_rocks"].yield_item == "adamantite_ore"
        assert "adamantite_rocks" in engine.sprite_catalog["assets"]
        assert "adamantite_ore" in engine.sprite_catalog["items"]

        # 2. Import Black dragon -> auto-creates dragon_bones & black_dragonhide (ignores clue scroll)
        assert engine.items.get("black_dragonhide") is None
        assert engine.items.get("dragon_bones") is None
        r_mon = client.post(
            "/observer/api/admin/osrs/import",
            json={"kind": "npc", "title": "Black dragon", "assign_sprite": True, "auto_import_deps": True},
        )
        assert r_mon.status_code == 200
        mon_data = r_mon.json()
        assert mon_data["imported_count"] == 1
        assert mon_data["auto_created_items_count"] == 2
        assert engine.items.get("black_dragonhide") is not None
        assert engine.items.get("dragon_bones") is not None
        drops = engine.npc_types.raw_npc_types["black_dragon"]["drops"]
        drop_ids = {d["item_id"] for d in drops}
        assert {"dragon_bones", "black_dragonhide", "coins"}.issubset(drop_ids)
        assert not any("clue" in did for did in drop_ids)

        # 3. Verify Agent progression_horizon sees imported Adamantite rocks & Black dragon, with zero meta-term leaks
        manager = AgentManager(engine, llm_provider=HeuristicMockLLMProvider(rng_seed=42), rng_seed=42)
        await manager.initialize(spawn_initial_if_empty=False)
        await manager.spawn_arrival_batch(count=1, names=["Kael"])
        aid = next(iter(manager.profiles.keys()))
        agent = engine.entities[aid]

        ctx, sys_prompt, user_prompt = await manager.context_builder.build_decision_context(
            agent=agent,
            profile=manager.profiles[aid],
            recent_heard_speech=[],
            wake_reason="test_progression",
        )
        horizon = ctx["progression_horizon"]
        assert horizon["calling"]
        assert horizon["suggested_next_step"]
        assert any(
            u["resource"] == "adamantite_rocks" and u["req_level"] == 70
            for u in horizon["next_resource_unlocks"]
        )
        assert "Black dragon" in horizon["combat_ladder"]["aspirational_foes"]

        # Confirm zero forbidden meta-terms leaked into decision or reflection prompts
        _, refl_sys, refl_user = await manager.context_builder.build_reflection_context(
            agent=agent,
            profile=manager.profiles[aid],
        )
        combined_lower = (sys_prompt + "\n" + user_prompt + "\n" + refl_sys + "\n" + refl_user).lower()
        for term in FORBIDDEN_META_TERMS:
            assert term not in combined_lower, f"Forbidden meta-term leaked: {term}"
    finally:
        await engine.shutdown()


IRON_FULL_HELM_WIKI = """
{{Infobox Item
|name = Iron full helm
|image = [[File:Iron full helm.png]]
|value = 154
|examine = A full face helmet.
}}
{{Infobox Bonuses
|slot = head
|dstab = 6
|dslash = 7
|dcrush = 5
}}
"""

IRON_PLATEBODY_WIKI = """
{{Infobox Item
|name = Iron platebody
|image = [[File:Iron platebody.png]]
|value = 560
|examine = Provides excellent protection.
}}
{{Infobox Bonuses
|slot = body
|dstab = 21
|dslash = 20
|dcrush = 14
}}
{{Recipe
|name = Iron platebody
|skill1 = Smithing
|skill1lvl = 33
|skill1exp = 125
|tools = Hammer
|facilities = Anvil
|mat1 = Iron bar
|qty1 = 5
|output1 = Iron platebody
|output1qty = 1
}}
"""

IRON_PLATELEGS_WIKI = """
{{Infobox Item
|name = Iron platelegs
|image = [[File:Iron platelegs.png]]
|value = 280
|examine = These look pretty heavy.
}}
{{Infobox Bonuses
|slot = legs
|dstab = 11
|dslash = 10
|dcrush = 8
}}
"""

RUNE_SCIMITAR_WIKI = """
{{Infobox Item
|name = Rune scimitar
|image = [[File:Rune scimitar.png]]
|value = 25600
|examine = A vicious, curved sword.
}}
{{Infobox Bonuses
|slot = weapon
|aslash = 45
|str = 44
|aspeed = 4
}}
{{Recipe
|name = Rune scimitar
|skill1 = Smithing
|skill1lvl = 90
|skill1exp = 150
|tools = Hammer
|facilities = Anvil
|mat1 = Runite bar
|qty1 = 2
|output1 = Rune scimitar
|output1qty = 1
}}
{{Recipe
|name = Some other item
|skill1 = Smithing
|skill1lvl = 99
|mat1 = Rune scimitar
|qty1 = 1
|output1 = Unrelated item
|output1qty = 1
}}
"""

RUNITE_BAR_WIKI = """
{{Infobox Item
|name = Runite bar
|image = [[File:Runite bar.png]]
|value = 5000
|examine = It's a bar of runite.
}}
"""


@pytest.mark.asyncio
async def test_osrs_11_gear_slots_and_legacy_armor_alias(tmp_path: Path) -> None:
    from app.agents.manager import AgentManager
    from app.llm.provider import HeuristicMockLLMProvider
    from app.persistence.db import PersistedItem
    from app.protocol import ActionRequest
    from app.sim.inventory import EQUIP_SLOTS, InventoryState

    helm = map_wikitext_to_item("Iron full helm", IRON_FULL_HELM_WIKI)
    body = map_wikitext_to_item("Iron platebody", IRON_PLATEBODY_WIKI)
    legs = map_wikitext_to_item("Iron platelegs", IRON_PLATELEGS_WIKI)
    scim = map_wikitext_to_item("Rune scimitar", RUNE_SCIMITAR_WIKI)

    assert helm["payload"]["equip_slot"] == "head"
    assert body["payload"]["equip_slot"] == "body"
    assert legs["payload"]["equip_slot"] == "legs"
    assert scim["payload"]["equip_slot"] == "weapon"
    assert len(EQUIP_SLOTS) == 11

    # Legacy persisted 'armor' slot loads cleanly into 'body'
    inv = InventoryState.from_persisted(
        [PersistedItem(entity_id="p_gear", location="equipped", slot_key="armor", item_id="leather_armor", quantity=1)]
    )
    assert inv.equipment["body"] == "leather_armor"

    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "osrs_gear.db",
        llm_provider="mock",
        initial_agent_count=0,
    )
    world_map = WorldMap.from_json_file(cfg.map_path)
    db = WorldDatabase(cfg.db_path)
    engine = WorldEngine(cfg, world_map, db, rng_seed=42)
    await engine.initialize()
    try:
        for entry in (helm, body, legs):
            p = dict(entry["payload"])
            iid = p.pop("item_id")
            await engine.admin_upsert_item(iid, p)

        # Spawn an agent entity and equip helm + platebody + platelegs simultaneously
        manager = AgentManager(engine, llm_provider=HeuristicMockLLMProvider(rng_seed=42), rng_seed=42)
        await manager.initialize(spawn_initial_if_empty=False)
        await manager.spawn_arrival_batch(count=1, names=["Galahad"])
        aid = next(iter(manager.profiles.keys()))
        player = engine.entities[aid]
        player.inv.add_item(engine.items, "iron_full_helm", 1)
        player.inv.add_item(engine.items, "iron_platebody", 1)
        player.inv.add_item(engine.items, "iron_platelegs", 1)

        for iid, expected_slot in (
            ("iron_full_helm", "head"),
            ("iron_platebody", "body"),
            ("iron_platelegs", "legs"),
        ):
            res = engine._handle_equip(
                player,
                ActionRequest(request_id=f"eq_{iid}", action="equip", params={"item_id": iid}),
            )
            assert res.status == "completed"
            assert player.inv.equipment[expected_slot] == iid

        # Defense bonus sums across head (7) + body (21) + legs (11) = 39
        _atk_b, _str_b, def_b, _spd = player.inv.combat_bonuses(engine.items)
        assert def_b >= 39

        # Legacy unequip with slot="armor" unequips "body"
        un_res = engine._handle_unequip(
            player,
            ActionRequest(request_id="uneq_legacy", action="unequip", params={"slot": "armor"}),
        )
        assert un_res.status == "completed"
        assert player.inv.equipment["body"] is None
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_osrs_import_auto_creates_recipes_and_missing_ingredients(tmp_path: Path) -> None:
    pages = {
        "Iron platebody": IRON_PLATEBODY_WIKI,
        "Rune scimitar": RUNE_SCIMITAR_WIKI,
        "Runite bar": RUNITE_BAR_WIKI,
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".png"):
            return httpx.Response(200, content=_TINY_PNG, headers={"content-type": "image/png"})
        action = request.url.params.get("action")
        if action == "query" and request.url.params.get("prop") == "revisions":
            title = request.url.params.get("titles", "")
            if title not in pages:
                return httpx.Response(200, json={"query": {"pages": [{"title": title, "missing": True}]}})
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": [
                            {
                                "title": title,
                                "revisions": [{"slots": {"main": {"content": pages[title]}}}],
                            }
                        ]
                    }
                },
            )
        if action == "query" and request.url.params.get("prop") == "imageinfo":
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
        return httpx.Response(404)

    importer = OSRSWikiImporter(cache_dir=tmp_path / "osrs_cache", transport=httpx.MockTransport(_handler))
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "osrs_recipes.db",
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

        # 1. Iron platebody -> registers Smithing L33 recipe using existing iron_bar
        r1 = client.post(
            "/observer/api/admin/osrs/import",
            json={"kind": "item", "title": "Iron platebody", "assign_sprite": True, "auto_import_deps": True},
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["imported_count"] == 1
        assert d1["auto_created_recipes_count"] == 1
        rec_pb = engine.recipes.get("iron_platebody")
        assert rec_pb is not None
        assert rec_pb.skill == "smithing"
        assert rec_pb.req_level == 33
        assert rec_pb.inputs_dict() == {"iron_bar": 5}
        assert rec_pb.station_kinds == ("anvil",)
        assert rec_pb.requires_tool_tag == "hammer"

        # 2. Rune scimitar -> auto-creates missing runite_bar + registers Smithing L90 recipe (ignoring unrelated recipe)
        assert engine.items.get("runite_bar") is None
        r2 = client.post(
            "/observer/api/admin/osrs/import",
            json={"kind": "item", "title": "Rune scimitar", "assign_sprite": True, "auto_import_deps": True},
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["imported_count"] == 1
        assert d2["auto_created_items_count"] == 1
        assert d2["auto_created_recipes_count"] == 1
        assert engine.items.get("runite_bar") is not None
        assert "runite_bar" in engine.sprite_catalog["items"]
        rec_scim = engine.recipes.get("rune_scimitar")
        assert rec_scim is not None
        assert rec_scim.skill == "smithing"
        assert rec_scim.req_level == 90
        assert rec_scim.inputs_dict() == {"runite_bar": 2}
        assert engine.recipes.get("unrelated_item") is None
    finally:
        await engine.shutdown()


def test_extract_any_image_filename_and_sprite_pack_specs() -> None:
    from app.sim.osrs_wiki import extract_any_image_filename, list_sprite_pack_specs

    scenery = "{{Infobox Scenery\n|name = Bank chest\n|image = [[File:Bank chest.png|120px]]\n}}"
    assert extract_any_image_filename(scenery) == "Bank chest.png"

    npc_page = "{{Infobox NPC\n|name = Guard\n|image1 = [[File:Guard.png]]\n}}"
    assert extract_any_image_filename(npc_page) == "Guard.png"

    fallback_only = "A rustic signpost. [[File:Signpost.png|thumb]]"
    assert extract_any_image_filename(fallback_only) == "Signpost.png"

    core = list_sprite_pack_specs("ashbrook_core")
    full = list_sprite_pack_specs("ashbrook_full")
    assert len(core) > 20
    assert len(full) > len(core)
    core_ids = {(s["target_kind"], s["target_id"]) for s in core}
    assert ("asset", "tree") in core_ids
    assert ("asset", "copper_rock") in core_ids
    assert ("npc", "guard") in core_ids
    assert ("agent_skin", "osrs_man") in core_ids


@pytest.mark.asyncio
async def test_osrs_sprite_pack_endpoint_and_skip_overwrite(tmp_path: Path) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".png"):
            return httpx.Response(200, content=_TINY_PNG, headers={"content-type": "image/png"})
        action = request.url.params.get("action")
        prop = request.url.params.get("prop")
        titles = request.url.params.get("titles", "")
        if action == "query" and prop == "imageinfo":
            # Force 'Shop keeper.png' to miss so wikitext fallback is exercised for shopkeeper
            if titles in ("File:Shop keeper.png", "File:Shop assistant.png"):
                return httpx.Response(200, json={"query": {"pages": [{"title": titles, "missing": True}]}})
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": [
                            {
                                "title": titles,
                                "imageinfo": [{"thumburl": "https://oldschool.runescape.wiki/images/mock_pack.png"}],
                            }
                        ]
                    }
                },
            )
        if action == "query" and prop == "revisions":
            if titles == "Shop keeper":
                wt = "{{Infobox NPC\n|name = Shop keeper\n|image = [[File:Shopkeeper_fallback.png]]\n}}"
                return httpx.Response(
                    200,
                    json={"query": {"pages": [{"title": titles, "revisions": [{"slots": {"main": {"content": wt}}}]}]}},
                )
            return httpx.Response(200, json={"query": {"pages": [{"title": titles, "missing": True}]}})
        return httpx.Response(404)

    importer = OSRSWikiImporter(cache_dir=tmp_path / "osrs_cache", transport=httpx.MockTransport(_handler))
    cfg = ServerConfig(
        map_path=DEFAULT_MAP_PATH,
        db_path=tmp_path / "sprite_pack.db",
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

        packs_resp = client.get("/observer/api/admin/osrs/sprite_packs")
        assert packs_resp.status_code == 200
        assert len(packs_resp.json()["packs"]) == 2

        # Fetch NPCs only first
        r1 = client.post(
            "/observer/api/admin/osrs/fetch_sprite_pack",
            json={"pack": "ashbrook_core", "categories": ["npcs"], "overwrite": False, "delay_seconds": 0.0},
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["assigned_count"] == 4
        assert d1["skipped_count"] == 0
        assert d1["failed_count"] == 0
        assert "guard" in engine.sprite_catalog["npcs"]
        assert "shopkeeper" in engine.sprite_catalog["npcs"]

        # Running again with overwrite=False skips all 4
        r2 = client.post(
            "/observer/api/admin/osrs/fetch_sprite_pack",
            json={"pack": "ashbrook_core", "categories": ["npcs"], "overwrite": False, "delay_seconds": 0.0},
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["assigned_count"] == 0
        assert d2["skipped_count"] == 4

        # Running with overwrite=True re-assigns all 4
        r3 = client.post(
            "/observer/api/admin/osrs/fetch_sprite_pack",
            json={"pack": "ashbrook_core", "categories": ["npcs"], "overwrite": True, "delay_seconds": 0.0},
        )
        assert r3.status_code == 200
        assert r3.json()["assigned_count"] == 4
    finally:
        await engine.shutdown()



