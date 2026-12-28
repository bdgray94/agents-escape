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
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)

_VALID_ACTIONS: frozenset[str] = frozenset(
    {
        "move_to",
        "gather",
        "attack",
        "flee",
        "eat",
        "equip",
        "pickup",
        "interact",
        "rest",
        "bank_deposit",
        "give_item",
        "trade_offer",
        "trade_accept",
        "trade_decline",
        "plant",
        "check_tree",
        "buy",
        "sell",
        "saw_plank",
        "smith",
        "place_blueprint",
        "build",
        "repair",
        "store",
        "retrieve",
        "attack_structure",
        "cook",
        "craft",
        "market_list",
        "market_buy",
        "market_cancel",
        "write_note",
        "read_note",
        "claim_structure",
        "say",
        "whisper",
        "stop",
        "idle",
    }
)

_ACTION_ALIASES: dict[str, str] = {
    "move": "move_to",
    "walk": "move_to",
    "walk_to": "move_to",
    "go": "move_to",
    "go_to": "move_to",
    "explore": "move_to",
    "chop": "gather",
    "mine": "gather",
    "fish": "gather",
    "harvest": "gather",
    "sow": "plant",
    "plant_seed": "plant",
    "check_health": "check_tree",
    "purchase": "buy",
    "vend": "sell",
    "saw": "saw_plank",
    "smelt": "smith",
    "forge": "smith",
    "bake": "cook",
    "roast": "cook",
    "make": "craft",
    "list_item": "market_list",
    "post_note": "write_note",
    "claim": "claim_structure",
    "construct": "build",
    "place": "place_blueprint",
    "fix": "repair",
    "stash": "store",
    "raid": "attack_structure",
    "raid_structure": "attack_structure",
    "demolish": "attack_structure",
    "fight": "attack",
    "hit": "attack",
    "run": "flee",
    "retreat": "flee",
    "escape": "flee",
    "heal": "rest",
    "sleep": "rest",
    "pick_up": "pickup",
    "take": "pickup",
    "loot": "pickup",
    "talk": "say",
    "speak": "say",
    "chat": "say",
    "reply": "say",
    "give": "give_item",
    "trade": "trade_offer",
    "barter": "trade_offer",
    "offer_trade": "trade_offer",
    "accept_trade": "trade_accept",
    "decline_trade": "trade_decline",
    "reject_trade": "trade_decline",
    "cancel_trade": "trade_decline",
    "deposit": "bank_deposit",
    "bank": "bank_deposit",
    "read": "interact",
    "use": "interact",
    "wait": "idle",
    "none": "idle",
    "nothing": "idle",
}

_EMBED_MODEL_HINTS: tuple[str, ...] = (
    "embed",
    "bge-",
    "nomic-embed",
    "mxbai-embed",
    "arctic-embed",
    "e5-",
    "rerank",
)

_PREFERRED_CHAT_HINTS: tuple[str, ...] = (
    "qwen3.5",
    "qwen3",
    "qwen2.5",
    "qwen",
    "llama",
    "mistral",
    "gemma",
    "deepseek",
    "phi",
)


def _strip_thinking_tags(raw_text: str) -> str:
    text = _THINK_BLOCK_RE.sub("", raw_text).strip()
    # If a model ran out of tokens inside an unclosed <think> block, keep only anything before it
    idx = text.lower().find("<think>")
    if idx != -1:
        text = text[:idx].strip()
    return text


def _extract_json_dict(raw_text: str) -> dict[str, Any]:
    text = _strip_thinking_tags(raw_text)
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


def _opt_str(val: Any, max_len: int) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("null", "none"):
        return None
    return s[:max_len]


def _coerce_decision_dict(raw: dict[str, Any]) -> dict[str, Any]:
    """Sanitize minor local-LLM JSON quirks before strict Pydantic validation."""
    thought = str(raw.get("thought") or "").strip()[:400]
    speech = _opt_str(raw.get("speech"), 240)
    speech_target_id = _opt_str(raw.get("speech_target_id"), 128)
    whisper_target_id = _opt_str(raw.get("whisper_target_id"), 128)
    whisper_message = _opt_str(raw.get("whisper_message"), 240)
    goal_update = _opt_str(raw.get("goal_update"), 160)
    memory_note = _opt_str(raw.get("memory_note"), 240)
    blocked_reason = _opt_str(raw.get("blocked_reason"), 200)

    raw_action = str(raw.get("action") or "idle").strip().lower()
    if raw_action not in _VALID_ACTIONS:
        raw_action = _ACTION_ALIASES.get(raw_action, "idle")

    raw_params = raw.get("action_params")
    action_params: dict[str, Any] = dict(raw_params) if isinstance(raw_params, dict) else {}

    # Normalize common LLM parameter naming slips
    if raw_action == "say":
        if "message" not in action_params:
            msg = action_params.pop("text", None) or action_params.pop("msg", None) or speech
            if msg:
                action_params["message"] = str(msg)[:240]
        if speech_target_id and "target_id" not in action_params:
            action_params["target_id"] = speech_target_id
    elif raw_action == "whisper":
        if "message" not in action_params and whisper_message:
            action_params["message"] = whisper_message
        if "target_id" not in action_params and whisper_target_id:
            action_params["target_id"] = whisper_target_id
    elif raw_action in ("gather", "attack", "interact"):
        if "target_id" not in action_params:
            for alt in ("id", "target", "object_id", "entity_id"):
                if alt in action_params and action_params[alt]:
                    action_params["target_id"] = str(action_params.pop(alt))
                    break
        action_params.setdefault("auto_approach", True)
    elif raw_action == "pickup":
        if "loot_id" not in action_params:
            for alt in ("target_id", "id", "item_id"):
                if alt in action_params and action_params[alt]:
                    action_params["loot_id"] = str(action_params.pop(alt))
                    break
        action_params.setdefault("auto_approach", True)
    elif raw_action in ("trade_accept", "trade_decline"):
        if "trade_id" not in action_params:
            for alt in ("id", "offer_id", "trade"):
                if alt in action_params and action_params[alt]:
                    action_params["trade_id"] = str(action_params.pop(alt))
                    break
    elif raw_action == "move_to":
        for coord in ("x", "y"):
            if coord in action_params:
                try:
                    action_params[coord] = int(float(action_params[coord]))
                except (TypeError, ValueError):
                    pass

    social_impression = None
    raw_si = raw.get("social_impression")
    if isinstance(raw_si, dict):
        tid = _opt_str(raw_si.get("target_id"), 128)
        if tid:
            def _clamp_delta(v: Any) -> float:
                try:
                    return max(-0.25, min(0.25, float(v)))
                except (TypeError, ValueError):
                    return 0.0

            social_impression = {
                "target_id": tid,
                "trust_delta": _clamp_delta(raw_si.get("trust_delta", 0.0)),
                "affinity_delta": _clamp_delta(raw_si.get("affinity_delta", 0.0)),
                "note": str(raw_si.get("note") or "").strip()[:200],
            }

    return {
        "thought": thought,
        "speech": speech,
        "speech_target_id": speech_target_id,
        "whisper_target_id": whisper_target_id,
        "whisper_message": whisper_message,
        "action": raw_action,
        "action_params": action_params,
        "goal_update": goal_update,
        "memory_note": memory_note,
        "social_impression": social_impression,
        "blocked_reason": blocked_reason,
    }


def _coerce_reflection_dict(raw: dict[str, Any]) -> dict[str, Any]:
    summary = str(raw.get("consolidated_summary") or "Reflected quietly on recent days in Ashbrook Vale.").strip()[:400]
    if not summary:
        summary = "Reflected quietly on recent days in Ashbrook Vale."
    raw_deltas = raw.get("trait_deltas")
    deltas: dict[str, float] = {}
    if isinstance(raw_deltas, dict):
        for k, v in raw_deltas.items():
            try:
                deltas[str(k)] = max(-0.05, min(0.05, float(v)))
            except (TypeError, ValueError):
                continue
    return {
        "consolidated_summary": summary,
        "trait_deltas": deltas,
        "new_goal": _opt_str(raw.get("new_goal"), 160),
    }


class BaseLLMProvider(ABC):
    """Swappable LLM provider interface supporting Ollama, llama.cpp, LM Studio, or Mock (§7.1)."""

    last_error: str | None = None

    @property
    @abstractmethod
    def provider_name(self) -> str: ...

    async def probe(self) -> bool:
        return True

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
    Speaks both:
      - Native Ollama HTTP (`/api/tags` + `/api/chat` with `"think": false` so Qwen 3 / Qwen 3.5
        never burn their token budget in hidden reasoning and return empty content!)
      - Standard OpenAI-compatible HTTP (`/v1/models` + `/v1/chat/completions`) for `llama-server`,
        LM Studio, vLLM, etc.
    Supports automatic local endpoint discovery and fuzzy model-tag resolution (e.g. `qwen3.5` -> `qwen3.5:9b`).
    """

    def __init__(
        self,
        base_url: str = "",
        model: str = "auto",
        api_key: str = "not-needed",
        timeout_seconds: float = 60.0,
        disable_thinking: bool = True,
        force_ollama: bool = False,
    ) -> None:
        self.configured_base_url = base_url.strip().rstrip("/")
        self.configured_model = model.strip() or "auto"
        self.api_key = api_key
        self.disable_thinking = disable_thinking
        self.force_ollama = force_ollama

        # Resolved connection details (populated by health_check/probe)
        self._backend_kind: str = "ollama" if force_ollama else "openai_compat"
        self._ollama_root: str = (
            self._strip_v1(self.configured_base_url) if self.configured_base_url else "http://127.0.0.1:11434"
        )
        self._openai_base_url: str = (
            self._ensure_v1(self.configured_base_url) if self.configured_base_url else "http://127.0.0.1:8080/v1"
        )
        self._active_model: str = self.configured_model
        self._probed: bool = False
        self.last_error: str | None = None

        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            headers={"Authorization": f"Bearer {api_key}"},
        )

    @staticmethod
    def _strip_v1(url: str) -> str:
        clean = url.rstrip("/")
        if clean.endswith("/v1"):
            return clean[:-3]
        return clean

    @staticmethod
    def _ensure_v1(url: str) -> str:
        clean = url.rstrip("/")
        if clean.endswith("/v1"):
            return clean
        return f"{clean}/v1"

    @property
    def base_url(self) -> str:
        return self._ollama_root if self._backend_kind == "ollama" else self._openai_base_url

    @property
    def model(self) -> str:
        return self._active_model

    @property
    def provider_name(self) -> str:
        prefix = "ollama" if self._backend_kind == "ollama" else "openai_compat"
        return f"{prefix}:{self._active_model}"

    @staticmethod
    def _select_model(requested: str, available: list[str]) -> str | None:
        if not available:
            return None
        req = requested.strip()
        req_lower = req.lower()

        # Auto-pick best installed chat model when unspecified
        if req_lower in ("", "auto", "local-model"):
            chat_models = [
                m for m in available if not any(h in m.lower() for h in _EMBED_MODEL_HINTS)
            ]
            pool = chat_models or available
            for hint in _PREFERRED_CHAT_HINTS:
                for m in pool:
                    if hint in m.lower():
                        return m
            return pool[0]

        # 1. Exact match
        for m in available:
            if m.lower() == req_lower:
                return m
        # 2. Match `:latest`
        for m in available:
            if m.lower() == f"{req_lower}:latest":
                return m
        # 3. Tag prefix match (e.g. "qwen3.5" -> "qwen3.5:9b" or "qwen3.5:4b")
        for m in available:
            if m.lower().startswith(f"{req_lower}:"):
                return m
        # 4. Substring match
        for m in available:
            if req_lower in m.lower():
                return m
        return None

    async def _probe_ollama(self, root_url: str) -> list[str] | None:
        try:
            res = await self._client.get(f"{root_url.rstrip('/')}/api/tags", timeout=2.5)
            if res.status_code != 200:
                return None
            data = res.json()
            if isinstance(data, dict) and isinstance(data.get("models"), list):
                return [
                    str(m.get("name") or m.get("model") or "").strip()
                    for m in data["models"]
                    if isinstance(m, dict) and (m.get("name") or m.get("model"))
                ]
        except Exception:
            return None
        return None

    async def _probe_openai_models(self, v1_url: str) -> list[str] | None:
        try:
            res = await self._client.get(f"{v1_url.rstrip('/')}/models", timeout=2.5)
            if res.status_code != 200:
                return None
            data = res.json()
            if isinstance(data, dict) and isinstance(data.get("data"), list):
                return [
                    str(m.get("id", "")).strip()
                    for m in data["data"]
                    if isinstance(m, dict) and m.get("id")
                ]
            return []
        except Exception:
            return None

    async def health_check(self) -> bool:
        self._probed = True
        self.last_error = None

        candidates: list[str]
        if self.configured_base_url:
            candidates = [self.configured_base_url]
        elif self.force_ollama:
            candidates = ["http://127.0.0.1:11434"]
        else:
            # Zero-config local discovery: Ollama -> llama-server -> LM Studio
            candidates = [
                "http://127.0.0.1:11434",
                "http://127.0.0.1:8080/v1",
                "http://127.0.0.1:1234/v1",
            ]

        for cand in candidates:
            root = self._strip_v1(cand)
            # 1. Check native Ollama endpoint first (needed for reliable Qwen 3 / 3.5 `think: false`)
            ollama_models = await self._probe_ollama(root)
            if ollama_models is not None:
                chosen = self._select_model(self.configured_model, ollama_models)
                if chosen is None:
                    self.last_error = (
                        f"Ollama at {root} is reachable, but model '{self.configured_model}' "
                        f"was not found (installed: {', '.join(ollama_models) or 'none'})."
                    )
                    logger.warning("%s", self.last_error)
                    return False
                self._backend_kind = "ollama"
                self._ollama_root = root
                self._active_model = chosen
                return True

            if self.force_ollama:
                continue

            # 2. Check OpenAI-compatible `/v1/models`
            v1_url = self._ensure_v1(cand)
            oai_models = await self._probe_openai_models(v1_url)
            if oai_models is not None:
                chosen = self._select_model(self.configured_model, oai_models)
                if chosen is None:
                    # Some llama-server setups return an empty model list or single alias; allow fallback
                    if not oai_models:
                        chosen = "local-model" if self.configured_model in ("", "auto") else self.configured_model
                    else:
                        self.last_error = (
                            f"OpenAI-compatible server at {v1_url} is reachable, but model "
                            f"'{self.configured_model}' was not found (available: {', '.join(oai_models)})."
                        )
                        logger.warning("%s", self.last_error)
                        return False
                self._backend_kind = "openai_compat"
                self._openai_base_url = v1_url
                self._active_model = chosen
                return True

        self.last_error = f"No local LLM server reachable (checked: {', '.join(candidates)})."
        return False

    async def probe(self) -> bool:
        return await self.health_check()

    async def _chat_json_ollama(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_dict: dict[str, Any],
        max_tokens: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self._active_model,
            "stream": False,
            "format": schema_dict,
            "options": {
                "temperature": 0.85,
                "num_predict": max_tokens,
            },
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if self.disable_thinking:
            payload["think"] = False

        url = f"{self._ollama_root}/api/chat"
        res = await self._client.post(url, json=payload)
        if res.status_code >= 400:
            # Fallback 1: simplify structured format to plain "json"
            payload["format"] = "json"
            res = await self._client.post(url, json=payload)
        if res.status_code >= 400 and "think" in payload:
            # Fallback 2: older Ollama versions that don't accept the `think` field
            payload.pop("think", None)
            res = await self._client.post(url, json=payload)
        res.raise_for_status()
        data = res.json()
        msg = data.get("message") or {}
        content = str(msg.get("content") or "")
        if not content.strip() and msg.get("thinking"):
            content = str(msg["thinking"])
        return _extract_json_dict(content)

    async def _chat_json_openai(
        self,
        system_prompt: str,
        user_prompt: str,
        response_format: dict[str, Any],
        max_tokens: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self._active_model,
            "temperature": 0.85,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": response_format,
        }
        if self.disable_thinking:
            payload["reasoning_effort"] = "none"

        url = f"{self._openai_base_url}/chat/completions"
        res = await self._client.post(url, json=payload)
        if res.status_code >= 400 and "reasoning_effort" in payload:
            payload.pop("reasoning_effort", None)
            res = await self._client.post(url, json=payload)
        if res.status_code >= 400:
            # Some OpenAI-compatible servers only accept json_object rather than json_schema
            payload["response_format"] = {"type": "json_object"}
            res = await self._client.post(url, json=payload)
        res.raise_for_status()
        data = res.json()
        msg = data["choices"][0]["message"]
        content = str(msg.get("content") or "")
        if not content.strip() and msg.get("reasoning"):
            content = str(msg["reasoning"])
        return _extract_json_dict(content)

    async def _chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        response_format: dict[str, Any],
        max_tokens: int = 450,
    ) -> dict[str, Any]:
        if not self._probed:
            await self.health_check()
        if self._backend_kind == "ollama":
            schema_dict = response_format.get("json_schema", {}).get("schema", "json")
            return await self._chat_json_ollama(system_prompt, user_prompt, schema_dict, max_tokens)
        return await self._chat_json_openai(system_prompt, user_prompt, response_format, max_tokens)

    async def decide(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> AgentDecisionOutput:
        raw = await self._chat_json(system_prompt, user_prompt, DECISION_RESPONSE_FORMAT, max_tokens=450)
        self.last_error = None
        return AgentDecisionOutput.model_validate(_coerce_decision_dict(raw))

    async def reflect(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> ReflectionOutput:
        raw = await self._chat_json(system_prompt, user_prompt, REFLECTION_RESPONSE_FORMAT, max_tokens=350)
        self.last_error = None
        return ReflectionOutput.model_validate(_coerce_reflection_dict(raw))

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

        current_tick = int(context.get("tick", 0))
        rel_by_id = {
            r["target_entity_id"]: r for r in context.get("relationships_nearby", [])
        }

        # 1.5. Evaluate any incoming two-way trade offer based on value, needs, trust & generosity
        pending_trades = context.get("pending_trades", [])
        incoming_trades = [t for t in pending_trades if t.get("direction") == "incoming"]
        if incoming_trades:
            offer = incoming_trades[0]
            tid = str(offer["trade_id"])
            from_id = str(offer["from_entity_id"])
            from_name = str(offer["from_name"])
            can_afford = bool(offer.get("you_can_afford", False))

            if not can_afford:
                return AgentDecisionOutput(
                    thought=f"{from_name} asked for {offer['request_summary']}, which I don't have on hand.",
                    speech=f"Sorry {from_name}, I don't have {offer['request_summary']} in my pack right now.",
                    speech_target_id=from_id,
                    action="trade_decline",
                    action_params={"trade_id": tid},
                )

            off_val = max(0, int(offer.get("offer_value_coins", 0)))
            req_val = max(1, int(offer.get("request_value_coins", 1)))
            ratio = off_val / float(req_val)

            # Need bonuses: food when hurt or low on bread, or unowned gear upgrades
            off_item = offer.get("offer_item_id")
            if off_item == "bread" and (hp_ratio < 0.85 or "bread" not in inv_ids):
                ratio += 0.45
            elif off_item in ("wooden_shield", "leather_vest", "iron_axe", "steel_sword") and off_item not in inv_ids:
                ratio += 0.50

            rel = rel_by_id.get(from_id)
            trust_bonus = float(rel.get("trust", 0.0)) * 0.2 if rel else 0.0
            fair_threshold = max(0.70, min(1.25, 0.95 - thrift_gen * 0.25))

            if (ratio + trust_bonus) >= fair_threshold:
                return AgentDecisionOutput(
                    thought=f"{from_name}'s offer ({offer['offer_summary']} for {offer['request_summary']}) looks fair to me.",
                    speech=f"You've got a deal, {from_name}—pleasure trading with you.",
                    speech_target_id=from_id,
                    action="trade_accept",
                    action_params={"trade_id": tid},
                )
            return AgentDecisionOutput(
                thought=f"{from_name}'s offer ({offer['offer_summary']} for {offer['request_summary']}) feels too lopsided for me.",
                speech=f"Too steep for me right now, {from_name}—maybe another time.",
                speech_target_id=from_id,
                action="trade_decline",
                action_params={"trade_id": tid},
            )

        # 2. Respond ONLY to speech actually addressed to this inhabitant / expecting a reply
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
            if iid == "leather_vest" and not (equipped.get("body") or equipped.get("armor")):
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

        # 4.5. Cook raw food or craft/smith ready recipes when materials & stations are available
        craftable_now = context.get("craftable_now") or []
        if craftable_now and not in_combat:
            cook_ready = [c for c in craftable_now if c.get("action") == "cook" and c.get("station_in_range")]
            if cook_ready:
                rec = cook_ready[0]
                return _attach_speech(
                    AgentDecisionOutput(
                        thought=f"I'm right by the fire—let's cook {rec['name']}.",
                        action="cook",
                        action_params={"recipe": rec["recipe"], "quantity": 1},
                    )
                )
            cook_visible = [c for c in craftable_now if c.get("action") == "cook" and c.get("station_visible")]
            if cook_visible:
                rec = cook_visible[0]
                station_kinds = set(rec.get("station_kinds") or [])
                station_obj = next((o for o in visible_objects if o["kind"] in station_kinds), None)
                if station_obj is not None:
                    return _attach_speech(
                        AgentDecisionOutput(
                            thought=f"Heading over to {station_obj['name']} to cook {rec['name']}.",
                            action="move_to",
                            action_params={"x": int(station_obj["x"]), "y": int(station_obj["y"])},
                        )
                    )
            other_ready = [
                c for c in craftable_now
                if c.get("action") in ("smith", "craft") and c.get("station_in_range")
            ]
            if other_ready and self._rng.random() < 0.55:
                rec = other_ready[0]
                return _attach_speech(
                    AgentDecisionOutput(
                        thought=f"I have what I need to make {rec['name']}.",
                        action=rec["action"],
                        action_params={"recipe": rec["recipe"], "quantity": 1},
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

        # 5.5. Trade with a nearby shopkeeper when standing near a shop
        nearby_shops = context.get("nearby_shops") or []
        if nearby_shops and not in_combat:
            shop = nearby_shops[0]
            shop_id = shop["shop_id"]
            has_food = any(s["category"] == "food" for s in inv)
            coins_held = int(self_info.get("coins", 0))
            if not has_food:
                bread_entry = next(
                    (st for st in shop.get("stock", []) if st["item_id"] == "bread" and st["quantity"] > 0),
                    None,
                )
                if bread_entry is not None and coins_held >= int(bread_entry["buy_price"]):
                    return _attach_speech(
                        AgentDecisionOutput(
                            thought=f"Picking up a loaf of bread at {shop['name']} while I'm here.",
                            action="buy",
                            action_params={"shop_id": shop_id, "item_id": "bread", "quantity": 1},
                        )
                    )
            sellable_res = [s for s in resource_stacks if int(s.get("quantity", 0)) >= 3]
            if len(inv) >= 12 and sellable_res and self._rng.random() < 0.35:
                chosen = sellable_res[0]
                qty_to_sell = min(3, int(chosen["quantity"]))
                return _attach_speech(
                    AgentDecisionOutput(
                        thought=f"Selling {qty_to_sell}x {chosen['name']} at {shop['name']} for coins.",
                        action="sell",
                        action_params={"shop_id": shop_id, "item_id": chosen["item_id"], "quantity": qty_to_sell},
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

        # 6.5. Occasionally propose a fair barter/coin trade to a nearby inhabitant within 3 tiles
        has_outgoing_trade = any(t.get("direction") == "outgoing" for t in pending_trades)
        if not has_outgoing_trade and not in_combat:
            trade_peers = [
                e
                for e in visible_entities
                if e["visual_role"] == "inhabitant"
                and e["distance"] <= 3
                and not e.get("in_combat", False)
                and (
                    e["id"] not in rel_by_id
                    or current_tick - int(rel_by_id[e["id"]].get("last_interaction_tick", -999)) >= 60
                )
            ]
            if trade_peers:
                surplus_res = [s for s in resource_stacks if int(s.get("quantity", 0)) >= 2]
                coins_held = int(self_info.get("coins", 0))
                if surplus_res and self._rng.random() < 0.22:
                    peer = self._rng.choice(trade_peers)
                    res_stack = surplus_res[0]
                    offer_qty = min(3, int(res_stack["quantity"]))
                    # Offer resources for bread if low on bread, else for fair copper coins
                    if "bread" not in inv_ids or int(inv_ids["bread"]["quantity"]) < 2:
                        return AgentDecisionOutput(
                            thought=f"I have extra {res_stack['name']} and could use a loaf of bread—let's offer {peer['name']} a barter.",
                            speech=f"Hey {peer['name']}, want to trade a loaf of bread for {offer_qty} {res_stack['name']}?",
                            speech_target_id=peer["id"],
                            action="trade_offer",
                            action_params={
                                "target_id": peer["id"],
                                "offer_item_id": res_stack["item_id"],
                                "offer_quantity": offer_qty,
                                "request_item_id": "bread",
                                "request_quantity": 1,
                            },
                        )
                    ask_coins = max(4, offer_qty * 4)
                    return AgentDecisionOutput(
                        thought=f"I've got surplus {res_stack['name']}—maybe {peer['name']} wants to buy some.",
                        speech=f"Care to buy {offer_qty} {res_stack['name']} for {ask_coins} coins, {peer['name']}?",
                        speech_target_id=peer["id"],
                        action="trade_offer",
                        action_params={
                            "target_id": peer["id"],
                            "offer_item_id": res_stack["item_id"],
                            "offer_quantity": offer_qty,
                            "request_coins": ask_coins,
                        },
                    )
                if "bread" not in inv_ids and coins_held >= 12 and self._rng.random() < 0.25:
                    peer = self._rng.choice(trade_peers)
                    return AgentDecisionOutput(
                        thought=f"I'm out of bread—let's offer {peer['name']} 12 coins for a loaf.",
                        speech=f"Running low on food, {peer['name']}—I'll give you 12 coins for a loaf of bread.",
                        speech_target_id=peer["id"],
                        action="trade_offer",
                        action_params={
                            "target_id": peer["id"],
                            "offer_coins": 12,
                            "request_item_id": "bread",
                            "request_quantity": 1,
                        },
                    )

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

        # 8. Bold/ambitious agents may hunt a nearby combat-capable creature (including custom NPC types)
        huntable = [
            e
            for e in visible_entities
            if e["visual_role"] not in ("inhabitant", "guard", "shopkeeper")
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
            and skills.get(str(o.get("resource_skill")), 1) >= int(o.get("req_level") or 1)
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

        # 10. Explore / patrol toward interesting areas of the current region
        raw_landmarks = context.get("region_landmarks") or []
        if raw_landmarks:
            landmarks = [(int(lm["x"]), int(lm["y"]), str(lm["name"])) for lm in raw_landmarks]
        else:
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
    Auto-discovers a local LLM server (Ollama / `llama-server` / LM Studio).
    Uses the live local GPU model whenever reachable, and cleanly falls back to
    `HeuristicMockLLMProvider` when offline so Ashbrook Vale always stays alive.
    """

    def __init__(
        self,
        remote: OpenAICompatibleLLMProvider,
        fallback: HeuristicMockLLMProvider,
        probe_interval_sec: float = 20.0,
    ) -> None:
        self._remote = remote
        self._fallback = fallback
        self._probe_interval_sec = probe_interval_sec
        self._remote_available: bool | None = None
        self._last_probe_at: float = 0.0
        self.last_error: str | None = None

    @property
    def provider_name(self) -> str:
        if self._remote_available:
            return self._remote.provider_name
        return f"auto->{self._fallback.provider_name}"

    async def probe(self) -> bool:
        return await self._use_remote(force=True)

    async def _use_remote(self, force: bool = False) -> bool:
        now = time.monotonic()
        if force or self._remote_available is None or (now - self._last_probe_at) >= self._probe_interval_sec:
            self._remote_available = await self._remote.health_check()
            self._last_probe_at = now
            self.last_error = self._remote.last_error
            if self._remote_available:
                logger.info(
                    "Connected to local LLM server: %s (%s, think=%s)",
                    self._remote.provider_name,
                    self._remote.base_url,
                    "off" if self._remote.disable_thinking else "on",
                )
        return bool(self._remote_available)

    async def decide(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> AgentDecisionOutput:
        if await self._use_remote():
            try:
                res = await self._remote.decide(context, system_prompt, user_prompt)
                self.last_error = None
                return res
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("Local LLM decide failed (%s); falling back to mock", self.last_error)
                self._remote_available = False
                self._last_probe_at = time.monotonic()
        return await self._fallback.decide(context, system_prompt, user_prompt)

    async def reflect(
        self, context: dict[str, Any], system_prompt: str, user_prompt: str
    ) -> ReflectionOutput:
        if await self._use_remote():
            try:
                res = await self._remote.reflect(context, system_prompt, user_prompt)
                self.last_error = None
                return res
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("Local LLM reflect failed (%s); falling back to mock", self.last_error)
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
        disable_thinking=config.llm_disable_thinking,
        force_ollama=(mode == "ollama"),
    )
    if mode in ("openai_compat", "ollama"):
        return remote
    return AutoLLMProvider(remote=remote, fallback=HeuristicMockLLMProvider(rng_seed=rng_seed))
