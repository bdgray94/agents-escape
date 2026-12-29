from __future__ import annotations

import asyncio
import random
import re
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from app.config import ServerConfig
from app.persistence.db import (
    PersistedEntity,
    PersistedEvent,
    PersistedGroundLoot,
    PersistedItem,
    PersistedMarketOrder,
    PersistedPlantedTree,
    PersistedResourceState,
    PersistedSkill,
    PersistedStat,
    PersistedSettlement,
    PersistedStructure,
    PersistedWorldMeta,
    PersistedWorldNote,
    WorldDatabase,
)
from app.protocol import (
    ActionRequest,
    ActionResult,
    ChronicleEntryView,
    ChunkPayload,
    DayPhase,
    EntityKind,
    EntityObserverView,
    EntityPublicView,
    GroundLootObserverView,
    GroundLootView,
    MortalityMode,
    ObjectStateDelta,
    ObserverSnapshotPayload,
    ProcessingTier,
    SecurityLevel,
    SelfStateView,
    TickDeltaPayload,
    TradeOfferView,
    VisualRole,
    WorldEventView,
    WorldInitPayload,
    WorldObjectView,
    WorldTimeView,
)
from app.sim.combat import calculate_max_hit, resolve_melee_swing
from app.sim.inventory import EQUIP_SLOTS, INVENTORY_CAPACITY, InventorySlot, InventoryState, ItemRegistry, normalize_equip_slot
from app.sim.pathfinding import find_path, find_path_to_any
from app.sim.skills import STARTER_SKILLS, SkillBook
from app.sim.world_data import (
    AssetTypeDef,
    AssetTypeRegistry,
    DEFAULT_NPC_COLORS,
    DropEntry,
    NpcSpawnDef,
    NpcTypeDef,
    NpcTypeRegistry,
    RecipeDef,
    RecipeRegistry,
    ResourceTypeDef,
    StructureBlueprintDef,
    StructureBlueprintRegistry,
    load_npc_spawns,
)
from app.sim.world_map import WorldMap, WorldObject


INSPECT_MAX_RANGE = 12
SPEECH_HEAR_RANGE = 10
WHISPER_RANGE = 6
GIVE_ITEM_RANGE = 2
TRADE_RANGE = 3
TRADE_EXPIRY_TICKS = 60
STARTER_COINS = 25
SHRINE_RESPAWN_TILE = (15, 12)


@dataclass
class PendingTradeOffer:
    """Authoritative pending two-way trade offer between two nearby inhabitants."""

    id: str
    from_entity_id: str
    from_name: str
    to_entity_id: str
    to_name: str
    offer_item_id: str | None = None
    offer_quantity: int = 0
    offer_coins: int = 0
    request_item_id: str | None = None
    request_quantity: int = 0
    request_coins: int = 0
    created_tick: int = 0
    expires_at_tick: int = 0

    def describe_side(
        self, item_id: str | None, qty: int, coins: int, items: ItemRegistry
    ) -> tuple[str, int, str | None]:
        parts: list[str] = []
        total_val = max(0, coins)
        iname: str | None = None
        if item_id and qty > 0:
            idef = items.get(item_id)
            iname = idef.name if idef else item_id
            parts.append(f"{iname} x{qty}")
            total_val += (idef.value if idef else 1) * qty
        if coins > 0:
            parts.append(f"{coins} coins")
        return (" + ".join(parts) if parts else "nothing"), total_val, iname

    def to_view(self, current_tick: int, items: ItemRegistry) -> TradeOfferView:
        off_str, off_val, off_name = self.describe_side(
            self.offer_item_id, self.offer_quantity, self.offer_coins, items
        )
        req_str, req_val, req_name = self.describe_side(
            self.request_item_id, self.request_quantity, self.request_coins, items
        )
        return TradeOfferView(
            trade_id=self.id,
            from_entity_id=self.from_entity_id,
            from_name=self.from_name,
            to_entity_id=self.to_entity_id,
            to_name=self.to_name,
            offer_item_id=self.offer_item_id,
            offer_item_name=off_name,
            offer_quantity=self.offer_quantity,
            offer_coins=self.offer_coins,
            request_item_id=self.request_item_id,
            request_item_name=req_name,
            request_quantity=self.request_quantity,
            request_coins=self.request_coins,
            offer_summary=off_str,
            request_summary=req_str,
            offer_value_coins=off_val,
            request_value_coins=req_val,
            created_tick=self.created_tick,
            expires_in_ticks=max(0, self.expires_at_tick - current_tick),
        )
NPC_LEASH_RADIUS = 10


def _npc_def_to_dict(ndef: NpcSpawnDef) -> dict[str, Any]:
    return {
        "id": ndef.id,
        "template": ndef.template,
        "name": ndef.name,
        "x": ndef.x,
        "y": ndef.y,
        "behavior": ndef.behavior,
        "wander_radius": ndef.wander_radius,
        "patrol_points": [list(p) for p in ndef.patrol_points],
        "aggressive": ndef.aggressive,
        "aggro_radius": ndef.aggro_radius,
        "combat_capable": ndef.combat_capable,
        "max_hp": ndef.max_hp,
        "attack_lvl": ndef.attack_lvl,
        "defense_lvl": ndef.defense_lvl,
        "max_hit": ndef.max_hit,
        "attack_speed_ticks": ndef.attack_speed_ticks,
        "respawn_ticks": ndef.respawn_ticks,
        "description": ndef.description,
        "visual_role": ndef.visual_role or ndef.template,
        "color": ndef.color,
        "drops": [
            {
                "item_id": d.item_id,
                "min_qty": d.min_qty,
                "max_qty": d.max_qty,
                "chance": d.chance,
            }
            for d in ndef.drops
        ],
    }


def _npc_def_from_dict(raw: dict[str, Any]) -> NpcSpawnDef:
    tpl = str(raw.get("template", "goblin"))
    return NpcSpawnDef(
        id=str(raw["id"]),
        template=tpl,
        name=str(raw.get("name", "Wanderer")),
        x=int(raw["x"]),
        y=int(raw["y"]),
        behavior=str(raw.get("behavior", "wander")),
        wander_radius=int(raw.get("wander_radius", 3)),
        patrol_points=tuple((int(p[0]), int(p[1])) for p in raw.get("patrol_points", [])),
        aggressive=bool(raw.get("aggressive", False)),
        aggro_radius=int(raw.get("aggro_radius", 3)),
        combat_capable=bool(raw.get("combat_capable", True)),
        max_hp=int(raw.get("max_hp", 8)),
        attack_lvl=int(raw.get("attack_lvl", 1)),
        defense_lvl=int(raw.get("defense_lvl", 1)),
        max_hit=int(raw.get("max_hit", 1)),
        attack_speed_ticks=int(raw.get("attack_speed_ticks", 4)),
        respawn_ticks=int(raw.get("respawn_ticks", 30)),
        description=str(raw.get("description", "")),
        visual_role=str(raw.get("visual_role") or tpl),
        color=raw.get("color") or DEFAULT_NPC_COLORS.get(tpl),
        drops=tuple(
            DropEntry(
                item_id=str(d["item_id"]),
                min_qty=int(d.get("min_qty", 1)),
                max_qty=int(d.get("max_qty", 1)),
                chance=float(d.get("chance", 1.0)),
            )
            for d in raw.get("drops", [])
        ),
    )


@dataclass
class ResourceNodeState:
    object_id: str
    depleted: bool = False
    respawn_at_tick: int = 0


PLANTED_TREE_CHUNK_CAP: int = 12
PLANTED_TREE_AGENT_CAP_MAX: int = 12


@dataclass
class PlantedTreeState:
    id: str
    owner_id: str
    seed_item_id: str
    tree_kind: str
    growth_type: str
    x: int
    y: int
    planted_at_tick: int
    mature_at_tick: int
    stage: str = "seedling"  # 'seedling' | 'sapling' | 'young' | 'mature'
    health_checked: bool = False
    remaining_yield: int = 10
    max_yield: int = 10

    def compute_stage(self, current_tick: int) -> str:
        if current_tick >= self.mature_at_tick:
            return "mature"
        span = max(1, self.mature_at_tick - self.planted_at_tick)
        progress = max(0.0, (current_tick - self.planted_at_tick) / span)
        if progress < 0.33:
            return "seedling"
        if progress < 0.66:
            return "sapling"
        return "young"

    def display_name(self, base_name: str) -> str:
        if self.stage == "seedling":
            return f"{base_name} Seedling"
        if self.stage == "sapling":
            return f"{base_name} Sapling"
        if self.stage == "young":
            return f"Young {base_name}"
        return f"Planted {base_name}"

    def to_persisted(self) -> PersistedPlantedTree:
        return PersistedPlantedTree(
            id=self.id,
            owner_id=self.owner_id,
            seed_item_id=self.seed_item_id,
            tree_kind=self.tree_kind,
            growth_type=self.growth_type,
            tile_x=self.x,
            tile_y=self.y,
            planted_at_tick=self.planted_at_tick,
            mature_at_tick=self.mature_at_tick,
            stage=self.stage,
            health_checked=self.health_checked,
            remaining_yield=self.remaining_yield,
            max_yield=self.max_yield,
        )


SITE_DECAY_TICKS = 12_000  # ~2 hours of untouched site decay before 50% refund


@dataclass
class StructureState:
    id: str
    blueprint_id: str
    owner_id: str
    co_owners: list[str]
    x: int
    y: int
    width: int
    height: int
    state: str = "site"  # 'site' | 'complete'
    hp: int = 10
    max_hp: int = 80
    work_done: int = 0
    work_required: int = 3
    materials_delivered: dict[str, int] = field(default_factory=dict)
    contributors: dict[str, int] = field(default_factory=dict)
    created_tick: int = 0
    last_worked_tick: int = 0
    decay_at_tick: int = 0
    storage: dict[str, int] = field(default_factory=dict)

    def is_owner_or_co_owner(self, entity_id: str) -> bool:
        return entity_id == self.owner_id or entity_id in self.co_owners

    def footprint_tiles(self) -> list[tuple[int, int]]:
        return [
            (self.x + dx, self.y + dy)
            for dy in range(self.height)
            for dx in range(self.width)
        ]

    def distance_to(self, tx: int, ty: int) -> int:
        return min(
            max(abs(tx - fx), abs(ty - fy))
            for fx, fy in self.footprint_tiles()
        )

    def to_persisted(self) -> PersistedStructure:
        return PersistedStructure(
            id=self.id,
            blueprint_id=self.blueprint_id,
            owner_id=self.owner_id,
            co_owners=list(self.co_owners),
            tile_x=self.x,
            tile_y=self.y,
            width=self.width,
            height=self.height,
            state=self.state,
            hp=self.hp,
            max_hp=self.max_hp,
            work_done=self.work_done,
            work_required=self.work_required,
            materials_delivered=dict(self.materials_delivered),
            contributors=dict(self.contributors),
            created_tick=self.created_tick,
            last_worked_tick=self.last_worked_tick,
            decay_at_tick=self.decay_at_tick,
            storage=dict(self.storage),
        )


@dataclass
class SettlementState:
    id: str
    hall_structure_id: str
    name: str
    founder_id: str
    member_ids: list[str]
    center_x: int
    center_y: int
    claim_radius: int = 16
    created_tick: int = 0

    def contains_tile(self, tx: int, ty: int) -> bool:
        return max(abs(tx - self.center_x), abs(ty - self.center_y)) <= self.claim_radius

    def to_persisted(self) -> PersistedSettlement:
        return PersistedSettlement(
            id=self.id,
            hall_structure_id=self.hall_structure_id,
            name=self.name,
            founder_id=self.founder_id,
            member_ids=list(self.member_ids),
            center_x=self.center_x,
            center_y=self.center_y,
            claim_radius=self.claim_radius,
            created_tick=self.created_tick,
        )

    def to_view_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "hall_structure_id": self.hall_structure_id,
            "name": self.name,
            "founder_id": self.founder_id,
            "member_ids": list(self.member_ids),
            "center_x": self.center_x,
            "center_y": self.center_y,
            "claim_radius": self.claim_radius,
            "created_tick": self.created_tick,
        }


MARKET_ORDER_EXPIRY_TICKS = 6_000  # 1 simulated day


@dataclass
class MarketOrderState:
    id: str
    seller_id: str
    seller_name: str
    item_id: str
    quantity: int
    price_per_unit: int
    created_tick: int = 0
    expires_at_tick: int = 0

    def to_persisted(self) -> PersistedMarketOrder:
        return PersistedMarketOrder(
            id=self.id,
            seller_id=self.seller_id,
            seller_name=self.seller_name,
            item_id=self.item_id,
            quantity=self.quantity,
            price_per_unit=self.price_per_unit,
            created_tick=self.created_tick,
            expires_at_tick=self.expires_at_tick,
        )

    def to_view_dict(self, items: ItemRegistry, current_tick: int) -> dict[str, Any]:
        idef = items.get(self.item_id)
        return {
            "id": self.id,
            "seller_id": self.seller_id,
            "seller_name": self.seller_name,
            "item_id": self.item_id,
            "item_name": idef.name if idef else self.item_id,
            "quantity": self.quantity,
            "price_per_unit": self.price_per_unit,
            "total_price": self.quantity * self.price_per_unit,
            "created_tick": self.created_tick,
            "expires_in_ticks": max(0, self.expires_at_tick - current_tick),
        }


@dataclass
class WorldNoteState:
    id: str
    author_id: str
    author_name: str
    title: str
    body: str
    x: int
    y: int
    created_tick: int = 0
    read_count: int = 0

    def to_persisted(self) -> PersistedWorldNote:
        return PersistedWorldNote(
            id=self.id,
            author_id=self.author_id,
            author_name=self.author_name,
            title=self.title,
            body=self.body,
            tile_x=self.x,
            tile_y=self.y,
            created_tick=self.created_tick,
            read_count=self.read_count,
        )

    def to_view_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "author_id": self.author_id,
            "author_name": self.author_name,
            "title": self.title,
            "body": self.body,
            "x": self.x,
            "y": self.y,
            "created_tick": self.created_tick,
            "read_count": self.read_count,
        }


@dataclass
class GroundLootItem:
    id: str
    x: int
    y: int
    item_id: str
    quantity: int
    exclusive_entity_id: str | None
    public_at_tick: int
    despawn_at_tick: int
    source_kind: str = "drop"
    qc_tag: str | None = None

    def can_be_picked_up_by(self, entity_id: str, current_tick: int) -> bool:
        if self.exclusive_entity_id is None:
            return True
        if entity_id == self.exclusive_entity_id:
            return True
        return current_tick >= self.public_at_tick

    def to_view(self, viewer_id: str | None, current_tick: int, items: ItemRegistry) -> GroundLootView:
        """Gameplay view — never includes admin qc_tag or internal source_kind (§11.3)."""
        idef = items.get(self.item_id)
        is_pub = self.exclusive_entity_id is None or current_tick >= self.public_at_tick
        can_pick = True if viewer_id is None else self.can_be_picked_up_by(viewer_id, current_tick)
        return GroundLootView(
            id=self.id,
            x=self.x,
            y=self.y,
            item_id=self.item_id,
            name=idef.name if idef else self.item_id,
            quantity=self.quantity,
            is_public=is_pub,
            can_pickup=can_pick,
            public_in_ticks=max(0, self.public_at_tick - current_tick) if not is_pub else 0,
        )

    def to_observer_view(self, current_tick: int, items: ItemRegistry) -> GroundLootObserverView:
        idef = items.get(self.item_id)
        is_pub = self.exclusive_entity_id is None or current_tick >= self.public_at_tick
        return GroundLootObserverView(
            id=self.id,
            x=self.x,
            y=self.y,
            item_id=self.item_id,
            name=idef.name if idef else self.item_id,
            quantity=self.quantity,
            is_public=is_pub,
            can_pickup=True,
            public_in_ticks=max(0, self.public_at_tick - current_tick) if not is_pub else 0,
            source_kind=self.source_kind,
            qc_tag=self.qc_tag,
        )

    def to_persisted(self) -> PersistedGroundLoot:
        return PersistedGroundLoot(
            id=self.id,
            tile_x=self.x,
            tile_y=self.y,
            item_id=self.item_id,
            quantity=self.quantity,
            exclusive_entity_id=self.exclusive_entity_id,
            public_at_tick=self.public_at_tick,
            despawn_at_tick=self.despawn_at_tick,
            source_kind=self.source_kind,
            qc_tag=self.qc_tag,
        )


@dataclass
class SimEntity:
    """In-memory authoritative representation of any inhabitant or traditional NPC."""

    id: str
    kind: EntityKind
    name: str
    x: int
    y: int
    prev_x: int
    prev_y: int
    visual_role: VisualRole = "inhabitant"
    combat_capable: bool = True
    mortality_mode: MortalityMode = "normal"
    arrival_group_id: str | None = None
    facing: str = "s"
    processing_tier: ProcessingTier = "distant"
    hp: int = 10
    max_hp: int = 10
    coins: int = 0
    activity: str = "idle"
    path: list[tuple[int, int]] = field(default_factory=list)
    pending_interact_target: str | None = None
    pending_interact_request_id: str | None = None
    pending_gather_target: str | None = None
    pending_gather_request_id: str | None = None
    gathering_target_id: str | None = None
    gathering_next_tick: int = 0
    pending_pickup_loot_id: str | None = None
    pending_pickup_request_id: str | None = None
    combat_target_id: str | None = None
    next_attack_tick: int = 0
    dead_respawn_at_tick: int = 0
    travel_state: dict[str, Any] = field(default_factory=dict)
    connected: bool = False

    # Stage 2 character systems
    skills: SkillBook = field(default_factory=SkillBook.default_new)
    inv: InventoryState = field(default_factory=InventoryState)

    # Stage 2.5 security & admin tracking
    outlaw_until_tick: int = 0
    last_ava_combat_tick: int = -10_000
    is_admin_spawned: bool = False

    # Traditional NPC fields (None for human players & autonomous AI inhabitants)
    npc_def: NpcSpawnDef | None = None
    npc_def_customized: bool = False
    patrol_index: int = 0
    npc_next_move_tick: int = 0

    @property
    def is_alive(self) -> bool:
        return self.dead_respawn_at_tick == 0 and self.hp > 0

    @property
    def is_present_in_world(self) -> bool:
        if not self.is_alive:
            return False
        if self.kind == "player" and not self.connected:
            return False
        return True

    @property
    def is_inhabitant(self) -> bool:
        return self.kind in ("player", "ai_inhabitant")

    def sync_coins(self) -> None:
        if self.is_inhabitant:
            self.coins = self.inv.count_item("coins")

    def is_outlaw_at(self, current_tick: int) -> bool:
        return self.is_inhabitant and current_tick < self.outlaw_until_tick

    def outlaw_remaining_at(self, current_tick: int) -> int:
        if not self.is_inhabitant:
            return 0
        return max(0, self.outlaw_until_tick - current_tick)

    def bank_cooldown_remaining_at(self, current_tick: int, cooldown_ticks: int) -> int:
        if not self.is_inhabitant or cooldown_ticks <= 0:
            return 0
        return max(0, (self.last_ava_combat_tick + cooldown_ticks) - current_tick)

    def resolved_shop_id(self) -> str | None:
        if self.visual_role != "shopkeeper":
            return None
        desc = (self.npc_def.description if self.npc_def is not None else "") or ""
        m = re.search(r"\(([a-z0-9_]{2,48})\)\s*\.?\s*$", desc.strip().lower())
        if m:
            return m.group(1)
        return "barnaby_general"

    def to_public_view(self, current_tick: int = 0) -> EntityPublicView:
        npc_color = (
            self.npc_def.color
            if (self.kind == "npc" and self.npc_def is not None)
            else None
        )
        return EntityPublicView(
            id=self.id,
            name=self.name,
            visual_role=self.visual_role,
            color=npc_color,
            combat_capable=self.combat_capable,
            x=self.x,
            y=self.y,
            prev_x=self.prev_x,
            prev_y=self.prev_y,
            facing=self.facing,  # type: ignore[arg-type]
            hp=self.hp,
            max_hp=self.max_hp,
            in_combat=self.combat_target_id is not None,
            is_outlaw=self.is_outlaw_at(current_tick),
            activity=self.activity,
            path_remaining=[[px, py] for px, py in self.path],
            shop_id=self.resolved_shop_id(),
        )

    def to_observer_view(
        self, current_tick: int = 0, bank_cooldown_ticks: int = 0
    ) -> EntityObserverView:
        ndef = self.npc_def if self.kind == "npc" else None
        return EntityObserverView(
            id=self.id,
            name=self.name,
            visual_role=self.visual_role,
            color=ndef.color if ndef is not None else None,
            combat_capable=self.combat_capable,
            x=self.x,
            y=self.y,
            prev_x=self.prev_x,
            prev_y=self.prev_y,
            facing=self.facing,  # type: ignore[arg-type]
            hp=self.hp,
            max_hp=self.max_hp,
            in_combat=self.combat_target_id is not None,
            is_outlaw=self.is_outlaw_at(current_tick),
            activity=self.activity,
            path_remaining=[[px, py] for px, py in self.path],
            shop_id=self.resolved_shop_id(),
            kind=self.kind,
            mortality_mode=self.mortality_mode,
            processing_tier=self.processing_tier,
            coins=self.coins,
            connected=self.connected,
            inventory_count=len(self.inv.inventory),
            bank_count=sum(self.inv.bank.values()),
            total_level=self.skills.total_level(),
            is_admin_spawned=self.is_admin_spawned,
            outlaw_ticks_remaining=self.outlaw_remaining_at(current_tick),
            bank_cooldown_ticks_remaining=self.bank_cooldown_remaining_at(
                current_tick, bank_cooldown_ticks
            ),
            npc_type=ndef.template if ndef is not None else None,
            attack_lvl=ndef.attack_lvl if ndef is not None else None,
            defense_lvl=ndef.defense_lvl if ndef is not None else None,
            max_hit=ndef.max_hit if ndef is not None else None,
            attack_speed_ticks=ndef.attack_speed_ticks if ndef is not None else None,
            aggressive=ndef.aggressive if ndef is not None else False,
            aggro_radius=ndef.aggro_radius if ndef is not None else None,
            behavior=ndef.behavior if ndef is not None else None,
            wander_radius=ndef.wander_radius if ndef is not None else None,
            respawn_ticks=ndef.respawn_ticks if ndef is not None else None,
            description=ndef.description if ndef is not None else "",
            drops=[
                {
                    "item_id": d.item_id,
                    "min_qty": d.min_qty,
                    "max_qty": d.max_qty,
                    "chance": d.chance,
                }
                for d in ndef.drops
            ]
            if ndef is not None
            else [],
        )

    def to_self_state(
        self,
        items: ItemRegistry,
        world_map: WorldMap,
        current_tick: int,
        bank_cooldown_ticks: int,
        pending_trades: list[TradeOfferView] | None = None,
    ) -> SelfStateView:
        atk_b, str_b, def_b, _ = self.inv.combat_bonuses(items)
        zone = world_map.get_security_zone(self.x, self.y)
        return SelfStateView(
            entity_id=self.id,
            hp=self.hp,
            max_hp=self.max_hp,
            coins=self.coins,
            in_combat=self.combat_target_id is not None,
            combat_target_id=self.combat_target_id,
            attack_bonus=atk_b,
            strength_bonus=str_b,
            defense_bonus=def_b,
            security_zone=zone.level,
            security_zone_name=zone.name,
            is_outlaw=self.is_outlaw_at(current_tick),
            outlaw_ticks_remaining=self.outlaw_remaining_at(current_tick),
            bank_cooldown_ticks_remaining=self.bank_cooldown_remaining_at(
                current_tick, bank_cooldown_ticks
            ),
            inventory_capacity=INVENTORY_CAPACITY,
            inventory=self.inv.to_inventory_views(items),
            equipment=dict(self.inv.equipment),
            bank=self.inv.to_bank_views(items),
            skills=self.skills.to_views(),
            pending_trades=list(pending_trades or []),
        )

    def to_persisted(self) -> PersistedEntity:
        active_task: dict[str, Any] = {}
        if self.path:
            active_task["path"] = [[px, py] for px, py in self.path]
        if self.pending_interact_target:
            active_task["pending_interact_target"] = self.pending_interact_target
        if self.pending_interact_request_id:
            active_task["pending_interact_request_id"] = self.pending_interact_request_id
        if self.gathering_target_id:
            active_task["gathering_target_id"] = self.gathering_target_id
            active_task["gathering_next_tick"] = self.gathering_next_tick
        if self.dead_respawn_at_tick > 0:
            active_task["dead_respawn_at_tick"] = self.dead_respawn_at_tick
        if self.outlaw_until_tick > 0:
            active_task["outlaw_until_tick"] = self.outlaw_until_tick
        if self.last_ava_combat_tick > -10_000:
            active_task["last_ava_combat_tick"] = self.last_ava_combat_tick
        if self.is_admin_spawned:
            active_task["is_admin_spawned"] = True
        if (self.is_admin_spawned or self.npc_def_customized) and self.npc_def is not None:
            active_task["admin_npc_def"] = _npc_def_to_dict(self.npc_def)
            if self.npc_def_customized:
                active_task["npc_def_customized"] = True
        return PersistedEntity(
            id=self.id,
            kind=self.kind,
            name=self.name,
            mortality_mode=self.mortality_mode,
            arrival_group_id=self.arrival_group_id,
            tile_x=self.x,
            tile_y=self.y,
            facing=self.facing,
            processing_tier=self.processing_tier,
            hp=self.hp,
            max_hp=self.max_hp,
            coins=self.coins,
            activity=self.activity,
            active_task=active_task,
            travel_state=dict(self.travel_state),
        )

    @classmethod
    def from_persisted(
        cls,
        row: PersistedEntity,
        skills: SkillBook,
        inv: InventoryState,
    ) -> SimEntity:
        raw_path = row.active_task.get("path", [])
        path = [(int(p[0]), int(p[1])) for p in raw_path]
        is_admin = bool(row.active_task.get("is_admin_spawned", False))
        is_customized = bool(row.active_task.get("npc_def_customized", False))
        raw_admin_npc = row.active_task.get("admin_npc_def")
        admin_npc_def = _npc_def_from_dict(raw_admin_npc) if isinstance(raw_admin_npc, dict) else None
        ent = cls(
            id=row.id,
            kind=row.kind,  # type: ignore[arg-type]
            name=row.name,
            x=row.tile_x,
            y=row.tile_y,
            prev_x=row.tile_x,
            prev_y=row.tile_y,
            visual_role="inhabitant",
            mortality_mode=row.mortality_mode,  # type: ignore[arg-type]
            arrival_group_id=row.arrival_group_id,
            facing=row.facing,
            processing_tier=row.processing_tier,  # type: ignore[arg-type]
            hp=row.hp,
            max_hp=row.max_hp,
            coins=row.coins,
            activity=row.activity,
            path=path,
            pending_interact_target=row.active_task.get("pending_interact_target"),
            pending_interact_request_id=row.active_task.get("pending_interact_request_id"),
            gathering_target_id=row.active_task.get("gathering_target_id"),
            gathering_next_tick=int(row.active_task.get("gathering_next_tick", 0)),
            dead_respawn_at_tick=int(row.active_task.get("dead_respawn_at_tick", 0)),
            outlaw_until_tick=int(row.active_task.get("outlaw_until_tick", 0)),
            last_ava_combat_tick=int(row.active_task.get("last_ava_combat_tick", -10_000)),
            is_admin_spawned=is_admin,
            npc_def=admin_npc_def,
            npc_def_customized=is_customized,
            travel_state=dict(row.travel_state),
            connected=False,
            skills=skills,
            inv=inv,
        )
        if admin_npc_def is not None:
            role = (admin_npc_def.visual_role or admin_npc_def.template or "goblin").strip().lower()
            ent.visual_role = "beast" if role == "inhabitant" else role
            ent.combat_capable = admin_npc_def.combat_capable
        ent.sync_coins()
        return ent


def format_world_time(total_minutes: float) -> WorldTimeView:
    """Convert cumulative simulated minutes into Day / HH:MM / phase."""
    day = int(total_minutes // 1440) + 1
    day_minutes = total_minutes % 1440
    hour = int(day_minutes // 60)
    minute = int(day_minutes % 60)
    if 5 <= hour <= 6:
        phase: DayPhase = "dawn"
    elif 7 <= hour <= 17:
        phase = "day"
    elif 18 <= hour <= 20:
        phase = "dusk"
    else:
        phase = "night"
    return WorldTimeView(
        day=day,
        hour=hour,
        minute=minute,
        total_minutes=round(total_minutes, 3),
        phase=phase,
        formatted=f"Day {day} — {hour:02d}:{minute:02d} ({phase.capitalize()})",
    )


def _compute_facing(dx: int, dy: int, fallback: str) -> str:
    if abs(dx) >= abs(dy) and dx != 0:
        return "e" if dx > 0 else "w"
    if dy != 0:
        return "s" if dy > 0 else "n"
    return fallback


TickListener = Callable[[int, list[WorldEventView]], Awaitable[None]]
ActionResultListener = Callable[[ActionResult], Awaitable[None]]


class WorldEngine:
    """
    Authoritative, headless World Simulation Engine (§4.1–4.2, §5.1–5.3).
    Runs independently of whether any client is connected.
    """

    def __init__(
        self,
        config: ServerConfig,
        world_map: WorldMap,
        db: WorldDatabase,
        rng_seed: int | None = None,
    ) -> None:
        self.config = config
        self.world_map = world_map
        self.db = db
        self.rng = random.Random(rng_seed)

        self.items = ItemRegistry.from_json_file(config.items_path)
        self.asset_types = AssetTypeRegistry.from_json_file(config.resources_path)
        self.blueprint_registry = StructureBlueprintRegistry.from_json_file(config.structures_path)
        self.recipes = RecipeRegistry.from_json_file(config.recipes_path)
        self.resource_types: dict[str, ResourceTypeDef] = self.asset_types.resource_types_dict()
        raw_npc_spawns: list[NpcSpawnDef] = load_npc_spawns(config.npcs_path)
        ox, oy = world_map.legacy_offset
        self.npc_spawns: list[NpcSpawnDef] = []
        for ndef in raw_npc_spawns:
            if ox != 0 or oy != 0:
                shifted_patrol = tuple((px + ox, py + oy) for px, py in ndef.patrol_points)
                self.npc_spawns.append(
                    NpcSpawnDef(
                        id=ndef.id,
                        template=ndef.template,
                        name=ndef.name,
                        x=ndef.x + ox,
                        y=ndef.y + oy,
                        behavior=ndef.behavior,
                        patrol_points=shifted_patrol,
                        wander_radius=ndef.wander_radius,
                        aggressive=ndef.aggressive,
                        combat_capable=ndef.combat_capable,
                        aggro_radius=ndef.aggro_radius,
                        max_hp=ndef.max_hp,
                        attack_lvl=ndef.attack_lvl,
                        defense_lvl=ndef.defense_lvl,
                        max_hit=ndef.max_hit,
                        attack_speed_ticks=ndef.attack_speed_ticks,
                        respawn_ticks=ndef.respawn_ticks,
                        description=ndef.description,
                        drops=ndef.drops,
                        visual_role=ndef.visual_role,
                        color=ndef.color,
                    )
                )
            else:
                self.npc_spawns.append(ndef)
        for raw_extra in world_map.extra_npcs:
            self.npc_spawns.append(_npc_def_from_dict(raw_extra))

        self.npc_types = NpcTypeRegistry.from_npc_spawns(self.npc_spawns)
        self.npc_templates: dict[str, NpcSpawnDef] = {}
        for ndef in self.npc_spawns:
            self.npc_templates.setdefault(ndef.template, ndef)

        self._terrain_version: int = 1
        self.world_map.add_chunk_dirty_callback(self._on_chunk_dirty)

        self.meta = PersistedWorldMeta(time_scale=config.time_scale)
        self.entities: dict[str, SimEntity] = {}
        self.resource_states: dict[str, ResourceNodeState] = {}
        self.planted_trees: dict[str, PlantedTreeState] = {}
        self.structures: dict[str, StructureState] = {}
        self.settlements: dict[str, SettlementState] = {}
        self.market_orders: dict[str, MarketOrderState] = {}
        self.world_notes: dict[str, WorldNoteState] = {}
        self._market_volume_coins: int = 0
        self._market_trade_count: int = 0
        self._market_item_volume: dict[str, int] = {}
        self._watchtower_cooldowns: dict[str, int] = {}
        self.sprite_catalog: dict[str, Any] = {"assets": {}, "npcs": {}, "items": {}, "agent_skins": []}
        self.shops: dict[str, dict[str, Any]] = {}
        self.notice_motd: dict[str, Any] = {
            "message": "",
            "author": "Town Crier",
            "updated_tick": 0,
            "urgent": False,
            "notice_id": 0,
        }
        self.named_areas: dict[str, dict[str, Any]] = {}
        self.world_wishlist: dict[str, dict[str, Any]] = {}
        self._dirty_wishlist_ids: set[str] = set()
        self.ground_loot: dict[str, GroundLootItem] = {}
        self.inhabitant_stats: dict[str, dict[str, int]] = {}
        self.qc_tracked_items: dict[str, dict[str, Any]] = {}
        self.pending_trades: dict[str, PendingTradeOffer] = {}

        self.recent_events: deque[WorldEventView] = deque(maxlen=100)
        self._pending_db_events: list[PersistedEvent] = []
        self._tick_events: list[WorldEventView] = []
        self._pending_action_results: list[ActionResult] = []
        self._dirty_object_ids: set[str] = set()
        self._removed_object_ids: set[str] = set()
        self._world_planted_tree_cap: int = self._compute_world_tree_cap()

        self._tick_listeners: list[TickListener] = []
        self._action_result_listeners: list[ActionResultListener] = []
        self._agent_metrics_provider: Callable[[], dict[str, Any]] | None = None
        self._loop_task: asyncio.Task[None] | None = None
        self._running = False
        self._ticks_since_checkpoint = 0

    def _compute_world_tree_cap(self) -> int:
        """World-wide planted tree cap: 1 per 200 walkable tiles (minimum 12)."""
        walkable = 0
        walkable_bytes = {ord(code) for code, td in self.world_map.tile_legend.items() if td.walkable}
        for chunk in self.world_map.chunk_store.chunks.values():
            for wb in walkable_bytes:
                walkable += chunk.tiles.count(wb)
        return max(12, walkable // 200)

    def _on_chunk_dirty(self, _cx: int, _cy: int) -> None:
        self._terrain_version += 1

    def add_tick_listener(self, listener: TickListener) -> None:
        self._tick_listeners.append(listener)

    def add_action_result_listener(self, listener: ActionResultListener) -> None:
        self._action_result_listeners.append(listener)

    def set_agent_metrics_provider(self, provider: Callable[[], dict[str, Any]]) -> None:
        self._agent_metrics_provider = provider

    async def initialize(self) -> None:
        """Connect SQLite, load persisted state (or initialize a fresh world), and spawn NPCs."""
        await self.db.connect()
        existed = await self._load_world_state_from_db()

        if existed:
            self._record_event(
                event_type="world_resumed",
                summary=f"World resumed cleanly at tick {self.meta.current_tick} ({self.world_time.formatted}).",
                payload={"previous_wall_clock_utc": self.meta.last_wall_clock_utc},
            )
        else:
            self._record_event(
                event_type="world_initialized",
                summary=f"{self.world_map.region_name} awakened at {self.world_time.formatted}.",
            )
        await self.save_checkpoint()

    async def _load_world_state_from_db(
        self, connected_entity_ids: set[str] | None = None
    ) -> bool:
        """Load full world state from the currently open SQLite database into memory."""
        self.entities.clear()
        self.planted_trees.clear()
        self.structures.clear()
        self.settlements.clear()
        self.market_orders.clear()
        self.world_notes.clear()
        self._watchtower_cooldowns.clear()
        self.ground_loot.clear()
        self.inhabitant_stats.clear()
        self.qc_tracked_items.clear()
        self.pending_trades.clear()
        self.recent_events.clear()
        self._pending_db_events.clear()
        self._tick_events.clear()
        self._pending_action_results.clear()
        self._dirty_object_ids.clear()
        self._removed_object_ids.clear()

        # Reset and replay persisted terrain overrides, custom items, asset types, NPC types, blueprints, recipes, and world objects
        self.world_map.reset_to_base_terrain()
        for tx, ty, tcode in await self.db.load_terrain_overrides():
            if self.world_map.in_bounds(tx, ty) and tcode in self.world_map.tile_legend:
                self.world_map.set_tile(tx, ty, tcode)
        self._terrain_version += 1
        self.world_map.reset_to_base_objects()
        self.items.reset_to_base_items()
        self.asset_types.reset_to_base_assets()
        self.npc_types.reset_to_base_npc_types()
        self.blueprint_registry.reset_to_base()
        self.recipes.reset_to_base()

        for item_row in await self.db.load_custom_items():
            if item_row["removed"]:
                self.items.remove_item(item_row["id"])
            else:
                self.items.upsert_item(item_row["id"], item_row["item"])

        for asset_row in await self.db.load_custom_asset_types():
            if asset_row["removed"]:
                self.asset_types.remove_asset(asset_row["id"])
            else:
                self.asset_types.upsert_asset(asset_row["id"], asset_row["asset"])
        self.resource_types = self.asset_types.resource_types_dict()

        for npc_type_row in await self.db.load_custom_npc_types():
            if npc_type_row["removed"]:
                self.npc_types.remove_npc_type(npc_type_row["id"])
            else:
                self.npc_types.upsert_npc_type(npc_type_row["id"], npc_type_row["npc_type"])

        for bp_row in await self.db.load_custom_structures():
            if bp_row["removed"]:
                self.blueprint_registry.remove(bp_row["id"])
            else:
                self.blueprint_registry.upsert(bp_row["id"], bp_row["blueprint"])

        for rec_row in await self.db.load_custom_recipes():
            if rec_row["removed"]:
                self.recipes.remove(rec_row["id"])
            else:
                self.recipes.upsert(rec_row["id"], rec_row["recipe"])

        # Stage 4B.5: Load persisted sprite assignments, shop stock, and Notice Board MOTD
        self.sprite_catalog = {"assets": {}, "npcs": {}, "items": {}, "agent_skins": []}
        for srow in await self.db.load_sprite_assignments():
            tk = srow["target_kind"]
            tid = srow["target_id"]
            if tk == "asset":
                self.sprite_catalog["assets"][tid] = srow["data_url"]
            elif tk == "npc":
                self.sprite_catalog["npcs"][tid] = srow["data_url"]
            elif tk == "item":
                self.sprite_catalog["items"][tid] = srow["data_url"]
            elif tk == "agent_skin":
                self.sprite_catalog["agent_skins"].append(
                    {
                        "id": tid,
                        "data_url": srow["data_url"],
                        "archetype": srow["archetype"],
                        "primary_color": srow["primary_color"],
                        "secondary_color": srow["secondary_color"],
                    }
                )

        self.shops = {}
        for sh_row in await self.db.load_shop_stock():
            sid = sh_row["shop_id"]
            shop = self.shops.setdefault(sid, {"shop_id": sid, "name": sh_row["shop_name"], "stock": {}})
            shop["name"] = sh_row["shop_name"]
            shop["stock"][sh_row["item_id"]] = {
                "item_id": sh_row["item_id"],
                "buy_price": sh_row["buy_price"],
                "sell_price": sh_row["sell_price"],
                "quantity": sh_row["quantity"],
                "max_quantity": sh_row["max_quantity"],
            }
        if "barnaby_general" not in self.shops:
            default_stock = [
                ("bronze_axe", 25, 10, 5, 5),
                ("bronze_pickaxe", 25, 10, 5, 5),
                ("small_fishing_net", 15, 6, 5, 5),
                ("saw", 30, 12, 5, 5),
                ("hammer", 25, 10, 5, 5),
                ("bronze_nails", 2, 1, 100, 100),
                ("parchment", 6, 2, 20, 20),
                ("bread", 14, 6, 12, 12),
                ("pine_seed", 28, 12, 6, 6),
            ]
            barnaby = {"shop_id": "barnaby_general", "name": "Barnaby's General Store", "stock": {}}
            for iid, bp, sp, qty, mqty in default_stock:
                if self.items.get(iid) is not None:
                    barnaby["stock"][iid] = {
                        "item_id": iid,
                        "buy_price": bp,
                        "sell_price": sp,
                        "quantity": qty,
                        "max_quantity": mqty,
                    }
            self.shops["barnaby_general"] = barnaby

        self.notice_motd = await self.db.load_notice_motd()

        loaded_areas = await self.db.load_named_areas()
        if not loaded_areas:
            sx, sy = self.world_map.spawn_tile
            default_area = {
                "id": "ashbrook_village",
                "name": "Ashbrook Village",
                "x": int(sx),
                "y": int(sy),
                "radius": 16,
                "description": "The starting village square, bank sanctuary, and market.",
            }
            await self.db.upsert_named_area(
                default_area["id"],
                default_area["name"],
                default_area["x"],
                default_area["y"],
                default_area["radius"],
                default_area["description"],
            )
            loaded_areas = [default_area]
        self.named_areas = {a["id"]: a for a in loaded_areas}

        loaded_wishlist = await self.db.load_wishlist()
        self.world_wishlist = {w["id"]: w for w in loaded_wishlist}

        self.meta, existed = await self.db.load_or_init_meta(
            self.config.time_scale,
            map_width=self.world_map.width,
            map_height=self.world_map.height,
            coord_offset=self.world_map.legacy_offset,
        )
        if existed:
            await self.db.migrate_legacy_coordinates_if_needed(
                target_width=self.world_map.width,
                target_height=self.world_map.height,
                legacy_offset=self.world_map.legacy_offset,
            )

        for row in await self.db.load_custom_world_objects():
            if row["removed"]:
                self.world_map.remove_object(row["id"])
            else:
                self.world_map.add_object(
                    WorldObject(
                        id=row["id"],
                        kind=row["kind"],
                        name=row["name"],
                        x=row["x"],
                        y=row["y"],
                        blocks_movement=row["blocks_movement"],
                        interact_range=row["interact_range"],
                        tags=list(row["tags"]),
                        description=row["description"],
                        interact_message=row["interact_message"],
                    )
                )

        for pt_row in await self.db.load_planted_trees():
            if not self.world_map.in_bounds(pt_row.tile_x, pt_row.tile_y):
                continue
            pt = PlantedTreeState(
                id=pt_row.id,
                owner_id=pt_row.owner_id,
                seed_item_id=pt_row.seed_item_id,
                tree_kind=pt_row.tree_kind,
                growth_type=pt_row.growth_type,
                x=pt_row.tile_x,
                y=pt_row.tile_y,
                planted_at_tick=pt_row.planted_at_tick,
                mature_at_tick=pt_row.mature_at_tick,
                stage=pt_row.stage,
                health_checked=pt_row.health_checked,
                remaining_yield=pt_row.remaining_yield,
                max_yield=pt_row.max_yield,
            )
            pt.stage = pt.compute_stage(self.meta.current_tick)
            self.planted_trees[pt.id] = pt
            adef = self.asset_types.get(pt.tree_kind)
            base_name = adef.name if adef else pt.tree_kind.replace("_", " ").title()
            self.world_map.add_object(
                WorldObject(
                    id=pt.id,
                    kind=pt.tree_kind,
                    name=pt.display_name(base_name),
                    x=pt.x,
                    y=pt.y,
                    blocks_movement=True,
                    interact_range=1,
                    tags=["planted", "farming", f"owner:{pt.owner_id}", f"stage:{pt.stage}"],
                    description=f"A {pt.stage} {base_name.lower()} planted by an inhabitant.",
                    interact_message=f"You examine the {pt.display_name(base_name).lower()}.",
                )
            )

        for st_row in await self.db.load_structures():
            if not self.world_map.in_bounds(st_row.tile_x, st_row.tile_y):
                continue
            st = StructureState(
                id=st_row.id,
                blueprint_id=st_row.blueprint_id,
                owner_id=st_row.owner_id,
                co_owners=list(st_row.co_owners),
                x=st_row.tile_x,
                y=st_row.tile_y,
                width=st_row.width,
                height=st_row.height,
                state=st_row.state,
                hp=st_row.hp,
                max_hp=st_row.max_hp,
                work_done=st_row.work_done,
                work_required=st_row.work_required,
                materials_delivered=dict(st_row.materials_delivered),
                contributors=dict(st_row.contributors),
                created_tick=st_row.created_tick,
                last_worked_tick=st_row.last_worked_tick,
                decay_at_tick=st_row.decay_at_tick,
                storage=dict(st_row.storage),
            )
            self.structures[st.id] = st
            self._attach_structure_object(st)
            bp = self.blueprint_registry.get(st.blueprint_id)
            if st.state == "complete" and bp is not None and bp.requires_water:
                for fx, fy in st.footprint_tiles():
                    self.world_map.set_tile(fx, fy, "b")

        for sm_row in await self.db.load_settlements():
            if sm_row.hall_structure_id not in self.structures:
                continue
            sm = SettlementState(
                id=sm_row.id,
                hall_structure_id=sm_row.hall_structure_id,
                name=sm_row.name,
                founder_id=sm_row.founder_id,
                member_ids=list(sm_row.member_ids),
                center_x=sm_row.center_x,
                center_y=sm_row.center_y,
                claim_radius=sm_row.claim_radius,
                created_tick=sm_row.created_tick,
            )
            self.settlements[sm.id] = sm

        for mo_row in await self.db.load_market_orders():
            self.market_orders[mo_row.id] = MarketOrderState(
                id=mo_row.id,
                seller_id=mo_row.seller_id,
                seller_name=mo_row.seller_name,
                item_id=mo_row.item_id,
                quantity=mo_row.quantity,
                price_per_unit=mo_row.price_per_unit,
                created_tick=mo_row.created_tick,
                expires_at_tick=mo_row.expires_at_tick,
            )

        for wn_row in await self.db.load_world_notes():
            if not self.world_map.in_bounds(wn_row.tile_x, wn_row.tile_y):
                continue
            wn = WorldNoteState(
                id=wn_row.id,
                author_id=wn_row.author_id,
                author_name=wn_row.author_name,
                title=wn_row.title,
                body=wn_row.body,
                x=wn_row.tile_x,
                y=wn_row.tile_y,
                created_tick=wn_row.created_tick,
                read_count=wn_row.read_count,
            )
            self.world_notes[wn.id] = wn
            self._attach_note_object(wn)

        self.resource_states = {
            obj.id: ResourceNodeState(object_id=obj.id)
            for obj in self.world_map.objects.values()
            if obj.kind in self.resource_types
        }

        persisted_skills = await self.db.load_skills()
        persisted_stats = await self.db.load_inhabitant_stats()
        persisted_items = await self.db.load_items()
        persisted_resources = await self.db.load_resources()
        persisted_loot = await self.db.load_ground_loot()

        for eid, stat_map in persisted_stats.items():
            self.inhabitant_stats[eid] = dict(stat_map)

        for obj_id, res_row in persisted_resources.items():
            if obj_id in self.resource_states:
                self.resource_states[obj_id] = ResourceNodeState(
                    object_id=obj_id,
                    depleted=res_row.depleted,
                    respawn_at_tick=res_row.respawn_at_tick,
                )

        for loot_row in persisted_loot:
            if loot_row.despawn_at_tick > self.meta.current_tick:
                item_obj = GroundLootItem(
                    id=loot_row.id,
                    x=loot_row.tile_x,
                    y=loot_row.tile_y,
                    item_id=loot_row.item_id,
                    quantity=loot_row.quantity,
                    exclusive_entity_id=loot_row.exclusive_entity_id,
                    public_at_tick=loot_row.public_at_tick,
                    despawn_at_tick=loot_row.despawn_at_tick,
                    source_kind=loot_row.source_kind,
                    qc_tag=loot_row.qc_tag,
                )
                self.ground_loot[loot_row.id] = item_obj
                if loot_row.qc_tag:
                    idef = self.items.get(loot_row.item_id)
                    self.qc_tracked_items[loot_row.qc_tag] = {
                        "qc_tag": loot_row.qc_tag,
                        "loot_id": loot_row.id,
                        "item_id": loot_row.item_id,
                        "item_name": idef.name if idef else loot_row.item_id,
                        "quantity": loot_row.quantity,
                        "spawn_x": loot_row.tile_x,
                        "spawn_y": loot_row.tile_y,
                        "spawned_tick": loot_row.public_at_tick,
                        "status": "on_ground",
                        "holder_id": None,
                        "holder_name": None,
                        "picked_up_tick": None,
                    }

        npc_defs_by_id = {d.id: d for d in self.npc_spawns}
        connected_ids = connected_entity_ids or set()
        for row in await self.db.load_entities():
            sk = SkillBook.from_persisted(persisted_skills.get(row.id))
            inv = InventoryState.from_persisted(persisted_items.get(row.id))
            ent = SimEntity.from_persisted(row, skills=sk, inv=inv)
            if ent.kind == "npc" and ent.id in npc_defs_by_id:
                if not ent.npc_def_customized or ent.npc_def is None:
                    ndef = npc_defs_by_id[ent.id]
                    ent.npc_def = ndef
                    ent.visual_role = ndef.visual_role or ndef.template
                    ent.combat_capable = ndef.combat_capable
            elif ent.is_inhabitant:
                ent.visual_role = "inhabitant"
                ent.max_hp = ent.skills.level("hitpoints")
                ent.hp = min(ent.hp, ent.max_hp)
                if ent.id in connected_ids:
                    ent.connected = True
                # Ensure legacy Stage 1 entities get starter items if completely empty
                if not ent.inv.inventory and not any(ent.inv.equipment.values()) and not ent.inv.bank:
                    ent.inv = InventoryState.create_starter(self.items)
                    ent.sync_coins()

            if not self.world_map.is_walkable(ent.x, ent.y):
                ent.x, ent.y = self.world_map.spawn_tile
                ent.prev_x, ent.prev_y = ent.x, ent.y
                ent.path.clear()
                ent.activity = "idle"
            self.entities[ent.id] = ent

        # Ensure all scripted traditional NPCs exist in the world
        self._ensure_traditional_npcs()

        for ev in await self.db.load_recent_events(limit=50):
            self.recent_events.append(
                WorldEventView(
                    id=ev.id,
                    tick=ev.tick,
                    event_type=ev.event_type,
                    actor_id=ev.actor_id,
                    x=ev.x,
                    y=ev.y,
                    summary=ev.summary,
                    payload=ev.payload,
                )
            )
        self._update_processing_tiers()
        return existed

    def _ensure_traditional_npcs(self) -> None:
        for ndef in self.npc_spawns:
            if ndef.id in self.entities:
                continue
            npc = SimEntity(
                id=ndef.id,
                kind="npc",
                name=ndef.name,
                x=ndef.x,
                y=ndef.y,
                prev_x=ndef.x,
                prev_y=ndef.y,
                visual_role=ndef.template,  # type: ignore[arg-type]
                combat_capable=ndef.combat_capable,
                hp=ndef.max_hp,
                max_hp=ndef.max_hp,
                activity="patrolling" if ndef.behavior == "patrol" else "idle",
                npc_def=ndef,
                npc_next_move_tick=self.current_tick + self.rng.randint(2, 8),
            )
            self.entities[npc.id] = npc

    async def shutdown(self) -> None:
        await self.stop_loop()
        self._record_event(
            event_type="world_shutdown",
            summary=f"World checkpoint saved cleanly at tick {self.meta.current_tick}.",
        )
        await self.save_checkpoint()
        await self.db.close()

    @property
    def current_tick(self) -> int:
        return self.meta.current_tick

    @property
    def world_time(self) -> WorldTimeView:
        return format_world_time(self.meta.world_time_minutes)

    @property
    def paused(self) -> bool:
        return self.meta.paused

    def set_paused(self, paused: bool) -> None:
        if self.meta.paused != paused:
            self.meta.paused = paused
            state = "paused" if paused else "resumed"
            self._record_event(
                event_type=f"sim_{state}",
                summary=f"Simulation {state} via administrative controls at tick {self.current_tick}.",
            )

    def set_time_scale(self, time_scale: float) -> None:
        clamped = max(1.0, min(1440.0, float(time_scale)))
        self.meta.time_scale = clamped
        self._record_event(
            event_type="time_scale_changed",
            summary=f"World clock scale set to {clamped:.1f}x.",
            payload={"time_scale": clamped},
        )

    def ensure_entity(
        self,
        entity_id: str,
        name: str,
        kind: EntityKind = "player",
        spawn_xy: tuple[int, int] | None = None,
        mortality_mode: MortalityMode = "normal",
        arrival_group_id: str | None = None,
    ) -> SimEntity:
        """Get an existing inhabitant or register a new one with starter skills & gear."""
        existing = self.entities.get(entity_id)
        if existing is not None:
            if name and existing.name != name:
                existing.name = name
            return existing

        sx, sy = spawn_xy or self.world_map.spawn_tile
        if not self.world_map.is_walkable(sx, sy):
            sx, sy = self.world_map.spawn_tile

        skills = SkillBook.default_new()
        inv = InventoryState.create_starter(self.items) if kind != "npc" else InventoryState()
        if kind != "npc" and inv.count_item("coins") == 0 and STARTER_COINS > 0:
            inv.add_item(self.items, "coins", STARTER_COINS)
        max_hp = skills.level("hitpoints")
        entity = SimEntity(
            id=entity_id,
            kind=kind,
            name=name,
            x=sx,
            y=sy,
            prev_x=sx,
            prev_y=sy,
            visual_role="inhabitant",
            mortality_mode=mortality_mode,
            arrival_group_id=arrival_group_id,
            hp=max_hp,
            max_hp=max_hp,
            skills=skills,
            inv=inv,
        )
        entity.sync_coins()
        self.entities[entity_id] = entity
        self._record_event(
            event_type="inhabitant_arrived",
            actor_id=entity_id,
            x=sx,
            y=sy,
            summary=f"{name} arrived in {self.world_map.region_name} at ({sx}, {sy}).",
        )
        self._update_processing_tiers()
        return entity

    def set_entity_connected(self, entity_id: str, connected: bool) -> None:
        ent = self.entities.get(entity_id)
        if ent is not None:
            ent.connected = connected
            if not connected and ent.kind == "player":
                self._clear_active_tasks(ent)
                ent.activity = "offline"
                for other in self.entities.values():
                    if other.combat_target_id == entity_id:
                        other.combat_target_id = None
            elif connected and ent.kind == "player" and ent.activity == "offline":
                ent.activity = "idle"
            self._update_processing_tiers()

    async def remove_player(self, entity_id: str) -> dict[str, Any]:
        """Permanently delete a human player character (e.g., duplicate Visitor) from simulation and DB."""
        ent = self.entities.get(entity_id)
        if ent is None or ent.kind != "player":
            return {"ok": False, "error": f"Player entity '{entity_id}' not found."}
        self._clear_active_tasks(ent)
        for other in self.entities.values():
            if other.combat_target_id == entity_id:
                other.combat_target_id = None
        for tid in [
            t.trade_id
            for t in self.pending_trades.values()
            if t.from_entity_id == entity_id or t.to_entity_id == entity_id
        ]:
            self.pending_trades.pop(tid, None)
        name = ent.name
        self.entities.pop(entity_id, None)
        await self.db.delete_entity(entity_id)
        self._update_processing_tiers()
        return {"ok": True, "entity_id": entity_id, "name": name}

    def _clear_active_tasks(self, actor: SimEntity) -> None:
        actor.path.clear()
        actor.pending_interact_target = None
        actor.pending_interact_request_id = None
        actor.pending_gather_target = None
        actor.pending_gather_request_id = None
        actor.gathering_target_id = None
        actor.pending_pickup_loot_id = None
        actor.pending_pickup_request_id = None
        actor.combat_target_id = None

    # ------------------------------------------------------------------
    # Shared Action Interface (§4.2) — identical for Players & AI Agents
    # ------------------------------------------------------------------
    def submit_action(self, actor_id: str, req: ActionRequest) -> ActionResult:
        actor = self.entities.get(actor_id)
        if actor is None or not actor.is_alive:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor_id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="UNKNOWN_ACTOR",
                message="Character is unavailable in the simulation.",
            )

        handlers = {
            "stop": self._handle_stop,
            "move_to": self._handle_move_to,
            "inspect": self._handle_inspect,
            "interact": self._handle_interact,
            "gather": self._handle_gather,
            "attack": self._handle_attack,
            "flee": self._handle_flee,
            "eat": self._handle_eat,
            "equip": self._handle_equip,
            "unequip": self._handle_unequip,
            "drop": self._handle_drop,
            "pickup": self._handle_pickup,
            "bank_deposit": self._handle_bank_deposit,
            "bank_withdraw": self._handle_bank_withdraw,
            "say": self._handle_say,
            "whisper": self._handle_whisper,
            "rest": self._handle_rest,
            "give_item": self._handle_give_item,
            "trade_offer": self._handle_trade_offer,
            "trade_accept": self._handle_trade_accept,
            "trade_decline": self._handle_trade_decline,
            "plant": self._handle_plant,
            "check_tree": self._handle_check_tree,
            "buy": self._handle_buy,
            "sell": self._handle_sell,
            "saw_plank": self._handle_saw_plank,
            "smith": self._handle_smith,
            "place_blueprint": self._handle_place_blueprint,
            "build": self._handle_build,
            "repair": self._handle_repair,
            "store": self._handle_store,
            "retrieve": self._handle_retrieve,
            "attack_structure": self._handle_attack_structure,
            "cook": self._handle_cook,
            "craft": self._handle_craft,
            "market_list": self._handle_market_list,
            "market_buy": self._handle_market_buy,
            "market_cancel": self._handle_market_cancel,
            "write_note": self._handle_write_note,
            "read_note": self._handle_read_note,
            "claim_structure": self._handle_claim_structure,
        }
        handler = handlers.get(req.action)
        if handler is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor_id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="UNSUPPORTED_ACTION",
                message=f"Unsupported action '{req.action}'.",
            )
        res = handler(actor, req)
        self._record_wishlist_from_action_result(actor, req, res)
        return res

    def _handle_stop(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        self._clear_active_tasks(actor)
        actor.activity = "idle"
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message="Stopped current activity.",
        )

    def _handle_move_to(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        try:
            tx = int(req.params["x"])
            ty = int(req.params["y"])
        except (KeyError, TypeError, ValueError):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_PARAMS",
                message="move_to requires integer 'x' and 'y' tile coordinates.",
            )

        if not self.world_map.in_bounds(tx, ty):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_OUT_OF_BOUNDS",
                message=f"Tile ({tx}, {ty}) is outside the world bounds.",
            )

        if not self.world_map.is_walkable(tx, ty, entity_id=actor.id):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_WALKABLE",
                message=f"Tile ({tx}, {ty}) cannot be walked onto.",
            )

        path = find_path(self.world_map, (actor.x, actor.y), (tx, ty), entity_id=actor.id)
        if path is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NO_PATH_FOUND",
                message=f"No walkable route exists to ({tx}, {ty}).",
            )

        self._clear_active_tasks(actor)
        actor.path = path
        if not path:
            actor.activity = "idle"
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="completed",
                message=f"Already standing at ({tx}, {ty}).",
                details={"x": tx, "y": ty, "path_length": 0},
            )

        actor.activity = "moving"
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="accepted",
            message=f"Walking toward ({tx}, {ty}).",
            details={"destination": [tx, ty], "path_length": len(path)},
        )

    def _handle_inspect(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        target_id = req.params.get("target_id")
        if target_id:
            tid = str(target_id)
            obj = self.world_map.get_object(tid)
            if obj is not None:
                dist = self.world_map.chebyshev_distance(actor.x, actor.y, obj.x, obj.y)
                if dist > INSPECT_MAX_RANGE:
                    return ActionResult(
                        request_id=req.request_id,
                        actor_id=actor.id,
                        tick_resolved=self.current_tick,
                        status="rejected",
                        reason_code="OUT_OF_SIGHT_RANGE",
                        message=f"{obj.name} is too far away to inspect clearly.",
                        details={"distance": dist, "max_range": INSPECT_MAX_RANGE},
                    )
                res_state = self.resource_states.get(obj.id)
                res_def = self.resource_types.get(obj.kind)
                if res_state and res_state.depleted and res_def:
                    msg = f"{res_def.depleted_name}: Currently depleted; will regrow over time."
                    available = False
                elif res_def:
                    msg = (
                        f"{obj.name}: {obj.description} "
                        f"(Requires {res_def.skill.capitalize()} lvl {res_def.req_level} and {res_def.tool_tag.replace('_', ' ')})."
                    )
                    available = True
                else:
                    msg = f"{obj.name}: {obj.description}"
                    available = True
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="completed",
                    message=msg,
                    details={
                        "target_type": "object",
                        "target_id": obj.id,
                        "name": obj.name,
                        "kind": obj.kind,
                        "available": available,
                        "x": obj.x,
                        "y": obj.y,
                        "tags": obj.tags,
                    },
                )

            other = self.entities.get(tid)
            if other is not None and other.is_alive:
                dist = self.world_map.chebyshev_distance(actor.x, actor.y, other.x, other.y)
                if dist > INSPECT_MAX_RANGE:
                    return ActionResult(
                        request_id=req.request_id,
                        actor_id=actor.id,
                        tick_resolved=self.current_tick,
                        status="rejected",
                        reason_code="OUT_OF_SIGHT_RANGE",
                        message="Too far away to inspect clearly.",
                        details={"distance": dist, "max_range": INSPECT_MAX_RANGE},
                    )
                if other.npc_def is not None:
                    desc = f"{other.name} ({other.hp}/{other.max_hp} HP): {other.npc_def.description}"
                    return ActionResult(
                        request_id=req.request_id,
                        actor_id=actor.id,
                        tick_resolved=self.current_tick,
                        status="completed",
                        message=desc,
                        details={
                            "target_type": "npc",
                            "target_id": other.id,
                            "name": other.name,
                            "hp": other.hp,
                            "max_hp": other.max_hp,
                        },
                    )
                # Strictly never leak player vs AI inhabitant distinction (§11.3)
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="completed",
                    message=f"{other.name} ({other.hp}/{other.max_hp} HP) appears to be {other.activity}.",
                    details={
                        "target_type": "inhabitant",
                        "target_id": other.id,
                        "name": other.name,
                        "x": other.x,
                        "y": other.y,
                        "hp": other.hp,
                        "max_hp": other.max_hp,
                        "activity": other.activity,
                    },
                )

            loot = self.ground_loot.get(tid)
            if loot is not None:
                dist = self.world_map.chebyshev_distance(actor.x, actor.y, loot.x, loot.y)
                if dist > INSPECT_MAX_RANGE:
                    return ActionResult(
                        request_id=req.request_id,
                        actor_id=actor.id,
                        tick_resolved=self.current_tick,
                        status="rejected",
                        reason_code="OUT_OF_SIGHT_RANGE",
                        message="Too far away to inspect that item.",
                    )
                idef = self.items.get(loot.item_id)
                iname = idef.name if idef else loot.item_id
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="completed",
                    message=f"Ground item: {iname} x{loot.quantity}.",
                    details={"target_type": "loot", "loot_id": loot.id, "item_id": loot.item_id, "quantity": loot.quantity},
                )

            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message=f"Could not find target '{target_id}'.",
            )

        if "x" in req.params and "y" in req.params:
            tx, ty = int(req.params["x"]), int(req.params["y"])
            if not self.world_map.in_bounds(tx, ty):
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="TARGET_OUT_OF_BOUNDS",
                    message="That location lies beyond the edge of Ashbrook Vale.",
                )
            dist = self.world_map.chebyshev_distance(actor.x, actor.y, tx, ty)
            if dist > INSPECT_MAX_RANGE:
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="OUT_OF_SIGHT_RANGE",
                    message="That tile is too far away to inspect.",
                    details={"distance": dist, "max_range": INSPECT_MAX_RANGE},
                )
            obj = self.world_map.get_object_at(tx, ty)
            if obj is not None:
                return self._handle_inspect(
                    actor,
                    ActionRequest(request_id=req.request_id, action="inspect", params={"target_id": obj.id}),
                )
            tile = self.world_map.get_tile(tx, ty)
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="completed",
                message=f"Ground at ({tx}, {ty}): {tile.tile_type.replace('_', ' ')}.",
                details={"target_type": "tile", "x": tx, "y": ty, "tile_type": tile.tile_type, "walkable": tile.walkable},
            )

        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="rejected",
            reason_code="INVALID_PARAMS",
            message="inspect requires 'target_id' or ('x', 'y').",
        )

    def _handle_interact(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        target_id = req.params.get("target_id")
        if not target_id:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_PARAMS",
                message="interact requires 'target_id'.",
            )
        obj = self.world_map.get_object(str(target_id))
        if obj is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message=f"World object '{target_id}' does not exist.",
            )

        # Seamless click-to-gather for resource nodes
        if obj.kind in self.resource_types:
            return self._handle_gather(actor, req)

        dist = self.world_map.chebyshev_distance(actor.x, actor.y, obj.x, obj.y)
        if dist <= obj.interact_range:
            return self._execute_object_interaction(actor, obj.id, req.request_id)

        if not bool(req.params.get("auto_approach", False)):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message=f"You are too far from {obj.name} to interact.",
                details={"distance": dist, "required_range": obj.interact_range},
            )

        candidates = self.world_map.walkable_tiles_in_range(obj.x, obj.y, obj.interact_range)
        path = find_path_to_any(self.world_map, (actor.x, actor.y), candidates)
        if path is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NO_PATH_FOUND",
                message=f"Cannot reach {obj.name}.",
            )

        self._clear_active_tasks(actor)
        actor.path = path
        actor.pending_interact_target = obj.id
        actor.pending_interact_request_id = req.request_id
        actor.activity = f"approaching:{obj.name}"
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="accepted",
            message=f"Heading toward {obj.name}...",
            details={"target_id": obj.id, "path_length": len(path)},
        )

    def _execute_object_interaction(
        self, actor: SimEntity, target_id: str, request_id: str
    ) -> ActionResult:
        obj = self.world_map.get_object(target_id)
        if obj is None:
            return ActionResult(
                request_id=request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="Target no longer exists.",
            )

        dist = self.world_map.chebyshev_distance(actor.x, actor.y, obj.x, obj.y)
        if dist > obj.interact_range:
            return ActionResult(
                request_id=request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message=f"Too far from {obj.name}.",
                details={"distance": dist, "required_range": obj.interact_range},
            )

        actor.facing = _compute_facing(obj.x - actor.x, obj.y - actor.y, actor.facing)
        self._clear_active_tasks(actor)
        actor.activity = "idle"

        msg = obj.interact_message or f"You interact with {obj.name}."
        extra_details: dict[str, Any] = {}
        if obj.kind == "bank_chest":
            stored_total = sum(actor.inv.bank.values())
            msg = f"You open the Ashbrook Bank Chest ({stored_total} items safely stored). Use the Bank tab to deposit or withdraw."
        elif obj.kind == "notice_board":
            chronicle = self.build_chronicle()
            base_msg = self._format_notice_board_text(chronicle)
            motd_text = str(self.notice_motd.get("message", "")).strip()
            motd_author = str(self.notice_motd.get("author", "Town Crier")).strip() or "Town Crier"
            if motd_text:
                msg = f"Village Bulletin ({motd_author}): \"{motd_text}\" | {base_msg}"
                extra_details["notice_motd"] = dict(self.notice_motd)
            else:
                msg = base_msg
            extra_details["chronicle"] = [c.model_dump() for c in chronicle]
        elif obj.kind == "shop_counter":
            shop = self.shops.get("barnaby_general")
            if shop and shop.get("stock"):
                lines = [
                    f"{self.items.get(iid).name if self.items.get(iid) else iid} ({entry['buy_price']}c, qty {entry['quantity']})"
                    for iid, entry in shop["stock"].items()
                ]
                msg = f"{shop['name']} Stock: " + ", ".join(lines) + ". Use 'buy' or 'sell' nearby."
                extra_details["shop"] = shop

        self._record_event(
            event_type="object_interacted",
            actor_id=actor.id,
            x=obj.x,
            y=obj.y,
            summary=f"{actor.name} interacted with {obj.name}.",
            payload={"target_id": obj.id, "kind": obj.kind},
        )
        return ActionResult(
            request_id=request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=msg,
            details={
                "target_id": obj.id,
                "name": obj.name,
                "kind": obj.kind,
                "tags": obj.tags,
                **extra_details,
            },
        )

    # ------------------------------------------------------------------
    # Stage 2: Gathering & Resource Validation
    # ------------------------------------------------------------------
    def _validate_gather_requirements(self, actor: SimEntity, target_id: str) -> tuple[ResourceTypeDef | None, str | None, str]:
        obj = self.world_map.get_object(target_id)
        if obj is None:
            return None, "TARGET_NOT_FOUND", f"World object '{target_id}' does not exist."
        res_def = self.resource_types.get(obj.kind)
        if res_def is None:
            return None, "NOT_GATHERABLE", f"{obj.name} cannot be gathered."
        pt = self.planted_trees.get(obj.id)
        if pt is not None:
            if pt.stage != "mature":
                return (
                    None,
                    "TREE_NOT_MATURE",
                    f"{obj.name} is still growing ({pt.stage}) and cannot be chopped yet.",
                )
            if actor.id != pt.owner_id:
                zone_lvl = self.world_map.security_level_at(obj.x, obj.y)
                if zone_lvl in ("bank_safe", "guarded", "borderlands"):
                    # Guard witness check -> flag Outlaw if a guard sees attempted timber theft
                    witness_radius = (
                        self.config.guard_alert_radius
                        if zone_lvl in ("bank_safe", "guarded")
                        else self.config.borderlands_witness_radius
                    )
                    for guard in self.entities.values():
                        if (
                            guard.kind == "npc"
                            and guard.is_alive
                            and guard.npc_def is not None
                            and guard.npc_def.template == "guard"
                            and self.world_map.chebyshev_distance(guard.x, guard.y, actor.x, actor.y) <= witness_radius
                        ):
                            actor.outlaw_until_tick = self.current_tick + self.config.outlaw_duration_ticks
                            if guard.combat_target_id is None:
                                guard.path.clear()
                                guard.combat_target_id = actor.id
                                guard.activity = f"pursuing:{actor.name}"
                            self._record_event(
                                event_type="outlaw_flagged",
                                actor_id=actor.id,
                                x=actor.x,
                                y=actor.y,
                                summary=f"{guard.name} caught {actor.name} trying to steal someone else's planted tree and flagged them Outlaw!",
                                payload={"guard_id": guard.id, "offender_id": actor.id, "reason": "tree_theft"},
                            )
                            break
                    return (
                        None,
                        "NOT_TREE_OWNER",
                        f"{obj.name} belongs to another inhabitant and is protected in {zone_lvl} territory.",
                    )
        res_state = self.resource_states.get(obj.id)
        if res_state and res_state.depleted:
            return None, "RESOURCE_DEPLETED", f"{res_def.depleted_name} is currently depleted."
        if actor.skills.level(res_def.skill) < res_def.req_level:
            return (
                None,
                "INSUFFICIENT_SKILL_LEVEL",
                f"Requires {res_def.skill.capitalize()} level {res_def.req_level} to gather from {obj.name}.",
            )
        if res_def.tool_tag and actor.inv.has_tool_tag(self.items, res_def.tool_tag) is None:
            return (
                None,
                "MISSING_REQUIRED_TOOL",
                f"You need a {res_def.tool_tag.replace('_', ' ')} to gather from {obj.name}.",
            )
        if res_def.consume_item and actor.inv.count_item(res_def.consume_item) < res_def.consume_qty:
            cdef = self.items.get(res_def.consume_item)
            cname = cdef.name if cdef else res_def.consume_item.replace("_", " ")
            return (
                None,
                "MISSING_CONSUMABLE",
                f"You need {res_def.consume_qty}x {cname} to gather from {obj.name}.",
            )
        can_fit = actor.inv.can_add_item(self.items, res_def.yield_item, 1)
        if not can_fit and res_def.consume_item and actor.inv.count_item(res_def.consume_item) == res_def.consume_qty:
            can_fit = True
        if not can_fit:
            return None, "INVENTORY_FULL", "Your inventory is full."
        return res_def, None, ""

    def _resolve_visible_gather_target(
        self, actor: SimEntity, raw_target: str, max_range: int = 14
    ) -> str | None:
        """Resolve a resource kind, yield item, or generic keyword (e.g. 'copper_rocks', 'rock') to the nearest visible gatherable node."""
        needle = raw_target.strip().lower().replace(" ", "_")
        needle_plain = raw_target.strip().lower().replace("_", " ")
        needle_sing = needle.rstrip("s") if len(needle) > 3 else needle
        if not needle:
            return None

        best: tuple[int, int, str] | None = None
        for obj in self.world_map.objects.values():
            res_def = self.resource_types.get(obj.kind)
            if res_def is None:
                continue
            dist = self.world_map.chebyshev_distance(actor.x, actor.y, obj.x, obj.y)
            if dist > max_range:
                continue
            rstate = self.resource_states.get(obj.id)
            if rstate is not None and rstate.depleted:
                continue
            if actor.skills.level(res_def.skill) < res_def.req_level:
                continue

            kind_l = obj.kind.lower()
            kind_sing = kind_l.rstrip("s") if len(kind_l) > 3 else kind_l
            name_l = obj.name.lower()
            yield_ids = {y.item_id.lower() for y in res_def.effective_yields()}

            if kind_l == needle or kind_sing == needle_sing or needle in yield_ids:
                priority = 0
            elif needle in kind_l or needle_plain in name_l or (needle_sing and needle_sing in kind_l):
                priority = 1
            else:
                continue

            cand = (priority, dist, obj.id)
            if best is None or cand < best:
                best = cand
        return best[2] if best is not None else None

    def _handle_gather(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        raw_target = str(
            req.params.get("target_id")
            or req.params.get("object_id")
            or req.params.get("resource")
            or req.params.get("item_id")
            or ""
        ).strip()
        if not raw_target:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_PARAMS",
                message="gather requires 'target_id' (pass an exact 'id' from visible_objects).",
            )

        target_id = raw_target
        if self.world_map.get_object(target_id) is None:
            resolved = self._resolve_visible_gather_target(actor, raw_target)
            if resolved is not None:
                target_id = resolved
            else:
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="TARGET_NOT_FOUND",
                    message=(
                        f"No gatherable '{raw_target}' found nearby — use move_to to explore, "
                        "or pass an exact 'id' from visible_objects."
                    ),
                )

        res_def, err_code, err_msg = self._validate_gather_requirements(actor, target_id)
        if err_code is not None or res_def is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code=err_code,
                message=err_msg,
            )

        obj = self.world_map.get_object(target_id)
        assert obj is not None
        dist = self.world_map.chebyshev_distance(actor.x, actor.y, obj.x, obj.y)
        if dist <= obj.interact_range:
            return self._begin_gathering(actor, target_id, req.request_id)

        if not bool(req.params.get("auto_approach", False)):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message=f"You are too far from {obj.name} to gather.",
                details={"distance": dist, "required_range": obj.interact_range},
            )

        candidates = self.world_map.walkable_tiles_in_range(obj.x, obj.y, obj.interact_range)
        path = find_path_to_any(self.world_map, (actor.x, actor.y), candidates)
        if path is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NO_PATH_FOUND",
                message=f"Cannot reach {obj.name}.",
            )

        self._clear_active_tasks(actor)
        actor.path = path
        actor.pending_gather_target = obj.id
        actor.pending_gather_request_id = req.request_id
        actor.activity = f"approaching:{obj.name}"
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="accepted",
            message=f"Heading to {obj.name}...",
            details={"target_id": obj.id, "path_length": len(path)},
        )

    def _begin_gathering(self, actor: SimEntity, target_id: str, request_id: str) -> ActionResult:
        res_def, err_code, err_msg = self._validate_gather_requirements(actor, target_id)
        if err_code is not None or res_def is None:
            self._clear_active_tasks(actor)
            actor.activity = "idle"
            return ActionResult(
                request_id=request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code=err_code,
                message=err_msg,
            )

        obj = self.world_map.get_object(target_id)
        assert obj is not None
        actor.facing = _compute_facing(obj.x - actor.x, obj.y - actor.y, actor.facing)
        self._clear_active_tasks(actor)
        actor.gathering_target_id = obj.id
        actor.gathering_next_tick = self.current_tick + res_def.cycle_ticks
        actor.activity = f"{res_def.skill}:{obj.name}"
        return ActionResult(
            request_id=request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="accepted",
            message=f"Started {res_def.skill} at {obj.name}.",
            details={"target_id": obj.id, "skill": res_def.skill, "cycle_ticks": res_def.cycle_ticks},
        )

    # ------------------------------------------------------------------
    # Stage 2.5: Security Helpers (Bank Sanctuary, Cooldown, Guard Law)
    # ------------------------------------------------------------------
    def _is_sheltered_in_bank(self, ent: SimEntity) -> bool:
        if self.world_map.security_level_at(ent.x, ent.y) != "bank_safe":
            return False
        if ent.is_outlaw_at(self.current_tick):
            return False
        if ent.bank_cooldown_remaining_at(self.current_tick, self.config.bank_combat_cooldown_ticks) > 0:
            return False
        return True

    def _enforce_guard_security_on_ava(self, attacker: SimEntity, target: SimEntity) -> None:
        """Apply guard-enforced peace & outlaw flagging, loosening with distance from town."""
        if not (attacker.is_inhabitant and target.is_inhabitant):
            return
        # Retaliation or engaging an already-flagged Outlaw is lawful self-defense / bounty hunting
        if target.is_outlaw_at(self.current_tick) or target.combat_target_id == attacker.id:
            return

        zone_rank = {"bank_safe": 3, "guarded": 2, "borderlands": 1, "lawless": 0}
        az = self.world_map.security_level_at(attacker.x, attacker.y)
        tz = self.world_map.security_level_at(target.x, target.y)
        effective_zone: SecurityLevel = az if zone_rank[az] >= zone_rank[tz] else tz

        if effective_zone == "lawless":
            return

        guards = [
            e
            for e in self.entities.values()
            if e.kind == "npc" and e.is_alive and e.npc_def is not None and e.npc_def.template == "guard"
        ]

        if effective_zone in ("guarded", "bank_safe"):
            attacker.outlaw_until_tick = max(
                attacker.outlaw_until_tick, self.current_tick + self.config.outlaw_duration_ticks
            )
            self._record_event(
                event_type="outlaw_flagged",
                actor_id=attacker.id,
                x=attacker.x,
                y=attacker.y,
                summary=f"{attacker.name} broke the village peace and was marked an Outlaw!",
                payload={
                    "aggressor_id": attacker.id,
                    "victim_id": target.id,
                    "zone": effective_zone,
                    "outlaw_until_tick": attacker.outlaw_until_tick,
                },
            )
            for guard in guards:
                d = min(
                    self.world_map.chebyshev_distance(guard.x, guard.y, attacker.x, attacker.y),
                    self.world_map.chebyshev_distance(guard.x, guard.y, target.x, target.y),
                )
                if d <= self.config.guard_alert_radius and guard.combat_target_id is None:
                    self._clear_active_tasks(guard)
                    guard.combat_target_id = attacker.id
                    guard.activity = f"pursuing:{attacker.name}"
        elif effective_zone == "borderlands":
            witnesses = [
                g
                for g in guards
                if min(
                    self.world_map.chebyshev_distance(g.x, g.y, attacker.x, attacker.y),
                    self.world_map.chebyshev_distance(g.x, g.y, target.x, target.y),
                )
                <= self.config.borderlands_witness_radius
            ]
            if witnesses:
                half_duration = max(1, self.config.outlaw_duration_ticks // 2)
                attacker.outlaw_until_tick = max(
                    attacker.outlaw_until_tick, self.current_tick + half_duration
                )
                self._record_event(
                    event_type="outlaw_flagged",
                    actor_id=attacker.id,
                    x=attacker.x,
                    y=attacker.y,
                    summary=f"A town guard spotted {attacker.name}'s assault in the outskirts and marked them an Outlaw!",
                    payload={
                        "aggressor_id": attacker.id,
                        "victim_id": target.id,
                        "zone": effective_zone,
                        "outlaw_until_tick": attacker.outlaw_until_tick,
                    },
                )
                for guard in witnesses:
                    if guard.combat_target_id is None:
                        self._clear_active_tasks(guard)
                        guard.combat_target_id = attacker.id
                        guard.activity = f"pursuing:{attacker.name}"

    # ------------------------------------------------------------------
    # Stage 2: Combat, Eat, Equip, Drop, Pickup, Bank
    # ------------------------------------------------------------------
    def _handle_attack(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        target_id = str(req.params.get("target_id", ""))
        target = self.entities.get(target_id)
        if target is None or not target.is_alive:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="Target is not available to attack.",
            )
        if target.id == actor.id:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_TARGET",
                message="You cannot attack yourself.",
            )
        if not target.combat_capable:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NON_COMBAT",
                message=f"{target.name} cannot be attacked.",
            )

        # Stage 2.5: Bank Sanctuary protection (with AvA combat-tag cooldown)
        if actor.is_inhabitant and self.world_map.security_level_at(actor.x, actor.y) == "bank_safe":
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="BANK_SANCTUARY_NO_COMBAT",
                message="Violence is forbidden inside the Ashbrook Bank Sanctuary.",
            )
        if self._is_sheltered_in_bank(target):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_IN_BANK_SANCTUARY",
                message=f"{target.name} is sheltered inside the Ashbrook Bank Sanctuary.",
            )

        dist = self.world_map.chebyshev_distance(actor.x, actor.y, target.x, target.y)
        auto_approach = bool(req.params.get("auto_approach", True))
        if dist > 1 and not auto_approach:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message=f"{target.name} is out of melee range.",
                details={"distance": dist, "required_range": 1},
            )

        self._clear_active_tasks(actor)
        actor.combat_target_id = target.id
        actor.activity = f"fighting:{target.name}"
        if dist > 1:
            candidates = self.world_map.walkable_tiles_in_range(target.x, target.y, 1)
            path = find_path_to_any(self.world_map, (actor.x, actor.y), candidates)
            if path is not None:
                actor.path = path

        if actor.is_inhabitant and target.is_inhabitant:
            actor.last_ava_combat_tick = self.current_tick
            self._enforce_guard_security_on_ava(actor, target)

        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="accepted",
            message=f"Engaging {target.name} in combat.",
            details={"target_id": target.id, "target_name": target.name},
        )

    def _handle_flee(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        self._clear_active_tasks(actor)
        path = find_path(self.world_map, (actor.x, actor.y), self.world_map.spawn_tile)
        if path:
            actor.path = path[:6]
            actor.activity = "fleeing"
        else:
            actor.activity = "idle"
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message="You disengage and retreat toward Ashbrook Plaza.",
        )

    def _handle_eat(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        item_id = str(req.params.get("item_id", ""))
        idef = self.items.get(item_id)
        if idef is None or idef.heal_hp <= 0:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_EDIBLE",
                message="That item cannot be eaten.",
            )
        if not actor.inv.remove_item(item_id, 1):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="ITEM_NOT_IN_INVENTORY",
                message=f"You do not have any {idef.name}.",
            )
        old_hp = actor.hp
        actor.hp = min(actor.max_hp, actor.hp + idef.heal_hp)
        healed = actor.hp - old_hp
        if actor.is_inhabitant:
            self._inc_stat(actor.id, "food_eaten", 1)
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"You eat {idef.name} and restore {healed} HP ({actor.hp}/{actor.max_hp}).",
            details={"item_id": item_id, "healed": healed, "hp": actor.hp, "max_hp": actor.max_hp},
        )

    def _handle_equip(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        item_id = str(req.params.get("item_id") or req.params.get("item") or "").strip().lower()
        idef = self.items.get(item_id)
        if idef is None or idef.equip_slot not in EQUIP_SLOTS:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_EQUIPPABLE",
                message="That item cannot be equipped.",
            )
        if idef.req_skill and actor.skills.level(idef.req_skill) < idef.req_level:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INSUFFICIENT_SKILL_LEVEL",
                message=f"Requires {idef.req_skill.capitalize()} level {idef.req_level} to equip {idef.name}.",
            )
        prev = actor.inv.equipment.get(idef.equip_slot)
        if prev and idef.stackable and actor.inv.count_item(item_id) > 1 and not actor.inv.can_add_item(self.items, prev, 1):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVENTORY_FULL",
                message="Not enough inventory space to swap your currently equipped item.",
            )
        if not actor.inv.remove_item(item_id, 1):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="ITEM_NOT_IN_INVENTORY",
                message=f"You don't have {idef.name} in your inventory.",
            )
        if prev:
            if not actor.inv.add_item(self.items, prev, 1):
                # Roll back removal if returning previous equipped item somehow failed
                actor.inv.add_item(self.items, item_id, 1)
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="INVENTORY_FULL",
                    message="Not enough inventory space to swap your currently equipped item.",
                )
        actor.inv.equipment[idef.equip_slot] = item_id
        # Update Observer-side QC telemetry if this actor picked up a QC-tracked item of this type
        for rec in self.qc_tracked_items.values():
            if rec.get("holder_id") == actor.id and rec.get("item_id") == item_id:
                rec["status"] = "equipped"
                rec["equipped_tick"] = self.current_tick
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Equipped {idef.name}.",
            details={"slot": idef.equip_slot, "item_id": item_id},
        )

    def _handle_unequip(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        raw_slot = str(req.params.get("slot") or req.params.get("equip_slot") or "").strip().lower()
        slot = normalize_equip_slot(raw_slot)
        if slot not in EQUIP_SLOTS:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_SLOT",
                message=f"Unknown equipment slot '{raw_slot}'.",
            )
        item_id = actor.inv.equipment.get(slot)
        if not item_id:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="SLOT_EMPTY",
                message=f"Nothing equipped in {slot} slot.",
            )
        if not actor.inv.can_add_item(self.items, item_id, 1):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVENTORY_FULL",
                message="Not enough inventory space to unequip.",
            )
        actor.inv.equipment[slot] = None
        actor.inv.add_item(self.items, item_id, 1)
        idef = self.items.get(item_id)
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Unequipped {idef.name if idef else item_id}.",
            details={"slot": slot, "item_id": item_id},
        )

    def _handle_drop(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        item_id = str(req.params.get("item_id", ""))
        qty = max(1, int(req.params.get("quantity", 1)))
        idef = self.items.get(item_id)
        if idef is None or not actor.inv.remove_item(item_id, qty):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="ITEM_NOT_IN_INVENTORY",
                message="You do not have that item to drop.",
            )
        actor.sync_coins()
        if actor.is_inhabitant:
            self._inc_stat(actor.id, "items_dropped", qty)
        loot = self._spawn_ground_loot(
            x=actor.x,
            y=actor.y,
            item_id=item_id,
            quantity=qty,
            exclusive_entity_id=None,
            public_at_tick=self.current_tick,
            despawn_at_tick=self.current_tick + self.config.loot_despawn_ticks,
            source_kind="drop",
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Dropped {idef.name} x{qty}.",
            details={"loot_id": loot.id, "item_id": item_id, "quantity": qty},
        )

    def _handle_pickup(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        loot_id = str(req.params.get("loot_id", ""))
        loot = self.ground_loot.get(loot_id)
        if loot is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="LOOT_NOT_FOUND",
                message="That item is no longer on the ground.",
            )
        if not loot.can_be_picked_up_by(actor.id, self.current_tick):
            rem = max(1, loot.public_at_tick - self.current_tick)
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="LOOT_PROTECTED",
                message="Those belongings are still claimed by someone else for now.",
                details={"public_in_ticks": rem},
            )

        dist = self.world_map.chebyshev_distance(actor.x, actor.y, loot.x, loot.y)
        if dist <= 1:
            return self._execute_pickup(actor, loot_id, req.request_id)

        if not bool(req.params.get("auto_approach", True)):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message="You are too far away to pick that up.",
                details={"distance": dist, "required_range": 1},
            )

        candidates = self.world_map.walkable_tiles_in_range(loot.x, loot.y, 1)
        path = find_path_to_any(self.world_map, (actor.x, actor.y), candidates)
        if path is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NO_PATH_FOUND",
                message="Cannot reach that item.",
            )
        self._clear_active_tasks(actor)
        actor.path = path
        actor.pending_pickup_loot_id = loot_id
        actor.pending_pickup_request_id = req.request_id
        actor.activity = "picking_up"
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="accepted",
            message="Walking to pick up item...",
            details={"loot_id": loot_id, "path_length": len(path)},
        )

    def _execute_pickup(self, actor: SimEntity, loot_id: str, request_id: str) -> ActionResult:
        loot = self.ground_loot.get(loot_id)
        if loot is None:
            return ActionResult(
                request_id=request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="LOOT_NOT_FOUND",
                message="That item is no longer there.",
            )
        if not loot.can_be_picked_up_by(actor.id, self.current_tick):
            return ActionResult(
                request_id=request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="LOOT_PROTECTED",
                message="Those belongings are still claimed by someone else.",
            )
        if not actor.inv.can_add_item(self.items, loot.item_id, loot.quantity):
            return ActionResult(
                request_id=request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVENTORY_FULL",
                message="Your inventory is full.",
            )
        actor.inv.add_item(self.items, loot.item_id, loot.quantity)
        actor.sync_coins()
        del self.ground_loot[loot_id]
        idef = self.items.get(loot.item_id)
        iname = idef.name if idef else loot.item_id
        actor.activity = "idle"

        # Silent Observer-only QC telemetry update (never leaked to actor)
        if loot.qc_tag and loot.qc_tag in self.qc_tracked_items:
            rec = self.qc_tracked_items[loot.qc_tag]
            rec["status"] = "picked_up"
            rec["holder_id"] = actor.id
            rec["holder_name"] = actor.name
            rec["picked_up_tick"] = self.current_tick
            self._record_event(
                event_type="admin_qc_picked_up",
                actor_id=actor.id,
                x=actor.x,
                y=actor.y,
                summary=f"[QC:{loot.qc_tag}] {actor.name} discovered and picked up {iname} x{loot.quantity}.",
                payload={"qc_tag": loot.qc_tag, "item_id": loot.item_id, "observer_only": True},
            )

        return ActionResult(
            request_id=request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Picked up {iname} x{loot.quantity}.",
            details={"item_id": loot.item_id, "quantity": loot.quantity},
        )

    def _is_near_bank(self, actor: SimEntity) -> bool:
        for obj in self.world_map.objects.values():
            if "bank" in obj.tags:
                if self.world_map.chebyshev_distance(actor.x, actor.y, obj.x, obj.y) <= obj.interact_range:
                    return True
        return False

    def _handle_bank_deposit(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        if not self._is_near_bank(actor):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_NEAR_BANK",
                message="You must stand next to the Ashbrook Bank Chest to deposit items.",
            )
        cd = actor.bank_cooldown_remaining_at(self.current_tick, self.config.bank_combat_cooldown_ticks)
        if cd > 0:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="BANK_COMBAT_COOLDOWN",
                message=f"You recently engaged in combat—wait {cd} ticks before using the bank chest.",
                details={"cooldown_ticks_remaining": cd},
            )
        item_id = str(req.params.get("item_id", ""))
        qty = max(1, int(req.params.get("quantity", 1)))
        moved = actor.inv.deposit_to_bank(item_id, qty)
        if moved <= 0:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="ITEM_NOT_IN_INVENTORY",
                message="You do not have that item to deposit.",
            )
        actor.sync_coins()
        idef = self.items.get(item_id)
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Deposited {idef.name if idef else item_id} x{moved} into your bank.",
            details={"item_id": item_id, "quantity": moved},
        )

    def _handle_bank_withdraw(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        if not self._is_near_bank(actor):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_NEAR_BANK",
                message="You must stand next to the Ashbrook Bank Chest to withdraw items.",
            )
        cd = actor.bank_cooldown_remaining_at(self.current_tick, self.config.bank_combat_cooldown_ticks)
        if cd > 0:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="BANK_COMBAT_COOLDOWN",
                message=f"You recently engaged in combat—wait {cd} ticks before using the bank chest.",
                details={"cooldown_ticks_remaining": cd},
            )
        item_id = str(req.params.get("item_id", ""))
        qty = max(1, int(req.params.get("quantity", 1)))
        moved = actor.inv.withdraw_from_bank(self.items, item_id, qty)
        if moved <= 0:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="WITHDRAW_FAILED",
                message="Could not withdraw item (check bank balance or free inventory slots).",
            )
        actor.sync_coins()
        idef = self.items.get(item_id)
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Withdrew {idef.name if idef else item_id} x{moved} from your bank.",
            details={"item_id": item_id, "quantity": moved},
        )

    # ------------------------------------------------------------------
    # Stage 3: Local Social & Survival Actions (say, whisper, rest, give_item)
    # ------------------------------------------------------------------
    def _resolve_speech_addressee(
        self, actor: SimEntity, text: str, explicit_target_id: str | None
    ) -> SimEntity | None:
        if explicit_target_id:
            target = self.entities.get(explicit_target_id)
            if (
                target is not None
                and target.id != actor.id
                and target.is_alive
                and self.world_map.chebyshev_distance(actor.x, actor.y, target.x, target.y)
                <= SPEECH_HEAR_RANGE
            ):
                return target

        # Infer addressee when the utterance uniquely names a nearby inhabitant
        nearby = [
            other
            for other in self.entities.values()
            if other.id != actor.id
            and other.is_alive
            and other.is_inhabitant
            and self.world_map.chebyshev_distance(actor.x, actor.y, other.x, other.y)
            <= SPEECH_HEAR_RANGE
        ]
        nearby.sort(key=lambda e: len(e.name), reverse=True)
        matched: list[SimEntity] = []
        for other in nearby:
            if other.name and re.search(rf"\b{re.escape(other.name)}\b", text, re.IGNORECASE):
                matched.append(other)
        if len(matched) == 1:
            return matched[0]
        return None

    def _handle_say(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        raw_msg = str(req.params.get("message", "")).strip()
        if not raw_msg:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="EMPTY_MESSAGE",
                message="You must say something non-empty.",
            )
        text = raw_msg[:240]
        raw_target = req.params.get("target_id") or req.params.get("addressed_to_id")
        explicit_tid = str(raw_target).strip() if raw_target else None
        addressee = self._resolve_speech_addressee(actor, text, explicit_tid)
        addressed_to_id = addressee.id if addressee is not None else None
        addressed_to_name = addressee.name if addressee is not None else None
        if addressee is not None:
            actor.facing = _compute_facing(
                addressee.x - actor.x, addressee.y - actor.y, actor.facing
            )
        summary = (
            f'{actor.name} (to {addressed_to_name}): "{text}"'
            if addressed_to_name
            else f'{actor.name}: "{text}"'
        )
        self._record_event(
            event_type="speech_said",
            actor_id=actor.id,
            x=actor.x,
            y=actor.y,
            summary=summary,
            payload={
                "speaker_id": actor.id,
                "speaker_name": actor.name,
                "addressed_to_id": addressed_to_id,
                "addressed_to_name": addressed_to_name,
                "message": text,
                "hear_range": SPEECH_HEAR_RANGE,
            },
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=(
                f'You say to {addressed_to_name}: "{text}"'
                if addressed_to_name
                else f'You say: "{text}"'
            ),
            details={
                "message": text,
                "addressed_to_id": addressed_to_id,
                "addressed_to_name": addressed_to_name,
            },
        )

    def _handle_whisper(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        target_id = str(req.params.get("target_id", "")).strip()
        raw_msg = str(req.params.get("message", "")).strip()
        if not target_id or not raw_msg:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_PARAMS",
                message="whisper requires 'target_id' and non-empty 'message'.",
            )
        target = self.entities.get(target_id)
        if target is None or not target.is_alive or not target.is_inhabitant:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="No inhabitant available to whisper to.",
            )
        if target.id == actor.id:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_TARGET",
                message="You mutter quietly to yourself.",
            )
        dist = self.world_map.chebyshev_distance(actor.x, actor.y, target.x, target.y)
        if dist > WHISPER_RANGE:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message=f"{target.name} is too far away to hear a whisper.",
                details={"distance": dist, "required_range": WHISPER_RANGE},
            )
        text = raw_msg[:240]
        actor.facing = _compute_facing(target.x - actor.x, target.y - actor.y, actor.facing)
        self._record_event(
            event_type="speech_whispered",
            actor_id=actor.id,
            x=actor.x,
            y=actor.y,
            summary=f'{actor.name} whispered to {target.name}: "{text}"',
            payload={
                "speaker_id": actor.id,
                "speaker_name": actor.name,
                "target_id": target.id,
                "target_name": target.name,
                "message": text,
                "private_participants": [actor.id, target.id],
            },
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f'You whisper to {target.name}: "{text}"',
            details={"target_id": target.id, "target_name": target.name, "message": text},
        )

    def _handle_rest(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        if actor.combat_target_id is not None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="IN_COMBAT",
                message="You cannot rest while engaged in combat.",
            )
        self._clear_active_tasks(actor)
        actor.activity = "resting"
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message="You sit down to rest and recover your strength.",
        )

    def _handle_give_item(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        target_id = str(req.params.get("target_id", "")).strip()
        item_id = str(req.params.get("item_id", "")).strip()
        qty = max(1, int(req.params.get("quantity", 1)))
        target = self.entities.get(target_id)
        if target is None or not target.is_alive or not target.is_inhabitant or target.id == actor.id:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="No nearby inhabitant to hand that item to.",
            )
        dist = self.world_map.chebyshev_distance(actor.x, actor.y, target.x, target.y)
        if dist > GIVE_ITEM_RANGE:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message=f"You are too far from {target.name} to hand them an item.",
                details={"distance": dist, "required_range": GIVE_ITEM_RANGE},
            )
        idef = self.items.get(item_id)
        if idef is None or actor.inv.count_item(item_id) < qty:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="ITEM_NOT_IN_INVENTORY",
                message="You do not have enough of that item to give.",
            )
        if not target.inv.can_add_item(self.items, item_id, qty):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_INVENTORY_FULL",
                message=f"{target.name} does not have enough space to carry that.",
            )
        actor.inv.remove_item(item_id, qty)
        target.inv.add_item(self.items, item_id, qty)
        actor.sync_coins()
        target.sync_coins()
        actor.facing = _compute_facing(target.x - actor.x, target.y - actor.y, actor.facing)
        self._record_event(
            event_type="item_given",
            actor_id=actor.id,
            x=actor.x,
            y=actor.y,
            summary=f"{actor.name} gave {idef.name} x{qty} to {target.name}.",
            payload={
                "giver_id": actor.id,
                "giver_name": actor.name,
                "receiver_id": target.id,
                "receiver_name": target.name,
                "item_id": item_id,
                "item_name": idef.name,
                "quantity": qty,
            },
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"You hand {idef.name} x{qty} to {target.name}.",
            details={"target_id": target.id, "item_id": item_id, "quantity": qty},
        )

    # ------------------------------------------------------------------
    # Two-Way Inhabitant Trade / Barter System (Shared Action Interface)
    # ------------------------------------------------------------------
    def pending_trades_for(self, entity_id: str) -> list[TradeOfferView]:
        return [
            t.to_view(self.current_tick, self.items)
            for t in self.pending_trades.values()
            if (t.from_entity_id == entity_id or t.to_entity_id == entity_id)
            and t.expires_at_tick > self.current_tick
        ]

    def _expire_pending_trades(self) -> None:
        expired_ids = [
            tid
            for tid, offer in self.pending_trades.items()
            if offer.expires_at_tick <= self.current_tick
            or offer.from_entity_id not in self.entities
            or offer.to_entity_id not in self.entities
        ]
        for tid in expired_ids:
            self.pending_trades.pop(tid, None)

    def _handle_trade_offer(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        target_id = str(req.params.get("target_id", "")).strip()
        target = self.entities.get(target_id)
        if target is not None and target.visual_role == "shopkeeper":
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="USE_SHOP_ACTIONS",
                message=f"{target.name} runs a shop counter and does not accept trade_offer — use 'buy' or 'sell' with shop_id instead.",
            )
        if target is None or not target.is_present_in_world or not target.is_inhabitant or target.id == actor.id:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="No valid nearby inhabitant to trade with.",
            )
        dist = self.world_map.chebyshev_distance(actor.x, actor.y, target.x, target.y)
        if dist > TRADE_RANGE:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message=f"Move closer to {target.name} to trade (within {TRADE_RANGE} tiles).",
                details={"distance": dist, "required_range": TRADE_RANGE},
            )

        offer_item_id = str(req.params.get("offer_item_id") or "").strip() or None
        offer_qty = max(0, int(req.params.get("offer_quantity", 0) or 0))
        offer_coins = max(0, int(req.params.get("offer_coins", 0) or 0))
        request_item_id = str(req.params.get("request_item_id") or "").strip() or None
        request_qty = max(0, int(req.params.get("request_quantity", 0) or 0))
        request_coins = max(0, int(req.params.get("request_coins", 0) or 0))

        # Allow coins passed as item_id="coins" to fold cleanly into coin amount
        if offer_item_id == "coins":
            offer_coins += offer_qty
            offer_item_id = None
            offer_qty = 0
        if request_item_id == "coins":
            request_coins += request_qty
            request_item_id = None
            request_qty = 0

        if offer_item_id and offer_qty <= 0:
            offer_qty = 1
        if request_item_id and request_qty <= 0:
            request_qty = 1

        has_offer = (offer_item_id is not None and offer_qty > 0) or offer_coins > 0
        has_request = (request_item_id is not None and request_qty > 0) or request_coins > 0
        if not has_offer or not has_request:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_TRADE_TERMS",
                message="A trade offer must include something offered and something requested.",
            )

        if offer_item_id is not None:
            if self.items.get(offer_item_id) is None:
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="UNKNOWN_ITEM",
                    message=f"Unknown offered item '{offer_item_id}'.",
                )
            if actor.inv.count_item(offer_item_id) < offer_qty:
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="ITEM_NOT_IN_INVENTORY",
                    message="You do not have enough of that item in your bag to offer.",
                )
        if offer_coins > 0 and actor.inv.count_item("coins") < offer_coins:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INSUFFICIENT_COINS",
                message="You do not have enough copper coins for that trade offer.",
            )
        if request_item_id is not None and self.items.get(request_item_id) is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="UNKNOWN_ITEM",
                message=f"Unknown requested item '{request_item_id}'.",
            )

        # Replace any prior pending offer from this actor to the same target
        for old_tid in [
            tid
            for tid, t in self.pending_trades.items()
            if t.from_entity_id == actor.id and t.to_entity_id == target.id
        ]:
            self.pending_trades.pop(old_tid, None)

        offer = PendingTradeOffer(
            id=f"trd_{uuid.uuid4().hex[:8]}",
            from_entity_id=actor.id,
            from_name=actor.name,
            to_entity_id=target.id,
            to_name=target.name,
            offer_item_id=offer_item_id,
            offer_quantity=offer_qty if offer_item_id else 0,
            offer_coins=offer_coins,
            request_item_id=request_item_id,
            request_quantity=request_qty if request_item_id else 0,
            request_coins=request_coins,
            created_tick=self.current_tick,
            expires_at_tick=self.current_tick + TRADE_EXPIRY_TICKS,
        )
        self.pending_trades[offer.id] = offer
        view = offer.to_view(self.current_tick, self.items)
        actor.facing = _compute_facing(target.x - actor.x, target.y - actor.y, actor.facing)

        self._record_event(
            event_type="trade_offered",
            actor_id=actor.id,
            x=actor.x,
            y=actor.y,
            summary=f"{actor.name} offered {target.name} a trade: {view.offer_summary} for {view.request_summary}.",
            payload={
                **view.model_dump(),
                "hear_range": SPEECH_HEAR_RANGE,
            },
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Trade offer sent to {target.name}: {view.offer_summary} for {view.request_summary}.",
            details=view.model_dump(),
        )

    def _find_trade_for_actor(
        self, actor_id: str, trade_id: str | None, incoming_only: bool
    ) -> PendingTradeOffer | None:
        if trade_id:
            offer = self.pending_trades.get(trade_id)
            if offer is None or offer.expires_at_tick <= self.current_tick:
                return None
            if incoming_only and offer.to_entity_id != actor_id:
                return None
            if not incoming_only and actor_id not in (offer.from_entity_id, offer.to_entity_id):
                return None
            return offer
        matches = [
            t
            for t in self.pending_trades.values()
            if t.expires_at_tick > self.current_tick
            and (
                (incoming_only and t.to_entity_id == actor_id)
                or (not incoming_only and actor_id in (t.from_entity_id, t.to_entity_id))
            )
        ]
        if not matches:
            return None
        matches.sort(key=lambda t: t.created_tick, reverse=True)
        return matches[0]

    def _handle_trade_accept(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        raw_tid = str(req.params.get("trade_id") or "").strip() or None
        offer = self._find_trade_for_actor(actor.id, raw_tid, incoming_only=True)
        if offer is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TRADE_NOT_FOUND",
                message="No active incoming trade offer to accept.",
            )

        from_ent = self.entities.get(offer.from_entity_id)
        if from_ent is None or not from_ent.is_alive:
            self.pending_trades.pop(offer.id, None)
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="The trading partner is no longer available.",
            )

        dist = self.world_map.chebyshev_distance(actor.x, actor.y, from_ent.x, from_ent.y)
        if dist > TRADE_RANGE:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message=f"Move within {TRADE_RANGE} tiles of {from_ent.name} to complete the trade.",
            )

        # Verify both parties still have the exact items and coins
        if offer.offer_item_id and from_ent.inv.count_item(offer.offer_item_id) < offer.offer_quantity:
            self.pending_trades.pop(offer.id, None)
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="PARTNER_MISSING_ITEMS",
                message=f"{from_ent.name} no longer has the offered items.",
            )
        if offer.offer_coins > 0 and from_ent.inv.count_item("coins") < offer.offer_coins:
            self.pending_trades.pop(offer.id, None)
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="PARTNER_MISSING_COINS",
                message=f"{from_ent.name} no longer has enough coins.",
            )
        if offer.request_item_id and actor.inv.count_item(offer.request_item_id) < offer.request_quantity:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="ITEM_NOT_IN_INVENTORY",
                message="You do not have the requested items in your bag.",
            )
        if offer.request_coins > 0 and actor.inv.count_item("coins") < offer.request_coins:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INSUFFICIENT_COINS",
                message="You do not have enough copper coins to accept this trade.",
            )

        # Atomic swap with snapshot rollback if either bag lacks free slots
        from_snap = [InventorySlot(s.item_id, s.quantity) for s in from_ent.inv.inventory]
        to_snap = [InventorySlot(s.item_id, s.quantity) for s in actor.inv.inventory]
        ok = True
        if offer.offer_item_id:
            ok = ok and from_ent.inv.remove_item(offer.offer_item_id, offer.offer_quantity)
        if offer.offer_coins > 0:
            ok = ok and from_ent.inv.remove_item("coins", offer.offer_coins)
        if offer.request_item_id:
            ok = ok and actor.inv.remove_item(offer.request_item_id, offer.request_quantity)
        if offer.request_coins > 0:
            ok = ok and actor.inv.remove_item("coins", offer.request_coins)

        if ok and offer.offer_item_id:
            ok = ok and actor.inv.add_item(self.items, offer.offer_item_id, offer.offer_quantity)
        if ok and offer.offer_coins > 0:
            ok = ok and actor.inv.add_item(self.items, "coins", offer.offer_coins)
        if ok and offer.request_item_id:
            ok = ok and from_ent.inv.add_item(self.items, offer.request_item_id, offer.request_quantity)
        if ok and offer.request_coins > 0:
            ok = ok and from_ent.inv.add_item(self.items, "coins", offer.request_coins)

        if not ok:
            from_ent.inv.inventory = from_snap
            actor.inv.inventory = to_snap
            from_ent.sync_coins()
            actor.sync_coins()
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVENTORY_FULL",
                message="Not enough bag space to complete the trade.",
            )

        from_ent.sync_coins()
        actor.sync_coins()
        view = offer.to_view(self.current_tick, self.items)
        self.pending_trades.pop(offer.id, None)
        self._inc_stat(from_ent.id, "trades_completed", 1)
        self._inc_stat(actor.id, "trades_completed", 1)

        self._record_event(
            event_type="trade_completed",
            actor_id=actor.id,
            x=actor.x,
            y=actor.y,
            summary=f"{from_ent.name} and {actor.name} traded: {view.offer_summary} ⇄ {view.request_summary}.",
            payload={
                **view.model_dump(),
                "hear_range": SPEECH_HEAR_RANGE,
            },
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Trade completed with {from_ent.name}: received {view.offer_summary} for {view.request_summary}.",
            details=view.model_dump(),
        )

    def _handle_trade_decline(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        raw_tid = str(req.params.get("trade_id") or "").strip() or None
        offer = self._find_trade_for_actor(actor.id, raw_tid, incoming_only=False)
        if offer is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TRADE_NOT_FOUND",
                message="No active trade offer to decline or cancel.",
            )
        view = offer.to_view(self.current_tick, self.items)
        self.pending_trades.pop(offer.id, None)
        is_cancel = offer.from_entity_id == actor.id
        other_name = offer.to_name if is_cancel else offer.from_name
        verb = "cancelled" if is_cancel else "declined"
        self._record_event(
            event_type="trade_declined",
            actor_id=actor.id,
            x=actor.x,
            y=actor.y,
            summary=f"{actor.name} {verb} the trade offer with {other_name}.",
            payload={
                **view.model_dump(),
                "cancelled_by_offerer": is_cancel,
                "hear_range": SPEECH_HEAR_RANGE,
            },
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"You {verb} the trade offer with {other_name}.",
            details=view.model_dump(),
        )

    # ------------------------------------------------------------------
    # Stage 4B: Farming Skill (Planting Seeds, Growth & Check Health)
    # ------------------------------------------------------------------
    def _agent_planted_tree_cap(self, actor: SimEntity) -> int:
        return min(PLANTED_TREE_AGENT_CAP_MAX, 3 + actor.skills.level("farming") // 10)

    def _is_valid_plant_tile(self, x: int, y: int) -> tuple[bool, str, str]:
        if not self.world_map.in_bounds(x, y):
            return False, "OUT_OF_BOUNDS", f"Tile ({x}, {y}) is outside the world."
        code = self.world_map.get_tile_code(x, y)
        if code not in (".", "p"):
            return False, "INVALID_SOIL", "Seeds can only be planted on open grass or dirt."
        if self.world_map.security_level_at(x, y) == "bank_safe":
            return False, "BANK_SANCTUARY_PROTECTED", "You cannot plant trees inside the Bank Sanctuary."
        if self.world_map.get_object_at(x, y) is not None:
            return False, "TILE_OCCUPIED", f"Tile ({x}, {y}) already has an object."
        # Enforce minimum 2-tile spacing from any tree or blocking object
        for nearby in self.world_map.objects_in_range(x, y, 1):
            if nearby.blocks_movement or "tree" in nearby.kind or "planted" in nearby.tags:
                return (
                    False,
                    "TOO_CLOSE_TO_OBJECT",
                    "Planted trees need at least 2 tiles of clear space from other trees and obstacles.",
                )
        return True, "", ""

    def _handle_plant(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        item_id = str(req.params.get("item_id", "")).strip().lower()
        if not item_id:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_PARAMS",
                message="plant requires 'item_id' (e.g. 'pine_seed').",
            )
        idef = self.items.get(item_id)
        if idef is None or idef.category != "seed" or not idef.grows_into_kind:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_A_SEED",
                message=f"'{item_id}' is not a plantable seed.",
            )
        if actor.inv.count_item(item_id) < 1:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="MISSING_SEED",
                message=f"You do not have any {idef.name} to plant.",
            )
        farm_lvl = actor.skills.level("farming")
        if farm_lvl < idef.req_level:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INSUFFICIENT_SKILL_LEVEL",
                message=f"Requires Farming level {idef.req_level} to plant {idef.name}.",
            )

        # Resolve target tile (explicit x, y or nearest valid adjacent tile within 2)
        if "x" in req.params and "y" in req.params:
            try:
                tx, ty = int(req.params["x"]), int(req.params["y"])
            except (TypeError, ValueError):
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="INVALID_PARAMS",
                    message="Planting coordinates x and y must be integers.",
                )
            if self.world_map.chebyshev_distance(actor.x, actor.y, tx, ty) > 2:
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="OUT_OF_RANGE",
                    message=f"Move closer to ({tx}, {ty}) to plant a seed.",
                )
            ok, reason, msg = self._is_valid_plant_tile(tx, ty)
            if not ok:
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code=reason,
                    message=msg,
                )
        else:
            found_tile: tuple[int, int] | None = None
            for radius in (1, 2):
                for dy in range(-radius, radius + 1):
                    for dx in range(-radius, radius + 1):
                        if dx == 0 and dy == 0:
                            continue
                        cx, cy = actor.x + dx, actor.y + dy
                        ok, _, _ = self._is_valid_plant_tile(cx, cy)
                        if ok:
                            found_tile = (cx, cy)
                            break
                    if found_tile is not None:
                        break
                if found_tile is not None:
                    break
            if found_tile is None:
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="NO_VALID_PLANT_TILE",
                    message="No open grass or dirt tile with enough spacing nearby to plant.",
                )
            tx, ty = found_tile

        # Enforce all 3 finite planted-tree caps (world, chunk, per-agent)
        if len(self.planted_trees) >= self._world_planted_tree_cap:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="WORLD_TREE_CAP_REACHED",
                message=f"The world cannot support more than {self._world_planted_tree_cap} planted trees at once.",
            )
        cs = self.world_map.chunk_size
        target_ck = (tx // cs, ty // cs)
        chunk_count = sum(
            1 for pt in self.planted_trees.values() if (pt.x // cs, pt.y // cs) == target_ck
        )
        if chunk_count >= PLANTED_TREE_CHUNK_CAP:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="CHUNK_TREE_CAP_REACHED",
                message=f"This area already has {PLANTED_TREE_CHUNK_CAP} planted trees; plant further away.",
            )
        agent_cap = self._agent_planted_tree_cap(actor)
        owned_count = sum(1 for pt in self.planted_trees.values() if pt.owner_id == actor.id)
        if owned_count >= agent_cap:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="AGENT_TREE_CAP_REACHED",
                message=f"You already tend {owned_count}/{agent_cap} planted trees (higher Farming raises your limit).",
            )

        # Consume seed and create planted tree
        actor.inv.remove_item(item_id, 1)
        tree_kind = idef.grows_into_kind
        adef = self.asset_types.get(tree_kind)
        base_name = adef.name if adef else tree_kind.replace("_", " ").title()
        growth_ticks = max(1, idef.growth_ticks or 1500)
        ymin = max(1, idef.planted_yield_min or 10)
        ymax = max(ymin, idef.planted_yield_max or ymin)
        bonus_logs = farm_lvl // 20
        rolled_yield = self.rng.randint(ymin, ymax) + bonus_logs

        pt_id = f"obj_planted_{tree_kind}_{uuid.uuid4().hex[:6]}"
        pt = PlantedTreeState(
            id=pt_id,
            owner_id=actor.id,
            seed_item_id=item_id,
            tree_kind=tree_kind,
            growth_type=idef.growth_type or "tree",
            x=tx,
            y=ty,
            planted_at_tick=self.current_tick,
            mature_at_tick=self.current_tick + growth_ticks,
            stage="seedling",
            health_checked=False,
            remaining_yield=rolled_yield,
            max_yield=rolled_yield,
        )
        self.planted_trees[pt.id] = pt
        obj = WorldObject(
            id=pt.id,
            kind=pt.tree_kind,
            name=pt.display_name(base_name),
            x=tx,
            y=ty,
            blocks_movement=True,
            interact_range=1,
            tags=["planted", "farming", f"owner:{actor.id}", "stage:seedling"],
            description=f"A {pt.stage} {base_name.lower()} planted by {actor.name}.",
            interact_message=f"You examine the {pt.display_name(base_name).lower()}.",
        )
        self.world_map.add_object(obj)
        if pt.tree_kind in self.resource_types:
            self.resource_states[pt.id] = ResourceNodeState(object_id=pt.id)
        self._dirty_object_ids.add(pt.id)

        xp_base = max(5, idef.plant_xp or 15)
        gained_xp, leveled_up, new_lvl = actor.skills.add_xp(
            "farming", xp_base, self.config.xp_rate_multiplier
        )
        if actor.is_inhabitant:
            self._inc_stat(actor.id, "trees_planted", 1)

        self._record_event(
            event_type="tree_planted",
            actor_id=actor.id,
            x=tx,
            y=ty,
            summary=f"{actor.name} planted a {idef.name} at ({tx}, {ty}).",
            payload={
                "object_id": pt.id,
                "seed_item_id": item_id,
                "tree_kind": tree_kind,
                "mature_at_tick": pt.mature_at_tick,
            },
        )
        if leveled_up:
            self._record_event(
                event_type="skill_level_up",
                actor_id=actor.id,
                x=actor.x,
                y=actor.y,
                summary=f"{actor.name} reached Farming level {new_lvl}!",
                payload={"skill": "farming", "level": new_lvl},
            )

        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Planted {idef.name} at ({tx}, {ty}) (+{gained_xp} Farming XP).",
            details={
                "object_id": pt.id,
                "x": tx,
                "y": ty,
                "stage": pt.stage,
                "mature_at_tick": pt.mature_at_tick,
                "xp_gained": gained_xp,
                "level": new_lvl,
            },
        )

    def _handle_check_tree(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        target_id = str(req.params.get("target_id", "")).strip()
        pt = self.planted_trees.get(target_id)
        if pt is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="That is not a planted tree.",
            )
        if pt.owner_id != actor.id:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_TREE_OWNER",
                message="Only the planter can check this tree's health for Farming XP.",
            )
        if self.world_map.chebyshev_distance(actor.x, actor.y, pt.x, pt.y) > 2:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message="Move closer to check your tree's health.",
            )
        if pt.stage != "mature":
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TREE_NOT_MATURE",
                message=f"Your tree is still a {pt.stage}; wait until it matures.",
            )
        if pt.health_checked:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="ALREADY_CHECKED",
                message="You have already checked this tree's health.",
            )

        pt.health_checked = True
        self._dirty_object_ids.add(pt.id)
        seed_def = self.items.get(pt.seed_item_id)
        xp_base = max(25, (seed_def.check_health_xp if seed_def else 0) or 180)
        gained_xp, leveled_up, new_lvl = actor.skills.add_xp(
            "farming", xp_base, self.config.xp_rate_multiplier
        )
        self._record_event(
            event_type="tree_health_checked",
            actor_id=actor.id,
            x=pt.x,
            y=pt.y,
            summary=f"{actor.name} checked their mature tree's health (+{gained_xp} Farming XP).",
            payload={"object_id": pt.id, "xp_gained": gained_xp},
        )
        if leveled_up:
            self._record_event(
                event_type="skill_level_up",
                actor_id=actor.id,
                x=actor.x,
                y=actor.y,
                summary=f"{actor.name} reached Farming level {new_lvl}!",
                payload={"skill": "farming", "level": new_lvl},
            )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Your tree is healthy and ready to chop! (+{gained_xp} Farming XP).",
            details={
                "object_id": pt.id,
                "xp_gained": gained_xp,
                "level": new_lvl,
                "remaining_yield": pt.remaining_yield,
            },
        )

    # ------------------------------------------------------------------
    # Stage 4B.5: Shopkeeper Buy/Sell & Admin Sprites/Shops/Bulletin
    # ------------------------------------------------------------------
    def _is_near_shop(self, actor: SimEntity) -> bool:
        for obj in self.world_map.objects_in_range(actor.x, actor.y, 3):
            if obj.kind == "shop_counter" or "shop" in obj.tags:
                return True
        for other in self.entities.values():
            if other.kind == "npc" and other.is_alive and other.visual_role == "shopkeeper":
                if self.world_map.chebyshev_distance(actor.x, actor.y, other.x, other.y) <= 3:
                    return True
        return False

    def _handle_buy(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        if not self._is_near_shop(actor):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_NEAR_SHOP",
                message="You must be near a shopkeeper or shop counter to buy items.",
            )
        shop_id = str(req.params.get("shop_id", "barnaby_general")).strip().lower() or "barnaby_general"
        item_id = str(req.params.get("item_id", "")).strip().lower()
        try:
            qty = max(1, int(req.params.get("quantity", 1)))
        except (TypeError, ValueError):
            qty = 1
        shop = self.shops.get(shop_id)
        if shop is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="SHOP_NOT_FOUND",
                message=f"Shop '{shop_id}' does not exist.",
            )
        entry = shop["stock"].get(item_id)
        if entry is None or entry["quantity"] < qty:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_STOCK",
                message=f"That shop does not have {qty}x '{item_id}' in stock.",
            )
        idef = self.items.get(item_id)
        if idef is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="UNKNOWN_ITEM",
                message=f"Unknown item '{item_id}'.",
            )
        total_cost = int(entry["buy_price"]) * qty
        if actor.inv.count_item("coins") < total_cost:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INSUFFICIENT_COINS",
                message=f"Need {total_cost} coins to buy {qty}x {idef.name}.",
            )
        if not actor.inv.can_add_item(self.items, item_id, qty):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVENTORY_FULL",
                message="Your inventory does not have space for that purchase.",
            )
        actor.inv.remove_item("coins", total_cost)
        actor.inv.add_item(self.items, item_id, qty)
        actor.sync_coins()
        entry["quantity"] -= qty
        self._record_event(
            event_type="shop_trade",
            actor_id=actor.id,
            x=actor.x,
            y=actor.y,
            summary=f"{actor.name} bought {qty}x {idef.name} from {shop['name']} for {total_cost} coins.",
            payload={"shop_id": shop_id, "side": "buy", "item_id": item_id, "quantity": qty, "coins": total_cost},
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Bought {qty}x {idef.name} for {total_cost} coins.",
            details={"shop_id": shop_id, "item_id": item_id, "quantity": qty, "total_cost": total_cost},
        )

    def _handle_sell(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        if not self._is_near_shop(actor):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_NEAR_SHOP",
                message="You must be near a shopkeeper or shop counter to sell items.",
            )
        shop_id = str(req.params.get("shop_id", "barnaby_general")).strip().lower() or "barnaby_general"
        item_id = str(req.params.get("item_id", "")).strip().lower()
        try:
            qty = max(1, int(req.params.get("quantity", 1)))
        except (TypeError, ValueError):
            qty = 1
        if item_id == "coins":
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_ITEM",
                message="You cannot sell coins for coins.",
            )
        idef = self.items.get(item_id)
        if idef is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_ITEM",
                message=f"Unknown item '{item_id}'.",
            )
        have = actor.inv.count_item(item_id)
        if have <= 0:
            banked = actor.inv.bank.get(item_id, 0)
            if banked > 0:
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="ITEM_IN_BANK",
                    message=f"You have 0x {idef.name} in your pack, but {banked}x in your bank chest—withdraw them with bank_withdraw first.",
                    details={"item_id": item_id, "in_bank": banked},
                )
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INSUFFICIENT_ITEMS",
                message=f"You do not have any '{item_id}' in your pack to sell.",
            )
        qty = min(qty, have)
        shop = self.shops.get(shop_id) or {"shop_id": shop_id, "name": "General Store", "stock": {}}
        entry = shop["stock"].get(item_id)
        unit_price = int(entry["sell_price"]) if entry is not None else max(1, idef.value // 2)
        total_payout = unit_price * qty
        actor.inv.remove_item(item_id, qty)
        actor.inv.add_item(self.items, "coins", total_payout)
        actor.sync_coins()
        if entry is not None:
            entry["quantity"] += qty
        self._record_event(
            event_type="shop_trade",
            actor_id=actor.id,
            x=actor.x,
            y=actor.y,
            summary=f"{actor.name} sold {qty}x {idef.name} at {shop['name']} for {total_payout} coins.",
            payload={"shop_id": shop_id, "side": "sell", "item_id": item_id, "quantity": qty, "coins": total_payout},
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Sold {qty}x {idef.name} for {total_payout} coins.",
            details={"shop_id": shop_id, "item_id": item_id, "quantity": qty, "total_payout": total_payout},
        )

    # ------------------------------------------------------------------
    # Stage 4C: Personal Construction & Smithing Mechanics
    # ------------------------------------------------------------------
    def _attach_structure_object(self, st: StructureState) -> WorldObject:
        bp = self.blueprint_registry.get(st.blueprint_id)
        base_name = bp.name if bp else st.blueprint_id.replace("_", " ").title()
        is_unclaimed = not bool(st.owner_id)
        if st.state == "site":
            name = f"{base_name} (Unclaimed Site {st.work_done}/{st.work_required})" if is_unclaimed else f"{base_name} (Site {st.work_done}/{st.work_required})"
        else:
            name = f"{base_name} (Unclaimed)" if is_unclaimed else base_name
        blocks = bp.blocks_movement if bp else True
        passable_by: frozenset[str] = (
            frozenset({st.owner_id, *st.co_owners})
            if (st.state == "complete" and not is_unclaimed and bp is not None and bp.owner_passable)
            else frozenset()
        )
        desc = (
            f"An unclaimed {base_name} waiting for an inhabitant to claim it."
            if is_unclaimed
            else (
                f"A construction site for a {base_name} ({st.work_done}/{st.work_required} work completed)."
                if st.state == "site"
                else (bp.description if bp and bp.description else f"A player-built {base_name}.")
            )
        )
        tags = ["structure", f"blueprint:{st.blueprint_id}", f"state:{st.state}"]
        if is_unclaimed:
            tags.append("unclaimed")
        else:
            tags.append(f"owner:{st.owner_id}")
        obj = WorldObject(
            id=st.id,
            kind=st.blueprint_id,
            name=name,
            x=st.x,
            y=st.y,
            width=st.width,
            height=st.height,
            blocks_movement=blocks,
            interact_range=1,
            tags=tags,
            description=desc,
            interact_message=(
                f"This {base_name} is unclaimed! Claim it to make it yours."
                if is_unclaimed
                else f"You inspect the {name}."
            ),
            passable_by=passable_by,
        )
        if st.id in self.world_map.objects:
            self.world_map.remove_object(st.id)
        self.world_map.add_object(obj)
        return obj

    def _is_near_object_kind(
        self, actor: SimEntity, kinds: set[str], max_range: int = 2
    ) -> WorldObject | None:
        for obj in self.world_map.objects.values():
            if obj.kind not in kinds:
                continue
            st = self.structures.get(obj.id)
            if st is not None and st.state != "complete":
                continue
            min_d = min(
                self.world_map.chebyshev_distance(actor.x, actor.y, fx, fy)
                for fx, fy in obj.occupied_tiles()
            )
            if min_d <= max_range:
                return obj
        return None

    def _settlement_for_tile(self, tx: int, ty: int) -> SettlementState | None:
        for sm in self.settlements.values():
            if sm.contains_tile(tx, ty):
                return sm
        return None

    def _settlement_for_hall(self, hall_structure_id: str) -> SettlementState | None:
        for sm in self.settlements.values():
            if sm.hall_structure_id == hall_structure_id:
                return sm
        return None

    def _best_rest_bonus_for(self, ent: SimEntity) -> int:
        best = 0
        ent_settlement = self._settlement_for_tile(ent.x, ent.y)
        for st in self.structures.values():
            if st.state != "complete":
                continue
            bp = self.blueprint_registry.get(st.blueprint_id)
            if bp is None or bp.rest_bonus <= 0:
                continue
            if bp.is_home and not st.is_owner_or_co_owner(ent.id):
                continue
            # Wells inside a settlement claim grant rest_bonus to any member inside that claim
            if (
                st.blueprint_id == "well"
                and ent_settlement is not None
                and ent.id in ent_settlement.member_ids
                and ent_settlement.contains_tile(st.x, st.y)
            ):
                best = max(best, bp.rest_bonus)
                continue
            if st.distance_to(ent.x, ent.y) <= 3:
                best = max(best, bp.rest_bonus)
        return best

    def _find_home_respawn_tile(self, victim: SimEntity) -> tuple[int, int] | None:
        homes = [
            st
            for st in self.structures.values()
            if st.state == "complete"
            and st.is_owner_or_co_owner(victim.id)
            and (self.blueprint_registry.get(st.blueprint_id) is not None)
            and bool(self.blueprint_registry.get(st.blueprint_id).is_home)  # type: ignore[union-attr]
        ]
        if not homes:
            return None
        # Prefer the most recently built completed home
        homes.sort(key=lambda s: s.created_tick, reverse=True)
        for home in homes:
            for fx, fy in home.footprint_tiles():
                if self.world_map.is_walkable(fx, fy, entity_id=victim.id):
                    return (fx, fy)
            for dy in range(-1, home.height + 1):
                for dx in range(-1, home.width + 1):
                    tx, ty = home.x + dx, home.y + dy
                    if self.world_map.in_bounds(tx, ty) and self.world_map.is_walkable(tx, ty, entity_id=victim.id):
                        return (tx, ty)
        return None

    def _handle_saw_plank(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        bench = self._is_near_object_kind(actor, {"sawmill_bench", "workbench"}, max_range=2)
        if bench is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_NEAR_SAWMILL",
                message="You must be near a sawmill bench or completed workbench to saw planks.",
            )
        if actor.inv.has_tool_tag(self.items, "saw") is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="MISSING_TOOL",
                message="You need a saw to cut logs into planks.",
            )
        log_id = str(req.params.get("item_id", "logs")).strip().lower() or "logs"
        recipes = {
            "logs": ("plank", 10),
            "oak_logs": ("oak_plank", 18),
        }
        if log_id not in recipes:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_RECIPE",
                message="You can saw 'logs' into planks or 'oak_logs' into oak planks.",
            )
        out_item_id, xp_each = recipes[log_id]
        try:
            qty = max(1, min(28, int(req.params.get("quantity", 1))))
        except (TypeError, ValueError):
            qty = 1
        have = actor.inv.count_item(log_id)
        if have <= 0:
            banked = actor.inv.bank.get(log_id, 0)
            if banked > 0:
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="ITEM_IN_BANK",
                    message=f"You have 0x {log_id} in your pack, but {banked}x in your bank chest—withdraw them with bank_withdraw first.",
                    details={"item_id": log_id, "in_bank": banked},
                )
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INSUFFICIENT_ITEMS",
                message=f"You do not have any {log_id} in your pack to saw planks.",
            )
        qty = min(qty, have)
        # Step down qty if inventory space is tighter than requested
        actual_qty = 0
        for try_qty in range(qty, 0, -1):
            actor.inv.remove_item(log_id, try_qty)
            if actor.inv.add_item(self.items, out_item_id, try_qty):
                actual_qty = try_qty
                break
            actor.inv.add_item(self.items, log_id, try_qty)
        if actual_qty <= 0:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVENTORY_FULL",
                message="Your inventory is too full to hold planks.",
            )
        qty = actual_qty
        gained_xp, leveled_up, new_lvl = actor.skills.add_xp(
            "construction", xp_each * qty, self.config.xp_rate_multiplier
        )
        out_def = self.items.get(out_item_id)
        out_name = out_def.name if out_def else out_item_id
        self._record_event(
            event_type="plank_sawn",
            actor_id=actor.id,
            x=actor.x,
            y=actor.y,
            summary=f"{actor.name} sawed {qty}x {out_name} at {bench.name}.",
            payload={"output_item": out_item_id, "quantity": qty, "xp_gained": gained_xp},
        )
        if leveled_up:
            self._record_event(
                event_type="skill_level_up",
                actor_id=actor.id,
                x=actor.x,
                y=actor.y,
                summary=f"{actor.name} reached Construction level {new_lvl}!",
                payload={"skill": "construction", "level": new_lvl},
            )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Sawed {qty}x {out_name} (+{gained_xp} Construction XP).",
            details={"item_id": out_item_id, "quantity": qty, "xp_gained": gained_xp, "level": new_lvl},
        )

    def _execute_recipe(
        self, actor: SimEntity, req: ActionRequest, expected_skill: str
    ) -> ActionResult:
        recipe_id = str(req.params.get("recipe", req.params.get("item_id", ""))).strip().lower()
        try:
            qty = max(1, min(20, int(req.params.get("quantity", 1))))
        except (TypeError, ValueError):
            qty = 1

        rdef = self.recipes.get(recipe_id)
        if rdef is None or rdef.skill != expected_skill:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_RECIPE",
                message=f"Unknown {expected_skill} recipe '{recipe_id}'.",
            )

        station_name = "hand"
        if rdef.station_kinds:
            station = self._is_near_object_kind(actor, set(rdef.station_kinds), max_range=2)
            if station is None:
                stations_txt = " or ".join(k.replace("_", " ") for k in rdef.station_kinds)
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="NOT_NEAR_STATION",
                    message=f"You must be near a {stations_txt} to make {rdef.name}.",
                )
            station_name = station.name

        if actor.skills.level(expected_skill) < rdef.req_level:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="LEVEL_TOO_LOW",
                message=f"Requires {expected_skill.capitalize()} level {rdef.req_level}.",
            )

        if rdef.requires_tool_tag and actor.inv.has_tool_tag(self.items, rdef.requires_tool_tag) is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="MISSING_TOOL",
                message=f"You need a {rdef.requires_tool_tag.replace('_', ' ')} for {rdef.name}.",
            )

        if rdef.inputs:
            max_craftable = min(
                actor.inv.count_item(mat_id) // mat_need for mat_id, mat_need in rdef.inputs
            )
            if max_craftable <= 0:
                for mat_id, mat_need in rdef.inputs:
                    have_mat = actor.inv.count_item(mat_id)
                    if have_mat < mat_need:
                        banked = actor.inv.bank.get(mat_id, 0)
                        if banked > 0:
                            return ActionResult(
                                request_id=req.request_id,
                                actor_id=actor.id,
                                tick_resolved=self.current_tick,
                                status="rejected",
                                reason_code="ITEM_IN_BANK",
                                message=f"You need {mat_need}x {mat_id} in your pack (have {have_mat}, but {banked}x in bank chest—withdraw with bank_withdraw first).",
                                details={"item_id": mat_id, "in_bank": banked},
                            )
                        return ActionResult(
                            request_id=req.request_id,
                            actor_id=actor.id,
                            tick_resolved=self.current_tick,
                            status="rejected",
                            reason_code="INSUFFICIENT_ITEMS",
                            message=f"You need {mat_need}x {mat_id} to make {rdef.name} (you have {have_mat}).",
                        )
            qty = min(qty, max_craftable)

        # Step down qty if inventory space is tighter than requested
        actual_qty = 0
        for try_qty in range(qty, 0, -1):
            total_try = rdef.output_qty * try_qty
            for mat_id, mat_need in rdef.inputs:
                actor.inv.remove_item(mat_id, mat_need * try_qty)
            if actor.inv.add_item(self.items, rdef.output_item, total_try):
                actual_qty = try_qty
                break
            for mat_id, mat_need in rdef.inputs:
                actor.inv.add_item(self.items, mat_id, mat_need * try_qty)
        if actual_qty <= 0:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVENTORY_FULL",
                message="Your inventory does not have space for the crafted items.",
            )
        qty = actual_qty
        total_out = rdef.output_qty * qty

        gained_xp, leveled_up, new_lvl = actor.skills.add_xp(
            expected_skill, rdef.xp * qty, self.config.xp_rate_multiplier
        )
        out_def = self.items.get(rdef.output_item)
        out_name = out_def.name if out_def else rdef.output_item

        if actor.is_inhabitant:
            stat_key = {
                "cooking": "food_cooked",
                "crafting": "items_crafted",
                "smithing": "items_smithed",
            }.get(expected_skill, "items_crafted")
            self._inc_stat(actor.id, stat_key, total_out)

        verb = {"cooking": "cooked", "crafting": "crafted", "smithing": "smithed"}[expected_skill]
        ev_type = {"cooking": "food_cooked", "crafting": "item_crafted", "smithing": "item_smithed"}[expected_skill]
        self._record_event(
            event_type=ev_type,
            actor_id=actor.id,
            x=actor.x,
            y=actor.y,
            summary=f"{actor.name} {verb} {total_out}x {out_name} (at {station_name}).",
            payload={"recipe": rdef.id, "output_item": rdef.output_item, "quantity": total_out, "xp_gained": gained_xp},
        )
        if leveled_up:
            self._record_event(
                event_type="skill_level_up",
                actor_id=actor.id,
                x=actor.x,
                y=actor.y,
                summary=f"{actor.name} reached {expected_skill.capitalize()} level {new_lvl}!",
                payload={"skill": expected_skill, "level": new_lvl},
            )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"{verb.capitalize()} {total_out}x {out_name} (+{gained_xp} {expected_skill.capitalize()} XP).",
            details={"recipe": rdef.id, "item_id": rdef.output_item, "quantity": total_out, "xp_gained": gained_xp, "level": new_lvl},
        )

    def _handle_smith(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        return self._execute_recipe(actor, req, "smithing")

    def _handle_cook(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        return self._execute_recipe(actor, req, "cooking")

    def _handle_craft(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        return self._execute_recipe(actor, req, "crafting")

    def _handle_place_blueprint(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        bp_id = str(req.params.get("blueprint_id", "")).strip().lower()
        bp = self.blueprint_registry.get(bp_id)
        if bp is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="UNKNOWN_BLUEPRINT",
                message=f"Unknown structure blueprint '{bp_id}'.",
            )
        if actor.skills.level("construction") < bp.req_level:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="LEVEL_TOO_LOW",
                message=f"Placing {bp.name} requires Construction level {bp.req_level}.",
            )
        try:
            tx = int(req.params.get("x", actor.x + 1))
            ty = int(req.params.get("y", actor.y))
        except (TypeError, ValueError):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_PARAMS",
                message="place_blueprint requires integer 'x' and 'y' coordinates.",
            )

        footprint = [
            (tx + dx, ty + dy)
            for dy in range(bp.height)
            for dx in range(bp.width)
        ]
        min_dist = min(self.world_map.chebyshev_distance(actor.x, actor.y, fx, fy) for fx, fy in footprint)
        if min_dist > 3:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message="Move within 3 tiles of the plot to place a blueprint.",
            )

        zone = self.world_map.security_level_at(tx, ty)
        if zone == "bank_safe" or zone not in bp.allowed_zones:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="ZONE_NOT_ALLOWED",
                message=f"{bp.name} cannot be built in {zone} territory.",
            )

        # Zone structure caps per owner (+4 inside a settlement where actor is a member)
        zone_caps = {"guarded": 2, "borderlands": 4}
        if zone in zone_caps:
            cap = zone_caps[zone]
            sm = self._settlement_for_tile(tx, ty)
            if sm is not None and actor.id in sm.member_ids:
                cap += 4
            owned_in_zone = sum(
                1
                for st in self.structures.values()
                if st.owner_id == actor.id and self.world_map.security_level_at(st.x, st.y) == zone
            )
            if owned_in_zone >= cap:
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="ZONE_STRUCTURE_CAP",
                    message=f"You already have {owned_in_zone}/{cap} structures in {zone} territory.",
                )

        # Verify every tile of the w×h footprint is in bounds, valid terrain, clear of objects/entities, and allowed zone
        for fx, fy in footprint:
            if not self.world_map.in_bounds(fx, fy):
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="OUT_OF_BOUNDS",
                    message="Blueprint footprint extends outside the world bounds.",
                )
            fzone = self.world_map.security_level_at(fx, fy)
            if fzone == "bank_safe" or fzone not in bp.allowed_zones:
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="ZONE_NOT_ALLOWED",
                    message=f"Tile ({fx}, {fy}) is in restricted {fzone} territory.",
                )
            if bp.requires_water:
                if self.world_map.get_tile_code(fx, fy) != "~":
                    return ActionResult(
                        request_id=req.request_id,
                        actor_id=actor.id,
                        tick_resolved=self.current_tick,
                        status="rejected",
                        reason_code="REQUIRES_WATER",
                        message=f"{bp.name} must be placed on water tiles (tile ({fx}, {fy}) is not water).",
                    )
            else:
                if not self.world_map.is_walkable(fx, fy):
                    return ActionResult(
                        request_id=req.request_id,
                        actor_id=actor.id,
                        tick_resolved=self.current_tick,
                        status="rejected",
                        reason_code="TILE_BLOCKED",
                        message=f"Tile ({fx}, {fy}) is blocked or unwalkable.",
                    )
            if self.world_map.get_object_at(fx, fy) is not None:
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="TILE_OCCUPIED",
                    message=f"Tile ({fx}, {fy}) already has an object on it.",
                )
            if any(e.is_alive and e.x == fx and e.y == fy for e in self.entities.values()):
                return ActionResult(
                    request_id=req.request_id,
                    actor_id=actor.id,
                    tick_resolved=self.current_tick,
                    status="rejected",
                    reason_code="TILE_OCCUPIED",
                    message=f"Someone is standing on ({fx}, {fy}).",
                )

        st_id = f"struct_{bp.id}_{uuid.uuid4().hex[:8]}"
        st = StructureState(
            id=st_id,
            blueprint_id=bp.id,
            owner_id=actor.id,
            co_owners=[],
            x=tx,
            y=ty,
            width=bp.width,
            height=bp.height,
            state="site",
            hp=max(10, bp.max_hp // 4),
            max_hp=bp.max_hp,
            work_done=0,
            work_required=bp.work_ticks,
            materials_delivered={},
            contributors={actor.id: 0},
            created_tick=self.current_tick,
            last_worked_tick=self.current_tick,
            decay_at_tick=self.current_tick + SITE_DECAY_TICKS,
            storage={},
        )
        self.structures[st.id] = st
        self._attach_structure_object(st)
        self._dirty_object_ids.add(st.id)

        self._record_event(
            event_type="blueprint_placed",
            actor_id=actor.id,
            x=tx,
            y=ty,
            summary=f"{actor.name} staked out a {bp.name} construction site at ({tx}, {ty}).",
            payload={"structure_id": st.id, "blueprint_id": bp.id, "width": bp.width, "height": bp.height},
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Placed {bp.name} construction site at ({tx}, {ty}). Deliver materials and build!",
            details={"structure_id": st.id, "blueprint_id": bp.id, "x": tx, "y": ty},
        )

    def _handle_build(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        target_id = str(req.params.get("target_id", req.params.get("structure_id", ""))).strip()
        st = self.structures.get(target_id)
        if st is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="No construction site found with that ID.",
            )
        if st.state == "complete":
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="ALREADY_COMPLETE",
                message="That structure is already complete.",
            )
        if st.distance_to(actor.x, actor.y) > 2:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message="Move within 2 tiles of the construction site to build.",
            )
        bp = self.blueprint_registry.get(st.blueprint_id)
        if bp is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="UNKNOWN_BLUEPRINT",
                message="Blueprint definition for this site is missing.",
            )
        if bp.requires_hammer and actor.inv.has_tool_tag(self.items, "hammer") is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="MISSING_TOOL",
                message=f"You need a hammer to build {bp.name}.",
            )

        # Pull any remaining required materials from actor inventory into the site
        delivered_now: dict[str, int] = {}
        for mat_id, req_qty in bp.materials:
            already = st.materials_delivered.get(mat_id, 0)
            still_needed = max(0, req_qty - already)
            if still_needed > 0:
                have = actor.inv.count_item(mat_id)
                take = min(still_needed, have)
                if take > 0:
                    actor.inv.remove_item(mat_id, take)
                    st.materials_delivered[mat_id] = already + take
                    delivered_now[mat_id] = take

        missing_mats = {
            mat_id: req_qty - st.materials_delivered.get(mat_id, 0)
            for mat_id, req_qty in bp.materials
            if st.materials_delivered.get(mat_id, 0) < req_qty
        }
        # Allow work progress once at least some materials are present (or none required),
        # but completion requires 100% of materials delivered.
        if not delivered_now and missing_mats and st.work_done >= max(0, st.work_required - 1):
            missing_str = ", ".join(f"{v}x {k}" for k, v in missing_mats.items())
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="MISSING_MATERIALS",
                message=f"Site still needs materials before completion: {missing_str}.",
                details={"missing_materials": missing_mats},
            )

        st.work_done = min(st.work_required, st.work_done + 1)
        st.contributors[actor.id] = st.contributors.get(actor.id, 0) + 1
        st.last_worked_tick = self.current_tick
        st.decay_at_tick = self.current_tick + SITE_DECAY_TICKS

        gained_xp, leveled_up, new_lvl = actor.skills.add_xp(
            "construction", bp.xp_per_work, self.config.xp_rate_multiplier
        )

        active_builders = [eid for eid, w in st.contributors.items() if w > 0]
        needs_more_builders = max(0, bp.min_builders - len(active_builders))
        completed_now = (
            (st.work_done >= st.work_required)
            and (not missing_mats)
            and (needs_more_builders == 0)
        )
        founded_settlement: SettlementState | None = None
        if completed_now:
            st.state = "complete"
            st.hp = st.max_hp
            # Assign co-owners: any contributor with >= 10% of total work
            total_work = max(1, sum(st.contributors.values()))
            co_owners: list[str] = []
            for eid, w in st.contributors.items():
                if eid != st.owner_id and (w / total_work) >= 0.10:
                    co_owners.append(eid)
            st.co_owners = co_owners

            comp_xp, comp_lvl_up, new_lvl = actor.skills.add_xp(
                "construction", bp.completion_xp, self.config.xp_rate_multiplier
            )
            gained_xp += comp_xp
            leveled_up = leveled_up or comp_lvl_up
            if actor.is_inhabitant:
                self._inc_stat(actor.id, "structures_built", 1)

            # Bridge completion: turn water footprint tiles into walkable bridge 'b' tiles & rebuild HPA*
            if bp.requires_water:
                for fx, fy in st.footprint_tiles():
                    self.world_map.set_tile(fx, fy, "b")
                for eid in active_builders:
                    if eid in self.entities and self.entities[eid].is_inhabitant:
                        self._inc_stat(eid, "bridges_built", 1)

            # Settlement Hall completion: found a frontier settlement
            if bp.claim_radius > 0:
                founder_ent = self.entities.get(st.owner_id)
                founder_name = founder_ent.name if founder_ent else "Frontier"
                raw_sname = str(req.params.get("settlement_name", "")).strip()
                sname = raw_sname[:36] if raw_sname else f"{founder_name}'s Haven"
                sm = SettlementState(
                    id=f"settle_{uuid.uuid4().hex[:8]}",
                    hall_structure_id=st.id,
                    name=sname,
                    founder_id=st.owner_id,
                    member_ids=[st.owner_id, *st.co_owners],
                    center_x=st.x + st.width // 2,
                    center_y=st.y + st.height // 2,
                    claim_radius=bp.claim_radius,
                    created_tick=self.current_tick,
                )
                self.settlements[sm.id] = sm
                founded_settlement = sm
                if founder_ent and founder_ent.is_inhabitant:
                    self._inc_stat(st.owner_id, "settlements_founded", 1)
                self._record_event(
                    event_type="settlement_founded",
                    actor_id=st.owner_id,
                    x=sm.center_x,
                    y=sm.center_y,
                    summary=f"{sname} was founded by {founder_name} and {len(st.co_owners)} co-founders at ({sm.center_x}, {sm.center_y})!",
                    payload={"settlement_id": sm.id, "name": sname, "members": list(sm.member_ids)},
                )

        self._attach_structure_object(st)
        self._dirty_object_ids.add(st.id)

        if completed_now:
            self._record_event(
                event_type="structure_completed",
                actor_id=actor.id,
                x=st.x,
                y=st.y,
                summary=f"{actor.name} completed building {bp.name} at ({st.x}, {st.y})!",
                payload={
                    "structure_id": st.id,
                    "blueprint_id": bp.id,
                    "xp_gained": gained_xp,
                    "co_owners": list(st.co_owners),
                },
            )
        if leveled_up:
            self._record_event(
                event_type="skill_level_up",
                actor_id=actor.id,
                x=actor.x,
                y=actor.y,
                summary=f"{actor.name} reached Construction level {new_lvl}!",
                payload={"skill": "construction", "level": new_lvl},
            )

        if completed_now:
            msg = f"Completed {bp.name}! (+{gained_xp} Construction XP)"
        elif st.work_done >= st.work_required and not missing_mats and needs_more_builders > 0:
            msg = (
                f"Worked on {bp.name} ({st.work_done}/{st.work_required}, +{gained_xp} Construction XP). "
                f"Needs {needs_more_builders} more builder(s) to finish this group project."
            )
        else:
            msg = f"Worked on {bp.name} ({st.work_done}/{st.work_required}, +{gained_xp} Construction XP)."
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=msg,
            details={
                "structure_id": st.id,
                "state": st.state,
                "work_done": st.work_done,
                "work_required": st.work_required,
                "delivered": delivered_now,
                "missing_materials": missing_mats,
                "needs_more_builders": needs_more_builders,
                "co_owners": list(st.co_owners),
                "settlement_id": founded_settlement.id if founded_settlement else None,
                "xp_gained": gained_xp,
                "level": new_lvl,
            },
        )

    def _handle_repair(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        target_id = str(req.params.get("target_id", req.params.get("structure_id", ""))).strip()
        st = self.structures.get(target_id)
        if st is None or st.state != "complete":
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="No completed structure found with that ID.",
            )
        if not st.is_owner_or_co_owner(actor.id):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_OWNER",
                message="Only the owner or a co-owner can repair this structure.",
            )
        if st.distance_to(actor.x, actor.y) > 2:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message="Move closer to repair this structure.",
            )
        if st.hp >= st.max_hp:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="FULL_HP",
                message="This structure is already in full repair.",
            )
        repair_mat = "logs" if st.blueprint_id == "campfire" else "plank"
        if actor.inv.count_item(repair_mat) < 1:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INSUFFICIENT_ITEMS",
                message=f"You need 1x {repair_mat} to repair this structure.",
            )
        actor.inv.remove_item(repair_mat, 1)
        heal_amt = max(10, st.max_hp // 4)
        st.hp = min(st.max_hp, st.hp + heal_amt)
        self._dirty_object_ids.add(st.id)
        gained_xp, leveled_up, new_lvl = actor.skills.add_xp(
            "construction", 15, self.config.xp_rate_multiplier
        )
        if leveled_up:
            self._record_event(
                event_type="skill_level_up",
                actor_id=actor.id,
                x=actor.x,
                y=actor.y,
                summary=f"{actor.name} reached Construction level {new_lvl}!",
                payload={"skill": "construction", "level": new_lvl},
            )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Repaired structure to {st.hp}/{st.max_hp} HP (+{gained_xp} Construction XP).",
            details={"structure_id": st.id, "hp": st.hp, "max_hp": st.max_hp, "xp_gained": gained_xp},
        )

    def _handle_store(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        target_id = str(req.params.get("target_id", req.params.get("structure_id", ""))).strip()
        item_id = str(req.params.get("item_id", "")).strip().lower()
        try:
            qty = max(1, int(req.params.get("quantity", 1)))
        except (TypeError, ValueError):
            qty = 1
        st = self.structures.get(target_id)
        if st is None:
            obj = self.world_map.objects.get(target_id)
            if (obj is not None and obj.kind == "bank_chest") or "bank_chest" in target_id.lower():
                return self._handle_bank_deposit(actor, req)
        if st is None or st.state != "complete":
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="No completed storage structure found with that ID.",
            )
        if not st.is_owner_or_co_owner(actor.id):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_OWNER",
                message="Only the owner or co-owners can access this structure's storage.",
            )
        if st.distance_to(actor.x, actor.y) > 2:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message="Move closer to store items here.",
            )
        bp = self.blueprint_registry.get(st.blueprint_id)
        max_slots = bp.storage_slots if bp else 0
        if max_slots <= 0:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NO_STORAGE",
                message="This structure has no storage capacity.",
            )
        idef = self.items.get(item_id)
        if idef is None or actor.inv.count_item(item_id) < qty:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INSUFFICIENT_ITEMS",
                message=f"You do not have {qty}x '{item_id}' to store.",
            )
        if item_id not in st.storage and len(st.storage) >= max_slots:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="STORAGE_FULL",
                message=f"Structure storage is full ({len(st.storage)}/{max_slots} slots).",
            )
        actor.inv.remove_item(item_id, qty)
        actor.sync_coins()
        st.storage[item_id] = st.storage.get(item_id, 0) + qty
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Stored {qty}x {idef.name}.",
            details={"structure_id": st.id, "item_id": item_id, "quantity": qty, "stored_total": st.storage[item_id]},
        )

    def _handle_retrieve(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        target_id = str(req.params.get("target_id", req.params.get("structure_id", ""))).strip()
        item_id = str(req.params.get("item_id", "")).strip().lower()
        try:
            qty = max(1, int(req.params.get("quantity", 1)))
        except (TypeError, ValueError):
            qty = 1
        st = self.structures.get(target_id)
        if st is None:
            obj = self.world_map.objects.get(target_id)
            if (obj is not None and obj.kind == "bank_chest") or "bank_chest" in target_id.lower():
                return self._handle_bank_withdraw(actor, req)
        if st is None or st.state != "complete":
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="No completed storage structure found with that ID.",
            )
        if not st.is_owner_or_co_owner(actor.id):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_OWNER",
                message="Only the owner or co-owners can retrieve from this structure.",
            )
        if st.distance_to(actor.x, actor.y) > 2:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message="Move closer to retrieve items.",
            )
        stored_qty = st.storage.get(item_id, 0)
        if stored_qty < qty:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INSUFFICIENT_ITEMS",
                message=f"Storage only holds {stored_qty}x '{item_id}'.",
            )
        if not actor.inv.add_item(self.items, item_id, qty):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVENTORY_FULL",
                message="Your inventory does not have enough space.",
            )
        remaining = stored_qty - qty
        if remaining <= 0:
            st.storage.pop(item_id, None)
        else:
            st.storage[item_id] = remaining
        actor.sync_coins()
        idef = self.items.get(item_id)
        iname = idef.name if idef else item_id
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Retrieved {qty}x {iname}.",
            details={"structure_id": st.id, "item_id": item_id, "quantity": qty, "remaining": remaining},
        )

    def _handle_attack_structure(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        target_id = str(req.params.get("target_id", req.params.get("structure_id", ""))).strip()
        st = self.structures.get(target_id)
        if st is None or st.state != "complete":
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="No completed structure found with that ID.",
            )
        if st.distance_to(actor.x, actor.y) > 2:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message="Move within 2 tiles of the structure to attack it.",
            )
        zone = self.world_map.security_level_at(st.x, st.y)
        if zone != "lawless":
            if zone == "guarded" and not st.is_owner_or_co_owner(actor.id):
                actor.outlaw_until_tick = max(
                    actor.outlaw_until_tick,
                    self.current_tick + self.config.outlaw_duration_ticks,
                )
                self._record_event(
                    event_type="outlaw_flagged",
                    actor_id=actor.id,
                    x=actor.x,
                    y=actor.y,
                    summary=f"{actor.name} attempted to vandalize a structure in guarded territory and was flagged Outlaw!",
                    payload={"structure_id": st.id, "reason": "vandalism"},
                )
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="ZONE_PROTECTED",
                message=(
                    "Vandalism in guarded territory is forbidden—village guards have been alerted!"
                    if zone == "guarded"
                    else "Structures can only be raided in lawless territory."
                ),
            )

        bp = self.blueprint_registry.get(st.blueprint_id)
        bp_name = bp.name if bp else st.blueprint_id.replace("_", " ").title()
        weapon_id = actor.inv.equipment.get("weapon")
        weapon_def = self.items.get(weapon_id) if weapon_id else None
        weapon_str = weapon_def.strength_bonus if weapon_def else 0
        dmg = max(5, 6 + actor.skills.level("attack") // 3 + weapon_str)
        st.hp = max(0, st.hp - dmg)

        # Noisy raid alert to all owners & co-owners wherever they are (P0)
        alert_targets = list({st.owner_id, *st.co_owners})
        self._record_event(
            event_type="structure_under_attack",
            actor_id=actor.id,
            x=st.x,
            y=st.y,
            summary=f"ALERT: {actor.name} is raiding your {bp_name} at ({st.x}, {st.y}) ({st.hp}/{st.max_hp} HP)!",
            payload={
                "structure_id": st.id,
                "blueprint_id": st.blueprint_id,
                "raider_id": actor.id,
                "damage": dmg,
                "hp": st.hp,
                "max_hp": st.max_hp,
                "private_participants": alert_targets,
            },
        )

        destroyed = st.hp <= 0
        dropped_loot_count = 0
        if destroyed:
            self.structures.pop(st.id, None)
            self.world_map.remove_object(st.id)
            self._removed_object_ids.add(st.id)

            # Revert bridge tiles back to water if a bridge collapses
            if bp is not None and bp.requires_water:
                for fx, fy in st.footprint_tiles():
                    self.world_map.set_tile(fx, fy, "~")

            # Remove settlement if its Settlement Hall collapses
            sm = self._settlement_for_hall(st.id)
            if sm is not None:
                self.settlements.pop(sm.id, None)

            # Drop all stored items + 30% of build materials (raider gets first pick like AvA)
            pub_tick = self.current_tick + self.config.loot_private_ticks
            desp_tick = self.current_tick + self.config.loot_despawn_ticks
            for iid, qty in st.storage.items():
                if qty > 0:
                    self._spawn_ground_loot(
                        x=st.x,
                        y=st.y,
                        item_id=iid,
                        quantity=qty,
                        exclusive_entity_id=actor.id,
                        public_at_tick=pub_tick,
                        despawn_at_tick=desp_tick,
                        source_kind="raid_loot",
                    )
                    dropped_loot_count += 1
            if bp is not None:
                for mat_id, mat_qty in bp.materials:
                    salvage = max(1, int(mat_qty * 0.30)) if mat_qty >= 3 else 0
                    if salvage > 0:
                        self._spawn_ground_loot(
                            x=st.x,
                            y=st.y,
                            item_id=mat_id,
                            quantity=salvage,
                            exclusive_entity_id=actor.id,
                            public_at_tick=pub_tick,
                            despawn_at_tick=desp_tick,
                            source_kind="raid_salvage",
                        )
                        dropped_loot_count += 1

            if actor.is_inhabitant:
                self._inc_stat(actor.id, "structures_raided", 1)

            self._record_event(
                event_type="structure_destroyed",
                actor_id=actor.id,
                x=st.x,
                y=st.y,
                summary=f"{actor.name} breached and demolished {bp_name} at ({st.x}, {st.y})!",
                payload={
                    "structure_id": st.id,
                    "blueprint_id": st.blueprint_id,
                    "raider_id": actor.id,
                    "dropped_loot_count": dropped_loot_count,
                },
            )
        else:
            self._dirty_object_ids.add(st.id)

        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=(
                f"You demolished {bp_name} ({dropped_loot_count} loot piles spilled)!"
                if destroyed
                else f"You struck {bp_name} for {dmg} damage ({st.hp}/{st.max_hp} HP remaining)."
            ),
            details={
                "structure_id": st.id,
                "damage": dmg,
                "hp": st.hp,
                "max_hp": st.max_hp,
                "destroyed": destroyed,
                "dropped_loot_count": dropped_loot_count,
            },
        )

    async def admin_upsert_structure_blueprint(self, bp_id: str, info: dict[str, Any]) -> dict[str, Any]:
        """Create or update a Construction structure blueprint (Admin QC Blueprint Forge)."""
        slug = re.sub(r"[^a-z0-9_]+", "_", bp_id.strip().lower()).strip("_")
        if len(slug) < 2 or len(slug) > 48:
            raise ValueError("Blueprint ID must be 2–48 lowercase letters, digits, or underscores.")
        name = str(info.get("name", "")).strip()
        if not name:
            raise ValueError("Blueprint display name is required.")
        raw_mats = info.get("materials") or {}
        if not isinstance(raw_mats, dict):
            raise ValueError("Materials must be a mapping of item_id -> quantity.")
        for mat_id in raw_mats:
            mid = str(mat_id).strip().lower()
            if self.items.get(mid) is None:
                raise ValueError(f"Unknown material item '{mid}'. Create it in Item Forge first.")
        bp = self.blueprint_registry.upsert(slug, info)
        raw_saved = dict(self.blueprint_registry.raw_blueprints[slug])
        await self.db.upsert_custom_structure(slug, raw_saved, removed=False)
        self._record_event(
            event_type="admin_upsert_blueprint",
            actor_id=None,
            summary=f"[Admin] Saved Construction blueprint '{bp.name}' ({slug}, {bp.width}x{bp.height}, L{bp.req_level}).",
            payload={"blueprint_id": slug, "observer_only": True},
        )
        return {"saved": True, "id": slug, "blueprint": raw_saved}

    async def admin_delete_structure_blueprint(self, bp_id: str) -> dict[str, Any]:
        """Remove a Construction structure blueprint from the catalog."""
        slug = bp_id.strip().lower()
        existing = self.blueprint_registry.get(slug)
        if existing is None:
            raise KeyError(f"Blueprint '{slug}' not found.")
        self.blueprint_registry.remove(slug)
        if self.blueprint_registry.is_base(slug):
            await self.db.upsert_custom_structure(slug, {"name": existing.name}, removed=True)
        else:
            await self.db.delete_custom_structure(slug)
        self._record_event(
            event_type="admin_delete_blueprint",
            actor_id=None,
            summary=f"[Admin] Removed Construction blueprint '{existing.name}' ({slug}).",
            payload={"blueprint_id": slug, "observer_only": True},
        )
        return {"removed": True, "id": slug, "name": existing.name}

    # ------------------------------------------------------------------
    # Stage 5: Local Market Order Book, Persistent Notes & Recipe Forge
    # ------------------------------------------------------------------
    def _is_near_market_point(self, actor: SimEntity) -> bool:
        if self._is_near_shop(actor):
            return True
        if self._is_near_object_kind(actor, {"settlement_hall", "bank_chest"}, max_range=3) is not None:
            return True
        return False

    def _handle_market_list(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        if not self._is_near_market_point(actor):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_NEAR_MARKET",
                message="You must be near a shop, bank, or Settlement Hall to list items on the market.",
            )
        item_id = str(req.params.get("item_id", "")).strip().lower()
        try:
            qty = max(1, int(req.params.get("quantity", 1)))
            price = max(1, int(req.params.get("price_per_unit", 1)))
        except (TypeError, ValueError):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_PARAMS",
                message="market_list requires positive integer 'quantity' and 'price_per_unit'.",
            )
        if item_id == "coins":
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_ITEM",
                message="You cannot list coins on the market.",
            )
        idef = self.items.get(item_id)
        if idef is None or actor.inv.count_item(item_id) < qty:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INSUFFICIENT_ITEMS",
                message=f"You do not have {qty}x '{item_id}' to list.",
            )
        actor.inv.remove_item(item_id, qty)
        order = MarketOrderState(
            id=f"mkt_{uuid.uuid4().hex[:8]}",
            seller_id=actor.id,
            seller_name=actor.name,
            item_id=item_id,
            quantity=qty,
            price_per_unit=price,
            created_tick=self.current_tick,
            expires_at_tick=self.current_tick + MARKET_ORDER_EXPIRY_TICKS,
        )
        self.market_orders[order.id] = order
        self._record_event(
            event_type="market_listed",
            actor_id=actor.id,
            x=actor.x,
            y=actor.y,
            summary=f"{actor.name} listed {qty}x {idef.name} on the market at {price}c each.",
            payload={"order_id": order.id, "item_id": item_id, "quantity": qty, "price_per_unit": price},
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Listed {qty}x {idef.name} at {price} coins each.",
            details={"order_id": order.id, "item_id": item_id, "quantity": qty, "price_per_unit": price},
        )

    def _handle_market_buy(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        if not self._is_near_market_point(actor):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_NEAR_MARKET",
                message="You must be near a shop, bank, or Settlement Hall to buy from the market.",
            )
        order_id = str(req.params.get("order_id", req.params.get("target_id", ""))).strip()
        order = self.market_orders.get(order_id)
        if order is None or order.quantity <= 0:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="ORDER_NOT_FOUND",
                message="That market listing is no longer available.",
            )
        if order.seller_id == actor.id:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="SELF_PURCHASE",
                message="Use market_cancel to reclaim your own listing.",
            )
        try:
            qty = max(1, min(order.quantity, int(req.params.get("quantity", order.quantity))))
        except (TypeError, ValueError):
            qty = order.quantity
        total_cost = qty * order.price_per_unit
        if actor.inv.count_item("coins") < total_cost:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INSUFFICIENT_COINS",
                message=f"You need {total_cost} coins to buy {qty}x {order.item_id}.",
            )
        if not actor.inv.can_add_item(self.items, order.item_id, qty):
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVENTORY_FULL",
                message="Your inventory does not have space for that purchase.",
            )

        actor.inv.remove_item("coins", total_cost)
        actor.inv.add_item(self.items, order.item_id, qty)
        actor.sync_coins()

        # Credit seller's personal bank (always safe even if seller is away or inventory is full)
        seller = self.entities.get(order.seller_id)
        if seller is not None:
            seller.inv.bank["coins"] = seller.inv.bank.get("coins", 0) + total_cost
            if seller.is_inhabitant:
                self._inc_stat(seller.id, "market_sales", qty)

        order.quantity -= qty
        if order.quantity <= 0:
            self.market_orders.pop(order.id, None)

        self._market_volume_coins += total_cost
        self._market_trade_count += 1
        self._market_item_volume[order.item_id] = self._market_item_volume.get(order.item_id, 0) + qty

        idef = self.items.get(order.item_id)
        iname = idef.name if idef else order.item_id
        self._record_event(
            event_type="market_sale",
            actor_id=actor.id,
            x=actor.x,
            y=actor.y,
            summary=f"{actor.name} bought {qty}x {iname} from {order.seller_name} on the market for {total_cost} coins.",
            payload={
                "order_id": order.id,
                "seller_id": order.seller_id,
                "buyer_id": actor.id,
                "item_id": order.item_id,
                "quantity": qty,
                "total_cost": total_cost,
            },
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Bought {qty}x {iname} from {order.seller_name} for {total_cost} coins.",
            details={"order_id": order.id, "item_id": order.item_id, "quantity": qty, "total_cost": total_cost},
        )

    def _handle_market_cancel(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        order_id = str(req.params.get("order_id", req.params.get("target_id", ""))).strip()
        order = self.market_orders.get(order_id)
        if order is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="ORDER_NOT_FOUND",
                message="Market listing not found.",
            )
        if order.seller_id != actor.id:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="NOT_SELLER",
                message="You can only cancel your own market listings.",
            )
        self.market_orders.pop(order.id, None)
        if not actor.inv.add_item(self.items, order.item_id, order.quantity):
            actor.inv.bank[order.item_id] = actor.inv.bank.get(order.item_id, 0) + order.quantity
            dest = "your personal bank"
        else:
            dest = "your inventory"
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"Cancelled market listing; {order.quantity}x {order.item_id} returned to {dest}.",
            details={"order_id": order.id, "item_id": order.item_id, "quantity": order.quantity},
        )

    def _attach_note_object(self, wn: WorldNoteState) -> WorldObject:
        obj = WorldObject(
            id=wn.id,
            kind="note",
            name=f"Note: {wn.title}",
            x=wn.x,
            y=wn.y,
            width=1,
            height=1,
            blocks_movement=False,
            interact_range=2,
            tags=["note", f"author:{wn.author_id}"],
            description=f'A written note titled "{wn.title}" left by {wn.author_name}.',
            interact_message=f'"{wn.title}" — {wn.body} (signed {wn.author_name})',
        )
        if wn.id in self.world_map.objects:
            self.world_map.remove_object(wn.id)
        self.world_map.add_object(obj)
        return obj

    def _handle_write_note(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        title = str(req.params.get("title", "")).strip()[:64]
        body = str(req.params.get("body", req.params.get("text", ""))).strip()[:400]
        if not title or not body:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INVALID_PARAMS",
                message="write_note requires non-empty 'title' and 'body'.",
            )
        if actor.inv.count_item("parchment") >= 1:
            actor.inv.remove_item("parchment", 1)
        elif actor.inv.count_item("logs") >= 1:
            actor.inv.remove_item("logs", 1)
        else:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="INSUFFICIENT_ITEMS",
                message="You need 1x parchment (or 1x logs for a wooden slate) to leave a persistent note.",
            )

        wn = WorldNoteState(
            id=f"note_{uuid.uuid4().hex[:8]}",
            author_id=actor.id,
            author_name=actor.name,
            title=title,
            body=body,
            x=actor.x,
            y=actor.y,
            created_tick=self.current_tick,
            read_count=0,
        )
        self.world_notes[wn.id] = wn
        self._attach_note_object(wn)
        self._dirty_object_ids.add(wn.id)
        self._record_event(
            event_type="note_written",
            actor_id=actor.id,
            x=wn.x,
            y=wn.y,
            summary=f'{actor.name} left a written note "{title}" at ({wn.x}, {wn.y}).',
            payload={"note_id": wn.id, "title": title},
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f'Left written note "{title}" at ({wn.x}, {wn.y}).',
            details={"note_id": wn.id, "title": title, "x": wn.x, "y": wn.y},
        )

    def _handle_read_note(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        note_id = str(req.params.get("target_id", req.params.get("note_id", ""))).strip()
        wn = self.world_notes.get(note_id)
        if wn is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="No written note found with that ID.",
            )
        if self.world_map.chebyshev_distance(actor.x, actor.y, wn.x, wn.y) > 2:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message="Move closer to read that note.",
            )
        wn.read_count += 1
        self._record_event(
            event_type="note_read",
            actor_id=actor.id,
            x=wn.x,
            y=wn.y,
            summary=f'{actor.name} read "{wn.title}" (by {wn.author_name}).',
            payload={"note_id": wn.id, "title": wn.title, "author_name": wn.author_name, "body": wn.body},
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f'"{wn.title}" (by {wn.author_name}): {wn.body}',
            details={"note_id": wn.id, "title": wn.title, "author_name": wn.author_name, "body": wn.body, "read_count": wn.read_count},
        )

    def build_economy_metrics(self) -> dict[str, Any]:
        """Compute live Observer Economic Analytics (coin supply, wealth concentration, market volume)."""
        carried_total = 0
        bank_total = 0
        wealth_rows: list[dict[str, Any]] = []
        for ent in self.entities.values():
            if not ent.is_inhabitant:
                continue
            c = ent.inv.count_item("coins")
            b = ent.inv.bank.get("coins", 0)
            carried_total += c
            bank_total += b
            wealth_rows.append({"id": ent.id, "name": ent.name, "coins": c + b, "carried": c, "bank": b})
        wealth_rows.sort(key=lambda r: int(r["coins"]), reverse=True)
        top_items = sorted(self._market_item_volume.items(), key=lambda kv: kv[1], reverse=True)[:5]
        return {
            "total_coins": carried_total + bank_total,
            "carried_coins": carried_total,
            "bank_coins": bank_total,
            "active_orders": len(self.market_orders),
            "market_trade_count": self._market_trade_count,
            "market_volume_coins": self._market_volume_coins,
            "top_richest": wealth_rows[:5],
            "top_traded_items": [{"item_id": k, "quantity": v} for k, v in top_items],
        }

    async def admin_upsert_recipe(self, rid: str, info: dict[str, Any]) -> dict[str, Any]:
        """Create or update a Cooking, Crafting, or Smithing recipe (Admin QC Recipe Forge)."""
        slug = re.sub(r"[^a-z0-9_]+", "_", rid.strip().lower()).strip("_")
        if len(slug) < 2 or len(slug) > 48:
            raise ValueError("Recipe ID must be 2–48 lowercase letters, digits, or underscores.")
        name = str(info.get("name", "")).strip()
        if not name:
            raise ValueError("Recipe display name is required.")
        out_item = str(info.get("output_item", "")).strip().lower()
        if not out_item or self.items.get(out_item) is None:
            raise ValueError(f"Unknown output_item '{out_item}'. Create it in Item Forge first.")
        raw_inputs = info.get("inputs") or {}
        if not isinstance(raw_inputs, dict) or not raw_inputs:
            raise ValueError("Recipe requires at least one input item.")
        for mid in raw_inputs:
            if self.items.get(str(mid).strip().lower()) is None:
                raise ValueError(f"Unknown input item '{mid}'. Create it in Item Forge first.")
        rdef = self.recipes.upsert(slug, info)
        raw_saved = dict(self.recipes.raw_recipes[slug])
        await self.db.upsert_custom_recipe(slug, raw_saved, removed=False)
        self._record_event(
            event_type="admin_upsert_recipe",
            actor_id=None,
            summary=f"[Admin] Saved {rdef.skill} recipe '{rdef.name}' ({slug}, L{rdef.req_level} → {rdef.output_qty}x {rdef.output_item}).",
            payload={"recipe_id": slug, "observer_only": True},
        )
        return {"saved": True, "id": slug, "recipe": raw_saved}

    async def admin_delete_recipe(self, rid: str) -> dict[str, Any]:
        """Remove a Cooking/Crafting/Smithing recipe from the catalog."""
        slug = rid.strip().lower()
        existing = self.recipes.get(slug)
        if existing is None:
            raise KeyError(f"Recipe '{slug}' not found.")
        self.recipes.remove(slug)
        if self.recipes.is_base(slug):
            await self.db.upsert_custom_recipe(slug, {"name": existing.name}, removed=True)
        else:
            await self.db.delete_custom_recipe(slug)
        self._record_event(
            event_type="admin_delete_recipe",
            actor_id=None,
            summary=f"[Admin] Removed {existing.skill} recipe '{existing.name}' ({slug}).",
            payload={"recipe_id": slug, "observer_only": True},
        )
        return {"removed": True, "id": slug, "name": existing.name}

    def _handle_claim_structure(self, actor: SimEntity, req: ActionRequest) -> ActionResult:
        target_id = str(req.params.get("target_id", req.params.get("structure_id", ""))).strip()
        st = self.structures.get(target_id)
        if st is None:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="TARGET_NOT_FOUND",
                message="No structure found with that ID.",
            )
        if st.owner_id:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="ALREADY_CLAIMED",
                message="That structure is already owned by someone.",
            )
        if st.distance_to(actor.x, actor.y) > 2:
            return ActionResult(
                request_id=req.request_id,
                actor_id=actor.id,
                tick_resolved=self.current_tick,
                status="rejected",
                reason_code="OUT_OF_RANGE",
                message="Move within 2 tiles of the structure to claim it.",
            )
        st.owner_id = actor.id
        self._attach_structure_object(st)
        self._dirty_object_ids.add(st.id)
        bp = self.blueprint_registry.get(st.blueprint_id)
        bp_name = bp.name if bp else st.blueprint_id.replace("_", " ").title()
        self._record_event(
            event_type="structure_claimed",
            actor_id=actor.id,
            x=st.x,
            y=st.y,
            summary=f"{actor.name} claimed an abandoned {bp_name} at ({st.x}, {st.y})!",
            payload={"structure_id": st.id, "blueprint_id": st.blueprint_id},
        )
        return ActionResult(
            request_id=req.request_id,
            actor_id=actor.id,
            tick_resolved=self.current_tick,
            status="completed",
            message=f"You claimed the {bp_name} at ({st.x}, {st.y})!",
            details={"structure_id": st.id, "blueprint_id": st.blueprint_id, "owner_id": actor.id},
        )

    async def admin_place_structure(
        self, blueprint_id: str, x: int, y: int, state: str = "complete"
    ) -> dict[str, Any]:
        """Observer Admin QC: Place an unclaimed structure from any blueprint on the map."""
        bp = self.blueprint_registry.get(blueprint_id)
        if bp is None:
            raise ValueError(f"Unknown blueprint '{blueprint_id}'.")
        st_state = "site" if state == "site" else "complete"
        footprint = [(x + dx, y + dy) for dy in range(bp.height) for dx in range(bp.width)]
        for fx, fy in footprint:
            if not self.world_map.in_bounds(fx, fy):
                raise ValueError(f"Footprint tile ({fx}, {fy}) is out of bounds.")
            if self.world_map.get_object_at(fx, fy) is not None:
                raise ValueError(f"Tile ({fx}, {fy}) already has an object on it.")

        st_id = f"struct_{bp.id}_{uuid.uuid4().hex[:8]}"
        st = StructureState(
            id=st_id,
            blueprint_id=bp.id,
            owner_id="",  # Unclaimed — any inhabitant may claim it!
            co_owners=[],
            x=x,
            y=y,
            width=bp.width,
            height=bp.height,
            state=st_state,
            hp=bp.max_hp if st_state == "complete" else max(10, bp.max_hp // 4),
            max_hp=bp.max_hp,
            work_done=bp.work_ticks if st_state == "complete" else 0,
            work_required=bp.work_ticks,
            materials_delivered=bp.materials_dict() if st_state == "complete" else {},
            contributors={},
            created_tick=self.current_tick,
            last_worked_tick=self.current_tick,
            decay_at_tick=0,  # Observer-placed structures do not auto-decay
            storage={},
        )
        self.structures[st.id] = st
        if st_state == "complete" and bp.requires_water:
            for fx, fy in footprint:
                self.world_map.set_tile(fx, fy, "b")
        self._attach_structure_object(st)
        self._dirty_object_ids.add(st.id)
        await self.save_checkpoint()
        self._record_event(
            event_type="admin_place_structure",
            actor_id=None,
            x=x,
            y=y,
            summary=f"[Admin] Placed unclaimed {bp.name} ({st_state}) at ({x}, {y}).",
            payload={"structure_id": st.id, "blueprint_id": bp.id, "observer_only": True},
        )
        return {"placed": True, "structure_id": st.id, "blueprint_id": bp.id, "x": x, "y": y, "state": st_state}

    async def admin_assign_sprite(
        self,
        target_kind: str,
        target_id: str,
        data_url: str,
        archetype: str = "",
        primary_color: str = "#ef4444",
        secondary_color: str = "#f59e0b",
    ) -> dict[str, Any]:
        tk = target_kind.strip().lower()
        tid = target_id.strip().lower()
        if tk not in ("asset", "npc", "item", "agent_skin"):
            raise ValueError("target_kind must be 'asset', 'npc', 'item', or 'agent_skin'.")
        if not tid or not data_url.startswith("data:image/png;base64,"):
            raise ValueError("Valid target_id and PNG data_url are required.")
        await self.db.upsert_sprite_assignment(tk, tid, data_url, archetype, primary_color, secondary_color)
        if tk == "asset":
            self.sprite_catalog["assets"][tid] = data_url
        elif tk == "npc":
            self.sprite_catalog["npcs"][tid] = data_url
        elif tk == "item":
            self.sprite_catalog.setdefault("items", {})[tid] = data_url
        else:
            skins = [s for s in self.sprite_catalog["agent_skins"] if s["id"] != tid]
            skins.append(
                {
                    "id": tid,
                    "data_url": data_url,
                    "archetype": archetype,
                    "primary_color": primary_color,
                    "secondary_color": secondary_color,
                }
            )
            self.sprite_catalog["agent_skins"] = skins
        return {"assigned": True, "target_kind": tk, "target_id": tid, "sprite_catalog": self.sprite_catalog}

    async def admin_delete_sprite(self, target_kind: str, target_id: str) -> dict[str, Any]:
        tk = target_kind.strip().lower()
        tid = target_id.strip().lower()
        await self.db.delete_sprite_assignment(tk, tid)
        if tk == "asset":
            self.sprite_catalog["assets"].pop(tid, None)
        elif tk == "npc":
            self.sprite_catalog["npcs"].pop(tid, None)
        elif tk == "item":
            self.sprite_catalog.setdefault("items", {}).pop(tid, None)
        elif tk == "agent_skin":
            self.sprite_catalog["agent_skins"] = [
                s for s in self.sprite_catalog["agent_skins"] if s["id"] != tid
            ]
        return {"deleted": True, "target_kind": tk, "target_id": tid, "sprite_catalog": self.sprite_catalog}

    async def admin_upsert_shop_stock(
        self,
        shop_id: str,
        shop_name: str,
        item_id: str,
        buy_price: int,
        sell_price: int,
        quantity: int,
        max_quantity: int,
    ) -> dict[str, Any]:
        sid = shop_id.strip().lower()
        iid = item_id.strip().lower()
        if not sid or self.items.get(iid) is None:
            raise ValueError(f"Invalid shop_id '{sid}' or unknown item_id '{iid}'.")
        sname = shop_name.strip() or sid.replace("_", " ").title()
        bp = max(1, int(buy_price))
        sp = max(0, int(sell_price))
        qty = max(0, int(quantity))
        mqty = max(qty, int(max_quantity))
        await self.db.upsert_shop_stock(sid, sname, iid, bp, sp, qty, mqty)
        shop = self.shops.setdefault(sid, {"shop_id": sid, "name": sname, "stock": {}})
        shop["name"] = sname
        shop["stock"][iid] = {
            "item_id": iid,
            "buy_price": bp,
            "sell_price": sp,
            "quantity": qty,
            "max_quantity": mqty,
        }
        return {"saved": True, "shop": shop}

    async def admin_delete_shop_stock(self, shop_id: str, item_id: str) -> dict[str, Any]:
        sid = shop_id.strip().lower()
        iid = item_id.strip().lower()
        await self.db.delete_shop_stock(sid, iid)
        if sid in self.shops:
            self.shops[sid]["stock"].pop(iid, None)
        return {"deleted": True, "shop_id": sid, "item_id": iid}

    async def admin_set_notice_motd(
        self,
        message: str,
        author: str = "Town Crier",
        urgent: bool = False,
    ) -> dict[str, Any]:
        clean_msg = message.strip()[:280]
        clean_author = author.strip()[:48] or "Town Crier"
        prev_id = int(self.notice_motd.get("notice_id", 0) or 0)
        next_id = (prev_id + 1) if clean_msg else prev_id
        is_urgent = bool(urgent) and bool(clean_msg)
        self.notice_motd = {
            "message": clean_msg,
            "author": clean_author,
            "updated_tick": self.current_tick,
            "urgent": is_urgent,
            "notice_id": next_id,
        }
        await self.db.upsert_notice_motd(
            clean_msg,
            clean_author,
            self.current_tick,
            urgent=is_urgent,
            notice_id=next_id,
        )
        self._record_event(
            event_type="admin_notice_motd_updated",
            summary=(
                f"[Admin] Updated Village Notice Board bulletin ({clean_author}"
                + (", URGENT" if is_urgent else "")
                + f"): {clean_msg or '(cleared)'}"
            ),
            payload={"notice_motd": self.notice_motd, "observer_only": True},
        )
        return {"updated": True, "notice_motd": self.notice_motd}

    # ------------------------------------------------------------------
    # Named Map Areas (Towns / Regions / Landmarks)
    # ------------------------------------------------------------------
    def named_areas_list(self) -> list[dict[str, Any]]:
        return sorted(self.named_areas.values(), key=lambda a: str(a.get("name", "")).lower())

    def area_at(self, x: int, y: int) -> dict[str, Any] | None:
        best: dict[str, Any] | None = None
        best_dist = 10**9
        for area in self.named_areas.values():
            dx = abs(int(area["x"]) - x)
            dy = abs(int(area["y"]) - y)
            dist = max(dx, dy)
            if dist <= int(area.get("radius", 14)) and dist < best_dist:
                best = area
                best_dist = dist
        return best

    async def admin_upsert_area(
        self,
        area_id: str,
        name: str,
        x: int,
        y: int,
        radius: int = 14,
        description: str = "",
    ) -> dict[str, Any]:
        slug = re.sub(r"[^a-z0-9_]+", "_", area_id.strip().lower()).strip("_")
        if len(slug) < 2 or len(slug) > 48:
            raise ValueError("Area ID must be 2–48 lowercase letters, digits, or underscores.")
        clean_name = name.strip()[:64]
        if not clean_name:
            raise ValueError("Area name is required.")
        if not self.world_map.in_bounds(x, y):
            raise ValueError(f"Tile ({x}, {y}) is out of map bounds.")
        clamped_radius = max(3, min(80, int(radius)))
        clean_desc = (description or "").strip()[:240]
        area = {
            "id": slug,
            "name": clean_name,
            "x": int(x),
            "y": int(y),
            "radius": clamped_radius,
            "description": clean_desc,
        }
        self.named_areas[slug] = area
        await self.db.upsert_named_area(slug, clean_name, int(x), int(y), clamped_radius, clean_desc)
        self._record_event(
            event_type="admin_upsert_area",
            x=int(x),
            y=int(y),
            summary=f"[Admin] Saved named area '{clean_name}' ({slug}) at ({x}, {y}) r={clamped_radius}.",
            payload={"area": area, "observer_only": True},
        )
        return {"saved": True, "area": area, "named_areas": self.named_areas_list()}

    async def admin_delete_area(self, area_id: str) -> dict[str, Any]:
        slug = area_id.strip().lower()
        if slug not in self.named_areas:
            raise KeyError(f"Named area '{slug}' not found.")
        removed = self.named_areas.pop(slug)
        await self.db.delete_named_area(slug)
        self._record_event(
            event_type="admin_delete_area",
            summary=f"[Admin] Removed named area '{removed['name']}' ({slug}).",
            payload={"area_id": slug, "observer_only": True},
        )
        return {"removed": True, "id": slug, "named_areas": self.named_areas_list()}

    # ------------------------------------------------------------------
    # Relocate Existing World Objects & NPCs
    # ------------------------------------------------------------------
    async def admin_relocate_object(self, object_id: str, x: int, y: int) -> dict[str, Any]:
        """Move an already-placed world object (tree, ore, station, chest, etc.) to a new tile."""
        obj = self.world_map.get_object(object_id)
        if obj is None:
            raise KeyError(f"World object '{object_id}' not found.")
        if not self.world_map.in_bounds(x, y):
            raise ValueError(f"Tile ({x}, {y}) is out of map bounds.")
        old_x, old_y = obj.x, obj.y
        self.world_map.remove_object(object_id)
        moved = WorldObject(
            id=obj.id,
            kind=obj.kind,
            name=obj.name,
            x=int(x),
            y=int(y),
            blocks_movement=obj.blocks_movement,
            interact_range=obj.interact_range,
            tags=list(obj.tags),
            description=obj.description,
            interact_message=obj.interact_message,
        )
        self.world_map.add_object(moved)
        self._dirty_object_ids.add(moved.id)
        for ent in self.entities.values():
            if ent.gathering_target_id == object_id or ent.pending_interact_target == object_id:
                self._clear_active_tasks(ent)
                ent.activity = "idle"
        await self.db.upsert_custom_world_object(
            obj_id=moved.id,
            kind=moved.kind,
            name=moved.name,
            x=moved.x,
            y=moved.y,
            blocks_movement=moved.blocks_movement,
            interact_range=moved.interact_range,
            tags=list(moved.tags),
            description=moved.description,
            interact_message=moved.interact_message,
            removed=False,
        )
        self._record_event(
            event_type="admin_relocate_object",
            x=int(x),
            y=int(y),
            summary=f"[Admin] Relocated '{moved.name}' ({moved.id}) from ({old_x}, {old_y}) to ({x}, {y}).",
            payload={"object_id": moved.id, "from": [old_x, old_y], "to": [int(x), int(y)], "observer_only": True},
        )
        return {"relocated": True, "object": self._object_view(moved.id).model_dump()}

    async def admin_relocate_entity(self, entity_id: str, x: int, y: int) -> dict[str, Any]:
        """Move an already-placed NPC/shopkeeper (or entity) to a new tile and update its home anchor."""
        ent = self.entities.get(entity_id)
        if ent is None or not ent.is_alive:
            raise KeyError(f"Entity '{entity_id}' not found.")
        if not self.world_map.in_bounds(x, y):
            raise ValueError(f"Tile ({x}, {y}) is out of map bounds.")
        if not self.world_map.is_walkable(x, y):
            raise ValueError(f"Tile ({x}, {y}) is not walkable.")
        old_x, old_y = ent.x, ent.y
        self._clear_active_tasks(ent)
        ent.path.clear()
        ent.x = int(x)
        ent.y = int(y)
        ent.prev_x = int(x)
        ent.prev_y = int(y)
        ent.activity = "idle"
        if ent.kind == "npc" and ent.npc_def is not None:
            ent.npc_def = replace(ent.npc_def, x=int(x), y=int(y))
            ent.npc_def_customized = True
        await self.save_checkpoint()
        self._record_event(
            event_type="admin_relocate_entity",
            actor_id=ent.id,
            x=int(x),
            y=int(y),
            summary=f"[Admin] Relocated '{ent.name}' ({ent.id}) from ({old_x}, {old_y}) to ({x}, {y}).",
            payload={"entity_id": ent.id, "from": [old_x, old_y], "to": [int(x), int(y)], "observer_only": True},
        )
        return {
            "relocated": True,
            "entity_id": ent.id,
            "name": ent.name,
            "x": int(x),
            "y": int(y),
        }

    # ------------------------------------------------------------------
    # Smart World Wish List / Ecosystem Bottleneck Detector
    # ------------------------------------------------------------------
    def _record_wishlist_from_action_result(
        self, actor: SimEntity, req: ActionRequest, res: ActionResult
    ) -> None:
        if not actor.is_inhabitant or res.status != "rejected":
            return
        code = (res.reason_code or "").upper()
        category = ""
        target_key = ""
        title = ""
        detail = ""

        if code == "RESOURCE_DEPLETED":
            oid = str(req.params.get("target_id", ""))
            obj = self.world_map.get_object(oid)
            kind = obj.kind if obj else "resource"
            label = obj.name if obj else kind.replace("_", " ").title()
            category = "resource_shortage"
            target_key = kind
            title = f"More {label} nodes needed"
            detail = f"Residents keep finding {label} depleted (stumps/empty rocks). Consider placing more {kind} nodes."
        elif code == "OUT_OF_STOCK":
            sid = str(req.params.get("shop_id", "barnaby_general")).strip().lower() or "barnaby_general"
            iid = str(req.params.get("item_id", "")).strip().lower()
            if not iid:
                return
            shop_name = (self.shops.get(sid) or {}).get("name") or sid
            idef = self.items.get(iid)
            item_name = idef.name if idef else iid.replace("_", " ").title()
            category = "shop_stockout"
            target_key = f"{sid}:{iid}"
            title = f"Restock {item_name} in {shop_name}"
            detail = f"Residents tried to buy {item_name} from {shop_name} but it was out of stock."
        elif code in ("MISSING_STATION", "NO_STATION_NEARBY", "NOT_NEAR_STATION"):
            recipe_id = str(req.params.get("recipe", req.params.get("recipe_id", ""))).strip().lower()
            rdef = self.recipes.get(recipe_id) if recipe_id else None
            st_label = (
                "/".join(rdef.station_kinds)
                if (rdef and rdef.station_kinds)
                else req.action
            )
            category = "missing_station"
            target_key = st_label
            title = f"Add or make accessible: {st_label}"
            detail = f"Residents tried '{req.action}' but couldn't reach a required {st_label} station."
        elif code in ("MISSING_TOOL", "NO_TOOL", "TOOL_REQUIRED"):
            msg_lower = (res.message or "").lower()
            tool_key = "tool"
            for cand in ("pickaxe", "axe", "fishing_net", "hammer", "saw", "tinderbox"):
                if cand.replace("_", " ") in msg_lower or cand in msg_lower:
                    tool_key = cand
                    break
            category = "missing_tool"
            target_key = tool_key
            title = f"Ensure {tool_key.replace('_', ' ')} is available"
            detail = f"Residents lacked a {tool_key.replace('_', ' ')} needed for gathering or crafting."
        else:
            return

        entry_id = f"{category}:{target_key}"
        existing = self.world_wishlist.get(entry_id)
        if existing is None:
            self.world_wishlist[entry_id] = {
                "id": entry_id,
                "category": category,
                "target_key": target_key,
                "title": title,
                "detail": detail,
                "count": 1,
                "agents": [actor.name],
                "first_tick": self.current_tick,
                "last_tick": self.current_tick,
                "status": "open",
            }
        else:
            existing["count"] = int(existing.get("count", 0)) + 1
            existing["last_tick"] = self.current_tick
            existing["status"] = "open"
            agents = list(existing.get("agents") or [])
            if actor.name not in agents and len(agents) < 12:
                agents.append(actor.name)
            existing["agents"] = agents
        self._dirty_wishlist_ids.add(entry_id)

    def wishlist_view(self, *, include_single_hits: bool = False) -> list[dict[str, Any]]:
        """Return deduplicated, high-signal world imbalance & inhabitant wish list items."""
        entries: list[dict[str, Any]] = []
        for w in self.world_wishlist.values():
            if w.get("status") != "open":
                continue
            # Always show shop stockouts immediately; show other bottlenecks once hit 2+ times
            # (or when include_single_hits=True for admin inspection/testing)
            if include_single_hits or w.get("category") == "shop_stockout" or int(w.get("count", 0)) >= 2:
                entries.append(dict(w))
        entries.sort(key=lambda e: (-int(e.get("count", 0)), -int(e.get("last_tick", 0))))
        return entries[:30]

    async def flush_dirty_wishlist(self) -> None:
        if not self._dirty_wishlist_ids:
            return
        ids = list(self._dirty_wishlist_ids)
        self._dirty_wishlist_ids.clear()
        for eid in ids:
            entry = self.world_wishlist.get(eid)
            if entry is not None:
                await self.db.upsert_wishlist_entry(entry)

    async def admin_resolve_wishlist_item(self, entry_id: str) -> dict[str, Any]:
        entry = self.world_wishlist.get(entry_id)
        if entry is None:
            raise KeyError(f"Wish list entry '{entry_id}' not found.")
        entry["status"] = "resolved"
        self._dirty_wishlist_ids.discard(entry_id)
        await self.db.upsert_wishlist_entry(entry)
        return {"resolved": True, "id": entry_id, "world_wishlist": self.wishlist_view()}

    async def admin_clear_wishlist(self) -> dict[str, Any]:
        self.world_wishlist.clear()
        self._dirty_wishlist_ids.clear()
        await self.db.clear_wishlist()
        return {"cleared": True, "world_wishlist": []}

    # ------------------------------------------------------------------
    # Authoritative 0.6s Tick Loop
    # ------------------------------------------------------------------
    async def step_tick(self) -> list[WorldEventView]:
        if self.meta.paused:
            return []

        # Preserve events emitted by submit_action() between ticks (e.g. say, whisper, give_item, trade)
        self._pending_action_results = []
        self._dirty_object_ids.clear()
        self._removed_object_ids.clear()

        # 1. Advance independent world clock
        self.meta.current_tick += 1
        sim_minutes_delta = (self.config.tick_duration_ms / 60000.0) * self.meta.time_scale
        self.meta.world_time_minutes += sim_minutes_delta

        # 2. Respawn depleted resources, grow planted trees, expire old ground loot & stale trade offers
        self._tick_resources_and_loot()
        self._expire_pending_trades()

        # 3. Traditional scripted NPC schedules, aggro, & respawns
        self._tick_traditional_npcs()

        # 4. Movement & arrival triggers
        self._tick_movement()

        # 5. Tick-paced gathering
        self._tick_gathering()

        # 6. Tick-paced deterministic combat & passive HP regen
        self._tick_combat()

        # 7. Visibility processing tiers (§6.2)
        self._update_processing_tiers()

        # 8. Periodic checkpointing (§5.3)
        self._ticks_since_checkpoint += 1
        if self._ticks_since_checkpoint >= self.config.checkpoint_interval_ticks:
            await self.save_checkpoint()
            self._ticks_since_checkpoint = 0

        # 9. Emit results & tick deltas
        for res in self._pending_action_results:
            for listener in self._action_result_listeners:
                await listener(res)

        tick_events = list(self._tick_events)
        self._tick_events = []
        for listener in self._tick_listeners:
            await listener(self.current_tick, tick_events)

        return tick_events

    def _tick_resources_and_loot(self) -> None:
        for res_state in self.resource_states.values():
            if res_state.depleted and self.current_tick >= res_state.respawn_at_tick:
                res_state.depleted = False
                res_state.respawn_at_tick = 0
                self._dirty_object_ids.add(res_state.object_id)
                obj = self.world_map.get_object(res_state.object_id)
                if obj:
                    self._record_event(
                        event_type="resource_respawned",
                        x=obj.x,
                        y=obj.y,
                        summary=f"{obj.name} has replenished.",
                        payload={"object_id": obj.id},
                    )

        # Stage 4B: Advance planted tree growth stages
        for pt in self.planted_trees.values():
            if pt.stage == "mature":
                continue
            new_stage = pt.compute_stage(self.current_tick)
            if new_stage != pt.stage:
                pt.stage = new_stage
                obj = self.world_map.get_object(pt.id)
                if obj is not None:
                    adef = self.asset_types.get(pt.tree_kind)
                    base_name = adef.name if adef else pt.tree_kind.replace("_", " ").title()
                    obj.name = pt.display_name(base_name)
                    obj.tags = ["planted", "farming", f"owner:{pt.owner_id}", f"stage:{pt.stage}"]
                    obj.description = f"A {pt.stage} {base_name.lower()} planted by an inhabitant."
                self._dirty_object_ids.add(pt.id)
                if new_stage == "mature":
                    if pt.tree_kind in self.resource_types and pt.id not in self.resource_states:
                        self.resource_states[pt.id] = ResourceNodeState(object_id=pt.id)
                    self._record_event(
                        event_type="tree_matured",
                        actor_id=pt.owner_id,
                        x=pt.x,
                        y=pt.y,
                        summary=f"A planted tree at ({pt.x}, {pt.y}) has grown to maturity!",
                        payload={"object_id": pt.id, "owner_id": pt.owner_id, "tree_kind": pt.tree_kind},
                    )

        # Stage 4C: Decay untouched construction sites past decay_at_tick (50% material refund)
        decayed_site_ids = [
            sid
            for sid, st in self.structures.items()
            if st.state == "site" and st.decay_at_tick > 0 and self.current_tick >= st.decay_at_tick
        ]
        for sid in decayed_site_ids:
            st = self.structures.pop(sid)
            self.world_map.remove_object(sid)
            self._removed_object_ids.add(sid)
            for mat_id, qty in st.materials_delivered.items():
                refund = qty // 2
                if refund > 0:
                    self._spawn_ground_loot(
                        x=st.x,
                        y=st.y,
                        item_id=mat_id,
                        quantity=refund,
                        exclusive_entity_id=st.owner_id,
                        public_at_tick=self.current_tick + self.config.loot_private_ticks,
                        despawn_at_tick=self.current_tick + self.config.loot_despawn_ticks,
                        source_kind="site_decay",
                    )
            self._record_event(
                event_type="site_decayed",
                actor_id=st.owner_id,
                x=st.x,
                y=st.y,
                summary=f"An abandoned {st.blueprint_id.replace('_', ' ')} construction site at ({st.x}, {st.y}) collapsed.",
                payload={"structure_id": sid, "blueprint_id": st.blueprint_id},
            )

        # Stage 4D: Watchtower perimeter alerts for hostile/armed strangers within watch_radius
        if self.current_tick % 5 == 0:
            for st in self.structures.values():
                if st.state != "complete":
                    continue
                bp = self.blueprint_registry.get(st.blueprint_id)
                if bp is None or bp.watch_radius <= 0:
                    continue
                if self.current_tick < self._watchtower_cooldowns.get(st.id, 0):
                    continue
                sm = self._settlement_for_tile(st.x, st.y)
                friendly_ids = {st.owner_id, *st.co_owners}
                if sm is not None:
                    friendly_ids.update(sm.member_ids)
                for ent in self.entities.values():
                    if not ent.is_alive or not ent.is_inhabitant or ent.id in friendly_ids:
                        continue
                    if st.distance_to(ent.x, ent.y) <= bp.watch_radius:
                        is_hostile = (
                            ent.is_outlaw_at(self.current_tick)
                            or ent.combat_target_id is not None
                            or ent.inv.equipment.get("weapon") is not None
                        )
                        if is_hostile:
                            self._watchtower_cooldowns[st.id] = self.current_tick + 20
                            self._record_event(
                                event_type="watchtower_alert",
                                actor_id=ent.id,
                                x=ent.x,
                                y=ent.y,
                                summary=f"Watchtower at ({st.x}, {st.y}) spotted stranger {ent.name} at ({ent.x}, {ent.y})!",
                                payload={
                                    "watchtower_id": st.id,
                                    "intruder_id": ent.id,
                                    "intruder_name": ent.name,
                                    "private_participants": sorted(friendly_ids),
                                },
                            )
                            break

        # Stage 5: Expire stale market orders and refund unsold items to seller's bank
        expired_order_ids = [
            oid for oid, mo in self.market_orders.items() if mo.expires_at_tick > 0 and self.current_tick >= mo.expires_at_tick
        ]
        for oid in expired_order_ids:
            mo = self.market_orders.pop(oid)
            seller = self.entities.get(mo.seller_id)
            if seller is not None and mo.quantity > 0:
                seller.inv.bank[mo.item_id] = seller.inv.bank.get(mo.item_id, 0) + mo.quantity

        expired_ids = [
            lid for lid, loot in self.ground_loot.items() if self.current_tick >= loot.despawn_at_tick
        ]
        for lid in expired_ids:
            loot = self.ground_loot.pop(lid)
            if loot.qc_tag and loot.qc_tag in self.qc_tracked_items:
                rec = self.qc_tracked_items[loot.qc_tag]
                if rec.get("status") == "on_ground":
                    rec["status"] = "despawned"

    def _tick_traditional_npcs(self) -> None:
        for npc in self.entities.values():
            if npc.kind != "npc" or npc.npc_def is None:
                continue
            ndef = npc.npc_def

            # Respawn dead NPCs (respawn_ticks <= 0 means one-shot experimental NPC that does not respawn)
            if not npc.is_alive:
                if ndef.respawn_ticks > 0 and self.current_tick >= npc.dead_respawn_at_tick:
                    npc.dead_respawn_at_tick = 0
                    npc.hp = ndef.max_hp
                    npc.max_hp = ndef.max_hp
                    npc.x, npc.y = ndef.x, ndef.y
                    npc.prev_x, npc.prev_y = ndef.x, ndef.y
                    npc.path.clear()
                    npc.combat_target_id = None
                    npc.activity = "patrolling" if ndef.behavior == "patrol" else "idle"
                continue

            # Leash check if pulled too far from home
            home_dist = self.world_map.chebyshev_distance(npc.x, npc.y, ndef.x, ndef.y)
            if home_dist > NPC_LEASH_RADIUS:
                npc.combat_target_id = None
                path_home = find_path(self.world_map, (npc.x, npc.y), (ndef.x, ndef.y))
                if path_home:
                    npc.path = path_home
                    npc.activity = "returning"
                continue

            # Stage 2.5: Guard Outlaw Enforcement (loosens with distance from town)
            if ndef.template == "guard":
                if npc.combat_target_id is not None:
                    cur_t = self.entities.get(npc.combat_target_id)
                    if (
                        cur_t is None
                        or not cur_t.is_present_in_world
                        or (
                            cur_t.is_inhabitant
                            and not cur_t.is_outlaw_at(self.current_tick)
                            and cur_t.combat_target_id != npc.id
                        )
                        or self._is_sheltered_in_bank(cur_t)
                    ):
                        npc.combat_target_id = None
                        npc.path.clear()
                        npc.activity = "patrolling" if ndef.behavior == "patrol" else "idle"

                if npc.combat_target_id is None:
                    for other in self.entities.values():
                        if not (other.is_inhabitant and other.is_present_in_world and other.is_outlaw_at(self.current_tick)):
                            continue
                        if self._is_sheltered_in_bank(other):
                            continue
                        oz = self.world_map.security_level_at(other.x, other.y)
                        dist_o = self.world_map.chebyshev_distance(npc.x, npc.y, other.x, other.y)
                        if (oz in ("guarded", "bank_safe") and dist_o <= self.config.guard_alert_radius) or (
                            oz == "borderlands" and dist_o <= self.config.borderlands_witness_radius
                        ):
                            npc.path.clear()
                            npc.combat_target_id = other.id
                            npc.activity = f"pursuing:{other.name}"
                            break

            # Aggressive NPC scan (e.g., Goblins) — never attacks someone sheltered in Bank Sanctuary
            if ndef.aggressive and npc.combat_target_id is None:
                for other in self.entities.values():
                    if other.is_inhabitant and other.is_present_in_world and not self._is_sheltered_in_bank(other):
                        if self.world_map.chebyshev_distance(npc.x, npc.y, other.x, other.y) <= ndef.aggro_radius:
                            npc.combat_target_id = other.id
                            npc.activity = f"fighting:{other.name}"
                            break

            if npc.combat_target_id is not None:
                continue

            # Patrol or wander schedules when not fighting
            if ndef.behavior == "patrol" and ndef.patrol_points and not npc.path:
                if self.current_tick >= npc.npc_next_move_tick:
                    target_pt = ndef.patrol_points[npc.patrol_index % len(ndef.patrol_points)]
                    npc.patrol_index = (npc.patrol_index + 1) % len(ndef.patrol_points)
                    p = find_path(self.world_map, (npc.x, npc.y), target_pt)
                    if p:
                        npc.path = p
                        npc.activity = "patrolling"
                    npc.npc_next_move_tick = self.current_tick + 6
            elif ndef.behavior == "wander" and not npc.path:
                if self.current_tick >= npc.npc_next_move_tick:
                    candidates = self.world_map.walkable_tiles_in_range(ndef.x, ndef.y, ndef.wander_radius)
                    if candidates:
                        dest = self.rng.choice(candidates)
                        p = find_path(self.world_map, (npc.x, npc.y), dest)
                        if p:
                            npc.path = p[:3]
                            npc.activity = "wandering"
                    npc.npc_next_move_tick = self.current_tick + self.rng.randint(5, 12)

    def _tick_movement(self) -> None:
        for ent in self.entities.values():
            if not ent.is_alive:
                continue
            ent.prev_x = ent.x
            ent.prev_y = ent.y

            # Combat pursuit pathing
            if ent.combat_target_id is not None:
                target = self.entities.get(ent.combat_target_id)
                if target is None or not target.is_alive:
                    ent.combat_target_id = None
                    ent.path.clear()
                    ent.activity = "idle"
                else:
                    dist = self.world_map.chebyshev_distance(ent.x, ent.y, target.x, target.y)
                    if dist <= 1:
                        ent.path.clear()
                    else:
                        candidates = self.world_map.walkable_tiles_in_range(target.x, target.y, 1)
                        p = find_path_to_any(self.world_map, (ent.x, ent.y), candidates)
                        if p:
                            ent.path = p

            if ent.path:
                nx, ny = ent.path[0]
                if self.world_map.is_walkable(nx, ny, entity_id=ent.id):
                    ent.facing = _compute_facing(nx - ent.x, ny - ent.y, ent.facing)
                    ent.x, ent.y = nx, ny
                    ent.path.pop(0)
                else:
                    ent.path.clear()
                    ent.pending_interact_target = None
                    ent.pending_gather_target = None
                    ent.pending_pickup_loot_id = None
                    if ent.combat_target_id is None:
                        ent.activity = "idle"

                if not ent.path:
                    if ent.pending_interact_target is not None:
                        tid = ent.pending_interact_target
                        rid = ent.pending_interact_request_id or f"tick_{self.current_tick}"
                        res = self._execute_object_interaction(ent, tid, rid)
                        self._pending_action_results.append(res)
                    elif ent.pending_gather_target is not None:
                        tid = ent.pending_gather_target
                        rid = ent.pending_gather_request_id or f"tick_{self.current_tick}"
                        res = self._begin_gathering(ent, tid, rid)
                        self._pending_action_results.append(res)
                    elif ent.pending_pickup_loot_id is not None:
                        lid = ent.pending_pickup_loot_id
                        rid = ent.pending_pickup_request_id or f"tick_{self.current_tick}"
                        ent.pending_pickup_loot_id = None
                        ent.pending_pickup_request_id = None
                        res = self._execute_pickup(ent, lid, rid)
                        self._pending_action_results.append(res)
                    elif ent.combat_target_id is None:
                        ent.activity = "idle"

    def _tick_gathering(self) -> None:
        for ent in self.entities.values():
            if not ent.is_alive or ent.gathering_target_id is None:
                continue
            if self.current_tick < ent.gathering_next_tick:
                continue

            target_id = ent.gathering_target_id
            obj = self.world_map.get_object(target_id)
            res_def, err_code, err_msg = self._validate_gather_requirements(ent, target_id)
            if obj is None or res_def is None or err_code is not None:
                ent.gathering_target_id = None
                ent.activity = "idle"
                self._pending_action_results.append(
                    ActionResult(
                        request_id=f"gather_{self.current_tick}",
                        actor_id=ent.id,
                        tick_resolved=self.current_tick,
                        status="rejected",
                        reason_code=err_code or "GATHER_STOPPED",
                        message=err_msg or "Stopped gathering.",
                    )
                )
                continue

            if self.world_map.chebyshev_distance(ent.x, ent.y, obj.x, obj.y) > obj.interact_range:
                ent.gathering_target_id = None
                ent.activity = "idle"
                continue

            pt = self.planted_trees.get(obj.id)
            tool = ent.inv.has_tool_tag(self.items, res_def.tool_tag) if res_def.tool_tag else None
            tool_tier = tool.tool_tier if tool else 1
            lvl = ent.skills.level(res_def.skill)

            # Verify consumable bait/item is still present before attempting cycle
            if res_def.consume_item and ent.inv.count_item(res_def.consume_item) < res_def.consume_qty:
                cdef = self.items.get(res_def.consume_item)
                cname = cdef.name if cdef else res_def.consume_item.replace("_", " ")
                ent.gathering_target_id = None
                ent.activity = "idle"
                self._pending_action_results.append(
                    ActionResult(
                        request_id=f"gather_{self.current_tick}",
                        actor_id=ent.id,
                        tick_resolved=self.current_tick,
                        status="rejected",
                        reason_code="MISSING_CONSUMABLE",
                        message=f"You ran out of {cname} to gather from {obj.name}.",
                    )
                )
                continue

            # Planted mature trees always yield from their finite high-yield pool; natural trees roll chance
            if pt is not None:
                succeeded = True
            else:
                chance = min(
                    0.95,
                    res_def.base_success
                    + max(0, lvl - res_def.req_level) * res_def.level_bonus_per_lvl
                    + (tool_tier - 1) * 0.08,
                )
                succeeded = self.rng.random() <= chance

            if succeeded:
                if res_def.consume_item:
                    ent.inv.remove_item(res_def.consume_item, res_def.consume_qty)

                all_yields = res_def.effective_yields()
                eligible = [y for y in all_yields if y.req_level <= lvl]
                if not eligible and all_yields:
                    eligible = [all_yields[0]]
                if len(eligible) == 1:
                    chosen = eligible[0]
                elif eligible:
                    chosen = self.rng.choices(
                        eligible,
                        weights=[max(0.05, float(y.weight)) for y in eligible],
                        k=1,
                    )[0]
                else:
                    chosen = None

                yielded_item_id = chosen.item_id if chosen is not None else res_def.yield_item
                yielded_xp = chosen.xp if chosen is not None else res_def.xp

                ent.inv.add_item(self.items, yielded_item_id, 1)
                ent.sync_coins()
                if ent.is_inhabitant:
                    self._inc_stat(ent.id, "items_gathered", 1)
                gained_xp, leveled_up, new_lvl = ent.skills.add_xp(
                    res_def.skill, yielded_xp, self.config.xp_rate_multiplier
                )
                idef = self.items.get(yielded_item_id)
                item_name = idef.name if idef else yielded_item_id

                # Rare seed drop ONLY from naturally spawning nodes (never from planted trees!)
                dropped_seed_id: str | None = None
                if (
                    pt is None
                    and res_def.seed_item_id
                    and res_def.seed_drop_chance > 0.0
                    and self.items.get(res_def.seed_item_id) is not None
                ):
                    seed_chance = min(
                        0.5,
                        res_def.seed_drop_chance + max(0, lvl - res_def.req_level) * 0.0005,
                    )
                    if self.rng.random() <= seed_chance:
                        dropped_seed_id = res_def.seed_item_id
                        sdef = self.items.get(dropped_seed_id)
                        sname = sdef.name if sdef else dropped_seed_id
                        if ent.inv.can_add_item(self.items, dropped_seed_id, 1):
                            ent.inv.add_item(self.items, dropped_seed_id, 1)
                        else:
                            self._spawn_ground_loot(
                                ent.x,
                                ent.y,
                                dropped_seed_id,
                                1,
                                exclusive_entity_id=ent.id,
                                public_at_tick=self.current_tick + 30,
                                despawn_at_tick=self.current_tick + 250,
                                source_kind="seed_drop",
                            )
                        self._record_event(
                            event_type="seed_found",
                            actor_id=ent.id,
                            x=ent.x,
                            y=ent.y,
                            summary=f"{ent.name} found a rare {sname} while chopping {obj.name}!",
                            payload={"item_id": dropped_seed_id, "source_object_id": obj.id},
                        )

                msg = f"Gathered {item_name} (+{gained_xp} {res_def.skill.capitalize()} XP)."
                if dropped_seed_id:
                    sdef = self.items.get(dropped_seed_id)
                    msg += f" Found a rare {sdef.name if sdef else dropped_seed_id}!"
                if leveled_up:
                    msg += f" Level up! {res_def.skill.capitalize()} is now level {new_lvl}."
                    self._record_event(
                        event_type="skill_level_up",
                        actor_id=ent.id,
                        x=ent.x,
                        y=ent.y,
                        summary=f"{ent.name} reached {res_def.skill.capitalize()} level {new_lvl}!",
                        payload={"skill": res_def.skill, "level": new_lvl},
                    )

                self._pending_action_results.append(
                    ActionResult(
                        request_id=f"gather_{self.current_tick}",
                        actor_id=ent.id,
                        tick_resolved=self.current_tick,
                        status="completed",
                        message=msg,
                        details={
                            "item_id": yielded_item_id,
                            "skill": res_def.skill,
                            "xp_gained": gained_xp,
                            "level": new_lvl,
                            "seed_found": dropped_seed_id,
                        },
                    )
                )

                # Planted tree finite high-yield pool depletion (vanishes cleanly when empty)
                if pt is not None:
                    pt.remaining_yield -= 1
                    self._dirty_object_ids.add(pt.id)
                    if pt.remaining_yield <= 0:
                        self.planted_trees.pop(pt.id, None)
                        self.world_map.remove_object(pt.id)
                        self.resource_states.pop(pt.id, None)
                        self._dirty_object_ids.discard(pt.id)
                        self._removed_object_ids.add(pt.id)
                        self._record_event(
                            event_type="planted_tree_exhausted",
                            actor_id=ent.id,
                            x=pt.x,
                            y=pt.y,
                            summary=f"{obj.name} yielded its last timber for {ent.name} and cleared away.",
                            payload={"object_id": pt.id, "owner_id": pt.owner_id},
                        )
                        for other in self.entities.values():
                            if other.gathering_target_id == pt.id:
                                other.gathering_target_id = None
                                other.activity = "idle"
                        continue
                # Natural / admin-placed resource depletion
                elif self.rng.random() <= res_def.deplete_chance:
                    is_temporary = "temporary" in obj.tags
                    if is_temporary:
                        self.world_map.remove_object(obj.id)
                        self.resource_states.pop(obj.id, None)
                        self._removed_object_ids.add(obj.id)
                        self._record_event(
                            event_type="resource_depleted",
                            actor_id=ent.id,
                            x=obj.x,
                            y=obj.y,
                            summary=f"Temporary {obj.name} was exhausted by {ent.name} and vanished.",
                            payload={"object_id": obj.id, "temporary_exhausted": True},
                        )
                    else:
                        rstate = self.resource_states[obj.id]
                        rstate.depleted = True
                        rstate.respawn_at_tick = self.current_tick + res_def.respawn_ticks
                        self._dirty_object_ids.add(obj.id)
                        self._record_event(
                            event_type="resource_depleted",
                            actor_id=ent.id,
                            x=obj.x,
                            y=obj.y,
                            summary=f"{obj.name} was depleted by {ent.name}.",
                            payload={"object_id": obj.id, "respawn_at_tick": rstate.respawn_at_tick},
                        )
                    # Stop everyone gathering this depleted node
                    for other in self.entities.values():
                        if other.gathering_target_id == obj.id:
                            other.gathering_target_id = None
                            other.activity = "idle"
                    continue

                out_of_bait = bool(
                    res_def.consume_item and ent.inv.count_item(res_def.consume_item) < res_def.consume_qty
                )
                if out_of_bait or not ent.inv.can_add_item(self.items, yielded_item_id, 1):
                    ent.gathering_target_id = None
                    ent.activity = "idle"
                    continue

            ent.gathering_next_tick = self.current_tick + res_def.cycle_ticks

    def _tick_combat(self) -> None:
        # Passive out-of-combat HP regeneration (+2 while resting + structure rest_bonus, +1 otherwise)
        if self.current_tick % self.config.hp_regen_interval_ticks == 0:
            for ent in self.entities.values():
                if ent.is_alive and ent.combat_target_id is None and ent.hp < ent.max_hp:
                    if ent.activity == "resting":
                        heal = 2 + self._best_rest_bonus_for(ent)
                    else:
                        heal = 1
                    ent.hp = min(ent.max_hp, ent.hp + heal)
                    if ent.activity == "resting" and ent.hp >= ent.max_hp:
                        ent.activity = "idle"

        for attacker in list(self.entities.values()):
            if not attacker.is_alive or attacker.combat_target_id is None:
                continue
            target = self.entities.get(attacker.combat_target_id)
            if target is None or not target.is_alive:
                attacker.combat_target_id = None
                attacker.activity = "idle"
                continue

            # Stage 2.5: Bank Sanctuary disengagement once target is sheltered or attacker enters bank
            if (
                attacker.is_inhabitant
                and self.world_map.security_level_at(attacker.x, attacker.y) == "bank_safe"
            ) or self._is_sheltered_in_bank(target):
                attacker.combat_target_id = None
                attacker.path.clear()
                attacker.activity = "idle"
                continue

            if self.world_map.chebyshev_distance(attacker.x, attacker.y, target.x, target.y) > 1:
                continue
            if self.current_tick < attacker.next_attack_tick:
                continue

            if attacker.is_inhabitant and target.is_inhabitant:
                attacker.last_ava_combat_tick = self.current_tick
                target.last_ava_combat_tick = self.current_tick

            attacker.facing = _compute_facing(target.x - attacker.x, target.y - attacker.y, attacker.facing)
            atk_lvl, atk_bonus, max_hit, speed = self._combat_offense(attacker)
            def_lvl, def_bonus = self._combat_defense(target)

            hit, damage = resolve_melee_swing(
                self.rng, atk_lvl, atk_bonus, def_lvl, def_bonus, max_hit
            )
            attacker.next_attack_tick = self.current_tick + speed

            if hit and damage > 0:
                target.hp = max(0, target.hp - damage)
                self._record_event(
                    event_type="combat_hit",
                    actor_id=attacker.id,
                    x=target.x,
                    y=target.y,
                    summary=f"{attacker.name} hit {target.name} for {damage} ({target.hp}/{target.max_hp} HP).",
                    payload={"attacker_id": attacker.id, "target_id": target.id, "damage": damage},
                )
                if attacker.is_inhabitant:
                    self._award_combat_xp(attacker, damage)
            else:
                self._record_event(
                    event_type="combat_miss",
                    actor_id=attacker.id,
                    x=target.x,
                    y=target.y,
                    summary=f"{attacker.name}'s strike missed {target.name}.",
                    payload={"attacker_id": attacker.id, "target_id": target.id, "damage": 0},
                )

            # Target auto-retaliates if alive, combat-capable, and not inside bank sanctuary
            if target.hp > 0:
                if (
                    target.combat_target_id is None
                    and target.combat_capable
                    and not (
                        target.is_inhabitant
                        and self.world_map.security_level_at(target.x, target.y) == "bank_safe"
                    )
                ):
                    self._clear_active_tasks(target)
                    target.combat_target_id = attacker.id
                    target.activity = f"fighting:{attacker.name}"
            else:
                self._handle_entity_death(victim=target, killer=attacker)

    def _combat_offense(self, ent: SimEntity) -> tuple[int, int, int, int]:
        if ent.npc_def is not None:
            return ent.npc_def.attack_lvl, 0, ent.npc_def.max_hit, ent.npc_def.attack_speed_ticks
        atk_b, str_b, _, speed = ent.inv.combat_bonuses(self.items)
        atk_lvl = ent.skills.level("attack")
        return atk_lvl, atk_b, calculate_max_hit(atk_lvl, str_b), speed

    def _combat_defense(self, ent: SimEntity) -> tuple[int, int]:
        if ent.npc_def is not None:
            return ent.npc_def.defense_lvl, 0
        _, _, def_b, _ = ent.inv.combat_bonuses(self.items)
        return ent.skills.level("defense"), def_b

    def _award_combat_xp(self, ent: SimEntity, damage: int) -> None:
        for skill_name, mult in (("attack", 4), ("defense", 2), ("hitpoints", 2)):
            _, leveled_up, new_lvl = ent.skills.add_xp(
                skill_name, damage * mult, self.config.xp_rate_multiplier
            )
            if leveled_up:
                if skill_name == "hitpoints":
                    ent.max_hp = new_lvl
                    ent.hp = min(ent.max_hp, ent.hp + 1)
                self._record_event(
                    event_type="skill_level_up",
                    actor_id=ent.id,
                    x=ent.x,
                    y=ent.y,
                    summary=f"{ent.name} reached {skill_name.capitalize()} level {new_lvl}!",
                    payload={"skill": skill_name, "level": new_lvl},
                )

    def _handle_entity_death(self, victim: SimEntity, killer: SimEntity) -> None:
        death_x, death_y = victim.x, victim.y
        # Clear combat targeting victim across all entities
        for ent in self.entities.values():
            if ent.combat_target_id == victim.id:
                ent.combat_target_id = None
                ent.activity = "idle"

        self._clear_active_tasks(victim)

        # Case 1: Traditional scripted NPC defeated
        if victim.kind == "npc" and victim.npc_def is not None:
            victim.dead_respawn_at_tick = (
                self.current_tick + victim.npc_def.respawn_ticks
                if victim.npc_def.respawn_ticks > 0
                else 10**12
            )
            victim.activity = "defeated"
            if killer.is_inhabitant:
                if victim.npc_def.template == "cow":
                    self._inc_stat(killer.id, "cows_defeated", 1)
                elif victim.npc_def.template == "goblin":
                    self._inc_stat(killer.id, "goblins_defeated", 1)
            for drop in victim.npc_def.drops:
                if self.rng.random() <= drop.chance:
                    qty = self.rng.randint(drop.min_qty, drop.max_qty)
                    self._spawn_ground_loot(
                        x=death_x,
                        y=death_y,
                        item_id=drop.item_id,
                        quantity=qty,
                        exclusive_entity_id=killer.id,
                        public_at_tick=self.current_tick + self.config.loot_private_ticks,
                        despawn_at_tick=self.current_tick + self.config.loot_despawn_ticks,
                        source_kind="npc_drop",
                    )
            self._record_event(
                event_type="npc_defeated",
                actor_id=killer.id,
                x=death_x,
                y=death_y,
                summary=f"{killer.name} defeated {victim.name}.",
                payload={"victim_id": victim.id, "killer_id": killer.id},
            )
            return

        # Case 2: Inhabitant (player or AI inhabitant) defeated
        is_ava = killer.is_inhabitant
        self._inc_stat(victim.id, "deaths", 1)
        if is_ava:
            self._inc_stat(killer.id, "ava_victories", 1)

        dropped = victim.inv.drain_for_death(include_equipment=is_ava)
        victim.sync_coins()

        # PvE: fallen owner gets retrieval window; AvA: victor gets immediate access
        exclusive_holder = killer.id if is_ava else victim.id
        public_tick = self.current_tick + self.config.loot_private_ticks
        despawn_tick = self.current_tick + self.config.loot_despawn_ticks

        for item_id, qty in dropped:
            self._spawn_ground_loot(
                x=death_x,
                y=death_y,
                item_id=item_id,
                quantity=qty,
                exclusive_entity_id=exclusive_holder,
                public_at_tick=public_tick,
                despawn_at_tick=despawn_tick,
                source_kind="ava_death" if is_ava else "pve_death",
            )

        # Respawn safely at completed owned home if available, else Shrine of the Oath
        home_tile = self._find_home_respawn_tile(victim)
        if home_tile is not None:
            rx, ry = home_tile
            respawn_place = "their home"
        else:
            ox, oy = self.world_map.legacy_offset
            rx, ry = (SHRINE_RESPAWN_TILE[0] + ox, SHRINE_RESPAWN_TILE[1] + oy)
            respawn_place = "the Shrine of the Oath"
        victim.x, victim.y = rx, ry
        victim.prev_x, victim.prev_y = rx, ry
        victim.hp = victim.max_hp
        victim.outlaw_until_tick = 0
        victim.last_ava_combat_tick = -10_000
        victim.activity = "idle"

        mode_label = "AvA" if is_ava else "PvE"
        self._record_event(
            event_type="inhabitant_defeated",
            actor_id=victim.id,
            x=death_x,
            y=death_y,
            summary=(
                f"{victim.name} was defeated by {killer.name} ({mode_label}) and respawned at {respawn_place}."
            ),
            payload={
                "victim_id": victim.id,
                "killer_id": killer.id,
                "death_kind": mode_label,
                "dropped_count": len(dropped),
                "respawn_x": rx,
                "respawn_y": ry,
            },
        )
        self._pending_action_results.append(
            ActionResult(
                request_id=f"death_{self.current_tick}",
                actor_id=victim.id,
                tick_resolved=self.current_tick,
                status="completed",
                message=(
                    f"You fell to {killer.name} and awakened at {respawn_place}. "
                    + (
                        "Your carried items and gear fell to your victor; your personal bank remains safe."
                        if is_ava
                        else "Your inventory dropped where you fell—retrieve it before the timer expires. Your worn gear and bank remain safe."
                    )
                ),
            )
        )

    def _spawn_ground_loot(
        self,
        x: int,
        y: int,
        item_id: str,
        quantity: int,
        exclusive_entity_id: str | None,
        public_at_tick: int,
        despawn_at_tick: int,
        source_kind: str,
        qc_tag: str | None = None,
    ) -> GroundLootItem:
        loot = GroundLootItem(
            id=f"loot_{uuid.uuid4().hex[:10]}",
            x=x,
            y=y,
            item_id=item_id,
            quantity=quantity,
            exclusive_entity_id=exclusive_entity_id,
            public_at_tick=public_at_tick,
            despawn_at_tick=despawn_at_tick,
            source_kind=source_kind,
            qc_tag=qc_tag,
        )
        self.ground_loot[loot.id] = loot
        return loot

    # ------------------------------------------------------------------
    # Stage 2.5: Goofy Village Notice Board Chronicle
    # ------------------------------------------------------------------
    def _inc_stat(self, entity_id: str, stat_key: str, delta: int = 1) -> None:
        bucket = self.inhabitant_stats.setdefault(entity_id, {})
        bucket[stat_key] = bucket.get(stat_key, 0) + delta

    def build_chronicle(self) -> list[ChronicleEntryView]:
        """Compile lighthearted, diegetic records for Ashbrook's Village Notice Board."""
        inhabitants = {eid: e for eid, e in self.entities.items() if e.is_inhabitant}
        entries: list[ChronicleEntryView] = []

        stat_specs = [
            ("shrine_regular", "Shrine Regular", "deaths", lambda n: f"{n} trips back to the Shrine of the Oath"),
            ("heartiest_appetite", "Heartiest Appetite", "food_eaten", lambda n: f"{n} snacks devoured"),
            ("cow_scourge", "Scourge of the Pastures", "cows_defeated", lambda n: f"{n} pasture cows outmatched"),
            ("goblin_bane", "Goblin Bane", "goblins_defeated", lambda n: f"{n} goblins sent packing"),
            ("tireless_gatherer", "Tireless Gatherer", "items_gathered", lambda n: f"{n} resources hauled"),
            ("green_thumb", "Green Thumb", "trees_planted", lambda n: f"{n} trees planted across the realm"),
            ("master_builder", "Master Builder", "structures_built", lambda n: f"{n} structures raised by hand"),
            ("bridge_raiser", "Bridge-Raiser", "bridges_built", lambda n: f"{n} river spans bridged"),
            ("frontier_founder", "Frontier Founder", "settlements_founded", lambda n: f"{n} frontier settlements founded"),
            ("notorious_raider", "Notorious Raider", "structures_raided", lambda n: f"{n} frontier structures breached"),
            ("master_chef", "Master Chef", "food_cooked", lambda n: f"{n} hot meals cooked"),
            ("artisan", "Master Artisan", "items_crafted", lambda n: f"{n} goods crafted by hand"),
            ("merchant_prince", "Merchant Prince", "market_sales", lambda n: f"{n} items sold on the market"),
            ("butterfingers", "Butterfingers", "items_dropped", lambda n: f"{n} items dropped on the ground"),
        ]

        for category, title, stat_key, blurb_fn in stat_specs:
            best_id: str | None = None
            best_val = 0
            for eid, stats in self.inhabitant_stats.items():
                if eid not in inhabitants:
                    continue
                val = int(stats.get(stat_key, 0))
                if val > best_val:
                    best_val = val
                    best_id = eid
            if best_id is not None and best_val > 0:
                holder = inhabitants[best_id]
                entries.append(
                    ChronicleEntryView(
                        category=category,
                        title=title,
                        holder_id=best_id,
                        holder_name=holder.name,
                        value=best_val,
                        blurb=blurb_fn(best_val),
                    )
                )

        # Highest total skill level (above the starting baseline)
        best_polymath: SimEntity | None = None
        best_total = len(STARTER_SKILLS) + 9
        for ent in inhabitants.values():
            tl = ent.skills.total_level()
            if tl > best_total:
                best_total = tl
                best_polymath = ent
        if best_polymath is not None:
            entries.append(
                ChronicleEntryView(
                    category="village_polymath",
                    title="Ashbrook Polymath",
                    holder_id=best_polymath.id,
                    holder_name=best_polymath.name,
                    value=best_total,
                    blurb=f"Total skill level {best_total}",
                )
            )

        return entries

    @staticmethod
    def _format_notice_board_text(entries: list[ChronicleEntryView]) -> str:
        if not entries:
            return (
                "Ashbrook Village Notice Board: The chalk slate is freshly wiped—"
                "no standout village tales or blunders have been chalked up yet."
            )
        lines = ["Ashbrook Village Notice Board:"]
        for entry in entries:
            lines.append(f"• {entry.title}: {entry.holder_name} ({entry.blurb})")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Stage 2.5: Isolated Observer Admin QC & Snapshot Tools (§11.2–11.3)
    # ------------------------------------------------------------------
    def check_tile_sightline(self, x: int, y: int) -> dict[str, Any]:
        """Check which inhabitants currently have sightline to (x, y) for stealth QC placement."""
        if not self.world_map.in_bounds(x, y):
            raise ValueError(f"Tile ({x}, {y}) is out of bounds.")
        zone = self.world_map.get_security_zone(x, y)
        observers: list[dict[str, Any]] = []
        for ent in self.entities.values():
            if ent.is_inhabitant and ent.is_alive:
                d = self.world_map.chebyshev_distance(ent.x, ent.y, x, y)
                if d <= INSPECT_MAX_RANGE:
                    observers.append({"id": ent.id, "name": ent.name, "distance": d})
        observers.sort(key=lambda item: int(item["distance"]))
        return {
            "x": x,
            "y": y,
            "walkable": self.world_map.is_walkable(x, y),
            "security_zone": zone.level,
            "security_zone_name": zone.name,
            "observed_by": observers,
            "stealth_safe": len(observers) == 0,
        }

    def admin_spawn_item(
        self,
        item_id: str,
        quantity: int,
        x: int,
        y: int,
        despawn_ticks: int | None = None,
        qc_tag: str | None = None,
        require_stealth: bool = False,
    ) -> dict[str, Any]:
        """
        Silently place an ordinary public ground item for QC observation (§11.3).
        Inhabitants see an indistinguishable normal item with zero admin provenance.
        """
        idef = self.items.get(item_id)
        if idef is None:
            raise ValueError(f"Unknown item_id '{item_id}'.")
        if quantity < 1:
            raise ValueError("Quantity must be >= 1.")
        if not self.world_map.is_walkable(x, y):
            raise ValueError(f"Tile ({x}, {y}) is not walkable.")

        sight = self.check_tile_sightline(x, y)
        if require_stealth and not sight["stealth_safe"]:
            names = ", ".join(o["name"] for o in sight["observed_by"])
            raise PermissionError(
                f"Stealth check failed: tile ({x}, {y}) is currently in sight of {names}."
            )

        ttl = despawn_ticks if despawn_ticks is not None else max(self.config.loot_despawn_ticks * 4, 2400)
        clean_tag = qc_tag.strip() if qc_tag and qc_tag.strip() else None
        loot = self._spawn_ground_loot(
            x=x,
            y=y,
            item_id=item_id,
            quantity=quantity,
            exclusive_entity_id=None,
            public_at_tick=self.current_tick,
            despawn_at_tick=self.current_tick + ttl,
            source_kind="world_find",
            qc_tag=clean_tag,
        )
        if clean_tag:
            self.qc_tracked_items[clean_tag] = {
                "qc_tag": clean_tag,
                "loot_id": loot.id,
                "item_id": item_id,
                "item_name": idef.name,
                "quantity": quantity,
                "spawn_x": x,
                "spawn_y": y,
                "spawned_tick": self.current_tick,
                "status": "on_ground",
                "holder_id": None,
                "holder_name": None,
                "picked_up_tick": None,
            }

        self._record_event(
            event_type="admin_spawn_item",
            actor_id=None,
            x=x,
            y=y,
            summary=f"[Admin QC] Placed {idef.name} x{quantity} at ({x}, {y})"
            + (f" [tag={clean_tag}]" if clean_tag else "")
            + ".",
            payload={
                "loot_id": loot.id,
                "item_id": item_id,
                "quantity": quantity,
                "qc_tag": clean_tag,
                "stealth_safe": sight["stealth_safe"],
                "observer_only": True,
            },
        )
        return {
            "loot": loot.to_observer_view(self.current_tick, self.items).model_dump(),
            "sightline": sight,
        }

    def _parse_drop_entries(self, drops: list[dict[str, Any]]) -> tuple[DropEntry, ...]:
        parsed: list[DropEntry] = []
        for d in drops:
            did = str(d.get("item_id", "")).strip()
            if not did or self.items.get(did) is None:
                raise ValueError(f"Unknown drop item_id '{did}'.")
            min_q = max(1, int(d.get("min_qty", 1)))
            max_q = max(min_q, int(d.get("max_qty", min_q)))
            chance = max(0.0, min(1.0, float(d.get("chance", 1.0))))
            parsed.append(DropEntry(item_id=did, min_qty=min_q, max_qty=max_q, chance=chance))
        return tuple(parsed)

    def admin_spawn_npc(
        self,
        x: int,
        y: int,
        template: str | None = None,
        npc_type: str | None = None,
        name: str | None = None,
        visual_role: str | None = None,
        color: str | None = None,
        max_hp: int | None = None,
        attack_lvl: int | None = None,
        defense_lvl: int | None = None,
        max_hit: int | None = None,
        attack_speed_ticks: int | None = None,
        behavior: str | None = None,
        wander_radius: int | None = None,
        aggressive: bool | None = None,
        aggro_radius: int | None = None,
        combat_capable: bool | None = None,
        respawn_ticks: int | None = None,
        description: str | None = None,
        drops: list[dict[str, Any]] | None = None,
        require_stealth: bool = False,
    ) -> dict[str, Any]:
        """Spawn an NPC from the NPC Type Library (or ad-hoc custom stats) onto a walkable tile."""
        if not self.world_map.is_walkable(x, y):
            raise ValueError(f"Tile ({x}, {y}) is not walkable.")

        sight = self.check_tile_sightline(x, y)
        if require_stealth and not sight["stealth_safe"]:
            names = ", ".join(o["name"] for o in sight["observed_by"])
            raise PermissionError(
                f"Stealth check failed: tile ({x}, {y}) is currently in sight of {names}."
            )

        requested_type = (npc_type or template or "").strip().lower() or None
        base_type: NpcTypeDef | None = self.npc_types.get(requested_type) if requested_type else None
        base_legacy: NpcSpawnDef | None = (
            self.npc_templates.get(requested_type) if (requested_type and base_type is None) else None
        )
        if requested_type and base_type is None and base_legacy is None:
            raise ValueError(f"Unknown NPC type '{requested_type}'. Create it in the NPC Library first.")

        base = base_type or base_legacy
        resolved_type_id = requested_type or "custom_npc"
        npc_id = f"npc_qc_{uuid.uuid4().hex[:8]}"

        resolved_drops: tuple[DropEntry, ...]
        if drops is not None:
            resolved_drops = self._parse_drop_entries(drops)
        elif base is not None:
            resolved_drops = base.drops
        else:
            resolved_drops = ()

        resolved_vrole_raw = (
            (visual_role.strip().lower() if visual_role and visual_role.strip() else None)
            or (base_type.visual_role if base_type is not None else None)
            or (base_legacy.visual_role if base_legacy is not None and base_legacy.visual_role else None)
            or resolved_type_id
        )
        resolved_vrole = "beast" if resolved_vrole_raw == "inhabitant" else resolved_vrole_raw
        resolved_color = (
            (color.strip() if color and color.strip() else None)
            or (base_type.color if base_type is not None else None)
            or (base_legacy.color if base_legacy is not None else None)
            or DEFAULT_NPC_COLORS.get(resolved_vrole, "#f97316")
        )

        ndef = NpcSpawnDef(
            id=npc_id,
            template=resolved_type_id,
            name=(
                name.strip()
                if name and name.strip()
                else (base.name if base else f"Wild {resolved_type_id.replace('_', ' ').title()}")
            ),
            x=x,
            y=y,
            behavior=behavior or (base.behavior if base else "wander"),
            wander_radius=wander_radius if wander_radius is not None else (base.wander_radius if base else 3),
            patrol_points=(),
            aggressive=aggressive if aggressive is not None else (base.aggressive if base else False),
            aggro_radius=aggro_radius if aggro_radius is not None else (base.aggro_radius if base else 3),
            combat_capable=combat_capable if combat_capable is not None else (base.combat_capable if base else True),
            max_hp=max(1, max_hp if max_hp is not None else (base.max_hp if base else 10)),
            attack_lvl=max(1, attack_lvl if attack_lvl is not None else (base.attack_lvl if base else 2)),
            defense_lvl=max(1, defense_lvl if defense_lvl is not None else (base.defense_lvl if base else 2)),
            max_hit=max(1, max_hit if max_hit is not None else (base.max_hit if base else 2)),
            attack_speed_ticks=max(
                1, attack_speed_ticks if attack_speed_ticks is not None else (base.attack_speed_ticks if base else 4)
            ),
            respawn_ticks=respawn_ticks if respawn_ticks is not None else 0,
            description=description if description is not None else (base.description if base else "A wandering creature spotted in Ashbrook Vale."),
            drops=resolved_drops,
            visual_role=resolved_vrole,
            color=resolved_color,
        )

        npc = SimEntity(
            id=npc_id,
            kind="npc",
            name=ndef.name,
            x=x,
            y=y,
            prev_x=x,
            prev_y=y,
            visual_role=resolved_vrole,
            combat_capable=ndef.combat_capable,
            hp=ndef.max_hp,
            max_hp=ndef.max_hp,
            activity="idle",
            is_admin_spawned=True,
            npc_def=ndef,
            npc_def_customized=True,
            npc_next_move_tick=self.current_tick + self.rng.randint(2, 6),
        )
        self.entities[npc.id] = npc
        self._update_processing_tiers()

        self._record_event(
            event_type="admin_spawn_npc",
            actor_id=None,
            x=x,
            y=y,
            summary=f"[Admin QC] Spawned NPC '{npc.name}' ({ndef.template}, HP {ndef.max_hp}) at ({x}, {y}).",
            payload={"npc_id": npc.id, "template": ndef.template, "observer_only": True},
        )
        return {
            "npc": npc.to_observer_view(
                self.current_tick, self.config.bank_combat_cooldown_ticks
            ).model_dump(),
            "sightline": sight,
        }

    async def admin_update_npc(
        self,
        npc_id: str,
        *,
        name: str | None = None,
        visual_role: str | None = None,
        color: str | None = None,
        max_hp: int | None = None,
        attack_lvl: int | None = None,
        defense_lvl: int | None = None,
        max_hit: int | None = None,
        attack_speed_ticks: int | None = None,
        behavior: str | None = None,
        wander_radius: int | None = None,
        aggressive: bool | None = None,
        aggro_radius: int | None = None,
        combat_capable: bool | None = None,
        respawn_ticks: int | None = None,
        description: str | None = None,
        drops: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Modify a live NPC's drop table and/or combat stats persistently."""
        ent = self.entities.get(npc_id)
        if ent is None or ent.kind != "npc" or ent.npc_def is None:
            raise KeyError(f"NPC '{npc_id}' not found.")

        old = ent.npc_def
        resolved_drops = self._parse_drop_entries(drops) if drops is not None else old.drops
        resolved_role_raw = (
            visual_role.strip().lower() if visual_role and visual_role.strip() else (old.visual_role or old.template)
        )
        resolved_role = "beast" if resolved_role_raw == "inhabitant" else resolved_role_raw
        resolved_color = color.strip() if color and color.strip() else old.color
        new_max_hp = max(1, max_hp if max_hp is not None else old.max_hp)
        new_name = name.strip() if name and name.strip() else old.name

        updated = NpcSpawnDef(
            id=old.id,
            template=old.template,
            name=new_name,
            x=old.x,
            y=old.y,
            behavior=behavior if behavior is not None else old.behavior,
            wander_radius=wander_radius if wander_radius is not None else old.wander_radius,
            patrol_points=old.patrol_points,
            aggressive=aggressive if aggressive is not None else old.aggressive,
            aggro_radius=aggro_radius if aggro_radius is not None else old.aggro_radius,
            combat_capable=combat_capable if combat_capable is not None else old.combat_capable,
            max_hp=new_max_hp,
            attack_lvl=max(1, attack_lvl if attack_lvl is not None else old.attack_lvl),
            defense_lvl=max(1, defense_lvl if defense_lvl is not None else old.defense_lvl),
            max_hit=max(1, max_hit if max_hit is not None else old.max_hit),
            attack_speed_ticks=max(
                1, attack_speed_ticks if attack_speed_ticks is not None else old.attack_speed_ticks
            ),
            respawn_ticks=max(0, respawn_ticks if respawn_ticks is not None else old.respawn_ticks),
            description=description if description is not None else old.description,
            drops=resolved_drops,
            visual_role=resolved_role,
            color=resolved_color,
        )
        ent.npc_def = updated
        ent.npc_def_customized = True
        ent.name = updated.name
        ent.visual_role = resolved_role
        ent.combat_capable = updated.combat_capable
        if ent.hp == ent.max_hp:
            ent.hp = new_max_hp
        else:
            ent.hp = min(ent.hp, new_max_hp)
        ent.max_hp = new_max_hp
        await self.save_checkpoint()

        self._record_event(
            event_type="admin_update_npc",
            actor_id=None,
            x=ent.x,
            y=ent.y,
            summary=f"[Admin QC] Updated live NPC '{ent.name}' (HP {updated.max_hp}, {len(updated.drops)} drops).",
            payload={"npc_id": npc_id, "drops_count": len(updated.drops), "observer_only": True},
        )
        return {
            "updated": True,
            "npc": ent.to_observer_view(
                self.current_tick, self.config.bank_combat_cooldown_ticks
            ).model_dump(),
        }

    async def admin_upsert_npc_type(
        self, type_id: str, info: dict[str, Any], *, apply_to_live: bool = False
    ) -> dict[str, Any]:
        """Create or update a reusable NPC type in the NPC Library (with stats & drop table)."""
        slug = re.sub(r"[^a-z0-9_]+", "_", type_id.strip().lower()).strip("_")
        if len(slug) < 2 or len(slug) > 48:
            raise ValueError("NPC Type ID must be 2–48 lowercase letters, digits, or underscores.")
        if slug == "inhabitant":
            raise ValueError("NPC Type ID cannot be 'inhabitant'.")
        name = str(info.get("name", "")).strip()
        if not name:
            raise ValueError("NPC Type name is required.")

        raw_drops = info.get("drops", [])
        if not isinstance(raw_drops, list):
            raise ValueError("drops must be a list.")
        parsed_drops = self._parse_drop_entries(raw_drops)
        clean_info = dict(info)
        clean_info["drops"] = [
            {"item_id": d.item_id, "min_qty": d.min_qty, "max_qty": d.max_qty, "chance": d.chance}
            for d in parsed_drops
        ]

        tdef = self.npc_types.upsert_npc_type(slug, clean_info)
        raw_saved = dict(self.npc_types.raw_npc_types[slug])
        await self.db.upsert_custom_npc_type(slug, raw_saved, removed=False)

        updated_live_count = 0
        if apply_to_live:
            for ent in self.entities.values():
                if ent.kind == "npc" and ent.npc_def is not None and ent.npc_def.template == slug:
                    old = ent.npc_def
                    ent.npc_def = NpcSpawnDef(
                        id=old.id,
                        template=slug,
                        name=tdef.name,
                        x=old.x,
                        y=old.y,
                        behavior=tdef.behavior,
                        wander_radius=tdef.wander_radius,
                        patrol_points=old.patrol_points,
                        aggressive=tdef.aggressive,
                        aggro_radius=tdef.aggro_radius,
                        combat_capable=tdef.combat_capable,
                        max_hp=tdef.max_hp,
                        attack_lvl=tdef.attack_lvl,
                        defense_lvl=tdef.defense_lvl,
                        max_hit=tdef.max_hit,
                        attack_speed_ticks=tdef.attack_speed_ticks,
                        respawn_ticks=tdef.respawn_ticks,
                        description=tdef.description,
                        drops=tdef.drops,
                        visual_role=tdef.visual_role,
                        color=tdef.color,
                    )
                    ent.npc_def_customized = True
                    ent.name = tdef.name
                    ent.visual_role = tdef.visual_role
                    ent.combat_capable = tdef.combat_capable
                    if ent.hp == ent.max_hp:
                        ent.hp = tdef.max_hp
                    else:
                        ent.hp = min(ent.hp, tdef.max_hp)
                    ent.max_hp = tdef.max_hp
                    updated_live_count += 1
            if updated_live_count > 0:
                await self.save_checkpoint()

        self._record_event(
            event_type="admin_upsert_npc_type",
            actor_id=None,
            summary=(
                f"[Admin] Saved NPC type '{tdef.name}' ({slug}) "
                f"[HP {tdef.max_hp}, Atk {tdef.attack_lvl}, Def {tdef.defense_lvl}, {len(tdef.drops)} drops]"
                + (f" (synced {updated_live_count} live)" if updated_live_count else "")
                + "."
            ),
            payload={"type_id": slug, "updated_live_count": updated_live_count, "observer_only": True},
        )
        return {
            "saved": True,
            "type_id": slug,
            "npc_type": raw_saved,
            "updated_live_count": updated_live_count,
        }

    async def admin_remove_npc_type(self, type_id: str) -> dict[str, Any]:
        """Remove an NPC type from the NPC Library."""
        existing = self.npc_types.get(type_id)
        if existing is None:
            raise KeyError(f"NPC type '{type_id}' not found.")

        self.npc_types.remove_npc_type(type_id)
        if self.npc_types.is_base_npc_type(type_id):
            await self.db.upsert_custom_npc_type(type_id, {"name": existing.name}, removed=True)
        else:
            await self.db.delete_custom_npc_type(type_id)

        self._record_event(
            event_type="admin_remove_npc_type",
            actor_id=None,
            summary=f"[Admin] Removed NPC type '{existing.name}' ({type_id}) from library.",
            payload={"type_id": type_id, "observer_only": True},
        )
        return {"removed": True, "type_id": type_id, "name": existing.name}

    async def admin_despawn_npc(self, npc_id: str) -> dict[str, Any]:
        ent = self.entities.get(npc_id)
        if ent is None or ent.kind != "npc":
            raise KeyError(f"NPC '{npc_id}' not found.")

        for other in self.entities.values():
            if other.combat_target_id == npc_id:
                other.combat_target_id = None
                other.activity = "idle"
        del self.entities[npc_id]
        await self.db.delete_entity(npc_id)
        self._record_event(
            event_type="admin_despawn_npc",
            actor_id=None,
            x=ent.x,
            y=ent.y,
            summary=f"[Admin QC] Despawned NPC '{ent.name}' ({npc_id}).",
            payload={"npc_id": npc_id, "observer_only": True},
        )
        return {"despawned": True, "npc_id": npc_id, "name": ent.name}

    async def admin_remove_entity(self, entity_id: str) -> dict[str, Any]:
        """Cleanly remove any AI inhabitant or entity from the live world and SQLite."""
        ent = self.entities.get(entity_id)
        if ent is None:
            raise KeyError(f"Entity '{entity_id}' not found.")

        for other in self.entities.values():
            if other.combat_target_id == entity_id:
                other.combat_target_id = None
                other.activity = "idle"
        del self.entities[entity_id]
        self.inhabitant_stats.pop(entity_id, None)
        await self.db.delete_entity(entity_id)
        self._record_event(
            event_type="admin_remove_entity",
            actor_id=None,
            x=ent.x,
            y=ent.y,
            summary=f"[Admin] Removed {ent.kind} '{ent.name}' ({entity_id}).",
            payload={"entity_id": entity_id, "kind": ent.kind, "observer_only": True},
        )
        return {"removed": True, "entity_id": entity_id, "name": ent.name, "kind": ent.kind}

    async def admin_upsert_asset_type(self, kind: str, info: dict[str, Any]) -> dict[str, Any]:
        """Create or update a world asset type (custom tree, ore vein, fishing spot, or structure)."""
        slug = re.sub(r"[^a-z0-9_]+", "_", kind.strip().lower()).strip("_")
        if len(slug) < 2 or len(slug) > 48:
            raise ValueError("Asset ID must be 2–48 lowercase letters, digits, or underscores.")
        name = str(info.get("name", "")).strip()
        if not name:
            raise ValueError("Asset display name is required.")

        skill_raw = info.get("skill")
        skill = str(skill_raw).strip().lower() if skill_raw else None
        if skill == "":
            skill = None
        if skill is not None:
            if skill not in ("woodcutting", "mining", "fishing"):
                raise ValueError("Gatherable asset skill must be 'woodcutting', 'mining', or 'fishing'.")
            yield_item = str(info.get("yield_item", "")).strip().lower()
            raw_yields = info.get("yields") or []
            if not yield_item and isinstance(raw_yields, list) and raw_yields:
                yield_item = str((raw_yields[0] or {}).get("item_id", "")).strip().lower()
            if not yield_item or self.items.get(yield_item) is None:
                raise ValueError(
                    f"Unknown yield_item '{yield_item}'. Create it in Item Forge first or select an existing item."
                )
            if isinstance(raw_yields, list):
                for y in raw_yields:
                    if isinstance(y, dict):
                        yid = str(y.get("item_id", "")).strip().lower()
                        if yid and self.items.get(yid) is None:
                            raise ValueError(
                                f"Unknown yield item '{yid}' in multi-yield table. Create it in Item Forge first."
                            )
            consume_item = str(info.get("consume_item") or "").strip().lower()
            if consume_item and self.items.get(consume_item) is None:
                raise ValueError(
                    f"Unknown consume_item '{consume_item}'. Create it in Item Forge first."
                )

        adef = self.asset_types.upsert_asset(slug, info)
        self.resource_types = self.asset_types.resource_types_dict()

        # Sync resource_states for any already-placed objects of this kind
        if slug in self.resource_types:
            for obj in self.world_map.objects.values():
                if obj.kind == slug and obj.id not in self.resource_states:
                    self.resource_states[obj.id] = ResourceNodeState(object_id=obj.id)
        else:
            for obj in self.world_map.objects.values():
                if obj.kind == slug:
                    self.resource_states.pop(obj.id, None)

        raw_saved = dict(self.asset_types.raw_assets[slug])
        await self.db.upsert_custom_asset_type(slug, raw_saved, removed=False)
        self._record_event(
            event_type="admin_upsert_asset_type",
            actor_id=None,
            summary=(
                f"[Admin] Saved asset type '{adef.name}' ({slug}, {adef.asset_category})"
                + (f" [{adef.skill} L{adef.req_level} → {adef.yield_item}, +{adef.xp} XP]" if adef.is_gatherable else "")
                + "."
            ),
            payload={"kind": slug, "observer_only": True},
        )
        return {"saved": True, "kind": slug, "asset": raw_saved}

    async def admin_remove_asset_type(self, kind: str) -> dict[str, Any]:
        """Remove a world asset type from the Asset Library."""
        existing = self.asset_types.get(kind)
        if existing is None:
            raise KeyError(f"Asset type '{kind}' not found.")

        self.asset_types.remove_asset(kind)
        self.resource_types = self.asset_types.resource_types_dict()
        if self.asset_types.is_base_asset(kind):
            await self.db.upsert_custom_asset_type(kind, {"name": existing.name}, removed=True)
        else:
            await self.db.delete_custom_asset_type(kind)

        self._record_event(
            event_type="admin_remove_asset_type",
            actor_id=None,
            summary=f"[Admin] Removed asset type '{existing.name}' ({kind}) from library.",
            payload={"kind": kind, "observer_only": True},
        )
        return {"removed": True, "kind": kind, "name": existing.name}

    async def admin_add_object(
        self,
        *,
        kind: str,
        x: int,
        y: int,
        name: str | None = None,
        description: str | None = None,
        interact_message: str | None = None,
        blocks_movement: bool | None = None,
        interact_range: int | None = None,
        permanent: bool = True,
    ) -> dict[str, Any]:
        """Place a world asset from the Asset Library as a permanent spot (persists & respawns) or temporary spot."""
        clean_kind = kind.strip().lower()
        asset_def = self.asset_types.get(clean_kind)
        if asset_def is None:
            raise ValueError(
                f"Unknown asset kind '{clean_kind}'. Create it in Asset Forge first or pick from the library."
            )
        if not self.world_map.in_bounds(x, y):
            raise ValueError(f"Coordinates ({x}, {y}) are outside the map.")
        if self.world_map.get_object_at(x, y) is not None:
            raise ValueError(f"Tile ({x}, {y}) already contains a world object.")
        if asset_def.asset_category != "fishing" and not self.world_map.get_tile(x, y).walkable:
            raise ValueError(f"Tile ({x}, {y}) is not buildable ground.")

        obj_id = f"obj_custom_{clean_kind}_{uuid.uuid4().hex[:6]}"
        obj_name = (name or asset_def.name).strip()[:64] or asset_def.name
        obj_blocks = bool(asset_def.blocks_movement if blocks_movement is None else blocks_movement)
        obj_range = max(1, int(asset_def.interact_range if interact_range is None else interact_range))
        obj_desc = (description if description is not None and description.strip() else asset_def.description).strip()[:200]
        obj_msg = (interact_message if interact_message is not None else asset_def.interact_message).strip()[:240]
        tags = ["custom", "permanent" if permanent else "temporary"]

        obj = WorldObject(
            id=obj_id,
            kind=clean_kind,
            name=obj_name,
            x=x,
            y=y,
            blocks_movement=obj_blocks,
            interact_range=obj_range,
            tags=tags,
            description=obj_desc,
            interact_message=obj_msg,
        )
        self.world_map.add_object(obj)
        if clean_kind in self.resource_types:
            self.resource_states[obj.id] = ResourceNodeState(object_id=obj.id)
        if permanent:
            await self.db.upsert_custom_world_object(
                obj_id=obj.id,
                kind=obj.kind,
                name=obj.name,
                x=obj.x,
                y=obj.y,
                blocks_movement=obj.blocks_movement,
                interact_range=obj.interact_range,
                tags=list(obj.tags),
                description=obj.description,
                interact_message=obj.interact_message,
                removed=False,
            )
        self._record_event(
            event_type="admin_add_object",
            actor_id=None,
            x=x,
            y=y,
            summary=(
                f"[Admin] Placed {'permanent' if permanent else 'temporary'} "
                f"'{obj.name}' ({obj.kind}) at ({x}, {y})."
            ),
            payload={"object_id": obj.id, "kind": obj.kind, "permanent": permanent, "observer_only": True},
        )
        return {"added": True, "permanent": permanent, "object": self._object_view(obj.id).model_dump()}

    async def admin_remove_object(self, object_id: str) -> dict[str, Any]:
        """Remove a world object/resource node persistently (works on both custom and base map nodes)."""
        obj = self.world_map.get_object(object_id)
        if obj is None:
            raise KeyError(f"World object '{object_id}' not found.")

        self.world_map.remove_object(object_id)
        self.resource_states.pop(object_id, None)
        for ent in self.entities.values():
            if ent.gathering_target_id == object_id or ent.pending_interact_target == object_id:
                self._clear_active_tasks(ent)
                ent.activity = "idle"

        if self.world_map.is_base_object(object_id):
            await self.db.upsert_custom_world_object(
                obj_id=obj.id,
                kind=obj.kind,
                name=obj.name,
                x=obj.x,
                y=obj.y,
                blocks_movement=obj.blocks_movement,
                interact_range=obj.interact_range,
                tags=list(obj.tags),
                description=obj.description,
                interact_message=obj.interact_message,
                removed=True,
            )
        else:
            await self.db.delete_custom_world_object(object_id)

        self._record_event(
            event_type="admin_remove_object",
            actor_id=None,
            x=obj.x,
            y=obj.y,
            summary=f"[Admin] Removed world object '{obj.name}' ({object_id}) from ({obj.x}, {obj.y}).",
            payload={"object_id": object_id, "kind": obj.kind, "observer_only": True},
        )
        return {"removed": True, "object_id": object_id, "name": obj.name}

    async def admin_replace_world_objects(
        self,
        old_kind: str,
        new_kind: str,
    ) -> dict[str, Any]:
        """Replace every placed world object of `old_kind` in-place with `new_kind` and persist."""
        src = old_kind.strip().lower()
        dst = new_kind.strip().lower()
        if not src or not dst:
            raise ValueError("Both old_kind and new_kind are required.")
        if src == dst:
            raise ValueError("Source and replacement asset kinds must be different.")
        new_def = self.asset_types.get(dst)
        if new_def is None:
            raise ValueError(f"Unknown replacement asset kind '{dst}'. Create or import it first.")

        targets = [obj for obj in list(self.world_map.objects.values()) if obj.kind == src]
        if not targets:
            return {
                "replaced_count": 0,
                "old_kind": src,
                "new_kind": dst,
                "new_name": new_def.name,
            }

        replaced_ids: set[str] = set()
        for obj in targets:
            self.world_map.remove_object(obj.id)
            updated = WorldObject(
                id=obj.id,
                kind=dst,
                name=new_def.name,
                x=obj.x,
                y=obj.y,
                blocks_movement=bool(new_def.blocks_movement),
                interact_range=max(1, int(new_def.interact_range)),
                tags=list(obj.tags) if obj.tags else ["custom", "permanent"],
                description=new_def.description,
                interact_message=new_def.interact_message,
            )
            self.world_map.add_object(updated)
            self._dirty_object_ids.add(updated.id)
            replaced_ids.add(updated.id)
            if dst in self.resource_types:
                self.resource_states[updated.id] = ResourceNodeState(object_id=updated.id)
            else:
                self.resource_states.pop(updated.id, None)
            await self.db.upsert_custom_world_object(
                obj_id=updated.id,
                kind=updated.kind,
                name=updated.name,
                x=updated.x,
                y=updated.y,
                blocks_movement=updated.blocks_movement,
                interact_range=updated.interact_range,
                tags=list(updated.tags),
                description=updated.description,
                interact_message=updated.interact_message,
                removed=False,
            )

        for ent in self.entities.values():
            if ent.gathering_target_id in replaced_ids or ent.pending_interact_target in replaced_ids:
                self._clear_active_tasks(ent)
                ent.activity = "idle"

        self._record_event(
            event_type="admin_replace_objects",
            actor_id=None,
            summary=f"[Admin] Replaced {len(replaced_ids)}× '{src}' with '{new_def.name}' ({dst}) across the world.",
            payload={"old_kind": src, "new_kind": dst, "replaced_count": len(replaced_ids), "observer_only": True},
        )
        return {
            "replaced_count": len(replaced_ids),
            "old_kind": src,
            "new_kind": dst,
            "new_name": new_def.name,
        }

    async def admin_upsert_item(self, item_id: str, info: dict[str, Any]) -> dict[str, Any]:
        """Create or update an item definition (weapons, tools, armor, food) with live stats."""
        slug = re.sub(r"[^a-z0-9_]+", "_", item_id.strip().lower()).strip("_")
        if len(slug) < 2 or len(slug) > 48:
            raise ValueError("Item ID must be 2–48 lowercase letters, digits, or underscores.")
        name = str(info.get("name", "")).strip()
        if not name:
            raise ValueError("Item name is required.")

        idef = self.items.upsert_item(slug, info)
        raw_saved = dict(self.items.raw_items[slug])
        await self.db.upsert_custom_item(slug, raw_saved, removed=False)
        self._record_event(
            event_type="admin_upsert_item",
            actor_id=None,
            summary=f"[Admin] Saved item '{idef.name}' ({slug}) [Atk +{idef.attack_bonus}, Str +{idef.strength_bonus}, Def +{idef.defense_bonus}].",
            payload={"item_id": slug, "observer_only": True},
        )
        return {"saved": True, "item_id": slug, "item": raw_saved}

    async def admin_remove_item(self, item_id: str) -> dict[str, Any]:
        """Remove a custom item definition from the catalog."""
        if item_id == "coins":
            raise ValueError("Cannot remove core currency item 'coins'.")
        existing = self.items.get(item_id)
        if existing is None:
            raise KeyError(f"Item '{item_id}' not found.")

        self.items.remove_item(item_id)
        if self.items.is_base_item(item_id):
            await self.db.upsert_custom_item(item_id, {"name": existing.name}, removed=True)
        else:
            await self.db.delete_custom_item(item_id)

        self._record_event(
            event_type="admin_remove_item",
            actor_id=None,
            summary=f"[Admin] Removed item '{existing.name}' ({item_id}) from catalog.",
            payload={"item_id": item_id, "observer_only": True},
        )
        return {"removed": True, "item_id": item_id, "name": existing.name}

    async def admin_paint_terrain(
        self, tiles: list[tuple[int, int, str]]
    ) -> dict[str, Any]:
        """Paint one or more terrain tiles, persist overrides in SQLite, and bump terrain_version."""
        if not tiles:
            raise ValueError("Provide at least one tile to paint.")
        valid: list[tuple[int, int, str]] = []
        for tx, ty, code in tiles:
            c = str(code).strip()
            if c not in self.world_map.tile_legend:
                raise ValueError(f"Unknown tile code {c!r}.")
            if not self.world_map.in_bounds(tx, ty):
                continue
            self.world_map.set_tile(tx, ty, c)
            valid.append((int(tx), int(ty), c))
        if not valid:
            raise ValueError("No painted tiles were within world bounds.")
        await self.db.upsert_terrain_overrides(valid)
        self._terrain_version += 1
        return {
            "painted": len(valid),
            "terrain_version": self._terrain_version,
        }

    async def admin_spawn_shopkeeper(
        self,
        shop_id: str,
        shop_name: str,
        x: int,
        y: int,
        npc_name: str | None = None,
    ) -> dict[str, Any]:
        """Ensure a shop exists and spawn a stationary shopkeeper NPC bound to that shop_id."""
        sid = re.sub(r"[^a-z0-9_]+", "_", shop_id.strip().lower()).strip("_")
        if len(sid) < 2 or len(sid) > 48:
            raise ValueError("shop_id must be 2–48 lowercase letters, digits, or underscores.")
        sname = (shop_name or "").strip()[:64] or sid.replace("_", " ").title()
        if sid not in self.shops:
            self.shops[sid] = {"shop_id": sid, "name": sname, "stock": {}}
        else:
            self.shops[sid]["name"] = sname

        keeper_name = (npc_name or "").strip()[:64] or f"{sname} Keeper"
        spawn_res = self.admin_spawn_npc(
            x=x,
            y=y,
            name=keeper_name,
            visual_role="shopkeeper",
            color="#f59e0b",
            behavior="stationary",
            wander_radius=0,
            aggressive=False,
            combat_capable=False,
            max_hp=50,
            description=f"Proprietor of {sname} ({sid}).",
        )
        npc_id = str((spawn_res.get("npc") or {}).get("id") or "")
        await self.save_checkpoint()
        return {
            "spawned": True,
            "entity_id": npc_id,
            "name": keeper_name,
            "shop_id": sid,
            "shop_name": sname,
            "x": x,
            "y": y,
            "shops": self.shops,
        }

    async def get_max_snapshots(self) -> int:
        raw = await self.db.get_admin_setting("max_snapshots", "15")
        try:
            return max(1, min(100, int(raw)))
        except ValueError:
            return 15

    async def set_max_snapshots(self, max_snapshots: int) -> dict[str, Any]:
        clamped = max(1, min(100, int(max_snapshots)))
        await self.db.set_admin_setting("max_snapshots", str(clamped))
        pruned = self.db.prune_snapshots(self.config.resolved_snapshots_dir, clamped)
        return {
            "max_snapshots": clamped,
            "pruned": pruned,
            "snapshots": self.list_world_snapshots(),
        }

    async def create_world_snapshot(self, label: str = "snapshot") -> dict[str, Any]:
        """Flush current world state to SQLite, save a consistent online backup snapshot, and enforce retention cap."""
        await self.save_checkpoint()
        meta = await self.db.create_snapshot(self.config.resolved_snapshots_dir, label=label)
        max_keep = await self.get_max_snapshots()
        pruned = self.db.prune_snapshots(self.config.resolved_snapshots_dir, max_keep)
        self._record_event(
            event_type="admin_snapshot_created",
            summary=f"[Admin] Created world snapshot '{meta['filename']}' at tick {self.current_tick}.",
            payload={"snapshot": meta, "pruned_count": len(pruned), "observer_only": True},
        )
        return {**meta, "pruned": pruned, "max_snapshots": max_keep}

    def list_world_snapshots(self) -> list[dict[str, Any]]:
        return self.db.list_snapshots(self.config.resolved_snapshots_dir)

    async def reset_world(
        self,
        mode: str = "keep_world",
        backup_snapshot: bool = True,
    ) -> dict[str, Any]:
        """
        Reset simulation timeline to Day 1 / tick 0.
        - mode='keep_world': clears agents, memories, loot, events, and clock while keeping built structures,
          painted terrain, custom items/NPCs/resources, shops, sprites, and spawned NPCs.
        - mode='factory': resets the entire world back to the default starting map at Day 1.
        """
        if mode not in ("keep_world", "factory"):
            raise ValueError("mode must be 'keep_world' or 'factory'.")

        backup_meta: dict[str, Any] | None = None
        if backup_snapshot:
            backup_meta = await self.create_world_snapshot(label=f"pre_{mode}_reset")

        was_paused = self.meta.paused
        self.meta.paused = True
        try:
            if mode == "keep_world":
                await self.db.reset_simulation_keep_world()
            else:
                await self.db.factory_reset_world()
            await self._load_world_state_from_db(connected_entity_ids=set())
            self.meta.paused = False
            self._record_event(
                event_type="admin_world_reset",
                summary=(
                    f"[Admin] Started fresh Day 1 simulation ({'kept built world' if mode == 'keep_world' else 'factory default world'})."
                ),
                payload={"mode": mode, "observer_only": True},
            )
            await self.save_checkpoint()
        except Exception:
            self.meta.paused = was_paused
            raise

        return {
            "reset": True,
            "mode": mode,
            "tick": self.current_tick,
            "world_time": self.world_time.formatted,
            "terrain_version": self._terrain_version,
            "backup_snapshot": backup_meta,
        }

    async def restore_world_snapshot(self, filename: str) -> dict[str, Any]:
        """Restore a saved SQLite snapshot cleanly and reload all in-memory simulation state."""
        snapshots_dir = self.config.resolved_snapshots_dir.resolve()
        candidate = (snapshots_dir / filename).resolve()
        if candidate.parent != snapshots_dir or candidate.suffix != ".db" or not candidate.exists():
            raise FileNotFoundError(f"Snapshot '{filename}' not found.")

        connected_ids = {eid for eid, e in self.entities.items() if e.connected}
        was_paused = self.meta.paused
        self.meta.paused = True
        try:
            await self.db.restore_snapshot(candidate)
            await self._load_world_state_from_db(connected_entity_ids=connected_ids)
        except Exception:
            self.meta.paused = was_paused
            raise

        self._record_event(
            event_type="admin_snapshot_restored",
            summary=f"[Admin] Restored world snapshot '{filename}' (tick {self.current_tick}).",
            payload={"filename": filename, "restored_tick": self.current_tick, "observer_only": True},
        )
        await self.save_checkpoint()
        return {
            "restored": True,
            "filename": filename,
            "tick": self.current_tick,
            "world_time": self.world_time.formatted,
        }

    async def start_loop(self) -> None:
        if self._running:
            return
        self._running = True
        self._loop_task = asyncio.create_task(self._run_loop(), name="world_tick_loop")

    async def stop_loop(self) -> None:
        self._running = False
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None

    async def _run_loop(self) -> None:
        tick_seconds = self.config.tick_duration_ms / 1000.0
        loop = asyncio.get_running_loop()
        next_tick_at = loop.time() + tick_seconds
        while self._running:
            now = loop.time()
            sleep_for = next_tick_at - now
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)
            await self.step_tick()
            next_tick_at += tick_seconds
            if loop.time() - next_tick_at > tick_seconds * 3:
                next_tick_at = loop.time() + tick_seconds

    async def save_checkpoint(self) -> None:
        await self.flush_dirty_wishlist()
        all_skills: list[PersistedSkill] = []
        all_items: list[PersistedItem] = []
        all_stats: list[PersistedStat] = []
        for ent in self.entities.values():
            if ent.is_inhabitant:
                all_skills.extend(ent.skills.to_persisted(ent.id))
                all_items.extend(ent.inv.to_persisted(ent.id))
                for skey, sval in self.inhabitant_stats.get(ent.id, {}).items():
                    all_stats.append(PersistedStat(entity_id=ent.id, stat_key=skey, value=sval))

        all_resources = [
            PersistedResourceState(
                object_id=r.object_id,
                depleted=r.depleted,
                respawn_at_tick=r.respawn_at_tick,
            )
            for r in self.resource_states.values()
        ]
        all_loot = [loot.to_persisted() for loot in self.ground_loot.values()]

        saved = await self.db.save_checkpoint(
            self.meta,
            [e.to_persisted() for e in self.entities.values()],
            self._pending_db_events,
            skills=all_skills,
            items=all_items,
            resources=all_resources,
            ground_loot=all_loot,
            stats=all_stats,
            planted_trees=[pt.to_persisted() for pt in self.planted_trees.values()],
            structures=[st.to_persisted() for st in self.structures.values()],
            settlements=[sm.to_persisted() for sm in self.settlements.values()],
            market_orders=[mo.to_persisted() for mo in self.market_orders.values()],
            world_notes=[wn.to_persisted() for wn in self.world_notes.values()],
        )
        if saved:
            self._pending_db_events.clear()

    def _record_event(
        self,
        event_type: str,
        summary: str,
        actor_id: str | None = None,
        x: int | None = None,
        y: int | None = None,
        payload: dict[str, Any] | None = None,
    ) -> WorldEventView:
        now_utc = datetime.now(timezone.utc).isoformat()
        p_event = PersistedEvent(
            tick=self.current_tick,
            event_type=event_type,
            actor_id=actor_id,
            x=x,
            y=y,
            summary=summary,
            payload=payload or {},
            wall_clock_utc=now_utc,
        )
        self._pending_db_events.append(p_event)
        view = WorldEventView(
            tick=self.current_tick,
            event_type=event_type,
            actor_id=actor_id,
            x=x,
            y=y,
            summary=summary,
            payload=payload or {},
        )
        self._tick_events.append(view)
        self.recent_events.append(view)
        return view

    def _update_processing_tiers(self) -> None:
        connected_players = [
            e for e in self.entities.values() if e.kind == "player" and e.connected
        ]
        if not connected_players:
            for e in self.entities.values():
                e.processing_tier = "distant"
            return

        for e in self.entities.values():
            min_dist = min(
                self.world_map.chebyshev_distance(e.x, e.y, p.x, p.y)
                for p in connected_players
            )
            if min_dist <= self.config.visible_radius:
                e.processing_tier = "visible"
            elif min_dist <= self.config.nearby_radius:
                e.processing_tier = "nearby"
            else:
                e.processing_tier = "distant"

    def _object_view(self, obj_id: str) -> WorldObjectView:
        obj = self.world_map.objects[obj_id]
        rstate = self.resource_states.get(obj_id)
        rdef = self.resource_types.get(obj.kind)
        adef = self.asset_types.get(obj.kind)
        pt = self.planted_trees.get(obj_id)
        st = self.structures.get(obj_id)
        bp = self.blueprint_registry.get(st.blueprint_id) if st is not None else None
        if pt is not None:
            available = pt.stage == "mature" and pt.remaining_yield > 0
            name = obj.name
        elif st is not None:
            available = st.state == "complete"
            name = obj.name
        else:
            available = not (rstate.depleted if rstate else False)
            name = rdef.depleted_name if (not available and rdef) else obj.name
        return WorldObjectView(
            id=obj.id,
            kind=obj.kind,
            name=name,
            x=obj.x,
            y=obj.y,
            width=obj.width,
            height=obj.height,
            blocks_movement=obj.blocks_movement,
            interact_range=obj.interact_range,
            tags=list(obj.tags),
            description=obj.description,
            available=available,
            resource_skill=rdef.skill if rdef else None,
            asset_category="structure" if st is not None else (adef.asset_category if adef else None),
            color=(bp.color if bp is not None else (adef.color if adef else None)),
            req_level=rdef.req_level if rdef else (bp.req_level if bp else None),
            permanent=("temporary" not in obj.tags and pt is None and st is None),
            planted_stage=pt.stage if pt is not None else None,
            owner_id=(st.owner_id if st is not None else (pt.owner_id if pt is not None else None)),
            remaining_yield=pt.remaining_yield if pt is not None else None,
            health_checked=pt.health_checked if pt is not None else None,
            blueprint_id=st.blueprint_id if st is not None else None,
            structure_state=st.state if st is not None else None,
            structure_hp=st.hp if st is not None else None,
            structure_max_hp=st.max_hp if st is not None else None,
            work_done=st.work_done if st is not None else None,
            work_required=st.work_required if st is not None else None,
            co_owners=list(st.co_owners) if st is not None else [],
            settlement_name=(
                self._settlement_for_hall(st.id).name  # type: ignore[union-attr]
                if (st is not None and self._settlement_for_hall(st.id) is not None)
                else None
            ),
        )

    def build_chunk_payload(self, cx: int, cy: int) -> ChunkPayload | None:
        """Build a serialized ChunkPayload for (cx, cy), or None if out of bounds."""
        chunk = self.world_map.get_chunk(cx, cy)
        if chunk is None:
            return None
        objs = [
            self._object_view(obj.id)
            for obj in self.world_map.objects_in_chunk(cx, cy)
        ]
        return ChunkPayload(
            cx=chunk.cx,
            cy=chunk.cy,
            size=chunk.size,
            version=chunk.version,
            terrain_rows=chunk.terrain_rows(),
            objects=objs,
        )

    def build_chunks_for_viewer(self, viewer_entity_id: str, radius_chunks: int = 2) -> list[ChunkPayload]:
        """Return chunks in a (2*radius+1)x(2*radius+1) grid around the viewer."""
        viewer = self.entities[viewer_entity_id]
        cs = self.world_map.chunk_size
        vcx, vcy = viewer.x // cs, viewer.y // cs
        payloads: list[ChunkPayload] = []
        for cy in range(max(0, vcy - radius_chunks), min(self.world_map.chunks_y, vcy + radius_chunks + 1)):
            for cx in range(max(0, vcx - radius_chunks), min(self.world_map.chunks_x, vcx + radius_chunks + 1)):
                cp = self.build_chunk_payload(cx, cy)
                if cp is not None:
                    payloads.append(cp)
        return payloads

    # ------------------------------------------------------------------
    # Strictly Scoped Views: Player (§11.3) vs. Isolated Observer (§11.2)
    # ------------------------------------------------------------------
    def build_world_init(self, viewer_entity_id: str) -> WorldInitPayload:
        viewer = self.entities[viewer_entity_id]
        chunked = self.world_map.is_chunked_world
        visible_entities = [
            e.to_public_view(self.current_tick)
            for e in self.entities.values()
            if (e.is_present_in_world or e.id == viewer_entity_id)
            and e.is_alive
            and self.world_map.chebyshev_distance(viewer.x, viewer.y, e.x, e.y)
            <= self.config.visible_radius
        ]
        visible_loot = [
            loot.to_view(viewer_entity_id, self.current_tick, self.items)
            for loot in self.ground_loot.values()
            if self.world_map.chebyshev_distance(viewer.x, viewer.y, loot.x, loot.y)
            <= self.config.visible_radius
        ]
        initial_chunks = self.build_chunks_for_viewer(viewer_entity_id, radius_chunks=2)
        if chunked:
            # Objects are delivered inside each ChunkPayload; also expose them in `objects` for initial render
            seen_oids: set[str] = set()
            init_objects: list[WorldObjectView] = []
            for cp in initial_chunks:
                for ov in cp.objects:
                    if ov.id not in seen_oids:
                        seen_oids.add(ov.id)
                        init_objects.append(ov)
            terrain_rows: list[str] = []
        else:
            init_objects = [self._object_view(oid) for oid in self.world_map.objects]
            terrain_rows = self.world_map.terrain_rows

        return WorldInitPayload(
            protocol_version=4,
            self_entity_id=viewer_entity_id,
            tick=self.current_tick,
            tick_duration_ms=self.config.tick_duration_ms,
            world_time=self.world_time,
            region_id=self.world_map.region_id,
            region_name=self.world_map.region_name,
            width=self.world_map.width,
            height=self.world_map.height,
            chunk_size=self.world_map.chunk_size,
            chunks_x=self.world_map.chunks_x,
            chunks_y=self.world_map.chunks_y,
            chunked=chunked,
            tile_legend=self.world_map.raw_tile_legend,
            terrain_rows=terrain_rows,
            initial_chunks=initial_chunks,
            security_zones=self.world_map.security_zone_views(),
            named_areas=self.named_areas_list(),
            item_catalog=self.items.raw_items,
            sprite_catalog=self.sprite_catalog,
            structure_catalog=self.blueprint_registry.raw_blueprints,
            recipe_catalog=self.recipes.raw_recipes,
            shops=self.shops,
            objects=init_objects,
            entities=visible_entities,
            ground_loot=visible_loot,
            self_state=viewer.to_self_state(
                self.items,
                self.world_map,
                self.current_tick,
                self.config.bank_combat_cooldown_ticks,
                pending_trades=self.pending_trades_for(viewer.id),
            ),
        )

    def build_tick_delta(
        self, viewer_entity_id: str, tick_events: list[WorldEventView]
    ) -> TickDeltaPayload:
        viewer = self.entities[viewer_entity_id]
        visible_entities = [
            e.to_public_view(self.current_tick)
            for e in self.entities.values()
            if (e.is_present_in_world or e.id == viewer_entity_id)
            and e.is_alive
            and self.world_map.chebyshev_distance(viewer.x, viewer.y, e.x, e.y)
            <= self.config.visible_radius
        ]
        visible_loot = [
            loot.to_view(viewer_entity_id, self.current_tick, self.items)
            for loot in self.ground_loot.values()
            if self.world_map.chebyshev_distance(viewer.x, viewer.y, loot.x, loot.y)
            <= self.config.visible_radius
        ]
        obj_deltas: list[ObjectStateDelta] = []
        for oid in self._dirty_object_ids:
            obj = self.world_map.objects.get(oid)
            if obj is None:
                continue
            if self.world_map.chebyshev_distance(viewer.x, viewer.y, obj.x, obj.y) > self.config.visible_radius + 32:
                continue
            ov = self._object_view(oid)
            obj_deltas.append(
                ObjectStateDelta(
                    id=oid,
                    name=ov.name,
                    available=ov.available,
                    planted_stage=ov.planted_stage,
                    structure_state=ov.structure_state,
                    structure_hp=ov.structure_hp,
                )
            )
        for oid in self._removed_object_ids:
            obj_deltas.append(ObjectStateDelta(id=oid, name="", available=False, removed=True))

        # Strictly exclude Observer/Admin-only events and enforce local/private speech ranges (§11.3)
        scoped_events: list[WorldEventView] = []
        for ev in tick_events:
            if ev.event_type.startswith("admin_") or bool(ev.payload.get("observer_only", False)):
                continue
            participants = ev.payload.get("private_participants")
            if isinstance(participants, list):
                if viewer_entity_id not in participants:
                    continue
                scoped_events.append(ev)
                continue
            if ev.x is None or ev.y is None:
                continue
            max_range = int(ev.payload.get("hear_range", self.config.visible_radius))
            if self.world_map.chebyshev_distance(viewer.x, viewer.y, ev.x, ev.y) <= max_range:
                scoped_events.append(ev)

        return TickDeltaPayload(
            tick=self.current_tick,
            world_time=self.world_time,
            entities=visible_entities,
            object_states=obj_deltas,
            ground_loot=visible_loot,
            self_state=viewer.to_self_state(
                self.items,
                self.world_map,
                self.current_tick,
                self.config.bank_combat_cooldown_ticks,
                pending_trades=self.pending_trades_for(viewer.id),
            ),
            events=scoped_events,
        )

    def build_observer_snapshot(
        self, connected_clients: int, include_terrain: bool | None = None
    ) -> ObserverSnapshotPayload:
        chunked = self.world_map.is_chunked_world
        send_terrain = (not chunked) if include_terrain is None else include_terrain
        return ObserverSnapshotPayload(
            tick=self.current_tick,
            tick_duration_ms=self.config.tick_duration_ms,
            paused=self.meta.paused,
            time_scale=self.meta.time_scale,
            world_time=self.world_time,
            region_id=self.world_map.region_id,
            region_name=self.world_map.region_name,
            width=self.world_map.width,
            height=self.world_map.height,
            chunk_size=self.world_map.chunk_size,
            chunks_x=self.world_map.chunks_x,
            chunks_y=self.world_map.chunks_y,
            chunked=chunked,
            terrain_version=self._terrain_version,
            terrain_rows=self.world_map.terrain_rows if send_terrain else [],
            security_zones=self.world_map.security_zone_views(),
            named_areas=self.named_areas_list(),
            item_catalog=self.items.raw_items,
            asset_catalog=self.asset_types.raw_assets,
            npc_catalog=self.npc_types.raw_npc_types,
            npc_templates=sorted(self.npc_types.npc_types.keys()),
            sprite_catalog=self.sprite_catalog,
            shops=self.shops,
            notice_motd=self.notice_motd,
            world_wishlist=self.wishlist_view(),
            settlements=[sm.to_view_dict() for sm in self.settlements.values()],
            structure_catalog=self.blueprint_registry.raw_blueprints,
            recipe_catalog=self.recipes.raw_recipes,
            market_orders=[mo.to_view_dict(self.items, self.current_tick) for mo in self.market_orders.values()],
            world_notes=[wn.to_view_dict() for wn in self.world_notes.values()],
            economy_metrics=self.build_economy_metrics(),
            objects=[self._object_view(oid) for oid in self.world_map.objects],
            entities=[
                e.to_observer_view(self.current_tick, self.config.bank_combat_cooldown_ticks)
                for e in self.entities.values()
                if e.is_alive
            ],
            ground_loot=[
                loot.to_observer_view(self.current_tick, self.items)
                for loot in self.ground_loot.values()
            ],
            chronicle=self.build_chronicle(),
            qc_tracked_items=list(self.qc_tracked_items.values()),
            active_trades=[
                t.to_view(self.current_tick, self.items)
                for t in self.pending_trades.values()
                if t.expires_at_tick > self.current_tick
            ],
            agent_metrics=(
                self._agent_metrics_provider() if self._agent_metrics_provider is not None else {}
            ),
            recent_events=list(self.recent_events)[-40:],
            connected_clients=connected_clients,
        )
