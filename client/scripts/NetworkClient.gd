extends Node
class_name NetworkClient

## Thin WebSocket client communicating with the authoritative Python World Simulation
## using the Shared Action Interface (ws://127.0.0.1:8765/game/ws or LAN/Tailscale URL).

signal connection_state_changed(state_text: String, is_connected: bool)
signal world_initialized(payload: Dictionary)
signal tick_delta_received(payload: Dictionary)
signal action_result_received(payload: Dictionary)
signal chunk_data_received(payload: Dictionary)

@export var server_url: String = "ws://127.0.0.1:8765/game/ws"
@export var entity_id: String = "player_visitor"
@export var character_name: String = "Visitor"
@export var reconnect_delay_sec: float = 2.5

var _ws: WebSocketPeer = WebSocketPeer.new()
var _was_open: bool = false
var _reconnect_timer: float = 0.0
var _request_counter: int = 0


func _ready() -> void:
	connect_to_world(character_name, server_url)


func connect_to_world(new_name: String = "", new_url: String = "") -> void:
	if new_name.strip_edges() != "":
		character_name = new_name.strip_edges()
	if new_url.strip_edges() != "":
		server_url = new_url.strip_edges()
	_ws = WebSocketPeer.new()
	_was_open = false
	var full_url := "%s?entity_id=%s&name=%s" % [
		server_url,
		entity_id.uri_encode(),
		character_name.uri_encode(),
	]
	connection_state_changed.emit("Connecting...", false)
	var err := _ws.connect_to_url(full_url)
	if err != OK:
		connection_state_changed.emit("Connection failed (retrying...)", false)
		_reconnect_timer = reconnect_delay_sec


func _process(delta: float) -> void:
	_ws.poll()
	var state := _ws.get_ready_state()

	if state == WebSocketPeer.STATE_OPEN:
		if not _was_open:
			_was_open = true
			connection_state_changed.emit("Connected", true)
		while _ws.get_available_packet_count() > 0:
			var raw := _ws.get_packet().get_string_from_utf8()
			_handle_packet(raw)
	elif state == WebSocketPeer.STATE_CLOSED:
		if _was_open:
			_was_open = false
			connection_state_changed.emit("Disconnected (retrying...)", false)
			_reconnect_timer = reconnect_delay_sec
		elif _reconnect_timer > 0.0:
			_reconnect_timer -= delta
			if _reconnect_timer <= 0.0:
				connect_to_world(character_name, server_url)


func send_action(action: String, params: Dictionary = {}) -> String:
	_request_counter += 1
	var req_id := "godot_%d_%d" % [Time.get_ticks_msec(), _request_counter]
	if _ws.get_ready_state() != WebSocketPeer.STATE_OPEN:
		action_result_received.emit({
			"status": "rejected",
			"reason_code": "NOT_CONNECTED",
			"message": "Not connected to the world server.",
		})
		return req_id

	var payload := {
		"type": "action_request",
		"request_id": req_id,
		"action": action,
		"params": params,
	}
	_ws.send_text(JSON.stringify(payload))
	return req_id


func request_chunks(chunk_coords: Array) -> void:
	if chunk_coords.is_empty():
		return
	if _ws.get_ready_state() != WebSocketPeer.STATE_OPEN:
		return
	var payload := {
		"type": "chunk_request",
		"chunks": chunk_coords,
	}
	_ws.send_text(JSON.stringify(payload))


func _handle_packet(raw: String) -> void:
	var parsed: Variant = JSON.parse_string(raw)
	if typeof(parsed) != TYPE_DICTIONARY:
		return
	var msg: Dictionary = parsed
	var msg_type: String = str(msg.get("type", ""))
	match msg_type:
		"world_init":
			world_initialized.emit(msg)
		"tick_delta":
			tick_delta_received.emit(msg)
		"action_result":
			action_result_received.emit(msg)
		"chunk_data":
			chunk_data_received.emit(msg)
