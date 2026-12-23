extends CanvasLayer
class_name HUD

## OSRS-inspired Inhabitant Mode HUD (Stages 1 & 2) with Bag, Skills, Gear, and Bank tabs.

signal reconnect_requested(character_name: String, server_url: String)
signal stop_clicked()
signal flee_clicked()
signal rest_clicked()
signal say_submitted(message: String)
signal eat_requested(item_id: String)
signal equip_requested(item_id: String)
signal unequip_requested(slot_name: String)
signal drop_requested(item_id: String)
signal bank_deposit_requested(item_id: String, quantity: int)
signal bank_withdraw_requested(item_id: String, quantity: int)

var _status_label: Label
var _region_label: Label
var _clock_label: Label
var _hp_label: Label
var _zone_label: Label
var _coords_label: Label
var _hover_label: Label
var _url_input: LineEdit
var _name_input: LineEdit
var _chat_input: LineEdit
var _log_box: RichTextLabel

var _tabs: TabContainer
var _bag_header: Label
var _bag_list: VBoxContainer
var _skills_list: VBoxContainer
var _gear_list: VBoxContainer
var _bank_list: VBoxContainer

var _item_catalog: Dictionary = {}
var _last_state_hash: String = ""


func _ready() -> void:
	_build_ui()


func _make_panel_style() -> StyleBoxFlat:
	var s := StyleBoxFlat.new()
	s.bg_color = Color(0.07, 0.09, 0.13, 0.90)
	s.border_color = Color(0.24, 0.30, 0.38, 1.0)
	s.set_border_width_all(1)
	s.set_corner_radius_all(6)
	s.set_content_margin_all(10)
	return s


func _build_ui() -> void:
	# Top bar
	var top_panel := PanelContainer.new()
	top_panel.set_anchors_preset(Control.PRESET_TOP_WIDE)
	top_panel.offset_bottom = 44.0
	var top_style := StyleBoxFlat.new()
	top_style.bg_color = Color(0.08, 0.10, 0.14, 0.94)
	top_style.border_color = Color(0.22, 0.28, 0.36, 1.0)
	top_style.border_width_bottom = 1
	top_style.content_margin_left = 12
	top_style.content_margin_right = 12
	top_style.content_margin_top = 6
	top_style.content_margin_bottom = 6
	top_panel.add_theme_stylebox_override("panel", top_style)
	add_child(top_panel)

	var top_row := HBoxContainer.new()
	top_row.add_theme_constant_override("separation", 12)
	top_panel.add_child(top_row)

	_region_label = Label.new()
	_region_label.text = "Ashbrook Vale"
	_region_label.add_theme_color_override("font_color", Color(0.92, 0.74, 0.32))
	top_row.add_child(_region_label)

	_clock_label = Label.new()
	_clock_label.text = "Day 1 — 08:00"
	top_row.add_child(_clock_label)

	_hp_label = Label.new()
	_hp_label.text = "HP: 10/10"
	_hp_label.add_theme_color_override("font_color", Color(0.45, 0.92, 0.56))
	top_row.add_child(_hp_label)

	_zone_label = Label.new()
	_zone_label.text = "[Guarded]"
	_zone_label.add_theme_color_override("font_color", Color(0.45, 0.92, 0.56))
	top_row.add_child(_zone_label)

	_coords_label = Label.new()
	_coords_label.text = "(—, —)"
	_coords_label.add_theme_color_override("font_color", Color(0.72, 0.78, 0.86))
	top_row.add_child(_coords_label)

	var spacer := Control.new()
	spacer.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	top_row.add_child(spacer)

	_url_input = LineEdit.new()
	_url_input.text = "ws://127.0.0.1:8765/game/ws"
	_url_input.custom_minimum_size = Vector2(185, 0)
	top_row.add_child(_url_input)

	_name_input = LineEdit.new()
	_name_input.text = "Visitor"
	_name_input.custom_minimum_size = Vector2(90, 0)
	top_row.add_child(_name_input)

	var reconnect_btn := Button.new()
	reconnect_btn.text = "Connect"
	reconnect_btn.pressed.connect(func() -> void:
		reconnect_requested.emit(_name_input.text, _url_input.text)
	)
	top_row.add_child(reconnect_btn)

	var flee_btn := Button.new()
	flee_btn.text = "Flee (F)"
	flee_btn.pressed.connect(func() -> void: flee_clicked.emit())
	top_row.add_child(flee_btn)

	var rest_btn := Button.new()
	rest_btn.text = "Rest (R)"
	rest_btn.pressed.connect(func() -> void: rest_clicked.emit())
	top_row.add_child(rest_btn)

	var stop_btn := Button.new()
	stop_btn.text = "Stop (S)"
	stop_btn.pressed.connect(func() -> void: stop_clicked.emit())
	top_row.add_child(stop_btn)

	_status_label = Label.new()
	_status_label.text = "Connecting..."
	_status_label.add_theme_color_override("font_color", Color(0.95, 0.78, 0.36))
	top_row.add_child(_status_label)

	# Hover tooltip
	_hover_label = Label.new()
	_hover_label.position = Vector2(14, 52)
	_hover_label.add_theme_color_override("font_color", Color(0.98, 0.92, 0.65))
	_hover_label.add_theme_color_override("font_shadow_color", Color(0, 0, 0, 0.9))
	_hover_label.add_theme_constant_override("shadow_offset_x", 1)
	_hover_label.add_theme_constant_override("shadow_offset_y", 1)
	add_child(_hover_label)

	# Right-side OSRS-inspired Tabbed Side Panel (Bag / Skills / Gear / Bank)
	var side_panel := PanelContainer.new()
	side_panel.set_anchors_preset(Control.PRESET_RIGHT_WIDE)
	side_panel.offset_left = -290.0
	side_panel.offset_right = -12.0
	side_panel.offset_top = 56.0
	side_panel.offset_bottom = -14.0
	side_panel.add_theme_stylebox_override("panel", _make_panel_style())
	add_child(side_panel)

	_tabs = TabContainer.new()
	side_panel.add_child(_tabs)

	# Tab 1: Bag
	var bag_tab := VBoxContainer.new()
	bag_tab.name = "Bag"
	_bag_header = Label.new()
	_bag_header.text = "Inventory (0/28)"
	_bag_header.add_theme_color_override("font_color", Color(0.92, 0.78, 0.40))
	bag_tab.add_child(_bag_header)
	var bag_scroll := ScrollContainer.new()
	bag_scroll.size_flags_vertical = Control.SIZE_EXPAND_FILL
	bag_tab.add_child(bag_scroll)
	_bag_list = VBoxContainer.new()
	_bag_list.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	bag_scroll.add_child(_bag_list)
	_tabs.add_child(bag_tab)

	# Tab 2: Skills
	var skills_scroll := ScrollContainer.new()
	skills_scroll.name = "Skills"
	_skills_list = VBoxContainer.new()
	_skills_list.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	skills_scroll.add_child(_skills_list)
	_tabs.add_child(skills_scroll)

	# Tab 3: Gear
	var gear_scroll := ScrollContainer.new()
	gear_scroll.name = "Gear"
	_gear_list = VBoxContainer.new()
	_gear_list.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	gear_scroll.add_child(_gear_list)
	_tabs.add_child(gear_scroll)

	# Tab 4: Bank
	var bank_scroll := ScrollContainer.new()
	bank_scroll.name = "Bank"
	_bank_list = VBoxContainer.new()
	_bank_list.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	bank_scroll.add_child(_bank_list)
	_tabs.add_child(bank_scroll)

	# Bottom-left interaction, chat & combat log
	var log_panel := PanelContainer.new()
	log_panel.set_anchors_preset(Control.PRESET_BOTTOM_LEFT)
	log_panel.offset_left = 14.0
	log_panel.offset_right = 560.0
	log_panel.offset_top = -230.0
	log_panel.offset_bottom = -14.0
	log_panel.add_theme_stylebox_override("panel", _make_panel_style())
	add_child(log_panel)

	var log_vbox := VBoxContainer.new()
	log_vbox.add_theme_constant_override("separation", 6)
	log_panel.add_child(log_vbox)

	_log_box = RichTextLabel.new()
	_log_box.bbcode_enabled = true
	_log_box.scroll_following = true
	_log_box.size_flags_vertical = Control.SIZE_EXPAND_FILL
	log_vbox.add_child(_log_box)

	var chat_row := HBoxContainer.new()
	chat_row.add_theme_constant_override("separation", 6)
	log_vbox.add_child(chat_row)

	_chat_input = LineEdit.new()
	_chat_input.placeholder_text = "Say something to nearby inhabitants..."
	_chat_input.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_chat_input.text_submitted.connect(_submit_chat)
	chat_row.add_child(_chat_input)

	var say_btn := Button.new()
	say_btn.text = "Say"
	say_btn.pressed.connect(func() -> void: _submit_chat(_chat_input.text))
	chat_row.add_child(say_btn)


func _submit_chat(raw_text: String) -> void:
	var msg := raw_text.strip_edges()
	if msg == "":
		return
	_chat_input.text = ""
	_chat_input.release_focus()
	say_submitted.emit(msg)


func set_item_catalog(catalog: Dictionary) -> void:
	_item_catalog = catalog


func open_bank_tab() -> void:
	_tabs.current_tab = 3


func set_connection_status(text: String, ok: bool) -> void:
	_status_label.text = text
	var col := Color(0.36, 0.88, 0.54) if ok else Color(0.95, 0.65, 0.32)
	_status_label.add_theme_color_override("font_color", col)


func set_world_header(region_name: String, clock_text: String, tick: int) -> void:
	_region_label.text = region_name
	_clock_label.text = "%s [T%d]" % [clock_text, tick]


func set_coords(x: int, y: int, activity: String) -> void:
	_coords_label.text = "(%d, %d) • %s" % [x, y, activity]


func set_hover_text(text: String) -> void:
	_hover_label.text = text


func append_log(message: String, color_hex: String = "#e2e8f0") -> void:
	_log_box.append_text("[color=%s]%s[/color]\n" % [color_hex, message])


func update_self_state(self_state: Dictionary) -> void:
	if self_state.is_empty():
		return
	var hp := int(self_state.get("hp", 10))
	var max_hp := int(self_state.get("max_hp", 10))
	_hp_label.text = "HP: %d/%d" % [hp, max_hp]
	_hp_label.add_theme_color_override(
		"font_color",
		Color(0.95, 0.36, 0.36) if hp <= max_hp * 0.35 else Color(0.45, 0.92, 0.56)
	)

	var zlevel := str(self_state.get("security_zone", "guarded"))
	var ztext := "Guarded"
	var zcol := Color(0.45, 0.92, 0.56)
	match zlevel:
		"bank_safe":
			ztext = "Bank Sanctuary"
			zcol = Color(0.98, 0.84, 0.32)
		"guarded":
			ztext = "Guarded"
			zcol = Color(0.45, 0.92, 0.56)
		"borderlands":
			ztext = "Outskirts"
			zcol = Color(0.98, 0.66, 0.32)
		"lawless":
			ztext = "Lawless Wilds"
			zcol = Color(0.96, 0.42, 0.42)
	if bool(self_state.get("is_outlaw", false)):
		ztext += " • OUTLAW (%dt)" % int(self_state.get("outlaw_ticks_remaining", 0))
		zcol = Color(0.98, 0.32, 0.32)
	var bcd := int(self_state.get("bank_cooldown_ticks_remaining", 0))
	if bcd > 0:
		ztext += " • Bank CD (%dt)" % bcd
	_zone_label.text = "[%s]" % ztext
	_zone_label.add_theme_color_override("font_color", zcol)

	var state_hash := JSON.stringify(self_state)
	if state_hash == _last_state_hash:
		return
	_last_state_hash = state_hash

	_rebuild_bag(self_state)
	_rebuild_skills(self_state)
	_rebuild_gear(self_state)
	_rebuild_bank(self_state)


func _clear_children(node: Node) -> void:
	for child in node.get_children():
		child.queue_free()


func _rebuild_bag(self_state: Dictionary) -> void:
	_clear_children(_bag_list)
	var inv: Array = self_state.get("inventory", [])
	var cap := int(self_state.get("inventory_capacity", 28))
	var coins := int(self_state.get("coins", 0))
	_bag_header.text = "Bag %d/%d  •  Coins: %d" % [inv.size(), cap, coins]

	if inv.is_empty():
		var empty_lbl := Label.new()
		empty_lbl.text = "Your bag is empty."
		empty_lbl.add_theme_color_override("font_color", Color(0.6, 0.65, 0.72))
		_bag_list.add_child(empty_lbl)
		return

	for stack in inv:
		var item_id := str(stack["item_id"])
		var item_name := str(stack["name"])
		var qty := int(stack["quantity"])
		var cat := str(stack.get("category", "misc"))
		var info: Dictionary = _item_catalog.get(item_id, {})

		var row := HBoxContainer.new()
		var lbl := Label.new()
		lbl.text = "%s%s" % [item_name, (" x%d" % qty) if qty > 1 else ""]
		lbl.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		lbl.add_theme_font_size_override("font_size", 12)
		row.add_child(lbl)

		if cat == "food":
			var eat_btn := Button.new()
			eat_btn.text = "Eat"
			eat_btn.pressed.connect(func() -> void: eat_requested.emit(item_id))
			row.add_child(eat_btn)
		elif info.get("equip_slot") != null:
			var eq_btn := Button.new()
			eq_btn.text = "Equip"
			eq_btn.pressed.connect(func() -> void: equip_requested.emit(item_id))
			row.add_child(eq_btn)

		var bank_btn := Button.new()
		bank_btn.text = "Bank"
		bank_btn.pressed.connect(func() -> void: bank_deposit_requested.emit(item_id, qty))
		row.add_child(bank_btn)

		var drop_btn := Button.new()
		drop_btn.text = "Drop"
		drop_btn.pressed.connect(func() -> void: drop_requested.emit(item_id))
		row.add_child(drop_btn)

		_bag_list.add_child(row)


func _rebuild_skills(self_state: Dictionary) -> void:
	_clear_children(_skills_list)
	var skills: Dictionary = self_state.get("skills", {})
	var order := ["hitpoints", "attack", "defense", "woodcutting", "mining", "fishing", "smithing", "cooking", "crafting"]
	for sk in order:
		if not skills.has(sk):
			continue
		var s: Dictionary = skills[sk]
		var lvl := int(s["level"])
		var xp := int(s["xp"])
		var nxt = s.get("next_level_xp")
		var nxt_txt := str(int(nxt)) if nxt != null else "MAX"
		var row := HBoxContainer.new()
		var name_lbl := Label.new()
		name_lbl.text = sk.capitalize()
		name_lbl.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		row.add_child(name_lbl)
		var val_lbl := Label.new()
		val_lbl.text = "Lvl %d (%d/%s XP)" % [lvl, xp, nxt_txt]
		val_lbl.add_theme_color_override("font_color", Color(0.92, 0.82, 0.45))
		val_lbl.add_theme_font_size_override("font_size", 12)
		row.add_child(val_lbl)
		_skills_list.add_child(row)


func _rebuild_gear(self_state: Dictionary) -> void:
	_clear_children(_gear_list)
	var eq: Dictionary = self_state.get("equipment", {})
	var bonus_lbl := Label.new()
	bonus_lbl.text = "Bonuses: Atk +%d | Str +%d | Def +%d" % [
		int(self_state.get("attack_bonus", 0)),
		int(self_state.get("strength_bonus", 0)),
		int(self_state.get("defense_bonus", 0)),
	]
	bonus_lbl.add_theme_color_override("font_color", Color(0.75, 0.86, 0.98))
	_gear_list.add_child(bonus_lbl)

	for slot_name in ["weapon", "shield", "armor"]:
		var item_id = eq.get(slot_name)
		var row := HBoxContainer.new()
		var lbl := Label.new()
		var display_name := "Empty"
		if item_id != null and str(item_id) != "":
			var info: Dictionary = _item_catalog.get(str(item_id), {})
			display_name = str(info.get("name", str(item_id)))
		lbl.text = "%s: %s" % [slot_name.capitalize(), display_name]
		lbl.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		row.add_child(lbl)
		if item_id != null and str(item_id) != "":
			var btn := Button.new()
			btn.text = "Unequip"
			btn.pressed.connect(func() -> void: unequip_requested.emit(slot_name))
			row.add_child(btn)
		_gear_list.add_child(row)


func _rebuild_bank(self_state: Dictionary) -> void:
	_clear_children(_bank_list)
	var note := Label.new()
	note.text = "Personal Bank (Always Safe on Death)\nStand beside Ashbrook Bank Chest to transfer."
	note.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	note.add_theme_color_override("font_color", Color(0.68, 0.76, 0.85))
	note.add_theme_font_size_override("font_size", 11)
	_bank_list.add_child(note)

	var bank_items: Array = self_state.get("bank", [])
	if bank_items.is_empty():
		var empty_lbl := Label.new()
		empty_lbl.text = "Bank is currently empty."
		_bank_list.add_child(empty_lbl)
		return

	for stack in bank_items:
		var item_id := str(stack["item_id"])
		var item_name := str(stack["name"])
		var qty := int(stack["quantity"])
		var row := HBoxContainer.new()
		var lbl := Label.new()
		lbl.text = "%s x%d" % [item_name, qty]
		lbl.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		lbl.add_theme_font_size_override("font_size", 12)
		row.add_child(lbl)
		var w1 := Button.new()
		w1.text = "Take 1"
		w1.pressed.connect(func() -> void: bank_withdraw_requested.emit(item_id, 1))
		row.add_child(w1)
		if qty > 1:
			var wall := Button.new()
			wall.text = "All"
			wall.pressed.connect(func() -> void: bank_withdraw_requested.emit(item_id, qty))
			row.add_child(wall)
		_bank_list.add_child(row)
