from __future__ import annotations

import math
import random


def calculate_max_hit(attack_lvl: int, strength_bonus: int) -> int:
    """OSRS-inspired melee max hit formula scaling smoothly from level 1."""
    effective_str = attack_lvl + 8
    raw = 0.5 + effective_str * (strength_bonus + 64) / 640.0
    return max(1, int(math.floor(raw)))


def calculate_hit_chance(
    attack_lvl: int,
    attack_bonus: int,
    defense_lvl: int,
    defense_bonus: int,
) -> float:
    """Standard OSRS accuracy vs defense roll probability."""
    attack_roll = (attack_lvl + 8) * (attack_bonus + 64)
    defense_roll = (defense_lvl + 8) * (defense_bonus + 64)
    if attack_roll > defense_roll:
        return 1.0 - (defense_roll + 2.0) / (2.0 * (attack_roll + 1.0))
    return attack_roll / (2.0 * (defense_roll + 1.0))


def resolve_melee_swing(
    rng: random.Random,
    attack_lvl: int,
    attack_bonus: int,
    defense_lvl: int,
    defense_bonus: int,
    max_hit: int,
) -> tuple[bool, int]:
    """
    Resolve one tick-based melee swing deterministically using the provided RNG.
    Identical whether resolved in Visible, Nearby, or Distant simulation tiers.
    """
    chance = calculate_hit_chance(attack_lvl, attack_bonus, defense_lvl, defense_bonus)
    if rng.random() <= chance:
        damage = rng.randint(1, max(1, max_hit))
        return True, damage
    return False, 0
