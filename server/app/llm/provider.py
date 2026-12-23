from __future__ import annotations

import json
import logging
import random
import re
import time
from abc import ABC, abstractmethod
from typing import Any

import httpx

from app.config import ServerConfig
from app.llm.schemas import (
    DECISION_RESPONSE_FORMAT,
    REFLECTION_RESPONSE_FORMAT,
    AgentDecisionOutput,
    ReflectionOutput,
    SocialImpressionUpdate,
)

logger = logging.getLogger("agents_escape.llm")

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json_dict(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    match = _JSON_BLOCK_RE.search(text)
    if match:
        parsed = json.loads(match.group(0))
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("LLM response did not contain a valid JSON object.")


class BaseLLMProvider(ABC):
    """Swappable LLM provider interface supporting llama.cpp, Ollama, LM Studio, or Mock (§7.1)."""

    @property
    @abstractmethod
    def provider_name(self) -> str: ...

    @abstractmethod
    async def decide(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> AgentDecisionOutput: ...

    @abstractmethod
    async def reflect(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> ReflectionOutput: ...

    async def close(self) -> None:
        return None


class OpenAICompatibleLLMProvider(BaseLLMProvider):
    """
    Speaks standard OpenAI-compatible HTTP (`/v1/chat/completions`) to `llama-server`
    (Vulkan on RX 6700 XT), Ollama, LM Studio, or vLLM with JSON-Schema constrained outputs.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "not-needed",
        timeout_seconds: float = 25.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            headers={"Authorization": f"Bearer {api_key}"},
        )

    @property
    def provider_name(self) -> str:
        return f"openai_compat:{self.model}"

    async def health_check(self) -> bool:
        try:
            res = await self._client.get(f"{self.base_url}/models", timeout=2.0)
            return res.status_code == 200
        except Exception:
            return False

    async def _chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        response_format: dict[str, Any],
        max_tokens: int = 260,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": 0.7,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": response_format,
        }
        res = await self._client.post(f"{self.base_url}/chat/completions", json=payload)
        if res.status_code >= 400:
            # Some OpenAI-compatible servers only accept json_object rather than json_schema
            payload["response_format"] = {"type": "json_object"}
            res = await self._client.post(f"{self.base_url}/chat/completions", json=payload)
        res.raise_for_status()
        data = res.json()
        content = str(data["choices"][0]["message"]["content"])
        return _extract_json_dict(content)

    async def decide(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> AgentDecisionOutput:
        raw = await self._chat_json(system_prompt, user_prompt, DECISION_RESPONSE_FORMAT, max_tokens=260)
        return AgentDecisionOutput.model_validate(raw)

    async def reflect(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> ReflectionOutput:
        raw = await self._chat_json(system_prompt, user_prompt, REFLECTION_RESPONSE_FORMAT, max_tokens=220)
        return ReflectionOutput.model_validate(raw)

    async def close(self) -> None:
        await self._client.aclose()


class HeuristicMockLLMProvider(BaseLLMProvider):
    """
    Personality-driven local deliberative fallback that reads ONLY the strictly isolated
    epistemic context (zero access to global engine state). Keeps Ashbrook Vale lively
    when no local GPU LLM server is running and ensures fast deterministic testing.
    """

    def __init__(self, rng_seed: int | None = None) -> None:
        self._rng = random.Random(rng_seed)
        self._recent_lines_by_agent: dict[str, list[str]] = {}

    @property
    def provider_name(self) -> str:
        return "mock_deliberative"

    def _pick_fresh_line(self, agent_id: str, candidates: list[str]) -> str:
        recent = self._recent_lines_by_agent.setdefault(agent_id, [])
        fresh = [line for line in candidates if line not in recent]
        chosen = self._rng.choice(fresh or candidates)
        recent.append(chosen)
        if len(recent) > 6:
            del recent[:-6]
        return chosen

    @staticmethod
    def _top_skill(skills: dict[str, Any]) -> tuple[str, int]:
        if not skills:
            return "woodcutting", 1
        best_name, best_lvl = max(
            ((str(k), int(v)) for k, v in skills.items()),
            key=lambda kv: (kv[1], kv[0]),
        )
        return best_name, best_lvl

    @staticmethod
    def _day_period(world_time: str) -> str:
        lower = world_time.lower()
        for period in ("dawn", "morning", "afternoon", "dusk", "night"):
            if period in lower:
                return period
        return "day"

    def _compose_opener(
        self,
        context: dict[str, Any],
        peer: dict[str, Any],
    ) -> str:
        self_info = context["self"]
        agent_id = str(self_info["id"])
        traits = context["traits"]
        inv = self_info["inventory"]
        equipped = self_info["equipment"]
        skills = self_info["skills"]
        visible_entities = context["visible_entities"]
        recent_memories = context.get("recent_memories", [])
        arrival_companions = context.get("arrival_history", {}).get("initial_companions", [])

        peer_name = str(peer["name"])
        peer_activity = str(peer.get("activity", "idle"))
        zone_name = str(self_info.get("zone_name", "Ashbrook Vale"))
        period = self._day_period(str(context.get("world_time", "")))
        top_skill, top_lvl = self._top_skill(skills)

        caution_bold = float(traits.get("caution_boldness", 0.0))
        routine_cur = float(traits.get("routine_curiosity", 0.0))
        content_amb = float(traits.get("contentment_ambition", 0.0))
        thrift_gen = float(traits.get("thrift_generosity", 0.0))
        hp_ratio = int(self_info["hp"]) / max(1, int(self_info["max_hp"]))

        candidates: list[str] = []

        # Situational hooks from live perception
        outlaw = next((e for e in visible_entities if e.get("is_outlaw") and e["id"] != peer["id"]), None)
        if outlaw is not None:
            candidates.append(f"Keep an eye on {outlaw['name']}, {peer_name}—they've got the guards' attention.")

        goblin = next((e for e in visible_entities if e.get("visual_role") == "goblin"), None)
        if goblin is not None:
            if caution_bold > 0.1:
                candidates.append(f"Spot that {goblin['name']} skulking nearby, {peer_name}? Tempted to test my blade on it.")
            else:
                candidates.append(f"Watch your flank, {peer_name}—there's a {goblin['name']} lurking close to the path.")

        cow = next((e for e in visible_entities if e.get("visual_role") == "cow"), None)
        if cow is not None and caution_bold > 0.0:
            candidates.append(f"Thinking about sparring with the pasture cows for practice, {peer_name}?")

        if peer_activity.startswith("gathering") or peer_activity.startswith("approaching"):
            candidates.append(f"Having a decent haul over there, {peer_name}? My pack's still got plenty of room.")
            candidates.append(f"Making steady progress, {peer_name}? What are you training right now?")
        elif peer_activity == "resting":
            candidates.append(f"Rough scrap out there, {peer_name}? Good idea catching your breath near town.")

        resource_stacks = [s for s in inv if s.get("category") == "resource"]
        if resource_stacks:
            top_res = max(resource_stacks, key=lambda s: int(s.get("quantity", 1)))
            candidates.append(
                f"Already hauled {top_res['quantity']} {top_res['name']}, {peer_name}—might stash them at the bank chest soon."
            )
            candidates.append(
                f"Know any richer spots for {top_res['name']}, {peer_name}? This side of {zone_name} is starting to thin out."
            )

        if any("notice board" in str(m.get("summary", "")).lower() for m in recent_memories[:4]):
            candidates.append(f"Did you see the latest tallies on the Village Notice Board, {peer_name}? Half of them are ridiculous.")

        if equipped.get("shield") == "wooden_shield":
            candidates.append(f"Strapped on a wooden shield recently, {peer_name}—feels much safer past the plaza.")
        elif equipped.get("weapon") == "iron_axe":
            candidates.append(f"This iron axe bites through timber way faster than bronze, {peer_name}.")

        if hp_ratio < 0.78:
            candidates.append(f"Took a few knocks earlier, {peer_name}. Got any bread to spare or a quiet spot to mend?")

        if peer_name in arrival_companions:
            candidates.append(f"Still getting your bearings since we arrived in Ashbrook, {peer_name}?")

        # Time-of-day & personality-flavored hooks
        if period in ("dusk", "night"):
            candidates.append(f"Shadows are getting long around {zone_name}, {peer_name}—stay sharp if you head past the road.")
        elif period in ("dawn", "morning"):
            candidates.append(f"Early start, {peer_name}? I'm aiming to push my {top_skill} past level {top_lvl} today.")

        if routine_cur > 0.15:
            candidates.append(f"Have you crossed Millstream Bridge yet, {peer_name}? Curious what's tucked away south of the river.")
        if content_amb > 0.15:
            candidates.append(f"Trying to get my {top_skill} sharper before midday, {peer_name}—what's your focus today?")
        if caution_bold > 0.2:
            candidates.append(f"Ever venture out toward Coppervein Hills, {peer_name}? The safe plaza gets quiet fast.")
        if thrift_gen > 0.2:
            candidates.append(f"If you run low on bread or supplies around {zone_name}, {peer_name}, give me a shout.")

        if not candidates:
            candidates = [
                f"Good {period}, {peer_name}—heading for the Whispering Woods or the hills today?",
                f"How's {zone_name} treating you today, {peer_name}?",
                f"Crossed paths near {zone_name} again, {peer_name}. Any luck with your gathering?",
            ]

        return self._pick_fresh_line(agent_id, candidates)

    def _compose_reply(
        self,
        context: dict[str, Any],
        last_speech: dict[str, Any],
    ) -> str:
        self_info = context["self"]
        agent_id = str(self_info["id"])
        traits = context["traits"]
        inv = self_info["inventory"]
        skills = self_info["skills"]
        knowledge = context.get("knowledge", [])

        speaker_name = str(last_speech.get("speaker_name", "friend"))
        msg_text = str(last_speech.get("message", "")).lower()
        turns = int(last_speech.get("conversation_turns", 1))

        zone_name = str(self_info.get("zone_name", "Ashbrook Vale"))
        period = self._day_period(str(context.get("world_time", "")))
        top_skill, top_lvl = self._top_skill(skills)
        resource_stacks = [s for s in inv if s.get("category") == "resource"]
        inv_ids = {s["item_id"]: s for s in inv}

        caution_bold = float(traits.get("caution_boldness", 0.0))
        solitude_soc = float(traits.get("solitude_sociability", 0.0))
        routine_cur = float(traits.get("routine_curiosity", 0.0))

        # Check if agent has discovered a landmark/resource location to share
        discovered_locs = [
            k["statement"] for k in knowledge if k.get("category") == "discovered"
        ]

        candidates: list[str] = []

        if any(w in msg_text for w in ("board", "tallies", "chalk", "rumor", "gossip", "news")):
            candidates = [
                f"I glanced at the notice board earlier, {speaker_name}—folks around here brag about the strangest things.",
                f"Village tallies always make me grin, {speaker_name}, though I'd rather add my own mark to them.",
                f"Haven't checked the board in a bit, {speaker_name}; might wander past the plaza and take a peek.",
            ]
        elif any(w in msg_text for w in ("cow", "sparring", "pasture")):
            if caution_bold < 0.05:
                candidates = [
                    f"Even pasture cows can leave a bruise if you're careless, {speaker_name}—I'm sticking to gathering for now.",
                    f"Good way to test your footing safely near town, {speaker_name}, long as you keep bread handy.",
                ]
            else:
                candidates = [
                    f"Pasture cows are decent warm-up for sword work, {speaker_name}, before heading out toward the hills.",
                    f"Easy enough practice, {speaker_name}—and the guards are right nearby if anything goes sideways.",
                ]
        elif any(w in msg_text for w in ("goblin", "danger", "guard", "wilds", "outlaw", "flank", "lurking", "blade", "dark", "shadows", "borderlands", "scrap", "knocks")):
            if caution_bold < 0.05:
                candidates = [
                    f"I'd rather keep within earshot of the Ashbrook Guards, {speaker_name}—the outskirts turn rough fast.",
                    f"Appreciate the heads-up, {speaker_name}. No rush to wake up at the Shrine of the Oath today.",
                    f"Best stick to the safer roads until my gear's sturdier, {speaker_name}.",
                ]
            else:
                candidates = [
                    f"Goblins don't worry me much, {speaker_name}, long as my blade holds and I keep bread packed.",
                    f"Sounds like good combat practice to me, {speaker_name}—the plaza gets too quiet.",
                    f"I've got my eyes open, {speaker_name}. A little risk keeps you sharp out in the hills.",
                ]
        elif any(w in msg_text for w in ("bread", "food", "hungry", "rest", "breather", "mend", "supplies", "low on")):
            if "bread" in inv_ids:
                candidates = [
                    f"Always keep a couple loaves of bread tucked away, {speaker_name}—saved me more than once.",
                    f"Good thinking, {speaker_name}. A quick bite and a breather near the plaza fixes most scrapes.",
                ]
            else:
                candidates = [
                    f"My own pack's running light on food too, {speaker_name}—need to be careful out past the bridge.",
                    f"A quiet rest near the bank chest does wonders when you're short on bread, {speaker_name}.",
                ]
        elif any(w in msg_text for w in ("axe", "shield", "vest", "gear", "steel", "bronze", "upgrade")):
            candidates = [
                f"Solid upgrade, {speaker_name}—anything beats starter gear once you stray toward the hills.",
                f"Nice find, {speaker_name}! Should make your runs around {zone_name} a lot smoother.",
            ]
        elif any(w in msg_text for w in ("wood", "logs", "timber", "tree", "ore", "copper", "tin", "mine", "fish", "trout", "river", "bridge", "hills", "woods", "bank", "haul", "trade", "spot")):
            if resource_stacks:
                top_res = max(resource_stacks, key=lambda s: int(s.get("quantity", 1)))
                candidates.append(
                    f"I've already got {top_res['quantity']} {top_res['name']} in my pack, {speaker_name}—planning a bank trip soon."
                )
            if discovered_locs:
                candidates.append(
                    f"The woods west and Coppervein Hills east both hold steady yields, {speaker_name}—just watch the depleted spots."
                )
            candidates.extend(
                [
                    f"I've been working {top_skill} around {zone_name} myself, {speaker_name}—slow and steady.",
                    f"Stashing extra haul in the Ashbrook Bank Chest is worth the walk, {speaker_name}; keeps it safe.",
                    f"Millstream River and the western trees are usually my go-to when the hills get crowded, {speaker_name}.",
                ]
            )
        elif any(w in msg_text for w in ("training", "progress", "focus", "bearings", "luck", "treating", "busy", "footing")):
            if resource_stacks:
                top_res = max(resource_stacks, key=lambda s: int(s.get("quantity", 1)))
                candidates.append(
                    f"Can't complain, {speaker_name}—already gathered {top_res['quantity']} {top_res['name']} and pushing {top_skill} past level {top_lvl}."
                )
            candidates.extend(
                [
                    f"Keeping busy with {top_skill} (level {top_lvl} now), {speaker_name}. Mostly sticking near {zone_name}.",
                    f"Getting my rhythm down, {speaker_name}—gathering a bit, banking what I can, and scouting the paths.",
                    f"Not a bad {period} so far, {speaker_name}. Trying to build up my skills before heading further out.",
                ]
            )
        elif any(w in msg_text for w in ("hello", "hi", "hey", "greetings", "morning", "evening", "good day", "quiet day")):
            if solitude_soc < -0.15:
                candidates = [
                    f"Hello, {speaker_name}. Just keeping my head down and working on {top_skill}.",
                    f"Good {period}, {speaker_name}. Got a few errands around {zone_name} to finish up.",
                ]
            else:
                candidates = [
                    f"Good to run into you, {speaker_name}. I'm working on {top_skill} around {zone_name} this {period}.",
                    f"Hey {speaker_name}! Steady {period} in the vale so far—heading out to gather a bit more.",
                    f"Good {period}, {speaker_name}. Just making the rounds between the woods and the plaza.",
                ]
        else:
            candidates = [
                f"Hear you on that, {speaker_name}—I'm heading back to my {top_skill} around {zone_name}.",
                f"Interesting thought, {speaker_name}. I'll keep an eye out while I'm making rounds in the vale.",
                f"Makes sense to me, {speaker_name}. Plenty to do around Ashbrook before {period} turns.",
                f"Good knowing where your head's at, {speaker_name}—see you around {zone_name}.",
            ]

        reply = self._pick_fresh_line(agent_id, candidates)

        # On turn 1 only, sociable/curious inhabitants occasionally ask ONE short follow-up question
        # to create a natural 3-line mini-conversation (manager hard-caps at turn 3, so it never loops!).
        if (
            turns == 1
            and "?" not in reply
            and (solitude_soc > 0.05 or routine_cur > 0.15)
            and self._rng.random() < 0.35
        ):
            follow_ups = [
                " How's your pack looking?",
                " Headed east or west next?",
                " Seen anything unusual out past the plaza?",
            ]
            reply = (reply + self._rng.choice(follow_ups))[:240]

        return reply

    async def decide(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> AgentDecisionOutput:
        self_info = context["self"]
        traits = context["traits"]
        inv = self_info["inventory"]
        equipped = self_info["equipment"]
        skills = self_info["skills"]
        visible_entities = context["visible_entities"]
        visible_objects = context["visible_objects"]
        visible_loot = context["visible_loot"]
        recent_heard = context["recent_heard_speech"]
        pos = (int(self_info["x"]), int(self_info["y"]))

        caution_bold = float(traits.get("caution_boldness", 0.0))
        solitude_soc = float(traits.get("solitude_sociability", 0.0))
        routine_cur = float(traits.get("routine_curiosity", 0.0))
        content_amb = float(traits.get("contentment_ambition", 0.0))
        thrift_gen = float(traits.get("thrift_generosity", 0.0))

        hp = int(self_info["hp"])
        max_hp = max(1, int(self_info["max_hp"]))
        hp_ratio = hp / max_hp
        in_combat = bool(self_info["in_combat"])
        inv_ids = {s["item_id"]: s for s in inv}

        # 1. Survival first: eat food or flee if injured (threshold modulated by caution_boldness)
        flee_threshold = 0.45 - caution_bold * 0.15
        if hp_ratio <= flee_threshold:
            if "bread" in inv_ids:
                return AgentDecisionOutput(
                    thought="I'm bruised up—better eat some bread before things get worse.",
                    action="eat",
                    action_params={"item_id": "bread"},
                )
            if in_combat:
                return AgentDecisionOutput(
                    thought="Out of food and hurt; time to pull back toward the plaza.",
                    speech="I need to fall back!" if solitude_soc > 0.0 else None,
                    action="flee",
                    action_params={},
                    memory_note="Retreated from combat while low on health.",
                )
            return AgentDecisionOutput(
                thought="I should catch my breath and let my wounds mend.",
                action="rest",
                action_params={},
            )

        # 2. Respond ONLY to speech actually addressed to this inhabitant / expecting a reply
        current_tick = int(context.get("tick", 0))
        rel_by_id = {
            r["target_entity_id"]: r for r in context.get("relationships_nearby", [])
        }
        pending_speech: str | None = None
        pending_speech_target_id: str | None = None
        pending_social: dict[str, Any] | None = None
        pending_thought_prefix = ""

        actionable_speech = [
            s
            for s in recent_heard
            if not s.get("overheard", False) and s.get("expects_reply", False)
        ]
        if actionable_speech:
            last_speech = actionable_speech[-1]
            speaker_name = str(last_speech.get("speaker_name", "friend"))
            speaker_id = str(last_speech.get("speaker_id", ""))
            reply = self._compose_reply(context, last_speech)

            # Generous agents occasionally share spare bread with someone nearby
            other_match = next((e for e in visible_entities if e["id"] == speaker_id), None)
            if (
                other_match is not None
                and other_match["distance"] <= 2
                and thrift_gen > 0.25
                and "bread" in inv_ids
                and int(inv_ids["bread"]["quantity"]) >= 2
            ):
                return AgentDecisionOutput(
                    thought=f"{speaker_name} seems friendly—I have extra bread to spare.",
                    speech=f"{reply} Here, take a loaf for the road."[:240],
                    speech_target_id=speaker_id,
                    action="give_item",
                    action_params={"target_id": speaker_id, "item_id": "bread", "quantity": 1},
                    social_impression={
                        "target_id": speaker_id,
                        "trust_delta": 0.08,
                        "affinity_delta": 0.1,
                        "note": f"Chatted with {speaker_name} and shared bread.",
                    },
                )

            social_note = {
                "target_id": speaker_id,
                "trust_delta": 0.04,
                "affinity_delta": 0.05,
                "note": f"Exchanged words with {speaker_name}.",
            }
            # If already busy with a task (moving/gathering/resting), reply in passing without interrupting it
            if self_info.get("activity", "idle") != "idle":
                return AgentDecisionOutput(
                    thought=f"Replying briefly to {speaker_name} while keeping at my work.",
                    speech=reply,
                    speech_target_id=speaker_id,
                    action="idle",
                    action_params={},
                    social_impression=social_note,
                )

            # If currently idle, attach the reply to our next real task action so we don't stall!
            pending_speech = reply
            pending_speech_target_id = speaker_id
            pending_social = social_note
            pending_thought_prefix = f"Replying to {speaker_name} as I get back to work. "

        def _attach_speech(decision: AgentDecisionOutput) -> AgentDecisionOutput:
            if pending_speech is not None and decision.speech is None:
                decision.speech = pending_speech
                decision.speech_target_id = pending_speech_target_id
            if pending_social is not None and decision.social_impression is None:
                decision.social_impression = SocialImpressionUpdate.model_validate(pending_social)
            if pending_thought_prefix and not decision.thought.startswith(pending_thought_prefix):
                decision.thought = (pending_thought_prefix + decision.thought)[:400]
            return decision

        # 3. Equip upgraded gear if carrying a better equippable item (e.g. QC-dropped iron_axe or shield!)
        for stack in inv:
            iid = stack["item_id"]
            if iid == "wooden_shield" and not equipped.get("shield"):
                return _attach_speech(
                    AgentDecisionOutput(
                        thought="Strapping on this wooden shield will keep me much safer.",
                        action="equip",
                        action_params={"item_id": iid},
                        memory_note="Equipped a wooden shield.",
                    )
                )
            if iid == "leather_vest" and not equipped.get("armor"):
                return _attach_speech(
                    AgentDecisionOutput(
                        thought="This leather vest should turn aside stray blows.",
                        action="equip",
                        action_params={"item_id": iid},
                    )
                )
            if iid == "iron_axe" and skills.get("woodcutting", 1) >= 10 and equipped.get("weapon") != "iron_axe":
                return _attach_speech(
                    AgentDecisionOutput(
                        thought="An iron axe—far sharper than bronze! Let's put it to work.",
                        action="equip",
                        action_params={"item_id": iid},
                        memory_note="Equipped an iron axe.",
                    )
                )

        # 4. Pick up available public ground loot nearby (naturally discovers QC-dropped items!)
        pickable = [l for l in visible_loot if l.get("can_pickup", False)]
        if pickable and len(inv) < 27:
            nearest_loot = min(pickable, key=lambda l: l["distance"])
            return _attach_speech(
                AgentDecisionOutput(
                    thought=f"Someone left {nearest_loot['name']} lying on the ground nearby—worth picking up.",
                    action="pickup",
                    action_params={"loot_id": nearest_loot["id"], "auto_approach": True},
                    memory_note=f"Spotted {nearest_loot['name']} on the ground at ({nearest_loot['x']}, {nearest_loot['y']}).",
                )
            )

        # 5. Bank excess raw resources when inventory gets crowded
        resource_stacks = [s for s in inv if s["category"] == "resource"]
        if len(inv) >= 20 and resource_stacks:
            bank_obj = next((o for o in visible_objects if o["kind"] == "bank_chest"), None)
            if bank_obj is not None and bank_obj["distance"] <= 1:
                chosen = resource_stacks[0]
                return _attach_speech(
                    AgentDecisionOutput(
                        thought=f"Stashing my {chosen['name']} safely inside the bank chest.",
                        action="bank_deposit",
                        action_params={"item_id": chosen["item_id"], "quantity": chosen["quantity"]},
                    )
                )
            return _attach_speech(
                AgentDecisionOutput(
                    thought="My bag is getting heavy—heading to the Ashbrook Bank Chest to stash resources.",
                    action="move_to",
                    action_params={"x": 11, "y": 13},
                )
            )

        # 6. Optional in-passing situational remark if not a loner & haven't chatted with this peer recently
        if pending_speech is None and solitude_soc > -0.1:
            greetable_peers = [
                e
                for e in visible_entities
                if e["visual_role"] == "inhabitant"
                and e["distance"] <= 6
                and (
                    e["id"] not in rel_by_id
                    or current_tick - int(rel_by_id[e["id"]].get("last_interaction_tick", -999)) >= 90
                )
            ]
            if greetable_peers and self._rng.random() < max(0.08, 0.18 + solitude_soc * 0.18):
                peer = self._rng.choice(greetable_peers)
                pending_speech = self._compose_opener(context, peer)
                pending_speech_target_id = peer["id"]
                pending_social = {
                    "target_id": peer["id"],
                    "trust_delta": 0.03,
                    "affinity_delta": 0.04,
                    "note": f"Struck up a conversation with {peer['name']}.",
                }
                pending_thought_prefix = f"Checking in with {peer['name']} in passing. "

        # 7. Curious/sociable inhabitants occasionally glance at the Village Notice Board (never forced)
        notice_obj = next((o for o in visible_objects if o["kind"] == "notice_board"), None)
        if notice_obj is not None and routine_cur > 0.05 and self._rng.random() < 0.14:
            return _attach_speech(
                AgentDecisionOutput(
                    thought="Curious what tallies are chalked onto the Village Notice Board today.",
                    action="interact",
                    action_params={"target_id": notice_obj["id"], "auto_approach": True},
                )
            )

        # 8. Bold/ambitious agents may hunt a nearby cow or goblin
        huntable = [
            e
            for e in visible_entities
            if e["visual_role"] in ("cow", "goblin")
            and e.get("combat_capable", False)
            and (e["visual_role"] == "cow" or caution_bold > 0.15)
        ]
        if huntable and hp_ratio > 0.75 and self._rng.random() < (0.20 + max(0.0, caution_bold) * 0.35):
            prey = min(huntable, key=lambda e: e["distance"])
            return _attach_speech(
                AgentDecisionOutput(
                    thought=f"Time to test my sword arm against that {prey['name']}.",
                    action="attack",
                    action_params={"target_id": prey["id"], "auto_approach": True},
                    goal_update=f"Practice combat near Ashbrook ({prey['name']})",
                )
            )

        # 9. Gather from an available visible resource node matching skill level
        gatherables = [
            o
            for o in visible_objects
            if o.get("available", True)
            and o.get("resource_skill") is not None
            and not (o["kind"] == "oak_tree" and skills.get("woodcutting", 1) < 15)
        ]
        if gatherables and len(inv) < 24 and self._rng.random() < (0.62 + max(0.0, content_amb) * 0.2):
            # Prefer closer nodes for routine agents, varied nodes for curious agents
            if routine_cur < 0.0:
                chosen_node = min(gatherables, key=lambda o: o["distance"])
            else:
                chosen_node = self._rng.choice(gatherables[: min(5, len(gatherables))])
            return _attach_speech(
                AgentDecisionOutput(
                    thought=f"Let's gather from {chosen_node['name']} to build up my {chosen_node['resource_skill']}.",
                    action="gather",
                    action_params={"target_id": chosen_node["id"], "auto_approach": True},
                    goal_update=f"Train {chosen_node['resource_skill']} around Ashbrook Vale",
                )
            )

        # 10. Explore / patrol toward interesting areas of Ashbrook Vale
        landmarks = [
            (7, 8, "the Whispering Woods"),
            (23, 8, "Coppervein Hills"),
            (15, 22, "Millstream River"),
            (15, 15, "Ashbrook Plaza"),
            (6, 17, "the Western Pasture"),
        ]
        # Avoid staying on the exact same tile
        choices = [lm for lm in landmarks if abs(lm[0] - pos[0]) + abs(lm[1] - pos[1]) > 3]
        tx, ty, place = self._rng.choice(choices or landmarks)
        return _attach_speech(
            AgentDecisionOutput(
                thought=f"I'll take a walk over toward {place} and see what's around.",
                action="move_to",
                action_params={"x": tx, "y": ty},
            )
        )

    async def reflect(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> ReflectionOutput:
        memories = context.get("recent_memories", [])
        self_info = context["self"]
        name = self_info["name"]

        died_recently = any("fell" in m["summary"].lower() or "retreat" in m["summary"].lower() for m in memories)
        chatted_recently = any("spoke" in m["summary"].lower() or "said" in m["summary"].lower() or "chatted" in m["summary"].lower() for m in memories)
        gathered_recently = any("gathered" in m["summary"].lower() or "level" in m["summary"].lower() for m in memories)

        deltas: dict[str, float] = {}
        notes: list[str] = []
        if died_recently:
            deltas["caution_boldness"] = -0.03
            notes.append("learned to respect danger and stay better prepared")
        if chatted_recently:
            deltas["solitude_sociability"] = 0.02
            notes.append("found value in talking with neighbors around Ashbrook")
        if gathered_recently:
            deltas["impulsivity_patience"] = 0.02
            deltas["contentment_ambition"] = 0.02
            notes.append("made steady progress honing practical skills")

        summary = (
            f"{name} reflected on recent days in Ashbrook Vale and "
            + ("; ".join(notes) if notes else "settled further into daily village life")
            + "."
        )
        return ReflectionOutput(
            consolidated_summary=summary,
            trait_deltas=deltas,
            new_goal="Keep building skills and exploring Ashbrook Vale safely" if died_recently else None,
        )


class AutoLLMProvider(BaseLLMProvider):
    """
    Probes the configured OpenAI-compatible local LLM server (`llama-server` / Ollama).
    Uses the live local GPU model whenever reachable, and cleanly falls back to
    `HeuristicMockLLMProvider` when offline so Ashbrook Vale always stays alive.
    """

    def __init__(
        self,
        remote: OpenAICompatibleLLMProvider,
        fallback: HeuristicMockLLMProvider,
        probe_interval_sec: float = 60.0,
    ) -> None:
        self._remote = remote
        self._fallback = fallback
        self._probe_interval_sec = probe_interval_sec
        self._remote_available: bool | None = None
        self._last_probe_at: float = 0.0

    @property
    def provider_name(self) -> str:
        if self._remote_available:
            return self._remote.provider_name
        return f"auto->{self._fallback.provider_name}"

    async def _use_remote(self) -> bool:
        now = time.monotonic()
        if self._remote_available is None or (now - self._last_probe_at) >= self._probe_interval_sec:
            self._remote_available = await self._remote.health_check()
            self._last_probe_at = now
            if self._remote_available:
                logger.info("Connected to local LLM server: %s", self._remote.provider_name)
        return bool(self._remote_available)

    async def decide(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> AgentDecisionOutput:
        if await self._use_remote():
            try:
                return await self._remote.decide(context, system_prompt, user_prompt)
            except Exception as exc:
                logger.warning("Local LLM decide failed (%s); falling back to mock", exc)
                self._remote_available = False
                self._last_probe_at = time.monotonic()
        return await self._fallback.decide(context, system_prompt, user_prompt)

    async def reflect(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> ReflectionOutput:
        if await self._use_remote():
            try:
                return await self._remote.reflect(context, system_prompt, user_prompt)
            except Exception as exc:
                logger.warning("Local LLM reflect failed (%s); falling back to mock", exc)
                self._remote_available = False
                self._last_probe_at = time.monotonic()
        return await self._fallback.reflect(context, system_prompt, user_prompt)

    async def close(self) -> None:
        await self._remote.close()


def build_llm_provider(config: ServerConfig, rng_seed: int | None = None) -> BaseLLMProvider:
    mode = config.llm_provider.strip().lower()
    if mode == "mock":
        return HeuristicMockLLMProvider(rng_seed=rng_seed)
    remote = OpenAICompatibleLLMProvider(
        base_url=config.llm_base_url,
        model=config.llm_model,
        api_key=config.llm_api_key,
        timeout_seconds=config.llm_timeout_seconds,
    )
    if mode == "openai_compat":
        return remote
    return AutoLLMProvider(remote=remote, fallback=HeuristicMockLLMProvider(rng_seed=rng_seed))
