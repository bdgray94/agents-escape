from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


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
        out.append(
            NpcSpawnDef(
                id=str(raw["id"]),
                template=str(raw["template"]),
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
            )
        )
    return out
