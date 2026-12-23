# Agent's Escape — Stages 1 & 2: World Foundation & Basic Game Mechanics

A persistent, independently operating 2D top-down fantasy world built around autonomous AI inhabitants. The world runs as a decoupled headless Python simulation with a Godot 4 desktop client (**Inhabitant Mode**) and a strictly isolated **Observer Mode** web dashboard.

## Included Systems (Stages 1 & 2)

- **Authoritative 0.6s Tick Engine & 24× World Clock** (`server/app/sim/engine.py`)
- **Ashbrook Vale (`32×32` starter region)** with A* pathfinding, Shrine of the Oath, Ashbrook Bank Chest, Smithy, Whispering Woods, Coppervein Hills, and Millstream River
- **Shared Action Interface** (`move_to`, `inspect`, `interact`, `stop`, `gather`, `attack`, `flee`, `eat`, `equip`, `unequip`, `drop`, `pickup`, `bank_deposit`, `bank_withdraw`)
- **9 Interconnected Skills & OSRS Exponential XP Curve** (`Hitpoints`, `Attack`, `Defense`, `Woodcutting`, `Mining`, `Fishing`, `Smithing`, `Cooking`, `Crafting`)
- **28-Slot Inventory, Equipment Slots, & Always-Safe Personal Bank**
- **Resource Depletion & Respawning** (Pine/Oak Trees, Copper/Tin Veins, Fishing Spots)
- **Traditional Scripted NPCs** (Pasture Cows, Goblin Scavengers/Raiders, patrolling Ashbrook Guard, Shopkeeper Barnaby)
- **Deterministic Tick Combat + PvE/AvA Timed Loot Protection** (PvE drops inventory with owner timer; AvA drops inventory + worn gear with victor priority + bystander timer; personal bank always safe)
- **Full SQLite WAL Persistence** across clean restarts

---

## Quickstart (Windows 11, macOS Apple Silicon, or Linux)

### 1. Start the Authoritative World Server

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

**Access from another device on your LAN or Tailscale (e.g., Windows PC or Pixel phone):**
```bash
# Bind on all interfaces instead of localhost only
AE_HOST=0.0.0.0 python run_server.py
```
Then open:
- **Observer Mode (Desktop or Pixel Chrome):** `http://<host-ip>:8766/observer`
- **Godot 4 Inhabitant Client:** change the URL field in the top bar to `ws://<host-ip>:8765/game/ws` and click **Connect**.

### 2. Launch the Godot 4 Desktop Client (Inhabitant Mode)

1. Open **Godot 4** (4.3, 4.4, or newer).
2. Click **Import** and select `agents-escape/client/project.godot`.
3. Press **F5** (Run Project).

**Controls:**
- **Left-Click terrain:** Walk there via A* pathfinding
- **Left-Click tree / ore vein / fishing spot:** Walk over and gather (awards items + XP; nodes deplete & respawn)
- **Left-Click cow / goblin / guard:** Engage in tick-based melee combat
- **Left-Click glowing diamond on ground:** Pick up ground loot
- **Left-Click Bank Chest / Shrine / Signpost / Anvil:** Walk over and interact
- **Right-Click anything:** Inspect within sight range
- **Right-Side Panel (`Bag` / `Skills` / `Gear` / `Bank`):** Eat bread, equip/unequip gear, drop items, deposit/withdraw at the Bank Chest, and watch live XP & level-ups
- **F:** Flee combat | **S / Esc:** Stop | **Scroll:** Zoom

### 3. Run the Test Suite

```bash
# From agents-escape/server with .venv active
pytest -v
```
