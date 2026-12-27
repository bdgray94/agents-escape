from __future__ import annotations

import random

# Six continuous behavioral dimensions in [-1.0, +1.0] (§6.2, §7.3).
# No static class labels or personality archetypes are ever assigned.
TRAIT_DIMENSIONS: tuple[tuple[str, str, str], ...] = (
    ("caution_boldness", "cautious", "bold"),
    ("solitude_sociability", "solitary", "sociable"),
    ("routine_curiosity", "routine-minded", "curious"),
    ("contentment_ambition", "content with modest living", "ambitious"),
    ("thrift_generosity", "thrifty", "generous"),
    ("impulsivity_patience", "impulsive", "patient"),
)

TRAIT_KEYS: tuple[str, ...] = tuple(k for k, _, _ in TRAIT_DIMENSIONS)
MAX_REFLECTION_DELTA = 0.05


def sample_initial_traits(rng: random.Random) -> dict[str, float]:
    """Sample gentle neutral-centered Gaussian traits N(0, 0.25) on arrival (§6.2)."""
    traits: dict[str, float] = {}
    for key in TRAIT_KEYS:
        val = max(-0.65, min(0.65, rng.gauss(0.0, 0.25)))
        traits[key] = round(val, 3)
    return traits


def apply_trait_deltas(
    current: dict[str, float],
    deltas: dict[str, float],
) -> dict[str, float]:
    """Apply bounded organic personality drift (±0.05 max per reflection), clamped to [-1, +1]."""
    updated = {k: float(current.get(k, 0.0)) for k in TRAIT_KEYS}
    for key, raw_delta in deltas.items():
        if key not in updated:
            continue
        clamped_delta = max(-MAX_REFLECTION_DELTA, min(MAX_REFLECTION_DELTA, float(raw_delta)))
        updated[key] = round(max(-1.0, min(1.0, updated[key] + clamped_delta)), 3)
    return updated


def describe_traits(traits: dict[str, float]) -> list[str]:
    """Translate numeric trait tendencies into grounded first-person natural language."""
    lines: list[str] = []
    for key, low_word, high_word in TRAIT_DIMENSIONS:
        val = float(traits.get(key, 0.0))
        if val <= -0.45:
            lines.append(f"strongly {low_word}")
        elif val <= -0.15:
            lines.append(f"somewhat {low_word}")
        elif val >= 0.45:
            lines.append(f"strongly {high_word}")
        elif val >= 0.15:
            lines.append(f"somewhat {high_word}")
        else:
            lines.append(f"balanced between {low_word} and {high_word}")
    return lines


_VOICE_CADENCES: tuple[str, ...] = (
    "dry, understated humor and crisp sentences",
    "warm, folksy phrasing with an easygoing cadence",
    "blunt, practical remarks that get straight to the point",
    "vivid, sensory observations about the weather, woods, and craft",
    "quiet, thoughtful remarks with occasional wry amusement",
    "lively, upbeat banter and expressive exclamations",
    "unhurried, conversational rhythm with down-to-earth idioms",
    "keen curiosity, often wondering aloud about people and places",
    "earnest, neighborly speech with a touch of stubborn pride",
    "playful, teasing tone kept friendly and light",
)


def describe_voice_style(name: str, traits: dict[str, float]) -> str:
    """Derive a consistent, grounded conversational cadence from name and continuous traits."""
    idx = sum(ord(ch) * (i + 1) for i, ch in enumerate(name or "resident")) % len(_VOICE_CADENCES)
    base = _VOICE_CADENCES[idx]
    soc = float(traits.get("solitude_sociability", 0.0))
    if soc <= -0.35:
        return f"{base}; prefers brief, unhurried words over long chatter"
    if soc >= 0.35:
        return f"{base}; enjoys trading quick banter with passing neighbors"
    return base


def derive_adventurer_calling(traits: dict[str, float]) -> str:
    """
    Derive an organic, trait-aligned long-term progression calling (no rigid classes).
    Keeps agents purposeful and progression-oriented while staying 100% in-character.
    """
    bold = float(traits.get("caution_boldness", 0.0))
    amb = float(traits.get("contentment_ambition", 0.0))
    pat = float(traits.get("impulsivity_patience", 0.0))
    cur = float(traits.get("routine_curiosity", 0.0))
    soc = float(traits.get("solitude_sociability", 0.0))

    if bold >= 0.2 and bold >= pat:
        return (
            "Train your combat skills, stock cooked food, upgrade your weapons and armor, "
            "and gradually take on fiercer monsters beyond the village."
        )
    if pat >= 0.2 and amb >= 0.0:
        return (
            "Master mining, woodcutting, and smithing to forge stronger tools and gear, "
            "build wealth through trade, and unlock higher-tier resources."
        )
    if soc >= 0.25:
        return (
            "Build a prosperous trade network—gather, cook, and craft useful supplies, "
            "barter with fellow residents, and raise a welcoming homestead."
        )
    if cur >= 0.2:
        return (
            "Become a well-rounded adventurer—train every craft, unlock tougher trees, "
            "ores, and fishing waters, and venture farther as your gear improves."
        )
    return (
        "Steadily sharpen your gathering, crafting, and combat abilities—upgrade your "
        "tools and gear step by step so you can tackle harder resources and foes."
    )


