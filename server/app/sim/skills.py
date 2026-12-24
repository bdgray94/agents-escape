from __future__ import annotations

import math
from dataclasses import dataclass, field

from app.persistence.db import PersistedSkill
from app.protocol import SkillView


STARTER_SKILLS: tuple[str, ...] = (
    "hitpoints",
    "attack",
    "defense",
    "woodcutting",
    "mining",
    "fishing",
    "smithing",
    "cooking",
    "crafting",
    "farming",
    "construction",
)

MAX_LEVEL = 99


def _build_xp_table() -> list[int]:
    """Build OSRS-inspired cumulative XP table for levels 1..99."""
    table = [0, 0]  # index 0 unused, level 1 = 0 XP
    points = 0.0
    for lvl in range(1, MAX_LEVEL):
        points += math.floor(lvl + 300.0 * (2.0 ** (lvl / 7.0)))
        table.append(int(math.floor(points / 4.0)))
    return table


XP_TABLE: list[int] = _build_xp_table()


def xp_for_level(level: int) -> int:
    clamped = max(1, min(MAX_LEVEL, int(level)))
    return XP_TABLE[clamped]


def level_for_xp(xp: int) -> int:
    val = max(0, int(xp))
    lvl = 1
    for candidate in range(2, MAX_LEVEL + 1):
        if val >= XP_TABLE[candidate]:
            lvl = candidate
        else:
            break
    return lvl


@dataclass
class SkillEntry:
    xp: int = 0
    level: int = 1


@dataclass
class SkillBook:
    """Tracks all 9 interconnected skills and handles OSRS-curve level-ups."""

    skills: dict[str, SkillEntry] = field(default_factory=dict)

    @classmethod
    def default_new(cls) -> SkillBook:
        book = cls()
        for name in STARTER_SKILLS:
            if name == "hitpoints":
                hp_xp = xp_for_level(10)
                book.skills[name] = SkillEntry(xp=hp_xp, level=10)
            else:
                book.skills[name] = SkillEntry(xp=0, level=1)
        return book

    @classmethod
    def from_persisted(cls, rows: dict[str, tuple[int, int]] | None) -> SkillBook:
        book = cls.default_new()
        if not rows:
            return book
        for name, (xp, _lvl) in rows.items():
            if name in book.skills:
                book.skills[name] = SkillEntry(xp=int(xp), level=level_for_xp(int(xp)))
        return book

    def level(self, skill: str) -> int:
        entry = self.skills.get(skill)
        return entry.level if entry else 1

    def xp(self, skill: str) -> int:
        entry = self.skills.get(skill)
        return entry.xp if entry else 0

    def total_level(self) -> int:
        return sum(e.level for e in self.skills.values())

    def add_xp(self, skill: str, base_xp: int, multiplier: float = 1.0) -> tuple[int, bool, int]:
        """Add XP to a skill. Returns (gained_xp, leveled_up, new_level)."""
        if skill not in self.skills:
            self.skills[skill] = SkillEntry(xp=0, level=1)
        gained = max(1, int(round(base_xp * multiplier)))
        entry = self.skills[skill]
        old_level = entry.level
        entry.xp += gained
        entry.level = level_for_xp(entry.xp)
        return gained, entry.level > old_level, entry.level

    def to_views(self) -> dict[str, SkillView]:
        views: dict[str, SkillView] = {}
        for name in STARTER_SKILLS:
            entry = self.skills[name]
            nxt = xp_for_level(entry.level + 1) if entry.level < MAX_LEVEL else None
            views[name] = SkillView(
                skill=name,
                level=entry.level,
                xp=entry.xp,
                next_level_xp=nxt,
            )
        return views

    def to_persisted(self, entity_id: str) -> list[PersistedSkill]:
        return [
            PersistedSkill(entity_id=entity_id, skill=name, xp=entry.xp, level=entry.level)
            for name, entry in self.skills.items()
        ]
