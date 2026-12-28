from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.persistence.db import PersistedItem
from app.protocol import ItemStackView


INVENTORY_CAPACITY = 28
EQUIP_SLOTS: tuple[str, ...] = (
    "head",
    "cape",
    "neck",
    "ammo",
    "weapon",
    "body",
    "shield",
    "legs",
    "hands",
    "feet",
    "ring",
)

_EQUIP_SLOT_ALIASES: dict[str, str] = {
    "armor": "body",
    "armour": "body",
    "chest": "body",
    "torso": "body",
    "2h": "weapon",
    "two-handed": "weapon",
    "helm": "head",
    "helmet": "head",
    "hat": "head",
    "amulet": "neck",
    "necklace": "neck",
    "gloves": "hands",
    "boots": "feet",
}


def normalize_equip_slot(raw: str | None) -> str | None:
    """Normalize legacy ('armor', '2h') or OSRS slot names into canonical EQUIP_SLOTS."""
    if not raw:
        return None
    s = str(raw).strip().lower()
    if s in EQUIP_SLOTS:
        return s
    return _EQUIP_SLOT_ALIASES.get(s)


@dataclass(frozen=True)
class ItemDef:
    id: str
    name: str
    category: str
    stackable: bool = False
    equip_slot: str | None = None
    tool_tags: tuple[str, ...] = ()
    tool_tier: int = 0
    attack_bonus: int = 0
    strength_bonus: int = 0
    defense_bonus: int = 0
    speed_ticks: int = 4
    heal_hp: int = 0
    req_skill: str | None = None
    req_level: int = 1
    value: int = 1
    description: str = ""
    # Farming / Seed growth attributes (editable via Item Forge)
    growth_type: str | None = None  # 'tree' | 'crop' | 'herb' | 'bush'
    grows_into_kind: str | None = None
    growth_ticks: int = 0
    plant_xp: int = 0
    check_health_xp: int = 0
    planted_yield_min: int = 0
    planted_yield_max: int = 0


class ItemRegistry:
    """Canonical registry of all items and starter kits loaded from items.json."""

    def __init__(
        self,
        items: dict[str, ItemDef],
        raw_items: dict[str, dict[str, Any]],
        starter_inventory: list[tuple[str, int]],
        starter_equipment: dict[str, str],
    ) -> None:
        self.items = items
        self.raw_items = raw_items
        self._base_items: dict[str, ItemDef] = dict(items)
        self._base_raw_items: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in raw_items.items()
        }
        self.starter_inventory = starter_inventory
        self.starter_equipment = starter_equipment

    @staticmethod
    def _build_item_def(item_id: str, info: dict[str, Any]) -> ItemDef:
        ymin = max(0, int(info.get("planted_yield_min", 0)))
        ymax = max(ymin, int(info.get("planted_yield_max", ymin)))
        return ItemDef(
            id=item_id,
            name=str(info["name"]),
            category=str(info.get("category", "misc")),
            stackable=bool(info.get("stackable", False)),
            equip_slot=normalize_equip_slot(info.get("equip_slot")),
            tool_tags=tuple(info.get("tool_tags", [])),
            tool_tier=int(info.get("tool_tier", 0)),
            attack_bonus=int(info.get("attack_bonus", 0)),
            strength_bonus=int(info.get("strength_bonus", 0)),
            defense_bonus=int(info.get("defense_bonus", 0)),
            speed_ticks=max(1, int(info.get("speed_ticks", 4))),
            heal_hp=int(info.get("heal_hp", 0)),
            req_skill=info.get("req_skill") or None,
            req_level=max(1, int(info.get("req_level", 1))),
            value=max(0, int(info.get("value", 1))),
            description=str(info.get("description", "")),
            growth_type=(str(info["growth_type"]).strip().lower() if info.get("growth_type") else None),
            grows_into_kind=(str(info["grows_into_kind"]).strip().lower() if info.get("grows_into_kind") else None),
            growth_ticks=max(0, int(info.get("growth_ticks", 0))),
            plant_xp=max(0, int(info.get("plant_xp", 0))),
            check_health_xp=max(0, int(info.get("check_health_xp", 0))),
            planted_yield_min=ymin,
            planted_yield_max=ymax,
        )

    @classmethod
    def from_json_file(cls, path: Path) -> ItemRegistry:
        data = json.loads(path.read_text(encoding="utf-8"))
        raw_items: dict[str, dict[str, Any]] = data["items"]
        items: dict[str, ItemDef] = {
            item_id: cls._build_item_def(item_id, info)
            for item_id, info in raw_items.items()
        }

        starter_inv = [
            (str(e["item_id"]), int(e.get("quantity", 1)))
            for e in data.get("starter_inventory", [])
        ]
        starter_eq = {
            str(slot): str(iid)
            for slot, iid in data.get("starter_equipment", {}).items()
        }
        return cls(items, raw_items, starter_inv, starter_eq)

    def get(self, item_id: str) -> ItemDef | None:
        return self.items.get(item_id)

    def is_base_item(self, item_id: str) -> bool:
        return item_id in self._base_items

    def upsert_item(self, item_id: str, info: dict[str, Any]) -> ItemDef:
        idef = self._build_item_def(item_id, info)
        self.items[item_id] = idef
        self.raw_items[item_id] = {
            "name": idef.name,
            "category": idef.category,
            "stackable": idef.stackable,
            "equip_slot": idef.equip_slot,
            "tool_tags": list(idef.tool_tags),
            "tool_tier": idef.tool_tier,
            "attack_bonus": idef.attack_bonus,
            "strength_bonus": idef.strength_bonus,
            "defense_bonus": idef.defense_bonus,
            "speed_ticks": idef.speed_ticks,
            "heal_hp": idef.heal_hp,
            "req_skill": idef.req_skill,
            "req_level": idef.req_level,
            "value": idef.value,
            "description": idef.description,
            "growth_type": idef.growth_type,
            "grows_into_kind": idef.grows_into_kind,
            "growth_ticks": idef.growth_ticks,
            "plant_xp": idef.plant_xp,
            "check_health_xp": idef.check_health_xp,
            "planted_yield_min": idef.planted_yield_min,
            "planted_yield_max": idef.planted_yield_max,
            "is_custom": not self.is_base_item(item_id),
        }
        return idef

    def remove_item(self, item_id: str) -> bool:
        if item_id not in self.items:
            return False
        self.items.pop(item_id, None)
        self.raw_items.pop(item_id, None)
        return True

    def reset_to_base_items(self) -> None:
        self.items = dict(self._base_items)
        self.raw_items = {k: dict(v) for k, v in self._base_raw_items.items()}


@dataclass
class InventorySlot:
    item_id: str
    quantity: int = 1


@dataclass
class InventoryState:
    """Manages an inhabitant's 28-slot inventory, equipped gear, and always-safe bank."""

    inventory: list[InventorySlot] = field(default_factory=list)
    equipment: dict[str, str | None] = field(
        default_factory=lambda: {slot: None for slot in EQUIP_SLOTS}
    )
    bank: dict[str, int] = field(default_factory=dict)

    @classmethod
    def create_starter(cls, registry: ItemRegistry) -> InventoryState:
        state = cls()
        for item_id, qty in registry.starter_inventory:
            state.add_item(registry, item_id, qty)
        for slot, item_id in registry.starter_equipment.items():
            norm_slot = normalize_equip_slot(slot)
            if norm_slot in state.equipment and registry.get(item_id) is not None:
                state.equipment[norm_slot] = item_id
        return state

    @classmethod
    def from_persisted(cls, rows: list[PersistedItem] | None) -> InventoryState:
        state = cls()
        if not rows:
            return state
        inv_pairs: list[tuple[int, InventorySlot]] = []
        for row in rows:
            if row.location == "inventory":
                try:
                    slot_idx = int(row.slot_key)
                except ValueError:
                    slot_idx = len(inv_pairs)
                inv_pairs.append((slot_idx, InventorySlot(item_id=row.item_id, quantity=row.quantity)))
            elif row.location == "equipped":
                norm_slot = normalize_equip_slot(row.slot_key)
                if norm_slot in state.equipment:
                    state.equipment[norm_slot] = row.item_id
            elif row.location == "bank":
                state.bank[row.item_id] = state.bank.get(row.item_id, 0) + row.quantity
        inv_pairs.sort(key=lambda pair: pair[0])
        state.inventory = [slot for _, slot in inv_pairs]
        return state

    def free_slots(self) -> int:
        return max(0, INVENTORY_CAPACITY - len(self.inventory))

    def can_add_item(self, registry: ItemRegistry, item_id: str, quantity: int = 1) -> bool:
        item = registry.get(item_id)
        if item is None or quantity <= 0:
            return False
        if item.stackable:
            if any(s.item_id == item_id for s in self.inventory):
                return True
            return self.free_slots() >= 1
        return self.free_slots() >= quantity

    def add_item(self, registry: ItemRegistry, item_id: str, quantity: int = 1) -> bool:
        if not self.can_add_item(registry, item_id, quantity):
            return False
        item = registry.get(item_id)
        assert item is not None
        if item.stackable:
            for slot in self.inventory:
                if slot.item_id == item_id:
                    slot.quantity += quantity
                    return True
            self.inventory.append(InventorySlot(item_id=item_id, quantity=quantity))
            return True

        for _ in range(quantity):
            self.inventory.append(InventorySlot(item_id=item_id, quantity=1))
        return True

    def count_item(self, item_id: str) -> int:
        return sum(s.quantity for s in self.inventory if s.item_id == item_id)

    def remove_item(self, item_id: str, quantity: int = 1) -> bool:
        if quantity <= 0 or self.count_item(item_id) < quantity:
            return False
        remaining = quantity
        new_inv: list[InventorySlot] = []
        for slot in self.inventory:
            if slot.item_id == item_id and remaining > 0:
                if slot.quantity > remaining:
                    slot.quantity -= remaining
                    remaining = 0
                    new_inv.append(slot)
                else:
                    remaining -= slot.quantity
            else:
                new_inv.append(slot)
        self.inventory = new_inv
        return True

    def has_tool_tag(self, registry: ItemRegistry, tag: str) -> ItemDef | None:
        """Check equipped items first, then inventory, returning best matching tool."""
        best: ItemDef | None = None
        for equipped_id in self.equipment.values():
            if equipped_id:
                idef = registry.get(equipped_id)
                if idef and tag in idef.tool_tags:
                    if best is None or idef.tool_tier > best.tool_tier:
                        best = idef
        for slot in self.inventory:
            idef = registry.get(slot.item_id)
            if idef and tag in idef.tool_tags:
                if best is None or idef.tool_tier > best.tool_tier:
                    best = idef
        return best

    def combat_bonuses(self, registry: ItemRegistry) -> tuple[int, int, int, int]:
        """Return (attack_bonus, strength_bonus, defense_bonus, attack_speed_ticks)."""
        atk = 0
        strength = 0
        defense = 0
        speed = 4
        for slot_name, item_id in self.equipment.items():
            if not item_id:
                continue
            idef = registry.get(item_id)
            if idef is None:
                continue
            atk += idef.attack_bonus
            strength += idef.strength_bonus
            defense += idef.defense_bonus
            if slot_name == "weapon":
                speed = idef.speed_ticks
        return atk, strength, defense, speed

    def deposit_to_bank(self, item_id: str, quantity: int = 1) -> int:
        """Move up to `quantity` of `item_id` from inventory into safe bank. Returns moved count."""
        available = self.count_item(item_id)
        to_move = min(available, max(0, quantity))
        if to_move <= 0:
            return 0
        self.remove_item(item_id, to_move)
        self.bank[item_id] = self.bank.get(item_id, 0) + to_move
        return to_move

    def withdraw_from_bank(self, registry: ItemRegistry, item_id: str, quantity: int = 1) -> int:
        """Move up to `quantity` of `item_id` from bank into inventory. Returns moved count."""
        stored = self.bank.get(item_id, 0)
        if stored <= 0 or quantity <= 0:
            return 0
        idef = registry.get(item_id)
        if idef is None:
            return 0
        if idef.stackable:
            to_move = min(stored, quantity)
            if not self.can_add_item(registry, item_id, to_move):
                return 0
        else:
            to_move = min(stored, quantity, self.free_slots())
            if to_move <= 0:
                return 0
        self.add_item(registry, item_id, to_move)
        new_stored = stored - to_move
        if new_stored <= 0:
            self.bank.pop(item_id, None)
        else:
            self.bank[item_id] = new_stored
        return to_move

    def drain_for_death(self, include_equipment: bool) -> list[tuple[str, int]]:
        """
        Remove dropped items on death. Personal bank is NEVER touched.
        - PvE death: include_equipment=False (inventory only)
        - AvA death: include_equipment=True (inventory + worn/held equipment)
        """
        dropped: list[tuple[str, int]] = [
            (slot.item_id, slot.quantity) for slot in self.inventory
        ]
        self.inventory.clear()
        if include_equipment:
            for slot_name, item_id in list(self.equipment.items()):
                if item_id:
                    dropped.append((item_id, 1))
                    self.equipment[slot_name] = None
        return dropped

    def to_inventory_views(self, registry: ItemRegistry) -> list[ItemStackView]:
        out: list[ItemStackView] = []
        for idx, slot in enumerate(self.inventory):
            idef = registry.get(slot.item_id)
            out.append(
                ItemStackView(
                    slot=idx,
                    item_id=slot.item_id,
                    name=idef.name if idef else slot.item_id,
                    quantity=slot.quantity,
                    category=idef.category if idef else "misc",
                )
            )
        return out

    def to_bank_views(self, registry: ItemRegistry) -> list[ItemStackView]:
        out: list[ItemStackView] = []
        for idx, (item_id, qty) in enumerate(sorted(self.bank.items())):
            idef = registry.get(item_id)
            out.append(
                ItemStackView(
                    slot=idx,
                    item_id=item_id,
                    name=idef.name if idef else item_id,
                    quantity=qty,
                    category=idef.category if idef else "misc",
                )
            )
        return out

    def to_persisted(self, entity_id: str) -> list[PersistedItem]:
        rows: list[PersistedItem] = []
        for idx, slot in enumerate(self.inventory):
            rows.append(
                PersistedItem(
                    entity_id=entity_id,
                    location="inventory",
                    slot_key=str(idx),
                    item_id=slot.item_id,
                    quantity=slot.quantity,
                )
            )
        for slot_name, item_id in self.equipment.items():
            if item_id:
                rows.append(
                    PersistedItem(
                        entity_id=entity_id,
                        location="equipped",
                        slot_key=slot_name,
                        item_id=item_id,
                        quantity=1,
                    )
                )
        for item_id, qty in self.bank.items():
            if qty > 0:
                rows.append(
                    PersistedItem(
                        entity_id=entity_id,
                        location="bank",
                        slot_key=item_id,
                        item_id=item_id,
                        quantity=qty,
                    )
                )
        return rows
