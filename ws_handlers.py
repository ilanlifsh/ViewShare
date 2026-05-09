"""
WebSocket route handlers for the ViewShare signaling server.

This file owns the main /ws endpoint used by clients for:
- register/login requests through the auth DB socket helpers.
- creating and joining meetings.
- keeping runtime room membership in memory.
- host actions such as kick, host transfer, and ending the meeting.
- relaying collaboration messages such as chat, typing, edits, files, AI logs,
  camera state, and commit approval messages.
- relaying WebRTC signaling messages: offer, answer, and ICE candidates.
- cleaning up room membership when a WebSocket disconnects.

Persistent account/session/room metadata lives in db.py. Runtime connected
members live in shared.runtime_rooms.
"""

from . import shared
from .shared import *
from .db import pbkdf2_hash, secure_equal, send, auth_register, auth_login, create_session, username_for_token, room_exists, get_room_meta, create_room_meta, update_room_host, delete_room_meta

def get_runtime_room(room_id: str) -> dict:
    """
    Return the in-memory runtime state for a room, creating it if needed.

    Runtime state tracks connected WebSocket members and display names only.
    Persistent room metadata is stored separately in SQLite by db.py.
    """
    room = shared.runtime_rooms.get(room_id)
    if room is None:
        room = {"members": {}, "names": {}}
        shared.runtime_rooms[room_id] = room
    return room


async def broadcast(room_id: str, msg: dict, exclude: str | None = None):
    """
    Send a JSON message to all connected members in a runtime room.

    Dead WebSocket connections are removed. If the room becomes empty, the
    runtime room entry is removed from shared.runtime_rooms.
    """
    room = shared.runtime_rooms.get(room_id)
    if not room:
        return

    data = json.dumps(msg)
    dead = []

    for pid, ws in list(room["members"].items()):
        if exclude and pid == exclude:
            continue
        try:
            await ws.send_str(data)
        except Exception:
            dead.append(pid)

    for pid in dead:
        room["members"].pop(pid, None)
        room["names"].pop(pid, None)

    if not room["members"]:
        shared.runtime_rooms.pop(room_id, None)


def room_snapshot(room_id: str) -> dict:
    """
    Build a peers_snapshot message for the current connected members.

    Clients use this snapshot to update participant names and create peer
    connections to everyone already in the room.
    """
    room = shared.runtime_rooms.get(room_id)
    return {
        "type": "peers_snapshot",
        "room": room_id,
        "peers": dict(room["names"]) if room else {},
    }


def require_token(msg: dict) -> str | None:
    """
    Validate the session token included in a message.

    Returns the authenticated username, or None when the token is missing or
    invalid.
    """
    token = (msg.get("token") or "").strip()
    return username_for_token(token)


@shared.routes.get("/ws")
async def ws_handler(request):
    """
    Main WebSocket endpoint for ViewShare clients.

    A connection can authenticate, create/join a room, exchange collaboration
    messages, relay WebRTC signaling, and then clean up on disconnect.
    """
    # Heartbeat helps detect broken clients and keeps idle WebSocket connections alive.
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)

    # Unique id for this WebSocket connection inside the room.
    peer_id = uuid.uuid4().hex[:10]
    current_room = None
    display_name = "Unknown"
    authed_user = None

    # Send the peer id before any room action, so the client can initialize itself.
    await send(ws, {"type": "hello", "peerId": peer_id})

    # Main receive loop: parse each text message as JSON and route by its type.
    async for m in ws:
        if m.type != web.WSMsgType.TEXT:
            continue

        try:
            msg = json.loads(m.data)
        except Exception:
            continue

        t = msg.get("type")

        # ----------------------------
        # AUTH: register / login
        # ----------------------------
        # Auth requests are delegated to the local auth DB socket server.
        # On success, this handler creates a session token stored in SQLite.
        if t == "register":
            username = (msg.get("username") or "").strip()
            password = (msg.get("password") or "")

            try:
                # Validates username/password and stores salted password hash in the auth DB.
                auth_result = auth_register(username, password)
            except Exception:
                await send(ws, {"type": "auth_error", "message": "Auth DB server is unavailable. Check server logs."})
                continue

            if not auth_result.get("ok"):
                await send(ws, {"type": "auth_error", "message": auth_result.get("message", "Registration failed.")})
                continue

            username = auth_result.get("username") or username
            # A session token is returned to the client and used for create/join.
            token = create_session(username)
            authed_user = username
            await send(ws, {"type": "auth_ok", "username": username, "token": token})
            continue

        if t == "login":
            username = (msg.get("username") or "").strip()
            password = (msg.get("password") or "")

            try:
                # Checks the password through the auth DB socket service.
                auth_result = auth_login(username, password)
            except Exception:
                await send(ws, {"type": "auth_error", "message": "Auth DB server is unavailable. Check server logs."})
                continue

            if not auth_result.get("ok"):
                await send(ws, {"type": "auth_error", "message": auth_result.get("message", "Login failed.")})
                continue

            username = auth_result.get("username") or username
            # A session token is returned to the client and used for create/join.
            token = create_session(username)
            authed_user = username
            await send(ws, {"type": "auth_ok", "username": username, "token": token})
            continue

        # ----------------------------
        # Meeting helpers
        # ----------------------------
        # These branches create rooms, join rooms, refresh peer snapshots,
        # and enforce meeting password checks using salted hashes.
        if t == "get_peers" and current_room:
            await send(ws, room_snapshot(current_room))
            continue

        if t == "create":
            username = require_token(msg)
            if not username:
                await send(ws, {"type": "error", "message": "Not authenticated. Please login."})
                continue

            rid = (msg.get("room") or "").strip()
            display_name = (msg.get("name") or display_name).strip() or username
            meeting_password = (msg.get("meeting_password") or "").strip()

            # Blank meeting id means auto-generate a short room id.
            if not rid:
                rid = f"meet-{uuid.uuid4().hex[:8]}"

            if not shared.ROOM_RE.match(rid):
                await send(ws, {"type": "error", "message": "Invalid meeting id."})
                continue

            if room_exists(rid):
                await send(ws, {"type": "error", "message": "Meeting id already exists."})
                continue

            # Store only salted password hash for the room, never the plaintext password.
            salt = os.urandom(16)
            has_pwd = bool(meeting_password)
            pwd_hash = pbkdf2_hash(meeting_password, salt) if has_pwd else ""

            try:
                create_room_meta(rid, peer_id, has_pwd, salt, pwd_hash)
            except sqlite3.IntegrityError:
                await send(ws, {"type": "error", "message": "Meeting id already exists."})
                continue

            room = get_runtime_room(rid)
            room["members"][peer_id] = ws
            room["names"][peer_id] = display_name
            current_room = rid

            await send(ws, {"type": "created", "room": rid, "host": peer_id})
            await send(ws, room_snapshot(rid))
            continue

        if t == "join":
            username = require_token(msg)
            if not username:
                await send(ws, {"type": "error", "message": "Not authenticated. Please login."})
                continue

            rid = (msg.get("room") or "").strip()
            display_name = (msg.get("name") or display_name).strip() or username
            meeting_password = (msg.get("meeting_password") or "").strip()

            room_meta = get_room_meta(rid)
            if not room_meta:
                await send(ws, {"type": "error", "message": "Meeting not found."})
                continue

            if room_meta["has_pwd"]:
                if not meeting_password:
                    await send(ws, {"type": "error", "message": "Meeting password required."})
                    continue
                # Verify meeting password using the room-specific salt and constant-time compare.
                got = pbkdf2_hash(meeting_password, room_meta["salt"])
                if not secure_equal(got, room_meta["pwd_hash"]):
                    await send(ws, {"type": "error", "message": "Wrong meeting password."})
                    continue

            room = get_runtime_room(rid)

            # Remove stale membership entries that point to this same WebSocket.
            stale = [pid for pid, member_ws in room["members"].items() if member_ws is ws]
            for pid in stale:
                room["members"].pop(pid, None)
                room["names"].pop(pid, None)

            current_room = rid
            room["members"][peer_id] = ws
            room["names"][peer_id] = display_name

            await send(ws, {
                "type": "joined",
                "room": rid,
                "self": peer_id,
                "host": room_meta["host_peer_id"],
                "isHost": peer_id == room_meta["host_peer_id"],
            })

            await send(ws, room_snapshot(rid))
            await broadcast(rid, room_snapshot(rid))
            continue

        if t == "kick" and current_room:
            # Host-only action: remove a selected participant.
            room_meta = get_room_meta(current_room)
            room = shared.runtime_rooms.get(current_room)
            if not room_meta or not room:
                continue
            if room_meta["host_peer_id"] == peer_id:
                target = msg.get("peerId")
                if target in room["members"]:
                    await send(room["members"][target], {"type": "kicked"})
                    room["members"].pop(target, None)
                    room["names"].pop(target, None)
                    await broadcast(current_room, {"type": "peer_left", "peerId": target})
                    await broadcast(current_room, room_snapshot(current_room))
            continue

        if t == "transfer_host" and current_room:
            # Host-only action: transfer host ownership to another connected peer.
            room_meta = get_room_meta(current_room)
            room = shared.runtime_rooms.get(current_room)
            if not room_meta or not room:
                continue
            if room_meta["host_peer_id"] == peer_id:
                new_host = msg.get("peerId")
                if new_host and new_host in room["members"]:
                    update_room_host(current_room, new_host)
                    await broadcast(current_room, {
                        "type": "host_changed",
                        "newHost": new_host,
                        "newHostName": room["names"].get(new_host, ""),
                    })
            continue

        if t == "end_meeting" and current_room:
            # Host-only action: notify participants and delete room state.
            room_meta = get_room_meta(current_room)
            if room_meta and room_meta["host_peer_id"] == peer_id:
                await broadcast(current_room, {"type": "meeting_ended"}, exclude=peer_id)
                shared.runtime_rooms.pop(current_room, None)
                delete_room_meta(current_room)
                current_room = None
            continue


        # Relay collaboration/control messages over WebSocket.
        # These are app-level messages: chat, typing, file sync, AI, camera state, etc.
        # If peerId names a specific connected peer, the message is direct;
        # otherwise it is broadcast to everyone except the sender.
        if t in ("chat", "typing", "commit_mode", "edit", "fs_chunk", "fs_full", "fs_del", "fs_mkdir", "cam_state",
                 "ai", "ai_chunk", "ai_stream_start", "ai_stream_token", "ai_stream_end") and current_room:
            room = shared.runtime_rooms.get(current_room)
            if not room:
                continue
            target = msg.get("peerId")
            msg["from"] = peer_id
            if target and target in room["members"] and target != peer_id:
                await send(room["members"][target], msg)
            else:
                await broadcast(current_room, msg, exclude=peer_id)
            continue

        # Commit approval relay: peer -> host or host -> peer.
        # Commit messages are direct because they contain file content and approval state.
        if t in ("commit_request", "commit_response") and current_room:
            room = shared.runtime_rooms.get(current_room)
            if not room:
                continue
            target = msg.get("peerId")
            if target and target in room["members"]:
                msg["from"] = peer_id
                await send(room["members"][target], msg)
            continue

        if t in ("offer", "answer", "ice") and current_room:
            # WebRTC signaling relay: server forwards SDP/ICE but does not handle media.
            room = shared.runtime_rooms.get(current_room)
            if not room:
                continue
            target = msg.get("peerId")
            if target in room["members"]:
                msg["from"] = peer_id
                await send(room["members"][target], msg)
            continue

    # Cleanup on disconnect: remove this peer from runtime room state,
    # notify remaining peers, and delete room metadata if nobody remains.
    if current_room:
        room = shared.runtime_rooms.get(current_room)
        if room:
            room["members"].pop(peer_id, None)
            room["names"].pop(peer_id, None)
            await broadcast(current_room, {"type": "peer_left", "peerId": peer_id})
            await broadcast(current_room, room_snapshot(current_room))
            # Last user left: remove runtime room and persistent metadata.
            if not room["members"]:
                shared.runtime_rooms.pop(current_room, None)
                delete_room_meta(current_room)

    return ws
