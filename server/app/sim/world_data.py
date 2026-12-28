from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


ASSET_CATEGORIES: tuple[str, ...] = ("tree", "ore", "fishing", "structure")

DEFAULT_ASSET_COLORS: dict[str, str] = {
    "tree": "#1e5428",
    "oak_tree": "#143d1d",
    "copper_rock": "#d97742",
    "tin_rock": "#cbd5e1",
    "fishing_spot": "#38bdf8",
    "bank_chest": "#eab308",
    "anvil": "#94a3b8",
    "furnace": "#ef4444",
    "signpost": "#e6c57f",
    "lantern": "#fef08a",
    "notice_board": "#fcd34d",
    "shrine": "#b794f4",
    "shop_counter": "#d97706",
}

DEFAULT_NPC_COLORS: dict[str, str] = {
    "cow": "#a16207",
    "goblin": "#84cc16",
    "guard": "#94a3b8",
    "shopkeeper": "#f59e0b",
}

BASE_STRUCTURE_ASSETS: dict[str, dict[str, Any]] = {
    "bank_chest": {
        "name": "Bank Chest",
        "asset_category": "structure",
        "color": "#eab308",
        "blocks_movement": True,
        "interact_range": 1,
        "description": "A reinforced community vault chest.",
        "interact_message": "The heavy chest latch clicks open.",
    },
    "anvil": {
        "name": "Anvil",
        "asset_category": "structure",
        "color": "#94a3b8",
        "blocks_movement": True,
        "interact_range": 1,
        "description": "A heavy blacksmithing anvil.",
        "interact_message": "The iron anvil rings faintly when tapped.",
    },
    "furnace": {
        "name": "Furnace",
        "asset_category": "structure",
        "color": "#ef4444",
        "blocks_movement": True,
        "interact_range": 1,
        "description": "A glowing stone smelting furnace.",
        "interact_message": "Warm embers glow inside the stone furnace.",
    },
    "signpost": {
        "name": "Wooden Signpost",
        "asset_category": "structure",
        "color": "#e6c57f",
        "blocks_movement": True,
        "interact_range": 1,
        "description": "A weathered wooden trail signpost.",
        "interact_message": "The weathered boards point toward Ashbrook's roads.",
    },
    "lantern": {
        "name": "Village Lantern",
        "asset_category": "structure",
        "color": "#fef08a",
        "blocks_movement": True,
        "interact_range": 1,
        "description": "A warm iron street lantern.",
        "interact_message": "A steady amber flame burns inside the glass housing.",
    },
    "notice_board": {
        "name": "Village Notice Board",
        "asset_category": "structure",
        "color": "#fcd34d",
        "blocks_movement": True,
        "interact_range": 1,
        "description": "Chalked village tallies and notes.",
        "interact_message": "",
    },
    "shrine": {
        "name": "Shrine of the Oath",
        "asset_category": "structure",
        "color": "#b794f4",
        "blocks_movement": True,
        "interact_range": 1,
        "description": "An ancient stone sanctuary shrine.",
        "interact_message": "You rest your hand on the cool stone of the shrine.",
    },
    "shop_counter": {
        "name": "Shop Counter",
        "asset_category": "structure",
        "color": "#d97706",
        "blocks_movement": True,
        "interact_range": 1,
        "description": "A sturdy merchant trading counter.",
        "interact_message": "Goods and ledger sheets line the polished timber counter.",
    },
    "sawmill_bench": {
        "name": "Sawmill Bench",
        "asset_category": "structure",
        "color": "#b45309",
        "blocks_movement": True,
        "interact_range": 1,
        "description": "A sturdy timber bench for sawing logs into planks.",
        "interact_message": "Use 'saw_plank' with a saw and logs to mill planks.",
    },
}

BASE_RESOURCE_META: dict[str, dict[str, Any]] = {
    "tree": {
        "name": "Pine Tree",
        "asset_category": "tree",
        "color": "#1e5428",
        "blocks_movement": True,
        "interact_range": 1,
        "description": "A tall pine tree ready for chopping.",
    },
    "oak_tree": {
        "name": "Oak Tree",
        "asset_category": "tree",
        "color": "#143d1d",
        "blocks_movement": True,
        "interact_range": 1,
        "description": "A sturdy oak tree requiring Woodcutting 15.",
    },
    "copper_rock": {
        "name": "Copper Vein",
        "asset_category": "ore",
        "color": "#d97742",
        "blocks_movement": True,
        "interact_range": 1,
        "description": "Stone streaked with raw copper ore.",
    },
    "tin_rock": {
        "name": "Tin Vein",
        "asset_category": "ore",
        "color": "#cbd5e1",
        "blocks_movement": True,
        "interact_range": 1,
        "description": "Pale rock laced with tin ore.",
    },
    "fishing_spot": {
        "name": "Fishing Spot",
        "asset_category": "fishing",
        "color": "#38bdf8",
        "blocks_movement": False,
        "interact_range": 1,
        "description": "Rippling water teeming with river shrimp.",
    },
}


@dataclass(frozen=True)
class ResourceYieldEntry:
    item_id: str
    req_level: int = 1
    xp: int = 15
    weight: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "req_level": self.req_level,
            "xp": self.xp,
            "weight": self.weight,
        }


@dataclass(frozen=True)
class ResourceTypeDef:
    object_kind: str
    skill: str
    req_level: int
    tool_tag: str
    yield_item: str
    xp: int
    cycle_ticks: int
    base_success: float
    level_bonus_per_lvl: float
    deplete_chance: float
    respawn_ticks: int
    depleted_name: str
    seed_item_id: str = ""
    seed_drop_chance: float = 0.0
    yields: tuple[ResourceYieldEntry, ...] = ()
    consume_item: str = ""
    consume_qty: int = 1

    def effective_yields(self) -> tuple[ResourceYieldEntry, ...]:
        if self.yields:
            return self.yields
        if self.yield_item:
            return (
                ResourceYieldEntry(
                    item_id=self.yield_item,
                    req_level=self.req_level,
                    xp=self.xp,
                    weight=1.0,
                ),
            )
        return ()


@dataclass(frozen=True)
class AssetTypeDef:
    kind: str
    name: str
    asset_category: str = "structure"  # 'tree' | 'ore' | 'fishing' | 'structure'
    color: str = "#d9a441"
    blocks_movement: bool = True
    interact_range: int = 1
    description: str = ""
    interact_message: str = ""
    # Gatherable resource fields (None/empty when decorative or non-gatherable structure)
    skill: str | None = None
    req_level: int = 1
    tool_tag: str = ""
    yield_item: str = ""
    xp: int = 0
    cycle_ticks: int = 3
    base_success: float = 0.45
    level_bonus_per_lvl: float = 0.012
    deplete_chance: float = 0.35
    respawn_ticks: int = 25
    depleted_name: str = ""
    # Rare seed drop from natural nodes (Farming Stage 4B, editable via Asset Forge)
    seed_item_id: str = ""
    seed_drop_chance: float = 0.0
    # Multi-yield table (e.g. Raw Trout L20 + Raw Salmon L30) & consumable bait (e.g. Feather, Fishing bait)
    yields: tuple[ResourceYieldEntry, ...] = ()
    consume_item: str = ""
    consume_qty: int = 1

    @property
    def is_gatherable(self) -> bool:
        return bool(self.skill and (self.yield_item or self.yields))

    def to_resource_type_def(self) -> ResourceTypeDef | None:
        if not self.is_gatherable or not self.skill:
            return None
        primary_item = self.yield_item or (self.yields[0].item_id if self.yields else "")
        return ResourceTypeDef(
            object_kind=self.kind,
            skill=self.skill,
            req_level=self.req_level,
            tool_tag=self.tool_tag,
            yield_item=primary_item,
            xp=self.xp,
            cycle_ticks=self.cycle_ticks,
            base_success=self.base_success,
            level_bonus_per_lvl=self.level_bonus_per_lvl,
            deplete_chance=self.deplete_chance,
            respawn_ticks=self.respawn_ticks,
            depleted_name=self.depleted_name or f"Depleted {self.name}",
            seed_item_id=self.seed_item_id,
            seed_drop_chance=self.seed_drop_chance,
            yields=self.yields,
            consume_item=self.consume_item,
            consume_qty=self.consume_qty,
        )

    def to_dict(self, *, is_custom: bool = False) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "name": self.name,
            "asset_category": self.asset_category,
            "color": self.color,
            "blocks_movement": self.blocks_movement,
            "interact_range": self.interact_range,
            "description": self.description,
            "interact_message": self.interact_message,
            "skill": self.skill,
            "req_level": self.req_level,
            "tool_tag": self.tool_tag,
            "yield_item": self.yield_item,
            "xp": self.xp,
            "cycle_ticks": self.cycle_ticks,
            "base_success": self.base_success,
            "level_bonus_per_lvl": self.level_bonus_per_lvl,
            "deplete_chance": self.deplete_chance,
            "respawn_ticks": self.respawn_ticks,
            "depleted_name": self.depleted_name,
            "seed_item_id": self.seed_item_id,
            "seed_drop_chance": self.seed_drop_chance,
            "yields": [y.to_dict() for y in self.yields],
            "consume_item": self.consume_item,
            "consume_qty": self.consume_qty,
            "is_gatherable": self.is_gatherable,
            "is_custom": is_custom,
        }


class AssetTypeRegistry:
    """Editable catalog of all world asset types (trees, ores, fishing spots, structures)."""

    def __init__(
        self,
        assets: dict[str, AssetTypeDef],
        raw_assets: dict[str, dict[str, Any]],
    ) -> None:
        self.assets = assets
        self.raw_assets = raw_assets
        self._base_assets: dict[str, AssetTypeDef] = dict(assets)
        self._base_raw_assets: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in raw_assets.items()
        }

    @staticmethod
    def _infer_category(kind: str, skill: str | None) -> str:
        if skill == "woodcutting" or "tree" in kind:
            return "tree"
        if skill == "mining" or "rock" in kind or "ore" in kind or "vein" in kind:
            return "ore"
        if skill == "fishing" or "fish" in kind:
            return "fishing"
        return "structure"

    @classmethod
    def _build_asset_def(cls, kind: str, info: dict[str, Any]) -> AssetTypeDef:
        skill_raw = info.get("skill")
        skill = str(skill_raw).strip().lower() if skill_raw else None
        if skill == "":
            skill = None
        cat_raw = str(info.get("asset_category") or "").strip().lower()
        cat = cat_raw if cat_raw in ASSET_CATEGORIES else cls._infer_category(kind, skill)

        default_color = DEFAULT_ASSET_COLORS.get(
            kind,
            {
                "tree": "#2d6a4f",
                "ore": "#9ca3af",
                "fishing": "#38bdf8",
                "structure": "#d9a441",
            }.get(cat, "#d9a441"),
        )
        color = str(info.get("color") or default_color).strip() or default_color
        default_blocks = cat != "fishing"
        blocks = bool(info.get("blocks_movement", default_blocks))
        default_tool = {
            "woodcutting": "axe",
            "mining": "pickaxe",
            "fishing": "fishing_net",
        }.get(skill or "", "")
        tool_tag = str(info.get("tool_tag") if info.get("tool_tag") is not None else default_tool).strip().lower().replace(" ", "_")
        name = str(info.get("name") or kind.replace("_", " ").title()).strip()
        default_depleted = (
            f"{name} Stump"
            if cat == "tree"
            else ("Calm Water" if cat == "fishing" else f"Depleted {name}")
        )

        parsed_yields: list[ResourceYieldEntry] = []
        raw_yields = info.get("yields")
        if isinstance(raw_yields, list):
            for entry in raw_yields:
                if not isinstance(entry, dict):
                    continue
                yid = str(entry.get("item_id") or "").strip().lower()
                if not yid:
                    continue
                parsed_yields.append(
                    ResourceYieldEntry(
                        item_id=yid,
                        req_level=max(1, min(99, int(entry.get("req_level", info.get("req_level", 1))))),
                        xp=max(0, int(entry.get("xp", info.get("xp", 15)))),
                        weight=max(0.05, min(100.0, float(entry.get("weight", 1.0)))),
                    )
                )

        primary_yield = str(info.get("yield_item", "")).strip().lower()
        if not primary_yield and parsed_yields:
            primary_yield = parsed_yields[0].item_id
        base_req_level = max(1, min(99, int(info.get("req_level", 1))))
        if parsed_yields:
            base_req_level = min(base_req_level, min(y.req_level for y in parsed_yields))

        consume_item = str(info.get("consume_item") or "").strip().lower()
        consume_qty = max(1, min(100, int(info.get("consume_qty", 1) or 1))) if consume_item else 1

        return AssetTypeDef(
            kind=kind,
            name=name,
            asset_category=cat,
            color=color,
            blocks_movement=blocks,
            interact_range=max(1, min(5, int(info.get("interact_range", 1)))),
            description=str(info.get("description", "")).strip(),
            interact_message=str(info.get("interact_message", "")).strip(),
            skill=skill,
            req_level=base_req_level,
            tool_tag=tool_tag,
            yield_item=primary_yield,
            xp=max(0, int(info.get("xp", 0))),
            cycle_ticks=max(1, min(20, int(info.get("cycle_ticks", 3)))),
            base_success=max(0.05, min(1.0, float(info.get("base_success", 0.45)))),
            level_bonus_per_lvl=max(0.0, min(0.1, float(info.get("level_bonus_per_lvl", 0.012)))),
            deplete_chance=max(0.0, min(1.0, float(info.get("deplete_chance", 0.35)))),
            respawn_ticks=max(1, min(10000, int(info.get("respawn_ticks", 25)))),
            depleted_name=str(info.get("depleted_name") or default_depleted).strip()
            if skill
            else "",
            seed_item_id=str(info.get("seed_item_id") or "").strip().lower(),
            seed_drop_chance=max(0.0, min(1.0, float(info.get("seed_drop_chance", 0.0)))),
            yields=tuple(parsed_yields),
            consume_item=consume_item,
            consume_qty=consume_qty,
        )

    @classmethod
    def from_json_file(cls, path: Path) -> AssetTypeRegistry:
        data = json.loads(path.read_text(encoding="utf-8"))
        assets: dict[str, AssetTypeDef] = {}
        raw_assets: dict[str, dict[str, Any]] = {}

        for kind, info in data.get("resource_types", {}).items():
            merged = dict(BASE_RESOURCE_META.get(str(kind), {}))
            merged.update(info)
            adef = cls._build_asset_def(str(kind), merged)
            assets[adef.kind] = adef
            raw_assets[adef.kind] = adef.to_dict(is_custom=False)

        for kind, info in BASE_STRUCTURE_ASSETS.items():
            if kind not in assets:
                adef = cls._build_asset_def(kind, info)
                assets[adef.kind] = adef
                raw_assets[adef.kind] = adef.to_dict(is_custom=False)

        return cls(assets, raw_assets)

    def get(self, kind: str) -> AssetTypeDef | None:
        return self.assets.get(kind)

    def is_base_asset(self, kind: str) -> bool:
        return kind in self._base_assets

    def upsert_asset(self, kind: str, info: dict[str, Any]) -> AssetTypeDef:
        adef = self._build_asset_def(kind, info)
        self.assets[kind] = adef
        self.raw_assets[kind] = adef.to_dict(is_custom=not self.is_base_asset(kind))
        return adef

    def remove_asset(self, kind: str) -> bool:
        if kind not in self.assets:
            return False
        self.assets.pop(kind, None)
        self.raw_assets.pop(kind, None)
        return True

    def reset_to_base_assets(self) -> None:
        self.assets = dict(self._base_assets)
        self.raw_assets = {k: dict(v) for k, v in self._base_raw_assets.items()}

    def resource_types_dict(self) -> dict[str, ResourceTypeDef]:
        out: dict[str, ResourceTypeDef] = {}
        for kind, adef in self.assets.items():
            rdef = adef.to_resource_type_def()
            if rdef is not None:
                out[kind] = rdef
        return out


@dataclass(frozen=True)
class DropEntry:
    item_id: str
    min_qty: int
    max_qty: int
    chance: float


@dataclass(frozen=True)
class NpcSpawnDef:
    id: str
    template: str
    name: str
    x: int
    y: int
    behavior: str  # 'wander' | 'patrol' | 'stationary'
    wander_radius: int = 3
    patrol_points: tuple[tuple[int, int], ...] = ()
    aggressive: bool = False
    aggro_radius: int = 3
    combat_capable: bool = True
    max_hp: int = 8
    attack_lvl: int = 1
    defense_lvl: int = 1
    max_hit: int = 1
    attack_speed_ticks: int = 4
    respawn_ticks: int = 30
    description: str = ""
    drops: tuple[DropEntry, ...] = field(default_factory=tuple)
    visual_role: str = ""
    color: str | None = None


@dataclass(frozen=True)
class NpcTypeDef:
    type_id: str
    name: str
    visual_role: str = "goblin"
    color: str = "#84cc16"
    behavior: str = "wander"
    wander_radius: int = 3
    aggressive: bool = False
    aggro_radius: int = 3
    combat_capable: bool = True
    max_hp: int = 10
    attack_lvl: int = 1
    defense_lvl: int = 1
    max_hit: int = 1
    attack_speed_ticks: int = 4
    respawn_ticks: int = 30
    description: str = ""
    drops: tuple[DropEntry, ...] = field(default_factory=tuple)

    @property
    def combat_level(self) -> int:
        if not self.combat_capable:
            return 0
        return max(1, round((self.attack_lvl + self.defense_lvl + self.max_hp * 0.4) / 2.2))

    def to_dict(self, *, is_custom: bool = False) -> dict[str, Any]:
        return {
            "type_id": self.type_id,
            "name": self.name,
            "visual_role": self.visual_role,
            "color": self.color,
            "behavior": self.behavior,
            "wander_radius": self.wander_radius,
            "aggressive": self.aggressive,
            "aggro_radius": self.aggro_radius,
            "combat_capable": self.combat_capable,
            "max_hp": self.max_hp,
            "attack_lvl": self.attack_lvl,
            "defense_lvl": self.defense_lvl,
            "max_hit": self.max_hit,
            "attack_speed_ticks": self.attack_speed_ticks,
            "respawn_ticks": self.respawn_ticks,
            "combat_level": self.combat_level,
            "description": self.description,
            "drops": [
                {
                    "item_id": d.item_id,
                    "min_qty": d.min_qty,
                    "max_qty": d.max_qty,
                    "chance": d.chance,
                }
                for d in self.drops
            ],
            "is_custom": is_custom,
        }


class NpcTypeRegistry:
    """Editable library of reusable NPC types with stats, appearance, and drop tables."""

    def __init__(
        self,
        npc_types: dict[str, NpcTypeDef],
        raw_npc_types: dict[str, dict[str, Any]],
    ) -> None:
        self.npc_types = npc_types
        self.raw_npc_types = raw_npc_types
        self._base_npc_types: dict[str, NpcTypeDef] = dict(npc_types)
        self._base_raw_npc_types: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in raw_npc_types.items()
        }

    @staticmethod
    def _build_npc_type_def(type_id: str, info: dict[str, Any]) -> NpcTypeDef:
        raw_role = str(info.get("visual_role") or type_id).strip().lower()
        if not raw_role or raw_role == "inhabitant":
            raw_role = "beast"
        color = str(
            info.get("color") or DEFAULT_NPC_COLORS.get(raw_role, "#f97316")
        ).strip() or "#f97316"
        behavior = str(info.get("behavior") or "wander").strip().lower()
        if behavior not in ("wander", "patrol", "stationary"):
            behavior = "wander"
        drops_list: list[DropEntry] = []
        for d in info.get("drops", []) or []:
            iid = str(d.get("item_id", "")).strip()
            if not iid:
                continue
            min_q = max(1, int(d.get("min_qty", 1)))
            max_q = max(min_q, int(d.get("max_qty", min_q)))
            chance = max(0.0, min(1.0, float(d.get("chance", 1.0))))
            drops_list.append(DropEntry(item_id=iid, min_qty=min_q, max_qty=max_q, chance=chance))
        return NpcTypeDef(
            type_id=type_id,
            name=str(info.get("name") or type_id.replace("_", " ").title()).strip(),
            visual_role=raw_role,
            color=color,
            behavior=behavior,
            wander_radius=max(0, min(15, int(info.get("wander_radius", 3)))),
            aggressive=bool(info.get("aggressive", False)),
            aggro_radius=max(1, min(15, int(info.get("aggro_radius", 3)))),
            combat_capable=bool(info.get("combat_capable", True)),
            max_hp=max(1, min(10000, int(info.get("max_hp", 10)))),
            attack_lvl=max(1, min(99, int(info.get("attack_lvl", 1)))),
            defense_lvl=max(1, min(99, int(info.get("defense_lvl", 1)))),
            max_hit=max(1, min(500, int(info.get("max_hit", 1)))),
            attack_speed_ticks=max(1, min(30, int(info.get("attack_speed_ticks", 4)))),
            respawn_ticks=max(0, min(10000, int(info.get("respawn_ticks", 30)))),
            description=str(info.get("description", "")).strip(),
            drops=tuple(drops_list),
        )

    @classmethod
    def from_npc_spawns(cls, spawns: list[NpcSpawnDef]) -> NpcTypeRegistry:
        npc_types: dict[str, NpcTypeDef] = {}
        raw_npc_types: dict[str, dict[str, Any]] = {}
        for ndef in spawns:
            tid = ndef.template
            if tid in npc_types:
                continue
            tdef = NpcTypeDef(
                type_id=tid,
                name=ndef.name,
                visual_role=ndef.visual_role or tid,
                color=ndef.color or DEFAULT_NPC_COLORS.get(tid, "#f97316"),
                behavior=ndef.behavior,
                wander_radius=ndef.wander_radius,
                aggressive=ndef.aggressive,
                aggro_radius=ndef.aggro_radius,
                combat_capable=ndef.combat_capable,
                max_hp=ndef.max_hp,
                attack_lvl=ndef.attack_lvl,
                defense_lvl=ndef.defense_lvl,
                max_hit=ndef.max_hit,
                attack_speed_ticks=ndef.attack_speed_ticks,
                respawn_ticks=ndef.respawn_ticks,
                description=ndef.description,
                drops=ndef.drops,
            )
            npc_types[tid] = tdef
            raw_npc_types[tid] = tdef.to_dict(is_custom=False)
        return cls(npc_types, raw_npc_types)

    def get(self, type_id: str) -> NpcTypeDef | None:
        return self.npc_types.get(type_id)

    def is_base_npc_type(self, type_id: str) -> bool:
        return type_id in self._base_npc_types

    def upsert_npc_type(self, type_id: str, info: dict[str, Any]) -> NpcTypeDef:
        tdef = self._build_npc_type_def(type_id, info)
        self.npc_types[type_id] = tdef
        self.raw_npc_types[type_id] = tdef.to_dict(is_custom=not self.is_base_npc_type(type_id))
        return tdef

    def remove_npc_type(self, type_id: str) -> bool:
        if type_id not in self.npc_types:
            return False
        self.npc_types.pop(type_id, None)
        self.raw_npc_types.pop(type_id, None)
        return True

    def reset_to_base_npc_types(self) -> None:
        self.npc_types = dict(self._base_npc_types)
        self.raw_npc_types = {k: dict(v) for k, v in self._base_raw_npc_types.items()}


def load_resource_types(path: Path) -> dict[str, ResourceTypeDef]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, ResourceTypeDef] = {}
    for kind, info in data.get("resource_types", {}).items():
        out[str(kind)] = ResourceTypeDef(
            object_kind=str(kind),
            skill=str(info["skill"]),
            req_level=int(info["req_level"]),
            tool_tag=str(info["tool_tag"]),
            yield_item=str(info["yield_item"]),
            xp=int(info["xp"]),
            cycle_ticks=int(info["cycle_ticks"]),
            base_success=float(info["base_success"]),
            level_bonus_per_lvl=float(info["level_bonus_per_lvl"]),
            deplete_chance=float(info["deplete_chance"]),
            respawn_ticks=int(info["respawn_ticks"]),
            depleted_name=str(info["depleted_name"]),
        )
    return out


def load_npc_spawns(path: Path) -> list[NpcSpawnDef]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out: list[NpcSpawnDef] = []
    for raw in data.get("npcs", []):
        patrol = tuple((int(p[0]), int(p[1])) for p in raw.get("patrol_points", []))
        drops = tuple(
            DropEntry(
                item_id=str(d["item_id"]),
                min_qty=int(d.get("min_qty", 1)),
                max_qty=int(d.get("max_qty", 1)),
                chance=float(d.get("chance", 1.0)),
            )
            for d in raw.get("drops", [])
        )
        tpl = str(raw["template"])
        out.append(
            NpcSpawnDef(
                id=str(raw["id"]),
                template=tpl,
                name=str(raw["name"]),
                x=int(raw["x"]),
                y=int(raw["y"]),
                behavior=str(raw.get("behavior", "stationary")),
                wander_radius=int(raw.get("wander_radius", 3)),
                patrol_points=patrol,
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
                drops=drops,
                visual_role=str(raw.get("visual_role") or tpl),
                color=raw.get("color") or DEFAULT_NPC_COLORS.get(tpl),
            )
        )
    return out


@dataclass(frozen=True)
class StructureBlueprintDef:
    id: str
    name: str
    req_level: int = 1
    width: int = 1
    height: int = 1
    blocks_movement: bool = True
    requires_hammer: bool = True
    materials: tuple[tuple[str, int], ...] = ()
    work_ticks: int = 3
    xp_per_work: int = 20
    completion_xp: int = 60
    max_hp: int = 80
    storage_slots: int = 0
    rest_bonus: int = 0
    is_home: bool = False
    owner_passable: bool = False
    min_builders: int = 1
    requires_water: bool = False
    watch_radius: int = 0
    claim_radius: int = 0
    allowed_zones: tuple[str, ...] = ("guarded", "borderlands", "lawless")
    color: str = "#a16207"
    description: str = ""

    def materials_dict(self) -> dict[str, int]:
        return {k: v for k, v in self.materials}

    def to_dict(self, *, is_custom: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "req_level": self.req_level,
            "width": self.width,
            "height": self.height,
            "blocks_movement": self.blocks_movement,
            "requires_hammer": self.requires_hammer,
            "materials": self.materials_dict(),
            "work_ticks": self.work_ticks,
            "xp_per_work": self.xp_per_work,
            "completion_xp": self.completion_xp,
            "max_hp": self.max_hp,
            "storage_slots": self.storage_slots,
            "rest_bonus": self.rest_bonus,
            "is_home": self.is_home,
            "owner_passable": self.owner_passable,
            "min_builders": self.min_builders,
            "requires_water": self.requires_water,
            "watch_radius": self.watch_radius,
            "claim_radius": self.claim_radius,
            "allowed_zones": list(self.allowed_zones),
            "color": self.color,
            "description": self.description,
            "is_custom": is_custom,
        }


class StructureBlueprintRegistry:
    """Editable catalog of Construction blueprints loaded from structures.json + Admin QC overrides."""

    def __init__(
        self,
        blueprints: dict[str, StructureBlueprintDef],
        raw_blueprints: dict[str, dict[str, Any]],
    ) -> None:
        self.blueprints = blueprints
        self.raw_blueprints = raw_blueprints
        self._base_blueprints: dict[str, StructureBlueprintDef] = dict(blueprints)
        self._base_raw_blueprints: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in raw_blueprints.items()
        }

    @classmethod
    def _build_def(cls, bp_id: str, info: dict[str, Any]) -> StructureBlueprintDef:
        raw_mats = info.get("materials") or {}
        mats: list[tuple[str, int]] = []
        if isinstance(raw_mats, dict):
            for k, v in raw_mats.items():
                qty = max(1, int(v))
                mats.append((str(k).strip().lower(), qty))
        zones_raw = info.get("allowed_zones") or ["guarded", "borderlands", "lawless"]
        allowed_zones = tuple(str(z).strip().lower() for z in zones_raw if str(z).strip())
        return StructureBlueprintDef(
            id=bp_id,
            name=str(info.get("name") or bp_id.replace("_", " ").title()).strip(),
            req_level=max(1, min(99, int(info.get("req_level", 1)))),
            width=max(1, min(6, int(info.get("width", 1)))),
            height=max(1, min(6, int(info.get("height", 1)))),
            blocks_movement=bool(info.get("blocks_movement", True)),
            requires_hammer=bool(info.get("requires_hammer", True)),
            materials=tuple(mats),
            work_ticks=max(1, min(200, int(info.get("work_ticks", 3)))),
            xp_per_work=max(0, int(info.get("xp_per_work", 20))),
            completion_xp=max(0, int(info.get("completion_xp", 60))),
            max_hp=max(10, min(10000, int(info.get("max_hp", 80)))),
            storage_slots=max(0, min(56, int(info.get("storage_slots", 0)))),
            rest_bonus=max(0, min(20, int(info.get("rest_bonus", 0)))),
            is_home=bool(info.get("is_home", False)),
            owner_passable=bool(info.get("owner_passable", False)),
            min_builders=max(1, min(20, int(info.get("min_builders", 1)))),
            requires_water=bool(info.get("requires_water", False)),
            watch_radius=max(0, min(32, int(info.get("watch_radius", 0)))),
            claim_radius=max(0, min(32, int(info.get("claim_radius", 0)))),
            allowed_zones=allowed_zones or ("guarded", "borderlands", "lawless"),
            color=str(info.get("color") or "#a16207").strip() or "#a16207",
            description=str(info.get("description", "")).strip(),
        )

    @classmethod
    def from_json_file(cls, path: Path) -> StructureBlueprintRegistry:
        if not path.exists():
            return cls({}, {})
        data = json.loads(path.read_text(encoding="utf-8"))
        blueprints: dict[str, StructureBlueprintDef] = {}
        raw_blueprints: dict[str, dict[str, Any]] = {}
        for bp_id, info in data.get("structures", {}).items():
            cid = str(bp_id).strip().lower()
            bp = cls._build_def(cid, info)
            blueprints[cid] = bp
            raw_blueprints[cid] = bp.to_dict(is_custom=False)
        return cls(blueprints, raw_blueprints)

    def get(self, bp_id: str) -> StructureBlueprintDef | None:
        return self.blueprints.get(bp_id.strip().lower())

    def is_base(self, bp_id: str) -> bool:
        return bp_id in self._base_blueprints

    def upsert(self, bp_id: str, info: dict[str, Any]) -> StructureBlueprintDef:
        cid = bp_id.strip().lower()
        bp = self._build_def(cid, info)
        self.blueprints[cid] = bp
        self.raw_blueprints[cid] = bp.to_dict(is_custom=not self.is_base(cid))
        return bp

    def remove(self, bp_id: str) -> bool:
        cid = bp_id.strip().lower()
        if cid not in self.blueprints:
            return False
        self.blueprints.pop(cid, None)
        self.raw_blueprints.pop(cid, None)
        return True

    def reset_to_base(self) -> None:
        self.blueprints = dict(self._base_blueprints)
        self.raw_blueprints = {k: dict(v) for k, v in self._base_raw_blueprints.items()}


@dataclass(frozen=True)
class RecipeDef:
    id: str
    name: str
    skill: str = "crafting"  # 'cooking' | 'crafting' | 'smithing'
    req_level: int = 1
    station_kinds: tuple[str, ...] = ()
    requires_tool_tag: str = ""
    inputs: tuple[tuple[str, int], ...] = ()
    output_item: str = ""
    output_qty: int = 1
    xp: int = 20

    def inputs_dict(self) -> dict[str, int]:
        return {k: v for k, v in self.inputs}

    def to_dict(self, *, is_custom: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "skill": self.skill,
            "req_level": self.req_level,
            "station_kinds": list(self.station_kinds),
            "requires_tool_tag": self.requires_tool_tag,
            "inputs": self.inputs_dict(),
            "output_item": self.output_item,
            "output_qty": self.output_qty,
            "xp": self.xp,
            "is_custom": is_custom,
        }


class RecipeRegistry:
    """Editable catalog of Cooking, Crafting, and Smithing recipes loaded from recipes.json + Admin QC overrides."""

    def __init__(
        self,
        recipes: dict[str, RecipeDef],
        raw_recipes: dict[str, dict[str, Any]],
    ) -> None:
        self.recipes = recipes
        self.raw_recipes = raw_recipes
        self._base_recipes: dict[str, RecipeDef] = dict(recipes)
        self._base_raw_recipes: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in raw_recipes.items()
        }

    @classmethod
    def _build_def(cls, rid: str, info: dict[str, Any]) -> RecipeDef:
        raw_inputs = info.get("inputs") or {}
        inputs: list[tuple[str, int]] = []
        if isinstance(raw_inputs, dict):
            for k, v in raw_inputs.items():
                inputs.append((str(k).strip().lower(), max(1, int(v))))
        raw_stations = info.get("station_kinds") or []
        stations = tuple(str(s).strip().lower() for s in raw_stations if str(s).strip())
        skill = str(info.get("skill", "crafting")).strip().lower()
        if skill not in ("cooking", "crafting", "smithing"):
            skill = "crafting"
        return RecipeDef(
            id=rid,
            name=str(info.get("name") or rid.replace("_", " ").title()).strip(),
            skill=skill,
            req_level=max(1, min(99, int(info.get("req_level", 1)))),
            station_kinds=stations,
            requires_tool_tag=str(info.get("requires_tool_tag") or "").strip().lower(),
            inputs=tuple(inputs),
            output_item=str(info.get("output_item") or rid).strip().lower(),
            output_qty=max(1, min(100, int(info.get("output_qty", 1)))),
            xp=max(0, min(50000, int(info.get("xp", 20)))),
        )

    @classmethod
    def from_json_file(cls, path: Path) -> RecipeRegistry:
        if not path.exists():
            return cls({}, {})
        data = json.loads(path.read_text(encoding="utf-8"))
        recipes: dict[str, RecipeDef] = {}
        raw_recipes: dict[str, dict[str, Any]] = {}
        for rid, info in data.get("recipes", {}).items():
            cid = str(rid).strip().lower()
            rdef = cls._build_def(cid, info)
            recipes[cid] = rdef
            raw_recipes[cid] = rdef.to_dict(is_custom=False)
        return cls(recipes, raw_recipes)

    def get(self, rid: str) -> RecipeDef | None:
        return self.recipes.get(rid.strip().lower())

    def is_base(self, rid: str) -> bool:
        return rid in self._base_recipes

    def upsert(self, rid: str, info: dict[str, Any]) -> RecipeDef:
        cid = rid.strip().lower()
        rdef = self._build_def(cid, info)
        self.recipes[cid] = rdef
        self.raw_recipes[cid] = rdef.to_dict(is_custom=not self.is_base(cid))
        return rdef

    def remove(self, rid: str) -> bool:
        cid = rid.strip().lower()
        if cid not in self.recipes:
            return False
        self.recipes.pop(cid, None)
        self.raw_recipes.pop(cid, None)
        return True

    def reset_to_base(self) -> None:
        self.recipes = dict(self._base_recipes)
        self.raw_recipes = {k: dict(v) for k, v in self._base_raw_recipes.items()}


