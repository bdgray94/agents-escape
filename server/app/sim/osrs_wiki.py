"""
OSRS Wiki MediaWiki API Importer for Agent's Escape.

Fetches item and monster metadata + PNG icons from the Old School RuneScape Wiki
(https://oldschool.runescape.wiki/api.php), caches downloaded assets locally under
server/data/osrs_cache/ (gitignored, never hotlinked at runtime), and maps them
into Agent's Escape's item and NPC type schemas.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import httpx

OSRS_WIKI_API_URL = "https://oldschool.runescape.wiki/api.php"
OSRS_WIKI_USER_AGENT = "AgentsEscape-WikiImporter/1.0 (https://github.com/bdgray94/agents-escape)"

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

_TIER_BY_PREFIX: tuple[tuple[str, int], ...] = (
    ("bronze", 1),
    ("iron", 2),
    ("steel", 3),
    ("black", 3),
    ("white", 3),
    ("mithril", 4),
    ("adamant", 5),
    ("rune", 6),
    ("dragon", 7),
    ("crystal", 8),
)


def slugify_id(name: str, max_len: int = 44) -> str:
    """Convert a wiki page title into a clean snake_case identifier."""
    s = name.strip().lower()
    s = re.sub(r"\([^)]*\)", "", s).strip()
    s = s.replace("'", "").replace("'", "")
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    s = re.sub(r"_+", "_", s)
    if len(s) < 2:
        s = f"osrs_{hashlib.sha1(name.encode('utf-8')).hexdigest()[:6]}"
    return s[:max_len].strip("_")


def clean_wikitext_value(raw: str) -> str:
    """Strip MediaWiki links, templates, refs, and formatting from an infobox value."""
    if not raw:
        return ""
    s = str(raw)
    # Remove HTML comments and <ref>...</ref>
    s = re.sub(r"<!--.*?-->", "", s, flags=re.DOTALL)
    s = re.sub(r"<ref[^>]*>.*?</ref>", "", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"<ref[^/>]*/>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", "", s)
    # Replace [[Target|Display]] -> Display and [[Target]] -> Target
    s = re.sub(r"\[\[[^|\]]+\|([^\]]+)\]\]", r"\1", s)
    s = re.sub(r"\[\[([^\]]+)\]\]", r"\1", s)
    # Remove simple inline templates like {{sic}} or {{plink|...}}
    s = re.sub(r"\{\{[^{}]*\}\}", "", s)
    # Strip bold/italic quotes
    s = s.replace("'''", "").replace("''", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _extract_first_int(raw: str | None, default: int = 0) -> int:
    if raw is None:
        return default
    cleaned = clean_wikitext_value(str(raw)).replace(",", "")
    m = re.search(r"-?\d+", cleaned)
    if not m:
        return default
    try:
        return int(m.group(0))
    except ValueError:
        return default


def _extract_image_filename(raw: str | None) -> str | None:
    """Extract a wiki File: filename from an infobox image parameter."""
    if not raw:
        return None
    s = str(raw)
    # Match [[File:Something.png|...]] or [[Image:Something.png]]
    m = re.search(r"\[\[(?:File|Image):([^|\]]+)", s, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # Match bare filename like "Iron scimitar.png"
    m2 = re.search(r"([A-Za-z0-9 _'()-]+\.(?:png|gif|jpg|jpeg|webp))", s, flags=re.IGNORECASE)
    if m2:
        return m2.group(1).strip()
    return None


def parse_infoboxes(wikitext: str) -> dict[str, dict[str, str]]:
    """
    Parse top-level {{Infobox ...}} templates from MediaWiki wikitext.

    Returns a dict mapping lowercase template name (e.g. 'infobox item',
    'infobox bonuses', 'infobox monster') to a dict of lowercase field -> raw value.
    """
    results: dict[str, dict[str, str]] = {}
    idx = 0
    n = len(wikitext)

    while idx < n:
        start = wikitext.find("{{", idx)
        if start == -1:
            break
        # Walk balanced braces to find matching }}
        depth = 0
        pos = start
        end = -1
        while pos < n - 1:
            two = wikitext[pos : pos + 2]
            if two == "{{":
                depth += 1
                pos += 2
            elif two == "}}":
                depth -= 1
                pos += 2
                if depth == 0:
                    end = pos
                    break
            else:
                pos += 1
        if end == -1:
            break

        block = wikitext[start + 2 : end - 2]
        # Split top-level pipes (ignoring pipes inside [[...]] or {{...}})
        parts: list[str] = []
        buf: list[str] = []
        b_depth = 0
        sq_depth = 0
        i = 0
        blen = len(block)
        while i < blen:
            two = block[i : i + 2]
            if two == "{{":
                b_depth += 1
                buf.append(two)
                i += 2
            elif two == "}}" and b_depth > 0:
                b_depth -= 1
                buf.append(two)
                i += 2
            elif two == "[[":
                sq_depth += 1
                buf.append(two)
                i += 2
            elif two == "]]" and sq_depth > 0:
                sq_depth -= 1
                buf.append(two)
                i += 2
            elif block[i] == "|" and b_depth == 0 and sq_depth == 0:
                parts.append("".join(buf))
                buf = []
                i += 1
            else:
                buf.append(block[i])
                i += 1
        parts.append("".join(buf))

        if parts:
            tpl_name = re.sub(r"\s+", " ", parts[0].strip().lower())
            if tpl_name.startswith("infobox"):
                fields: dict[str, str] = {}
                for part in parts[1:]:
                    if "=" in part:
                        k, v = part.split("=", 1)
                        key = k.strip().lower()
                        if key and key not in fields:
                            fields[key] = v.strip()
                results[tpl_name] = fields

        idx = end

    return results


def _pick_field(fields: dict[str, str], *names: str) -> str | None:
    """Pick the first non-empty field among names or numbered variants (name1, name2)."""
    for nm in names:
        if fields.get(nm):
            return fields[nm]
        if fields.get(f"{nm}1"):
            return fields[f"{nm}1"]
    return None


def extract_any_image_filename(wikitext: str) -> str | None:
    """
    Extract the primary PNG filename from any OSRS Wiki page (Scenery, NPC, Monster,
    Item, Construction, or Location infobox), falling back to the first File:*.png.
    """
    boxes = parse_infoboxes(wikitext)
    preferred_keys = (
        "infobox scenery",
        "infobox object",
        "infobox npc",
        "infobox monster",
        "infobox construction",
        "infobox item",
        "infobox location",
    )
    ordered_boxes: list[dict[str, str]] = []
    for k in preferred_keys:
        if k in boxes:
            ordered_boxes.append(boxes[k])
    for k, box in boxes.items():
        if k not in preferred_keys:
            ordered_boxes.append(box)

    for box in ordered_boxes:
        raw = _pick_field(box, "image", "image2")
        fname = _extract_image_filename(raw)
        if fname:
            return fname

    m = re.search(r"\[\[(?:File|Image):([^|\]]+\.png)", wikitext or "", flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return None


def _deterministic_hex_color(seed: str) -> str:
    h = hashlib.sha1(seed.encode("utf-8")).digest()
    r = 90 + (h[0] % 140)
    g = 90 + (h[1] % 140)
    b = 90 + (h[2] % 140)
    return f"#{r:02x}{g:02x}{b:02x}"


def map_wikitext_to_item(
    title: str,
    wikitext: str,
    sprite_data_url: str | None = None,
    source_url: str | None = None,
) -> dict[str, Any]:
    """Map parsed OSRS Wiki item wikitext into Agent's Escape's item definition schema."""
    boxes = parse_infoboxes(wikitext)
    item_box = boxes.get("infobox item") or next(
        (v for k, v in boxes.items() if "item" in k), {}
    )
    bonus_box = boxes.get("infobox bonuses") or next(
        (v for k, v in boxes.items() if "bonus" in k), {}
    )

    name = clean_wikitext_value(_pick_field(item_box, "name") or title) or title
    item_id = slugify_id(name)
    examine = clean_wikitext_value(_pick_field(item_box, "examine") or "")
    if not examine:
        examine = f"{name} imported from the OSRS Wiki."

    stackable_raw = (_pick_field(item_box, "stackable") or "").lower()
    stackable = stackable_raw.startswith("yes") or stackable_raw == "true"

    value = max(1, min(1_000_000, _extract_first_int(_pick_field(item_box, "value", "high"), default=10)))

    # Equipment slot & combat bonuses (full 11-slot OSRS paperdoll)
    raw_slot = clean_wikitext_value(_pick_field(bonus_box, "slot") or "").lower()
    _OSRS_SLOT_MAP = {
        "head": "head",
        "helm": "head",
        "helmet": "head",
        "hat": "head",
        "cape": "cape",
        "neck": "neck",
        "amulet": "neck",
        "necklace": "neck",
        "ammo": "ammo",
        "ammunition": "ammo",
        "weapon": "weapon",
        "2h": "weapon",
        "body": "body",
        "chest": "body",
        "torso": "body",
        "armor": "body",
        "armour": "body",
        "shield": "shield",
        "legs": "legs",
        "hands": "hands",
        "gloves": "hands",
        "bracelet": "hands",
        "feet": "feet",
        "boots": "feet",
        "ring": "ring",
    }
    equip_slot: str | None = _OSRS_SLOT_MAP.get(raw_slot)

    atk_candidates = [
        _extract_first_int(_pick_field(bonus_box, k), 0)
        for k in ("astab", "aslash", "acrush", "amagic", "arange")
    ]
    def_candidates = [
        _extract_first_int(_pick_field(bonus_box, k), 0)
        for k in ("dstab", "dslash", "dcrush", "dmagic", "drange")
    ]
    attack_bonus = max(atk_candidates) if any(atk_candidates) else 0
    strength_bonus = max(
        _extract_first_int(_pick_field(bonus_box, "str"), 0),
        _extract_first_int(_pick_field(bonus_box, "rstr"), 0),
    )
    defense_bonus = max(def_candidates) if any(def_candidates) else 0
    speed_ticks = _extract_first_int(_pick_field(bonus_box, "speed", "aspeed"), 5)
    speed_ticks = max(2, min(10, speed_ticks if speed_ticks > 0 else 5))

    # Tool detection
    lower_name = name.lower()
    tool_tags: list[str] = []
    if "pickaxe" in lower_name:
        tool_tags.append("pickaxe")
    elif re.search(r"\baxe\b", lower_name) and "battleaxe" not in lower_name:
        tool_tags.append("axe")
    elif "fly fishing rod" in lower_name:
        tool_tags.append("fly_fishing_rod")
    elif "fishing rod" in lower_name or "barbarian rod" in lower_name:
        tool_tags.append("fishing_rod")
    elif "lobster pot" in lower_name:
        tool_tags.append("lobster_pot")
    elif "harpoon" in lower_name:
        tool_tags.append("harpoon")
    elif "big fishing net" in lower_name:
        tool_tags.append("big_fishing_net")
    elif "fishing net" in lower_name:
        tool_tags.append("fishing_net")
    elif "hammer" in lower_name and "warhammer" not in lower_name:
        tool_tags.append("hammer")
    elif re.search(r"\bsaw\b", lower_name):
        tool_tags.append("saw")
    elif "tinderbox" in lower_name:
        tool_tags.append("tinderbox")

    tool_tier = 0
    if tool_tags:
        tool_tier = 1
        for prefix, tier in _TIER_BY_PREFIX:
            if prefix in lower_name:
                tool_tier = tier
                break

    # Food / healing detection
    heal_amount = 0
    heal_match = re.search(
        r"(?:heals?|restores?)\s+(\d+)\s+(?:\[\[)?(?:hitpoints?|hp)",
        wikitext,
        flags=re.IGNORECASE,
    )
    if not heal_match:
        heal_match = re.search(r"\{\{health\|(\d+)\}\}", wikitext, flags=re.IGNORECASE)
    if heal_match and not lower_name.startswith("raw "):
        heal_amount = max(0, min(99, int(heal_match.group(1))))

    # Category classification
    if tool_tags:
        category = "tool"
    elif equip_slot in ("weapon", "ammo"):
        category = "weapon"
    elif equip_slot in ("head", "cape", "neck", "body", "shield", "legs", "hands", "feet", "ring"):
        category = "armor"
    elif heal_amount > 0:
        category = "food"
    elif any(w in lower_name for w in ("ore", "logs", "log", "bar", "raw ", "hide", "plank", "seed", "bones")):
        category = "resource"
    elif "coin" in lower_name:
        category = "currency"
    else:
        category = "misc"

    image_file = _extract_image_filename(_pick_field(item_box, "image"))
    if not image_file:
        image_file = f"{name}.png"

    recipes, recipe_wiki_items = parse_recipes(wikitext, item_id, name)

    payload: dict[str, Any] = {
        "item_id": item_id,
        "name": name[:64],
        "category": category,
        "stackable": stackable,
        "equip_slot": equip_slot,
        "tool_tags": tool_tags,
        "tool_tier": tool_tier,
        "attack_bonus": max(-50, min(500, attack_bonus)),
        "strength_bonus": max(-50, min(500, strength_bonus)),
        "defense_bonus": max(-50, min(500, defense_bonus)),
        "speed_ticks": speed_ticks,
        "heal_hp": heal_amount,
        "heal_amount": heal_amount,
        "value": value,
        "description": examine[:240],
    }
    return {
        "kind": "item",
        "wiki_title": title,
        "source_url": source_url or f"https://oldschool.runescape.wiki/w/{title.replace(' ', '_')}",
        "image_file": image_file,
        "sprite_data_url": sprite_data_url,
        "payload": payload,
        "recipes": recipes,
        "recipe_wiki_items": recipe_wiki_items,
    }


def _extract_recipe_templates(wikitext: str) -> list[dict[str, str]]:
    """Extract all {{Recipe|...}} template blocks from MediaWiki wikitext."""
    templates: list[dict[str, str]] = []
    idx = 0
    n = len(wikitext)
    while idx < n:
        start = wikitext.find("{{", idx)
        if start == -1:
            break
        depth = 0
        pos = start
        end = -1
        while pos < n - 1:
            two = wikitext[pos : pos + 2]
            if two == "{{":
                depth += 1
                pos += 2
            elif two == "}}":
                depth -= 1
                pos += 2
                if depth == 0:
                    end = pos
                    break
            else:
                pos += 1
        if end == -1:
            break

        block = wikitext[start + 2 : end - 2]
        parts: list[str] = []
        buf: list[str] = []
        b_depth = 0
        sq_depth = 0
        i = 0
        blen = len(block)
        while i < blen:
            two = block[i : i + 2]
            if two == "{{":
                b_depth += 1
                buf.append(two)
                i += 2
            elif two == "}}" and b_depth > 0:
                b_depth -= 1
                buf.append(two)
                i += 2
            elif two == "[[":
                sq_depth += 1
                buf.append(two)
                i += 2
            elif two == "]]" and sq_depth > 0:
                sq_depth -= 1
                buf.append(two)
                i += 2
            elif block[i] == "|" and b_depth == 0 and sq_depth == 0:
                parts.append("".join(buf))
                buf = []
                i += 1
            else:
                buf.append(block[i])
                i += 1
        parts.append("".join(buf))

        if parts:
            tpl_name = re.sub(r"\s+", " ", parts[0].strip().lower())
            if tpl_name == "recipe":
                fields: dict[str, str] = {}
                for part in parts[1:]:
                    if "=" in part:
                        k, v = part.split("=", 1)
                        key = k.strip().lower()
                        if key and key not in fields:
                            fields[key] = v.strip()
                if fields:
                    templates.append(fields)
        idx = end
    return templates


def parse_recipes(
    wikitext: str,
    output_item_id: str,
    output_name: str,
    max_recipes: int = 3,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """
    Parse OSRS Wiki {{Recipe|...}} templates that produce `output_item_id`.

    Returns (recipes, recipe_wiki_items) where each recipe matches RecipeRegistry's
    schema (id, name, skill, req_level, station_kinds, requires_tool_tag, inputs,
    output_item, output_qty, xp) and recipe_wiki_items maps each input item_id to
    its OSRS Wiki page title for auto-importing missing ingredients.
    """
    templates = _extract_recipe_templates(wikitext)
    if not templates:
        return ([], [])

    recipes: list[dict[str, Any]] = []
    wiki_items_by_id: dict[str, str] = {}
    seen_signatures: set[tuple[str, tuple[tuple[str, int], ...]]] = set()

    for fields in templates:
        if len(recipes) >= max_recipes:
            break

        # Ensure this recipe actually produces the target item (not a "Used in" recipe)
        out_raw = clean_wikitext_value(
            fields.get("output1") or fields.get("output") or fields.get("name") or ""
        )
        if not out_raw:
            continue
        out_slug = slugify_id(out_raw)
        if out_slug != output_item_id:
            continue

        # Parse input materials (mat1/qty1 .. mat8/qty8)
        inputs: dict[str, int] = {}
        local_wiki_items: dict[str, str] = {}
        self_referential = False
        for i in range(1, 9):
            mat_raw = fields.get(f"mat{i}")
            if not mat_raw:
                continue
            mat_clean = clean_wikitext_value(mat_raw).strip()
            if not mat_clean or mat_clean.lower() in ("none", "n/a"):
                continue
            mat_id = slugify_id(mat_clean)
            if not mat_id:
                continue
            if mat_id == output_item_id:
                self_referential = True
                break
            qty_raw = fields.get(f"qty{i}") or "1"
            qty = max(1, min(1000, _extract_first_int(qty_raw, default=1)))
            inputs[mat_id] = inputs.get(mat_id, 0) + qty
            local_wiki_items[mat_id] = mat_clean

        if self_referential or not inputs:
            continue

        # Parse skill, level, XP
        raw_skill = clean_wikitext_value(
            fields.get("skill1") or fields.get("skill") or ""
        ).lower()
        fac_raw = clean_wikitext_value(
            fields.get("facilities") or fields.get("facility") or ""
        ).lower()
        tools_raw = clean_wikitext_value(
            fields.get("tools") or fields.get("tool") or ""
        ).lower()

        if "smith" in raw_skill:
            skill = "smithing"
        elif "cook" in raw_skill:
            skill = "cooking"
        elif raw_skill:
            # Crafting, Fletching, Construction, Herblore, Runecraft, etc. -> crafting
            skill = "crafting"
        elif "anvil" in fac_raw or "furnace" in fac_raw:
            skill = "smithing"
        elif "range" in fac_raw or "fire" in fac_raw:
            skill = "cooking"
        else:
            skill = "crafting"

        req_level = max(
            1,
            min(
                99,
                _extract_first_int(
                    fields.get("skill1lvl") or fields.get("level") or fields.get("lvl"),
                    default=1,
                ),
            ),
        )
        xp = max(
            5,
            min(
                50000,
                _extract_first_int(
                    fields.get("skill1exp") or fields.get("xp") or fields.get("exp"),
                    default=max(15, req_level * 3),
                ),
            ),
        )

        # Map facilities -> station_kinds
        station_kinds: list[str] = []
        if "anvil" in fac_raw:
            station_kinds.append("anvil")
        if "furnace" in fac_raw:
            station_kinds.append("furnace")
        if "range" in fac_raw or "fire" in fac_raw or "campfire" in fac_raw:
            if "campfire" not in station_kinds:
                station_kinds.append("campfire")
            if "furnace" not in station_kinds:
                station_kinds.append("furnace")
        if any(w in fac_raw for w in ("workbench", "sawmill", "loom", "spinning", "pottery")):
            station_kinds.extend(["workbench", "sawmill_bench"])

        if not station_kinds:
            if skill == "cooking":
                station_kinds = ["campfire", "furnace"]
            elif skill == "smithing":
                station_kinds = ["furnace"] if output_item_id.endswith("_bar") else ["anvil"]

        # Map tools -> supported tool_tags only
        requires_tool_tag = ""
        if "hammer" in tools_raw:
            requires_tool_tag = "hammer"
        elif "saw" in tools_raw:
            requires_tool_tag = "saw"
        elif skill == "smithing" and "anvil" in station_kinds:
            requires_tool_tag = "hammer"

        output_qty = max(
            1,
            min(
                100,
                _extract_first_int(
                    fields.get("output1qty") or fields.get("outputqty") or "1",
                    default=1,
                ),
            ),
        )

        sig = (skill, tuple(sorted(inputs.items())))
        if sig in seen_signatures:
            continue
        seen_signatures.add(sig)

        recipe_id = output_item_id if not recipes else f"{output_item_id}_{len(recipes) + 1}"
        recipe_id = recipe_id[:48].strip("_")
        recipes.append(
            {
                "id": recipe_id,
                "name": output_name[:64],
                "skill": skill,
                "req_level": req_level,
                "station_kinds": station_kinds,
                "requires_tool_tag": requires_tool_tag,
                "inputs": inputs,
                "output_item": output_item_id,
                "output_qty": output_qty,
                "xp": xp,
            }
        )
        for mid, wtitle in local_wiki_items.items():
            wiki_items_by_id.setdefault(mid, wtitle)

    recipe_wiki_items = [
        {"item_id": mid, "wiki_title": wtitle}
        for mid, wtitle in wiki_items_by_id.items()
    ]
    return (recipes, recipe_wiki_items)


_IGNORED_DROP_PREFIXES: tuple[str, ...] = (
    "nothing",
    "clue scroll",
    "brimstone key",
    "larran's key",
    "ancient shard",
    "dark totem",
    "ensouled ",
    "long bone",
    "curved bone",
    "champion scroll",
    "jar of ",
    "pet ",
)


def _parse_drop_quantity(raw: str | None) -> tuple[int, int]:
    if not raw:
        return (1, 1)
    cleaned = clean_wikitext_value(str(raw)).replace(",", "")
    nums = [int(m) for m in re.findall(r"\d+", cleaned)]
    if not nums:
        return (1, 1)
    if len(nums) == 1:
        q = max(1, min(100000, nums[0]))
        return (q, q)
    lo = max(1, min(100000, min(nums[0], nums[-1])))
    hi = max(lo, min(100000, max(nums[0], nums[-1])))
    return (lo, hi)


def _parse_drop_rarity(raw: str | None) -> float:
    if not raw:
        return 0.1
    s = clean_wikitext_value(str(raw)).strip().lower()
    if "always" in s:
        return 1.0
    m = re.search(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", s.replace(",", ""))
    if m:
        try:
            num = float(m.group(1))
            den = float(m.group(2))
            if den > 0:
                return round(max(0.002, min(1.0, num / den)), 4)
        except ValueError:
            pass
    if "very rare" in s:
        return 0.005
    if "rare" in s:
        return 0.02
    if "uncommon" in s:
        return 0.08
    if "common" in s:
        return 0.25
    return 0.08


def parse_drops_lines(wikitext: str, max_drops: int = 8) -> list[dict[str, Any]]:
    """
    Parse {{DropsLine|name=...|quantity=...|rarity=...}} templates from an OSRS Wiki monster page.
    Returns up to `max_drops` deduplicated entries prioritized by Always + highest chance.
    """
    raw_entries: dict[str, dict[str, Any]] = {}
    idx = 0
    n = len(wikitext)

    while idx < n:
        start = wikitext.find("{{", idx)
        if start == -1:
            break
        depth = 0
        pos = start
        end = -1
        while pos < n - 1:
            two = wikitext[pos : pos + 2]
            if two == "{{":
                depth += 1
                pos += 2
            elif two == "}}":
                depth -= 1
                pos += 2
                if depth == 0:
                    end = pos
                    break
            else:
                pos += 1
        if end == -1:
            break
        idx = end

        block = wikitext[start + 2 : end - 2]
        first_pipe = block.find("|")
        if first_pipe == -1:
            continue
        tpl_name = re.sub(r"\s+", " ", block[:first_pipe].strip().lower())
        if not tpl_name.startswith("dropsline"):
            continue

        # Split top-level pipes inside DropsLine
        fields: dict[str, str] = {}
        buf: list[str] = []
        b_depth = 0
        sq_depth = 0
        i = first_pipe + 1
        blen = len(block)
        parts: list[str] = []
        while i < blen:
            two = block[i : i + 2]
            if two == "{{":
                b_depth += 1
                buf.append(two)
                i += 2
            elif two == "}}" and b_depth > 0:
                b_depth -= 1
                buf.append(two)
                i += 2
            elif two == "[[":
                sq_depth += 1
                buf.append(two)
                i += 2
            elif two == "]]" and sq_depth > 0:
                sq_depth -= 1
                buf.append(two)
                i += 2
            elif block[i] == "|" and b_depth == 0 and sq_depth == 0:
                parts.append("".join(buf))
                buf = []
                i += 1
            else:
                buf.append(block[i])
                i += 1
        parts.append("".join(buf))

        for part in parts:
            if "=" in part:
                k, v = part.split("=", 1)
                fields[k.strip().lower()] = v.strip()

        raw_name = clean_wikitext_value(fields.get("name", ""))
        if not raw_name:
            continue
        lower_name = raw_name.lower()
        if any(lower_name.startswith(pref) for pref in _IGNORED_DROP_PREFIXES):
            continue

        item_id = "coins" if lower_name == "coins" else slugify_id(raw_name)
        min_qty, max_qty = _parse_drop_quantity(fields.get("quantity"))
        chance = _parse_drop_rarity(fields.get("rarity"))

        prev = raw_entries.get(item_id)
        if prev is None or chance > prev["chance"]:
            raw_entries[item_id] = {
                "wiki_name": raw_name,
                "item_id": item_id,
                "min_qty": min_qty,
                "max_qty": max_qty,
                "chance": chance,
            }

    ranked = sorted(
        raw_entries.values(),
        key=lambda e: (1 if e["chance"] >= 0.999 else 0, e["chance"], e["item_id"] == "coins"),
        reverse=True,
    )
    return ranked[: max(1, int(max_drops))]


def map_wikitext_to_npc(
    title: str,
    wikitext: str,
    sprite_data_url: str | None = None,
    source_url: str | None = None,
    max_drops: int = 8,
) -> dict[str, Any]:
    """Map parsed OSRS Wiki monster/NPC wikitext into Agent's Escape's NPC type schema."""
    boxes = parse_infoboxes(wikitext)
    mon_box = boxes.get("infobox monster") or next(
        (v for k, v in boxes.items() if "monster" in k or "npc" in k), {}
    )

    name = clean_wikitext_value(_pick_field(mon_box, "name") or title) or title
    type_id = slugify_id(name)
    examine = clean_wikitext_value(_pick_field(mon_box, "examine") or "")
    if not examine:
        examine = f"{name} imported from the OSRS Wiki."

    max_hp = max(1, min(10000, _extract_first_int(_pick_field(mon_box, "hitpoints", "hp"), default=10)))
    attack_lvl = max(1, min(99, _extract_first_int(_pick_field(mon_box, "att", "attack"), default=2)))
    defense_lvl = max(1, min(99, _extract_first_int(_pick_field(mon_box, "def", "defence"), default=2)))
    max_hit = max(1, min(500, _extract_first_int(_pick_field(mon_box, "max hit", "maxhit"), default=2)))
    attack_speed = max(
        1, min(30, _extract_first_int(_pick_field(mon_box, "attack speed", "aspeed"), default=4))
    )
    respawn_ticks = max(
        10, min(10000, _extract_first_int(_pick_field(mon_box, "respawn"), default=35))
    )
    agg_raw = (_pick_field(mon_box, "aggressive") or "").lower()
    aggressive = agg_raw.startswith("yes") or agg_raw == "true"

    image_file = _extract_image_filename(_pick_field(mon_box, "image"))
    if not image_file:
        image_file = f"{name}.png"

    parsed_drops = parse_drops_lines(wikitext, max_drops=max_drops)
    if parsed_drops:
        drops = [
            {
                "item_id": d["item_id"],
                "min_qty": d["min_qty"],
                "max_qty": d["max_qty"],
                "chance": d["chance"],
            }
            for d in parsed_drops
        ]
        drop_wiki_items = [
            {"item_id": d["item_id"], "wiki_title": d["wiki_name"]}
            for d in parsed_drops
            if d["item_id"] != "coins"
        ]
    else:
        # Fallback scaled coin drop when a wiki page has no DropsLine rows
        min_coins = max(1, max_hp // 4)
        max_coins = max(min_coins + 2, max_hp)
        drops = [{"item_id": "coins", "min_qty": min_coins, "max_qty": max_coins, "chance": 0.85}]
        drop_wiki_items = []

    payload: dict[str, Any] = {
        "type_id": type_id,
        "name": name[:64],
        "visual_role": "monster",
        "color": _deterministic_hex_color(type_id),
        "behavior": "wander",
        "wander_radius": 3,
        "aggressive": aggressive,
        "aggro_radius": 3,
        "combat_capable": True,
        "max_hp": max_hp,
        "attack_lvl": attack_lvl,
        "defense_lvl": defense_lvl,
        "max_hit": max_hit,
        "attack_speed_ticks": attack_speed,
        "respawn_ticks": respawn_ticks,
        "description": examine[:256],
        "drops": drops,
    }
    return {
        "kind": "npc",
        "wiki_title": title,
        "source_url": source_url or f"https://oldschool.runescape.wiki/w/{title.replace(' ', '_')}",
        "image_file": image_file,
        "sprite_data_url": sprite_data_url,
        "drop_wiki_items": drop_wiki_items,
        "payload": payload,
    }


_KNOWN_ORE_YIELDS: dict[str, tuple[str, int, int]] = {
    "copper": ("Copper ore", 1, 18),
    "tin": ("Tin ore", 1, 18),
    "iron": ("Iron ore", 15, 35),
    "silver": ("Silver ore", 20, 40),
    "coal": ("Coal", 30, 50),
    "gold": ("Gold ore", 40, 65),
    "mithril": ("Mithril ore", 55, 80),
    "adamantite": ("Adamantite ore", 70, 95),
    "adamant": ("Adamantite ore", 70, 95),
    "runite": ("Runite ore", 85, 125),
    "rune": ("Runite ore", 85, 125),
}

_KNOWN_TREE_YIELDS: dict[str, tuple[str, int, int]] = {
    "oak": ("Oak logs", 15, 38),
    "willow": ("Willow logs", 30, 68),
    "teak": ("Teak logs", 35, 85),
    "maple": ("Maple logs", 45, 100),
    "mahogany": ("Mahogany logs", 50, 125),
    "yew": ("Yew logs", 60, 175),
    "magic": ("Magic logs", 75, 250),
    "redwood": ("Redwood logs", 90, 380),
}

_KNOWN_FISH_YIELDS: dict[str, tuple[str, int, int]] = {
    "shrimp": ("Raw shrimps", 1, 10),
    "sardine": ("Raw sardine", 5, 20),
    "herring": ("Raw herring", 10, 30),
    "anchov": ("Raw anchovies", 15, 40),
    "trout": ("Raw trout", 20, 50),
    "pike": ("Raw pike", 25, 60),
    "salmon": ("Raw salmon", 30, 70),
    "tuna": ("Raw tuna", 35, 80),
    "lobster": ("Raw lobster", 40, 90),
    "bass": ("Raw bass", 46, 100),
    "swordfish": ("Raw swordfish", 50, 100),
    "monkfish": ("Raw monkfish", 62, 120),
    "karambwan": ("Raw karambwan", 65, 50),
    "shark": ("Raw shark", 76, 110),
    "anglerfish": ("Raw anglerfish", 82, 120),
}


def map_wikitext_to_resource(
    title: str,
    wikitext: str,
    sprite_data_url: str | None = None,
    source_url: str | None = None,
) -> dict[str, Any]:
    """Map parsed OSRS Wiki resource wikitext (rocks, trees, fishing spots) into Agent's Escape's asset schema."""
    boxes = parse_infoboxes(wikitext)
    res_box = (
        boxes.get("infobox rock")
        or boxes.get("infobox tree")
        or boxes.get("infobox scenery")
        or boxes.get("infobox fishing spot")
        or next((v for k, v in boxes.items() if any(w in k for w in ("rock", "tree", "scenery", "fish", "object"))), {})
    )

    name = clean_wikitext_value(_pick_field(res_box, "name") or title) or title
    kind_slug = slugify_id(name)
    examine = clean_wikitext_value(_pick_field(res_box, "examine") or "")
    if not examine:
        examine = f"{name} imported from the OSRS Wiki."

    # Classify resource category & skill (infobox template -> title/name -> whole-word wikitext)
    lower_title = f"{title} {name}".lower()
    lower_body = wikitext[:1000].lower()

    def _detect_resource_category() -> str:
        # 1. Explicit infobox template name wins
        if any("tree" in k for k in boxes):
            return "tree"
        if any("rock" in k for k in boxes):
            return "ore"
        if any("fish" in k for k in boxes):
            return "fishing"
        # 2. Whole-word match on title/name
        if re.search(r"\b(?:trees?|oak|willow|teak|maple|mahogany|yew|magic|redwood)\b", lower_title):
            return "tree"
        if re.search(r"\b(?:rocks?|veins?|ores?|coal|copper|tin|iron|silver|gold|mithril|adamantite|adamant|runite)\b", lower_title):
            return "ore"
        if re.search(r"\b(?:fishing|shrimps?|sardine|herring|anchov\w*|trout|pike|salmon|tuna|lobster|bass|swordfish|monkfish|karambwan|shark|anglerfish)\b", lower_title):
            return "fishing"
        # 3. Whole-word skill mention in page intro
        if re.search(r"\bwoodcutting\b", lower_body):
            return "tree"
        if re.search(r"\bmining\b", lower_body):
            return "ore"
        if re.search(r"\bfishing\b", lower_body):
            return "fishing"
        return "ore"

    asset_category = _detect_resource_category()
    if asset_category == "ore":
        skill = "mining"
        tool_tag = "pickaxe"
        default_color = "#64748b"
        deplete_chance = 1.0
        depleted_name = f"Depleted {name}"
    elif asset_category == "tree":
        skill = "woodcutting"
        tool_tag = "axe"
        default_color = "#2d6a4f"
        deplete_chance = 0.25
        depleted_name = f"{name} Stump"
    else:
        skill = "fishing"
        tool_tag = "fishing_net"
        default_color = "#0284c7"
        deplete_chance = 0.15
        depleted_name = "Calm Water"

    # Extract level requirement (infobox -> SCP template -> prose -> known OSRS table)
    req_level = _extract_first_int(
        _pick_field(res_box, "level", "mining", "woodcutting", "fishing", "req"),
        default=0,
    )
    if req_level <= 0:
        m_scp = re.search(r"\{\{scp\|(?:mining|woodcutting|fishing)\|(\d+)", wikitext, flags=re.IGNORECASE)
        if m_scp:
            req_level = int(m_scp.group(1))
    if req_level <= 0:
        m_lvl = re.search(
            r"(?:level|lvl)\s+(\d{1,2})\s+(?:\[\[)?(?:mining|woodcutting|fishing)",
            wikitext,
            flags=re.IGNORECASE,
        )
        if m_lvl:
            req_level = int(m_lvl.group(1))

    # Extract XP
    xp = _extract_first_int(_pick_field(res_box, "exp", "xp", "experience"), default=0)
    if xp <= 0:
        m_xp = re.search(
            r"(\d+(?:\.\d+)?)\s+(?:\[\[)?(?:mining|woodcutting|fishing)\s+(?:experience|xp)",
            wikitext,
            flags=re.IGNORECASE,
        )
        if m_xp:
            xp = max(1, int(round(float(m_xp.group(1)))))

    # Determine yield wiki title + fallback level/XP from known OSRS tables
    raw_yield = clean_wikitext_value(_pick_field(res_box, "item", "ore", "logs", "log", "fish", "yield") or "")
    yield_wiki_title = raw_yield or ""
    lower_name = f"{title} {name}".lower()

    if asset_category == "ore":
        for key, (ore_title, def_lvl, def_xp) in _KNOWN_ORE_YIELDS.items():
            if key in lower_name:
                if not yield_wiki_title:
                    yield_wiki_title = ore_title
                if req_level <= 0:
                    req_level = def_lvl
                if xp <= 0:
                    xp = def_xp
                break
        if not yield_wiki_title:
            base = re.sub(r"\b(?:rocks?|veins?|ore)\b", "", name, flags=re.IGNORECASE).strip()
            yield_wiki_title = f"{base} ore".strip() if base else "Copper ore"
    elif asset_category == "tree":
        for key, (log_title, def_lvl, def_xp) in _KNOWN_TREE_YIELDS.items():
            if key in lower_name:
                if not yield_wiki_title:
                    yield_wiki_title = log_title
                if req_level <= 0:
                    req_level = def_lvl
                if xp <= 0:
                    xp = def_xp
                break
        if not yield_wiki_title:
            base = re.sub(r"\btree\b", "", name, flags=re.IGNORECASE).strip()
            yield_wiki_title = f"{base} logs".strip() if base else "Logs"
    else:
        for key, (fish_title, def_lvl, def_xp) in _KNOWN_FISH_YIELDS.items():
            if key in lower_name:
                if not yield_wiki_title:
                    yield_wiki_title = fish_title
                if req_level <= 0:
                    req_level = def_lvl
                if xp <= 0:
                    xp = def_xp
                break
        if not yield_wiki_title:
            yield_wiki_title = "Raw shrimps"

    req_level = max(1, min(99, req_level if req_level > 0 else 1))
    xp = max(5, min(10000, xp if xp > 0 else max(15, req_level * 2)))
    yield_item_id = slugify_id(yield_wiki_title)

    # Respawn ticks (OSRS wiki lists seconds in respawn; convert to 0.6s ticks, clamped)
    respawn_sec = _extract_first_int(_pick_field(res_box, "respawn"), default=0)
    respawn_ticks = max(15, min(600, int(round(respawn_sec / 0.6)))) if respawn_sec > 0 else max(20, min(200, 20 + req_level))

    image_file = _extract_image_filename(_pick_field(res_box, "image"))
    if not image_file:
        image_file = f"{name}.png"

    payload: dict[str, Any] = {
        "kind": kind_slug,
        "name": name[:64],
        "asset_category": asset_category,
        "color": default_color,
        "blocks_movement": asset_category != "fishing",
        "interact_range": 1,
        "description": examine[:200],
        "skill": skill,
        "req_level": req_level,
        "tool_tag": tool_tag,
        "yield_item": yield_item_id,
        "xp": xp,
        "cycle_ticks": 4 if req_level >= 30 else 3,
        "base_success": round(max(0.15, 0.50 - (req_level * 0.003)), 3),
        "level_bonus_per_lvl": 0.012,
        "deplete_chance": deplete_chance,
        "respawn_ticks": respawn_ticks,
        "depleted_name": depleted_name[:64],
    }
    return {
        "kind": "resource",
        "wiki_title": title,
        "source_url": source_url or f"https://oldschool.runescape.wiki/w/{title.replace(' ', '_')}",
        "image_file": image_file,
        "sprite_data_url": sprite_data_url,
        "yield_wiki_title": yield_wiki_title,
        "payload": payload,
    }


class OSRSWikiImporter:
    """Async OSRS Wiki API client with polite User-Agent and local disk caching."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        api_url: str = OSRS_WIKI_API_URL,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_url = api_url
        self.timeout_seconds = timeout_seconds
        self.transport = transport
        self.cache_dir = cache_dir
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "headers": {"User-Agent": OSRS_WIKI_USER_AGENT},
            "timeout": self.timeout_seconds,
            "follow_redirects": True,
        }
        if self.transport is not None:
            kwargs["transport"] = self.transport
        return httpx.AsyncClient(**kwargs)

    def _cache_path(self, namespace: str, key: str, ext: str) -> Path | None:
        if self.cache_dir is None:
            return None
        digest = hashlib.sha1(key.lower().encode("utf-8")).hexdigest()[:16]
        safe = slugify_id(key, max_len=32)
        sub = self.cache_dir / namespace
        sub.mkdir(parents=True, exist_ok=True)
        return sub / f"{safe}_{digest}.{ext}"

    async def search(self, query: str, limit: int = 12) -> list[dict[str, str]]:
        q = query.strip()
        if not q:
            return []
        clamped = max(1, min(25, int(limit)))
        async with self._client() as client:
            resp = await client.get(
                self.api_url,
                params={
                    "action": "opensearch",
                    "search": q,
                    "limit": clamped,
                    "namespace": 0,
                    "format": "json",
                },
            )
            resp.raise_for_status()
            data = resp.json()
        if not isinstance(data, list) or len(data) < 2:
            return []
        titles = data[1] if isinstance(data[1], list) else []
        urls = data[3] if len(data) > 3 and isinstance(data[3], list) else []
        out: list[dict[str, str]] = []
        for idx, t in enumerate(titles):
            url = urls[idx] if idx < len(urls) else f"https://oldschool.runescape.wiki/w/{str(t).replace(' ', '_')}"
            out.append({"title": str(t), "url": str(url)})
        return out

    async def fetch_page_wikitext(self, title: str) -> tuple[str, str]:
        """Fetch (resolved_title, wikitext) for a wiki page, using local disk cache if present."""
        cpath = self._cache_path("pages", title, "json")
        if cpath is not None and cpath.is_file():
            try:
                cached = json.loads(cpath.read_text(encoding="utf-8"))
                return str(cached["title"]), str(cached["wikitext"])
            except Exception:
                pass

        async with self._client() as client:
            resp = await client.get(
                self.api_url,
                params={
                    "action": "query",
                    "titles": title,
                    "redirects": 1,
                    "prop": "revisions",
                    "rvprop": "content",
                    "rvslots": "main",
                    "format": "json",
                    "formatversion": 2,
                },
            )
            resp.raise_for_status()
            data = resp.json()

        pages = data.get("query", {}).get("pages", [])
        if not pages or pages[0].get("missing"):
            raise LookupError(f"OSRS Wiki page '{title}' not found.")

        page = pages[0]
        resolved_title = str(page.get("title", title))
        revs = page.get("revisions", [])
        if not revs:
            raise LookupError(f"OSRS Wiki page '{resolved_title}' has no content.")
        wikitext = str(revs[0].get("slots", {}).get("main", {}).get("content", ""))

        if cpath is not None:
            try:
                cpath.write_text(
                    json.dumps({"title": resolved_title, "wikitext": wikitext}, ensure_ascii=False),
                    encoding="utf-8",
                )
            except OSError:
                pass

        return resolved_title, wikitext

    async def fetch_image_data_url(self, image_filename: str, thumb_width: int = 64) -> str | None:
        """Download a wiki File: PNG and return a base64 PNG data URL (cached locally)."""
        fname = image_filename.strip()
        if not fname:
            return None
        cache_key = fname if thumb_width == 64 else f"{fname}_w{thumb_width}"
        cpath = self._cache_path("icons", cache_key, "png")
        if cpath is not None and cpath.is_file():
            raw_bytes = cpath.read_bytes()
            if raw_bytes.startswith(_PNG_MAGIC):
                return "data:image/png;base64," + base64.b64encode(raw_bytes).decode("ascii")

        file_title = fname if fname.lower().startswith("file:") else f"File:{fname}"
        async with self._client() as client:
            resp = await client.get(
                self.api_url,
                params={
                    "action": "query",
                    "titles": file_title,
                    "redirects": 1,
                    "prop": "imageinfo",
                    "iiprop": "url|mime",
                    "iiurlwidth": thumb_width,
                    "format": "json",
                    "formatversion": 2,
                },
            )
            resp.raise_for_status()
            data = resp.json()

            pages = data.get("query", {}).get("pages", [])
            if not pages or pages[0].get("missing"):
                return None
            iinfo = (pages[0].get("imageinfo") or [{}])[0]
            img_url = iinfo.get("thumburl") or iinfo.get("url")
            if not img_url:
                return None

            img_resp = await client.get(str(img_url))
            img_resp.raise_for_status()
            raw_bytes = img_resp.content
            if not raw_bytes.startswith(_PNG_MAGIC):
                return None

        if cpath is not None:
            try:
                cpath.write_bytes(raw_bytes)
            except OSError:
                pass

        return "data:image/png;base64," + base64.b64encode(raw_bytes).decode("ascii")

    async def preview(self, title: str, kind: str = "item", fetch_sprite: bool = True) -> dict[str, Any]:
        """Fetch and map a single OSRS Wiki page into an Agent's Escape item, NPC, or resource preview."""
        norm_kind = kind.strip().lower()
        if norm_kind not in ("item", "npc", "resource"):
            raise ValueError("kind must be 'item', 'npc', or 'resource'.")

        resolved_title, wikitext = await self.fetch_page_wikitext(title)
        if norm_kind == "item":
            mapped = map_wikitext_to_item(resolved_title, wikitext)
        elif norm_kind == "npc":
            mapped = map_wikitext_to_npc(resolved_title, wikitext)
        else:
            mapped = map_wikitext_to_resource(resolved_title, wikitext)
        if fetch_sprite and mapped.get("image_file"):
            try:
                mapped["sprite_data_url"] = await self.fetch_image_data_url(str(mapped["image_file"]))
            except Exception:
                mapped["sprite_data_url"] = None
        return mapped

    async def preview_batch(
        self,
        titles: list[str],
        kind: str = "item",
        fetch_sprite: bool = True,
        delay_seconds: float = 0.15,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for idx, raw_title in enumerate(titles):
            t = raw_title.strip()
            if not t:
                continue
            if idx > 0 and delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            try:
                mapped = await self.preview(t, kind=kind, fetch_sprite=fetch_sprite)
                results.append({"ok": True, "query": t, **mapped})
            except Exception as exc:
                results.append({"ok": False, "query": t, "error": str(exc)})
        return results

    async def fetch_sprite_for_spec(self, spec: dict[str, Any]) -> tuple[str | None, str | None]:
        """
        Resolve and fetch a single PNG data URL for a sprite pack spec.
        Tries direct File: candidates first (1 API call), then falls back to fetching
        page wikitext and extracting the infobox PNG filename.
        Returns (data_url, source_label).
        """
        thumb_width = int(spec.get("thumb_width", 96))
        for candidate in spec.get("file_candidates", ()):
            try:
                data_url = await self.fetch_image_data_url(str(candidate), thumb_width=thumb_width)
                if data_url:
                    return data_url, str(candidate)
            except Exception:
                continue

        for title in spec.get("wiki_titles", ()):
            try:
                resolved_title, wikitext = await self.fetch_page_wikitext(str(title))
                fname = extract_any_image_filename(wikitext)
                if not fname:
                    continue
                data_url = await self.fetch_image_data_url(fname, thumb_width=thumb_width)
                if data_url:
                    return data_url, f"{resolved_title} ({fname})"
            except Exception:
                continue

        return None, None

    async def fetch_sprite_pack(
        self,
        pack: str = "ashbrook_core",
        *,
        categories: list[str] | None = None,
        existing_by_kind: dict[str, set[str]] | None = None,
        overwrite: bool = False,
        delay_seconds: float = 0.12,
    ) -> list[dict[str, Any]]:
        """
        Fetch a curated pack of OSRS Wiki sprites for Ashbrook Vale's assets, NPCs,
        inhabitant skins, and starter items.
        """
        specs = list_sprite_pack_specs(pack=pack, categories=categories)
        existing = existing_by_kind or {}
        results: list[dict[str, Any]] = []
        fetched_network_steps = 0

        for spec in specs:
            tk = str(spec["target_kind"])
            tid = str(spec["target_id"])
            if not overwrite and tid in existing.get(tk, set()):
                results.append(
                    {
                        "status": "skipped",
                        "target_kind": tk,
                        "target_id": tid,
                        "label": spec.get("label", tid),
                        "reason": "already_assigned",
                    }
                )
                continue

            if fetched_network_steps > 0 and delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            fetched_network_steps += 1

            data_url, source = await self.fetch_sprite_for_spec(spec)
            if data_url:
                results.append(
                    {
                        "status": "fetched",
                        "target_kind": tk,
                        "target_id": tid,
                        "label": spec.get("label", tid),
                        "source": source or "",
                        "data_url": data_url,
                    }
                )
            else:
                results.append(
                    {
                        "status": "failed",
                        "target_kind": tk,
                        "target_id": tid,
                        "label": spec.get("label", tid),
                        "error": "No matching PNG image found on OSRS Wiki.",
                    }
                )
        return results


# ------------------------------------------------------------------
# Curated Ashbrook Vale OSRS Wiki Sprite Pack Manifest
# ------------------------------------------------------------------
def _pack_entry(
    target_kind: str,
    target_id: str,
    wiki_titles: tuple[str, ...],
    file_candidates: tuple[str, ...] = (),
    thumb_width: int = 96,
    label: str | None = None,
) -> dict[str, Any]:
    return {
        "target_kind": target_kind,
        "target_id": target_id,
        "label": label or target_id.replace("_", " ").title(),
        "wiki_titles": wiki_titles,
        "file_candidates": file_candidates,
        "thumb_width": thumb_width,
    }


ASHBROOK_SPRITE_PACK: dict[str, tuple[dict[str, Any], ...]] = {
    "assets": (
        _pack_entry("asset", "tree", ("Tree", "Evergreen"), ("Tree.png", "Evergreen.png"), 128, "Pine Tree"),
        _pack_entry("asset", "oak_tree", ("Oak", "Oak tree"), ("Oak.png", "Oak tree.png"), 128, "Oak Tree"),
        _pack_entry("asset", "copper_rock", ("Copper rocks",), ("Copper rocks.png",), 96, "Copper Vein"),
        _pack_entry("asset", "tin_rock", ("Tin rocks",), ("Tin rocks.png",), 96, "Tin Vein"),
        _pack_entry("asset", "bank_chest", ("Bank chest", "Bank booth"), ("Bank chest.png", "Bank booth.png"), 112, "Bank Chest"),
        _pack_entry("asset", "shrine", ("Altar", "Chaos altar"), ("Altar.png",), 128, "Shrine of the Oath"),
        _pack_entry("asset", "anvil", ("Anvil",), ("Anvil.png",), 96, "Anvil"),
        _pack_entry("asset", "furnace", ("Furnace",), ("Furnace.png",), 112, "Furnace"),
        _pack_entry("asset", "shop_counter", ("General store", "Crafting stall", "Baker's stall"), ("Baker's stall.png", "Crafting stall.png"), 112, "Shop Counter"),
        _pack_entry("asset", "notice_board", ("Noticeboard", "Signpost"), ("Noticeboard.png", "Signpost.png"), 112, "Notice Board"),
        _pack_entry("asset", "signpost", ("Signpost",), ("Signpost.png",), 96, "Signpost"),
        _pack_entry("asset", "lantern", ("Lantern", "Lamppost"), ("Lamppost.png", "Bullseye lantern (lit) detail.png"), 96, "Lantern"),
        _pack_entry("asset", "sawmill_bench", ("Workbench", "Wooden workbench"), ("Wooden workbench.png", "Workbench.png"), 112, "Sawmill Bench"),
        _pack_entry("asset", "campfire", ("Fire", "Campfire"), ("Fire.png",), 96, "Campfire"),
        _pack_entry("asset", "workbench", ("Wooden workbench", "Workbench"), ("Wooden workbench.png", "Workbench.png"), 112, "Workbench"),
        _pack_entry("asset", "well", ("Well",), ("Well.png",), 112, "Well"),
        _pack_entry("asset", "storage_crate", ("Crate",), ("Crate.png",), 96, "Storage Crate"),
        _pack_entry("asset", "wooden_fence", ("Fence",), ("Fence.png",), 96, "Wooden Fence"),
    ),
    "npcs": (
        _pack_entry("npc", "cow", ("Cow",), ("Cow.png",), 112, "Pasture Cow"),
        _pack_entry("npc", "goblin", ("Goblin",), ("Goblin.png",), 112, "Goblin"),
        _pack_entry("npc", "guard", ("Guard",), ("Guard.png",), 112, "Ashbrook Guard"),
        _pack_entry("npc", "shopkeeper", ("Shop keeper", "Shop assistant"), ("Shop keeper.png", "Shop assistant.png"), 112, "Shopkeeper"),
    ),
    "agent_skins": (
        _pack_entry("agent_skin", "osrs_man", ("Man",), ("Man.png",), 112, "OSRS Adventurer (Man)"),
        _pack_entry("agent_skin", "osrs_woman", ("Woman",), ("Woman.png",), 112, "OSRS Adventurer (Woman)"),
        _pack_entry("agent_skin", "osrs_farmer", ("Farmer",), ("Farmer.png",), 112, "OSRS Farmer"),
        _pack_entry("agent_skin", "osrs_wizard", ("Wizard",), ("Wizard.png",), 112, "OSRS Wizard"),
        _pack_entry("agent_skin", "osrs_white_knight", ("White Knight",), ("White Knight.png",), 112, "OSRS Knight"),
        _pack_entry("agent_skin", "osrs_monk", ("Monk",), ("Monk.png",), 112, "OSRS Monk"),
    ),
    "items": (
        _pack_entry("item", "coins", ("Coins",), ("Coins 10000.png", "Coins 100.png"), 64),
        _pack_entry("item", "bronze_axe", ("Bronze axe",), ("Bronze axe.png",), 64),
        _pack_entry("item", "iron_axe", ("Iron axe",), ("Iron axe.png",), 64),
        _pack_entry("item", "bronze_pickaxe", ("Bronze pickaxe",), ("Bronze pickaxe.png",), 64),
        _pack_entry("item", "iron_pickaxe", ("Iron pickaxe",), ("Iron pickaxe.png",), 64),
        _pack_entry("item", "fishing_net", ("Small fishing net",), ("Small fishing net.png",), 64),
        _pack_entry("item", "bronze_sword", ("Bronze sword",), ("Bronze sword.png",), 64),
        _pack_entry("item", "bronze_dagger", ("Bronze dagger",), ("Bronze dagger.png",), 64),
        _pack_entry("item", "iron_sword", ("Iron sword",), ("Iron sword.png",), 64),
        _pack_entry("item", "steel_sword", ("Steel sword",), ("Steel sword.png",), 64),
        _pack_entry("item", "wooden_shield", ("Wooden shield",), ("Wooden shield.png",), 64),
        _pack_entry("item", "iron_shield", ("Iron sq shield", "Iron kiteshield"), ("Iron sq shield.png",), 64),
        _pack_entry("item", "leather_vest", ("Leather body",), ("Leather body.png",), 64),
        _pack_entry("item", "leather_armor", ("Hardleather body", "Leather body"), ("Hardleather body.png",), 64),
        _pack_entry("item", "steel_armor", ("Steel platebody",), ("Steel platebody.png",), 64),
        _pack_entry("item", "goblin_mail", ("Goblin mail",), ("Goblin mail.png",), 64),
        _pack_entry("item", "wooden_bow", ("Shortbow",), ("Shortbow.png",), 64),
        _pack_entry("item", "logs", ("Logs",), ("Logs.png",), 64),
        _pack_entry("item", "oak_logs", ("Oak logs",), ("Oak logs.png",), 64),
        _pack_entry("item", "copper_ore", ("Copper ore",), ("Copper ore.png",), 64),
        _pack_entry("item", "tin_ore", ("Tin ore",), ("Tin ore.png",), 64),
        _pack_entry("item", "iron_ore", ("Iron ore",), ("Iron ore.png",), 64),
        _pack_entry("item", "coal", ("Coal",), ("Coal.png",), 64),
        _pack_entry("item", "copper_bar", ("Bronze bar",), ("Bronze bar.png",), 64),
        _pack_entry("item", "bronze_bar", ("Bronze bar",), ("Bronze bar.png",), 64),
        _pack_entry("item", "iron_bar", ("Iron bar",), ("Iron bar.png",), 64),
        _pack_entry("item", "steel_bar", ("Steel bar",), ("Steel bar.png",), 64),
        _pack_entry("item", "raw_shrimp", ("Raw shrimps",), ("Raw shrimps.png",), 64),
        _pack_entry("item", "cooked_shrimp", ("Shrimps",), ("Shrimps.png",), 64),
        _pack_entry("item", "raw_trout", ("Raw trout",), ("Raw trout.png",), 64),
        _pack_entry("item", "cooked_trout", ("Trout",), ("Trout.png",), 64),
        _pack_entry("item", "raw_beef", ("Raw beef",), ("Raw beef.png",), 64),
        _pack_entry("item", "cooked_beef", ("Cooked meat",), ("Cooked meat.png",), 64),
        _pack_entry("item", "cowhide", ("Cowhide",), ("Cowhide.png",), 64),
        _pack_entry("item", "leather", ("Leather",), ("Leather.png",), 64),
        _pack_entry("item", "bread", ("Bread",), ("Bread.png",), 64),
        _pack_entry("item", "pine_seed", ("Acorn",), ("Acorn.png",), 64),
        _pack_entry("item", "oak_seed", ("Acorn",), ("Acorn.png",), 64),
        _pack_entry("item", "saw", ("Saw",), ("Saw.png",), 64),
        _pack_entry("item", "hammer", ("Hammer",), ("Hammer.png",), 64),
        _pack_entry("item", "plank", ("Plank",), ("Plank.png",), 64),
        _pack_entry("item", "oak_plank", ("Oak plank",), ("Oak plank.png",), 64),
        _pack_entry("item", "bronze_nails", ("Bronze nails",), ("Bronze nails.png",), 64),
        _pack_entry("item", "iron_nails", ("Iron nails",), ("Iron nails.png",), 64),
        _pack_entry("item", "parchment", ("Papyrus",), ("Papyrus.png",), 64),
    ),
}

SPRITE_PACK_PRESETS: dict[str, tuple[str, ...]] = {
    "ashbrook_core": ("assets", "npcs", "agent_skins"),
    "ashbrook_full": ("assets", "npcs", "agent_skins", "items"),
    "core": ("assets", "npcs", "agent_skins"),
    "full": ("assets", "npcs", "agent_skins", "items"),
}


def list_sprite_pack_specs(
    pack: str = "ashbrook_core",
    categories: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Return the ordered list of sprite specs for a named pack or explicit category subset."""
    if categories:
        selected = [c.strip().lower() for c in categories if c and c.strip().lower() in ASHBROOK_SPRITE_PACK]
    else:
        key = (pack or "ashbrook_core").strip().lower()
        if key not in SPRITE_PACK_PRESETS:
            raise ValueError(f"Unknown sprite pack '{pack}'. Use 'ashbrook_core' or 'ashbrook_full'.")
        selected = list(SPRITE_PACK_PRESETS[key])

    specs: list[dict[str, Any]] = []
    for cat in selected:
        specs.extend(ASHBROOK_SPRITE_PACK[cat])
    return specs

