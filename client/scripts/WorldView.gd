extends Node2D
class_name WorldView

## Thin 2D top-down renderer and input translator for Inhabitant Mode (Stage 4A).
## Uses 16px tiny pixel-art TileMapLayer chunks with automatic chunk streaming,
## wide WorldBox-style zoom (0.25x - 3.0x), and per-chunk overview sprites when zoomed out.

signal tile_left_clicked(tile: Vector2i, world_object: Dictionary)
signal entity_left_clicked(entity: Dictionary)
signal loot_left_clicked(loot: Dictionary)
signal tile_right_clicked(tile: Vector2i, world_object: Dictionary, entity: Dictionary, loot: Dictionary)
signal hover_changed(text: String)
signal stop_requested()
signal flee_requested()
signal rest_requested()
signal chunks_requested(chunk_coords: Array)

const TILE_SIZE: float = 16.0
const MIN_ZOOM: float = 0.25
const MAX_ZOOM: float = 3.0
const DEFAULT_ZOOM: float = 1.6
const OVERVIEW_ZOOM_THRESHOLD: float = 0.55
const CHUNK_LOAD_RADIUS: int = 2
const CHUNK_UNLOAD_RADIUS: int = 4

const TILE_ATLAS_INDEX: Dictionary = {
	".": 0,
	"p": 1,
	"c": 2,
	"f": 3,
	"b": 4,
	"r": 5,
	"~": 6,
	"#": 7,
}

var map_width: int = 0
var map_height: int = 0
var chunk_size: int = 32
var chunks_x: int = 1
var chunks_y: int = 1
var is_chunked: bool = false

var security_zones: Array = []
var objects_by_coord: Dictionary = {}
var objects_by_id: Dictionary = {}
var objects_by_chunk: Dictionary = {}  # Vector2i(cx, cy) -> Array[String]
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

var _tileset: TileSet = null
var _chunks_root: Node2D = null
var _loaded_chunks: Dictionary = {}     # Vector2i(cx, cy) -> {"layer": TileMapLayer, "overview": Sprite2D, "version": int}
var _requested_chunks: Dictionary = {}  # Vector2i(cx, cy) -> true
var _last_center_chunk: Vector2i = Vector2i(-999, -999)
var _sprite_assets: Dictionary = {}     # kind -> ImageTexture
var _sprite_npcs: Dictionary = {}       # role -> ImageTexture
var _sprite_agent_skins: Array = []     # Array[ImageTexture]

@onready var camera: Camera2D = $Camera2D


func _decode_data_url_texture(data_url: String) -> ImageTexture:
	if not data_url.begins_with("data:image/png;base64,"):
		return null
	var b64 := data_url.substr("data:image/png;base64,".length())
	var raw := Marshalls.base64_to_raw(b64)
	if raw.is_empty():
		return null
	var img := Image.new()
	if img.load_png_from_buffer(raw) != OK:
		return null
	return ImageTexture.create_from_image(img)


func _load_sprite_catalog(cat: Dictionary) -> void:
	_sprite_assets.clear()
	_sprite_npcs.clear()
	_sprite_agent_skins.clear()
	var assets_map: Dictionary = cat.get("assets", {})
	for k in assets_map.keys():
		var tex := _decode_data_url_texture(str(assets_map[k]))
		if tex != null:
			_sprite_assets[str(k).to_lower()] = tex
	var npcs_map: Dictionary = cat.get("npcs", {})
	for k in npcs_map.keys():
		var tex := _decode_data_url_texture(str(npcs_map[k]))
		if tex != null:
			_sprite_npcs[str(k).to_lower()] = tex
	for sk in cat.get("agent_skins", []):
		if typeof(sk) == TYPE_DICTIONARY:
			var tex := _decode_data_url_texture(str(sk.get("data_url", "")))
			if tex != null:
				_sprite_agent_skins.append(tex)


func _ready() -> void:
	texture_filter = CanvasItem.TEXTURE_FILTER_NEAREST
	_chunks_root = Node2D.new()
	_chunks_root.name = "ChunksRoot"
	_chunks_root.z_index = -10
	_chunks_root.texture_filter = CanvasItem.TEXTURE_FILTER_NEAREST
	add_child(_chunks_root)
	_build_tileset()
	if camera != null:
		camera.zoom = Vector2(DEFAULT_ZOOM, DEFAULT_ZOOM)


func _build_tileset() -> void:
	var tex: Texture2D = load("res://assets/tiles/ashbrook_16px.png")
	if tex == null:
		return
	var ts := TileSet.new()
	ts.tile_size = Vector2i(int(TILE_SIZE), int(TILE_SIZE))
	var atlas := TileSetAtlasSource.new()
	atlas.texture = tex
	atlas.texture_region_size = Vector2i(int(TILE_SIZE), int(TILE_SIZE))
	for idx in range(8):
		atlas.create_tile(Vector2i(idx, 0))
	ts.add_source(atlas, 0)
	_tileset = ts


func _clear_all_chunks() -> void:
	for ck in _loaded_chunks.keys():
		var rec: Dictionary = _loaded_chunks[ck]
		var layer: Node = rec.get("layer")
		if layer != null:
			layer.queue_free()
		var ov: Node = rec.get("overview")
		if ov != null:
			ov.queue_free()
	_loaded_chunks.clear()
	_requested_chunks.clear()
	_last_center_chunk = Vector2i(-999, -999)
	objects_by_coord.clear()
	objects_by_id.clear()
	objects_by_chunk.clear()


func load_world_init(payload: Dictionary) -> void:
	_clear_all_chunks()

	self_entity_id = str(payload.get("self_entity_id", ""))
	map_width = int(payload.get("width", 0))
	map_height = int(payload.get("height", 0))
	chunk_size = maxi(1, int(payload.get("chunk_size", 32)))
	chunks_x = maxi(1, int(payload.get("chunks_x", int(ceil(float(map_width) / float(chunk_size))))))
	chunks_y = maxi(1, int(payload.get("chunks_y", int(ceil(float(map_height) / float(chunk_size))))))
	is_chunked = bool(payload.get("chunked", false))
	tick_duration_sec = maxf(0.05, float(payload.get("tick_duration_ms", 600)) / 1000.0)
	security_zones = payload.get("security_zones", [])
	_load_sprite_catalog(payload.get("sprite_catalog", {}))

	var world_time: Dictionary = payload.get("world_time", {})
	_day_phase = str(world_time.get("phase", "day"))

	var init_chunks: Array = payload.get("initial_chunks", [])
	if init_chunks.size() > 0:
		for raw_ck in init_chunks:
			_install_chunk(raw_ck)
	else:
		# Fallback for legacy single-chunk 32x32 terrain_rows
		var rows: Array = payload.get("terrain_rows", [])
		if rows.size() > 0:
			_install_chunk({
				"cx": 0,
				"cy": 0,
				"size": rows.size(),
				"version": 1,
				"terrain_rows": rows,
				"objects": payload.get("objects", []),
			})

	# Ensure any top-level init objects are indexed even if not repeated in chunk payloads
	for obj in payload.get("objects", []):
		_register_object(obj)

	loot_list = payload.get("ground_loot", [])
	_apply_entities(payload.get("entities", []), true)
	_snap_camera_to_self()
	_update_chunk_visibility_mode()
	_refresh_streamed_chunks(true)
	queue_redraw()


func apply_chunk_data(payload: Dictionary) -> void:
	for raw_ck in payload.get("chunks", []):
		_install_chunk(raw_ck)
	_update_chunk_visibility_mode()
	queue_redraw()


func _install_chunk(raw_ck: Dictionary) -> void:
	var cx := int(raw_ck.get("cx", 0))
	var cy := int(raw_ck.get("cy", 0))
	var ck := Vector2i(cx, cy)
	var csize := int(raw_ck.get("size", chunk_size))
	var ver := int(raw_ck.get("version", 1))
	var rows: Array = raw_ck.get("terrain_rows", [])

	_requested_chunks.erase(ck)

	if _loaded_chunks.has(ck):
		var old_rec: Dictionary = _loaded_chunks[ck]
		if old_rec.get("layer") != null:
			old_rec["layer"].queue_free()
		if old_rec.get("overview") != null:
			old_rec["overview"].queue_free()
		_loaded_chunks.erase(ck)
		_unregister_chunk_objects(ck)

	var layer: TileMapLayer = null
	if _tileset != null:
		layer = TileMapLayer.new()
		layer.name = "Chunk_%d_%d" % [cx, cy]
		layer.tile_set = _tileset
		layer.texture_filter = CanvasItem.TEXTURE_FILTER_NEAREST
		layer.position = Vector2(float(cx * chunk_size) * TILE_SIZE, float(cy * chunk_size) * TILE_SIZE)
		for ly in range(rows.size()):
			var row_str: String = str(rows[ly])
			for lx in range(row_str.length()):
				var ch := row_str[lx]
				var atlas_x: int = int(TILE_ATLAS_INDEX.get(ch, 0))
				layer.set_cell(Vector2i(lx, ly), 0, Vector2i(atlas_x, 0))
		_chunks_root.add_child(layer)

	# Pre-rendered 32x32 pixel overview sprite for ultra-fast zoomed-out WorldBox view
	var img := Image.create(csize, csize, false, Image.FORMAT_RGBA8)
	for ly in range(mini(csize, rows.size())):
		var row_str: String = str(rows[ly])
		for lx in range(mini(csize, row_str.length())):
			var ch := row_str[lx]
			img.set_pixel(lx, ly, _tile_color(ch, cx * chunk_size + lx, cy * chunk_size + ly))
	var ov_tex := ImageTexture.create_from_image(img)
	var ov_sprite := Sprite2D.new()
	ov_sprite.name = "Overview_%d_%d" % [cx, cy]
	ov_sprite.texture = ov_tex
	ov_sprite.centered = false
	ov_sprite.texture_filter = CanvasItem.TEXTURE_FILTER_NEAREST
	ov_sprite.position = Vector2(float(cx * chunk_size) * TILE_SIZE, float(cy * chunk_size) * TILE_SIZE)
	ov_sprite.scale = Vector2(TILE_SIZE, TILE_SIZE)
	ov_sprite.visible = (layer == null)
	_chunks_root.add_child(ov_sprite)

	_loaded_chunks[ck] = {
		"layer": layer,
		"overview": ov_sprite,
		"version": ver,
	}

	var id_list: Array = []
	for obj in raw_ck.get("objects", []):
		_register_object(obj)
		id_list.append(str(obj["id"]))
	objects_by_chunk[ck] = id_list


func _register_object(obj: Dictionary) -> void:
	var oid := str(obj["id"])
	var ox := int(obj["x"])
	var oy := int(obj["y"])
	var ow := maxi(1, int(obj.get("width", 1)))
	var oh := maxi(1, int(obj.get("height", 1)))
	objects_by_id[oid] = obj
	for dy in range(oh):
		for dx in range(ow):
			objects_by_coord[Vector2i(ox + dx, oy + dy)] = obj


func _unregister_chunk_objects(ck: Vector2i) -> void:
	if not objects_by_chunk.has(ck):
		return
	var id_list: Array = objects_by_chunk[ck]
	for oid in id_list:
		if objects_by_id.has(oid):
			var obj: Dictionary = objects_by_id[oid]
			var ox := int(obj["x"])
			var oy := int(obj["y"])
			var ow := maxi(1, int(obj.get("width", 1)))
			var oh := maxi(1, int(obj.get("height", 1)))
			for dy in range(oh):
				for dx in range(ow):
					var tk := Vector2i(ox + dx, oy + dy)
					if objects_by_coord.get(tk) == obj:
						objects_by_coord.erase(tk)
			objects_by_id.erase(oid)
	objects_by_chunk.erase(ck)


func _update_chunk_visibility_mode() -> void:
	var use_overview: bool = (camera != null and camera.zoom.x < OVERVIEW_ZOOM_THRESHOLD)
	for rec in _loaded_chunks.values():
		var layer: TileMapLayer = rec.get("layer")
		var ov: Sprite2D = rec.get("overview")
		if layer != null:
			layer.visible = not use_overview
		if ov != null:
			ov.visible = use_overview or (layer == null)


func _refresh_streamed_chunks(force: bool = false) -> void:
	if not is_chunked or camera == null:
		return
	var center_tile := Vector2i(
		int(floor(camera.position.x / TILE_SIZE)),
		int(floor(camera.position.y / TILE_SIZE))
	)
	var center_ck := Vector2i(center_tile.x / chunk_size, center_tile.y / chunk_size)
	if not force and center_ck == _last_center_chunk:
		return
	_last_center_chunk = center_ck

	var load_rad := CHUNK_LOAD_RADIUS
	if camera.zoom.x < OVERVIEW_ZOOM_THRESHOLD:
		load_rad = 3

	var missing: Array = []
	for cy in range(maxi(0, center_ck.y - load_rad), mini(chunks_y, center_ck.y + load_rad + 1)):
		for cx in range(maxi(0, center_ck.x - load_rad), mini(chunks_x, center_ck.x + load_rad + 1)):
			var ck := Vector2i(cx, cy)
			if not _loaded_chunks.has(ck) and not _requested_chunks.has(ck):
				_requested_chunks[ck] = true
				missing.append([cx, cy])

	if missing.size() > 0:
		chunks_requested.emit(missing)

	# Unload distant chunks to keep memory flat on massive worlds
	var unload_rad := maxi(CHUNK_UNLOAD_RADIUS, load_rad + 2)
	for ck in _loaded_chunks.keys():
		if maxi(absi(ck.x - center_ck.x), absi(ck.y - center_ck.y)) > unload_rad:
			var rec: Dictionary = _loaded_chunks[ck]
			if rec.get("layer") != null:
				rec["layer"].queue_free()
			if rec.get("overview") != null:
				rec["overview"].queue_free()
			_loaded_chunks.erase(ck)
			_unregister_chunk_objects(ck)


func apply_tick_delta(payload: Dictionary) -> void:
	var world_time: Dictionary = payload.get("world_time", {})
	_day_phase = str(world_time.get("phase", "day"))
	_tick_elapsed = 0.0

	for delta_obj in payload.get("object_states", []):
		var oid := str(delta_obj["id"])
		if bool(delta_obj.get("removed", false)):
			if objects_by_id.has(oid):
				var rem: Dictionary = objects_by_id[oid]
				var rx := int(rem["x"])
				var ry := int(rem["y"])
				var rw := maxi(1, int(rem.get("width", 1)))
				var rh := maxi(1, int(rem.get("height", 1)))
				for dy in range(rh):
					for dx in range(rw):
						var tk := Vector2i(rx + dx, ry + dy)
						if objects_by_coord.get(tk) == rem:
							objects_by_coord.erase(tk)
				objects_by_id.erase(oid)
			continue
		if objects_by_id.has(oid):
			var obj: Dictionary = objects_by_id[oid]
			obj["available"] = bool(delta_obj["available"])
			obj["name"] = str(delta_obj["name"])
			if delta_obj.get("planted_stage") != null:
				obj["planted_stage"] = str(delta_obj["planted_stage"])
			if delta_obj.get("structure_state") != null:
				obj["structure_state"] = str(delta_obj["structure_state"])
			if delta_obj.get("structure_hp") != null:
				obj["structure_hp"] = int(delta_obj["structure_hp"])

	loot_list = payload.get("ground_loot", [])
	_apply_entities(payload.get("entities", []), false)
	_refresh_streamed_chunks(false)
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
			var z := clampf(camera.zoom.x * 1.15, MIN_ZOOM, MAX_ZOOM)
			camera.zoom = Vector2(z, z)
			_update_chunk_visibility_mode()
			_refresh_streamed_chunks(true)
			return
		if event.button_index == MOUSE_BUTTON_WHEEL_DOWN:
			var z := clampf(camera.zoom.x / 1.15, MIN_ZOOM, MAX_ZOOM)
			camera.zoom = Vector2(z, z)
			_update_chunk_visibility_mode()
			_refresh_streamed_chunks(true)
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


func _visible_world_rect() -> Rect2:
	var vp := get_viewport_rect().size
	var zoom_val := maxf(0.1, camera.zoom.x) if camera != null else 1.0
	var half := (vp / zoom_val) * 0.55
	var center := camera.position if camera != null else Vector2.ZERO
	return Rect2(center - half, half * 2.0)


func _draw() -> void:
	if map_width <= 0 or map_height <= 0:
		return

	var vis_rect := _visible_world_rect()
	var zoomed_out := (camera != null and camera.zoom.x < OVERVIEW_ZOOM_THRESHOLD)

	# 1. Subtle golden sanctuary trim on bank_safe floor
	for zone in security_zones:
		if str(zone.get("level", "")) == "bank_safe":
			var zrect := Rect2(
				int(zone["x_min"]) * TILE_SIZE,
				int(zone["y_min"]) * TILE_SIZE,
				(int(zone["x_max"]) - int(zone["x_min"]) + 1) * TILE_SIZE,
				(int(zone["y_max"]) - int(zone["y_min"]) + 1) * TILE_SIZE
			)
			if vis_rect.intersects(zrect):
				draw_rect(zrect, Color(0.98, 0.82, 0.28, 0.10), true)
				draw_rect(zrect, Color(0.98, 0.82, 0.28, 0.50), false, 1.0)

	# 2. World objects (viewport-culled)
	for obj in objects_by_id.values():
		var ox := int(obj["x"]) * TILE_SIZE
		var oy := int(obj["y"]) * TILE_SIZE
		if not vis_rect.has_point(Vector2(ox, oy)):
			continue
		_draw_world_object(obj)

	# 3. Ground loot sparkles
	var font := ThemeDB.fallback_font
	for loot in loot_list:
		var lc := Vector2((int(loot["x"]) + 0.5) * TILE_SIZE, (int(loot["y"]) + 0.5) * TILE_SIZE)
		if not vis_rect.has_point(lc):
			continue
		var pulse := 1.0 + sin(_anim_time * 4.0) * 0.18
		var col := Color(0.20, 0.88, 0.96) if bool(loot.get("is_public", true)) else Color(0.98, 0.76, 0.22)
		var r := 3.5 * pulse
		var pts := PackedVector2Array([
			lc + Vector2(0, -r),
			lc + Vector2(r, 0),
			lc + Vector2(0, r),
			lc + Vector2(-r, 0),
		])
		draw_colored_polygon(pts, col)
		draw_polyline(pts, Color(1, 1, 1, 0.85), 0.8, true)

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
				draw_line(prev_pt, next_pt, Color(0.95, 0.82, 0.36, 0.65), 1.4)
				prev_pt = next_pt
			draw_circle(prev_pt, 2.5, Color(0.95, 0.82, 0.36, 0.90))

	if _click_marker_timer > 0.0 and _in_bounds(_click_marker_tile):
		var center := (Vector2(_click_marker_tile) + Vector2(0.5, 0.5)) * TILE_SIZE
		var alpha := _click_marker_timer / 0.55
		var radius := (1.0 - alpha) * 7.0 + 2.0
		draw_arc(center, radius, 0.0, TAU, 16, Color(0.98, 0.84, 0.38, alpha), 1.2)

	# 5. Hover highlight
	if _in_bounds(_hover_tile):
		var hrect := Rect2(_hover_tile.x * TILE_SIZE + 0.5, _hover_tile.y * TILE_SIZE + 0.5, TILE_SIZE - 1.0, TILE_SIZE - 1.0)
		draw_rect(hrect, Color(0.98, 0.86, 0.42, 0.85), false, 1.0)

	# 6. Entities & Scripted NPCs
	var interp_t := clampf(_tick_elapsed / tick_duration_sec, 0.0, 1.0)
	for ent in entities_by_id.values():
		var pos: Vector2 = (ent["prev_pos"].lerp(ent["cur_pos"], interp_t) + Vector2(0.5, 0.5)) * TILE_SIZE
		if not vis_rect.has_point(pos):
			continue
		var is_self: bool = (str(ent["id"]) == self_entity_id)
		var role: String = str(ent["visual_role"])
		var in_combat: bool = bool(ent["in_combat"])
		var is_outlaw: bool = bool(ent.get("is_outlaw", false))

		draw_circle(pos + Vector2(0, 2.5), 5.0, Color(0, 0, 0, 0.34))
		var ent_tex: ImageTexture = null
		if role == "inhabitant":
			if _sprite_agent_skins.size() > 0:
				var skin_idx := absi(str(ent["id"]).hash()) % _sprite_agent_skins.size()
				ent_tex = _sprite_agent_skins[skin_idx]
		elif _sprite_npcs.has(role.to_lower()):
			ent_tex = _sprite_npcs[role.to_lower()]

		if ent_tex != null:
			var srect := Rect2(pos.x - TILE_SIZE * 0.55, pos.y - TILE_SIZE * 0.55, TILE_SIZE * 1.1, TILE_SIZE * 1.1)
			draw_texture_rect(ent_tex, srect, false)
			if is_outlaw or in_combat:
				draw_rect(srect, Color(0.96, 0.22, 0.22) if is_outlaw else Color(0.98, 0.48, 0.24), false, 1.2)
		else:
			var custom_col = ent.get("color", null)
			var body_color := _role_color(role, is_self)
			if role != "inhabitant" and custom_col != null and str(custom_col) != "":
				body_color = Color.html(str(custom_col))
			var body_radius := 5.4 if role == "inhabitant" else 4.8
			draw_circle(pos, body_radius, body_color)

			var outline_color := Color(0.96, 0.22, 0.22) if is_outlaw else (Color(0.98, 0.48, 0.24) if in_combat else Color(0.96, 0.97, 1.0, 0.88))
			draw_arc(pos, body_radius, 0.0, TAU, 16, outline_color, 1.4 if (in_combat or is_outlaw) else 0.9)

			var facing_vec := _facing_to_vec(str(ent["facing"]))
			draw_circle(pos + facing_vec * 3.0, 1.2, Color(0.98, 0.92, 0.72))

		if zoomed_out:
			continue

		# HP Bar when damaged or in combat
		var hp := int(ent["hp"])
		var max_hp := maxi(1, int(ent["max_hp"]))
		var label_y := pos.y - 8.0
		if hp < max_hp or in_combat:
			var bw := 14.0
			var bx := pos.x - bw * 0.5
			var by := pos.y - 10.5
			draw_rect(Rect2(bx, by, bw, 2.5), Color(0.55, 0.12, 0.12, 0.95), true)
			draw_rect(Rect2(bx, by, bw * clampf(float(hp) / float(max_hp), 0.0, 1.0), 2.5), Color(0.20, 0.86, 0.38, 0.95), true)
			label_y = pos.y - 12.0

		var label := ("%s [Outlaw]" % str(ent["name"])) if is_outlaw else str(ent["name"])
		var font_sz := 7
		var text_size := font.get_string_size(label, HORIZONTAL_ALIGNMENT_CENTER, -1, font_sz)
		var label_pos := Vector2(pos.x - text_size.x * 0.5, label_y)
		var label_col := Color(1.0, 0.62, 0.62) if is_outlaw else Color(0.98, 0.95, 0.85)
		draw_string(font, label_pos + Vector2(0.5, 0.5), label, HORIZONTAL_ALIGNMENT_LEFT, -1, font_sz, Color(0, 0, 0, 0.85))
		draw_string(font, label_pos, label, HORIZONTAL_ALIGNMENT_LEFT, -1, font_sz, label_col)

		var eid_key := str(ent["id"])
		if _speech_bubbles.has(eid_key):
			var btxt := str(_speech_bubbles[eid_key]["text"])
			var bsize := font.get_string_size(btxt, HORIZONTAL_ALIGNMENT_CENTER, -1, 7)
			var bw := bsize.x + 6.0
			var bh := 11.0
			var brect := Rect2(pos.x - bw * 0.5, label_y - 16.0, bw, bh)
			draw_rect(brect, Color(0.08, 0.10, 0.14, 0.90), true)
			draw_rect(brect, Color(0.92, 0.74, 0.32, 0.90), false, 0.8)
			draw_string(font, Vector2(brect.position.x + 3.0, brect.position.y + 8.0), btxt, HORIZONTAL_ALIGNMENT_LEFT, -1, 7, Color(0.99, 0.95, 0.78))

	# 7. Subtle day/night ambient tint over visible area
	var world_rect := Rect2(0, 0, map_width * TILE_SIZE, map_height * TILE_SIZE).intersection(vis_rect)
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
	var ow := maxi(1, int(obj.get("width", 1)))
	var oh := maxi(1, int(obj.get("height", 1)))
	var center := Vector2((tx + ow * 0.5) * TILE_SIZE, (ty + oh * 0.5) * TILE_SIZE)
	var kind := str(obj.get("kind", ""))
	var cat := str(obj.get("asset_category", ""))
	var custom_hex := str(obj.get("color", ""))
	var available := bool(obj.get("available", true))
	var planted_stage := str(obj.get("planted_stage", "")) if obj.get("planted_stage") != null else ""
	var struct_state := str(obj.get("structure_state", "")) if obj.get("structure_state") != null else ""

	if struct_state == "site":
		var srect := Rect2(tx * TILE_SIZE + 1.0, ty * TILE_SIZE + 1.0, ow * TILE_SIZE - 2.0, oh * TILE_SIZE - 2.0)
		draw_rect(srect, Color(0.76, 0.54, 0.24, 0.28), true)
		draw_rect(srect, Color(0.88, 0.68, 0.30, 0.90), false, 1.2)
		draw_line(srect.position, srect.position + srect.size, Color(0.88, 0.68, 0.30, 0.55), 0.9)
		var wd := float(obj.get("work_done", 0))
		var wr := maxf(1.0, float(obj.get("work_required", 1)))
		var prog := clampf(wd / wr, 0.0, 1.0)
		var bar_w := srect.size.x - 2.0
		draw_rect(Rect2(srect.position.x + 1.0, srect.position.y + srect.size.y - 3.5, bar_w, 2.5), Color(0.1, 0.1, 0.12, 0.8), true)
		draw_rect(Rect2(srect.position.x + 1.0, srect.position.y + srect.size.y - 3.5, bar_w * prog, 2.5), Color(0.95, 0.72, 0.20), true)
		return

	if struct_state == "complete":
		var crect := Rect2(tx * TILE_SIZE + 0.5, ty * TILE_SIZE + 0.5, ow * TILE_SIZE - 1.0, oh * TILE_SIZE - 1.0)
		if _sprite_assets.has(kind.to_lower()):
			draw_texture_rect(_sprite_assets[kind.to_lower()], crect, false)
		else:
			var base_col := Color(custom_hex) if custom_hex.begins_with("#") else Color(0.62, 0.42, 0.18)
			draw_rect(crect, base_col.darkened(0.25), true)
			var roof := Rect2(crect.position + Vector2(1.5, 1.5), crect.size - Vector2(3.0, 3.0))
			draw_rect(roof, base_col, true)
			draw_rect(crect, base_col.lightened(0.25), false, 1.0)
		var shp := int(obj.get("structure_hp", 0))
		var smax := int(obj.get("structure_max_hp", 0))
		if smax > 0 and shp < smax:
			var hp_ratio := clampf(float(shp) / float(smax), 0.0, 1.0)
			draw_rect(Rect2(crect.position.x + 1.0, crect.position.y - 3.0, crect.size.x - 2.0, 2.0), Color(0.1, 0.1, 0.12, 0.8), true)
			draw_rect(Rect2(crect.position.x + 1.0, crect.position.y - 3.0, (crect.size.x - 2.0) * hp_ratio, 2.0), Color(0.30, 0.85, 0.42), true)
		var sname := str(obj.get("settlement_name", "")) if obj.get("settlement_name") != null else ""
		if sname != "":
			var font := ThemeDB.fallback_font
			draw_string(font, Vector2(crect.position.x, crect.position.y - 5.0), sname, HORIZONTAL_ALIGNMENT_LEFT, -1, 9, Color(0.99, 0.90, 0.54))
		return

	if planted_stage in ["seedling", "sapling", "young"]:
		if planted_stage == "seedling":
			draw_circle(center + Vector2(0, 1.5), 2.2, Color(0.36, 0.25, 0.14))
			draw_circle(center - Vector2(0, 0.5), 2.0, Color(0.45, 0.86, 0.32))
		elif planted_stage == "sapling":
			draw_rect(Rect2(center.x - 1.0, center.y + 0.5, 2.0, 3.2), Color(0.42, 0.27, 0.15), true)
			draw_circle(center - Vector2(0, 0.8), 3.4, Color(0.28, 0.72, 0.26))
		else:
			draw_rect(Rect2(center.x - 1.3, center.y + 0.8, 2.6, 4.0), Color(0.40, 0.26, 0.14), true)
			draw_circle(center - Vector2(0, 1.0), 4.6, Color(0.18, 0.56, 0.22))
		return

	if not available:
		if kind in ["tree", "oak_tree"] or cat == "tree":
			draw_circle(center + Vector2(0, 1.5), 3.2, Color(0.42, 0.28, 0.16))
			draw_circle(center + Vector2(0, 1.2), 2.0, Color(0.62, 0.47, 0.28))
		elif kind in ["copper_rock", "tin_rock"] or cat == "ore":
			draw_circle(center + Vector2(0.5, 1.2), 4.8, Color(0.30, 0.31, 0.34))
		elif kind == "fishing_spot" or cat == "fishing":
			draw_arc(center, 2.5, 0.0, TAU, 12, Color(0.45, 0.68, 0.82, 0.35), 0.8)
		return

	if _sprite_assets.has(kind.to_lower()):
		var orect := Rect2(tx * TILE_SIZE, ty * TILE_SIZE, ow * TILE_SIZE, oh * TILE_SIZE)
		draw_texture_rect(_sprite_assets[kind.to_lower()], orect, false)
		return

	match kind:
		"tree":
			draw_circle(center + Vector2(1, 2.5), 5.6, Color(0, 0, 0, 0.26))
			draw_rect(Rect2(center.x - 1.6, center.y + 0.8, 3.2, 4.8), Color(0.42, 0.27, 0.15), true)
			draw_circle(center - Vector2(0, 1.2), 5.6, Color(0.13, 0.38, 0.18))
			draw_circle(center - Vector2(1.2, 2.4), 3.6, Color(0.18, 0.48, 0.23))
		"oak_tree":
			draw_circle(center + Vector2(1.2, 2.8), 6.8, Color(0, 0, 0, 0.30))
			draw_rect(Rect2(center.x - 2.0, center.y + 1.2, 4.0, 4.8), Color(0.36, 0.23, 0.12), true)
			draw_circle(center - Vector2(0, 0.8), 6.6, Color(0.09, 0.30, 0.14))
			draw_circle(center - Vector2(1.6, 2.0), 4.2, Color(0.15, 0.42, 0.19))
		"copper_rock":
			draw_circle(center + Vector2(0.5, 1.2), 5.6, Color(0.36, 0.36, 0.39))
			draw_circle(center - Vector2(1.6, 0.8), 1.8, Color(0.84, 0.47, 0.24))
			draw_circle(center + Vector2(2.0, 1.2), 1.5, Color(0.78, 0.43, 0.20))
		"tin_rock":
			draw_circle(center + Vector2(0.5, 1.2), 5.6, Color(0.42, 0.44, 0.47))
			draw_circle(center - Vector2(1.6, 0.8), 1.8, Color(0.82, 0.87, 0.92))
			draw_circle(center + Vector2(2.0, 0.8), 1.4, Color(0.75, 0.81, 0.88))
		"shrine":
			draw_circle(center, 6.2, Color(0.55, 0.44, 0.82, 0.26))
			draw_rect(Rect2(center.x - 4.8, center.y - 4.8, 9.6, 9.6), Color(0.62, 0.65, 0.72), true)
			draw_circle(center, 2.8, Color(0.72, 0.56, 0.98))
		"bank_chest":
			draw_rect(Rect2(center.x - 4.8, center.y - 3.6, 9.6, 7.2), Color(0.50, 0.32, 0.16), true)
			draw_rect(Rect2(center.x - 4.8, center.y - 3.6, 9.6, 7.2), Color(0.92, 0.74, 0.24), false, 1.0)
			draw_rect(Rect2(center.x - 1.2, center.y - 1.2, 2.4, 2.4), Color(0.96, 0.82, 0.32), true)
		"notice_board":
			draw_rect(Rect2(center.x - 5.2, center.y - 4.0, 10.4, 6.4), Color(0.42, 0.26, 0.14), true)
			draw_rect(Rect2(center.x - 4.0, center.y - 2.8, 8.0, 4.0), Color(0.72, 0.56, 0.36), true)
			draw_rect(Rect2(center.x - 3.2, center.y - 2.0, 2.4, 2.4), Color(0.98, 0.95, 0.84), true)
			draw_rect(Rect2(center.x + 0.4, center.y - 2.4, 2.8, 2.0), Color(0.96, 0.90, 0.72), true)
		"anvil":
			draw_rect(Rect2(center.x - 4.4, center.y - 2.4, 8.8, 4.8), Color(0.32, 0.36, 0.42), true)
			draw_rect(Rect2(center.x - 2.4, center.y + 1.6, 4.8, 2.4), Color(0.24, 0.27, 0.31), true)
		"furnace":
			draw_rect(Rect2(center.x - 4.8, center.y - 4.8, 9.6, 9.6), Color(0.46, 0.28, 0.24), true)
			draw_circle(center + Vector2(0, 1.2), 2.4, Color(0.98, 0.46, 0.16))
		"lantern":
			if _day_phase == "night" or _day_phase == "dusk" or _day_phase == "dawn":
				draw_circle(center, 15.0, Color(1.0, 0.84, 0.40, 0.18))
			draw_rect(Rect2(center.x - 1.2, center.y - 4.0, 2.4, 8.0), Color(0.20, 0.22, 0.26), true)
			draw_circle(center - Vector2(0, 3.2), 2.0, Color(1.0, 0.90, 0.45))
		"signpost":
			draw_rect(Rect2(center.x - 0.8, center.y - 2.4, 1.6, 7.2), Color(0.44, 0.28, 0.14), true)
			draw_rect(Rect2(center.x - 4.4, center.y - 4.0, 8.8, 3.2), Color(0.76, 0.58, 0.34), true)
		"fishing_spot":
			var pulse := 3.2 + sin(_anim_time * 3.0 + float(tx)) * 1.2
			draw_arc(center, pulse, 0.0, TAU, 14, Color(0.72, 0.92, 1.0, 0.75), 1.0)
		_:
			var col := Color.html(custom_hex) if custom_hex != "" else Color(0.78, 0.56, 0.28)
			if cat == "tree":
				draw_circle(center + Vector2(0.8, 2.4), 6.0, Color(0, 0, 0, 0.26))
				draw_rect(Rect2(center.x - 1.6, center.y + 0.8, 3.2, 4.8), Color(0.40, 0.25, 0.14), true)
				draw_circle(center - Vector2(0, 1.2), 6.0, col)
				draw_circle(center - Vector2(1.2, 2.4), 3.8, col.lightened(0.16))
			elif cat == "ore":
				draw_circle(center + Vector2(0.5, 1.2), 5.6, Color(0.36, 0.37, 0.41))
				draw_circle(center - Vector2(1.6, 0.8), 1.8, col)
				draw_circle(center + Vector2(2.0, 1.2), 1.5, col.darkened(0.1))
			elif cat == "fishing":
				var pulse_c := 3.2 + sin(_anim_time * 3.0 + float(tx)) * 1.2
				draw_arc(center, pulse_c, 0.0, TAU, 14, col, 1.0)
			else:
				var fw := ow * TILE_SIZE - 4.0
				var fh := oh * TILE_SIZE - 4.0
				draw_rect(Rect2(center.x - fw * 0.5, center.y - fh * 0.5, fw, fh), col, true)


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
