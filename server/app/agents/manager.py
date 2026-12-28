from __future__ import annotations

import asyncio
import heapq
import logging
import random
import time
import uuid
from collections import deque
from typing import Any

from app.agents.context_builder import EpistemicContextBuilder
from app.agents.memory import AgentMemoryStore
from app.agents.personality import apply_trait_deltas, sample_initial_traits
from app.llm.embeddings import LocalEmbeddingEngine
from app.llm.provider import BaseLLMProvider, build_llm_provider
from app.protocol import ActionRequest, ActionResult, WorldEventView
from app.sim.engine import INSPECT_MAX_RANGE, SPEECH_HEAR_RANGE, SimEntity, WorldEngine

logger = logging.getLogger("agents_escape.agents")

P0_INTERRUPT = 0
P1_TASK_BOUNDARY = 1
P2_OPPORTUNISTIC = 2
P3_REFLECTION = 3

CONVERSATION_WINDOW_TICKS = 45
CONVERSATION_COOLDOWN_TICKS = 60

INHABITANT_NAME_POOL: tuple[str, ...] = (
    "Alden",
    "Maren",
    "Rowan",
    "Sera",
    "Bram",
    "Lyra",
    "Toren",
    "Nyx",
    "Cael",
    "Vex",
    "Orin",
    "Elin",
    "Kael",
    "Faye",
    "Dorian",
    "Tessa",
    "Garrick",
    "Sylvie",
    "Corvus",
    "Wren",
    "Halden",
    "Isolde",
    "Joren",
    "Maia",
    "Oswin",
    "Petra",
    "Quin",
    "Rhea",
    "Stellan",
    "Yara",
)


class AgentManager:
    """
    Two-Layer Autonomous AI Inhabitant Manager & 4-Tier Priority Scheduler (§6–10).

    - Routine multi-tick execution runs deterministically inside WorldEngine (zero LLM calls).
    - Deliberative LLM calls fire only on P0/P1/P2/P3 wakes via an isolated epistemic context.
    - Every agent action is submitted through the exact same Shared Action Interface as players.
    """

    def __init__(
        self,
        engine: WorldEngine,
        llm_provider: BaseLLMProvider | None = None,
        embedder: LocalEmbeddingEngine | None = None,
        rng_seed: int | None = None,
    ) -> None:
        self.engine = engine
        self.config = engine.config
        self.rng = random.Random(rng_seed)
        self.embedder = embedder or LocalEmbeddingEngine(
            enable_fastembed=self.config.enable_fastembed
        )
        self.llm = llm_provider or build_llm_provider(self.config, rng_seed=rng_seed)
        self.memory = AgentMemoryStore(engine.db, self.embedder)
        self.context_builder = EpistemicContextBuilder(engine, self.memory)

        self.profiles: dict[str, dict[str, Any]] = {}
        self._recent_speech_by_agent: dict[str, deque[dict[str, Any]]] = {}
        self._pair_conversations: dict[tuple[str, str], dict[str, Any]] = {}
        self._last_action_feedback: dict[str, dict[str, Any]] = {}

        # 4-tier priority queue with per-agent deduplication & delayed speech pacing
        self._heap: list[tuple[int, int, str, str]] = []
        self._delayed_wakes: list[tuple[int, int, str, str]] = []
        self._pending_priority: dict[str, int] = {}
        self._in_flight: set[str] = set()
        self._seq: int = 0
        self._wake_event = asyncio.Event()
        self._workers: list[asyncio.Task[None]] = []
        self._running = False

        # Observer-only telemetry & action diagnostics log
        self._total_decisions = 0
        self._total_reflections = 0
        self._total_latency_ms = 0.0
        self._priority_counts: dict[str, int] = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
        self._diagnostics: deque[dict[str, Any]] = deque(maxlen=250)
        self._diag_seq: int = 0
        self._rejected_action_count: int = 0
        self._trade_ignored_count: int = 0

        # Subscribe to authoritative WorldEngine streams
        self.engine.add_tick_listener(self._on_tick)
        self.engine.add_action_result_listener(self._on_action_result)
        self.engine.set_agent_metrics_provider(self.get_metrics)

    async def initialize(self, spawn_initial_if_empty: bool = True) -> None:
        """Probe local LLM server, load persisted AI profiles, and optionally spawn the starter batch."""
        await self.llm.probe()
        await self.reload_from_db()

        existing_ai = [
            e for e in self.engine.entities.values() if e.kind == "ai_inhabitant"
        ]
        # Backfill profiles for any pre-existing ai_inhabitant entities without a profile row
        for ent in existing_ai:
            if ent.id not in self.profiles:
                await self._init_profile_for_existing_entity(ent)

        if spawn_initial_if_empty and not existing_ai and self.config.initial_agent_count > 0:
            await self.spawn_arrival_batch(count=self.config.initial_agent_count)

    async def reload_from_db(self) -> None:
        """Reload all AI inhabitant profiles cleanly from SQLite (used on boot & snapshot restore)."""
        self.profiles = await self.engine.db.load_agent_profiles()
        self._recent_speech_by_agent.clear()
        self._pair_conversations.clear()
        self._heap.clear()
        self._delayed_wakes.clear()
        self._pending_priority.clear()
        self._diagnostics.clear()
        for eid in list(self.profiles.keys()):
            if eid not in self.engine.entities:
                self.profiles.pop(eid, None)

    async def _init_profile_for_existing_entity(self, ent: SimEntity) -> dict[str, Any]:
        traits = sample_initial_traits(self.rng)
        arrival_history = {
            "arrival_group_id": ent.arrival_group_id or f"grp_{uuid.uuid4().hex[:8]}",
            "arrival_day": self.engine.world_time.day,
            "arrival_location": self.engine.world_map.region_name,
            "initial_companions": [],
        }
        await self.memory.seed_new_agent(ent.id, self.engine.current_tick)
        await self.engine.db.upsert_agent_profile(
            entity_id=ent.id,
            traits=traits,
            arrival_history=arrival_history,
            last_decision_tick=self.engine.current_tick,
            last_reflection_tick=self.engine.current_tick,
            llm_provider_used=self.llm.provider_name,
        )
        profile = {
            "entity_id": ent.id,
            "traits": traits,
            "arrival_history": arrival_history,
            "last_decision_tick": self.engine.current_tick,
            "last_reflection_tick": self.engine.current_tick,
            "last_thought": "",
            "last_dialogue": "",
            "decision_count": 0,
            "llm_provider_used": self.llm.provider_name,
        }
        self.profiles[ent.id] = profile
        return profile

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        for idx in range(self.config.llm_max_concurrent):
            task = asyncio.create_task(self._worker_loop(), name=f"agent_llm_worker_{idx}")
            self._workers.append(task)

    async def stop(self) -> None:
        self._running = False
        self._wake_event.set()
        for task in self._workers:
            task.cancel()
        for task in self._workers:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._workers.clear()
        await self.llm.close()

    # ------------------------------------------------------------------
    # Arrival Group Spawner (§10 — Strictly Biographical Metadata)
    # ------------------------------------------------------------------
    def _pick_unique_name(self, used_names: set[str]) -> str:
        available = [n for n in INHABITANT_NAME_POOL if n not in used_names]
        if available:
            name = self.rng.choice(available)
            used_names.add(name)
            return name
        for suffix in range(2, 500):
            base = self.rng.choice(INHABITANT_NAME_POOL)
            candidate = f"{base} {suffix}"
            if candidate not in used_names:
                used_names.add(candidate)
                return candidate
        return f"Traveler {uuid.uuid4().hex[:4]}"

    async def spawn_arrival_batch(
        self,
        count: int = 3,
        names: list[str] | None = None,
        spawn_xy: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """Spawn a batch of new autonomous AI inhabitants sharing neutral biographical arrival metadata."""
        clamped = max(1, min(25, int(count)))
        group_id = f"grp_{uuid.uuid4().hex[:8]}"
        arrival_day = self.engine.world_time.day
        arrival_loc = self.engine.world_map.region_name

        used_names = {e.name for e in self.engine.entities.values() if e.is_inhabitant}
        chosen_names: list[str] = []
        for idx in range(clamped):
            if names and idx < len(names) and names[idx].strip():
                nm = names[idx].strip()[:32]
                used_names.add(nm)
            else:
                nm = self._pick_unique_name(used_names)
            chosen_names.append(nm)

        center = spawn_xy or self.engine.world_map.spawn_tile
        spawn_candidates = self.engine.world_map.walkable_tiles_in_range(center[0], center[1], 2)
        spawn_candidates.sort(key=lambda pt: (abs(pt[0] - center[0]) + abs(pt[1] - center[1]), pt[1], pt[0]))
        if not spawn_candidates:
            spawn_candidates = [self.engine.world_map.spawn_tile]

        created_ids: list[str] = []
        created_views: list[dict[str, Any]] = []

        for idx, nm in enumerate(chosen_names):
            agent_id = f"agent_{uuid.uuid4().hex[:8]}"
            xy = spawn_candidates[idx % len(spawn_candidates)]
            ent = self.engine.ensure_entity(
                entity_id=agent_id,
                name=nm,
                kind="ai_inhabitant",
                spawn_xy=xy,
                arrival_group_id=group_id,
            )
            created_ids.append(ent.id)

        # Persist entities first so SQLite foreign keys for agent_profiles/memories are satisfied
        await self.engine.save_checkpoint()

        await self.engine.db.save_arrival_group(
            group_id=group_id,
            created_tick=self.engine.current_tick,
            arrival_day=arrival_day,
            arrival_location=arrival_loc,
            member_ids=created_ids,
        )

        for eid, nm in zip(created_ids, chosen_names):
            companions = [other_name for other_name in chosen_names if other_name != nm]
            traits = sample_initial_traits(self.rng)
            arrival_history = {
                "arrival_group_id": group_id,
                "arrival_day": arrival_day,
                "arrival_location": arrival_loc,
                "initial_companions": companions,
            }
            await self.memory.seed_new_agent(eid, self.engine.current_tick)
            await self.memory.add_memory(
                agent_id=eid,
                sim_tick=self.engine.current_tick,
                summary=(
                    f"Arrived in {arrival_loc} on Day {arrival_day}"
                    + (f" alongside {', '.join(companions)}." if companions else ".")
                ),
                importance=0.75,
                valence=0.1,
                category="personal",
            )
            await self.engine.db.add_agent_goal(
                agent_id=eid,
                title=f"Get my bearings in {arrival_loc} and practice useful skills",
                priority=5,
                tick=self.engine.current_tick,
            )
            await self.engine.db.upsert_agent_profile(
                entity_id=eid,
                traits=traits,
                arrival_history=arrival_history,
                last_decision_tick=0,
                last_reflection_tick=self.engine.current_tick,
                llm_provider_used=self.llm.provider_name,
            )
            self.profiles[eid] = {
                "entity_id": eid,
                "traits": traits,
                "arrival_history": arrival_history,
                "last_decision_tick": 0,
                "last_reflection_tick": self.engine.current_tick,
                "last_thought": "",
                "last_dialogue": "",
                "decision_count": 0,
                "llm_provider_used": self.llm.provider_name,
            }
            self.schedule_wake(eid, P1_TASK_BOUNDARY, "arrived_in_world")
            created_views.append(
                {
                    "id": eid,
                    "name": nm,
                    "traits": traits,
                    "arrival_group_id": group_id,
                }
            )

        return {
            "arrival_group_id": group_id,
            "count": len(created_ids),
            "agents": created_views,
        }

    async def remove_agent(self, agent_id: str) -> dict[str, Any]:
        """Permanently remove a single AI inhabitant and cascade-clean its mind & state."""
        if agent_id not in self.profiles:
            raise KeyError(f"AI inhabitant '{agent_id}' not found.")
        self.profiles.pop(agent_id, None)
        self._recent_speech_by_agent.pop(agent_id, None)
        self._pending_priority.pop(agent_id, None)
        self._in_flight.discard(agent_id)
        self._delayed_wakes = [w for w in self._delayed_wakes if w[2] != agent_id]
        for pair in list(self._pair_conversations.keys()):
            if agent_id in pair:
                self._pair_conversations.pop(pair, None)
        return await self.engine.admin_remove_entity(agent_id)

    async def reset_all_agents(self, respawn_count: int = 0) -> dict[str, Any]:
        """Remove all AI inhabitants cleanly and optionally spawn a fresh arrival batch."""
        removed_ids = list(self.profiles.keys())
        for aid in removed_ids:
            try:
                await self.remove_agent(aid)
            except KeyError:
                pass
        self._heap.clear()
        self._delayed_wakes.clear()
        self._pending_priority.clear()
        self._pair_conversations.clear()
        self._recent_speech_by_agent.clear()
        respawned: dict[str, Any] | None = None
        if respawn_count > 0:
            respawned = await self.spawn_arrival_batch(count=respawn_count)
        return {
            "removed_count": len(removed_ids),
            "removed_ids": removed_ids,
            "respawned": respawned,
        }

    # ------------------------------------------------------------------
    # 4-Tier Priority Scheduler (§7.3)
    # ------------------------------------------------------------------
    def _compute_speech_delay_ticks(self, message: str) -> int:
        lo = self.config.agent_speech_reply_delay_min_ticks
        hi = max(lo, self.config.agent_speech_reply_delay_max_ticks)
        if hi <= 0:
            return 0
        reading_extra = min(4, len(message) // 45)
        return self.rng.randint(lo, hi) + reading_extra

    def schedule_delayed_wake(
        self, agent_id: str, priority: int, reason: str, delay_ticks: int
    ) -> None:
        if agent_id not in self.profiles:
            return
        if delay_ticks <= 0:
            self.schedule_wake(agent_id, priority, reason)
            return
        ready_tick = self.engine.current_tick + delay_ticks
        self._delayed_wakes.append((ready_tick, priority, agent_id, reason))

    def schedule_wake(self, agent_id: str, priority: int, reason: str) -> None:
        if agent_id not in self.profiles:
            return
        prev = self._pending_priority.get(agent_id)
        if prev is not None and prev <= priority:
            return
        self._pending_priority[agent_id] = priority
        self._seq += 1
        heapq.heappush(self._heap, (priority, self._seq, agent_id, reason))
        key = f"P{priority}"
        if key in self._priority_counts:
            self._priority_counts[key] += 1
        self._wake_event.set()

    async def _worker_loop(self) -> None:
        while self._running:
            if self.engine.paused or not self._heap:
                self._wake_event.clear()
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
                continue

            item = self._pop_next_ready()
            if item is None:
                await asyncio.sleep(0.1)
                continue

            priority, agent_id, reason = item
            self._in_flight.add(agent_id)
            try:
                if priority == P3_REFLECTION:
                    await self.step_agent_reflection(agent_id)
                else:
                    await self.step_agent_decision(agent_id, reason=reason)
            except Exception as exc:
                logger.exception("Agent worker error for %s: %s", agent_id, exc)
            finally:
                self._in_flight.discard(agent_id)

    def _pop_next_ready(self) -> tuple[int, str, str] | None:
        skipped: list[tuple[int, int, str, str]] = []
        chosen: tuple[int, str, str] | None = None
        while self._heap:
            prio, seq, aid, reason = heapq.heappop(self._heap)
            # Drop stale deduplicated entries
            if self._pending_priority.get(aid) != prio:
                continue
            if aid in self._in_flight:
                skipped.append((prio, seq, aid, reason))
                continue
            self._pending_priority.pop(aid, None)
            chosen = (prio, aid, reason)
            break
        for entry in skipped:
            heapq.heappush(self._heap, entry)
        return chosen

    # ------------------------------------------------------------------
    # Authoritative Tick & Event Perception Routing (§4.1, §8)
    # ------------------------------------------------------------------
    async def _on_action_result(self, res: ActionResult) -> None:
        if res.actor_id not in self.profiles:
            return
        agent = self.engine.entities.get(res.actor_id)
        if agent is None:
            return

        if res.status == "rejected":
            code = res.reason_code or "UNKNOWN"
            # Learn mechanical rules organically through failure (§7.4)
            if code in (
                "INSUFFICIENT_SKILL_LEVEL",
                "MISSING_REQUIRED_TOOL",
                "BANK_SANCTUARY_NO_COMBAT",
                "TARGET_IN_BANK_SANCTUARY",
                "BANK_COMBAT_COOLDOWN",
                "LOOT_PROTECTED",
                "USE_SHOP_ACTIONS",
            ):
                await self.memory.record_mechanical_knowledge(
                    agent_id=agent.id,
                    subject_key=f"rule_{code.lower()}",
                    statement=res.message,
                    tick=self.engine.current_tick,
                )
            elif code == "RESOURCE_DEPLETED":
                await self.memory.add_memory(
                    agent_id=agent.id,
                    sim_tick=self.engine.current_tick,
                    summary=res.message,
                    importance=0.35,
                    valence=-0.1,
                )
            self.schedule_wake(agent.id, P1_TASK_BOUNDARY, f"action_rejected:{code}")
        elif res.status == "completed":
            if res.details.get("kind") == "notice_board":
                await self.memory.add_memory(
                    agent_id=agent.id,
                    sim_tick=self.engine.current_tick,
                    summary=f"Read the Village Notice Board: {res.message[:160]}",
                    importance=0.45,
                    valence=0.1,
                )
                motd = res.details.get("notice_motd")
                if isinstance(motd, dict) and str(motd.get("message", "")).strip():
                    author = str(motd.get("author", "Town Crier")).strip() or "Town Crier"
                    await self.memory.record_discovered_knowledge(
                        agent_id=agent.id,
                        subject_key="village_bulletin",
                        statement=f"Village Notice Board ({author}): {str(motd['message']).strip()}",
                        tick=self.engine.current_tick,
                    )
                    nid = int(motd.get("notice_id", 0) or 0)
                    if nid > 0:
                        await self.memory.record_discovered_knowledge(
                            agent_id=agent.id,
                            subject_key=f"read_notice_{nid}",
                            statement=f"Read notice #{nid} ({author}): {str(motd['message']).strip()[:120]}",
                            tick=self.engine.current_tick,
                        )

    def _record_pair_utterance(
        self, speaker_id: str, listener_id: str, current_tick: int, message: str
    ) -> tuple[bool, int]:
        """
        Track turn count & cooldown between two inhabitants so conversations flow naturally
        (1–2 exchanges) instead of trapping agents in an infinite reply ping-pong loop.
        """
        pair_key = (min(speaker_id, listener_id), max(speaker_id, listener_id))
        state = self._pair_conversations.setdefault(
            pair_key, {"turns": 0, "last_tick": -999, "cooldown_until": -999}
        )
        elapsed = current_tick - int(state["last_tick"])
        if elapsed > CONVERSATION_WINDOW_TICKS:
            state["turns"] = 0

        is_question = "?" in message
        # If pair is in cooldown, only a fresh direct question after a pause may reopen briefly
        if current_tick < int(state["cooldown_until"]):
            if not (is_question and elapsed >= 10 and int(state["turns"]) < 4):
                state["last_tick"] = current_tick
                return False, int(state["turns"])

        state["turns"] = int(state["turns"]) + 1
        state["last_tick"] = current_tick
        turns = int(state["turns"])

        if turns == 1:
            return True, turns
        if turns == 2:
            if is_question:
                return True, turns
            state["cooldown_until"] = current_tick + CONVERSATION_COOLDOWN_TICKS
            return False, turns

        # 3+ utterances in one burst: conclude conversation cleanly and apply cooldown
        state["cooldown_until"] = current_tick + CONVERSATION_COOLDOWN_TICKS
        return False, turns

    async def _on_tick(self, current_tick: int, tick_events: list[WorldEventView]) -> None:
        # 0. Promote any delayed speech wakes whose reading/response pause has elapsed
        if self._delayed_wakes:
            remaining: list[tuple[int, int, str, str]] = []
            for ready_tick, prio, aid, reason in self._delayed_wakes:
                if ready_tick <= current_tick:
                    self.schedule_wake(aid, prio, reason)
                else:
                    remaining.append((ready_tick, prio, aid, reason))
            self._delayed_wakes = remaining

        # 1. Route ONLY local sensory events into each AI inhabitant's perception
        for ev in tick_events:
            # Strictly never expose admin/observer events (§11.3)
            if ev.event_type.startswith("admin_") or bool(ev.payload.get("observer_only", False)):
                continue

            if ev.event_type == "speech_said" and ev.x is not None and ev.y is not None:
                speaker_id = str(ev.payload.get("speaker_id", ""))
                speaker_name = str(ev.payload.get("speaker_name", "Someone"))
                addressed_to_id = ev.payload.get("addressed_to_id")
                addressed_to_name = ev.payload.get("addressed_to_name")
                message = str(ev.payload.get("message", ""))

                nearby_listeners: list[tuple[int, str, SimEntity]] = []
                for aid in list(self.profiles.keys()):
                    if aid == speaker_id:
                        continue
                    agent = self.engine.entities.get(aid)
                    if agent is None or not agent.is_alive:
                        continue
                    dist = self.engine.world_map.chebyshev_distance(agent.x, agent.y, ev.x, ev.y)
                    if dist <= SPEECH_HEAR_RANGE:
                        nearby_listeners.append((dist, aid, agent))

                # For unaddressed general remarks, pick at most one close, non-busy, off-cooldown listener
                general_responder_id: str | None = None
                if addressed_to_id is None and nearby_listeners:
                    candidates = []
                    for dist, aid, agent in nearby_listeners:
                        if dist > 6:
                            continue
                        pair_key = (min(speaker_id, aid), max(speaker_id, aid))
                        pstate = self._pair_conversations.get(pair_key)
                        if pstate is not None and (
                            current_tick < int(pstate.get("cooldown_until", -999))
                            or current_tick - int(pstate.get("last_tick", -999)) < CONVERSATION_WINDOW_TICKS
                        ):
                            continue
                        idle_rank = 0 if agent.activity == "idle" else 1
                        candidates.append((idle_rank, dist, aid))
                    if candidates:
                        candidates.sort()
                        general_responder_id = candidates[0][2]

                for dist, aid, agent in nearby_listeners:
                    addressed_to_you = addressed_to_id == aid
                    overheard = addressed_to_id is not None and addressed_to_id != aid

                    expects_reply = False
                    turns = 0
                    if addressed_to_you:
                        expects_reply, turns = self._record_pair_utterance(
                            speaker_id, aid, current_tick, message
                        )
                    elif addressed_to_id is None and aid == general_responder_id:
                        expects_reply, turns = self._record_pair_utterance(
                            speaker_id, aid, current_tick, message
                        )

                    buf = self._recent_speech_by_agent.setdefault(aid, deque(maxlen=6))
                    buf.append(
                        {
                            "tick": current_tick,
                            "channel": "say",
                            "speaker_id": speaker_id,
                            "speaker_name": speaker_name,
                            "addressed_to_id": addressed_to_id,
                            "addressed_to_name": addressed_to_name,
                            "addressed_to_you": addressed_to_you,
                            "overheard": overheard,
                            "expects_reply": expects_reply,
                            "conversation_turns": turns,
                            "message": message,
                        }
                    )

                    if overheard:
                        # Passive awareness only — bystanders do NOT wake or assume it was for them
                        await self.memory.add_memory(
                            agent_id=aid,
                            sim_tick=current_tick,
                            summary=f'Overheard {speaker_name} say to {addressed_to_name}: "{message}"',
                            importance=0.30,
                            valence=0.0,
                        )
                    elif addressed_to_you:
                        await self.memory.add_memory(
                            agent_id=aid,
                            sim_tick=current_tick,
                            summary=f'{speaker_name} said to me: "{message}"',
                            importance=0.60,
                            valence=0.05,
                        )
                        await self.memory.update_relationship(
                            agent_id=aid,
                            target_entity_id=speaker_id,
                            target_name=speaker_name,
                            current_tick=current_tick,
                            familiarity_delta=0.05,
                            note=f'Said to me: "{message[:80]}"',
                        )
                        if expects_reply:
                            self.schedule_delayed_wake(
                                aid,
                                P0_INTERRUPT,
                                f"heard_speech:{speaker_name}",
                                delay_ticks=self._compute_speech_delay_ticks(message),
                            )
                    else:
                        await self.memory.add_memory(
                            agent_id=aid,
                            sim_tick=current_tick,
                            summary=f'Heard {speaker_name} say nearby: "{message}"',
                            importance=0.40,
                            valence=0.02,
                        )
                        if expects_reply:
                            await self.memory.update_relationship(
                                agent_id=aid,
                                target_entity_id=speaker_id,
                                target_name=speaker_name,
                                current_tick=current_tick,
                                familiarity_delta=0.03,
                                note=f'Said nearby: "{message[:80]}"',
                            )
                            self.schedule_delayed_wake(
                                aid,
                                P2_OPPORTUNISTIC,
                                f"heard_general_speech:{speaker_name}",
                                delay_ticks=self._compute_speech_delay_ticks(message),
                            )

            elif ev.event_type == "speech_whispered":
                speaker_id = str(ev.payload.get("speaker_id", ""))
                speaker_name = str(ev.payload.get("speaker_name", "Someone"))
                target_id = str(ev.payload.get("target_id", ""))
                message = str(ev.payload.get("message", ""))
                if target_id in self.profiles:
                    expects_reply, turns = self._record_pair_utterance(
                        speaker_id, target_id, current_tick, message
                    )
                    buf = self._recent_speech_by_agent.setdefault(target_id, deque(maxlen=6))
                    buf.append(
                        {
                            "tick": current_tick,
                            "channel": "whisper",
                            "speaker_id": speaker_id,
                            "speaker_name": speaker_name,
                            "addressed_to_id": target_id,
                            "addressed_to_name": self.engine.entities[target_id].name
                            if target_id in self.engine.entities
                            else None,
                            "addressed_to_you": True,
                            "overheard": False,
                            "expects_reply": expects_reply,
                            "conversation_turns": turns,
                            "message": message,
                        }
                    )
                    await self.memory.add_memory(
                        agent_id=target_id,
                        sim_tick=current_tick,
                        summary=f'{speaker_name} whispered privately: "{message}"',
                        importance=0.68,
                        valence=0.1,
                    )
                    await self.memory.update_relationship(
                        agent_id=target_id,
                        target_entity_id=speaker_id,
                        target_name=speaker_name,
                        current_tick=current_tick,
                        familiarity_delta=0.08,
                        trust_delta=0.03,
                        note=f'Whispered: "{message[:80]}"',
                    )
                    if expects_reply:
                        self.schedule_delayed_wake(
                            target_id,
                            P0_INTERRUPT,
                            f"heard_whisper:{speaker_name}",
                            delay_ticks=self._compute_speech_delay_ticks(message),
                        )

            elif ev.event_type == "item_given":
                giver_id = str(ev.payload.get("giver_id", ""))
                giver_name = str(ev.payload.get("giver_name", "Someone"))
                receiver_id = str(ev.payload.get("receiver_id", ""))
                item_name = str(ev.payload.get("item_name", "an item"))
                qty = int(ev.payload.get("quantity", 1))
                if receiver_id in self.profiles:
                    await self.memory.add_memory(
                        agent_id=receiver_id,
                        sim_tick=current_tick,
                        summary=f"{giver_name} gifted me {item_name} x{qty}.",
                        importance=0.75,
                        valence=0.6,
                    )
                    await self.memory.update_relationship(
                        agent_id=receiver_id,
                        target_entity_id=giver_id,
                        target_name=giver_name,
                        current_tick=current_tick,
                        trust_delta=0.12,
                        affinity_delta=0.15,
                        familiarity_delta=0.1,
                        note=f"Gave me {item_name} x{qty}.",
                    )
                    self.schedule_wake(receiver_id, P0_INTERRUPT, f"received_gift:{giver_name}")

            elif ev.event_type == "trade_offered":
                from_id = str(ev.payload.get("from_entity_id", ""))
                from_name = str(ev.payload.get("from_name", "Someone"))
                to_id = str(ev.payload.get("to_entity_id", ""))
                off_sum = str(ev.payload.get("offer_summary", ""))
                req_sum = str(ev.payload.get("request_summary", ""))
                if to_id in self.profiles:
                    await self.memory.add_memory(
                        agent_id=to_id,
                        sim_tick=current_tick,
                        summary=f"{from_name} offered me a trade: {off_sum} for {req_sum}.",
                        importance=0.68,
                        valence=0.1,
                    )
                    await self.memory.update_relationship(
                        agent_id=to_id,
                        target_entity_id=from_id,
                        target_name=from_name,
                        current_tick=current_tick,
                        familiarity_delta=0.04,
                        note=f"Offered trade: {off_sum} for {req_sum}.",
                    )
                    self.schedule_delayed_wake(
                        to_id,
                        P0_INTERRUPT,
                        f"trade_offer:{from_name}",
                        delay_ticks=self._compute_speech_delay_ticks(f"{off_sum} for {req_sum}"),
                    )

            elif ev.event_type == "trade_completed":
                from_id = str(ev.payload.get("from_entity_id", ""))
                from_name = str(ev.payload.get("from_name", "Someone"))
                to_id = str(ev.payload.get("to_entity_id", ""))
                to_name = str(ev.payload.get("to_name", "Someone"))
                off_sum = str(ev.payload.get("offer_summary", ""))
                req_sum = str(ev.payload.get("request_summary", ""))
                if from_id in self.profiles:
                    await self.memory.add_memory(
                        agent_id=from_id,
                        sim_tick=current_tick,
                        summary=f"Completed trade with {to_name}: gave {off_sum} and received {req_sum}.",
                        importance=0.72,
                        valence=0.45,
                    )
                    await self.memory.update_relationship(
                        agent_id=from_id,
                        target_entity_id=to_id,
                        target_name=to_name,
                        current_tick=current_tick,
                        trust_delta=0.08,
                        affinity_delta=0.10,
                        familiarity_delta=0.08,
                        note=f"Traded {off_sum} for {req_sum}.",
                    )
                if to_id in self.profiles:
                    await self.memory.add_memory(
                        agent_id=to_id,
                        sim_tick=current_tick,
                        summary=f"Completed trade with {from_name}: received {off_sum} for {req_sum}.",
                        importance=0.72,
                        valence=0.45,
                    )
                    await self.memory.update_relationship(
                        agent_id=to_id,
                        target_entity_id=from_id,
                        target_name=from_name,
                        current_tick=current_tick,
                        trust_delta=0.08,
                        affinity_delta=0.10,
                        familiarity_delta=0.08,
                        note=f"Traded {req_sum} for {off_sum}.",
                    )

            elif ev.event_type == "trade_declined":
                from_id = str(ev.payload.get("from_entity_id", ""))
                to_name = str(ev.payload.get("to_name", "Someone"))
                cancelled = bool(ev.payload.get("cancelled_by_offerer", False))
                if not cancelled and from_id in self.profiles:
                    await self.memory.add_memory(
                        agent_id=from_id,
                        sim_tick=current_tick,
                        summary=f"{to_name} declined my trade offer.",
                        importance=0.40,
                        valence=-0.05,
                    )

            elif ev.event_type == "combat_hit":
                target_id = str(ev.payload.get("target_id", ""))
                attacker_id = str(ev.payload.get("attacker_id", ""))
                if target_id in self.profiles:
                    target = self.engine.entities.get(target_id)
                    attacker = self.engine.entities.get(attacker_id)
                    if target is not None and target.hp <= max(2, int(target.max_hp * 0.45)):
                        self.schedule_wake(target_id, P0_INTERRUPT, "low_hp_in_combat")
                    if attacker is not None and attacker.is_inhabitant:
                        await self.memory.update_relationship(
                            agent_id=target_id,
                            target_entity_id=attacker.id,
                            target_name=attacker.name,
                            current_tick=current_tick,
                            trust_delta=-0.18,
                            affinity_delta=-0.2,
                            note="Attacked me in combat.",
                        )

            elif ev.event_type == "inhabitant_defeated":
                victim_id = str(ev.payload.get("victim_id", ""))
                killer_id = str(ev.payload.get("killer_id", ""))
                if victim_id in self.profiles:
                    killer = self.engine.entities.get(killer_id)
                    kname = killer.name if killer else "a foe"
                    await self.memory.add_memory(
                        agent_id=victim_id,
                        sim_tick=current_tick,
                        summary=f"Was defeated by {kname} and awakened at the Shrine of the Oath.",
                        importance=0.95,
                        valence=-0.9,
                    )
                    # Gentle caution nudge on defeat (§5.3)
                    prof = self.profiles[victim_id]
                    prof["traits"] = apply_trait_deltas(
                        prof["traits"], {"caution_boldness": -0.03}
                    )
                    await self._save_profile(victim_id)
                    self.schedule_wake(victim_id, P1_TASK_BOUNDARY, "respawned_after_defeat")

            elif ev.event_type == "skill_level_up":
                aid = str(ev.actor_id or "")
                if aid in self.profiles:
                    await self.memory.add_memory(
                        agent_id=aid,
                        sim_tick=current_tick,
                        summary=ev.summary,
                        importance=0.65,
                        valence=0.6,
                    )

        # 2. Periodic task-boundary (P1), opportunistic loot (P2), and reflection (P3) wakes
        for aid, prof in list(self.profiles.items()):
            agent = self.engine.entities.get(aid)
            if agent is None or not agent.is_alive:
                continue

            since_decision = current_tick - int(prof.get("last_decision_tick", 0))
            since_reflection = current_tick - int(prof.get("last_reflection_tick", 0))

            if agent.activity == "idle" and since_decision >= self.config.agent_decision_cooldown_ticks:
                self.schedule_wake(aid, P1_TASK_BOUNDARY, "idle_task_complete")
            elif (
                since_decision >= self.config.agent_decision_cooldown_ticks * 2
                and agent.combat_target_id is None
                and self._has_nearby_public_loot(agent)
            ):
                self.schedule_wake(aid, P2_OPPORTUNISTIC, "spotted_ground_item")
            elif since_reflection >= self.config.agent_reflection_interval_ticks and len(self._heap) < 6:
                self.schedule_wake(aid, P3_REFLECTION, "periodic_reflection")

    def _has_nearby_public_loot(self, agent: SimEntity) -> bool:
        for loot in self.engine.ground_loot.values():
            if loot.can_be_picked_up_by(agent.id, self.engine.current_tick):
                if (
                    self.engine.world_map.chebyshev_distance(agent.x, agent.y, loot.x, loot.y)
                    <= INSPECT_MAX_RANGE
                ):
                    return True
        return False

    # ------------------------------------------------------------------
    # Deliberative Decision & Periodic Reflection Execution
    # ------------------------------------------------------------------
    async def step_agent_decision(
        self, agent_id: str, reason: str = "manual_wake"
    ) -> dict[str, Any]:
        """Run one complete isolated epistemic decision cycle for a single AI inhabitant."""
        agent = self.engine.entities.get(agent_id)
        prof = self.profiles.get(agent_id)
        if agent is None or prof is None or not agent.is_alive:
            raise KeyError(f"AI inhabitant '{agent_id}' is not active.")

        recent_speech = [
            s
            for s in self._recent_speech_by_agent.get(agent_id, ())
            if self.engine.current_tick - int(s.get("tick", 0)) <= 35
        ]
        self._recent_speech_by_agent.pop(agent_id, None)

        # Record discovered spatial facts for nearby landmarks/resources (stale-trackable §6.3)
        await self._record_local_discoveries(agent)

        context, sys_prompt, user_prompt = await self.context_builder.build_decision_context(
            agent=agent,
            profile=prof,
            recent_heard_speech=recent_speech,
            wake_reason=reason,
            last_action_feedback=self._last_action_feedback.get(agent_id),
        )

        # Mark an urgent village notice as read once delivered so the agent remembers it and isn't pinged again
        urgent_notice = context.get("unread_urgent_notice")
        if isinstance(urgent_notice, dict) and int(urgent_notice.get("notice_id", 0) or 0) > 0:
            nid = int(urgent_notice["notice_id"])
            n_author = str(urgent_notice.get("author", "Town Crier"))
            n_msg = str(urgent_notice.get("message", "")).strip()
            await self.memory.record_discovered_knowledge(
                agent_id=agent_id,
                subject_key=f"read_notice_{nid}",
                statement=f"Read urgent notice #{nid} ({n_author}): {n_msg[:140]}",
                tick=self.engine.current_tick,
            )
            await self.memory.record_discovered_knowledge(
                agent_id=agent_id,
                subject_key="village_bulletin",
                statement=f"Village Notice Board ({n_author}): {n_msg}",
                tick=self.engine.current_tick,
            )
            await self.memory.add_memory(
                agent_id=agent_id,
                sim_tick=self.engine.current_tick,
                summary=f"Heard urgent village notice from {n_author}: {n_msg[:160]}",
                importance=0.65,
                valence=0.1,
            )

        t0 = time.perf_counter()
        decision = await self.llm.decide(context, sys_prompt, user_prompt)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        self._total_decisions += 1
        self._total_latency_ms += elapsed_ms

        prof["last_decision_tick"] = self.engine.current_tick
        prof["last_thought"] = decision.thought
        prof["decision_count"] = int(prof.get("decision_count", 0)) + 1
        prof["llm_provider_used"] = self.llm.provider_name
        if decision.speech:
            prof["last_dialogue"] = decision.speech
        elif decision.whisper_message:
            prof["last_dialogue"] = f"(whisper) {decision.whisper_message}"

        if decision.goal_update:
            existing_goals = await self.engine.db.load_agent_goals(agent_id, active_only=True)
            if not any(g["title"].lower() == decision.goal_update.lower() for g in existing_goals):
                await self.engine.db.add_agent_goal(
                    agent_id=agent_id,
                    title=decision.goal_update,
                    priority=6,
                    tick=self.engine.current_tick,
                )

        if decision.memory_note:
            await self.memory.add_memory(
                agent_id=agent_id,
                sim_tick=self.engine.current_tick,
                summary=decision.memory_note,
                importance=0.55,
                valence=0.0,
            )

        if decision.social_impression is not None:
            si = decision.social_impression
            target_ent = self.engine.entities.get(si.target_id)
            if target_ent is not None and target_ent.is_inhabitant:
                await self.memory.update_relationship(
                    agent_id=agent_id,
                    target_entity_id=target_ent.id,
                    target_name=target_ent.name,
                    current_tick=self.engine.current_tick,
                    trust_delta=si.trust_delta,
                    affinity_delta=si.affinity_delta,
                    note=si.note or None,
                )

        await self._save_profile(agent_id)

        # Execute validated speech & action strictly through the Shared Action Interface (§4.2)
        results: list[dict[str, Any]] = []
        if decision.speech and decision.action != "say":
            say_params: dict[str, Any] = {"message": decision.speech}
            if decision.speech_target_id:
                say_params["target_id"] = decision.speech_target_id
            say_res = self.engine.submit_action(
                agent_id,
                ActionRequest(
                    request_id=f"ag_say_{uuid.uuid4().hex[:8]}",
                    action="say",
                    params=say_params,
                ),
            )
            results.append(say_res.model_dump())

        if decision.whisper_target_id and decision.whisper_message and decision.action != "whisper":
            wh_res = self.engine.submit_action(
                agent_id,
                ActionRequest(
                    request_id=f"ag_wh_{uuid.uuid4().hex[:8]}",
                    action="whisper",
                    params={
                        "target_id": decision.whisper_target_id,
                        "message": decision.whisper_message,
                    },
                ),
            )
            results.append(wh_res.model_dump())

        act_res: ActionResult | None = None
        walk_res: ActionResult | None = None
        if decision.action != "idle":
            act_params = dict(decision.action_params)
            if decision.action == "say" and decision.speech_target_id and "target_id" not in act_params:
                act_params["target_id"] = decision.speech_target_id
            act_res = self.engine.submit_action(
                agent_id,
                ActionRequest(
                    request_id=f"ag_act_{uuid.uuid4().hex[:8]}",
                    action=decision.action,  # type: ignore[arg-type]
                    params=act_params,
                ),
            )
            results.append(act_res.model_dump())
            self._last_action_feedback[agent_id] = {
                "action": decision.action,
                "status": act_res.status,
                "reason_code": act_res.reason_code,
                "message": act_res.message,
                "tick": self.engine.current_tick,
            }
            if act_res.status == "rejected":
                walk_res = self._try_auto_walk_for_rejection(agent, decision.action, act_params, act_res)
                if walk_res is not None:
                    results.append(walk_res.model_dump())
                else:
                    await self._on_action_result(act_res)
            else:
                await self._on_action_result(act_res)

        # Record Observer-only diagnostic trace (0 extra LLM tokens)
        incoming_trades = [
            t for t in context.get("pending_trades", []) if t.get("direction") == "incoming"
        ]
        trade_ignored = (
            bool(incoming_trades)
            and decision.action not in ("trade_accept", "trade_decline", "flee", "eat")
            and agent.combat_target_id is None
        )
        outcome = "ok"
        reason_code: str | None = act_res.reason_code if act_res is not None else None
        error_message: str | None = (
            act_res.message if (act_res is not None and act_res.status == "rejected") else None
        )
        if act_res is not None and act_res.status == "rejected":
            if walk_res is not None:
                outcome = "auto_walk"
                fb = self._last_action_feedback.get(agent_id) or {}
                error_message = str(fb.get("message") or walk_res.message or act_res.message)
            else:
                outcome = "rejected"
                self._rejected_action_count += 1
        elif trade_ignored:
            outcome = "trade_ignored"
            self._trade_ignored_count += 1
            first_offer = incoming_trades[0]
            reason_code = "INCOMING_TRADE_IGNORED"
            error_message = (
                f"Had incoming trade from {first_offer.get('from_name', 'someone')} "
                f"({first_offer.get('offer_summary', '')} for {first_offer.get('request_summary', '')}) "
                f"but chose '{decision.action}' instead of trade_accept/trade_decline."
            )
        elif decision.blocked_reason:
            outcome = "blocked"
            reason_code = "AGENT_REPORTED_BLOCKED"
            error_message = decision.blocked_reason

        self._diag_seq += 1
        diag_entry = {
            "seq": self._diag_seq,
            "tick": self.engine.current_tick,
            "world_time": self.engine.world_time.formatted,
            "agent_id": agent_id,
            "agent_name": agent.name,
            "wake_reason": reason,
            "outcome": outcome,
            "is_issue": outcome not in ("ok", "auto_walk"),
            "thought": decision.thought,
            "speech": decision.speech,
            "action": decision.action,
            "action_params": dict(decision.action_params),
            "status": act_res.status if act_res is not None else "idle",
            "reason_code": reason_code,
            "message": error_message or (act_res.message if act_res is not None else "Idled"),
            "blocked_reason": decision.blocked_reason,
            "auto_walked": walk_res is not None,
            "incoming_trade_count": len(incoming_trades),
            "latency_ms": round(elapsed_ms, 1),
            "provider": self.llm.provider_name,
        }
        self._diagnostics.append(diag_entry)

        return {
            "agent_id": agent_id,
            "name": agent.name,
            "tick": self.engine.current_tick,
            "reason": reason,
            "latency_ms": round(elapsed_ms, 2),
            "provider": self.llm.provider_name,
            "decision": decision.model_dump(),
            "action_results": results,
            "diagnostic": diag_entry,
        }

    def _try_auto_walk_for_rejection(
        self,
        agent: SimEntity,
        action: str,
        params: dict[str, Any],
        act_res: ActionResult,
    ) -> ActionResult | None:
        """If an agent tried move_to onto a blocked object tile or cook/smith/craft/buy/sell/bank/trade out of range, walk to an adjacent walkable tile."""
        code = act_res.reason_code or ""
        wm = self.engine.world_map

        # If move_to targeted an unwalkable fixture/object tile (e.g. bank_chest, tree, furnace), walk next to it
        if code == "TARGET_NOT_WALKABLE" and action == "move_to":
            try:
                tx = int(params["x"])
                ty = int(params["y"])
            except (KeyError, TypeError, ValueError):
                return None
            for radius in (1, 2):
                adj = wm.walkable_tiles_in_range(tx, ty, radius)
                if adj:
                    dest = min(
                        adj,
                        key=lambda pt: (
                            wm.chebyshev_distance(agent.x, agent.y, pt[0], pt[1]),
                            wm.chebyshev_distance(tx, ty, pt[0], pt[1]),
                        ),
                    )
                    walk_res = self.engine.submit_action(
                        agent.id,
                        ActionRequest(
                            request_id=f"ag_walk_{uuid.uuid4().hex[:8]}",
                            action="move_to",
                            params={"x": dest[0], "y": dest[1]},
                        ),
                    )
                    if walk_res.status in ("accepted", "completed"):
                        self._last_action_feedback[agent.id] = {
                            "action": action,
                            "status": "approaching",
                            "reason_code": code,
                            "message": f"Tile ({tx}, {ty}) is occupied, so I walked to the adjacent tile ({dest[0]}, {dest[1]}) instead.",
                            "tick": self.engine.current_tick,
                        }
                        return walk_res
            return None

        # Helpful feedback nudge when gather fails due to full inventory
        if code == "INVENTORY_FULL" and action == "gather":
            self._last_action_feedback[agent.id] = {
                "action": action,
                "status": "rejected",
                "reason_code": code,
                "message": "My pack is full—I should deposit items at the bank chest (bank_deposit), sell at the shop, or cook/craft materials to free space before gathering more (never drop my tools).",
                "tick": self.engine.current_tick,
            }
            return None

        # Helpful feedback nudge when gather fails because the agent lacks the required tool or bait
        if code in ("MISSING_REQUIRED_TOOL", "MISSING_CONSUMABLE") and action == "gather":
            banked_hint = ""
            for biid, bqty in agent.inv.bank.items():
                if bqty <= 0:
                    continue
                bdef = self.engine.items.get(biid)
                if bdef is not None and (bdef.tool_tags or code == "MISSING_CONSUMABLE"):
                    banked_hint = f" Check your bank_items (you have {biid} x{bqty}) and bank_withdraw at the Bank Chest."
                    break
            if not banked_hint:
                if agent.coins >= 10:
                    banked_hint = f" You have {agent.coins}g—walk to a shop and buy the needed tool/supplies instead of retrying gather."
                else:
                    banked_hint = (
                        " Stop trying to gather without the required tool/supplies—fight weak creatures for coin drops, "
                        "sell items at a shop, or trade with fellow residents to get one first."
                    )
            self._last_action_feedback[agent.id] = {
                "action": action,
                "status": "rejected",
                "reason_code": code,
                "message": f"{act_res.message}{banked_hint}",
                "tick": self.engine.current_tick,
            }
            return None

        # Helpful feedback nudge when buying fails due to not enough coins
        if code == "INSUFFICIENT_COINS" and action in ("buy", "market_buy"):
            banked_top = sorted(
                ((k, v) for k, v in agent.inv.bank.items() if v > 0 and k != "coins"),
                key=lambda kv: kv[1],
                reverse=True,
            )[:3]
            bank_hint = (
                f" You also have banked supplies ({', '.join(f'{k} x{v}' for k, v in banked_top)}) you can bank_withdraw and sell."
                if banked_top
                else ""
            )
            self._last_action_feedback[agent.id] = {
                "action": action,
                "status": "rejected",
                "reason_code": code,
                "message": (
                    f"Not enough coins (you have {agent.coins}g)—sell surplus resources from your pack at the shop "
                    f"using sell (shop_id, item_id, quantity) to earn coins first.{bank_hint}"
                ),
                "tick": self.engine.current_tick,
            }
            return None

        # Trade partner auto-walk when OUT_OF_RANGE
        if code == "OUT_OF_RANGE" and action in ("trade_accept", "trade_offer"):
            partner: SimEntity | None = None
            if action == "trade_accept":
                raw_tid = str(params.get("trade_id") or "").strip() or None
                offer = self.engine._find_trade_for_actor(agent.id, raw_tid, incoming_only=True)
                if offer is not None:
                    partner = self.engine.entities.get(offer.from_entity_id)
            else:
                target_id = str(params.get("target_id") or "").strip()
                if target_id:
                    partner = self.engine.entities.get(target_id)
            if partner is not None and partner.is_present_in_world:
                adj = wm.walkable_tiles_in_range(partner.x, partner.y, 1)
                dest = (
                    min(adj, key=lambda pt: wm.chebyshev_distance(agent.x, agent.y, pt[0], pt[1]))
                    if adj
                    else (partner.x, partner.y)
                )
                walk_res = self.engine.submit_action(
                    agent.id,
                    ActionRequest(
                        request_id=f"ag_walk_{uuid.uuid4().hex[:8]}",
                        action="move_to",
                        params={"x": dest[0], "y": dest[1]},
                    ),
                )
                if walk_res.status in ("accepted", "completed"):
                    self._last_action_feedback[agent.id] = {
                        "action": action,
                        "status": "approaching",
                        "reason_code": code,
                        "message": f"Walking closer to {partner.name} so I can complete {action} once I arrive.",
                        "tick": self.engine.current_tick,
                    }
                    return walk_res
            return None

        target_kinds: set[str] = set()
        if code == "NOT_NEAR_STATION":
            if action == "saw_plank":
                target_kinds = {"sawmill_bench"}
            else:
                rid = str(params.get("recipe", params.get("item_id", ""))).strip().lower()
                rdef = self.engine.recipes.get(rid)
                if rdef is not None and rdef.station_kinds:
                    target_kinds = set(rdef.station_kinds)
                elif action == "cook":
                    target_kinds = {"campfire", "furnace"}
                elif action == "smith":
                    target_kinds = {"furnace", "anvil"}
                else:
                    target_kinds = {"workbench", "sawmill_bench"}
        elif code == "NOT_NEAR_SHOP":
            target_kinds = {"shop_counter"}
        elif code == "ITEM_IN_BANK":
            needed_item = str((act_res.details or {}).get("item_id") or params.get("item_id") or "items")
            if self.engine._is_near_bank(agent):
                self._last_action_feedback[agent.id] = {
                    "action": action,
                    "status": "rejected",
                    "reason_code": code,
                    "message": f"'{needed_item}' is in your bank chest, not your pack—call bank_withdraw (item_id='{needed_item}') right now before trying {action} again.",
                    "tick": self.engine.current_tick,
                }
                return None
            target_kinds = {"bank_chest"}
        elif code == "NOT_NEAR_BANK" or (
            code == "OUT_OF_RANGE" and action in ("bank_deposit", "bank_withdraw")
        ):
            target_kinds = {"bank_chest"}
        else:
            return None

        candidates = [
            (wm.chebyshev_distance(agent.x, agent.y, o.x, o.y), o)
            for o in wm.objects.values()
            if o.kind in target_kinds
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda pair: pair[0])
        _, nearest = candidates[0]
        adj = wm.walkable_tiles_in_range(nearest.x, nearest.y, 1)
        dest = min(adj, key=lambda pt: wm.chebyshev_distance(agent.x, agent.y, pt[0], pt[1])) if adj else (nearest.x, nearest.y)
        walk_res = self.engine.submit_action(
            agent.id,
            ActionRequest(
                request_id=f"ag_walk_{uuid.uuid4().hex[:8]}",
                action="move_to",
                params={"x": dest[0], "y": dest[1]},
            ),
        )
        if walk_res.status in ("accepted", "completed"):
            self._last_action_feedback[agent.id] = {
                "action": action,
                "status": "approaching",
                "reason_code": code,
                "message": f"Walking over to {nearest.name} so I can {action} once I arrive.",
                "tick": self.engine.current_tick,
            }
            return walk_res
        return None

    async def step_agent_reflection(self, agent_id: str) -> dict[str, Any]:
        """Run one periodic P3 reflection: consolidate memories & gently drift personality."""
        agent = self.engine.entities.get(agent_id)
        prof = self.profiles.get(agent_id)
        if agent is None or prof is None or not agent.is_alive:
            raise KeyError(f"AI inhabitant '{agent_id}' is not active.")

        context, sys_prompt, user_prompt = await self.context_builder.build_reflection_context(
            agent=agent, profile=prof
        )
        t0 = time.perf_counter()
        reflection = await self.llm.reflect(context, sys_prompt, user_prompt)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        self._total_reflections += 1
        self._total_latency_ms += elapsed_ms

        prof["traits"] = apply_trait_deltas(prof["traits"], reflection.trait_deltas)
        prof["last_reflection_tick"] = self.engine.current_tick
        prof["last_thought"] = reflection.consolidated_summary
        prof["llm_provider_used"] = self.llm.provider_name

        await self.memory.add_memory(
            agent_id=agent_id,
            sim_tick=self.engine.current_tick,
            summary=reflection.consolidated_summary,
            importance=0.8,
            valence=0.1,
            category="consolidated",
        )
        if reflection.new_goal:
            await self.engine.db.add_agent_goal(
                agent_id=agent_id,
                title=reflection.new_goal,
                priority=7,
                tick=self.engine.current_tick,
            )
        await self._save_profile(agent_id)

        return {
            "agent_id": agent_id,
            "name": agent.name,
            "tick": self.engine.current_tick,
            "latency_ms": round(elapsed_ms, 2),
            "reflection": reflection.model_dump(),
            "updated_traits": prof["traits"],
        }

    async def _record_local_discoveries(self, agent: SimEntity) -> None:
        wm = self.engine.world_map
        notable_kinds = {"shrine", "bank_chest", "notice_board", "oak_tree", "copper_rock", "tin_rock", "fishing_spot"}
        for obj in wm.objects_in_range(agent.x, agent.y, INSPECT_MAX_RANGE):
            if obj.kind not in notable_kinds:
                continue
            sx, sy = obj.x, obj.y
            if not wm.is_walkable(sx, sy, entity_id=agent.id):
                adj = wm.walkable_tiles_in_range(sx, sy, 1)
                if adj:
                    best = min(adj, key=lambda pt: wm.chebyshev_distance(agent.x, agent.y, pt[0], pt[1]))
                    sx, sy = int(best[0]), int(best[1])
            await self.memory.record_discovered_knowledge(
                agent_id=agent.id,
                subject_key=f"loc_{obj.kind}",
                statement=f"Spotted {obj.name} near ({sx}, {sy}).",
                tick=self.engine.current_tick,
            )

    async def _save_profile(self, agent_id: str) -> None:
        prof = self.profiles[agent_id]
        await self.engine.db.upsert_agent_profile(
            entity_id=agent_id,
            traits=prof["traits"],
            arrival_history=prof["arrival_history"],
            last_decision_tick=int(prof.get("last_decision_tick", 0)),
            last_reflection_tick=int(prof.get("last_reflection_tick", 0)),
            last_thought=str(prof.get("last_thought", "")),
            last_dialogue=str(prof.get("last_dialogue", "")),
            decision_count=int(prof.get("decision_count", 0)),
            llm_provider_used=str(prof.get("llm_provider_used", self.llm.provider_name)),
        )

    # ------------------------------------------------------------------
    # Strictly Isolated Observer Inspector Views (§9, §11.2)
    # ------------------------------------------------------------------
    def get_metrics(self) -> dict[str, Any]:
        total_calls = self._total_decisions + self._total_reflections
        avg_ms = round(self._total_latency_ms / total_calls, 1) if total_calls > 0 else 0.0
        issue_count = sum(1 for d in self._diagnostics if d.get("is_issue"))
        return {
            "active_agents": len(self.profiles),
            "provider": self.llm.provider_name,
            "llm_last_error": self.llm.last_error,
            "embedder": self.embedder.backend_name,
            "queue_depth": len(self._pending_priority),
            "in_flight": len(self._in_flight),
            "total_decisions": self._total_decisions,
            "total_reflections": self._total_reflections,
            "avg_latency_ms": avg_ms,
            "priority_counts": dict(self._priority_counts),
            "rejected_actions": self._rejected_action_count,
            "trade_ignored_count": self._trade_ignored_count,
            "diagnostics_total": len(self._diagnostics),
            "diagnostics_issues": issue_count,
        }

    def get_diagnostics(
        self,
        limit: int = 100,
        agent_id: str | None = None,
        only_issues: bool = False,
    ) -> dict[str, Any]:
        """Return newest-first Observer-only agent decision & failure diagnostics."""
        clamped = max(1, min(250, int(limit)))
        entries = list(self._diagnostics)
        entries.reverse()
        if agent_id:
            entries = [e for e in entries if e.get("agent_id") == agent_id]
        if only_issues:
            entries = [e for e in entries if e.get("is_issue")]
        total_matching = len(entries)
        counts: dict[str, int] = {
            "ok": 0,
            "rejected": 0,
            "auto_walk": 0,
            "trade_ignored": 0,
            "blocked": 0,
        }
        for e in self._diagnostics:
            oc = str(e.get("outcome", "ok"))
            counts[oc] = counts.get(oc, 0) + 1
        return {
            "entries": entries[:clamped],
            "total_matching": total_matching,
            "total_buffered": len(self._diagnostics),
            "counts": counts,
        }

    def clear_diagnostics(self) -> int:
        cleared = len(self._diagnostics)
        self._diagnostics.clear()
        return cleared

    def list_agent_summaries(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for aid, prof in self.profiles.items():
            ent = self.engine.entities.get(aid)
            if ent is None:
                continue
            out.append(
                {
                    "id": ent.id,
                    "name": ent.name,
                    "x": ent.x,
                    "y": ent.y,
                    "hp": ent.hp,
                    "max_hp": ent.max_hp,
                    "activity": ent.activity,
                    "total_level": ent.skills.total_level(),
                    "is_outlaw": ent.is_outlaw_at(self.engine.current_tick),
                    "traits": prof["traits"],
                    "last_thought": prof.get("last_thought", ""),
                    "last_dialogue": prof.get("last_dialogue", ""),
                    "decision_count": int(prof.get("decision_count", 0)),
                    "last_decision_tick": int(prof.get("last_decision_tick", 0)),
                    "arrival_group_id": prof.get("arrival_history", {}).get("arrival_group_id"),
                }
            )
        out.sort(key=lambda a: a["name"])
        return out

    async def get_agent_inspector(self, agent_id: str) -> dict[str, Any]:
        ent = self.engine.entities.get(agent_id)
        prof = self.profiles.get(agent_id)
        if ent is None or prof is None:
            raise KeyError(f"AI inhabitant '{agent_id}' not found.")
        epistemic = await self.memory.get_full_epistemic_snapshot(agent_id)
        return {
            "entity": ent.to_observer_view(
                self.engine.current_tick, self.config.bank_combat_cooldown_ticks
            ).model_dump(),
            "self_state": ent.to_self_state(
                self.engine.items,
                self.engine.world_map,
                self.engine.current_tick,
                self.config.bank_combat_cooldown_ticks,
            ).model_dump(),
            "profile": prof,
            **epistemic,
        }

    async def ping_agents_for_urgent_notice(self) -> int:
        """Wake alive autonomous residents who haven't yet read the active urgent notice."""
        motd = self.engine.notice_motd or {}
        notice_id = int(motd.get("notice_id", 0) or 0)
        if not motd.get("urgent") or notice_id <= 0 or not str(motd.get("message", "")).strip():
            return 0
        read_key = f"read_notice_{notice_id}"
        pinged = 0
        for aid in list(self.profiles.keys()):
            ent = self.engine.entities.get(aid)
            if ent is None or not ent.is_alive:
                continue
            knowledge = await self.engine.db.load_agent_knowledge(aid)
            if any(str(k.get("subject_key", "")) == read_key for k in knowledge):
                continue
            self.schedule_wake(aid, P1_TASK_BOUNDARY, f"urgent_village_notice:{notice_id}")
            pinged += 1
        return pinged
