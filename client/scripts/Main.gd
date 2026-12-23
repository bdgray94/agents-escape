extends Node2D

## Main orchestrator wiring NetworkClient, WorldView, and HUD together (Stages 1 & 2).

@onready var net: NetworkClient = $NetworkClient
@onready var world_view: WorldView = $WorldView
@onready var hud: HUD = $HUD

var _region_name: String = "Ashbrook Vale"
var _self_id: String = ""


func _ready() -> void:
	net.connection_state_changed.connect(_on_connection_changed)
	net.world_initialized.connect(_on_world_init)
	net.tick_delta_received.connect(_on_tick_delta)
	net.action_result_received.connect(_on_action_result)

	world_view.tile_left_clicked.connect(_on_tile_left_clicked)
	world_view.entity_left_clicked.connect(_on_entity_left_clicked)
	world_view.loot_left_clicked.connect(_on_loot_left_clicked)
	world_view.tile_right_clicked.connect(_on_tile_right_clicked)
	world_view.hover_changed.connect(hud.set_hover_text)
	world_view.stop_requested.connect(_on_stop_requested)
	world_view.flee_requested.connect(_on_flee_requested)
	world_view.rest_requested.connect(_on_rest_requested)

	hud.reconnect_requested.connect(func(new_name: String, new_url: String) -> void:
		hud.append_log("Connecting as %s..." % new_name, "#93c5fd")
		net.connect_to_world(new_name, new_url)
	)
	hud.stop_clicked.connect(_on_stop_requested)
	hud.flee_clicked.connect(_on_flee_requested)
	hud.rest_clicked.connect(_on_rest_requested)
	hud.say_submitted.connect(func(msg: String) -> void:
		net.send_action("say", {"message": msg})
	)
	hud.eat_requested.connect(func(item_id: String) -> void:
		net.send_action("eat", {"item_id": item_id})
	)
	hud.equip_requested.connect(func(item_id: String) -> void:
		net.send_action("equip", {"item_id": item_id})
	)
	hud.unequip_requested.connect(func(slot_name: String) -> void:
		net.send_action("unequip", {"slot": slot_name})
	)
	hud.drop_requested.connect(func(item_id: String) -> void:
		net.send_action("drop", {"item_id": item_id, "quantity": 1})
	)
	hud.bank_deposit_requested.connect(func(item_id: String, qty: int) -> void:
		net.send_action("bank_deposit", {"item_id": item_id, "quantity": qty})
	)
	hud.bank_withdraw_requested.connect(func(item_id: String, qty: int) -> void:
		net.send_action("bank_withdraw", {"item_id": item_id, "quantity": qty})
	)

	hud.append_log("Welcome to Agent's Escape (Stage 3 — Ashbrook Vale).", "#f6d58e")


func _on_connection_changed(state_text: String, ok: bool) -> void:
	hud.set_connection_status(state_text, ok)
	if ok:
		hud.append_log("Connected to authoritative world server.", "#4ade80")


func _on_world_init(payload: Dictionary) -> void:
	_region_name = str(payload.get("region_name", "Ashbrook Vale"))
	_self_id = str(payload.get("self_entity_id", ""))
	hud.set_item_catalog(payload.get("item_catalog", {}))
	world_view.load_world_init(payload)

	var wt: Dictionary = payload.get("world_time", {})
	hud.set_world_header(_region_name, str(wt.get("formatted", "")), int(payload.get("tick", 0)))
	_refresh_self_coords(payload.get("entities", []))
	hud.update_self_state(payload.get("self_state", {}))
	hud.append_log("Entered %s." % _region_name, "#cbd5e1")


func _on_tick_delta(payload: Dictionary) -> void:
	world_view.apply_tick_delta(payload)
	var wt: Dictionary = payload.get("world_time", {})
	hud.set_world_header(_region_name, str(wt.get("formatted", "")), int(payload.get("tick", 0)))
	_refresh_self_coords(payload.get("entities", []))
	if payload.has("self_state") and typeof(payload["self_state"]) == TYPE_DICTIONARY:
		hud.update_self_state(payload["self_state"])

	for ev in payload.get("events", []):
		var etype := str(ev.get("event_type", ""))
		var summary := str(ev.get("summary", ""))
		var epayload: Dictionary = ev.get("payload", {})
		if etype == "speech_said":
			hud.append_log(summary, "#fef08a")
			var sid := str(epayload.get("speaker_id", ""))
			if sid != "":
				world_view.show_speech_bubble(sid, str(epayload.get("message", "")))
		elif etype == "speech_whispered":
			hud.append_log(summary, "#d8b4fe")
		elif etype == "item_given":
			hud.append_log(summary, "#6ee7b7")
		elif etype == "combat_hit":
			hud.append_log(summary, "#fca5a5")
		elif etype == "skill_level_up":
			hud.append_log(summary, "#facc15")
		elif etype == "npc_defeated" or etype == "inhabitant_defeated":
			hud.append_log(summary, "#f87171")
		elif etype == "outlaw_flagged":
			hud.append_log(summary, "#fb923c")


func _refresh_self_coords(entities: Array) -> void:
	for ent in entities:
		if str(ent["id"]) == _self_id:
			hud.set_coords(int(ent["x"]), int(ent["y"]), str(ent.get("activity", "idle")))
			return


func _on_action_result(payload: Dictionary) -> void:
	var status := str(payload.get("status", ""))
	var msg := str(payload.get("message", ""))
	var details: Dictionary = payload.get("details", {})
	if str(details.get("kind", "")) == "bank_chest" and status == "completed":
		hud.open_bank_tab()
	if msg == "":
		return
	match status:
		"rejected":
			var code := str(payload.get("reason_code", ""))
			hud.append_log("[%s] %s" % [code, msg], "#f87171")
		"completed":
			hud.append_log(msg, "#fde68a")
		_:
			hud.append_log(msg, "#94a3b8")


func _on_tile_left_clicked(tile: Vector2i, world_object: Dictionary) -> void:
	if not world_object.is_empty():
		var action_name := "gather" if world_object.get("resource_skill") != null else "interact"
		net.send_action(action_name, {
			"target_id": str(world_object["id"]),
			"auto_approach": true,
		})
	else:
		net.send_action("move_to", {"x": tile.x, "y": tile.y})


func _on_entity_left_clicked(entity: Dictionary) -> void:
	net.send_action("attack", {
		"target_id": str(entity["id"]),
		"auto_approach": true,
	})


func _on_loot_left_clicked(loot: Dictionary) -> void:
	net.send_action("pickup", {
		"loot_id": str(loot["id"]),
		"auto_approach": true,
	})


func _on_tile_right_clicked(tile: Vector2i, world_object: Dictionary, entity: Dictionary, loot: Dictionary) -> void:
	if not entity.is_empty():
		net.send_action("inspect", {"target_id": str(entity["id"])})
	elif not loot.is_empty():
		net.send_action("inspect", {"target_id": str(loot["id"])})
	elif not world_object.is_empty():
		net.send_action("inspect", {"target_id": str(world_object["id"])})
	else:
		net.send_action("inspect", {"x": tile.x, "y": tile.y})


func _on_stop_requested() -> void:
	net.send_action("stop", {})


func _on_flee_requested() -> void:
	net.send_action("flee", {})


func _on_rest_requested() -> void:
	net.send_action("rest", {})
