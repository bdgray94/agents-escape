from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


DecisionAction = Literal[
    "move_to",
    "inspect",
    "gather",
    "attack",
    "flee",
    "eat",
    "equip",
    "unequip",
    "drop",
    "pickup",
    "interact",
    "rest",
    "bank_deposit",
    "bank_withdraw",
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
    "cook",
    "craft",
    "place_blueprint",
    "build",
    "repair",
    "store",
    "retrieve",
    "attack_structure",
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
]


class SocialImpressionUpdate(BaseModel):
    target_id: str = Field(min_length=1, max_length=128)
    trust_delta: float = Field(default=0.0, ge=-0.25, le=0.25)
    affinity_delta: float = Field(default=0.0, ge=-0.25, le=0.25)
    note: str = Field(default="", max_length=200)


class AgentDecisionOutput(BaseModel):
    """Structured deliberative decision returned by any LLMProvider (§6.1, §7.1)."""

    thought: str = Field(default="", max_length=400)
    speech: str | None = Field(default=None, max_length=240)
    speech_target_id: str | None = Field(default=None, max_length=128)
    whisper_target_id: str | None = Field(default=None, max_length=128)
    whisper_message: str | None = Field(default=None, max_length=240)
    action: DecisionAction = "idle"
    action_params: dict[str, Any] = Field(default_factory=dict)
    goal_update: str | None = Field(default=None, max_length=160)
    memory_note: str | None = Field(default=None, max_length=240)
    social_impression: SocialImpressionUpdate | None = None
    blocked_reason: str | None = Field(default=None, max_length=200)


class ReflectionOutput(BaseModel):
    """Structured periodic reflection consolidating memories and drifting traits (§6.2, §7.3)."""

    consolidated_summary: str = Field(min_length=1, max_length=400)
    trait_deltas: dict[str, float] = Field(default_factory=dict)
    new_goal: str | None = Field(default=None, max_length=160)


DECISION_RESPONSE_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "inhabitant_decision",
        "strict": False,
        "schema": AgentDecisionOutput.model_json_schema(),
    },
}

REFLECTION_RESPONSE_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "inhabitant_reflection",
        "strict": False,
        "schema": ReflectionOutput.model_json_schema(),
    },
}
