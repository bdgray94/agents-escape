# Agent's Escape — Stages 1–3: World Foundation, Mechanics, Security/QC & Autonomous AI Inhabitants

A persistent, independently operating 2D top-down fantasy world built around autonomous AI inhabitants. The world runs as a decoupled headless Python simulation with a Godot 4 desktop client (**Inhabitant Mode**) and a strictly isolated **Observer Mode** web dashboard.

## Included Systems (Stages 1–3)

- **Authoritative 0.6s Tick Engine & 24× World Clock** (`server/app/sim/engine.py`)
- **Ashbrook Vale (`32×32` starter region)** with A* pathfinding, Shrine of the Oath, Ashbrook Bank Chest, Village Notice Board, Smithy, Whispering Woods, Coppervein Hills, and Millstream River
- **Shared Action Interface** (`move_to`, `inspect`, `interact`, `stop`, `gather`, `attack`, `flee`, `eat`, `equip`, `unequip`, `drop`, `pickup`, `bank_deposit`, `bank_withdraw`, `say`, `whisper`, `rest`, `give_item`)
- **9 Interconnected Skills & OSRS Exponential XP Curve** (`Hitpoints`, `Attack`, `Defense`, `Woodcutting`, `Mining`, `Fishing`, `Smithing`, `Cooking`, `Crafting`)
- **28-Slot Inventory, Equipment Slots, & Always-Safe Personal Bank**
- **Resource Depletion & Respawning** (Pine/Oak Trees, Copper/Tin Veins, Fishing Spots)
- **Traditional Scripted NPCs** (Pasture Cows, Goblin Scavengers/Raiders, patrolling Ashbrook Guard, Shopkeeper Barnaby)
- **Deterministic Tick Combat + PvE/AvA Timed Loot Protection** (PvE drops inventory with owner timer; AvA drops inventory + worn gear with victor priority + bystander timer; personal bank always safe)
- **Bank Sanctuary & Guard-Enforced Security Gradient (Stage 2.5)** (`bank_safe` with AvA combat-tag cooldown, `guarded` village with guard-enforced Outlaw flagging, `borderlands` outskirts with reduced guard witness range, and `lawless` DarkScape-style wilds)
- **Ashbrook Village Notice Board (Stage 2.5)** — optional in-world goofy chronicle (*Shrine Regular*, *Heartiest Appetite*, *Scourge of the Pastures*, *Goblin Bane*, *Tireless Gatherer*, *Butterfingers*, *Ashbrook Polymath*)
- **Isolated Observer Admin QC Tools & World Snapshots (Stage 2.5)** — stealth item drops with sightline checks & hidden QC tracking tags, on-demand template or custom-stat NPC spawning/despawning, and one-click SQLite online backup/restore snapshots with zero creator leakage (§11.3)
- **Autonomous AI Inhabitants & Epistemic Mind Engine (Stage 3)** (`server/app/agents/`, `server/app/llm/`):
  - **Two-Layer Architecture:** Routine movement/gathering/combat runs deterministically at zero token cost; deliberative decisions fire on a **4-Tier Priority Scheduler** (`P0` speech/danger interrupts → `P1` task completion/failures → `P2` opportunistic ground loot/encounters → `P3` periodic reflection)
  - **6 Continuous Emergent Personality Dimensions** (`[-1.0, +1.0]`, neutral Gaussian arrival + bounded `±0.05` reflection drift; no fixed classes)
  - **Strictly Isolated 5-Category Memory & Knowledge** (`general`, `mechanical`, `personal`, `discovered`, `social`) with hybrid retrieval (`0.25·Recency + 0.30·Importance + 0.45·CosineSim`) and 384-dim CPU embeddings
  - **Swappable Local LLM Provider:** Speaks OpenAI-compatible HTTP (`/v1/chat/completions` with JSON Schema) to `llama-server` (Vulkan on RX 6700 XT) or Ollama, with an automatic personality-driven local fallback (`AE_LLM_PROVIDER=auto`) so the world works immediately even without a GPU server running
  - **Observer AI Minds Inspector:** Live thought traces, 6 trait bars, goals, memories, knowledge, relationships, and one-click Arrival Batch spawning (`+1`, `+3`, `+5`)
- **Full SQLite WAL Persistence** across clean restarts

---

## Quickstart (Windows 11, macOS Apple Silicon, or Linux)

### One-Click Launch (Recommended)

No terminal commands needed—just double-click the launcher in the repository root (or create a Desktop shortcut to it). Each launch automatically runs `git pull --ff-only` to grab the latest updates (skipping gracefully if offline, or disable with `AE_SKIP_UPDATE=1`), creates `.venv` on first run, and syncs Python dependencies when `requirements.txt` changes:

- **Windows 11:** Double-click `Start_Server.bat` (or `Start_Server_LAN.bat` to allow your Pixel / other LAN devices to connect).
- **macOS (MacBook Air M4):** Double-click `Start_Server.command` (or `Start_Server_LAN.command` for LAN/Pixel access; automatically uses `caffeinate -s` to prevent idle sleep).

### 1. Manual Terminal Launch (Optional)

```powershell
# Windows 11 (PowerShell) — from agents-escape/server
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python run_server.py
```

```bash
# macOS (MacBook Air M4) or Linux — from agents-escape/server
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python run_server.py
```

**Connect to a Local GPU LLM (Ollama, `llama-server`, or LM Studio):**
- By default (`AE_LLM_PROVIDER=auto`), `python run_server.py` **automatically discovers** Ollama (`http://127.0.0.1:11434`), `llama-server` (`http://127.0.0.1:8080/v1`), or LM Studio (`http://127.0.0.1:1234/v1`) and selects the best installed chat model (preferring `qwen3.5` / `qwen3` / `qwen2.5` / `llama`).
- For **Ollama + Qwen 3 / Qwen 3.5**, the server automatically uses Ollama's native `/api/chat` endpoint with `think: false` so reasoning models produce fast JSON game decisions instead of burning tokens on hidden `<think>` output.
- You can optionally pin a model or endpoint via `server/.env` (works on Windows, macOS, and Linux):
```env
# server/.env (optional)
AE_LLM_PROVIDER=ollama
AE_LLM_BASE_URL=http://127.0.0.1:11434
AE_LLM_MODEL=qwen3.5
```
- Or via shell env vars:
```bash
# Linux / macOS
AE_LLM_PROVIDER=ollama AE_LLM_MODEL=qwen3.5 python run_server.py

# Windows PowerShell
$env:AE_LLM_PROVIDER="ollama"; $env:AE_LLM_MODEL="qwen3.5"; python run_server.py
```

**Access from another device on your LAN or Tailscale (e.g., Windows PC or Pixel phone):**
```bash
# Bind on all interfaces instead of localhost only
AE_HOST=0.0.0.0 python run_server.py
```
Then open:
- **Play in Browser (Pixel / Mobile / MacBook):** `http://<host-ip>:8765/play`
- **Observer Mode (Desktop or Pixel Chrome):** `http://<host-ip>:8766/observer`
- **Godot 4 Inhabitant Client:** change the URL field in the top bar to `ws://<host-ip>:8765/game/ws` and click **Connect**.

### 2. Launch the Godot 4 Desktop Client (Inhabitant Mode)

1. Open **Godot 4** (4.3, 4.4, or newer).
2. Click **Import** and select `agents-escape/client/project.godot`.
3. Press **F5** (Run Project).

**Controls:**
- **Left-Click terrain:** Walk there via A* pathfinding
- **Left-Click tree / ore vein / fishing spot:** Walk over and gather (awards items + XP; nodes deplete & respawn)
- **Left-Click cow / goblin / guard / inhabitant:** Engage in tick-based melee combat
- **Left-Click glowing diamond on ground:** Pick up ground loot
- **Left-Click Bank Chest / Shrine / Notice Board / Signpost / Anvil:** Walk over and interact
- **Right-Click anything:** Inspect within sight range
- **Bottom-Left Chat Bar (`Say`):** Speak aloud to nearby inhabitants (AI residents within 10 tiles hear you, remember you, and respond!)
- **Right-Side Panel (`Bag` / `Skills` / `Gear` / `Bank`):** Eat bread, equip/unequip gear, drop items, deposit/withdraw at the Bank Chest, and watch live XP & level-ups
- **F:** Flee combat | **R:** Rest (+2 HP regen) | **S / Esc:** Stop | **Scroll:** Zoom

### 3. Run the Test Suite

```bash
# From agents-escape/server with .venv active
pytest -v
```
