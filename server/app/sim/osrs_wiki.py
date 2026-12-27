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

    # Equipment slot & combat bonuses
    raw_slot = clean_wikitext_value(_pick_field(bonus_box, "slot") or "").lower()
    equip_slot: str | None = None
    if raw_slot in ("weapon", "2h"):
        equip_slot = "weapon"
    elif raw_slot == "shield":
        equip_slot = "shield"
    elif raw_slot in ("body", "legs", "head", "cape", "neck", "hands", "feet", "ring", "ammo"):
        equip_slot = "armor"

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
    elif "fishing net" in lower_name or "fishing rod" in lower_name or "harpoon" in lower_name:
        tool_tags.append("fishing_net")
    elif "hammer" in lower_name and "warhammer" not in lower_name:
        tool_tags.append("hammer")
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
    elif equip_slot == "weapon":
        category = "weapon"
    elif equip_slot in ("shield", "armor"):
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
    }


def map_wikitext_to_npc(
    title: str,
    wikitext: str,
    sprite_data_url: str | None = None,
    source_url: str | None = None,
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

    # Coin drop scales gently with HP so imported monsters immediately participate in the economy
    min_coins = max(1, max_hp // 4)
    max_coins = max(min_coins + 2, max_hp)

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
        "drops": [
            {"item_id": "coins", "min_qty": min_coins, "max_qty": max_coins, "chance": 0.85}
        ],
    }
    return {
        "kind": "npc",
        "wiki_title": title,
        "source_url": source_url or f"https://oldschool.runescape.wiki/w/{title.replace(' ', '_')}",
        "image_file": image_file,
        "sprite_data_url": sprite_data_url,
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
        cpath = self._cache_path("icons", fname, "png")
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
        """Fetch and map a single OSRS Wiki page into an Agent's Escape item or NPC preview."""
        norm_kind = kind.strip().lower()
        if norm_kind not in ("item", "npc"):
            raise ValueError("kind must be 'item' or 'npc'.")

        resolved_title, wikitext = await self.fetch_page_wikitext(title)
        mapped = (
            map_wikitext_to_item(resolved_title, wikitext)
            if norm_kind == "item"
            else map_wikitext_to_npc(resolved_title, wikitext)
        )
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
