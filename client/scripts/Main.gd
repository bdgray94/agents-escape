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
	net.chunk_data_received.connect(world_view.apply_chunk_data)

	world_view.chunks_requested.connect(net.request_chunks)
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
	hud.trade_offer_requested.connect(func(target_id: String, offer_item_id: String, offer_qty: int, offer_coins: int, req_item_id: String, req_qty: int, req_coins: int) -> void:
		var params := {
			"target_id": target_id,
			"offer_coins": offer_coins,
			"request_coins": req_coins,
		}
		if offer_item_id != "":
			params["offer_item_id"] = offer_item_id
			params["offer_quantity"] = offer_qty
		if req_item_id != "":
			params["request_item_id"] = req_item_id
			params["request_quantity"] = req_qty
		net.send_action("trade_offer", params)
	)
	hud.trade_accept_requested.connect(func(trade_id: String) -> void:
		net.send_action("trade_accept", {"trade_id": trade_id})
	)
	hud.trade_decline_requested.connect(func(trade_id: String) -> void:
		net.send_action("trade_decline", {"trade_id": trade_id})
	)
	hud.shop_buy_requested.connect(func(shop_id: String, item_id: String, qty: int) -> void:
		net.send_action("buy", {"shop_id": shop_id, "item_id": item_id, "quantity": qty})
	)
	hud.shop_sell_requested.connect(func(shop_id: String, item_id: String, qty: int) -> void:
		net.send_action("sell", {"shop_id": shop_id, "item_id": item_id, "quantity": qty})
	)
	hud.saw_plank_requested.connect(func(item_id: String, qty: int) -> void:
		net.send_action("saw_plank", {"item_id": item_id, "quantity": qty})
	)
	hud.recipe_requested.connect(func(skill: String, recipe_id: String, qty: int) -> void:
		var act := "cook" if skill == "cooking" else ("smith" if skill == "smithing" else "craft")
		net.send_action(act, {"recipe": recipe_id, "quantity": qty})
	)
	hud.place_blueprint_armed.connect(func(bp_id: String) -> void:
		set_meta("pending_blueprint_id", bp_id)
		hud.append_log("Blueprint '%s' armed — left-click a nearby map tile to place the construction site." % bp_id, "#fde68a")
	)

	hud.append_log("Welcome to Agent's Escape (Ashbrook Vale).", "#f6d58e")


func _on_connection_changed(state_text: String, ok: bool) -> void:
	hud.set_connection_status(state_text, ok)
	if ok:
		hud.append_log("Connected to authoritative world server.", "#4ade80")


func _on_world_init(payload: Dictionary) -> void:
	_region_name = str(payload.get("region_name", "Ashbrook Vale"))
	_self_id = str(payload.get("self_entity_id", ""))
	hud.set_item_catalog(payload.get("item_catalog", {}))
	hud.set_world_catalogs(
		payload.get("shops", {}),
		payload.get("recipe_catalog", {}),
		payload.get("structure_catalog", {}),
	)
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
			hud.append_log(summary, "#fef08a", "chat")
			var sid := str(epayload.get("speaker_id", ""))
			if sid != "":
				world_view.show_speech_bubble(sid, str(epayload.get("message", "")))
		elif etype == "speech_whispered":
			hud.append_log(summary, "#d8b4fe", "chat")
		elif etype == "item_given":
			hud.append_log(summary, "#6ee7b7", "chat")
		elif etype == "trade_offered":
			hud.append_log("[Trade] " + summary, "#67e8f9", "chat")
		elif etype == "trade_completed":
			hud.append_log("[Trade] " + summary, "#4ade80", "chat")
		elif etype == "trade_declined":
			hud.append_log("[Trade] " + summary, "#fda4af", "chat")
		elif etype == "combat_hit":
			hud.append_log(summary, "#fca5a5", "events")
		elif etype == "skill_level_up":
			hud.append_log(summary, "#facc15", "events")
		elif etype == "npc_defeated" or etype == "inhabitant_defeated":
			hud.append_log(summary, "#f87171", "events")
		elif etype == "outlaw_flagged":
			hud.append_log(summary, "#fb923c", "events")


func _refresh_self_coords(entities: Array) -> void:
	var sx := -999
	var sy := -999
	for ent in entities:
		if str(ent["id"]) == _self_id:
			sx = int(ent["x"])
			sy = int(ent["y"])
			hud.set_coords(sx, sy, str(ent.get("activity", "idle")))
			break
	if sx == -999:
		return
	var nearby: Array = []
	for ent in entities:
		var eid := str(ent["id"])
		if eid == _self_id:
			continue
		if str(ent.get("visual_role", "")) != "inhabitant":
			continue
		var dist := maxi(absi(int(ent["x"]) - sx), absi(int(ent["y"]) - sy))
		if dist <= 3:
			nearby.append({"id": eid, "name": str(ent.get("name", eid)), "distance": dist})
	hud.update_nearby_traders(nearby)


func _on_action_result(payload: Dictionary) -> void:
	var status := str(payload.get("status", ""))
	var msg := str(payload.get("message", ""))
	var details: Dictionary = payload.get("details", {})
	if status == "completed":
		var dkind := str(details.get("kind", ""))
		if dkind == "bank_chest":
			hud.open_bank_tab()
		elif dkind == "shop_counter":
			hud.open_shop_tab()
		elif dkind in ["sawmill_bench", "workbench", "furnace", "anvil", "campfire"]:
			hud.open_craft_tab(dkind)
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
	var pending_bp := str(get_meta("pending_blueprint_id", ""))
	if pending_bp != "":
		set_meta("pending_blueprint_id", "")
		net.send_action("place_blueprint", {
			"blueprint_id": pending_bp,
			"x": tile.x,
			"y": tile.y,
		})
		return

	if not world_object.is_empty():
		var tags: Array = world_object.get("tags", [])
		var sstate := str(world_object.get("structure_state", "")) if world_object.get("structure_state") != null else ""
		var oid := str(world_object["id"])
		if tags.has("unclaimed"):
			net.send_action("claim_structure", {"target_id": oid})
			return
		if sstate == "site":
			net.send_action("build", {"target_id": oid})
			return
		var action_name := "gather" if world_object.get("resource_skill") != null else "interact"
		net.send_action(action_name, {
			"target_id": oid,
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
