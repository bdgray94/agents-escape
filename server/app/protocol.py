from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


ActionName = Literal[
    "move_to",
    "inspect",
    "interact",
    "stop",
    "gather",
    "attack",
    "flee",
    "eat",
    "equip",
    "unequip",
    "drop",
    "pickup",
    "bank_deposit",
    "bank_withdraw",
    "say",
    "whisper",
    "rest",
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
]
EntityKind = Literal["player", "ai_inhabitant", "npc"]
VisualRole = str
MortalityMode = Literal["normal", "hardcore_oath"]
ProcessingTier = Literal["visible", "nearby", "distant"]
DayPhase = Literal["night", "dawn", "day", "dusk"]
SecurityLevel = Literal["bank_safe", "guarded", "borderlands", "lawless"]


class WorldTimeView(BaseModel):
    """Human-readable representation of the independent simulated world clock."""

    day: int
    hour: int
    minute: int
    total_minutes: float
    phase: DayPhase
    formatted: str


class ActionRequest(BaseModel):
    """Shared Action Interface request (§4.2) used identically by players and AI agents."""

    type: Literal["action_request"] = "action_request"
    request_id: str = Field(min_length=1, max_length=128)
    action: ActionName
    params: dict[str, Any] = Field(default_factory=dict)


class ActionResult(BaseModel):
    """Authoritative simulation response to an ActionRequest."""

    type: Literal["action_result"] = "action_result"
    request_id: str
    actor_id: str
    tick_resolved: int
    status: Literal["accepted", "completed", "rejected"]
    reason_code: str | None = None
    message: str = ""
    details: dict[str, Any] = Field(default_factory=dict)


class SkillView(BaseModel):
    skill: str
    level: int
    xp: int
    next_level_xp: int | None = None


class ItemStackView(BaseModel):
    slot: int
    item_id: str
    name: str
    quantity: int
    category: str


class GroundLootView(BaseModel):
    id: str
    x: int
    y: int
    item_id: str
    name: str
    quantity: int
    is_public: bool
    can_pickup: bool
    public_in_ticks: int


class GroundLootObserverView(GroundLootView):
    """Observer-only ground loot view including hidden QC tracking tags (§11.2–11.3)."""

    source_kind: str = "drop"
    qc_tag: str | None = None


class SecurityZoneView(BaseModel):
    id: str
    name: str
    level: SecurityLevel
    x_min: int
    y_min: int
    x_max: int
    y_max: int


class ChronicleEntryView(BaseModel):
    """One lighthearted entry chalked onto the Ashbrook Village Notice Board."""

    category: str
    title: str
    holder_id: str | None = None
    holder_name: str
    value: int
    blurb: str


class SnapshotMetaView(BaseModel):
    name: str
    filename: str
    created_at_utc: str
    size_bytes: int
    tick: int | None = None


class TradeOfferView(BaseModel):
    """Pending two-way inhabitant barter/coin trade offer."""

    trade_id: str
    from_entity_id: str
    from_name: str
    to_entity_id: str
    to_name: str
    offer_item_id: str | None = None
    offer_item_name: str | None = None
    offer_quantity: int = 0
    offer_coins: int = 0
    request_item_id: str | None = None
    request_item_name: str | None = None
    request_quantity: int = 0
    request_coins: int = 0
    offer_summary: str = ""
    request_summary: str = ""
    offer_value_coins: int = 0
    request_value_coins: int = 0
    created_tick: int = 0
    expires_in_ticks: int = 0


class SelfStateView(BaseModel):
    """Private character sheet sent ONLY to the owning entity/player."""

    entity_id: str
    hp: int
    max_hp: int
    coins: int
    in_combat: bool
    combat_target_id: str | None = None
    attack_bonus: int = 0
    strength_bonus: int = 0
    defense_bonus: int = 0
    security_zone: SecurityLevel = "guarded"
    security_zone_name: str = "Ashbrook Village"
    is_outlaw: bool = False
    outlaw_ticks_remaining: int = 0
    bank_cooldown_ticks_remaining: int = 0
    inventory_capacity: int = 28
    inventory: list[ItemStackView] = Field(default_factory=list)
    equipment: dict[str, str | None] = Field(default_factory=dict)
    bank: list[ItemStackView] = Field(default_factory=list)
    skills: dict[str, SkillView] = Field(default_factory=dict)
    pending_trades: list[TradeOfferView] = Field(default_factory=list)


class EntityPublicView(BaseModel):
    """
    Entity view sent to clients — players and AI inhabitants share visual_role='inhabitant'
    so internal AI vs player kind is NEVER leaked (§11.3).
    """

    id: str
    name: str
    visual_role: VisualRole = "inhabitant"
    color: str | None = None
    combat_capable: bool = True
    x: int
    y: int
    prev_x: int
    prev_y: int
    facing: Literal["n", "s", "e", "w"] = "s"
    hp: int = 10
    max_hp: int = 10
    in_combat: bool = False
    is_outlaw: bool = False
    activity: str = "idle"
    path_remaining: list[list[int]] = Field(default_factory=list)
    shop_id: str | None = None


class EntityObserverView(EntityPublicView):
    """Administrative Observer view — strictly isolated from gameplay clients (§11.2)."""

    kind: EntityKind
    mortality_mode: MortalityMode
    processing_tier: ProcessingTier
    coins: int
    connected: bool = False
    inventory_count: int = 0
    bank_count: int = 0
    total_level: int = 18
    is_admin_spawned: bool = False
    outlaw_ticks_remaining: int = 0
    bank_cooldown_ticks_remaining: int = 0
    # Observer-only NPC fields (never exposed in EntityPublicView)
    npc_type: str | None = None
    attack_lvl: int | None = None
    defense_lvl: int | None = None
    max_hit: int | None = None
    attack_speed_ticks: int | None = None
    aggressive: bool = False
    aggro_radius: int | None = None
    behavior: str | None = None
    wander_radius: int | None = None
    respawn_ticks: int | None = None
    description: str = ""
    drops: list[dict[str, Any]] = Field(default_factory=list)


class WorldObjectView(BaseModel):
    id: str
    kind: str
    name: str
    x: int
    y: int
    width: int = 1
    height: int = 1
    blocks_movement: bool
    interact_range: int
    tags: list[str] = Field(default_factory=list)
    description: str
    available: bool = True
    resource_skill: str | None = None
    asset_category: str | None = None
    color: str | None = None
    req_level: int | None = None
    permanent: bool = True
    planted_stage: str | None = None
    owner_id: str | None = None
    remaining_yield: int | None = None
    health_checked: bool | None = None
    blueprint_id: str | None = None
    structure_state: str | None = None  # 'site' | 'complete'
    structure_hp: int | None = None
    structure_max_hp: int | None = None
    work_done: int | None = None
    work_required: int | None = None
    co_owners: list[str] = Field(default_factory=list)
    settlement_name: str | None = None


class ObjectStateDelta(BaseModel):
    id: str
    name: str
    available: bool
    planted_stage: str | None = None
    structure_state: str | None = None
    structure_hp: int | None = None
    removed: bool = False


class WorldEventView(BaseModel):
    id: int | None = None
    tick: int
    event_type: str
    actor_id: str | None = None
    x: int | None = None
    y: int | None = None
    summary: str
    payload: dict[str, Any] = Field(default_factory=dict)


class ChunkRequest(BaseModel):
    """Client request for one or more 32x32 map chunks (Protocol v4)."""

    type: Literal["chunk_request"] = "chunk_request"
    chunks: list[list[int]] = Field(default_factory=list, max_length=25)


class ChunkPayload(BaseModel):
    """Serialized 32x32 chunk terrain and anchored world objects."""

    cx: int
    cy: int
    size: int = 32
    version: int = 1
    terrain_rows: list[str]
    objects: list[WorldObjectView] = Field(default_factory=list)


class ChunkDataPayload(BaseModel):
    """Server response carrying requested map chunks (Protocol v4)."""

    type: Literal["chunk_data"] = "chunk_data"
    chunks: list[ChunkPayload] = Field(default_factory=list)


class WorldInitPayload(BaseModel):
    """Initial snapshot sent to a newly connected Inhabitant Mode client."""

    type: Literal["world_init"] = "world_init"
    protocol_version: int = 4
    self_entity_id: str
    tick: int
    tick_duration_ms: int
    world_time: WorldTimeView
    region_id: str
    region_name: str
    width: int
    height: int
    chunk_size: int = 32
    chunks_x: int = 1
    chunks_y: int = 1
    chunked: bool = False
    tile_legend: dict[str, dict[str, Any]]
    terrain_rows: list[str] = Field(default_factory=list)
    initial_chunks: list[ChunkPayload] = Field(default_factory=list)
    security_zones: list[SecurityZoneView] = Field(default_factory=list)
    named_areas: list[dict[str, Any]] = Field(default_factory=list)
    item_catalog: dict[str, dict[str, Any]] = Field(default_factory=dict)
    sprite_catalog: dict[str, Any] = Field(default_factory=dict)
    structure_catalog: dict[str, dict[str, Any]] = Field(default_factory=dict)
    recipe_catalog: dict[str, dict[str, Any]] = Field(default_factory=dict)
    shops: dict[str, Any] = Field(default_factory=dict)
    objects: list[WorldObjectView]
    entities: list[EntityPublicView]
    ground_loot: list[GroundLootView] = Field(default_factory=list)
    self_state: SelfStateView | None = None


class TickDeltaPayload(BaseModel):
    """Per-tick state diff sent to connected Inhabitant Mode clients."""

    type: Literal["tick_delta"] = "tick_delta"
    tick: int
    world_time: WorldTimeView
    entities: list[EntityPublicView]
    object_states: list[ObjectStateDelta] = Field(default_factory=list)
    ground_loot: list[GroundLootView] = Field(default_factory=list)
    self_state: SelfStateView | None = None
    events: list[WorldEventView] = Field(default_factory=list)


class ObserverSnapshotPayload(BaseModel):
    """Full administrative snapshot for Observer Mode (§11.2)."""

    type: Literal["observer_snapshot"] = "observer_snapshot"
    tick: int
    tick_duration_ms: int
    paused: bool
    time_scale: float
    world_time: WorldTimeView
    region_id: str
    region_name: str
    width: int
    height: int
    chunk_size: int = 32
    chunks_x: int = 1
    chunks_y: int = 1
    chunked: bool = False
    terrain_version: int = 1
    terrain_rows: list[str] = Field(default_factory=list)
    security_zones: list[SecurityZoneView] = Field(default_factory=list)
    named_areas: list[dict[str, Any]] = Field(default_factory=list)
    item_catalog: dict[str, dict[str, Any]] = Field(default_factory=dict)
    asset_catalog: dict[str, dict[str, Any]] = Field(default_factory=dict)
    npc_catalog: dict[str, dict[str, Any]] = Field(default_factory=dict)
    npc_templates: list[str] = Field(default_factory=list)
    sprite_catalog: dict[str, Any] = Field(default_factory=dict)
    structure_catalog: dict[str, dict[str, Any]] = Field(default_factory=dict)
    recipe_catalog: dict[str, dict[str, Any]] = Field(default_factory=dict)
    shops: dict[str, Any] = Field(default_factory=dict)
    notice_motd: dict[str, Any] = Field(default_factory=dict)
    world_wishlist: list[dict[str, Any]] = Field(default_factory=list)
    settlements: list[dict[str, Any]] = Field(default_factory=list)
    market_orders: list[dict[str, Any]] = Field(default_factory=list)
    world_notes: list[dict[str, Any]] = Field(default_factory=list)
    economy_metrics: dict[str, Any] = Field(default_factory=dict)
    objects: list[WorldObjectView]
    entities: list[EntityObserverView]
    ground_loot: list[GroundLootObserverView] = Field(default_factory=list)
    chronicle: list[ChronicleEntryView] = Field(default_factory=list)
    qc_tracked_items: list[dict[str, Any]] = Field(default_factory=list)
    active_trades: list[TradeOfferView] = Field(default_factory=list)
    agent_metrics: dict[str, Any] = Field(default_factory=dict)
    recent_events: list[WorldEventView]
    connected_clients: int
