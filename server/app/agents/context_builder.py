from __future__ import annotations

import json
from typing import Any

from app.agents.memory import AgentMemoryStore
from app.agents.personality import describe_traits, describe_voice_style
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
        inv_views = [s.model_dump() for s in agent.inv.to_inventory_views(self.engine.items)]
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
        if self.engine._is_near_shop(agent):
            for sid, shop in self.engine.shops.items():
                stock_list = []
                for iid, entry in (shop.get("stock") or {}).items():
                    idef = self.engine.items.get(iid)
                    stock_list.append(
                        {
                            "item_id": iid,
                            "name": idef.name if idef else iid,
                            "buy_price": int(entry.get("buy_price", 1)),
                            "quantity": int(entry.get("quantity", 0)),
                        }
                    )
                nearby_shops.append(
                    {
                        "shop_id": sid,
                        "name": str(shop.get("name", sid)),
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

        # Mental map of familiar regional landmarks + key village fixtures (name + coordinates only)
        known_landmarks: list[dict[str, Any]] = []
        seen_lm_names: set[str] = set()
        for lm in world_map.landmarks[:10]:
            lm_name = str(lm.get("name", "")).strip()
            if lm_name and lm_name.lower() not in seen_lm_names:
                seen_lm_names.add(lm_name.lower())
                known_landmarks.append({"name": lm_name, "x": int(lm["x"]), "y": int(lm["y"])})
        seen_fixture_kinds: set[str] = set()
        for obj in world_map.objects.values():
            if obj.kind in _TOWN_FIXTURE_KINDS and obj.kind not in seen_fixture_kinds:
                seen_fixture_kinds.add(obj.kind)
                if obj.name.lower() not in seen_lm_names:
                    seen_lm_names.add(obj.name.lower())
                    known_landmarks.append({"name": obj.name, "kind": obj.kind, "x": obj.x, "y": obj.y})
            if len(known_landmarks) >= 14:
                break

        day_phase = self.engine.world_time.phase
        day_rhythm = _PHASE_RHYTHM_CUES.get(day_phase, _PHASE_RHYTHM_CUES["day"])

        context: dict[str, Any] = {
            "world_time": self.engine.world_time.formatted,
            "day_phase": day_phase,
            "day_rhythm": day_rhythm,
            "tick": self.engine.current_tick,
            "wake_reason": wake_reason,
            "last_action_feedback": last_action_feedback,
            "map_bounds": [world_map.width, world_map.height],
            "region_landmarks": world_map.landmarks,
            "known_landmarks": known_landmarks,
            "self": self_info,
            "traits": traits,
            "trait_descriptions": describe_traits(traits),
            "arrival_history": arrival_history,
            "active_goals": [g["title"] for g in goals[:5]],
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
            "recent_memories": memories,
        }
        system_prompt = (
            f"You are {agent.name}, a resident living in Ashbrook Vale. "
            "Take a quiet moment to reflect on your lived experiences and summarize what matters most to you. "
            "Respond strictly as JSON with keys: consolidated_summary, trait_deltas (values between -0.05 and 0.05), and new_goal."
        )
        user_prompt = (
            f"Current time: {context['world_time']}\n"
            f"Current inclinations: {', '.join(describe_traits(traits))}\n"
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
        arrival_day = arrival_history.get("arrival_day", 1)
        arrival_loc = arrival_history.get("arrival_location", "Ashbrook Vale")
        companions = arrival_history.get("initial_companions", [])
        companion_note = (
            f" You arrived on the same day as {', '.join(companions)}."
            if companions
            else ""
        )
        return (
            f"You are {name}, an independent resident of {arrival_loc} since Day {arrival_day}.{companion_note} "
            f"Inclinations: {inclinations}. Voice: {voice}. "
            "Live like a real villager with curiosity, appetite, and initiative—react to the time of day, your surroundings, and your memories. "
            "Speak naturally and colloquially in short lines; never announce numeric levels, XP, or mechanical terms aloud. "
            "Stay actively engaged with the world: avoid picking 'idle' unless pausing for a brief breath. If nothing right beside you grabs your interest, walk toward a spot in known_landmarks (e.g. a campfire to cook raw fish, the woods, mines, river, shop, or plaza) or start a new task. "
            "Check last_action_feedback: if your previous action failed, adjust (walk closer, gather ingredients, or pick a different task) instead of repeating the same mistake. "
            "When addressing someone directly, set speech_target_id to their id and use their name; ignore overheard lines (overheard: true) unless they genuinely interest you, and feel free to reply while also taking a real action like gather or move_to. "
            "Barter and conversation are ONLY for fellow residents (visual_role 'inhabitant', can_barter: true) via trade_offer (target_id, offer_item_id, offer_quantity, offer_coins, request_item_id, request_quantity, request_coins) and trade_accept/trade_decline (trade_id). "
            "Whenever pending_trades contains an offer with direction 'incoming', respond promptly unless in immediate combat danger: choose trade_accept (with its trade_id) if you can afford it and want the deal, or trade_decline (with its trade_id) if you cannot afford it or are not interested, and briefly tell them why in speech. "
            "Shopkeepers (visual_role 'shopkeeper') and guards do not speak or accept trade_offer—near a shopkeeper or shop_counter, check nearby_shops and use buy or sell directly (shop_id, item_id, quantity). "
            "Check craftable_now to cook (campfire/furnace), smith (furnace/anvil), or craft (hand/workbench/sawmill_bench) with {recipe, quantity}; saw_plank (sawmill_bench: item_id, quantity); plant (item_id, x, y); check_tree (target_id); place_blueprint (blueprint_id, x, y); build/repair/claim_structure/attack_structure (target_id); store/retrieve (target_id, item_id, quantity); market_list/market_buy/market_cancel; write_note/read_note. "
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
            "goals": context["active_goals"],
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
