# Agent's Escape — Technical Architecture Specification (v1.0)

> [!NOTE]
> This specification translates [Agent's_Escape-cb59l2.pdf](file:///home/antigravity/upload/a3fecfeb-9422-43c6-88d2-fcf5ab81fc93/Agent's_Escape-cb59l2.pdf) into a concrete engineering blueprint and resolves all **14 Outstanding Design Decisions (§17)** while preserving every principle in **§18 (Foundational Project Principles)**.

---

## 1. Confirmed Foundation & Hardware Target

| Area | Decision |
| :--- | :--- |
| **Game Client** | **Godot 4** (2D top-down thin client, GDScript, WebSocket JSON protocol) |
| **World Simulation & Agent Backend** | **Python 3.12+** (`asyncio` + FastAPI + Pydantic v2), headless & client-agnostic |
| **Persistence** | **SQLite (WAL mode)** via `aiosqlite` + normalized state & append-only event log |
| **Tick & Combat Feel** | **OSRS-style 0.6s (600 ms) authoritative simulation tick**, click-to-move / click-to-interact, deterministic tick-based auto-combat |
| **World Clock** | **Accelerated 24× calendar clock** (1 in-game day = 1 real hour; configurable) decoupled from real-time 0.6s gameplay ticks |
| **Host Machine Target** | **Windows 11** (cross-platform portable to Linux) — **AMD Ryzen 7 5800X** (8C/16T), **Radeon RX 6700 XT** (12 GB VRAM, RDNA 2), **32 GB DDR4-3200** |
| **Local LLM Runtime** | Shared OpenAI-compatible local server (**`llama.cpp` `llama-server` on Vulkan** or **Ollama Vulkan**), GBNF/JSON-Schema structured outputs, CPU ONNX embeddings on the 5800X |

---

## 2. System Architecture

The simulation runs as an independent process with **zero dependency on Godot**. Godot connects as an ordinary player client; Observer Mode connects through a completely separate administrative channel that never leaks into agent contexts or player state (§11.3).

```mermaid
flowchart LR
    subgraph ClientLayer["Client Layer (Thin Renderers)"]
        Godot["Godot 4 Desktop Client\n(Inhabitant Mode — 2D Top-Down)"]
        Observer["Observer Dashboard\n(Isolated Admin Web UI / Tool)"]
    end

    subgraph Backend["Headless Python Server (FastAPI + asyncio)"]
        ActionBus["Shared Action Interface\n(Validation & Rules Enforcement)"]
        TickEngine["Authoritative World Simulation\n(0.6s Tick Loop, Map, Combat, Economy, NPCs)"]
        AgentMgr["Agent Manager & Priority Scheduler\n(Interrupts, Plans, Memory Retrieval)"]
        ContextBuilder["Epistemic Context Builder\n(Strict Per-Agent Knowledge Isolation)"]
    end

    subgraph Inference["Local AI Compute (Host Machine)"]
        LLM["Shared Local LLM Server\n(llama.cpp Vulkan on RX 6700 XT 12GB)"]
        Embed["Local Embedding Engine\n(ONNX / fastembed on Ryzen 7 5800X)"]
    end

    subgraph Storage["Persistent Storage"]
        DB[("SQLite (WAL Mode)\nWorld State, Event Log, Per-Agent Memories")]
    end

    Godot <-->|"Player WS (Scoped View & Actions)"| ActionBus
    Observer <-->|"Admin WS (Full Telemetry, Zero Leak)"| TickEngine
    Observer <-->|"Read-Only Inspector"| DB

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

## 3. Resolution Matrix for §17 (Outstanding Design Decisions)

| # | §17 Topic | Concrete Design Decision |
| :-: | :--- | :--- |
| 1 | **Game engine** | **Godot 4** 2D client (`TileMapLayer` + animated sprites + OSRS-style HUD) communicating over WebSockets with a headless **Python** backend. Future 3D client swaps require zero backend changes. |
| 2 | **World geography** | Chunked 2D tile grid (`32×32` tiles/chunk). Starter region (*Ashbrook Vale*): `4×4` chunks (`128×128` tiles) featuring a central village, forest, copper/tin hills, cave, river, and goblin camp; infinitely expandable by dropping in new chunk definitions. |
| 3 | **Time scale** | Dual-clock model: **600 ms simulation tick** (real-time movement/combat/skilling) + **24× accelerated calendar clock** (1 in-game day = 1 real hour = 6,000 ticks; 1 in-game hour = 2.5 real minutes; configurable in `world_config`). |
| 4 | **Travel mechanics** | Tile-level A* pathfinding in `Visible`/`Nearby` zones; macro waypoint-graph travel with exact `departure`, `destination`, `route`, `progress`, `eta_tick`, and per-segment encounter rolls in `Distant` zones. Seamless coordinate materialization when observed. |
| 5 | **Combat** | OSRS-style deterministic tick combat: weapon speed (4–6 ticks), accuracy vs. defense roll, max-hit roll, auto-retaliate, explicit disengage/flee, and non-permadeath settlement respawn. Identical resolution in foreground and background. |
| 6 | **Skill progression** | 9 interconnected starter skills (`Hitpoints`, `Attack`, `Defense`, `Woodcutting`, `Mining`, `Fishing`, `Smithing`, `Cooking`, `Crafting`) on an OSRS-inspired exponential XP curve (levels 1–99) with milestone unlocks for tools, nodes, recipes, and areas. |
| 7 | **Agent personality** | 6 continuous behavioral dimensions in `[-1.0, +1.0]` initialized with gentle noise on arrival and drifted slowly by experience (EMA updates). No fixed class or personality labels. |
| 8 | **Memory implementation** | 5 strictly separated epistemic categories (`general`, `mechanical`, `personal`, `discovered`, `social`) stored in SQLite, with periodic LLM memory consolidation and hybrid retrieval (recency + importance + CPU semantic embedding + entity/location match). |
| 9 | **LLM infrastructure** | `llama-server` (`llama.cpp` Vulkan backend) on RX 6700 XT (12 GB VRAM) with OpenAI-compatible API, JSON-Schema constrained decoding, and KV-cache prefix reuse. 7B–9B Q5_K_M / Q4_K_M for fast throughput (or 12B–14B Q4_K_M in Phase A/B). |
| 10 | **Population scheduling** | 4-tier priority queue (P0 interrupts → P1 task completion/failure → P2 throttled social/discovery → P3 periodic reflection) with a dynamic token/decision budget calibrated to host GPU throughput. |
| 11 | **Economic foundations** | Item ownership ledger, copper coin currency, village bank storage, atomic P2P trade sessions, local market order book/stalls, and finite/elastic NPC baseline shops allowing organic scarcity and market concentration. |
| 12 | **World events** | Append-only `world_events` table as authoritative ground truth. Events route into individual agent perception only if the agent is within sensory range or learns via a legitimate social/written channel. |
| 13 | **Observer interface** | Separate FastAPI admin router/WebSocket (`/observer/*`, bound to `127.0.0.1` admin port) serving a browser-based Observer UI for live map, agent thoughts/memories, relationship graphs, economic analytics, and sim admin controls. |
| 14 | **Offline recovery** | Strict distinction between `simulated_ticks` and `wall_clock_utc`. Graceful shutdown checkpoints exact tick state; restart resumes cleanly without fabricating experiences. Optional opt-in passive catch-up only for deterministic world regrowth/travel. |

---

## 4. Core Simulation & Protocol Design

### 4.1 The 600 ms Tick Loop (§5.1–5.2)

Every **600 ms** (`TICK_DURATION_MS = 600`), the authoritative server advances `tick_number += 1` through six deterministic phases:

1. **Ingest & Validate Intents:** Pull queued `ActionRequest`s from both the human player WebSocket and the Agent Manager; validate against authoritative state (existence, range, equipment, skill level, cooldown). Reject invalid actions with structured reason codes (crucial for agent learning in §7.4).
2. **Movement & Travel Resolution:**
   - `Visible` / `Nearby` entities advance 1 tile (walk) or 2 tiles (run, consuming stamina) along their A* path.
   - `Distant` travelers advance `travel_progress` along their waypoint edge according to terrain speed multiplier, triggering deterministic encounter checks at segment boundaries.
3. **Skilling & Interaction Ticks:** Advance ongoing deterministic tasks (chopping a tree, mining ore, fishing, smelting, cooking, resting). On cycle completion, roll success against skill level + tool tier, award XP, mutate inventory, and deplete/respawn resource nodes.
4. **Combat & Traditional NPCs:** Resolve scheduled combat swings (`next_attack_tick == current_tick`), HP changes, death/respawn, and conventional state-machine behaviors for traditional NPCs (cows grazing, guards patrolling, goblins aggroing).
5. **World Maintenance & Economy:** Process resource respawns, shop restock ticks, market order expirations, and world calendar transitions (dawn/day/dusk/night).
6. **Perception & Broadcast:**
   - Emit authoritative events to `world_events`.
   - Push `VisibilityDelta` packets to connected Godot clients (strictly clipped to player sensory range).
   - Push sensory observations to the Agent Manager **only for inhabitants within range of an event**, triggering P0/P1/P2 scheduler wakes where appropriate.
   - Push full telemetry snapshots to any connected Observer dashboard.

### 4.2 Shared Action Interface (§4.2)

Human players and AI inhabitants submit the **exact same payload schema**. The simulation never branches on "is this the user?" when validating mechanics.

```json
{
  "request_id": "req_0194f2a8",
  "actor_id": "ent_agent_001",
  "tick_submitted": 14820,
  "action": "gather",
  "params": {
    "target_id": "node_oak_042"
  }
}
```

And the authoritative simulation responds identically:

```json
{
  "request_id": "req_0194f2a8",
  "actor_id": "ent_agent_001",
  "tick_resolved": 14821,
  "status": "rejected",
  "reason_code": "MISSING_REQUIRED_TOOL",
  "details": {
    "required_tag": "axe",
    "distance_tiles": 1
  }
}
```

**Core Action Verbs (Stages 1–6):**

| Stage | Verbs | Execution Mode |
| :-: | :--- | :--- |
| **1** | `move_to`, `travel_to_waypoint`, `inspect`, `stop` | Continuous deterministic task until arrival or interrupt |
| **2** | `gather`, `pickup`, `drop`, `equip`, `unequip`, `eat` | Tick-paced deterministic task / instant validated action |
| **3–5** | `say`, `whisper`, `attack`, `flee`, `rest`, `give_item` | Local range-checked social or combat action |
| **6** | `craft`, `smelt`, `cook`, `bank_deposit`, `bank_withdraw`, `shop_buy`, `shop_sell`, `trade_propose`, `trade_accept`, `trade_cancel`, `market_list`, `market_buy`, `write_note`, `read_note` | Economy, crafting, and persistent information-sharing |

### 4.3 World Geography & Spatial Processing Tiers (§6)

#### Starter Region: *Ashbrook Vale* (`4×4` chunks = `128×128` tiles)

```mermaid
flowchart TB
    NW["Whispering Woods (NW)\nNormal & Oak Trees, Cows"] --- N["North Road & Ruins (N)\nExploration & Wild Herbs"] --- NE["Goblin Outpost (NE)\nHostile Goblins, Campfire"]
    W["Western Pasture (W)\nCows, Chickens, Berry Bushes"] --- C["Ashbrook Village (Center)\nArrival Plaza, General Store,\nSmithy, Bank Chest, Guards"] --- E["Coppervein Hills (E)\nCopper & Tin Veins,\nShallow Cave Entrance"]
    SW["Millstream Bend (SW)\nWillow Trees, Fishing Spots"] --- S["South Bridge & Toll Road (S)\nFishing, Future Expansion Road"] --- SE["Deep Quarry Fringe (SE)\nIron Veins (Higher Mining),\nTougher Wildlife"]
```

- **Chunked Architecture:** Each chunk is a `32×32` JSON/Tiled layer (`terrain`, `collision`, `objects`, `spawn_zones`). Expanding the world in Stage 8 simply adds adjacent `(chunk_x, chunk_y)` files and updates the macro waypoint graph.
- **Visibility-Based Processing States (§6.2):**
  - **Visible** (≤ 24 tiles from connected player): Full tick updates + tile interpolation & animation events streamed to Godot.
  - **Nearby** (25–64 tiles from player, or within 24 tiles of another active inhabitant): Full tile-grid pathfinding and interaction ticks, zero render packets sent to client.
  - **Distant** (> 64 tiles from player and isolated, or when no player is online): Background macro simulation. Travel uses the waypoint graph (`departure_node`, `destination_node`, `route_edges`, `edge_progress`, `eta_tick`). If the player walks within 64 tiles—or logs in nearby—the traveler's exact `(x, y)` tile is interpolated deterministically along the active road/path geometry. **No teleportation ever occurs.**

---

## 5. Skills, Progression & Combat (§12)

### 5.1 OSRS-Inspired Experience Curve

Levels range from **1 to 99** using an exponential curve modeled on OSRS (with a configurable global `xp_rate_multiplier`, default `1.0`):

$$XP(L) = \left\lfloor \frac{1}{4} \sum_{i=1}^{L-1} \left\lfloor i + 300 \cdot 2^{i/7} \right\rfloor \right\rfloor$$

- Level 10 ≈ 1,154 XP (achievable in an agent's first simulated day)
- Level 20 ≈ 4,470 XP (early specialization emerges)
- Level 40 ≈ 37,224 XP (meaningful mid-tier unlock, e.g., iron/steel gear, deeper mines)
- Level 70 ≈ 737,627 XP (long-term mastery across weeks of persistent simulation)

### 5.2 Starter Interconnected Skills

| Category | Skill | Feeds Into / Unlocks |
| :--- | :--- | :--- |
| **Gathering** | `Woodcutting` | Logs → `Crafting`, fires, trade goods; unlocks Oak (15), Willow (30), Yew (60) |
| **Gathering** | `Mining` | Copper/Tin (1), Iron (15), Coal (30), Mithril (55) → `Smithing` |
| **Gathering** | `Fishing` | Shrimp (1), Trout (20), Salmon (30) → `Cooking` |
| **Processing** | `Smithing` | Smelt bars & forge tools/weapons/armor → upgrades Gathering & Combat |
| **Processing** | `Cooking` | Raw fish/meat → healing food → sustains deeper Combat & Exploration |
| **Processing** | `Crafting` | Hides, wood, gems → tools, bags, bows, trade goods |
| **Combat** | `Attack` | Melee accuracy & weapon tier unlocks (Bronze 1, Iron 5, Steel 20, Mithril 40) |
| **Combat** | `Defense` | Damage avoidance & armor tier unlocks |
| **Combat** | `Hitpoints` | Max health (starts at Level 10 = 10 HP); rises naturally through combat |

### 5.3 Deterministic Combat Resolution

- Each combatant has an attack cooldown (`weapon.speed_ticks`, default 4 ticks = 2.4s).
- On swing tick:
  - `attack_roll = (attack_lvl + 8) * (equipment_attack_bonus + 64)`
  - `defense_roll = (defense_lvl + 8) * (equipment_defense_bonus + 64)`
  - Standard OSRS hit-chance curve + uniform damage roll `[0, max_hit]`.
- **Background Parity:** Because combat is purely tick-driven math with no spatial hitbox twitchiness, a Distant goblin encounter resolves using the **exact same function** as a Visible fight on screen.
- **Death, Loot Protection & Safe Bank:** Dropping to 0 HP respawns the character at the nearest safe settlement shrine, logs a high-salience `personal` memory, and gently nudges caution tendencies:
  - **PvE / Environmental Death:** All carried **inventory items** drop on the ground (worn/equipped gear is retained) with a configurable **owner-only retrieval timer** (e.g., 300 ticks = 3 real minutes). After that timer expires, unclaimed items become public for surrounding inhabitants to take until despawn.
  - **AvA / Inhabitant-vs-Inhabitant Death (including Player vs. Agent):** Both carried **inventory AND worn/held equipment** drop on the ground. The **victor** receives immediate looting access during the protection window, while the same timer counts down before **other surrounding inhabitants** can claim any remaining loot.
  - **Personal Bank Guarantee:** Items and coins stored in an inhabitant's personal bank are **always safe** on death in every scenario.

### 5.4 Hardcore Oath (Stage 6+ Diegetic Mode)

Stages 1–5 operate under universal **Normal Mode**. Starting in Stage 6, inhabitants (both AI and human) may optionally discover and swear the in-world **Hardcore Oath** at the settlement shrine without breaking §11.3 (*No Creator Awareness*):

- **Memories Always Persist:** Even under the Hardcore Oath, an inhabitant's memories, knowledge, identity, and relationships are **never wiped**—they remember *why* they died and can learn from it.
- **Normal → Hardcore Oath (Fresh Slate):** Any normal inhabitant may swear the Oath at any time, which performs a full material & skill reset—wiping **all skill XP/stats, carried/worn items, coins, and personal bank contents**—so no normal-mode advantage can be carried into the Oath.
- **Death under the Hardcore Oath:** Standard PvE / AvA death loot rules apply and the **personal bank remains safe**, **except all skill XP/stats revert back to 0 / starting baseline** (Level 1; Hitpoints 10).
- **Hardcore Oath → Normal (Death-Gated):** A Hardcore Oathed inhabitant may **only** renounce the Oath and convert back to Normal **after dying** (after incurring the stat reset). Upon converting back to Normal, they **keep their personal bank**.

### 5.5 Security Gradient, Bank Sanctuary & Village Notice Board (Stage 2.5)

To foster DarkScape-inspired tension along inter-village roads without letting starter settlements devolve into spawn-camping, regions define layered spatial security zones:

| Security Tier | Scope | Combat & Enforcement Rules |
| :--- | :--- | :--- |
| **`bank_safe`** | Village Bank Pavilion | Violence is mechanically forbidden inside the sanctuary. Engaging in AvA combat applies a short **combat-tag cooldown** (`bank_combat_cooldown_ticks`, default `20` ticks = 12s) during which an attacker cannot claim bank sanctuary immunity or access the vault mid-fight. |
| **`guarded`** | Inner Village & Plaza | Guard-enforced peace. Initiating an unprovoked AvA attack marks the aggressor as an **Outlaw** (`outlaw_duration_ticks`, default `100` ticks = 60s) and alerts nearby village guards (`guard_alert_radius = 12`) to immediately pursue and neutralize them. |
| **`borderlands`** | Village Outskirts | Loosened security. Guards do not patrol here and only intervene if an unprovoked AvA attack occurs within reduced sight range (`borderlands_witness_radius = 6`), applying half the outlaw duration. |
| **`lawless`** | Inter-Village Roads & Deep Wilds | Full DarkScape wilds. Zero guard enforcement and no outlaw flagging; standard AvA full-loot rules apply while the personal bank remains always safe. |

- **Village Notice Board (Optional Goofy Chronicle):** Ashbrook Plaza hosts an ordinary interactable `Village Notice Board` summarizing lighthearted, event-derived records (e.g., *Shrine Regular* for most deaths, *Heartiest Appetite*, *Scourge of the Pastures*, *Goblin Bane*, *Tireless Gatherer*, *Butterfingers*, and *Village Polymath*). Reading the board is strictly voluntary and local (`interact` within range)—agents are never forced to check it, and neutral/humorous framing avoids distorting agent goals into leaderboard chasing.

---

## 6. AI Inhabitant Architecture (§7–10)

### 6.1 Two-Layer Mind: Deliberative (LLM) + Executive (Deterministic)

Agents **never** call the LLM every tick. Instead, each inhabitant runs a two-layer loop:

```mermaid
sequenceDiagram
    participant Sim as World Simulation (0.6s Tick)
    participant Exec as Agent Executive (Deterministic)
    participant Sched as Priority Scheduler
    participant LLM as Shared Local LLM (RX 6700 XT)

    Note over Exec,Sim: Routine phase — ZERO LLM tokens spent
    loop Every 0.6s tick while task active
        Exec->>Sim: Continue current task (walk path / chop oak / mine copper)
        Sim-->>Exec: Tick progress (logs gathered, XP gained, tile moved)
    end

    Note over Sim,LLM: Interrupt or Task Completion
    Sim-->>Sched: Event: Another inhabitant greeted agent (P0) OR Inventory full (P1)
    Sched->>LLM: Build isolated context (Identity + Traits + Goals + Retrieved Memories + Local View)
    LLM-->>Sched: Strict JSON Response (thought, dialogue?, goal_updates?, next_task)
    Sched->>Exec: Install new task / send speech via Shared Action Interface
    Exec->>Sim: Validated ActionRequest
```

### 6.2 Emergent Personality (§7.3)

Instead of static class labels, each inhabitant maintains 6 continuous tendencies in `[-1.0, +1.0]`:

- `caution_boldness` (retreats early vs. takes combat/exploration risks)
- `solitude_sociability` (keeps to self vs. initiates conversations/cooperation)
- `routine_curiosity` (sticks to reliable spots vs. explores unknown areas)
- `contentment_ambition` (modest survival vs. accumulating wealth/mastery)
- `thrift_generosity` (haggles hard/hoards vs. shares/fair trades)
- `impulsivity_patience` (switches goals quickly vs. grinds long-term skills)

Initial values are sampled near neutral (`N(0, 0.25)`) upon arrival. During periodic reflection (P3), salient memories can nudge a dimension by small bounded deltas (`±0.02` to `±0.05`), allowing personality to evolve organically from lived experience.

### 6.3 Epistemic Knowledge & Memory Separation (§8)

Every inhabitant queries **only its own rows** (`WHERE agent_id = ?`). Global world state is never injected into prompts.

| Category | Storage | Mutability | Example |
| :--- | :--- | :--- | :--- |
| **`general`** | Shared static seed + personal overrides | Immutable baseline | *"Trees yield logs; ores can be smelted at a furnace."* |
| **`mechanical`** | Discovered/known rules | Can be incomplete or learned via failure | *"Oak trees require Woodcutting level 15 and an axe."* |
| **`personal`** | Episodic log (`agent_memories`) | Append-only + periodic consolidated summaries | *"Day 3: Fled from a goblin near the NE road with 3 HP left."* |
| **`discovered`** | Spatial/entity facts (`agent_knowledge`) | Tagged with `last_verified_tick` (can go stale!) | *"Oak grove west of Ashbrook — verified Day 2."* |
| **`social`** | Second-hand claims (`agent_knowledge`) | Tagged with `source_agent_id`, `confidence`, `hops` | *"Maren claimed iron is in the SE hills (confidence: 0.6)."* |

**Memory Retrieval Scoring (per LLM call):**
Top-$K$ memories (default $K = 8$) are selected by a weighted sum:

$$\text{Score}(m) = 0.25 \cdot \text{Recency}(m) + 0.30 \cdot \text{Importance}(m) + 0.45 \cdot \text{CosineSim}(q, m)$$

- Embeddings (`384`-dim `BAAI/bge-small-en-v1.5`) run on the **Ryzen 7 5800X CPU** via `fastembed` (~2–4 ms per query), keeping **100% of the RX 6700 XT's 12 GB VRAM** free for the LLM and Godot.
- **Imperfect Memory & Mistakes (§7.4):** Because `discovered` facts carry `last_verified_tick` and `social` facts carry unverified claims from other agents, inhabitants naturally act on outdated maps, bad rumors, or flawed price assumptions—and learn when the authoritative simulation contradicts them.

### 6.4 Origin Groups (§10) & No Creator Awareness (§11.3)

- **Origin Groups:** Stored strictly as biographical metadata (`origin_group_id`, `arrival_day`, `arrival_location`, `initial_companions`). They **never** inject bonus trust, friendship, or faction flags into relationship calculations.
- **No Creator Awareness:** System prompts frame the world purely from the inhabitant's perspective. Words like *"simulation"*, *"LLM"*, *"player"*, *"experiment"*, *"user"*, or *"observer"* never appear in any agent prompt. The human user's character has the exact same entity schema (`entity_type` is hidden from agents; agents only see another named inhabitant).

---

## 7. Local LLM Infrastructure & RX 6700 XT Capacity Plan (§17 #9–10)

### 7.1 Hardware Allocation (Ryzen 7 5800X / RX 6700 XT 12 GB / 32 GB RAM)

| Component | Device | Resource Footprint |
| :--- | :--- | :--- |
| **Godot 4 2D Client** (when user is logged in) | RX 6700 XT + CPU | ~0.5–1.0 GB VRAM (2D sprites/tilemap) |
| **Shared Local LLM (`llama-server` Vulkan)** | RX 6700 XT (12 GB) | ~5.0–9.0 GB VRAM (model weights + KV cache) |
| **Embedding Model (`bge-small-en-v1.5` ONNX)** | Ryzen 7 5800X (CPU) | ~150 MB RAM, <4 ms/query |
| **Python World Server + SQLite** | Ryzen 7 5800X (CPU) | ~200–500 MB RAM, <2% CPU for 150 agents |

> [!TIP]
> **Why `llama.cpp` (`llama-server`) with Vulkan on RX 6700 XT?**
> The RX 6700 XT (`gfx1031` / RDNA 2) runs `llama.cpp`'s Vulkan backend reliably out of the box on both Windows and Linux with zero ROCm version-override headaches, supports **JSON-Schema / GBNF constrained decoding** (guaranteeing syntactically valid action output on the first try), and supports **KV-cache prompt prefix caching** + **parallel slots (`-np`)**. Our Python `LLMProvider` interface will speak standard OpenAI-compatible HTTP so you can seamlessly swap between `llama-server`, Ollama, LM Studio, or vLLM via a single config line.

### 7.2 Model Tier & Population Throughput Estimates

Assuming compact, structured prompts (~1,200 input tokens with ~500 cached prefix tokens; ~140 output tokens per decision):

| Stage / Population | Recommended Model (RX 6700 XT) | Est. Speed | Avg. Decision Latency | Sustainable Reasoning Rate |
| :--- | :--- | :---: | :---: | :--- |
| **Stage 3–5 (1–5 agents)** | **Qwen2.5-14B** or **Gemma-3-12B (`Q4_K_M`)** (~8.5 GB VRAM) *or* **Qwen2.5-7B (`Q6_K`)** (~6.2 GB) | ~25–35 tok/s (12–14B) / ~55–70 tok/s (7–8B) | ~2.5–5s | Plenty of headroom for rich dialogue & deep reflection |
| **Stage 7 (10–25 agents)** | **Qwen2.5-7B / Qwen3-8B (`Q4_K_M`)** (~4.8 GB VRAM, `-np 2` slots) | ~60–80 tok/s aggregate | ~2–4s | ~20–25 decisions/min (~1 decision per agent/min) |
| **Stage 8 (100–150 agents)** | **7B–8B (`Q4_K_M`)** (`-np 4` slots) + aggressive deterministic macro-tasks | ~75–100 tok/s aggregate | ~3–6s (P0 < 3s) | ~25–30 decisions/min (~1 decision per agent every 4–6 real min; P0 conversations preempt immediately) |

### 7.3 Four-Tier Priority Scheduler

1. **P0 — Immediate Social / Danger Interrupts:** Someone speaks directly to the agent, initiates a trade, or attacks them. Preempts lower queues immediately.
2. **P1 — Task Boundary / Action Failure:** Current multi-tick task finished (reached destination, inventory full, finished crafting) or was rejected by the simulation.
3. **P2 — Opportunistic Observation (Throttled):** Spotted an inhabitant or unexplored landmark nearby. Subject to per-agent and per-pair cooldowns so agents never feel artificially compelled to socialize (§9.1).
4. **P3 — Periodic Reflection & Ambition Review:** Fires every ~1–3 simulated hours (2.5–7.5 real minutes) when queue load is below 70%. Consolidates recent episodic memories, updates goals, and gently drifts personality tendencies.

---

## 8. Persistence & Database Schema (SQLite WAL)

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
    ENTITIES ||--o{ MARKET_ORDERS : posts
    WORLD_META ||--o{ GROUND_LOOT : holds

    WORLD_META {
        int id PK
        int current_tick
        float world_time_minutes
        text last_wall_clock_utc
        float time_scale
    }
    ENTITIES {
        text id PK
        text kind "player | ai_inhabitant | npc"
        text name
        text mortality_mode "normal (default) | future diegetic oath"
        text arrival_group_id FK
        int tile_x
        int tile_y
        text processing_tier "visible | nearby | distant"
        int hp
        int max_hp
        int coins
        text active_task_json
        text travel_state_json
    }
    GROUND_LOOT {
        text id PK
        int tile_x
        int tile_y
        text item_id
        int quantity
        text exclusive_entity_id "fallen owner (PvE) or victor (AvA)"
        int public_at_tick "when bystanders may loot"
        int despawn_at_tick
    }
    AGENT_PROFILES {
        text entity_id PK
        text traits_json "6 continuous floats [-1,1]"
        text arrival_history_json
        int last_decision_tick
        int last_reflection_tick
    }
    AGENT_MEMORIES {
        int id PK
        text agent_id FK
        int sim_tick
        text category "personal | consolidated"
        text summary
        float importance
        float valence
        blob embedding_f32
    }
    AGENT_KNOWLEDGE {
        int id PK
        text agent_id FK
        text category "general | mechanical | discovered | social"
        text subject_key
        text statement
        text source_agent_id
        float confidence
        int last_verified_tick
    }
    AGENT_RELATIONSHIPS {
        text agent_id PK
        text target_entity_id PK
        int first_met_tick
        int interaction_count
        float familiarity
        float trust
        float affinity
        text known_facts_json
        text recent_notes_json
    }
```

### Offline Shutdown & Recovery (§5.3, §17 #14)
- **Checkpointing:** Every 50 ticks (30 real seconds) + on clean `SIGINT`/`SIGTERM`, the server flushes dirty entity states, active tasks, travel progress, and `world_meta` inside a single SQLite transaction.
- **Recovery:** On startup, `current_tick` and `world_time_minutes` resume seamlessly from the last committed tick. The gap between `last_wall_clock_utc` and current wall time is logged as downtime—**never** converted into fabricated agent memories or conversations.

---

## 9. Observer Mode Isolation (§11.2, §13.2)

To guarantee zero leakage between administrative observation and player/agent gameplay:

- **Separate Endpoint & Port:** Gameplay runs on `ws://127.0.0.1:8765/game/ws`. Observer Mode runs on a dedicated interface `http://127.0.0.1:8766/observer` (lightweight HTML/JS dashboard served directly by FastAPI—no heavy frontend build step required).
- **Observer Capabilities (phased across Stages 2–7):**
  - Live 2D strategic world map showing all inhabitants, travel routes, and processing tiers (`Visible` / `Nearby` / `Distant`).
  - Inhabitant Inspector: live thought trace, current goals & ambitions, 5-category knowledge store, memory stream, personality drift chart, and relationship graph.
  - Economic Analytics (§13.2): wealth distribution, coin velocity, resource ownership concentration, market price trends, active suppliers, and newcomer accessibility.
  - Simulation Controls: pause/resume world clock, adjust `time_scale`, trigger configurable arrival batches (`2–3`, `4–6`, `10`, `25`), and inspect LLM queue latency/throughput.
  - **Invisible Admin QC Tools & World Snapshots (Stage 2.5):** Strictly isolated under `/observer/api/admin/*` with zero leakage into gameplay views or agent prompts (§11.3):
    - **Stealth Item Spawning:** Place any item onto a walkable tile as an ordinary public ground drop, with a pre-spawn sightline check (`require_stealth`) so items never materialize directly under an inhabitant's eyes, plus an optional hidden `qc_tag` for Observer-side telemetry.
    - **On-Demand NPC Spawning & Despawning:** Spawn fresh instances of existing NPC templates or custom-stat experimental NPCs (HP, attack/defense, max hit, aggro, drops) anywhere walkable, and despawn them cleanly after testing.
    - **World Backup Snapshots:** One-click SQLite online backup snapshots (`sqlite3.backup`) before QC experiments, with safe pause-restore-reload recovery.

---

## 10. Project Structure & Stage 1 Implementation Plan

### Repository Layout

```text
agents-escape/
├── shared/
│   ├── protocol/               # Canonical JSON schemas (actions, state diffs, events)
│   └── world_data/             # Chunk maps (Ashbrook Vale), items, recipes, skills, NPC defs
├── server/                     # Python 3.12+ Headless World Simulation & Agent Backend
│   ├── pyproject.toml
│   ├── app/
│   │   ├── main.py             # FastAPI app + 0.6s tick loop lifecycle
│   │   ├── config.py           # Tick rate, time scale, LLM endpoint, DB path
│   │   ├── sim/                # Authoritative World Engine (tick, map, pathfinding, actions, combat, skills, economy)
│   │   ├── agents/             # Agent Manager, Priority Scheduler, Executive, Context Builder, Memory & Embeddings
│   │   ├── llm/                # Swappable OpenAI-compatible provider (llama.cpp Vulkan / Ollama / Mock)
│   │   ├── persistence/        # SQLite WAL repository, migrations, checkpointing
│   │   ├── api/                # Player WebSocket & isolated Observer admin routes
│   │   └── observer_ui/        # Static lightweight Observer Mode dashboard
│   └── tests/                  # Deterministic tick, action validation, epistemic isolation tests
└── client/                     # Godot 4 2D Desktop Client (Inhabitant Mode)
    ├── project.godot
    ├── scenes/
    │   ├── Main.tscn           # World renderer, camera, click-to-move/interact controller
    │   ├── WorldRenderer.tscn  # Chunk TileMapLayer + dynamic entities & resource objects
    │   └── HUD.tscn            # OSRS-inspired inventory, skills, chat/log, action tooltip
    └── scripts/
        ├── NetworkClient.gd    # WebSocket connection, ActionRequest sender, state interpolation
        └── InputController.gd  # Click-to-move, right-click context actions
```

### Stage 1 — World Foundation Deliverables (Immediate Next Step)

Once you approve this architecture spec, Stage 1 will build and verify:

1. **Project Scaffolding & Shared Protocol:** Monorepo layout, Pydantic v2 action/event schemas, and `Ashbrook Vale` starter chunk (`32×32` village + surrounding forest/copper edge for fast Stage 1 iteration, immediately expandable to `4×4` chunks).
2. **Authoritative Python Simulation Server:**
   - Independent **0.6s tick engine** with accelerated **24× world clock**.
   - Grid collision & **A* pathfinding** for click-to-move.
   - Static & interactive **world objects** (trees, copper rocks, village signage, anvil, bank chest) with range-checked `inspect` and `interact` validation via the **Shared Action Interface**.
   - **SQLite WAL** baseline persistence (saves/restores world tick, clock, and character position on restart).
   - Automated **pytest suite** verifying authoritative validation (rejecting out-of-range/blocked actions), tick determinism, and persistence recovery.
3. **Godot 4 2D Top-Down Desktop Client:**
   - Connects over WebSocket to `ws://127.0.0.1:8765/game/ws`.
   - Renders the 2D tile world, world objects, player character, and smooth tick-interpolated movement.
   - Click-to-move, click-to-inspect/interact, and minimal HUD showing world clock, tile coordinates, and interaction log.
4. **Minimal Stage 1 Observer View (`http://127.0.0.1:8766/observer`):**
   - Live tick/world-clock readout, map overview, and pause/resume controls to confirm headless simulation operates smoothly even when Godot is closed.
