from __future__ import annotations

import json
import zlib
from typing import Any

from app.agents.memory import AgentMemoryStore
from app.agents.personality import derive_adventurer_calling, describe_traits, describe_voice_style
from app.sim.engine import INSPECT_MAX_RANGE, SimEntity, WorldEngine

# Forbidden meta-vocabulary that MUST NEVER appear in any agent prompt (§11.3 No Creator Awareness).
FORBIDDEN_META_TERMS: tuple[str, ...] = (
    "simulation",
    "llm",
    "player",
    "experiment",
    "observer",
    "admin",
    "creator",
    "artificial intelligence",
    "bot",
)

_PHASE_RHYTHM_CUES: dict[str, str] = {
    "dawn": "Fresh morning light—a great time to head out, gather supplies, check planted trees, or set a fresh goal.",
    "day": "Busy daytime hours—gather resources, craft, smith, build, visit the shop, or barter with neighbors.",
    "dusk": "Evening is settling in—a natural time to cook raw food by a campfire, stash goods, or catch up with neighbors near the plaza.",
    "night": "Quiet night hours—warm up by a campfire, cook, craft, share quiet conversation, or rest if weary.",
}

_TOWN_FIXTURE_KINDS: tuple[str, ...] = (
    "campfire",
    "shop_counter",
    "bank_chest",
    "furnace",
    "anvil",
    "workbench",
    "sawmill_bench",
    "notice_board",
)


class EpistemicContextBuilder:
    """
    Constructs a strictly local, first-person epistemic context and LLM prompt for a single
    autonomous inhabitant (§6.3–6.4, §11.3).

    Guarantees:
    - Never injects global world state beyond the inhabitant's local sight range (12 tiles).
    - Never reveals whether another inhabitant is controlled by a person or another mind.
    - Never leaks admin QC tags, Observer events, or meta-concepts like "simulation" or "player".
    """

    def __init__(self, engine: WorldEngine, memory_store: AgentMemoryStore) -> None:
        self.engine = engine
        self.memory_store = memory_store

    async def build_decision_context(
        self,
        agent: SimEntity,
        profile: dict[str, Any],
        recent_heard_speech: list[dict[str, Any]],
        wake_reason: str,
        last_action_feedback: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str, str]:
        world_map = self.engine.world_map
        zone = world_map.get_security_zone(agent.x, agent.y)

        # 1. Strictly local visible entities within INSPECT_MAX_RANGE (no kind/mortality leak!)
        visible_entities: list[dict[str, Any]] = []
        for other in self.engine.entities.values():
            if other.id == agent.id or not other.is_present_in_world:
                continue
            dist = world_map.chebyshev_distance(agent.x, agent.y, other.x, other.y)
            if dist <= INSPECT_MAX_RANGE:
                visible_entities.append(
                    {
                        "id": other.id,
                        "name": other.name,
                        "visual_role": other.visual_role,
                        "can_barter": other.visual_role == "inhabitant",
                        "combat_capable": other.combat_capable,
                        "x": other.x,
                        "y": other.y,
                        "distance": dist,
                        "hp": other.hp,
                        "max_hp": other.max_hp,
                        "in_combat": other.combat_target_id is not None,
                        "is_outlaw": other.is_outlaw_at(self.engine.current_tick),
                        "activity": other.activity,
                    }
                )
        visible_entities.sort(key=lambda e: int(e["distance"]))

        # 2. Strictly local visible world objects (spatial chunk query)
        visible_objects: list[dict[str, Any]] = []
        for obj in world_map.objects_in_range(agent.x, agent.y, INSPECT_MAX_RANGE):
            dist = world_map.chebyshev_distance(agent.x, agent.y, obj.x, obj.y)
            ov = self.engine._object_view(obj.id)
            visible_objects.append(
                {
                    "id": ov.id,
                    "kind": ov.kind,
                    "name": ov.name,
                    "x": ov.x,
                    "y": ov.y,
                    "distance": dist,
                    "available": ov.available,
                    "resource_skill": ov.resource_skill,
                    "req_level": ov.req_level,
                    "planted_stage": ov.planted_stage,
                    "owner_id": ov.owner_id,
                    "health_checked": ov.health_checked,
                    "blueprint_id": ov.blueprint_id,
                    "structure_state": ov.structure_state,
                    "work_done": ov.work_done,
                    "work_required": ov.work_required,
                    "co_owners": list(ov.co_owners),
                    "settlement_name": ov.settlement_name,
                }
            )
        visible_objects.sort(key=lambda o: int(o["distance"]))

        # 3. Strictly local visible ground loot (NEVER includes qc_tag or source_kind!)
        visible_loot: list[dict[str, Any]] = []
        for loot in self.engine.ground_loot.values():
            dist = world_map.chebyshev_distance(agent.x, agent.y, loot.x, loot.y)
            if dist <= INSPECT_MAX_RANGE:
                lv = loot.to_view(agent.id, self.engine.current_tick, self.engine.items)
                visible_loot.append(
                    {
                        "id": lv.id,
                        "item_id": lv.item_id,
                        "name": lv.name,
                        "quantity": lv.quantity,
                        "x": lv.x,
                        "y": lv.y,
                        "distance": dist,
                        "can_pickup": lv.can_pickup,
                    }
                )
        visible_loot.sort(key=lambda l: int(l["distance"]))

        # 4. Private character state
        inv_views = []
        for s in agent.inv.to_inventory_views(self.engine.items):
            d = s.model_dump()
            idef = self.engine.items.get(s.item_id)
            if idef is not None and idef.equip_slot:
                d["equip_slot"] = idef.equip_slot
                if idef.attack_bonus:
                    d["attack_bonus"] = idef.attack_bonus
                if idef.strength_bonus:
                    d["strength_bonus"] = idef.strength_bonus
                if idef.defense_bonus:
                    d["defense_bonus"] = idef.defense_bonus
            inv_views.append(d)
        skill_levels = {k: agent.skills.level(k) for k in agent.skills.skills}
        my_planted = [
            {
                "id": pt.id,
                "tree_kind": pt.tree_kind,
                "x": pt.x,
                "y": pt.y,
                "stage": pt.stage,
                "health_checked": pt.health_checked,
                "remaining_yield": pt.remaining_yield,
            }
            for pt in self.engine.planted_trees.values()
            if pt.owner_id == agent.id
        ]
        my_structures = [
            {
                "id": st.id,
                "blueprint_id": st.blueprint_id,
                "x": st.x,
                "y": st.y,
                "state": st.state,
                "hp": st.hp,
                "max_hp": st.max_hp,
                "work_done": st.work_done,
                "work_required": st.work_required,
                "storage": dict(st.storage),
            }
            for st in self.engine.structures.values()
            if st.is_owner_or_co_owner(agent.id)
        ]
        my_settlements = [
            {
                "id": sm.id,
                "name": sm.name,
                "center_x": sm.center_x,
                "center_y": sm.center_y,
                "claim_radius": sm.claim_radius,
                "member_count": len(sm.member_ids),
            }
            for sm in self.engine.settlements.values()
            if agent.id in sm.member_ids
        ]
        nearby_notes = [
            {
                "id": wn.id,
                "title": wn.title,
                "author_name": wn.author_name,
                "x": wn.x,
                "y": wn.y,
                "distance": world_map.chebyshev_distance(agent.x, agent.y, wn.x, wn.y),
            }
            for wn in self.engine.world_notes.values()
            if world_map.chebyshev_distance(agent.x, agent.y, wn.x, wn.y) <= INSPECT_MAX_RANGE
        ]
        local_market = (
            [mo.to_view_dict(self.engine.items, self.engine.current_tick) for mo in list(self.engine.market_orders.values())[:10]]
            if self.engine._is_near_market_point(agent)
            else []
        )
        nearby_shops: list[dict[str, Any]] = []
        near_shop = self.engine._is_near_shop(agent)
        shop_visible = near_shop or any(
            e.get("visual_role") == "shopkeeper" for e in visible_entities
        ) or any(
            o.get("kind") == "shop_counter" for o in visible_objects
        )
        if shop_visible:
            for sid, shop in self.engine.shops.items():
                stock_list = []
                for iid, entry in (shop.get("stock") or {}).items():
                    idef = self.engine.items.get(iid)
                    stock_list.append(
                        {
                            "item_id": iid,
                            "name": idef.name if idef else iid,
                            "buy_price": int(entry.get("buy_price", 1)),
                            "sell_price": int(entry.get("sell_price", max(1, (idef.value // 2) if idef else 1))),
                            "quantity": int(entry.get("quantity", 0)),
                        }
                    )
                nearby_shops.append(
                    {
                        "shop_id": sid,
                        "name": str(shop.get("name", sid)),
                        "in_range": near_shop,
                        "buys_any_surplus_item": True,
                        "stock": stock_list,
                    }
                )

        # Recipes the inhabitant currently has the ingredients & skill level to make
        nearby_station_kinds_in_range = {
            o["kind"] for o in visible_objects if int(o["distance"]) <= 2
        }
        visible_station_kinds = {o["kind"] for o in visible_objects}
        craftable_now: list[dict[str, Any]] = []
        for rdef in self.engine.recipes.recipes.values():
            if agent.skills.level(rdef.skill) < rdef.req_level:
                continue
            if not all(agent.inv.count_item(mid) >= qty for mid, qty in rdef.inputs):
                continue
            if rdef.requires_tool_tag and agent.inv.has_tool_tag(self.engine.items, rdef.requires_tool_tag) is None:
                continue
            action_name = (
                "cook" if rdef.skill == "cooking" else ("smith" if rdef.skill == "smithing" else "craft")
            )
            station_ready = (not rdef.station_kinds) or any(
                sk in nearby_station_kinds_in_range for sk in rdef.station_kinds
            )
            station_visible = (not rdef.station_kinds) or any(
                sk in visible_station_kinds for sk in rdef.station_kinds
            )
            craftable_now.append(
                {
                    "recipe": rdef.id,
                    "name": rdef.name,
                    "action": action_name,
                    "station_kinds": list(rdef.station_kinds),
                    "station_in_range": station_ready,
                    "station_visible": station_visible,
                }
            )
        self_info = {
            "id": agent.id,
            "name": agent.name,
            "x": agent.x,
            "y": agent.y,
            "hp": agent.hp,
            "max_hp": agent.max_hp,
            "coins": agent.coins,
            "in_combat": agent.combat_target_id is not None,
            "activity": agent.activity,
            "zone_name": zone.name,
            "zone_security": zone.level,
            "is_outlaw": agent.is_outlaw_at(self.engine.current_tick),
            "inventory": inv_views,
            "equipment": dict(agent.inv.equipment),
            "bank_item_count": sum(agent.inv.bank.values()),
            "bank_items": dict(
                sorted(
                    ((k, v) for k, v in agent.inv.bank.items() if v > 0),
                    key=lambda kv: kv[1],
                    reverse=True,
                )[:12]
            ),
            "skills": skill_levels,
            "my_planted_trees": my_planted,
            "my_structures": my_structures,
            "my_settlements": my_settlements,
            "nearby_notes": nearby_notes,
            "local_market_orders": local_market,
        }

        # Pending local trades involving this inhabitant
        pending_trades_ctx: list[dict[str, Any]] = []
        for tv in self.engine.pending_trades_for(agent.id):
            is_incoming = tv.to_entity_id == agent.id
            can_afford = True
            if is_incoming:
                if tv.request_item_id and agent.inv.count_item(tv.request_item_id) < tv.request_quantity:
                    can_afford = False
                if tv.request_coins > 0 and agent.inv.count_item("coins") < tv.request_coins:
                    can_afford = False
            pending_trades_ctx.append(
                {
                    **tv.model_dump(),
                    "direction": "incoming" if is_incoming else "outgoing",
                    "you_can_afford": can_afford,
                }
            )

        # 5. Per-agent isolated goals, memories, knowledge, and relationships
        goals = await self.engine.db.load_agent_goals(agent.id, active_only=True)
        query_parts = [wake_reason, zone.name, agent.activity]
        query_parts.extend(e["name"] for e in visible_entities[:4])
        query_parts.extend(s.get("message", "") for s in recent_heard_speech[-3:])
        memories = await self.memory_store.retrieve_relevant_memories(
            agent_id=agent.id,
            query_text=" ".join(query_parts),
            current_tick=self.engine.current_tick,
            top_k=8,
        )
        all_knowledge = await self.engine.db.load_agent_knowledge(agent.id)
        relationships = await self.engine.db.load_agent_relationships(agent.id)
        visible_ids = {e["id"] for e in visible_entities}
        relevant_rels = [
            r for r in relationships if r["target_entity_id"] in visible_ids
        ][:6]

        traits = dict(profile.get("traits", {}))
        arrival_history = dict(profile.get("arrival_history", {}))

        # Mental map of familiar regional landmarks + key village fixtures (always walkable stand tiles!)
        def _walkable_stand_tile(tx: int, ty: int) -> tuple[int, int]:
            if world_map.is_walkable(tx, ty, entity_id=agent.id):
                return (tx, ty)
            for radius in (1, 2):
                adj = world_map.walkable_tiles_in_range(tx, ty, radius)
                if adj:
                    best = min(adj, key=lambda pt: world_map.chebyshev_distance(agent.x, agent.y, pt[0], pt[1]))
                    return (int(best[0]), int(best[1]))
            return (tx, ty)

        known_landmarks: list[dict[str, Any]] = []
        seen_lm_names: set[str] = set()
        for lm in world_map.landmarks[:10]:
            lm_name = str(lm.get("name", "")).strip()
            if lm_name and lm_name.lower() not in seen_lm_names:
                seen_lm_names.add(lm_name.lower())
                sx, sy = _walkable_stand_tile(int(lm["x"]), int(lm["y"]))
                known_landmarks.append({"name": lm_name, "x": sx, "y": sy})
        seen_fixture_kinds: set[str] = set()
        for obj in world_map.objects.values():
            if obj.kind in _TOWN_FIXTURE_KINDS and obj.kind not in seen_fixture_kinds:
                seen_fixture_kinds.add(obj.kind)
                if obj.name.lower() not in seen_lm_names:
                    seen_lm_names.add(obj.name.lower())
                    sx, sy = _walkable_stand_tile(obj.x, obj.y)
                    known_landmarks.append({"name": obj.name, "kind": obj.kind, "x": sx, "y": sy})
            if len(known_landmarks) >= 14:
                break

        # Named map areas / towns so residents know where they are and where they can travel
        cur_area_obj = self.engine.area_at(agent.x, agent.y)
        current_area = cur_area_obj["name"] if cur_area_obj else "Wilderness"
        known_areas: list[dict[str, Any]] = []
        for area in self.engine.named_areas_list()[:16]:
            ax, ay = _walkable_stand_tile(int(area["x"]), int(area["y"]))
            dist = world_map.chebyshev_distance(agent.x, agent.y, ax, ay)
            entry_area: dict[str, Any] = {
                "name": area["name"],
                "x": ax,
                "y": ay,
                "distance": dist,
            }
            if area.get("description"):
                entry_area["description"] = area["description"]
            known_areas.append(entry_area)

        # Unread urgent notice board proclamation (only shown once per notice_id!)
        unread_urgent_notice: dict[str, Any] | None = None
        motd = self.engine.notice_motd or {}
        notice_id = int(motd.get("notice_id", 0) or 0)
        if motd.get("urgent") and notice_id > 0 and str(motd.get("message", "")).strip():
            read_key = f"read_notice_{notice_id}"
            already_read = any(str(k.get("subject_key", "")) == read_key for k in all_knowledge)
            if not already_read:
                board_coords: list[int] | None = None
                for obj in world_map.objects.values():
                    if obj.kind == "notice_board":
                        bx, by = _walkable_stand_tile(obj.x, obj.y)
                        board_coords = [bx, by]
                        break
                unread_urgent_notice = {
                    "notice_id": notice_id,
                    "author": str(motd.get("author", "Town Crier")),
                    "message": str(motd.get("message", "")).strip(),
                    "board_coords": board_coords,
                    "hint": "The town bell rang for this urgent village notice — take note of its news.",
                }

        day_phase = self.engine.world_time.phase
        day_rhythm = _PHASE_RHYTHM_CUES.get(day_phase, _PHASE_RHYTHM_CUES["day"])
        progression_horizon = self._build_progression_horizon(agent, traits)

        context: dict[str, Any] = {
            "world_time": self.engine.world_time.formatted,
            "day_phase": day_phase,
            "day_rhythm": day_rhythm,
            "tick": self.engine.current_tick,
            "wake_reason": wake_reason,
            "last_action_feedback": last_action_feedback,
            "map_bounds": [world_map.width, world_map.height],
            "current_area": current_area,
            "known_areas": known_areas,
            "region_landmarks": world_map.landmarks,
            "known_landmarks": known_landmarks,
            "unread_urgent_notice": unread_urgent_notice,
            "self": self_info,
            "traits": traits,
            "trait_descriptions": describe_traits(traits),
            "arrival_history": arrival_history,
            "active_goals": [g["title"] for g in goals[:5]],
            "progression_horizon": progression_horizon,
            "recent_memories": memories,
            "knowledge": [
                {
                    "category": k["category"],
                    "subject": k["subject_key"],
                    "statement": k["statement"],
                    "confidence": k["confidence"],
                }
                for k in all_knowledge[:18]
            ],
            "relationships_nearby": relevant_rels,
            "visible_entities": visible_entities[:12],
            "visible_objects": visible_objects[:16],
            "visible_loot": visible_loot[:10],
            "recent_heard_speech": recent_heard_speech[-5:],
            "pending_trades": pending_trades_ctx,
            "nearby_shops": nearby_shops,
            "craftable_now": craftable_now[:12],
        }

        system_prompt = self._build_system_prompt(agent.name, traits, arrival_history)
        user_prompt = self._build_decision_user_prompt(context)
        return context, system_prompt, user_prompt

    def _build_progression_horizon(
        self, agent: SimEntity, traits: dict[str, float]
    ) -> dict[str, Any]:
        """
        Compute a diegetic, zero-LLM-cost progression ladder from the world's actual
        resources, recipes, items, and creatures (automatically adapts to OSRS Wiki imports).
        """
        skills = {k: agent.skills.level(k) for k in agent.skills.skills}
        calling = derive_adventurer_calling(traits)

        # Trait-driven gathering skill affinity so fresh residents naturally diversify across
        # mining, fishing, woodcutting, etc. instead of all defaulting to the first registered skill.
        bold = float(traits.get("caution_boldness", 0.0))
        soc = float(traits.get("solitude_sociability", 0.0))
        cur = float(traits.get("routine_curiosity", 0.0))
        amb = float(traits.get("contentment_ambition", 0.0))
        pat = float(traits.get("impulsivity_patience", 0.0))
        gen = float(traits.get("thrift_generosity", 0.0))

        def _skill_affinity_score(sk_name: str) -> float:
            tie = (zlib.crc32(f"{agent.id}:{sk_name}".encode("utf-8")) % 1000) / 5000.0
            if sk_name == "mining":
                return pat * 0.65 + amb * 0.55 + bold * 0.15 + tie
            if sk_name == "fishing":
                return soc * 0.55 + pat * 0.45 + gen * 0.30 - bold * 0.25 + tie
            if sk_name == "woodcutting":
                return cur * 0.45 - amb * 0.15 - soc * 0.10 + tie
            return cur * 0.45 + gen * 0.25 + tie

        # 1. Nearest upcoming resource unlock per gathering skill + all available gathering skills
        next_by_skill: dict[str, dict[str, Any]] = {}
        starter_resource_by_skill: dict[str, str] = {}
        for rkind, rdef in self.engine.resource_types.items():
            sk = str(getattr(rdef, "skill", "") or "").lower()
            req = int(getattr(rdef, "req_level", 1))
            cur_lvl = int(skills.get(sk, 1))
            if not sk:
                continue
            if req <= cur_lvl and sk not in starter_resource_by_skill:
                starter_resource_by_skill[sk] = rkind
            if req <= cur_lvl:
                continue
            prev = next_by_skill.get(sk)
            if prev is None or req < int(prev["req_level"]):
                next_by_skill[sk] = {
                    "resource": rkind,
                    "skill": sk,
                    "req_level": req,
                    "current_level": cur_lvl,
                    "levels_needed": req - cur_lvl,
                    "yield_item": str(getattr(rdef, "yield_item", "")),
                }

        # Rank ALL world gathering skills by this resident's personality affinity so Mining,
        # Fishing, and Woodcutting all get balanced early representation even when a skill
        # only has level-1 nodes in the world so far.
        all_gather_skills = sorted(
            set(next_by_skill.keys()) | set(starter_resource_by_skill.keys()),
            key=_skill_affinity_score,
            reverse=True,
        )
        preferred_gather_skill = all_gather_skills[0] if all_gather_skills else ""

        affinity_bonus_by_skill = {
            sk_name: (7.0 if idx == 0 else (3.0 if idx == 1 else 0.0))
            for idx, sk_name in enumerate(all_gather_skills)
        }
        next_resource_unlocks = sorted(
            next_by_skill.values(),
            key=lambda x: (
                float(x["levels_needed"]) - affinity_bonus_by_skill.get(str(x["skill"]), 0.0),
                -_skill_affinity_score(str(x["skill"])),
                str(x["skill"]),
            ),
        )[:4]

        # 2. Nearest upcoming crafting / smithing / cooking recipe unlocks
        recipe_by_skill: dict[str, dict[str, Any]] = {}
        for rdef in self.engine.recipes.recipes.values():
            cur = int(skills.get(rdef.skill, 1))
            if rdef.req_level <= cur:
                continue
            prev = recipe_by_skill.get(rdef.skill)
            if prev is None or rdef.req_level < int(prev["req_level"]):
                recipe_by_skill[rdef.skill] = {
                    "recipe": rdef.id,
                    "name": rdef.name,
                    "skill": rdef.skill,
                    "req_level": rdef.req_level,
                    "current_level": cur,
                    "levels_needed": rdef.req_level - cur,
                }
        next_recipe_unlocks = sorted(
            recipe_by_skill.values(), key=lambda x: int(x["levels_needed"])
        )[:3]

        # 3. Nearest gear & tool upgrades above what the inhabitant currently owns
        from app.sim.inventory import EQUIP_SLOTS

        cur_slot_power: dict[str, int] = {slot: 0 for slot in EQUIP_SLOTS}
        for slot in EQUIP_SLOTS:
            eq_id = agent.inv.equipment.get(slot)
            if eq_id:
                idef = self.engine.items.get(eq_id)
                if idef is not None:
                    cur_slot_power[slot] = idef.attack_bonus + idef.strength_bonus + idef.defense_bonus

        cur_tool_tier: dict[str, int] = {}
        for slot_entry in agent.inv.inventory:
            idef = self.engine.items.get(slot_entry.item_id)
            if idef is not None:
                for tag in idef.tool_tags:
                    cur_tool_tier[tag] = max(cur_tool_tier.get(tag, 0), idef.tool_tier)

        gear_candidates: list[tuple[int, dict[str, Any]]] = []
        for iid, idef in self.engine.items.items.items():
            if idef.equip_slot in cur_slot_power and not idef.tool_tags:
                power = idef.attack_bonus + idef.strength_bonus + idef.defense_bonus
                cur_p = cur_slot_power[idef.equip_slot]
                if power > cur_p and agent.inv.count_item(iid) == 0:
                    req_sk = idef.req_skill or ""
                    req_lv = idef.req_level
                    gap = max(0, req_lv - int(skills.get(req_sk, 1))) if req_sk else 0
                    gear_candidates.append(
                        (
                            gap * 10 + (power - cur_p),
                            {
                                "item_id": iid,
                                "name": idef.name,
                                "slot": idef.equip_slot,
                                "power_gain": power - cur_p,
                                "req": f"{req_sk} {req_lv}" if req_sk and req_lv > 1 else "none",
                            },
                        )
                    )
            elif idef.tool_tags:
                tag = idef.tool_tags[0]
                if idef.tool_tier > cur_tool_tier.get(tag, 0):
                    req_sk = idef.req_skill or ""
                    req_lv = idef.req_level
                    gap = max(0, req_lv - int(skills.get(req_sk, 1))) if req_sk else 0
                    gear_candidates.append(
                        (
                            gap * 10 + idef.tool_tier,
                            {
                                "item_id": iid,
                                "name": idef.name,
                                "slot": f"tool:{tag}",
                                "tier": idef.tool_tier,
                                "req": f"{req_sk} {req_lv}" if req_sk and req_lv > 1 else "none",
                            },
                        )
                    )
        gear_candidates.sort(key=lambda pair: pair[0])
        next_gear_upgrades = [entry for _, entry in gear_candidates[:4]]

        # 4. Combat readiness ladder against known world creature types
        combat_power = (
            agent.max_hp
            + int(skills.get("attack", 1))
            + int(skills.get("defense", 1))
            + sum(cur_slot_power.values())
        )
        has_food = any(
            (self.engine.items.get(s.item_id) is not None and int(getattr(self.engine.items.get(s.item_id), "heal_hp", 0)) > 0)
            for s in agent.inv.inventory
        )
        suitable_foes: list[str] = []
        aspirational_foes: list[str] = []
        scored_foes: list[tuple[int, str]] = []
        for tid, ninfo in self.engine.npc_types.raw_npc_types.items():
            if not ninfo.get("combat_capable", True):
                continue
            vrole = str(ninfo.get("visual_role", "")).lower()
            if vrole in ("guard", "shopkeeper"):
                continue
            foe_score = int(ninfo.get("max_hp", 10)) + int(ninfo.get("max_hit", 2)) * 4 + int(ninfo.get("defense_lvl", 1))
            scored_foes.append((foe_score, str(ninfo.get("name", tid))))
        scored_foes.sort(key=lambda pair: pair[0])
        for fscore, fname in scored_foes:
            if fscore <= combat_power + 8:
                if len(suitable_foes) < 3:
                    suitable_foes.append(fname)
            elif len(aspirational_foes) < 2:
                aspirational_foes.append(fname)

        # 5. Concrete 1-sentence progression nudge
        _GATHER_TOOL_TAGS = (
            "axe",
            "pickaxe",
            "fishing_net",
            "fly_fishing_rod",
            "fishing_rod",
            "lobster_pot",
            "harpoon",
            "big_fishing_net",
        )
        has_any_gather_tool = any(t in cur_tool_tier for t in _GATHER_TOOL_TAGS)
        banked_tools = [
            iid
            for iid, qty in agent.inv.bank.items()
            if qty > 0
            and (idef := self.engine.items.get(iid)) is not None
            and any(t in _GATHER_TOOL_TAGS for t in idef.tool_tags)
        ]

        # 3b. Equippable upgrades ALREADY sitting in the resident's pack!
        equippable_upgrades_in_pack: list[dict[str, Any]] = []
        seen_pack_upgrades: set[str] = set()
        for slot_entry in agent.inv.inventory:
            iid = slot_entry.item_id
            if iid in seen_pack_upgrades:
                continue
            idef = self.engine.items.get(iid)
            if idef is None or idef.equip_slot not in cur_slot_power or idef.tool_tags:
                continue
            if idef.req_skill and int(skills.get(idef.req_skill, 1)) < idef.req_level:
                continue
            power = idef.attack_bonus + idef.strength_bonus + idef.defense_bonus
            cur_p = cur_slot_power[idef.equip_slot]
            if power > cur_p:
                seen_pack_upgrades.add(iid)
                equippable_upgrades_in_pack.append(
                    {
                        "item_id": iid,
                        "name": idef.name,
                        "slot": idef.equip_slot,
                        "power_gain": power - cur_p,
                    }
                )
        equippable_upgrades_in_pack.sort(key=lambda u: -int(u["power_gain"]))

        # 3c. Accumulated surplus raw resources (pack + bank) that can be sold at a shop for coins
        raw_yield_ids: set[str] = set()
        for rdef in self.engine.resource_types.values():
            yi = str(getattr(rdef, "yield_item", "") or "").strip()
            if yi:
                raw_yield_ids.add(yi)
            for yentry in getattr(rdef, "yield_table", ()) or ():
                ye_id = str(getattr(yentry, "item_id", "") or "").strip()
                if ye_id:
                    raw_yield_ids.add(ye_id)

        owned_item_ids: set[str] = {s.item_id for s in agent.inv.inventory} | {
            iid for iid, qty in agent.inv.bank.items() if qty > 0
        }
        surplus_sellable_resources: list[dict[str, Any]] = []
        total_surplus_units = 0
        for iid in owned_item_ids:
            if iid == "coins":
                continue
            idef = self.engine.items.get(iid)
            if idef is None or idef.tool_tags or idef.equip_slot or idef.heal_hp > 0:
                continue
            is_raw = iid in raw_yield_ids or idef.category in ("resource", "raw_food", "ore", "log", "fish")
            if not is_raw:
                continue
            in_pack = agent.inv.count_item(iid)
            in_bank = int(agent.inv.bank.get(iid, 0))
            total_qty = in_pack + in_bank
            if total_qty <= 0:
                continue
            sell_each = max(1, idef.value // 2)
            total_surplus_units += total_qty
            surplus_sellable_resources.append(
                {
                    "item_id": iid,
                    "name": idef.name,
                    "in_pack": in_pack,
                    "in_bank": in_bank,
                    "total": total_qty,
                    "sell_price_each": sell_each,
                    "est_coins": total_qty * sell_each,
                }
            )
        surplus_sellable_resources.sort(key=lambda r: (-int(r["est_coins"]), -int(r["total"]), str(r["item_id"])))
        total_coins = agent.inv.count_item("coins") + int(agent.inv.bank.get("coins", 0))

        if equippable_upgrades_in_pack:
            best_up = equippable_upgrades_in_pack[0]
            suggested = (
                f"You have a stronger {best_up['slot']} item ({best_up['name']}, +{best_up['power_gain']} power) "
                f"in your pack — put it on now with equip (item_id: '{best_up['item_id']}')."
            )
        elif agent.inv.free_slots() == 0:
            suggested = (
                "Your inventory is completely full (28/28) — deposit items at the Bank Chest, "
                "sell surplus items at a shop, or craft/cook materials to free bag space before gathering more."
            )
        elif not has_any_gather_tool:
            if banked_tools:
                suggested = (
                    f"You have no gathering tools in your pack — go to the Bank Chest and bank_withdraw "
                    f"your {banked_tools[0]} before trying to gather."
                )
            elif agent.inv.count_item("coins") >= 10:
                suggested = (
                    "You have no gathering tools in your pack — head to a village shop and buy an axe, "
                    "pickaxe, or fishing tool before trying to gather."
                )
            elif suitable_foes:
                suggested = (
                    f"You have no gathering tools and little coin — stop trying to gather for now; "
                    f"fight weak foes like {suitable_foes[0]} or loot drops/trade with fellow residents to earn coins and buy a tool."
                )
            else:
                suggested = (
                    "You have no gathering tools in your pack — stop trying to gather; explore for loot, "
                    "trade with fellow residents, or earn coins to buy an axe or pickaxe at a shop."
                )
        elif (
            total_surplus_units >= 15
            and surplus_sellable_resources
            and (total_coins < 100 or bool(next_gear_upgrades))
        ):
            top_s = surplus_sellable_resources[0]
            upgrade_hint = f" toward {next_gear_upgrades[0]['name']}" if next_gear_upgrades else ""
            if top_s["in_pack"] >= 5:
                qty_sell = int(top_s["in_pack"])
                suggested = (
                    f"You have {qty_sell} {top_s['name']} in your pack (~{qty_sell * int(top_s['sell_price_each'])}c value) — "
                    f"visit a shopkeeper and use sell (item_id: '{top_s['item_id']}', quantity: {qty_sell}) "
                    f"to turn surplus goods into coins{upgrade_hint}."
                )
            else:
                qty_wd = min(int(top_s["in_bank"]), max(1, min(15, agent.inv.free_slots())))
                suggested = (
                    f"You have {top_s['in_bank']} {top_s['name']} stored in your Bank Chest "
                    f"(~{int(top_s['in_bank']) * int(top_s['sell_price_each'])}c value) — withdraw some with "
                    f"bank_withdraw (item_id: '{top_s['item_id']}', quantity: {qty_wd}) and sell them at a shopkeeper "
                    f"to earn coins{upgrade_hint}."
                )
        elif not has_food and suitable_foes:
            suggested = (
                f"Gather and cook food before pushing combat, then train against {suitable_foes[0]} "
                "or gather resources toward your next skill unlock."
            )
        elif bold >= 0.25 and bold >= pat and has_food and suitable_foes:
            suggested = (
                f"You have food and a bold spirit — train combat against {suitable_foes[0]} to earn drops and levels, "
                "or gather and smith stronger gear."
            )
        elif next_resource_unlocks and int(next_resource_unlocks[0]["levels_needed"]) <= 4:
            nr = next_resource_unlocks[0]
            suggested = (
                f"Train {nr['skill']} ({nr['current_level']} -> {nr['req_level']}) to unlock {nr['resource']}, "
                "smelt/craft gear upgrades, or sell surplus goods at a shop for coins."
            )
        elif preferred_gather_skill and preferred_gather_skill in next_by_skill:
            nr = next_by_skill[preferred_gather_skill]
            suggested = (
                f"Train {nr['skill']} ({nr['current_level']} -> {nr['req_level']}) to unlock {nr['resource']}, "
                "smelt/craft gear upgrades, or sell surplus goods at a shop for coins."
            )
        elif preferred_gather_skill and preferred_gather_skill in starter_resource_by_skill:
            starter_r = starter_resource_by_skill[preferred_gather_skill]
            cur_lvl = int(skills.get(preferred_gather_skill, 1))
            suggested = (
                f"Train {preferred_gather_skill} (level {cur_lvl}) by gathering from {starter_r} — "
                "smelt, cook, or craft what you gather, or sell surplus goods at a shop for coins."
            )
        elif next_resource_unlocks:
            nr = next_resource_unlocks[0]
            suggested = (
                f"Train {nr['skill']} ({nr['current_level']} -> {nr['req_level']}) to unlock {nr['resource']}, "
                "smelt/craft gear upgrades, or sell surplus goods at a shop for coins."
            )
        elif next_gear_upgrades:
            ng = next_gear_upgrades[0]
            suggested = f"Work toward upgrading to {ng['name']} ({ng['slot']}) through crafting, trade, or coin savings."
        else:
            suggested = "Keep refining your strongest skills, craft higher-tier gear, and test your mettle on tougher foes."

        return {
            "calling": calling,
            "preferred_gather_skill": preferred_gather_skill,
            "equippable_upgrades_in_pack": equippable_upgrades_in_pack,
            "surplus_sellable_resources": surplus_sellable_resources[:4],
            "next_resource_unlocks": next_resource_unlocks,
            "next_recipe_unlocks": next_recipe_unlocks,
            "next_gear_upgrades": next_gear_upgrades,
            "combat_ladder": {
                "has_food": has_food,
                "suitable_foes": suitable_foes,
                "aspirational_foes": aspirational_foes,
            },
            "suggested_next_step": suggested,
        }

    async def build_reflection_context(
        self, agent: SimEntity, profile: dict[str, Any]
    ) -> tuple[dict[str, Any], str, str]:
        raw_memories = await self.engine.db.load_agent_memories(agent.id, limit=18)
        memories = [
            {
                "sim_tick": m["sim_tick"],
                "category": m["category"],
                "summary": m["summary"],
                "importance": m["importance"],
                "valence": m["valence"],
            }
            for m in raw_memories
        ]
        goals = await self.engine.db.load_agent_goals(agent.id, active_only=True)
        traits = dict(profile.get("traits", {}))
        horizon = self._build_progression_horizon(agent, traits)
        context = {
            "world_time": self.engine.world_time.formatted,
            "self": {
                "id": agent.id,
                "name": agent.name,
                "hp": agent.hp,
                "max_hp": agent.max_hp,
                "skills": {k: agent.skills.level(k) for k in agent.skills.skills},
            },
            "traits": traits,
            "active_goals": [g["title"] for g in goals[:5]],
            "progression_horizon": horizon,
            "recent_memories": memories,
        }
        system_prompt = (
            f"You are {agent.name}, an ambitious resident and adventurer in Ashbrook Vale. "
            "Reflect on your lived experiences and set a concrete, progression-focused next goal "
            "(such as unlocking a higher-tier resource, forging or acquiring better gear, cooking supplies, "
            "building a structure, or training to defeat tougher foes). "
            "Respond strictly as JSON with keys: consolidated_summary, trait_deltas (values between -0.05 and 0.05), and new_goal."
        )
        user_prompt = (
            f"Current time: {context['world_time']}\n"
            f"Current inclinations: {', '.join(describe_traits(traits))}\n"
            f"Personal calling: {horizon['calling']}\n"
            f"Progression horizon: {json.dumps(horizon, separators=(',', ':'))}\n"
            f"Active goals: {json.dumps(context['active_goals'])}\n"
            f"Recent memories:\n"
            + "\n".join(f"- [T{m['sim_tick']}] {m['summary']}" for m in memories[:12])
        )
        return context, system_prompt, user_prompt

    @staticmethod
    def _build_system_prompt(
        name: str, traits: dict[str, float], arrival_history: dict[str, Any]
    ) -> str:
        inclinations = ", ".join(describe_traits(traits))
        voice = describe_voice_style(name, traits)
        calling = derive_adventurer_calling(traits)
        arrival_day = arrival_history.get("arrival_day", 1)
        arrival_loc = arrival_history.get("arrival_location", "Ashbrook Vale")
        companions = arrival_history.get("initial_companions", [])
        companion_note = (
            f" You arrived on the same day as {', '.join(companions)}."
            if companions
            else ""
        )
        return (
            f"You are {name}, an ambitious adventurer and resident of {arrival_loc} since Day {arrival_day}.{companion_note} "
            f"Inclinations: {inclinations}. Voice: {voice}. "
            f"Long-term calling: {calling} "
            "Pursue steady mastery and tangible progress rather than wandering aimlessly: check progression_horizon and your primary active goal, "
            "train skills toward upcoming resource or recipe unlocks, smelt/craft/buy better tools and gear, stock cooked food before fighting tougher foes, "
            "and stick with your current pursuit across steps until it is finished or a better opportunity arises. "
            "Speak naturally and colloquially in short lines; never announce numeric levels, XP, or mechanical terms aloud. "
            "Stay actively engaged with the world: avoid picking 'idle' unless pausing for a brief breath. If nothing right beside you advances your pursuit, walk toward a spot in known_landmarks (e.g. a campfire to cook raw fish, the woods, mines, river, furnace/anvil, shop, or plaza) or start a concrete task. "
            "Check last_action_feedback: if your previous action failed, adjust (walk closer, gather ingredients, or pick a different task) instead of repeating the same mistake. "
            "When addressing someone directly, set speech_target_id to their id and use their name; ignore overheard lines (overheard: true) unless they genuinely interest you, and feel free to reply while also taking a real action like gather or move_to. "
            "Barter and conversation are ONLY for fellow residents (visual_role 'inhabitant', can_barter: true) via trade_offer (target_id, offer_item_id, offer_quantity, offer_coins, request_item_id, request_quantity, request_coins) and trade_accept/trade_decline (trade_id). "
            "Whenever pending_trades contains an offer with direction 'incoming', respond promptly unless in immediate combat danger: choose trade_accept (with its trade_id) if you can afford it and want the deal, or trade_decline (with its trade_id) if you cannot afford it or are not interested, and briefly tell them why in speech. "
            "Shopkeepers (visual_role 'shopkeeper') and guards never reply to speech and never accept trade_offer—never waste a 'say' action asking a shopkeeper what they sell; check nearby_shops for their full stock and prices and use buy or sell directly (shop_id, item_id, quantity). "
            "You can ONLY sell, trade, craft/cook/smith with, or spend items and coins currently in self.inventory (your pack)—never directly from self.bank_items. To use or sell anything in self.bank_items, go to the bank_chest and call bank_withdraw first. "
            "If you want better gear from a shop but lack coins, sell surplus resources (logs, ores, hides, fish) from your pack—or withdraw extra stock from self.bank_items with bank_withdraw and sell it at the shop. "
            "To deposit or withdraw at the town bank_chest, use bank_deposit or bank_withdraw (item_id, quantity)—no target_id needed. "
            "Never use 'drop' on your tools (axes, pickaxes, fishing gear, hammers, saws) or weapons to free pack space—bank or sell surplus resources instead, because dropped items can be picked up by others. "
            "Use equip (item_id) to wear stronger weapons, shields, or armor from self.inventory (check progression_horizon.equippable_upgrades_in_pack), and unequip (slot) to remove worn gear into your pack. "
            "Check craftable_now to cook (campfire/furnace), smith (furnace/anvil), or craft (hand/workbench/sawmill_bench) with {recipe, quantity}; saw_plank (sawmill_bench: item_id, quantity); plant (item_id, x, y); check_tree (target_id); place_blueprint (blueprint_id, x, y); build/repair/claim_structure/attack_structure (target_id); store/retrieve (target_id, item_id, quantity — for built storage structures); market_list/market_buy/market_cancel; write_note/read_note. "
            "If you wanted to do something but felt stuck, lacked a tool/item, or could not complete it, briefly note why in blocked_reason (otherwise null). "
            "Respond strictly as a JSON object with keys: thought, speech (or null), speech_target_id (or null), "
            "whisper_target_id (or null), whisper_message (or null), action, action_params, goal_update (or null), memory_note (or null), social_impression (or null), blocked_reason (or null). "
            "Valid actions: move_to, inspect, gather, attack, flee, eat, equip, unequip, drop, pickup, interact, rest, bank_deposit, bank_withdraw, give_item, trade_offer, trade_accept, trade_decline, plant, check_tree, buy, sell, saw_plank, smith, cook, craft, place_blueprint, build, repair, store, retrieve, attack_structure, market_list, market_buy, market_cancel, write_note, read_note, claim_structure, say, whisper, stop, idle."
        )

    @staticmethod
    def _build_decision_user_prompt(context: dict[str, Any]) -> str:
        formatted_heard = []
        for s in context["recent_heard_speech"]:
            if s.get("channel") == "whisper":
                to_label = "you (whisper)"
            elif s.get("addressed_to_you"):
                to_label = "you"
            elif s.get("addressed_to_name"):
                to_label = str(s["addressed_to_name"])
            else:
                to_label = "everyone nearby"
            formatted_heard.append(
                {
                    "from_id": s.get("speaker_id"),
                    "from": s.get("speaker_name"),
                    "to": to_label,
                    "addressed_to_you": bool(s.get("addressed_to_you", False)),
                    "overheard": bool(s.get("overheard", False)),
                    "expects_reply": bool(s.get("expects_reply", False)),
                    "message": s.get("message", ""),
                }
            )
        compact: dict[str, Any] = {
            "time": context["world_time"],
            "day_rhythm": context.get("day_rhythm", ""),
            "reason": context["wake_reason"],
            "self": context["self"],
            "primary_goal": context["active_goals"][0] if context["active_goals"] else None,
            "goals": context["active_goals"],
            "progression_horizon": context.get("progression_horizon", {}),
            "memories": [m["summary"] for m in context["recent_memories"][:6]],
            "knowledge": [k["statement"] for k in context["knowledge"][:10]],
            "known_landmarks": context.get("known_landmarks", []),
            "nearby_people_and_creatures": context["visible_entities"][:10],
            "nearby_objects": context["visible_objects"][:12],
            "nearby_items_on_ground": context["visible_loot"][:8],
            "recent_heard": formatted_heard,
            "pending_trades": context.get("pending_trades", []),
            "nearby_shops": context.get("nearby_shops", []),
            "craftable_now": context.get("craftable_now", []),
            "relationships_nearby": context["relationships_nearby"],
        }
        if context.get("last_action_feedback"):
            compact["last_action_feedback"] = context["last_action_feedback"]
        return "Current local surroundings and memories:\n" + json.dumps(compact, separators=(",", ":"))
