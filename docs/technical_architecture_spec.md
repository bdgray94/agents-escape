# Agent's Escape — Technical Architecture Specification (v2.0)

> [!NOTE]
> **Status:** Updated through **Stage 4C** (`main`, 48/48 automated tests passing).
> This specification is the living engineering blueprint for **Agent's Escape**, covering the authoritative headless Python simulation, SQLite WAL persistence, autonomous AI inhabitant architecture, isolated Observer Mode & Admin QC Forges, Godot 4 2D thin client, and the roadmap for upcoming stages (**Stage 4D – Stage 7**).

---

## 1. Confirmed Foundation & Hardware Target

| Area | Decision |
| :--- | :--- |
| **Game Client** | **Godot 4** (2D top-down thin client, GDScript, `TileMapLayer` 16 px chunk renderer, WebSocket JSON protocol v4) |
| **World Simulation & Agent Backend** | **Python 3.12+** (`asyncio` + FastAPI + Pydantic v2), headless & client-agnostic |
| **Persistence** | **SQLite (WAL mode)** via `aiosqlite` + normalized world/entity/structure/agent state & append-only event log |
| **Tick & Combat Feel** | **OSRS-style 0.6s (600 ms) authoritative simulation tick**, click-to-move / click-to-interact, deterministic tick-based auto-combat |
| **World Clock** | **Accelerated 24× calendar clock** (1 in-game day = 1 real hour = 6,000 ticks; configurable) decoupled from 0.6s gameplay ticks |
| **Host Machine Target** | **Windows 11 / macOS / Linux** — tuned for **AMD Ryzen 7 5800X** (8C/16T), **Radeon RX 6700 XT** (12 GB VRAM), **32 GB RAM** |
| **Local LLM Runtime** | Swappable local inference: **Ollama** (native auto-discovery + `think: false` handling), **`llama.cpp` `llama-server` (Vulkan)**, or OpenAI-compatible HTTP endpoints + CPU ONNX embeddings (`fastembed`) |

---

## 2. System Architecture

The simulation runs as an independent headless process with **zero dependency on Godot**. Godot connects as an ordinary player client; Observer Mode connects through a completely separate administrative channel that never leaks into agent contexts or player state (§11.3 *No Creator Awareness*).

```mermaid
flowchart LR
    subgraph ClientLayer["Client Layer (Thin Renderers)"]
        Godot["Godot 4 Desktop Client\n(Inhabitant Mode — 16px Chunk Renderer)"]
        Observer["Observer Dashboard\n(Isolated Admin Web UI + Forges)"]
    end

    subgraph Backend["Headless Python Server (FastAPI + asyncio)"]
        ActionBus["Shared Action Interface\n(Validation & Rules Enforcement)"]
        TickEngine["Authoritative World Simulation\n(0.6s Tick Loop, Chunks, HPA*, Skills,\nFarming, Construction, Combat, Shops)"]
        AgentMgr["Agent Manager & Priority Scheduler\n(Interrupts, Plans, Memory Retrieval)"]
        ContextBuilder["Epistemic Context Builder\n(Strict Per-Agent Knowledge Isolation)"]
    end

    subgraph Inference["Local AI Compute (Host Machine)"]
        LLM["Shared Local LLM Server\n(Ollama / llama.cpp Vulkan / OpenAI-compat)"]
        Embed["Local Embedding Engine\n(ONNX / fastembed on CPU)"]
    end

    subgraph Storage["Persistent Storage"]
        DB[("SQLite (WAL Mode)\nWorld State, Structures, Planted Trees,\nCustom Catalogs, Event Log, Agent Minds")]
    end

    Godot <-->|"Player WS (Scoped View, Chunks & Actions)"| ActionBus
    Observer <-->|"Admin WS + REST (Full Telemetry, Zero Leak)"| TickEngine
    Observer <-->|"Read-Only / Admin Inspector"| DB

    ActionBus --> TickEngine
    TickEngine -->|"Authoritative Outcomes & Local Observations"| AgentMgr
    AgentMgr -->|"Same Validated ActionRequest"| ActionBus
    AgentMgr --> ContextBuilder
    ContextBuilder <--> LLM
    ContextBuilder <--> Embed
    TickEngine <--> DB
    AgentMgr <--> DB
```

---

## 3. Resolution Matrix for §17 (Core Design Decisions)

| # | Topic | Current Concrete Implementation |
| :-: | :--- | :--- |
| 1 | **Game engine** | **Godot 4** 2D client (`TileMapLayer` 16 px atlas, `0.25×`–`3.0×` camera zoom, dynamic pixel sprites, OSRS-style HUD) over WebSockets with a headless **Python** backend. |
| 2 | **World geography** | Chunked `32×32` tile grid (`server/app/sim/chunks.py`). Live starter region (*Ashbrook Vale*): `8×8` chunks (`256×256` tiles) with village, woods, hills, river, pastures, borderlands, and lawless wilds; benchmarked to `2048×2048` (`64×64` chunks) with 150 agents at `<50 ms/tick`. Legacy `32×32` JSON retained for fast unit tests. |
| 3 | **Time scale** | Dual-clock model: **600 ms simulation tick** + **24× accelerated calendar clock** (1 in-game day = 1 real hour = 6,000 ticks; configurable via `AE_TIME_SCALE`). |
| 4 | **Travel & pathfinding** | Local A* for short trips and **lazy HPA\*** (Hierarchical Pathfinding A\*) with an `O(1)` open-chunk shortcut across large chunked maps (`server/app/sim/pathfinding.py`). Supports multi-tile footprints and per-entity passability (`passable_by` for owner-passable doors). Macro waypoint travel for `Distant` inter-region routes planned in Stage 6. |
| 5 | **Combat** | OSRS-style deterministic tick combat: weapon speed, accuracy vs. defense roll, max-hit roll, auto-retaliate, explicit disengage/flee, PvE/AvA loot protection timers, and safe personal bank. Respawn anchors at a completed owned home (`small_hut`/`cottage`) or the Shrine of the Oath. |
| 6 | **Skill progression** | **11 interconnected starter skills** (`Hitpoints`, `Attack`, `Defense`, `Woodcutting`, `Mining`, `Fishing`, `Smithing`, `Cooking`, `Crafting`, `Farming`, `Construction`) on an OSRS-inspired exponential XP curve (levels 1–99). |
| 7 | **Agent personality** | 6 continuous behavioral dimensions in `[-1.0, +1.0]` initialized near neutral on arrival and drifted slowly by lived experience during reflection. |
| 8 | **Memory implementation** | 5 strictly separated epistemic categories (`general`, `mechanical`, `personal`, `discovered`, `social`) stored in SQLite, with hybrid retrieval (recency + importance + CPU semantic embeddings). |
| 9 | **LLM infrastructure** | Native **Ollama** auto-discovery (with Qwen 3.5 `think: false` support) + OpenAI-compatible HTTP (`llama-server` Vulkan / LM Studio) + context-aware deterministic dialogue fallback when offline. |
| 10 | **Population scheduling** | 4-tier priority queue (P0 interrupts → P1 task completion/failure → P2 throttled social/discovery → P3 periodic reflection) with addressee tracking and pair turn caps to prevent speech loops. |
| 11 | **Economic foundations** | Item ownership ledger, copper coin currency, personal bank chest, atomic two-way P2P trades (`trade_offer`/`trade_accept`/`trade_decline`), and editable NPC shopkeepers (`buy`/`sell`, Barnaby's General Store). Market order book planned in Stage 5. |
| 12 | **World events** | Append-only `world_events` table as authoritative ground truth. Events route into agent perception only within sensory range or via diegetic channels (e.g., reading the Village Notice Board). |
| 13 | **Observer interface** | Isolated FastAPI admin router/WebSocket (`/observer/*` on port `8766`) serving a zero-build HTML/JS dashboard: pan/zoom live map, AI Minds inspector, Village Notice Board & MOTD editor, and 8 Admin QC Forge tabs. |
| 14 | **Offline recovery** | Strict distinction between `simulated_ticks` and `wall_clock_utc`. Periodic checkpointing + graceful shutdown; one-click SQLite online backup & restore snapshots; automatic `32×32 → 256×256` coordinate migration. |

---

## 4. Core Simulation & Protocol Design

### 4.1 The 600 ms Tick Loop

Every **600 ms** (`TICK_DURATION_MS = 600`), `WorldEngine.step_tick()` advances `current_tick += 1` deterministically:

1. **Ingest & Validate Intents:** Process `ActionRequest`s from human players and AI agents through the identical `submit_action()` validator. Rejections return structured `reason_code`s so agents can learn from failure.
2. **Movement Resolution:** Advance entities 1 tile/tick along their A* / HPA* path, checking per-entity walkability (`is_walkable(x, y, entity_id=...)`) so owners/co-owners can pass through locked home doors while outsiders are blocked.
3. **Skilling & Interaction Ticks:** Resolve active gathering cycles (Woodcutting, Mining, Fishing), roll yields + rare seed drops on natural trees, award XP, deplete/respawn natural nodes, and clear exhausted temporary planted trees.
4. **Combat & Traditional NPCs:** Resolve scheduled melee swings, passive HP regeneration (boosted when resting near a campfire or owned home), death/loot/respawn, and NPC state machines (grazing cows, hostile goblins, outlaw-enforcing village guards).
5. **World Maintenance:** Advance planted tree growth stages (`seedling` → `sapling` → `young` → `mature`), decay abandoned construction sites past `SITE_DECAY_TICKS` (dropping 50% of delivered materials as ground loot), expire pending trades and ground loot, and advance the 24× world calendar.
6. **Perception & Broadcast:** Persist events, broadcast scoped `TickDeltaPayload` packets to connected Godot clients (strictly clipped to `visible_radius` + chunk streaming), notify the Agent Manager of local sensory events, and push full `ObserverSnapshotPayload` updates to Observer dashboards.

### 4.2 Shared Action Interface (Protocol v4)

Human players and AI inhabitants submit the **exact same `ActionRequest` schema** (`server/app/protocol.py`):

| Category | Implemented Verbs (Through Stage 4C) | Planned Verbs (Stage 4D–6) |
| :--- | :--- | :--- |
| **Navigation & World** | `move_to`, `inspect`, `interact`, `stop`, `rest` | `travel_to_waypoint` |
| **Gathering & Inventory** | `gather`, `pickup`, `drop`, `equip`, `unequip`, `eat` | — |
| **Farming (Stage 4B)** | `plant`, `check_tree` | — |
| **Construction & Smithing (Stage 4C)** | `saw_plank`, `smith`, `place_blueprint`, `build`, `repair`, `store`, `retrieve` | `raid_structure`, `add_co_owner`, `found_settlement` |
| **Economy & Banking** | `bank_deposit`, `bank_withdraw`, `give_item`, `trade_offer`, `trade_accept`, `trade_decline`, `buy`, `sell` | `market_list`, `market_buy`, `cook`, `craft` |
| **Combat & Social** | `attack`, `flee`, `say`, `whisper` | `write_note`, `read_note`, `swear_hardcore_oath` |

### 4.3 World Geography, Chunk Streaming & Spatial Tiers

- **Starter Region — *Ashbrook Vale* (`256×256` tiles = `8×8` chunks of `32×32`):**
  - Generated deterministically by [`generate_region.py`](file:///home/antigravity/bdgray94/agents-escape/server/tools/generate_region.py) into `shared/world_data/regions/ashbrook_vale/` (`manifest.json` + `c_<cx>_<cy>.json`).
  - Central Ashbrook Village (shifted by legacy offset `(112, 112)` so existing coordinates migrate seamlessly) contains the Arrival Plaza, Shrine of the Oath, Bank Pavilion (`bank_safe`), Barnaby's General Store, Village Notice Board, Smithy (Stone Furnace & Village Anvil), and **Sawmill Bench**.
  - Surrounded by layered zones: inner `guarded` village → `borderlands` pastures, Whispering Woods, Coppervein Hills, and Millstream Bend → outer `lawless` frontier wilds, Goblin camps, and expansion terrain.
- **Chunk Streaming (Protocol v4):** `WorldInitPayload` sends a `5×5` chunk window (`initial_chunks`) around the viewer; as the player moves, the Godot client requests newly entered chunks via `chunk_request` / `chunk_data` and unloads distant chunks.
- **Multi-Tile Objects & Incremental Indexing:** `WorldMap` maintains an `O(w × h)` tile-to-object spatial index supporting multi-tile structures (`2×2` Small Hut, `3×3` Timber Cottage) and per-entity `passable_by` sets.

---

## 5. Skills, Farming, Construction & Combat

### 5.1 OSRS-Inspired Experience Curve

Levels range from **1 to 99** (configurable via `AE_XP_RATE_MULTIPLIER`, default `1.0`):

$$XP(L) = \left\lfloor \frac{1}{4} \sum_{i=1}^{L-1} \left\lfloor i + 300 \cdot 2^{i/7} \right\rfloor \right\rfloor$$

### 5.2 Starter Interconnected Skills (11 Skills)

| Category | Skill | Status | Mechanics & Unlocks |
| :--- | :--- | :---: | :--- |
| **Gathering** | `Woodcutting` | Live | Pine (1) & Oak (15) trees → `logs`/`oak_logs` + rare `pine_seed` (1/40) & `oak_seed` (1/80) drops on natural trees |
| **Gathering** | `Mining` | Live | Copper & Tin veins → `copper_ore`, `tin_ore` → `Smithing` |
| **Gathering** | `Fishing` | Live | River fishing spots → `raw_shrimp` (→ future `Cooking`) |
| **Gathering / Growth** | `Farming` | Live (4B) | `plant` & `check_tree` with rare tree seeds; 4 growth stages (`seedling`→`sapling`→`young`→`mature`); finite caps (world `walkable // 200`, chunk `12`, agent `min(12, 3 + lvl // 10)`); high-yield temporary trees (0 seeds dropped); zone theft protection |
| **Building** | `Construction` | Live (4C) | `saw_plank` (logs→planks at Sawmill/Workbench), `place_blueprint`, `build`, `repair`, `store`, `retrieve`; 6 base blueprints (`campfire`, `wooden_fence`, `storage_crate`, `small_hut`, `workbench`, `cottage`); zone caps (`bank_safe` 0, `guarded` 2, `borderlands` 4, `lawless` unlimited); owner-passable doors, home rest bonus & respawn anchor, site decay (50% refund) |
| **Processing** | `Smithing` | Live (4C) | `smith` at Furnace (`copper_bar`, `bronze_bar`) and Anvil with Hammer (`bronze_nails`, `hammer`, `saw`); gear forging expands in Stage 5 |
| **Processing** | `Cooking` | Planned (5) | Raw fish/meat → healing food at campfires/ranges |
| **Processing** | `Crafting` | Planned (5) | Hides, wood, gems → bags, ranged gear, trade goods |
| **Combat** | `Attack` | Live | Melee accuracy & weapon tier unlocks |
| **Combat** | `Defense` | Live | Damage avoidance & armor tier unlocks |
| **Combat** | `Hitpoints` | Live | Max health (starts at Level 10 = 10 HP); rises via combat |

### 5.3 Combat, Death & Security Gradient

- **Deterministic Combat:** Tick-paced melee swings (`weapon.speed_ticks`, default 4 ticks) with identical math in foreground and background.
- **Loot & Respawn Rules:**
  - **PvE Death:** Carried inventory drops with an owner-only retrieval window before turning public; worn gear & personal bank remain safe.
  - **AvA Death:** Carried inventory AND worn equipment drop with immediate victor access; personal bank remains safe.
  - **Respawn Anchor (Stage 4C):** Defeated inhabitants respawn at their most recently completed owned home (`is_home` blueprint such as `small_hut` or `cottage`), falling back to the Shrine of the Oath.
- **Layered Security Zones:**
  - `bank_safe`: Violence forbidden; `bank_combat_cooldown_ticks` prevents mid-fight sanctuary abuse; building forbidden.
  - `guarded`: Unprovoked AvA or chopping another's planted tree flags the aggressor as **Outlaw** and alerts village guards; max 2 personal structures per owner.
  - `borderlands`: Reduced guard witness radius & half outlaw duration; max 4 personal structures per owner.
  - `lawless`: Full DarkScape wilds — zero guard enforcement, open planted-tree chopping, unlimited building, and (in Stage 4D) raidable structures.
- **Village Notice Board & Diegetic Bulletin (Stage 2.5 / 4B.5):** Hosts lighthearted event-derived records (*Shrine Regular*, *Heartiest Appetite*, *Scourge of the Pastures*, *Goblin Bane*, *Tireless Gatherer*, *Green Thumb*, *Master Builder*, *Butterfingers*, *Ashbrook Polymath*) plus an editable diegetic Village Bulletin (`notice_board_motd`) that inhabitants discover by reading the board.

---

## 6. AI Inhabitant Architecture

- **Two-Layer Mind:** Deterministic Executive handles multi-tick tasks (walking, gathering, combat, building) with zero LLM cost; the 4-tier Priority Scheduler (P0 social/danger interrupts → P1 task boundary/failure → P2 throttled discovery → P3 periodic reflection) wakes the Deliberative LLM only when decisions are needed.
- **Emergent Personality:** 6 continuous traits in `[-1.0, +1.0]` (`caution_boldness`, `solitude_sociability`, `routine_curiosity`, `contentment_ambition`, `thrift_generosity`, `impulsivity_patience`) drifted gently via reflection.
- **Epistemic Isolation:** Every agent queries strictly `WHERE agent_id = ?` across 5 categories (`general`, `mechanical`, `personal`, `discovered`, `social`). Hybrid retrieval scores memories by `0.25 * Recency + 0.30 * Importance + 0.45 * CosineSim` using CPU embeddings (`BAAI/bge-small-en-v1.5`).
- **Context Awareness (Through Stage 4C):** `ContextBuilder` supplies local visible entities/objects/loot (including planted tree growth stages and construction site progress), private inventory/skills, `my_planted_trees`, `my_structures`, pending trades, and retrieved memories — with zero creator/admin leakage.
- **Conversation Pacing:** Addressee tracking and pair turn caps prevent infinite ping-pong chat loops; offline/fallback dialogue uses context-aware openers and anti-repetition tracking.

---

## 7. Persistence & Database Schema (SQLite WAL)

Authoritative state is stored in SQLite (WAL mode) via [`server/app/persistence/db.py`](file:///home/antigravity/bdgray94/agents-escape/server/app/persistence/db.py) with periodic checkpointing (every 50 ticks) and clean shutdown flushes:

```mermaid
erDiagram
    WORLD_META ||--o{ WORLD_EVENTS : tracks
    ARRIVAL_GROUPS ||--o{ ENTITIES : records
    ENTITIES ||--o{ ENTITY_SKILLS : has
    ENTITIES ||--o{ INVENTORY_ITEMS : carries
    ENTITIES ||--o| AGENT_PROFILES : "extends (AI only)"
    AGENT_PROFILES ||--o{ AGENT_GOALS : pursues
    AGENT_PROFILES ||--o{ AGENT_MEMORIES : remembers
    AGENT_PROFILES ||--o{ AGENT_KNOWLEDGE : believes
    AGENT_PROFILES ||--o{ AGENT_RELATIONSHIPS : maintains
    ENTITIES ||--o{ PLANTED_TREES : plants
    ENTITIES ||--o{ STRUCTURES : owns
    STRUCTURES ||--o{ STRUCTURE_STORAGE : stores
    WORLD_META ||--o{ GROUND_LOOT : holds
    WORLD_META ||--o{ SHOP_STOCK : stocks
    WORLD_META ||--o{ SPRITE_ASSIGNMENTS : skins
    WORLD_META ||--o{ CUSTOM_CATALOGS : overrides
```

**Implemented Tables (Stage 1 – Stage 4C):**
- **Core World:** `world_meta` (includes `map_width`, `map_height`, `coord_offset_x/y` for automatic legacy migration), `entities`, `entity_skills`, `inventory_items` (`inventory`/`equipped`/`bank`), `inhabitant_stats`, `world_resources`, `ground_loot`, `world_events`, `arrival_groups`.
- **AI Minds:** `agent_profiles`, `agent_goals`, `agent_memories` (with `embedding_f32` BLOB), `agent_knowledge`, `agent_relationships`.
- **Living Frontier (Stage 4B–4C):** `planted_trees`, `structures`, `structure_storage`, `shop_stock`, `sprite_assignments`, `notice_board_motd`.
- **Admin QC Overrides:** `custom_items`, `custom_asset_types`, `custom_npc_types`, `custom_world_objects`, `custom_structures`.

---

## 8. Observer Mode & Admin QC Forges

Observer Mode runs on an isolated port (`http://127.0.0.1:8766/observer`) with zero leakage into player/agent channels:

- **Live Pan/Zoom World Map:** Renders `256×256`+ chunked terrain, security zone overlays, custom 16×16 pixel sprites, multi-skin agents, planted tree growth stages, construction site scaffolding + progress bars, completed multi-tile structures + HP bars, and ground loot.
- **AI Minds Inspector:** Inspect any inhabitant's live thoughts, goals, personality sliders, 5-category knowledge, memories, relationships, and manual wake/arrival/reset controls.
- **Notice Board & Bulletin Tab:** View live Village Chronicle records and publish a diegetic Village Bulletin (`notice_board_motd`) that inhabitants discover by reading the board.
- **Admin QC Forge Suite (8 Sub-Tabs):**
  1. **Place:** Stealth tile sightline check, place/remove world objects, spawn ground items with `qc_tag` telemetry, spawn/edit/despawn live NPCs.
  2. **Items (Item Forge):** Create/edit/delete items including weapons, armor, food, tools (`axe`, `pickaxe`, `fishing_net`, `saw`, `hammer`), `material` items, and Farming `seed` growth attributes (`growth_type`, `grows_into_kind`, `growth_ticks`, `yield_min`/`max`, `plant_xp`, `check_health_xp`).
  3. **Assets (Asset Forge):** Create/edit/delete gatherable trees/ores/fishing spots and decorative structures, including rare `seed_item_id` and `seed_drop_chance`.
  4. **Blueprints (Blueprint Forge — Stage 4C):** Create/edit/delete Construction blueprints with footprint (`w×h`), required level, materials (`item_id:qty`), work ticks, XP, HP, storage slots, rest bonus, `is_home`, `owner_passable`, `min_builders`, and allowed zones.
  5. **NPCs (NPC Type Forge):** Create/edit/delete NPC archetypes with combat stats, aggro, and live drop tables.
  6. **Shops (Shopkeeper Stock Editor):** Edit Barnaby's General Store or create new shopkeepers with custom buy/sell prices and stock quantities.
  7. **Sprites (16×16 Pixel Art Generator & Assigner):** Procedurally generate 16×16 pixel art PNGs on the spot and assign them to World Assets, NPCs, or the multi-skin Agent Skin Pool (persisted to SQLite and synced to both Observer and Godot).
  8. **Snapshots:** One-click SQLite online backup snapshots (`sqlite3.backup`) and safe pause-restore-reload recovery.

---

## 9. Repository Layout (Current)

```text
agents-escape/
├── docs/
│   └── technical_architecture_spec.md   # This specification (v2.0)
├── launch_server.bat / .command         # One-click Windows/macOS launchers (auto git pull + venv sync)
├── shared/world_data/
│   ├── ashbrook_vale.json               # Legacy 32x32 map (fast unit test fixture)
│   ├── regions/ashbrook_vale/           # 256x256 chunked region (manifest.json + 64 c_x_y.json chunks)
│   ├── items.json                       # Base items, tools, seeds, planks, bars, nails
│   ├── resources.json                   # Base gatherable nodes + rare seed drop tables
│   ├── npcs.json                        # Base NPC spawns & drop tables
│   └── structures.json                  # Base Construction blueprints (Stage 4C)
├── server/
│   ├── app/
│   │   ├── main.py                      # FastAPI lifecycle + 0.6s tick loop
│   │   ├── config.py                    # ServerConfig & environment variables
│   │   ├── protocol.py                  # Pydantic v2 Protocol v4 schemas
│   │   ├── sim/
│   │   │   ├── engine.py                # Authoritative WorldEngine
│   │   │   ├── chunks.py                # 32x32 ChunkStore & binary tile storage
│   │   │   ├── world_map.py             # WorldMap, multi-tile footprints, per-entity walkability
│   │   │   ├── pathfinding.py           # Local A* + lazy HPA* hierarchical pathfinder
│   │   │   ├── skills.py                # 11 starter skills & OSRS XP curve
│   │   │   ├── inventory.py             # ItemRegistry & InventoryState
│   │   │   ├── combat.py                # Deterministic melee swing math
│   │   │   ├── world_data.py            # AssetTypeRegistry, NpcTypeRegistry, StructureBlueprintRegistry
│   │   │   └── pixel_art.py             # Zero-dependency 16px procedural PNG sprite & atlas generator
│   │   ├── agents/                      # AgentManager, ContextBuilder, MemoryStore, Embeddings
│   │   ├── llm/provider.py              # Ollama / OpenAI-compat / Fallback dialogue provider
│   │   ├── persistence/db.py            # Async SQLite WAL repository & migrations
│   │   ├── api/                         # game_ws.py (Player WS) & observer_api.py (Admin WS/REST)
│   │   └── observer_ui/index.html       # Self-contained Observer Dashboard & Admin QC Forges
│   ├── tools/
│   │   ├── generate_region.py           # 256x256 Ashbrook Vale chunk generator
│   │   └── generate_tileset.py          # 16px Godot tileset atlas generator
│   └── tests/                           # 48 automated pytest tests (Stages 1–4C + 2048x2048 benchmark)
└── client/                              # Godot 4 2D Desktop Client
    ├── project.godot
    ├── assets/tiles/ashbrook_16px.png   # 16px tileset atlas
    └── scripts/
        ├── Main.gd                      # UI, HUD, chat, bank, trade, skills
        ├── NetworkClient.gd             # WebSocket client + Protocol v4 chunk streaming
        └── WorldView.gd                 # TileMapLayer renderer, zoom, pixel sprites, sites & structures
```

---

## 10. Implementation Status & Future Roadmap

### Completed Milestones

| Stage | Commit | Highlights |
| :---: | :---: | :--- |
| **Stage 1 & 2** | `e258fdf` | Headless 0.6s tick engine, 24× clock, Ashbrook Vale, gathering, skills, inventory/equipment, bank, NPCs, OSRS combat, PvE/AvA loot protection, Godot 4 thin client |
| **Stage 2.5** | `8c6256b` – `14b2ad6` | Security gradient & Guard Outlaw enforcement, Village Notice Board Chronicle, Observer Admin QC tools, SQLite snapshots, Item/Asset/NPC Type Forges |
| **Stage 3** | `4c06caa` – `236d955` | Autonomous AI inhabitants, 2-layer Mind, 6 personality traits, 5-category epistemic memory + CPU embeddings, Ollama/LLM providers, P2P two-way trading, AI Minds Inspector |
| **Stage 4A** | `1748e26` | `32×32` chunked `256×256` world, lazy HPA* pathfinding, Protocol v4 chunk streaming, 16 px tileset & procedural pixel sprite generator, Godot zoom & Observer pan/zoom |
| **Stage 4B** | `6e2f421` | `farming` skill, rare tree seeds, `plant`/`check_tree`, 4 growth stages, temporary high-yield trees, 3 finite caps, zone theft protection, Item/Asset Forge seed controls |
| **Stage 4B.5** | `f023a2c` | Assignable 16×16 pixel sprites & multi-skin Agent pool, Shopkeeper Stock Editor & `buy`/`sell`, diegetic Notice Board MOTD bulletin, `.gitignore` cleanup |
| **Stage 4C** | `e8b240a` | `construction` skill, `saw_plank`/`smith` chain, 6 personal blueprints, `place_blueprint`/`build`/`repair`/`store`/`retrieve`, zone caps, owner-passable doors, home rest/respawn, site decay, **Blueprint Forge** UI |

---

### Future Stages Yet to Implement

#### Stage 4D — Group Projects, Frontier Settlements & Lawless Raiding *(Next Up)*
- **Co-Ownership & Group Construction:** Multi-builder projects (`min_builders >= 2`) with shared contributor tracking and `add_co_owner` / automatic co-ownership for contributors who deliver ≥ 20% of work/materials.
- **Defensive & Civic Blueprints:** `bridge_segment` (span water tiles to open new routes), `palisade_wall`, `palisade_gate` (co-owner passable), `watchtower` (defense aura + early intruder warning), and `settlement_hall` (20+ builders/co-owners, shared settlement vault, custom settlement name).
- **Lawless Raiding Mechanics:** In `lawless` zones, non-owners can `raid_structure` to damage structure HP; breaching a `storage_crate`, `cottage`, or `settlement_hall` spills stored items as ground loot. Defenses (`palisade_wall`, `watchtower`) and co-owner `repair` create real risk-vs-reward incentives for building frontier villages.
- **Observer Settlement Telemetry:** Highlight settlements, co-owner rosters, structural HP, and active raids on the Observer dashboard.

#### Stage 5 — Deep Crafting, Cooking, Local Markets & Persistent Notes
- **Expanded Processing Skills:** Full `cook` action (raw fish/meat → healing food at campfires/ranges), `craft` action (hides/wood/gems → bags & gear), and higher-tier `smith` recipes (iron, steel, mithril tools/weapons/armor).
- **Local Market Order Book / Stalls:** `market_list` and `market_buy` actions allowing inhabitants to post buy/sell orders with organic price discovery and scarcity.
- **Persistent Written Notes (`write_note`, `read_note`):** Physical notes and ledgers that inhabitants can leave or trade to propagate information asynchronously across time and distance.
- **Observer Economic Analytics:** Wealth distribution charts, coin velocity, resource concentration, and price history.

#### Stage 6 — Hardcore Oath, Multi-Region Expansion & Emergent Institutions
- **Diegetic Hardcore Oath:** Optional in-world oath at the Shrine of the Oath (fresh-slate reset on swearing; memories always persist on death while stats reset to baseline; death-gated return to Normal keeping personal bank).
- **Multi-Region Expansion & Macro Waypoint Travel:** Add adjacent `256×256`+ regions (e.g., *Ironpeak Foothills*, *Sunken Marshes*) linked by border roads/bridges, with deterministic waypoint-graph travel for `Distant` inhabitants and seamless tile materialization when observed.
- **Emergent Social Institutions:** Group charters, shared settlement chronicles, and organic rumor propagation across regions.

#### Stage 7 — Population Scaling (25 → 150+ Autonomous Inhabitants)
- **Parallel LLM Scheduling:** Multi-slot batched inference (`-np 2..4`), dynamic token budgeting, and aggressive deterministic macro-tasks for `Distant` agents so P0 conversations stay under ~3s even at 100–150 inhabitants.
- **Relationship & Coalition Graphs:** Live network visualization in Observer Mode showing emergent friendships, rivalries, trade partners, and settlement alliances.
- **Long-Horizon Soak Benchmarks:** Automated multi-day simulated soak tests verifying tick latency (`<50 ms/tick`), memory footprint (`<1 GB`), and economic stability at full population.
