from __future__ import annotations

import math
from typing import Any

from app.llm.embeddings import LocalEmbeddingEngine, cosine_similarity, unpack_f32
from app.persistence.db import WorldDatabase


# Shared baseline common-sense world knowledge seeded into every newcomer (§6.3).
GENERAL_WORLD_SEED: tuple[tuple[str, str], ...] = (
    ("trees", "Pine and oak trees can be chopped with an axe to gather timber."),
    ("mining", "Copper and tin ore veins in rocky hills can be mined with a pickaxe."),
    ("fishing", "Shallow river spots along Millstream River can be netted for fish."),
    ("food_healing", "Eating bread or prepared food restores lost health; resting also mends wounds."),
    ("bank_safety", "Belongings stored inside the Ashbrook Bank Chest remain safe even after defeat."),
    ("town_guards", "Ashbrook's guards keep peace inside the village; the outer wilds have no guard protection."),
)


class AgentMemoryStore:
    """
    Strictly isolated per-agent epistemic memory, knowledge, goals, and relationships (§6.3, §8).
    Every query is explicitly scoped to a single `agent_id` (`WHERE agent_id = ?`).
    """

    def __init__(self, db: WorldDatabase, embedder: LocalEmbeddingEngine) -> None:
        self.db = db
        self.embedder = embedder

    async def seed_new_agent(self, agent_id: str, tick: int) -> None:
        for subject_key, statement in GENERAL_WORLD_SEED:
            await self.db.upsert_agent_knowledge(
                agent_id=agent_id,
                category="general",
                subject_key=subject_key,
                statement=statement,
                last_verified_tick=tick,
                source_agent_id=None,
                confidence=1.0,
                hops=0,
            )

    async def add_memory(
        self,
        agent_id: str,
        sim_tick: int,
        summary: str,
        importance: float = 0.5,
        valence: float = 0.0,
        category: str = "personal",
    ) -> int:
        clamped_imp = max(0.0, min(1.0, float(importance)))
        clamped_val = max(-1.0, min(1.0, float(valence)))
        emb_bytes = self.embedder.embed_bytes(summary)
        return await self.db.add_agent_memory(
            agent_id=agent_id,
            sim_tick=sim_tick,
            category=category,
            summary=summary,
            importance=clamped_imp,
            valence=clamped_val,
            embedding_bytes=emb_bytes,
        )

    async def record_mechanical_knowledge(
        self, agent_id: str, subject_key: str, statement: str, tick: int
    ) -> None:
        await self.db.upsert_agent_knowledge(
            agent_id=agent_id,
            category="mechanical",
            subject_key=subject_key,
            statement=statement,
            last_verified_tick=tick,
            confidence=1.0,
            hops=0,
        )

    async def record_discovered_knowledge(
        self, agent_id: str, subject_key: str, statement: str, tick: int
    ) -> None:
        await self.db.upsert_agent_knowledge(
            agent_id=agent_id,
            category="discovered",
            subject_key=subject_key,
            statement=statement,
            last_verified_tick=tick,
            confidence=1.0,
            hops=0,
        )

    async def record_social_knowledge(
        self,
        agent_id: str,
        subject_key: str,
        statement: str,
        source_agent_id: str,
        tick: int,
        confidence: float = 0.65,
        hops: int = 1,
    ) -> None:
        await self.db.upsert_agent_knowledge(
            agent_id=agent_id,
            category="social",
            subject_key=subject_key,
            statement=statement,
            last_verified_tick=tick,
            source_agent_id=source_agent_id,
            confidence=max(0.1, min(1.0, confidence)),
            hops=max(1, hops),
        )

    async def retrieve_relevant_memories(
        self,
        agent_id: str,
        query_text: str,
        current_tick: int,
        top_k: int = 8,
    ) -> list[dict[str, Any]]:
        """
        Hybrid memory retrieval (§6.3):
          Score(m) = 0.25 * Recency(m) + 0.30 * Importance(m) + 0.45 * CosineSim(q, m)
        """
        rows = await self.db.load_agent_memories(agent_id, limit=80)
        if not rows:
            return []
        q_vec = self.embedder.embed(query_text)
        scored: list[tuple[float, dict[str, Any]]] = []
        for row in rows:
            age_ticks = max(0, current_tick - int(row["sim_tick"]))
            # Smooth exponential decay (~1 in-game hour = 250 ticks half-life)
            recency = math.exp(-age_ticks / 250.0)
            importance = float(row["importance"])
            m_vec = unpack_f32(row["embedding_f32"])
            sim = cosine_similarity(q_vec, m_vec)
            score = 0.25 * recency + 0.30 * importance + 0.45 * sim
            scored.append(
                (
                    score,
                    {
                        "id": row["id"],
                        "sim_tick": row["sim_tick"],
                        "category": row["category"],
                        "summary": row["summary"],
                        "importance": importance,
                        "valence": row["valence"],
                        "retrieval_score": round(score, 4),
                    },
                )
            )
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[:top_k]]

    async def update_relationship(
        self,
        agent_id: str,
        target_entity_id: str,
        target_name: str,
        current_tick: int,
        trust_delta: float = 0.0,
        affinity_delta: float = 0.0,
        familiarity_delta: float = 0.08,
        note: str | None = None,
        known_fact: str | None = None,
    ) -> dict[str, Any]:
        existing_list = await self.db.load_agent_relationships(agent_id)
        existing = next(
            (r for r in existing_list if r["target_entity_id"] == target_entity_id), None
        )
        if existing is None:
            first_met = current_tick
            count = 1
            fam = min(1.0, max(0.0, familiarity_delta))
            trust = max(-1.0, min(1.0, trust_delta))
            aff = max(-1.0, min(1.0, affinity_delta))
            facts: list[str] = []
            notes: list[str] = []
        else:
            first_met = int(existing["first_met_tick"])
            count = int(existing["interaction_count"]) + 1
            fam = min(1.0, float(existing["familiarity"]) + familiarity_delta)
            trust = max(-1.0, min(1.0, float(existing["trust"]) + trust_delta))
            aff = max(-1.0, min(1.0, float(existing["affinity"]) + affinity_delta))
            facts = list(existing["known_facts"])
            notes = list(existing["recent_notes"])

        if known_fact and known_fact not in facts:
            facts.append(known_fact)
        if note:
            notes.append(f"[T{current_tick}] {note}")

        await self.db.upsert_agent_relationship(
            agent_id=agent_id,
            target_entity_id=target_entity_id,
            target_name=target_name,
            first_met_tick=first_met,
            last_interaction_tick=current_tick,
            interaction_count=count,
            familiarity=round(fam, 3),
            trust=round(trust, 3),
            affinity=round(aff, 3),
            known_facts=facts,
            recent_notes=notes,
        )
        return {
            "target_entity_id": target_entity_id,
            "target_name": target_name,
            "interaction_count": count,
            "familiarity": round(fam, 3),
            "trust": round(trust, 3),
            "affinity": round(aff, 3),
        }

    async def get_full_epistemic_snapshot(self, agent_id: str) -> dict[str, Any]:
        """Observer-only full readout of one agent's isolated mind (§9, §11.2)."""
        goals = await self.db.load_agent_goals(agent_id, active_only=False)
        raw_memories = await self.db.load_agent_memories(agent_id, limit=40)
        memories = [
            {
                "id": m["id"],
                "sim_tick": m["sim_tick"],
                "category": m["category"],
                "summary": m["summary"],
                "importance": m["importance"],
                "valence": m["valence"],
            }
            for m in raw_memories
        ]
        knowledge = await self.db.load_agent_knowledge(agent_id)
        by_category: dict[str, list[dict[str, Any]]] = {
            "general": [],
            "mechanical": [],
            "discovered": [],
            "social": [],
        }
        for k in knowledge:
            by_category.setdefault(k["category"], []).append(k)
        relationships = await self.db.load_agent_relationships(agent_id)
        return {
            "goals": goals,
            "memories": memories,
            "knowledge": by_category,
            "relationships": relationships,
        }
