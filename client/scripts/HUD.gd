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
signal trade_offer_requested(target_id: String, offer_item_id: String, offer_qty: int, offer_coins: int, request_item_id: String, request_qty: int, request_coins: int)
signal trade_accept_requested(trade_id: String)
signal trade_decline_requested(trade_id: String)
signal shop_buy_requested(shop_id: String, item_id: String, quantity: int)
signal shop_sell_requested(shop_id: String, item_id: String, quantity: int)
signal saw_plank_requested(item_id: String, quantity: int)
signal recipe_requested(skill: String, recipe_id: String, quantity: int)
signal place_blueprint_armed(blueprint_id: String)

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
var _chat_log_box: RichTextLabel
var _events_log_box: RichTextLabel
var _all_log_box: RichTextLabel
var _chat_tab_btn: Button
var _events_tab_btn: Button
var _all_tab_btn: Button
var _active_log_tab: String = "chat"

var _tabs: TabContainer
var _bag_header: Label
var _bag_list: VBoxContainer
var _skills_list: VBoxContainer
var _gear_list: VBoxContainer
var _bank_list: VBoxContainer
var _trade_pending_list: VBoxContainer
var _trade_partner_opt: OptionButton
var _trade_offer_item_opt: OptionButton
var _trade_offer_qty: SpinBox
var _trade_offer_coins: SpinBox
var _trade_req_item_opt: OptionButton
var _trade_req_qty: SpinBox
var _trade_req_coins: SpinBox
var _shop_buy_list: VBoxContainer
var _shop_sell_list: VBoxContainer
var _craft_header: Label
var _craft_recipes_list: VBoxContainer
var _craft_blueprints_list: VBoxContainer

var _item_catalog: Dictionary = {}
var _shops_catalog: Dictionary = {}
var _recipe_catalog: Dictionary = {}
var _structure_catalog: Dictionary = {}
var _active_station_filter: String = ""
var _last_inventory: Array = []
var _last_state_hash: String = ""
var _last_traders_hash: String = ""
var _last_bag_items_hash: String = ""
var _last_catalog_hash: String = ""
var _nearby_traders: Array = []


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
	side_panel.offset_left = -325.0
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

	# Tab 5: Trade (Two-Way Barter & Coins with Nearby Inhabitants)
	var trade_scroll := ScrollContainer.new()
	trade_scroll.name = "Trade"
	var trade_vbox := VBoxContainer.new()
	trade_vbox.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	trade_vbox.add_theme_constant_override("separation", 6)
	trade_scroll.add_child(trade_vbox)

	var trade_note := Label.new()
	trade_note.text = "Stand within 3 tiles of an inhabitant to barter items or copper coins."
	trade_note.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	trade_note.add_theme_color_override("font_color", Color(0.68, 0.76, 0.85))
	trade_note.add_theme_font_size_override("font_size", 11)
	trade_vbox.add_child(trade_note)

	var pend_hdr := Label.new()
	pend_hdr.text = "Active Trade Offers"
	pend_hdr.add_theme_color_override("font_color", Color(0.92, 0.78, 0.40))
	pend_hdr.add_theme_font_size_override("font_size", 12)
	trade_vbox.add_child(pend_hdr)

	_trade_pending_list = VBoxContainer.new()
	_trade_pending_list.add_theme_constant_override("separation", 4)
	trade_vbox.add_child(_trade_pending_list)

	var prop_hdr := Label.new()
	prop_hdr.text = "\nPropose Trade"
	prop_hdr.add_theme_color_override("font_color", Color(0.45, 0.92, 0.56))
	prop_hdr.add_theme_font_size_override("font_size", 12)
	trade_vbox.add_child(prop_hdr)

	var partner_lbl := Label.new()
	partner_lbl.text = "Nearby Partner (<= 3 tiles):"
	partner_lbl.add_theme_font_size_override("font_size", 11)
	trade_vbox.add_child(partner_lbl)
	_trade_partner_opt = OptionButton.new()
	trade_vbox.add_child(_trade_partner_opt)

	var off_lbl := Label.new()
	off_lbl.text = "You Offer (Bag Item / Qty / Coins):"
	off_lbl.add_theme_font_size_override("font_size", 11)
	trade_vbox.add_child(off_lbl)
	_trade_offer_item_opt = OptionButton.new()
	trade_vbox.add_child(_trade_offer_item_opt)
	var off_nums := HBoxContainer.new()
	_trade_offer_qty = SpinBox.new()
	_trade_offer_qty.min_value = 0
	_trade_offer_qty.max_value = 999
	_trade_offer_qty.value = 1
	_trade_offer_qty.prefix = "Qty:"
	_trade_offer_qty.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	off_nums.add_child(_trade_offer_qty)
	_trade_offer_coins = SpinBox.new()
	_trade_offer_coins.min_value = 0
	_trade_offer_coins.max_value = 100000
	_trade_offer_coins.value = 0
	_trade_offer_coins.prefix = "Coins:"
	_trade_offer_coins.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	off_nums.add_child(_trade_offer_coins)
	trade_vbox.add_child(off_nums)

	var req_lbl := Label.new()
	req_lbl.text = "You Request (Item / Qty / Coins):"
	req_lbl.add_theme_font_size_override("font_size", 11)
	trade_vbox.add_child(req_lbl)
	_trade_req_item_opt = OptionButton.new()
	trade_vbox.add_child(_trade_req_item_opt)
	var req_nums := HBoxContainer.new()
	_trade_req_qty = SpinBox.new()
	_trade_req_qty.min_value = 0
	_trade_req_qty.max_value = 999
	_trade_req_qty.value = 1
	_trade_req_qty.prefix = "Qty:"
	_trade_req_qty.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	req_nums.add_child(_trade_req_qty)
	_trade_req_coins = SpinBox.new()
	_trade_req_coins.min_value = 0
	_trade_req_coins.max_value = 100000
	_trade_req_coins.value = 0
	_trade_req_coins.prefix = "Coins:"
	_trade_req_coins.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	req_nums.add_child(_trade_req_coins)
	trade_vbox.add_child(req_nums)

	var send_trade_btn := Button.new()
	send_trade_btn.text = "Send Trade Offer"
	send_trade_btn.pressed.connect(_submit_trade_offer)
	trade_vbox.add_child(send_trade_btn)

	_tabs.add_child(trade_scroll)

	# Tab 5: Shop (Buy / Sell with Barnaby or nearby shopkeeper)
	var shop_scroll := ScrollContainer.new()
	shop_scroll.name = "Shop"
	var shop_vbox := VBoxContainer.new()
	shop_vbox.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	shop_vbox.add_theme_constant_override("separation", 6)
	shop_scroll.add_child(shop_vbox)

	var shop_hint := Label.new()
	shop_hint.text = "Stand near Barnaby's Shop Counter to buy or sell."
	shop_hint.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	shop_hint.add_theme_color_override("font_color", Color(0.64, 0.72, 0.82))
	shop_hint.add_theme_font_size_override("font_size", 11)
	shop_vbox.add_child(shop_hint)

	var buy_hdr := Label.new()
	buy_hdr.text = "Shop Stock (Buy)"
	buy_hdr.add_theme_color_override("font_color", Color(0.95, 0.84, 0.48))
	shop_vbox.add_child(buy_hdr)

	_shop_buy_list = VBoxContainer.new()
	_shop_buy_list.add_theme_constant_override("separation", 4)
	shop_vbox.add_child(_shop_buy_list)

	var sell_hdr := Label.new()
	sell_hdr.text = "Your Bag (Sell)"
	sell_hdr.add_theme_color_override("font_color", Color(0.58, 0.90, 0.68))
	shop_vbox.add_child(sell_hdr)

	_shop_sell_list = VBoxContainer.new()
	_shop_sell_list.add_theme_constant_override("separation", 4)
	shop_vbox.add_child(_shop_sell_list)

	_tabs.add_child(shop_scroll)

	# Tab 6: Craft, Cook, Smith & Build
	var craft_scroll := ScrollContainer.new()
	craft_scroll.name = "Craft"
	var craft_vbox := VBoxContainer.new()
	craft_vbox.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	craft_vbox.add_theme_constant_override("separation", 6)
	craft_scroll.add_child(craft_vbox)

	var craft_hdr_row := HBoxContainer.new()
	craft_hdr_row.add_theme_constant_override("separation", 6)
	craft_vbox.add_child(craft_hdr_row)

	_craft_header = Label.new()
	_craft_header.text = "All Recipes & Blueprints"
	_craft_header.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_craft_header.add_theme_color_override("font_color", Color(0.95, 0.84, 0.48))
	craft_hdr_row.add_child(_craft_header)

	var show_all_btn := Button.new()
	show_all_btn.text = "Show All"
	show_all_btn.pressed.connect(func() -> void:
		_active_station_filter = ""
		_rebuild_craft_panel()
	)
	craft_hdr_row.add_child(show_all_btn)

	var saw_row := HBoxContainer.new()
	saw_row.add_theme_constant_override("separation", 4)
	craft_vbox.add_child(saw_row)

	var saw_pine_btn := Button.new()
	saw_pine_btn.text = "Saw Pine→Plank"
	saw_pine_btn.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	saw_pine_btn.pressed.connect(func() -> void: saw_plank_requested.emit("logs", 1))
	saw_row.add_child(saw_pine_btn)

	var saw_oak_btn := Button.new()
	saw_oak_btn.text = "Saw Oak→Plank"
	saw_oak_btn.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	saw_oak_btn.pressed.connect(func() -> void: saw_plank_requested.emit("oak_logs", 1))
	saw_row.add_child(saw_oak_btn)

	var rec_hdr := Label.new()
	rec_hdr.text = "Cooking, Crafting & Smithing"
	rec_hdr.add_theme_color_override("font_color", Color(0.55, 0.85, 0.98))
	craft_vbox.add_child(rec_hdr)

	_craft_recipes_list = VBoxContainer.new()
	_craft_recipes_list.add_theme_constant_override("separation", 4)
	craft_vbox.add_child(_craft_recipes_list)

	var bp_hdr := Label.new()
	bp_hdr.text = "Construction Blueprints (Click Place, then click map tile)"
	bp_hdr.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	bp_hdr.add_theme_color_override("font_color", Color(0.96, 0.72, 0.36))
	craft_vbox.add_child(bp_hdr)

	_craft_blueprints_list = VBoxContainer.new()
	_craft_blueprints_list.add_theme_constant_override("separation", 4)
	craft_vbox.add_child(_craft_blueprints_list)

	_tabs.add_child(craft_scroll)

	# Bottom-left separated Chat / Events / All log panel
	var log_panel := PanelContainer.new()
	log_panel.set_anchors_preset(Control.PRESET_BOTTOM_LEFT)
	log_panel.offset_left = 14.0
	log_panel.offset_right = 590.0
	log_panel.offset_top = -255.0
	log_panel.offset_bottom = -14.0
	log_panel.add_theme_stylebox_override("panel", _make_panel_style())
	add_child(log_panel)

	var log_vbox := VBoxContainer.new()
	log_vbox.add_theme_constant_override("separation", 6)
	log_panel.add_child(log_vbox)

	var filter_row := HBoxContainer.new()
	filter_row.add_theme_constant_override("separation", 6)
	log_vbox.add_child(filter_row)

	_chat_tab_btn = Button.new()
	_chat_tab_btn.text = "Chat"
	_chat_tab_btn.pressed.connect(func() -> void: _select_log_tab("chat"))
	filter_row.add_child(_chat_tab_btn)

	_events_tab_btn = Button.new()
	_events_tab_btn.text = "Events / Combat"
	_events_tab_btn.pressed.connect(func() -> void: _select_log_tab("events"))
	filter_row.add_child(_events_tab_btn)

	_all_tab_btn = Button.new()
	_all_tab_btn.text = "All"
	_all_tab_btn.pressed.connect(func() -> void: _select_log_tab("all"))
	filter_row.add_child(_all_tab_btn)

	var hint_lbl := Label.new()
	hint_lbl.text = "Local dialogue stays separate from combat spam"
	hint_lbl.add_theme_color_override("font_color", Color(0.58, 0.65, 0.74))
	hint_lbl.add_theme_font_size_override("font_size", 11)
	hint_lbl.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	hint_lbl.horizontal_alignment = HORIZONTAL_ALIGNMENT_RIGHT
	filter_row.add_child(hint_lbl)

	_chat_log_box = RichTextLabel.new()
	_chat_log_box.bbcode_enabled = true
	_chat_log_box.scroll_following = true
	_chat_log_box.size_flags_vertical = Control.SIZE_EXPAND_FILL
	log_vbox.add_child(_chat_log_box)

	_events_log_box = RichTextLabel.new()
	_events_log_box.bbcode_enabled = true
	_events_log_box.scroll_following = true
	_events_log_box.size_flags_vertical = Control.SIZE_EXPAND_FILL
	log_vbox.add_child(_events_log_box)

	_all_log_box = RichTextLabel.new()
	_all_log_box.bbcode_enabled = true
	_all_log_box.scroll_following = true
	_all_log_box.size_flags_vertical = Control.SIZE_EXPAND_FILL
	log_vbox.add_child(_all_log_box)

	_select_log_tab("chat")

	var chat_row := HBoxContainer.new()
	chat_row.add_theme_constant_override("separation", 6)
	log_vbox.add_child(chat_row)

	_chat_input = LineEdit.new()
	_chat_input.placeholder_text = "Say something to nearby inhabitants (mention a name to address them)..."
	_chat_input.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_chat_input.text_submitted.connect(_submit_chat)
	chat_row.add_child(_chat_input)

	var say_btn := Button.new()
	say_btn.text = "Say"
	say_btn.pressed.connect(func() -> void: _submit_chat(_chat_input.text))
	chat_row.add_child(say_btn)


func _select_log_tab(tab_name: String) -> void:
	_active_log_tab = tab_name
	_chat_log_box.visible = (tab_name == "chat")
	_events_log_box.visible = (tab_name == "events")
	_all_log_box.visible = (tab_name == "all")
	_chat_tab_btn.modulate = Color(1.0, 0.92, 0.55) if tab_name == "chat" else Color(0.75, 0.78, 0.85)
	_events_tab_btn.modulate = Color(1.0, 0.92, 0.55) if tab_name == "events" else Color(0.75, 0.78, 0.85)
	_all_tab_btn.modulate = Color(1.0, 0.92, 0.55) if tab_name == "all" else Color(0.75, 0.78, 0.85)


func _submit_chat(raw_text: String) -> void:
	var msg := raw_text.strip_edges()
	if msg == "":
		return
	_chat_input.text = ""
	_chat_input.release_focus()
	say_submitted.emit(msg)


func set_item_catalog(catalog: Dictionary) -> void:
	_item_catalog = catalog
	_last_state_hash = ""


func open_bank_tab() -> void:
	_tabs.current_tab = 3


func open_shop_tab() -> void:
	_rebuild_shop_panel()
	_tabs.current_tab = 5


func open_craft_tab(station_kind: String = "") -> void:
	_active_station_filter = station_kind
	_rebuild_craft_panel()
	_tabs.current_tab = 6


func set_world_catalogs(shops: Dictionary, recipes: Dictionary, structures: Dictionary) -> void:
	_shops_catalog = shops
	_recipe_catalog = recipes
	_structure_catalog = structures
	_rebuild_shop_panel()
	_rebuild_craft_panel()


func _rebuild_shop_panel() -> void:
	if _shop_buy_list == null or _shop_sell_list == null:
		return
	for c in _shop_buy_list.get_children():
		c.queue_free()
	for c in _shop_sell_list.get_children():
		c.queue_free()

	var shop_id := "barnaby_general"
	var shop: Dictionary = _shops_catalog.get(shop_id, {})
	if shop.is_empty() and _shops_catalog.size() > 0:
		shop_id = str(_shops_catalog.keys()[0])
		shop = _shops_catalog[shop_id]
	var stock: Dictionary = shop.get("stock", {})
	if stock.is_empty():
		var empty_lbl := Label.new()
		empty_lbl.text = "  Shop stock is empty."
		empty_lbl.add_theme_font_size_override("font_size", 11)
		_shop_buy_list.add_child(empty_lbl)
	else:
		var sids := stock.keys()
		sids.sort()
		for iid_raw in sids:
			var iid := str(iid_raw)
			var entry: Dictionary = stock[iid]
			var idef: Dictionary = _item_catalog.get(iid, {})
			var iname := str(idef.get("name", iid))
			var row := HBoxContainer.new()
			row.add_theme_constant_override("separation", 4)
			var lbl := Label.new()
			lbl.text = "%s (%dc, x%d)" % [iname, int(entry.get("buy_price", 1)), int(entry.get("quantity", 0))]
			lbl.size_flags_horizontal = Control.SIZE_EXPAND_FILL
			lbl.add_theme_font_size_override("font_size", 11)
			row.add_child(lbl)
			var b1 := Button.new()
			b1.text = "Buy 1"
			b1.pressed.connect(func() -> void: shop_buy_requested.emit(shop_id, iid, 1))
			row.add_child(b1)
			var b5 := Button.new()
			b5.text = "5"
			b5.pressed.connect(func() -> void: shop_buy_requested.emit(shop_id, iid, 5))
			row.add_child(b5)
			_shop_buy_list.add_child(row)

	var sold_any := false
	for slot in _last_inventory:
		var iid := str(slot.get("item_id", ""))
		var qty := int(slot.get("quantity", 0))
		if iid == "" or iid == "coins" or qty <= 0:
			continue
		sold_any = true
		var iname := str(slot.get("name", iid))
		var row := HBoxContainer.new()
		row.add_theme_constant_override("separation", 4)
		var lbl := Label.new()
		lbl.text = "%s x%d" % [iname, qty]
		lbl.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		lbl.add_theme_font_size_override("font_size", 11)
		row.add_child(lbl)
		var s1 := Button.new()
		s1.text = "Sell 1"
		s1.pressed.connect(func() -> void: shop_sell_requested.emit(shop_id, iid, 1))
		row.add_child(s1)
		if qty > 1:
			var sa := Button.new()
			sa.text = "All"
			sa.pressed.connect(func() -> void: shop_sell_requested.emit(shop_id, iid, qty))
			row.add_child(sa)
		_shop_sell_list.add_child(row)
	if not sold_any:
		var none_lbl := Label.new()
		none_lbl.text = "  No sellable items in bag."
		none_lbl.add_theme_font_size_override("font_size", 11)
		_shop_sell_list.add_child(none_lbl)


func _rebuild_craft_panel() -> void:
	if _craft_recipes_list == null or _craft_blueprints_list == null:
		return
	for c in _craft_recipes_list.get_children():
		c.queue_free()
	for c in _craft_blueprints_list.get_children():
		c.queue_free()

	_craft_header.text = (
		"Station: %s" % _active_station_filter.replace("_", " ").capitalize()
		if _active_station_filter != ""
		else "All Recipes & Blueprints"
	)

	var rids := _recipe_catalog.keys()
	rids.sort()
	for rid_raw in rids:
		var rid := str(rid_raw)
		var r: Dictionary = _recipe_catalog[rid]
		var stations: Array = r.get("station_kinds", [])
		if _active_station_filter != "" and stations.size() > 0 and not stations.has(_active_station_filter):
			continue
		var skill := str(r.get("skill", "crafting"))
		var rname := str(r.get("name", rid))
		var req_lvl := int(r.get("req_level", 1))
		var row := HBoxContainer.new()
		row.add_theme_constant_override("separation", 4)
		var lbl := Label.new()
		lbl.text = "%s (%s L%d)" % [rname, skill.capitalize(), req_lvl]
		lbl.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		lbl.add_theme_font_size_override("font_size", 11)
		row.add_child(lbl)
		var m1 := Button.new()
		m1.text = "Make"
		m1.pressed.connect(func() -> void: recipe_requested.emit(skill, rid, 1))
		row.add_child(m1)
		var m5 := Button.new()
		m5.text = "5"
		m5.pressed.connect(func() -> void: recipe_requested.emit(skill, rid, 5))
		row.add_child(m5)
		_craft_recipes_list.add_child(row)

	var bpids := _structure_catalog.keys()
	bpids.sort()
	for bpid_raw in bpids:
		var bpid := str(bpid_raw)
		var bp: Dictionary = _structure_catalog[bpid]
		var bname := str(bp.get("name", bpid))
		var req_lvl := int(bp.get("req_level", 1))
		var row := HBoxContainer.new()
		row.add_theme_constant_override("separation", 4)
		var lbl := Label.new()
		lbl.text = "%s (L%d, %dx%d)" % [bname, req_lvl, int(bp.get("width", 1)), int(bp.get("height", 1))]
		lbl.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		lbl.add_theme_font_size_override("font_size", 11)
		row.add_child(lbl)
		var pbtn := Button.new()
		pbtn.text = "Place"
		pbtn.pressed.connect(func() -> void: place_blueprint_armed.emit(bpid))
		row.add_child(pbtn)
		_craft_blueprints_list.add_child(row)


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


func append_log(message: String, color_hex: String = "#e2e8f0", channel: String = "events") -> void:
	var bb := "[color=%s]%s[/color]\n" % [color_hex, message]
	_all_log_box.append_text(bb)
	if channel == "chat":
		_chat_log_box.append_text(bb)
	else:
		_events_log_box.append_text(bb)


func _format_item_stats(info: Dictionary) -> String:
	var parts: Array[String] = []
	var atk := int(info.get("attack_bonus", 0))
	var str_b := int(info.get("strength_bonus", 0))
	var def_b := int(info.get("defense_bonus", 0))
	var spd := int(info.get("speed_ticks", 0))
	var tier := int(info.get("tool_tier", 0))
	var heal := int(info.get("heal_hp", 0))
	if atk != 0:
		parts.append("Atk +%d" % atk)
	if str_b != 0:
		parts.append("Str +%d" % str_b)
	if def_b != 0:
		parts.append("Def +%d" % def_b)
	if str(info.get("equip_slot", "")) == "weapon" and spd > 0:
		parts.append("Spd %dt" % spd)
	if tier > 0:
		var tags: Array = info.get("tool_tags", [])
		var tag_txt := "/".join(PackedStringArray(tags)) if not tags.is_empty() else "Tool"
		parts.append("T%d %s" % [tier, tag_txt])
	if heal > 0:
		parts.append("+%d HP" % heal)
	var req_skill = info.get("req_skill")
	var req_lvl := int(info.get("req_level", 1))
	if req_skill != null and str(req_skill) != "" and req_lvl > 1:
		parts.append("Req %s %d" % [str(req_skill).capitalize(), req_lvl])
	return " • ".join(parts)


func _format_item_tooltip(info: Dictionary, fallback_name: String) -> String:
	var lines: Array[String] = [str(info.get("name", fallback_name))]
	var st := _format_item_stats(info)
	if st != "":
		lines.append(st)
	var desc := str(info.get("description", ""))
	if desc != "":
		lines.append(desc)
	var val := int(info.get("value", 0))
	if val > 0:
		lines.append("Value: %d coins" % val)
	return "\n".join(lines)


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

	_last_inventory = self_state.get("inventory", [])
	_rebuild_bag(self_state)
	_rebuild_skills(self_state)
	_rebuild_gear(self_state)
	_rebuild_bank(self_state)
	_rebuild_trade(self_state)
	_rebuild_shop_panel()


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
		var stats_str := _format_item_stats(info)

		var box := VBoxContainer.new()
		box.add_theme_constant_override("separation", 1)

		var row := HBoxContainer.new()
		var lbl := Label.new()
		lbl.text = "%s%s" % [item_name, (" x%d" % qty) if qty > 1 else ""]
		lbl.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		lbl.add_theme_font_size_override("font_size", 12)
		lbl.tooltip_text = _format_item_tooltip(info, item_name)
		lbl.mouse_filter = Control.MOUSE_FILTER_STOP
		row.add_child(lbl)

		if cat == "food":
			var eat_btn := Button.new()
			eat_btn.text = "Eat"
			eat_btn.pressed.connect(func() -> void: eat_requested.emit(item_id))
			row.add_child(eat_btn)
		elif info.get("equip_slot") != null and str(info.get("equip_slot")) != "":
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

		box.add_child(row)
		if stats_str != "":
			var st_lbl := Label.new()
			st_lbl.text = "  " + stats_str
			st_lbl.add_theme_color_override("font_color", Color(0.58, 0.78, 0.96))
			st_lbl.add_theme_font_size_override("font_size", 10)
			box.add_child(st_lbl)
		_bag_list.add_child(box)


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
	var weapon_id = eq.get("weapon")
	var w_info: Dictionary = _item_catalog.get(str(weapon_id), {}) if weapon_id != null else {}
	var spd_txt := " | Spd %dt" % int(w_info.get("speed_ticks", 4)) if weapon_id != null and str(weapon_id) != "" else ""

	var bonus_lbl := Label.new()
	bonus_lbl.text = "Total: Atk +%d | Str +%d | Def +%d%s" % [
		int(self_state.get("attack_bonus", 0)),
		int(self_state.get("strength_bonus", 0)),
		int(self_state.get("defense_bonus", 0)),
		spd_txt,
	]
	bonus_lbl.add_theme_color_override("font_color", Color(0.75, 0.86, 0.98))
	bonus_lbl.add_theme_font_size_override("font_size", 12)
	_gear_list.add_child(bonus_lbl)

	for slot_name in ["weapon", "shield", "armor"]:
		var item_id = eq.get(slot_name)
		var box := VBoxContainer.new()
		box.add_theme_constant_override("separation", 1)
		var row := HBoxContainer.new()
		var lbl := Label.new()
		var display_name := "Empty"
		var info: Dictionary = {}
		if item_id != null and str(item_id) != "":
			info = _item_catalog.get(str(item_id), {})
			display_name = str(info.get("name", str(item_id)))
			lbl.tooltip_text = _format_item_tooltip(info, display_name)
			lbl.mouse_filter = Control.MOUSE_FILTER_STOP
		lbl.text = "%s: %s" % [slot_name.capitalize(), display_name]
		lbl.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		row.add_child(lbl)
		if item_id != null and str(item_id) != "":
			var btn := Button.new()
			btn.text = "Unequip"
			btn.pressed.connect(func() -> void: unequip_requested.emit(slot_name))
			row.add_child(btn)
		box.add_child(row)
		if not info.is_empty():
			var st := _format_item_stats(info)
			if st != "":
				var st_lbl := Label.new()
				st_lbl.text = "  " + st
				st_lbl.add_theme_color_override("font_color", Color(0.58, 0.78, 0.96))
				st_lbl.add_theme_font_size_override("font_size", 10)
				box.add_child(st_lbl)
		_gear_list.add_child(box)


func _rebuild_bank(self_state: Dictionary) -> void:
	_clear_children(_bank_list)
	var note := Label.new()
	note.text = "Personal Bank (Always Safe on Death)\nStand beside Ashbrook Bank Chest to store or withdraw."
	note.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	note.add_theme_color_override("font_color", Color(0.68, 0.76, 0.85))
	note.add_theme_font_size_override("font_size", 11)
	_bank_list.add_child(note)

	# Section 1: Deposit from Bag directly inside the Bank tab
	var inv: Array = self_state.get("inventory", [])
	var dep_header_row := HBoxContainer.new()
	var dep_hdr := Label.new()
	dep_hdr.text = "Deposit from Bag (%d)" % inv.size()
	dep_hdr.add_theme_color_override("font_color", Color(0.92, 0.78, 0.40))
	dep_hdr.add_theme_font_size_override("font_size", 12)
	dep_hdr.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	dep_header_row.add_child(dep_hdr)

	var res_stacks: Array = []
	for s in inv:
		if str(s.get("category", "")) == "resource":
			res_stacks.append(s)
	if not res_stacks.is_empty():
		var dep_res_btn := Button.new()
		dep_res_btn.text = "Store Resources"
		dep_res_btn.pressed.connect(func() -> void:
			for s in res_stacks:
				bank_deposit_requested.emit(str(s["item_id"]), int(s["quantity"]))
		)
		dep_header_row.add_child(dep_res_btn)
	_bank_list.add_child(dep_header_row)

	if inv.is_empty():
		var no_bag_lbl := Label.new()
		no_bag_lbl.text = "  Bag is empty."
		no_bag_lbl.add_theme_color_override("font_color", Color(0.55, 0.62, 0.70))
		no_bag_lbl.add_theme_font_size_override("font_size", 11)
		_bank_list.add_child(no_bag_lbl)
	else:
		for stack in inv:
			var item_id := str(stack["item_id"])
			var item_name := str(stack["name"])
			var qty := int(stack["quantity"])
			var info: Dictionary = _item_catalog.get(item_id, {})
			var row := HBoxContainer.new()
			var lbl := Label.new()
			lbl.text = "%s%s" % [item_name, (" x%d" % qty) if qty > 1 else ""]
			lbl.size_flags_horizontal = Control.SIZE_EXPAND_FILL
			lbl.add_theme_font_size_override("font_size", 12)
			lbl.tooltip_text = _format_item_tooltip(info, item_name)
			lbl.mouse_filter = Control.MOUSE_FILTER_STOP
			row.add_child(lbl)
			var s1 := Button.new()
			s1.text = "Store 1"
			s1.pressed.connect(func() -> void: bank_deposit_requested.emit(item_id, 1))
			row.add_child(s1)
			if qty > 1:
				var sall := Button.new()
				sall.text = "All"
				sall.pressed.connect(func() -> void: bank_deposit_requested.emit(item_id, qty))
				row.add_child(sall)
			_bank_list.add_child(row)

	# Section 2: Bank Vault Withdrawals
	var vault_hdr := Label.new()
	var bank_items: Array = self_state.get("bank", [])
	vault_hdr.text = "\nBank Vault (%d stacks)" % bank_items.size()
	vault_hdr.add_theme_color_override("font_color", Color(0.45, 0.92, 0.56))
	vault_hdr.add_theme_font_size_override("font_size", 12)
	_bank_list.add_child(vault_hdr)

	if bank_items.is_empty():
		var empty_lbl := Label.new()
		empty_lbl.text = "  Bank vault is currently empty."
		empty_lbl.add_theme_color_override("font_color", Color(0.55, 0.62, 0.70))
		empty_lbl.add_theme_font_size_override("font_size", 11)
		_bank_list.add_child(empty_lbl)
		return

	for stack in bank_items:
		var item_id := str(stack["item_id"])
		var item_name := str(stack["name"])
		var qty := int(stack["quantity"])
		var info: Dictionary = _item_catalog.get(item_id, {})
		var row := HBoxContainer.new()
		var lbl := Label.new()
		lbl.text = "%s x%d" % [item_name, qty]
		lbl.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		lbl.add_theme_font_size_override("font_size", 12)
		lbl.tooltip_text = _format_item_tooltip(info, item_name)
		lbl.mouse_filter = Control.MOUSE_FILTER_STOP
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


func update_nearby_traders(traders: Array) -> void:
	var h := JSON.stringify(traders)
	if h == _last_traders_hash:
		return
	_last_traders_hash = h
	_nearby_traders = traders
	var prev_id := ""
	if _trade_partner_opt.selected >= 0:
		prev_id = str(_trade_partner_opt.get_item_metadata(_trade_partner_opt.selected))
	_trade_partner_opt.clear()
	if traders.is_empty():
		_trade_partner_opt.add_item("(No inhabitant within 3 tiles)")
		_trade_partner_opt.set_item_metadata(0, "")
		return
	var restore_idx := 0
	for i in range(traders.size()):
		var t: Dictionary = traders[i]
		var tid := str(t["id"])
		_trade_partner_opt.add_item("%s (%d tiles)" % [str(t["name"]), int(t["distance"])])
		_trade_partner_opt.set_item_metadata(i, tid)
		if tid == prev_id:
			restore_idx = i
	_trade_partner_opt.select(restore_idx)


func _rebuild_trade(self_state: Dictionary) -> void:
	# 1. Refresh Offer dropdown from current bag (skipping coins since coins has its own SpinBox)
	var inv: Array = self_state.get("inventory", [])
	var bag_items: Array = []
	for s in inv:
		if str(s["item_id"]) != "coins":
			bag_items.append({"id": str(s["item_id"]), "name": str(s["name"]), "qty": int(s["quantity"])})
	var bag_hash := JSON.stringify(bag_items)
	if bag_hash != _last_bag_items_hash:
		_last_bag_items_hash = bag_hash
		var prev_off := ""
		if _trade_offer_item_opt.selected >= 0:
			prev_off = str(_trade_offer_item_opt.get_item_metadata(_trade_offer_item_opt.selected))
		_trade_offer_item_opt.clear()
		_trade_offer_item_opt.add_item("(No Item — Coins Only)")
		_trade_offer_item_opt.set_item_metadata(0, "")
		var restore_off := 0
		for i in range(bag_items.size()):
			var b: Dictionary = bag_items[i]
			_trade_offer_item_opt.add_item("%s (have %d)" % [b["name"], b["qty"]])
			_trade_offer_item_opt.set_item_metadata(i + 1, b["id"])
			if b["id"] == prev_off:
				restore_off = i + 1
		_trade_offer_item_opt.select(restore_off)

	# 2. Refresh Request dropdown from item catalog
	var cat_hash := JSON.stringify(_item_catalog)
	if cat_hash != _last_catalog_hash:
		_last_catalog_hash = cat_hash
		var prev_req := ""
		if _trade_req_item_opt.selected >= 0:
			prev_req = str(_trade_req_item_opt.get_item_metadata(_trade_req_item_opt.selected))
		_trade_req_item_opt.clear()
		_trade_req_item_opt.add_item("(No Item — Coins Only)")
		_trade_req_item_opt.set_item_metadata(0, "")
		var keys: Array = _item_catalog.keys()
		keys.sort()
		var idx := 1
		var restore_req := 0
		for k in keys:
			var iid := str(k)
			if iid == "coins":
				continue
			var info: Dictionary = _item_catalog[k]
			_trade_req_item_opt.add_item("%s (%dc)" % [str(info.get("name", iid)), int(info.get("value", 1))])
			_trade_req_item_opt.set_item_metadata(idx, iid)
			if iid == prev_req:
				restore_req = idx
			idx += 1
		_trade_req_item_opt.select(restore_req)

	# 3. Render incoming & outgoing pending trade offers
	_clear_children(_trade_pending_list)
	var self_id := str(self_state.get("entity_id", ""))
	var pending: Array = self_state.get("pending_trades", [])
	if pending.is_empty():
		var none_lbl := Label.new()
		none_lbl.text = "  No active trade offers."
		none_lbl.add_theme_color_override("font_color", Color(0.55, 0.62, 0.70))
		none_lbl.add_theme_font_size_override("font_size", 11)
		_trade_pending_list.add_child(none_lbl)
		return

	for tr in pending:
		var tid := str(tr["trade_id"])
		var is_incoming := str(tr["to_entity_id"]) == self_id
		var box := VBoxContainer.new()
		box.add_theme_constant_override("separation", 2)
		var lbl := Label.new()
		lbl.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
		lbl.add_theme_font_size_override("font_size", 11)
		if is_incoming:
			lbl.text = "From %s: offers %s ⇄ wants %s (%dt)" % [
				str(tr["from_name"]), str(tr["offer_summary"]), str(tr["request_summary"]), int(tr.get("expires_in_ticks", 0))
			]
			lbl.add_theme_color_override("font_color", Color(0.45, 0.92, 0.96))
		else:
			lbl.text = "To %s: offering %s ⇄ asking %s (%dt)" % [
				str(tr["to_name"]), str(tr["offer_summary"]), str(tr["request_summary"]), int(tr.get("expires_in_ticks", 0))
			]
			lbl.add_theme_color_override("font_color", Color(0.96, 0.86, 0.50))
		box.add_child(lbl)

		var btn_row := HBoxContainer.new()
		if is_incoming:
			var acc := Button.new()
			acc.text = "Accept"
			acc.pressed.connect(func() -> void: trade_accept_requested.emit(tid))
			btn_row.add_child(acc)
			var dec := Button.new()
			dec.text = "Decline"
			dec.pressed.connect(func() -> void: trade_decline_requested.emit(tid))
			btn_row.add_child(dec)
		else:
			var cancel_btn := Button.new()
			cancel_btn.text = "Cancel Offer"
			cancel_btn.pressed.connect(func() -> void: trade_decline_requested.emit(tid))
			btn_row.add_child(cancel_btn)
		box.add_child(btn_row)
		_trade_pending_list.add_child(box)


func _submit_trade_offer() -> void:
	if _trade_partner_opt.selected < 0:
		append_log("Stand within 3 tiles of an inhabitant to trade.", "#f87171", "chat")
		return
	var target_id := str(_trade_partner_opt.get_item_metadata(_trade_partner_opt.selected))
	if target_id == "":
		append_log("No inhabitant within 3 tiles to trade with.", "#f87171", "chat")
		return
	var off_item := ""
	if _trade_offer_item_opt.selected >= 0:
		off_item = str(_trade_offer_item_opt.get_item_metadata(_trade_offer_item_opt.selected))
	var req_item := ""
	if _trade_req_item_opt.selected >= 0:
		req_item = str(_trade_req_item_opt.get_item_metadata(_trade_req_item_opt.selected))
	var off_qty := int(_trade_offer_qty.value) if off_item != "" else 0
	var off_coins := int(_trade_offer_coins.value)
	var req_qty := int(_trade_req_qty.value) if req_item != "" else 0
	var req_coins := int(_trade_req_coins.value)
	trade_offer_requested.emit(target_id, off_item, off_qty, off_coins, req_item, req_qty, req_coins)
