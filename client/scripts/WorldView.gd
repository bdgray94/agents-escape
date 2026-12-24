extends Node2D
class_name WorldView

## Thin 2D top-down renderer and input translator for Inhabitant Mode (Stages 1 & 2).
## Renders authoritative terrain, resources (active & depleted), scripted NPCs,
## ground loot, HP bars, and smooth 0.6s tick-interpolated movement.

signal tile_left_clicked(tile: Vector2i, world_object: Dictionary)
signal entity_left_clicked(entity: Dictionary)
signal loot_left_clicked(loot: Dictionary)
signal tile_right_clicked(tile: Vector2i, world_object: Dictionary, entity: Dictionary, loot: Dictionary)
signal hover_changed(text: String)
signal stop_requested()
signal flee_requested()
signal rest_requested()

const TILE_SIZE: float = 40.0

var map_width: int = 0
var map_height: int = 0
var terrain_rows: Array = []
var security_zones: Array = []
var objects_by_coord: Dictionary = {}
var objects_by_id: Dictionary = {}
var objects_list: Array = []
var entities_by_id: Dictionary = {}
var loot_list: Array = []
var self_entity_id: String = ""

var tick_duration_sec: float = 0.6
var _tick_elapsed: float = 0.0
var _anim_time: float = 0.0
var _day_phase: String = "day"
var _speech_bubbles: Dictionary = {}  # entity_id -> {"text": String, "ttl": float}

var _hover_tile: Vector2i = Vector2i(-1, -1)
var _click_marker_tile: Vector2i = Vector2i(-1, -1)
var _click_marker_timer: float = 0.0

@onready var camera: Camera2D = $Camera2D


func load_world_init(payload: Dictionary) -> void:
	self_entity_id = str(payload.get("self_entity_id", ""))
	map_width = int(payload.get("width", 0))
	map_height = int(payload.get("height", 0))
	tick_duration_sec = maxf(0.05, float(payload.get("tick_duration_ms", 600)) / 1000.0)
	terrain_rows = payload.get("terrain_rows", [])
	security_zones = payload.get("security_zones", [])

	var world_time: Dictionary = payload.get("world_time", {})
	_day_phase = str(world_time.get("phase", "day"))

	objects_by_coord.clear()
	objects_by_id.clear()
	objects_list = payload.get("objects", [])
	for obj in objects_list:
		var key := Vector2i(int(obj["x"]), int(obj["y"]))
		objects_by_coord[key] = obj
		objects_by_id[str(obj["id"])] = obj

	loot_list = payload.get("ground_loot", [])
	_apply_entities(payload.get("entities", []), true)
	_snap_camera_to_self()
	queue_redraw()


func apply_tick_delta(payload: Dictionary) -> void:
	var world_time: Dictionary = payload.get("world_time", {})
	_day_phase = str(world_time.get("phase", "day"))
	_tick_elapsed = 0.0

	for delta_obj in payload.get("object_states", []):
		var oid := str(delta_obj["id"])
		if objects_by_id.has(oid):
			var obj: Dictionary = objects_by_id[oid]
			obj["available"] = bool(delta_obj["available"])
			obj["name"] = str(delta_obj["name"])

	loot_list = payload.get("ground_loot", [])
	_apply_entities(payload.get("entities", []), false)
	queue_redraw()


func _apply_entities(entity_list: Array, snap: bool) -> void:
	var seen: Dictionary = {}
	for raw_ent in entity_list:
		var ent_id := str(raw_ent["id"])
		seen[ent_id] = true
		var prev_pos := Vector2(float(raw_ent["prev_x"]), float(raw_ent["prev_y"]))
		var cur_pos := Vector2(float(raw_ent["x"]), float(raw_ent["y"]))
		if snap or prev_pos.distance_to(cur_pos) > 3.0:
			prev_pos = cur_pos
		entities_by_id[ent_id] = {
			"id": ent_id,
			"name": str(raw_ent.get("name", "Inhabitant")),
			"visual_role": str(raw_ent.get("visual_role", "inhabitant")),
			"color": raw_ent.get("color", null),
			"combat_capable": bool(raw_ent.get("combat_capable", true)),
			"x": int(raw_ent["x"]),
			"y": int(raw_ent["y"]),
			"prev_pos": prev_pos,
			"cur_pos": cur_pos,
			"facing": str(raw_ent.get("facing", "s")),
			"hp": int(raw_ent.get("hp", 10)),
			"max_hp": int(raw_ent.get("max_hp", 10)),
			"in_combat": bool(raw_ent.get("in_combat", false)),
			"is_outlaw": bool(raw_ent.get("is_outlaw", false)),
			"activity": str(raw_ent.get("activity", "idle")),
			"path_remaining": raw_ent.get("path_remaining", []),
		}

	for existing_id in entities_by_id.keys():
		if not seen.has(existing_id):
			entities_by_id.erase(existing_id)


func _snap_camera_to_self() -> void:
	if entities_by_id.has(self_entity_id):
		var ent: Dictionary = entities_by_id[self_entity_id]
		var tile_pos: Vector2 = ent["cur_pos"]
		camera.position = (tile_pos + Vector2(0.5, 0.5)) * TILE_SIZE


func show_speech_bubble(entity_id: String, text: String) -> void:
	if entity_id == "" or text == "":
		return
	var clipped := text if text.length() <= 56 else (text.substr(0, 53) + "...")
	_speech_bubbles[entity_id] = {"text": clipped, "ttl": 5.5}


func _process(delta: float) -> void:
	_anim_time += delta
	_tick_elapsed = minf(_tick_elapsed + delta, tick_duration_sec)
	if _click_marker_timer > 0.0:
		_click_marker_timer = maxf(0.0, _click_marker_timer - delta)

	for bid in _speech_bubbles.keys():
		var b: Dictionary = _speech_bubbles[bid]
		b["ttl"] = float(b["ttl"]) - delta
		if float(b["ttl"]) <= 0.0:
			_speech_bubbles.erase(bid)

	if entities_by_id.has(self_entity_id):
		var t := clampf(_tick_elapsed / tick_duration_sec, 0.0, 1.0)
		var ent: Dictionary = entities_by_id[self_entity_id]
		var interp: Vector2 = ent["prev_pos"].lerp(ent["cur_pos"], t)
		camera.position = (interp + Vector2(0.5, 0.5)) * TILE_SIZE

	queue_redraw()


func _unhandled_input(event: InputEvent) -> void:
	if map_width <= 0 or map_height <= 0:
		return

	if event is InputEventKey and event.pressed and not event.echo:
		if event.keycode == KEY_S or event.keycode == KEY_ESCAPE:
			stop_requested.emit()
			return
		if event.keycode == KEY_F:
			flee_requested.emit()
			return
		if event.keycode == KEY_R:
			rest_requested.emit()
			return

	if event is InputEventMouseMotion:
		_update_hover()
		return

	if event is InputEventMouseButton and event.pressed:
		if event.button_index == MOUSE_BUTTON_WHEEL_UP:
			var z := clampf(camera.zoom.x * 1.12, 0.65, 2.2)
			camera.zoom = Vector2(z, z)
			return
		if event.button_index == MOUSE_BUTTON_WHEEL_DOWN:
			var z := clampf(camera.zoom.x / 1.12, 0.65, 2.2)
			camera.zoom = Vector2(z, z)
			return

		var tile := _mouse_to_tile()
		if not _in_bounds(tile):
			return

		var ent := _find_other_entity_at(tile)
		var loot := _find_loot_at(tile)
		var obj: Dictionary = objects_by_coord.get(tile, {})

		if event.button_index == MOUSE_BUTTON_LEFT:
			_click_marker_tile = tile
			_click_marker_timer = 0.55
			if not ent.is_empty() and bool(ent.get("combat_capable", false)):
				entity_left_clicked.emit(ent)
			elif not loot.is_empty():
				loot_left_clicked.emit(loot)
			else:
				tile_left_clicked.emit(tile, obj)
		elif event.button_index == MOUSE_BUTTON_RIGHT:
			tile_right_clicked.emit(tile, obj, ent, loot)


func _mouse_to_tile() -> Vector2i:
	var world_pos := get_global_mouse_position()
	return Vector2i(int(floor(world_pos.x / TILE_SIZE)), int(floor(world_pos.y / TILE_SIZE)))


func _in_bounds(tile: Vector2i) -> bool:
	return tile.x >= 0 and tile.x < map_width and tile.y >= 0 and tile.y < map_height


func _find_other_entity_at(tile: Vector2i) -> Dictionary:
	for ent in entities_by_id.values():
		if str(ent["id"]) == self_entity_id:
			continue
		if int(ent["x"]) == tile.x and int(ent["y"]) == tile.y:
			return ent
	return {}


func _find_loot_at(tile: Vector2i) -> Dictionary:
	for loot in loot_list:
		if int(loot["x"]) == tile.x and int(loot["y"]) == tile.y:
			return loot
	return {}


func _update_hover() -> void:
	var tile := _mouse_to_tile()
	if not _in_bounds(tile):
		_hover_tile = Vector2i(-1, -1)
		hover_changed.emit("")
		return
	_hover_tile = tile
	var ent := _find_other_entity_at(tile)
	if not ent.is_empty():
		var action_txt := "Attack" if bool(ent.get("combat_capable", false)) else "Inspect"
		hover_changed.emit("%s: %s (%d/%d HP)  |  Right-click: Inspect" % [
			action_txt, str(ent["name"]), int(ent["hp"]), int(ent["max_hp"])
		])
		return
	var loot := _find_loot_at(tile)
	if not loot.is_empty():
		hover_changed.emit("Take: %s x%d  |  Right-click: Inspect" % [
			str(loot["name"]), int(loot["quantity"])
		])
		return
	if objects_by_coord.has(tile):
		var obj: Dictionary = objects_by_coord[tile]
		var verb := "Gather" if obj.get("resource_skill") != null and bool(obj.get("available", true)) else "Interact"
		hover_changed.emit("%s: %s  |  Right-click: Inspect" % [verb, str(obj["name"])])
		return
	hover_changed.emit("Walk here (%d, %d)" % [tile.x, tile.y])


func _draw() -> void:
	if map_width <= 0 or map_height <= 0:
		return

	# 1. Terrain tiles
	for y in range(map_height):
		var row: String = str(terrain_rows[y])
		for x in range(map_width):
			var ch := row[x]
			var rect := Rect2(x * TILE_SIZE, y * TILE_SIZE, TILE_SIZE, TILE_SIZE)
			draw_rect(rect, _tile_color(ch, x, y), true)

			if ch == "~":
				var wave := sin(_anim_time * 2.2 + float(x) * 0.7 + float(y) * 0.5) * 3.0
				draw_line(
					Vector2(rect.position.x + 6.0, rect.position.y + TILE_SIZE * 0.5 + wave),
					Vector2(rect.end.x - 6.0, rect.position.y + TILE_SIZE * 0.5 + wave),
					Color(0.55, 0.80, 0.98, 0.35),
					1.5
				)
			elif ch == "#":
				draw_rect(Rect2(rect.position.x + 2, rect.position.y + 2, TILE_SIZE - 4, TILE_SIZE - 4), Color(0.26, 0.28, 0.33), false, 2.0)
			elif ch == "c":
				draw_rect(rect, Color(0, 0, 0, 0.14), false, 1.0)
			elif ch == "b":
				draw_line(Vector2(rect.position.x, rect.position.y + 10), Vector2(rect.end.x, rect.position.y + 10), Color(0.35, 0.22, 0.12, 0.5), 1.5)
				draw_line(Vector2(rect.position.x, rect.position.y + 26), Vector2(rect.end.x, rect.position.y + 26), Color(0.35, 0.22, 0.12, 0.5), 1.5)
			else:
				draw_rect(rect, Color(0, 0, 0, 0.06), false, 1.0)

	# 1b. Subtle golden sanctuary trim on bank_safe floor
	for zone in security_zones:
		if str(zone.get("level", "")) == "bank_safe":
			var zrect := Rect2(
				int(zone["x_min"]) * TILE_SIZE,
				int(zone["y_min"]) * TILE_SIZE,
				(int(zone["x_max"]) - int(zone["x_min"]) + 1) * TILE_SIZE,
				(int(zone["y_max"]) - int(zone["y_min"]) + 1) * TILE_SIZE
			)
			draw_rect(zrect, Color(0.98, 0.82, 0.28, 0.08), true)
			draw_rect(zrect, Color(0.98, 0.82, 0.28, 0.45), false, 2.0)

	# 2. World objects (active or depleted)
	for obj in objects_list:
		_draw_world_object(obj)

	# 3. Ground loot sparkles
	var font := ThemeDB.fallback_font
	for loot in loot_list:
		var lc := Vector2((int(loot["x"]) + 0.5) * TILE_SIZE, (int(loot["y"]) + 0.5) * TILE_SIZE)
		var pulse := 1.0 + sin(_anim_time * 4.0) * 0.18
		var col := Color(0.20, 0.88, 0.96) if bool(loot.get("is_public", true)) else Color(0.98, 0.76, 0.22)
		var pts := PackedVector2Array([
			lc + Vector2(0, -7.0 * pulse),
			lc + Vector2(7.0 * pulse, 0),
			lc + Vector2(0, 7.0 * pulse),
			lc + Vector2(-7.0 * pulse, 0),
		])
		draw_colored_polygon(pts, col)
		draw_polyline(pts, Color(1, 1, 1, 0.85), 1.2, true)

	# 4. Player path preview & click ripple
	if entities_by_id.has(self_entity_id):
		var me: Dictionary = entities_by_id[self_entity_id]
		var path_rem: Array = me["path_remaining"]
		if path_rem.size() > 0:
			var t := clampf(_tick_elapsed / tick_duration_sec, 0.0, 1.0)
			var cur_world: Vector2 = (me["prev_pos"].lerp(me["cur_pos"], t) + Vector2(0.5, 0.5)) * TILE_SIZE
			var prev_pt := cur_world
			for step in path_rem:
				var next_pt := (Vector2(float(step[0]), float(step[1])) + Vector2(0.5, 0.5)) * TILE_SIZE
				draw_line(prev_pt, next_pt, Color(0.95, 0.82, 0.36, 0.55), 2.5)
				prev_pt = next_pt
			draw_circle(prev_pt, 5.0, Color(0.95, 0.82, 0.36, 0.85))

	if _click_marker_timer > 0.0 and _in_bounds(_click_marker_tile):
		var center := (Vector2(_click_marker_tile) + Vector2(0.5, 0.5)) * TILE_SIZE
		var alpha := _click_marker_timer / 0.55
		var radius := (1.0 - alpha) * 16.0 + 4.0
		draw_arc(center, radius, 0.0, TAU, 24, Color(0.98, 0.84, 0.38, alpha), 2.0)

	# 5. Hover highlight
	if _in_bounds(_hover_tile):
		var hrect := Rect2(_hover_tile.x * TILE_SIZE + 1.5, _hover_tile.y * TILE_SIZE + 1.5, TILE_SIZE - 3.0, TILE_SIZE - 3.0)
		draw_rect(hrect, Color(0.98, 0.86, 0.42, 0.85), false, 2.0)

	# 6. Entities & Scripted NPCs
	var interp_t := clampf(_tick_elapsed / tick_duration_sec, 0.0, 1.0)
	for ent in entities_by_id.values():
		var pos: Vector2 = (ent["prev_pos"].lerp(ent["cur_pos"], interp_t) + Vector2(0.5, 0.5)) * TILE_SIZE
		var is_self: bool = (str(ent["id"]) == self_entity_id)
		var role: String = str(ent["visual_role"])
		var in_combat: bool = bool(ent["in_combat"])
		var is_outlaw: bool = bool(ent.get("is_outlaw", false))

		draw_circle(pos + Vector2(0, 6), 11.5, Color(0, 0, 0, 0.34))
		var custom_col = ent.get("color", null)
		var body_color := _role_color(role, is_self)
		if role != "inhabitant" and custom_col != null and str(custom_col) != "":
			body_color = Color.html(str(custom_col))
		var body_radius := 12.5 if role == "inhabitant" else 11.0
		draw_circle(pos, body_radius, body_color)

		var outline_color := Color(0.96, 0.22, 0.22) if is_outlaw else (Color(0.98, 0.48, 0.24) if in_combat else Color(0.96, 0.97, 1.0, 0.88))
		draw_arc(pos, body_radius, 0.0, TAU, 24, outline_color, 2.8 if (in_combat or is_outlaw) else 1.8)

		var facing_vec := _facing_to_vec(str(ent["facing"]))
		draw_circle(pos + facing_vec * 7.0, 2.8, Color(0.98, 0.92, 0.72))

		# HP Bar when damaged or in combat
		var hp := int(ent["hp"])
		var max_hp := maxi(1, int(ent["max_hp"]))
		var label_y := pos.y - 18.0
		if hp < max_hp or in_combat:
			var bw := 28.0
			var bx := pos.x - bw * 0.5
			var by := pos.y - 22.0
			draw_rect(Rect2(bx, by, bw, 4.5), Color(0.55, 0.12, 0.12, 0.95), true)
			draw_rect(Rect2(bx, by, bw * clampf(float(hp) / float(max_hp), 0.0, 1.0), 4.5), Color(0.20, 0.86, 0.38, 0.95), true)
			label_y = pos.y - 26.0

		var label := ("%s [Outlaw]" % str(ent["name"])) if is_outlaw else str(ent["name"])
		var text_size := font.get_string_size(label, HORIZONTAL_ALIGNMENT_CENTER, -1, 12)
		var label_pos := Vector2(pos.x - text_size.x * 0.5, label_y)
		var label_col := Color(1.0, 0.62, 0.62) if is_outlaw else Color(0.98, 0.95, 0.85)
		draw_string(font, label_pos + Vector2(1, 1), label, HORIZONTAL_ALIGNMENT_LEFT, -1, 12, Color(0, 0, 0, 0.85))
		draw_string(font, label_pos, label, HORIZONTAL_ALIGNMENT_LEFT, -1, 12, label_col)

		var eid_key := str(ent["id"])
		if _speech_bubbles.has(eid_key):
			var btxt := str(_speech_bubbles[eid_key]["text"])
			var bsize := font.get_string_size(btxt, HORIZONTAL_ALIGNMENT_CENTER, -1, 11)
			var bw := bsize.x + 12.0
			var bh := 18.0
			var brect := Rect2(pos.x - bw * 0.5, label_y - 30.0, bw, bh)
			draw_rect(brect, Color(0.08, 0.10, 0.14, 0.90), true)
			draw_rect(brect, Color(0.92, 0.74, 0.32, 0.90), false, 1.2)
			draw_string(font, Vector2(brect.position.x + 6.0, brect.position.y + 13.0), btxt, HORIZONTAL_ALIGNMENT_LEFT, -1, 11, Color(0.99, 0.95, 0.78))

	# 7. Subtle day/night ambient tint
	var world_rect := Rect2(0, 0, map_width * TILE_SIZE, map_height * TILE_SIZE)
	if _day_phase == "night":
		draw_rect(world_rect, Color(0.05, 0.09, 0.22, 0.34), true)
	elif _day_phase == "dusk" or _day_phase == "dawn":
		draw_rect(world_rect, Color(0.45, 0.22, 0.08, 0.14), true)


func _role_color(role: String, is_self: bool) -> Color:
	match role:
		"inhabitant":
			return Color(0.32, 0.62, 0.96) if is_self else Color(0.34, 0.80, 0.50)
		"cow":
			return Color(0.68, 0.48, 0.30)
		"goblin":
			return Color(0.48, 0.76, 0.20)
		"guard":
			return Color(0.56, 0.62, 0.72)
		"shopkeeper":
			return Color(0.88, 0.60, 0.18)
		_:
			return Color(0.95, 0.45, 0.18)


func _draw_world_object(obj: Dictionary) -> void:
	var tx := int(obj["x"])
	var ty := int(obj["y"])
	var center := Vector2((tx + 0.5) * TILE_SIZE, (ty + 0.5) * TILE_SIZE)
	var kind := str(obj.get("kind", ""))
	var cat := str(obj.get("asset_category", ""))
	var custom_hex := str(obj.get("color", ""))
	var available := bool(obj.get("available", true))

	if not available:
		if kind in ["tree", "oak_tree"] or cat == "tree":
			draw_circle(center + Vector2(0, 4), 8.0, Color(0.42, 0.28, 0.16))
			draw_circle(center + Vector2(0, 3), 5.0, Color(0.62, 0.47, 0.28))
		elif kind in ["copper_rock", "tin_rock"] or cat == "ore":
			draw_circle(center + Vector2(1, 3), 12.0, Color(0.30, 0.31, 0.34))
		elif kind == "fishing_spot" or cat == "fishing":
			draw_arc(center, 6.0, 0.0, TAU, 16, Color(0.45, 0.68, 0.82, 0.35), 1.2)
		return

	match kind:
		"tree":
			draw_circle(center + Vector2(2, 6), 14.0, Color(0, 0, 0, 0.26))
			draw_rect(Rect2(center.x - 4, center.y + 2, 8, 12), Color(0.42, 0.27, 0.15), true)
			draw_circle(center - Vector2(0, 3), 14.0, Color(0.13, 0.38, 0.18))
			draw_circle(center - Vector2(3, 6), 9.0, Color(0.18, 0.48, 0.23))
		"oak_tree":
			draw_circle(center + Vector2(3, 7), 17.0, Color(0, 0, 0, 0.30))
			draw_rect(Rect2(center.x - 5, center.y + 3, 10, 12), Color(0.36, 0.23, 0.12), true)
			draw_circle(center - Vector2(0, 2), 16.5, Color(0.09, 0.30, 0.14))
			draw_circle(center - Vector2(4, 5), 10.5, Color(0.15, 0.42, 0.19))
		"copper_rock":
			draw_circle(center + Vector2(1, 3), 14.0, Color(0.36, 0.36, 0.39))
			draw_circle(center - Vector2(4, 2), 4.5, Color(0.84, 0.47, 0.24))
			draw_circle(center + Vector2(5, 3), 3.8, Color(0.78, 0.43, 0.20))
		"tin_rock":
			draw_circle(center + Vector2(1, 3), 14.0, Color(0.42, 0.44, 0.47))
			draw_circle(center - Vector2(4, 2), 4.5, Color(0.82, 0.87, 0.92))
			draw_circle(center + Vector2(5, 2), 3.5, Color(0.75, 0.81, 0.88))
		"shrine":
			draw_circle(center, 15.0, Color(0.55, 0.44, 0.82, 0.24))
			draw_rect(Rect2(center.x - 12, center.y - 12, 24, 24), Color(0.62, 0.65, 0.72), true)
			draw_circle(center, 7.0, Color(0.72, 0.56, 0.98))
		"bank_chest":
			draw_rect(Rect2(center.x - 12, center.y - 9, 24, 18), Color(0.50, 0.32, 0.16), true)
			draw_rect(Rect2(center.x - 12, center.y - 9, 24, 18), Color(0.92, 0.74, 0.24), false, 2.0)
			draw_rect(Rect2(center.x - 3, center.y - 3, 6, 6), Color(0.96, 0.82, 0.32), true)
		"notice_board":
			draw_rect(Rect2(center.x - 13, center.y - 10, 26, 16), Color(0.42, 0.26, 0.14), true)
			draw_rect(Rect2(center.x - 10, center.y - 7, 20, 10), Color(0.72, 0.56, 0.36), true)
			draw_rect(Rect2(center.x - 8, center.y - 5, 6, 6), Color(0.98, 0.95, 0.84), true)
			draw_rect(Rect2(center.x + 1, center.y - 6, 7, 5), Color(0.96, 0.90, 0.72), true)
			draw_rect(Rect2(center.x - 10, center.y + 6, 4, 8), Color(0.36, 0.22, 0.11), true)
			draw_rect(Rect2(center.x + 6, center.y + 6, 4, 8), Color(0.36, 0.22, 0.11), true)
		"anvil":
			draw_rect(Rect2(center.x - 11, center.y - 6, 22, 12), Color(0.32, 0.36, 0.42), true)
			draw_rect(Rect2(center.x - 6, center.y + 4, 12, 6), Color(0.24, 0.27, 0.31), true)
		"furnace":
			draw_rect(Rect2(center.x - 12, center.y - 12, 24, 24), Color(0.46, 0.28, 0.24), true)
			draw_circle(center + Vector2(0, 3), 6.0, Color(0.98, 0.46, 0.16))
		"lantern":
			if _day_phase == "night" or _day_phase == "dusk" or _day_phase == "dawn":
				draw_circle(center, 36.0, Color(1.0, 0.84, 0.40, 0.16))
			draw_rect(Rect2(center.x - 3, center.y - 10, 6, 20), Color(0.20, 0.22, 0.26), true)
			draw_circle(center - Vector2(0, 8), 5.0, Color(1.0, 0.90, 0.45))
		"signpost":
			draw_rect(Rect2(center.x - 2, center.y - 6, 4, 18), Color(0.44, 0.28, 0.14), true)
			draw_rect(Rect2(center.x - 11, center.y - 10, 22, 8), Color(0.76, 0.58, 0.34), true)
		"fishing_spot":
			var pulse := 8.0 + sin(_anim_time * 3.0 + float(tx)) * 3.0
			draw_arc(center, pulse, 0.0, TAU, 20, Color(0.72, 0.92, 1.0, 0.75), 1.8)
		_:
			var col := Color.html(custom_hex) if custom_hex != "" else Color(0.78, 0.56, 0.28)
			if cat == "tree":
				draw_circle(center + Vector2(2, 6), 15.0, Color(0, 0, 0, 0.26))
				draw_rect(Rect2(center.x - 4, center.y + 2, 8, 12), Color(0.40, 0.25, 0.14), true)
				draw_circle(center - Vector2(0, 3), 15.0, col)
				draw_circle(center - Vector2(3, 6), 9.5, col.lightened(0.16))
			elif cat == "ore":
				draw_circle(center + Vector2(1, 3), 14.0, Color(0.36, 0.37, 0.41))
				draw_circle(center - Vector2(4, 2), 4.5, col)
				draw_circle(center + Vector2(5, 3), 3.8, col.darkened(0.1))
			elif cat == "fishing":
				var pulse_c := 8.0 + sin(_anim_time * 3.0 + float(tx)) * 3.0
				draw_arc(center, pulse_c, 0.0, TAU, 20, col, 1.8)
			else:
				draw_rect(Rect2(center.x - 10, center.y - 10, 20, 20), col, true)


func _tile_color(ch: String, x: int, y: int) -> Color:
	var shade := float((x * 73 + y * 37) % 5 - 2) * 0.012
	match ch:
		".":
			return Color(0.24 + shade, 0.43 + shade, 0.23 + shade)
		"p":
			return Color(0.56 + shade, 0.47 + shade, 0.33 + shade)
		"c":
			return Color(0.49 + shade, 0.52 + shade, 0.56 + shade)
		"f":
			return Color(0.46 + shade, 0.33 + shade, 0.21 + shade)
		"b":
			return Color(0.62 + shade, 0.46 + shade, 0.29 + shade)
		"r":
			return Color(0.36 + shade, 0.38 + shade, 0.40 + shade)
		"~":
			return Color(0.16, 0.38 + shade * 0.6, 0.56)
		"#":
			return Color(0.19, 0.21, 0.25)
		_:
			return Color(0.15, 0.15, 0.18)


func _facing_to_vec(facing: String) -> Vector2:
	match facing:
		"n":
			return Vector2(0, -1)
		"s":
			return Vector2(0, 1)
		"e":
			return Vector2(1, 0)
		"w":
			return Vector2(-1, 0)
		_:
			return Vector2(0, 1)
