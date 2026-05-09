from .shared import *
import difflib
from .shared import _derive_key, _decrypt_msg
from .media import CamTrack, MicTrack, LocalAudioSource, FanoutAudioTrack, SpeakerPlayer, LocalVideoSource

# This file contains the Mesh networking layer for ViewShare.
#
# Mesh is responsible for:
# - Connecting to the signaling server through WebSocket.
# - Creating/joining rooms and receiving room/peer events.
# - Creating WebRTC peer connections for camera and microphone media.
# - Relaying collaboration messages through the server: chat, typing, files,
#   editor edits, commit approval requests, and meeting settings.
# - Receiving remote media tracks and emitting Qt signals to update the UI.
# - Keeping edit shadows so small text edits can be sent as deltas when useful.


class Mesh(QObject):
    """
    Networking and real-time communication controller for one meeting.

    MainWindow uses this class as a clean Qt-signal interface. Mesh hides the
    details of WebSocket signaling, WebRTC peer connections, media tracks,
    relay messages, edit deltas, and commit requests.
    """

    # General connection/room lifecycle signals.
    status         = Signal(str)
    joined         = Signal(bool, str, str, str)
    join_failed    = Signal(str)
    peer_joined    = Signal(str)
    peer_connected = Signal(str)
    peer_left      = Signal(str)
    kicked         = Signal(str)
    # Media and participant UI signals.
    got_video      = Signal(str, bytes, int, int)
    peer_name_upd  = Signal(str, str)
    peer_speaking  = Signal(str, bool)
    # File and editor synchronization signals.
    got_fs_full    = Signal(str, dict)   # full file: (peer_id, {path, text})
    got_fs_del     = Signal(str, dict)
    got_fs_mkdir   = Signal(str, dict)   # mkdir: (peer_id, {path})
    peer_cam_state = Signal(str, bool)   # pid, enabled
    got_edit       = Signal(str, str, str)  # (peer_id, rel_path, full_text)
    got_edit_resync_request = Signal(str, str)  # (requester_peer_id, rel_path)
    # Chat, typing, AI, and permission/commit signals.
    got_chat       = Signal(str, str)
    got_typing     = Signal(str, str, int, str)  # peer_id, rel_path, line, name
    got_ai         = Signal(str, str, str)
    commit_mode_changed  = Signal(bool, list)        # enabled, restricted_peer_ids
    got_commit_request   = Signal(str, str, str, str, str)   # peer_id, commit_id, rel, text, old_text
    got_commit_response  = Signal(bool, str, str, str)  # accepted, commit_id, rel, text
    host_changed         = Signal(str, str)          # new_host_pid, new_host_name
    meeting_ended        = Signal()                  # host ended the meeting
    ai_token             = Signal(str)               # streamed token from AI agent
    got_ai_stream_start  = Signal(str, str, str)      # msg_id, asker, prompt
    got_ai_stream_token  = Signal(str, str)           # msg_id, chunk
    got_ai_stream_end    = Signal(str)                # msg_id

    def __init__(self, url, room, name, mpw, token, create):
        """Store meeting credentials, initialize networking state, and prepare media helpers."""
        super().__init__()
        # Normalize the signaling URL and store the room/user values from the lobby.
        self.url=normalize_ws_url(url); self.room=room.strip(); self.name=name
        self.mpw=(mpw or "").strip(); self.token=token or ""; self.create=create
        self.peer_id: Optional[str]=None; self.peer_names: Dict[str,str]={}
        # WebSocket session used for signaling and app-level collaboration relay.
        self.ws=None; self.http: Optional[ClientSession]=None
        # One RTCPeerConnection per remote peer; channels are kept for compatibility.
        self.pcs: Dict[str,RTCPeerConnection]={}
        self.channels: Dict[str,Any]={}; self.pending: List[dict]=[]
        self.local_video: Optional[CamTrack]=None
        self.local_audio: Optional[MicTrack]=None
        # SpeakerPlayer plays incoming remote audio frames without blocking asyncio.
        self.speaker=SpeakerPlayer()
        self.is_host=False; self.host_id=""
        self._task: Optional[asyncio.Task]=None; self._seen: Set[str]=set()
        self._video_emit_at: Dict[str, float] = {}
        self._audio_activity_at: Dict[str, float] = {}
        # edit_shadow stores the last known text per file, used for delta generation/resync.
        self._edit_shadow: Dict[str, str] = {}
        # Derive AES-256-GCM key from meeting password + room id.
        # All P2P datachannel messages are encrypted with this key.
        self._enc_key: bytes = _derive_key(self.mpw, self.room)
        self._chunk_size: int = 48 * 1024  # stay safely below RTCDataChannel message limits

    async def start(self):
        """
        Start local media, connect to the signaling server, and request create/join.

        The actual WebRTC peer connections are created later after peer lists,
        offers, answers, and ICE candidates arrive from the server.
        """
        if self._task and not self._task.done(): return
        if not self.token: self.join_failed.emit("Not authenticated."); return
        # Local media sources are created once and then fanned out to each peer connection.
        self.local_video = LocalVideoSource()
        self.local_audio = LocalAudioSource()   # fanout audio source
        self.local_video.start()   # begin reading from webcam
        self.local_audio.start()   # begin reading from mic
        # ClientSession owns the WebSocket connection to the signaling server.
        self.http = ClientSession()
        try:
            self.ws = await self.http.ws_connect(self.url, ssl=ssl_context_for_url(self.url))
        except Exception as e:
            self.join_failed.emit(format_ws_connect_error(self.url, e))
            return
        self._task = asyncio.create_task(self._ws_loop())
        # Authenticate and either create a new room or join an existing one.
        await self._ws_send({"type": "create" if self.create else "join",
                             "room": self.room, "name": self.name,
                             "meeting_password": self.mpw, "token": self.token})

    async def stop(self):
        """Close media sources, peer connections, data channels, WebSocket, and HTTP session."""
        try: self.speaker.stop()
        except Exception: pass
        try:
            if self.local_audio: self.local_audio.stop()
        except Exception: pass
        try:
            if self.local_video: self.local_video.stop()
        except Exception: pass
        for pc in list(self.pcs.values()):
            try: await pc.close()
            except Exception: pass
        self.pcs.clear(); self.channels.clear()
        try:
            if self.ws: await self.ws.close()
        except Exception: pass
        try:
            if self.http: await self.http.close()
        except Exception: pass

    async def kick(self, pid):
        """Ask the signaling server to remove a peer from the room."""
        await self._ws_send({"type":"kick","peerId":pid,"token":self.token})

    async def _ws_send(self, d):
        """Send a JSON message to the signaling server if the WebSocket is open."""
        if not self.ws or self.ws.closed: return
        try: await self.ws.send_str(json.dumps(d))
        except Exception as e: print("WS send:", e)

    def _schedule_coro(self, coro) -> bool:
        """Schedule a coroutine safely from both asyncio and Qt callback contexts."""
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(coro)
            return True
        except RuntimeError:
            pass
        except Exception:
            try:
                coro.close()
            except Exception:
                pass
            return False
        try:
            loop = asyncio.get_event_loop()
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(coro, loop=loop))
            return True
        except Exception:
            try:
                coro.close()
            except Exception:
                pass
            return False

    def _schedule_ws_send(self, payload: dict) -> bool:
        return self._schedule_coro(self._ws_send(payload))

    async def _ws_loop(self):
        """Continuously read messages from the signaling WebSocket and dispatch them."""
        try:
            async for m in self.ws:
                if m.type == WSMsgType.ERROR:
                    self.status.emit(f"WS error: {m.data}")
                    break
                if m.type == WSMsgType.CLOSED:
                    break
                if m.type != WSMsgType.TEXT: continue
                try: await self._handle(json.loads(m.data))
                except Exception as e:
                    import traceback; traceback.print_exc()
        except asyncio.CancelledError: pass
        except Exception as e:
            self.status.emit(f"WS disconnected: {e}")

    async def _handle(self, msg):
        """Handle one signaling/relay message received from the server."""
        # Every server/relay message is routed by its type field.
        t = msg.get("type")
        if t=="error": self.join_failed.emit(msg.get("message","Failed"))
        elif t=="hello":
            self.peer_id=msg.get("peerId")
            if self.peer_id: self.peer_names[self.peer_id]=self.name
        elif t in ("created","joined"):
            # Server confirms that we are inside the room and tells us who the host is.
            self.room=msg.get("room",self.room)
            self.is_host=(t=="created" or bool(msg.get("isHost")))
            self.host_id=msg.get("host","") or (self.peer_id or "")
            self.joined.emit(self.is_host,self.host_id,self.room,self.peer_id or "")
        elif t=="peers_snapshot":
            # Snapshot contains currently connected peers; create missing peer connections.
            for pid,name in (msg.get("peers") or {}).items():
                if pid==self.peer_id: continue
                already_known = pid in self.peer_names
                self.peer_names[pid]=name
                QTimer.singleShot(0, lambda p=pid,n=name: self.peer_name_upd.emit(p,n))
                # Only emit peer_joined (which triggers "X joined" chat + tile creation)
                # when this peer is genuinely new to us — not on every snapshot refresh.
                if not already_known:
                    QTimer.singleShot(0, lambda p=pid: self.peer_joined.emit(p))
                if self.peer_id: await self._ensure(pid, self.peer_id<pid)
        elif t=="peer_left":
            pid=msg.get("peerId")
            if pid: await self._drop(pid); self.peer_left.emit(pid)
        elif t=="kicked": self.kicked.emit(self.room); await self.stop()
        elif t=="host_changed":
            new_host = msg.get("newHost","")
            new_name = msg.get("newHostName","")
            self.host_id = new_host
            if self.peer_id == new_host:
                self.is_host = True
            QTimer.singleShot(0, lambda h=new_host,n=new_name: self.host_changed.emit(h,n))
        elif t=="meeting_ended":
            QTimer.singleShot(0, self.meeting_ended.emit)
        elif t=="chat":
            mid=msg.get("id")
            if mid and mid in self._seen:
                return
            if mid:
                self._seen.add(mid)
            QTimer.singleShot(0, lambda n=msg.get("name","?"),tx=msg.get("text",""): self.got_chat.emit(n,tx))
        elif t=="typing":
            frm = msg.get("from", msg.get("peerId", "")) or ""
            rel = msg.get("file", "")
            line = int(msg.get("line", 0) or 0)
            nm = msg.get("name", self.peer_names.get(frm, frm[:8] if frm else "?"))
            if frm and rel:
                QTimer.singleShot(0, lambda p=frm,r=rel,ln=line,n=nm: self.got_typing.emit(p,r,ln,n))
        elif t=="cam_state":
            pid2 = msg.get("from", msg.get("peerId", "")) or ""
            enabled = bool(msg.get("enabled", True))
            if pid2:
                QTimer.singleShot(0, lambda p=pid2,e=enabled: self.peer_cam_state.emit(p,e))
        elif t=="edit":
            frm = msg.get("from", msg.get("peerId", "")) or ""
            rel = (msg.get("file", "") or "").replace("\\", "/")
            text2 = msg.get("text", "")
            if frm and rel:
                self._edit_shadow[rel] = text2
                QTimer.singleShot(0, lambda p=frm,r=rel,tx=text2: self.got_edit.emit(p,r,tx))
        elif t=="edit_delta":
            frm = msg.get("from", msg.get("peerId", "")) or ""
            rel = (msg.get("file", "") or "").replace("\\", "/")
            if frm and rel:
                base_text = self._edit_shadow.get(rel, "")
                if self._text_hash(base_text) == (msg.get("base_hash", "") or ""):
                    try:
                        text2 = self._apply_edit_ops(base_text, msg.get("ops") or [])
                    except Exception:
                        text2 = None
                    if text2 is not None and self._text_hash(text2) == (msg.get("new_hash", "") or self._text_hash(text2)):
                        self._edit_shadow[rel] = text2
                        QTimer.singleShot(0, lambda p=frm,r=rel,tx=text2: self.got_edit.emit(p,r,tx))
                    else:
                        self._schedule_ws_send({"type":"edit_resync_request","peerId":frm,"file":rel,"token":self.token})
                else:
                    self._schedule_ws_send({"type":"edit_resync_request","peerId":frm,"file":rel,"token":self.token})
        elif t=="edit_resync_request":
            frm = msg.get("from", msg.get("peerId", "")) or ""
            rel = (msg.get("file", "") or "").replace("\\", "/")
            if frm and rel:
                QTimer.singleShot(0, lambda p=frm,r=rel: self.got_edit_resync_request.emit(p,r))
        elif t=="commit_mode":
            enabled = bool(msg.get("enabled", False))
            restricted = msg.get("restricted") or []
            QTimer.singleShot(0, lambda e=enabled,r=restricted: self.commit_mode_changed.emit(e,r))
        elif t=="fs_full":
            frm = msg.get("from", msg.get("peerId", "")) or ""
            rel = msg.get("path", "")
            text2 = msg.get("text", "")
            if frm and rel:
                QTimer.singleShot(0, lambda p=frm,r=rel,tx=text2: self.got_fs_full.emit(p,{"path":r,"text":tx}))
        elif t=="fs_chunk":
            frm = msg.get("from", msg.get("peerId", "")) or ""
            rel = msg.get("path", "")
            text2 = msg.get("text", "")
            if frm and rel:
                QTimer.singleShot(0, lambda p=frm,r=rel,tx=text2: self.got_fs_full.emit(p,{"path":r,"text":tx}))
        elif t=="fs_del":
            frm = msg.get("from", msg.get("peerId", "")) or ""
            path = msg.get("path", "")
            if frm and path:
                QTimer.singleShot(0, lambda p=frm,ph=path: self.got_fs_del.emit(p,{"path":ph}))
        elif t=="fs_mkdir":
            frm = msg.get("from", msg.get("peerId", "")) or ""
            path = msg.get("path", "")
            if frm and path:
                QTimer.singleShot(0, lambda p=frm,ph=path: self.got_fs_mkdir.emit(p,{"path":ph}))
        elif t=="ai":
            return
        elif t=="ai_stream_start":
            return
        elif t=="ai_stream_token":
            return
        elif t=="ai_stream_end":
            return
        elif t=="commit_request":
            # Arrives at host over WS relay from server
            frm=msg.get("from",""); cid=msg.get("commit_id","")
            rel=msg.get("file",""); text=msg.get("text",""); old_text=msg.get("old_text","")
            QTimer.singleShot(0, lambda p=frm,c=cid,r=rel,tx=text,ox=old_text:
                              self.got_commit_request.emit(p,c,r,tx,ox))
        elif t=="commit_response":
            # Arrives at requester over WS relay from server
            accepted=bool(msg.get("accepted",False)); cid=msg.get("commit_id","")
            rel=msg.get("file",""); text=msg.get("text","")
            QTimer.singleShot(0, lambda a=accepted,c=cid,r=rel,tx=text:
                              self.got_commit_response.emit(a,c,r,tx))
        elif t=="offer":
            # Remote peer started WebRTC negotiation; answer with our local description.
            frm=msg.get("from")
            if not frm: return
            await self._ensure(frm,False)
            pc=self.pcs[frm]
            await pc.setRemoteDescription(RTCSessionDescription(msg["sdp"],"offer"))
            ans=await pc.createAnswer(); await pc.setLocalDescription(ans)
            await self._ws_send({"type":"answer","peerId":frm,"sdp":pc.localDescription.sdp,"token":self.token})
        elif t=="answer":
            # Remote peer answered our offer; complete the local peer connection setup.
            frm=msg.get("from"); pc=self.pcs.get(frm)
            if pc and frm: await pc.setRemoteDescription(RTCSessionDescription(msg["sdp"],"answer"))
        elif t=="ice":
            # ICE candidates help WebRTC find a working network path between peers.
            frm=msg.get("from"); cand=msg.get("candidate")
            if not frm or not cand: return
            if frm not in self.pcs: await self._ensure(frm,False)
            pc=self.pcs.get(frm)
            if pc:
                try:
                    c=candidate_from_sdp(cand["candidate"])
                    c.sdpMid=cand.get("sdpMid"); c.sdpMLineIndex=cand.get("sdpMLineIndex")
                    await pc.addIceCandidate(c)
                except Exception: pass

    async def _ensure(self, peer, offer):
        """Create and wire a WebRTC peer connection to a remote peer if needed."""
        if peer in self.pcs:
            return  # already connected — don't re-fire peer_joined
        # STUN/TURN configuration used by WebRTC to establish peer connectivity.
        cfg = RTCConfiguration([
            # Multiple STUN servers for redundancy
            RTCIceServer(urls="stun:stun.l.google.com:19302"),
            RTCIceServer(urls="stun:stun1.l.google.com:19302"),
            RTCIceServer(urls="stun:stun2.l.google.com:19302"),
            # Free public TURN relay — fallback when direct P2P is blocked
            RTCIceServer(
                urls="turn:openrelay.metered.ca:80",
                username="openrelayproject",
                credential="openrelayproject",
            ),
            RTCIceServer(
                urls="turn:openrelay.metered.ca:443",
                username="openrelayproject",
                credential="openrelayproject",
            ),
        ])
        # Store the connection immediately so later ICE/answer messages can find it.
        pc = RTCPeerConnection(cfg); self.pcs[peer] = pc
        # peer_joined will be emitted from _wire() when the datachannel opens
        if self.local_video:
            pc.addTrack(self.local_video.make_track())
        if self.local_audio:
            pc.addTrack(self.local_audio.make_track())  # one FanoutAudioTrack per PC

        # Send local ICE candidates back to the signaling server for the remote peer.
        @pc.on("icecandidate")
        async def on_ice(ev):
            if ev.candidate:
                await self._ws_send({"type":"ice","peerId":peer,"token":self.token,
                    "candidate":{"sdpMid":ev.candidate.sdpMid,"sdpMLineIndex":ev.candidate.sdpMLineIndex,
                                 "candidate":ev.candidate.to_sdp()}})

        # Datachannel is wired for compatibility, but app collaboration now uses WS relay.
        @pc.on("datachannel")
        def on_dc(ch): self.channels[peer]=ch; self._wire(peer,ch)

        # Incoming remote media tracks are consumed by background receiver tasks.
        @pc.on("track")
        def on_track(tr):
            if tr.kind=="video": asyncio.create_task(self._recv_video(peer,tr))
            elif tr.kind=="audio": asyncio.create_task(self._recv_audio(peer,tr))

        if offer:
            # Deterministic offerer: one side creates the datachannel and sends the SDP offer.
            ch=pc.createDataChannel("mesh"); self.channels[peer]=ch; self._wire(peer,ch)
            off=await pc.createOffer(); await pc.setLocalDescription(off)
            await self._ws_send({"type":"offer","peerId":peer,"sdp":pc.localDescription.sdp,"token":self.token})

    async def _recv_video(self, peer, track):
        """Throttle UI video updates so decoding does not flood the Qt thread."""
        # Limit UI video updates to about 15 FPS to avoid flooding the Qt thread.
        min_interval = 1.0 / 15.0
        try:
            while True:
                frame = await track.recv()
                now = time.time()
                last = self._video_emit_at.get(peer, 0.0)
                if (now - last) < min_interval:
                    continue
                img = frame.to_ndarray(format="rgb24")
                h, w, _ = img.shape
                self._video_emit_at[peer] = now
                rgb = img.tobytes()
                QTimer.singleShot(0, partial(self.got_video.emit, peer, rgb, w, h))
        except Exception:
            pass

    async def _recv_audio(self, peer, track):
        """Receive remote audio frames, play them locally, and detect voice activity."""
        print(f"🎧 _recv_audio started for peer {peer[:8]}")
        try:
            frame_count = 0
            while True:
                frame = await track.recv()
                frame_count += 1
                if frame_count == 1:
                    print(f"🎧 First frame from {peer[:8]}: "
                          f"fmt={frame.format.name} layout={frame.layout.name} "
                          f"rate={frame.sample_rate} samples={frame.samples}")
                self.speaker.play(frame)
                try:
                    raw = bytes(frame.planes[0])
                    arr = np.frombuffer(raw, dtype=np.int16)
                    if arr.size:
                        level = float(np.mean(np.abs(arr.astype(np.int32))))
                    else:
                        level = 0.0
                    speaking = level > 180
                except Exception:
                    speaking = False
                now = time.time()
                last_emit = self._audio_activity_at.get(peer, 0.0)
                if speaking and (now - last_emit) >= 0.12:
                    self._audio_activity_at[peer] = now
                    QTimer.singleShot(0, partial(self.peer_speaking.emit, peer, True))
        except Exception as e:
            print(f"🎧 _recv_audio ended for {peer[:8]}: {e}")
            QTimer.singleShot(0, partial(self.peer_speaking.emit, peer, False))

    def _wire(self, peer, ch):
        """Attach datachannel handlers and emit peer-ready signals."""
        # Per-peer reassembly buffers for chunked transfers.
        _chunk_buf: Dict[str, List] = {}   # rel -> list of (idx, text) tuples
        _ai_chunk_buf: Dict[str, Dict[str, Any]] = {}   # msg id -> {meta, parts}
        # App-level collaboration traffic uses the WebSocket relay, not RTC datachannels.
        # Keep the datachannel open only for compatibility / media setup.
        if self.pending:
            pending = list(self.pending)
            self.pending.clear()
            for m in pending:
                self._schedule_ws_send({**m, "token": self.token})
        QTimer.singleShot(0, lambda p=peer: self.peer_joined.emit(p))
        QTimer.singleShot(0, lambda p=peer: self.peer_connected.emit(p))

        @ch.on("close")
        def on_close():
            self.channels.pop(peer, None)
            # Only fire peer_left if this is actually a remote peer, not ourselves
            if peer != self.peer_id:
                self.peer_left.emit(peer)

        @ch.on("message")
        def on_msg(message):
            if not isinstance(message, str): return
            try:
                raw = json.loads(message)
                # Decrypt encrypted envelope {"e": "<ciphertext>"} if present.
                if "e" in raw and len(raw) == 1:
                    try:
                        plaintext = _decrypt_msg(self._enc_key, raw["e"])
                        msg = json.loads(plaintext)
                    except Exception:
                        return   # tampered / wrong key — drop silently
                else:
                    msg = raw   # unencrypted legacy message (graceful fallback)
            except Exception: return
            t=msg.get("type")
            if t=="hello_name":
                pid=msg.get("peerId",peer); nm=msg.get("name",peer)
                already=pid in self.peer_names; self.peer_names[pid]=nm
                # Only announce as new if we hadn't seen this peer before
                if not already:
                    QTimer.singleShot(0, lambda p=pid: self.peer_joined.emit(p))
                QTimer.singleShot(0, lambda p=pid,n=nm: self.peer_name_upd.emit(p,n))
            elif t=="peer_list":
                for pid,nm in (msg.get("peers") or {}).items():
                    if pid and pid!=self.peer_id:
                        already_listed = pid in self.peer_names
                        self.peer_names[pid]=nm
                        if not already_listed:
                            QTimer.singleShot(0, lambda p=pid: self.peer_joined.emit(p))
                        QTimer.singleShot(0, lambda p=pid,n=nm: self.peer_name_upd.emit(p,n))
            elif t=="chat":
                mid=msg.get("id")
                if mid and mid in self._seen: return
                if mid: self._seen.add(mid)
                QTimer.singleShot(0, lambda n=msg.get("name","?"),tx=msg.get("text",""): self.got_chat.emit(n,tx))
            elif t=="ai":
                return
            elif t=="ai_stream_start":
                return
            elif t=="ai_stream_token":
                return
            elif t=="ai_stream_end":
                return
            elif t=="ai_chunk":
                mid = msg.get("id", "")
                idx = int(msg.get("idx", 0))
                total = int(msg.get("total", 1))
                part = msg.get("part", "")
                if not mid:
                    return
                buf = _ai_chunk_buf.setdefault(mid, {
                    "asker": msg.get("asker", "?"),
                    "prompt": msg.get("prompt", ""),
                    "parts": {},
                    "total": total,
                })
                buf["parts"][idx] = part
                if len(buf["parts"]) >= buf["total"]:
                    if mid in self._seen:
                        _ai_chunk_buf.pop(mid, None)
                        return
                    self._seen.add(mid)
                    answer = "".join(buf["parts"].get(i, "") for i in range(buf["total"]))
                    asker = buf.get("asker", "?")
                    prompt = buf.get("prompt", "")
                    _ai_chunk_buf.pop(mid, None)
                    QTimer.singleShot(0, lambda a=asker,p2=prompt,ans=answer: self.got_ai.emit(a,p2,ans))
            elif t=="cam_state":
                pid2=msg.get("peerId",peer); enabled=bool(msg.get("enabled",True))
                QTimer.singleShot(0, lambda p=pid2,e=enabled: self.peer_cam_state.emit(p,e))
            elif t=="edit":
                rel=(msg.get("file","") or "").replace("\\", "/"); text=msg.get("text",""); nm=msg.get("name",peer)
                self._edit_shadow[rel] = text
                QTimer.singleShot(0, lambda p=peer,r=rel,tx=text: self.got_edit.emit(p,r,tx))
            elif t=="edit_delta":
                rel=(msg.get("file","") or "").replace("\\", "/")
                base_text = self._edit_shadow.get(rel, "")
                if self._text_hash(base_text) == (msg.get("base_hash", "") or ""):
                    try:
                        text = self._apply_edit_ops(base_text, msg.get("ops") or [])
                    except Exception:
                        text = None
                    if text is not None and self._text_hash(text) == (msg.get("new_hash", "") or self._text_hash(text)):
                        self._edit_shadow[rel] = text
                        QTimer.singleShot(0, lambda p=peer,r=rel,tx=text: self.got_edit.emit(p,r,tx))
                    else:
                        self._schedule_ws_send({"type":"edit_resync_request","peerId":peer,"file":rel,"token":self.token})
                else:
                    self._schedule_ws_send({"type":"edit_resync_request","peerId":peer,"file":rel,"token":self.token})
            elif t=="edit_resync_request":
                rel=(msg.get("file","") or "").replace("\\", "/")
                QTimer.singleShot(0, lambda p=peer,r=rel: self.got_edit_resync_request.emit(p,r))
            elif t=="commit_mode":
                enabled=bool(msg.get("enabled",False))
                restricted=msg.get("restricted") or []
                QTimer.singleShot(0, lambda e=enabled,r=restricted: self.commit_mode_changed.emit(e,r))
            elif t=="commit_request":
                # Host receives this; relay to MainWindow
                cid=msg.get("commit_id",""); rel=msg.get("file",""); text=msg.get("text","")
                old_text=msg.get("old_text","")
                QTimer.singleShot(0, lambda p=peer,c=cid,r=rel,tx=text,ox=old_text: self.got_commit_request.emit(p,c,r,tx,ox))
            elif t=="commit_response":
                # Peer receives acceptance/rejection from host
                accepted=bool(msg.get("accepted",False)); cid=msg.get("commit_id","")
                rel=msg.get("file",""); text=msg.get("text","")
                QTimer.singleShot(0, lambda a=accepted,c=cid,r=rel,tx=text: self.got_commit_response.emit(a,c,r,tx))
            elif t=="fs_full":
                _rel=msg.get("path",""); _txt=msg.get("text","")
                QTimer.singleShot(0, lambda p=peer,r=_rel,tx=_txt: self.got_fs_full.emit(p,{"path":r,"text":tx}))
            elif t=="fs_chunk":
                _rel   = msg.get("path","")
                _idx   = msg.get("idx", 0)
                _total = msg.get("total", 1)
                _part  = msg.get("text","")
                if not _rel: return
                if _rel not in _chunk_buf:
                    _chunk_buf[_rel] = []
                _chunk_buf[_rel].append((_idx, _part))
                if len(_chunk_buf[_rel]) == _total:
                    # All chunks received — reassemble in order
                    ordered = sorted(_chunk_buf.pop(_rel), key=lambda x: x[0])
                    full_text = "".join(p for _, p in ordered)
                    QTimer.singleShot(0, lambda p=peer,r=_rel,tx=full_text:
                                      self.got_fs_full.emit(p, {"path": r, "text": tx}))
            elif t=="fs_del":
                _path=msg.get("path","")
                QTimer.singleShot(0, lambda p=peer,ph=_path: self.got_fs_del.emit(p,{"path":ph}))
            elif t=="fs_mkdir":
                _path=msg.get("path","")
                QTimer.singleShot(0, lambda p=peer,ph=_path: self.got_fs_mkdir.emit(p,{"path":ph}))

    def _safe_dc_send(self, ch, payload: str) -> bool:
        """App-level RTC datachannel sending is disabled; collaboration messages go through the WebSocket relay."""
        return False

    async def _drop(self, peer):
        """Close and remove one peer connection and associated channel state."""
        ch=self.channels.pop(peer,None)
        try:
            if ch: ch.close()
        except Exception: pass
        pc=self.pcs.pop(peer,None)
        if pc:
            # Remove this peer's FanoutVideoTracks from the shared source before
            # closing the PC — prevents the source loop from blocking on a dead queue
            if self.local_video:
                sender_tracks = {s.track for s in pc.getSenders() if s.track is not None}
                self.local_video._tracks = [
                    t for t in self.local_video._tracks if t not in sender_tracks
                ]
            try:
                await pc.close()
            except Exception: pass
        # Clear from peer_names so a rejoin with a new peer_id is treated as fresh
        self.peer_names.pop(peer, None)

    def broadcast(self, d):
        """Send an app-level message to all peers through the WebSocket relay."""
        if not d:
            return
        payload = dict(d)
        if self.peer_id and not payload.get("peerId"):
            payload["peerId"] = self.peer_id
        # In this build, collaboration traffic goes through the WebSocket relay.
        if self.ws and not self.ws.closed:
            self._schedule_ws_send({**payload, "token": self.token})
        else:
            self.pending.append(payload)

    def send_to(self, peer, d):
        """Send an app-level message to one peer through the WebSocket relay."""
        if not peer or not d:
            return
        payload = dict(d)
        if self.peer_id and not payload.get("peerId"):
            payload["peerId"] = self.peer_id
        self._schedule_ws_send({**payload, "peerId": peer, "token": self.token})

    def send_chat(self, name, text):
        """Broadcast a chat message with a unique id for duplicate suppression."""
        if not self.peer_id:
            return
        p={"type":"chat","peerId":self.peer_id,"name":name,"text":text,"id":f"chat-{self.peer_id}-{time.time()}"}
        self._seen.add(p["id"])
        self.broadcast(p)

    def send_typing(self, file_rel: str, line: int, name: str):
        """Broadcast a typing indicator for the current file and line."""
        if not self.peer_id or not file_rel:
            return
        self.broadcast({"type":"typing","peerId":self.peer_id,"file":file_rel,"line":int(line or 0),"name":name or self.name})

    def _send_chunked(self, peer: str, base_payload: dict, text_key: str, text: str):
        """Send a payload containing text; kept as a compatibility helper."""
        payload = dict(base_payload)
        payload[text_key] = text or ""
        self.send_to(peer, payload)
        return True

    def broadcast_ai_stream_start(self, mid, asker, prompt):
        """Disabled: peer-visible AI streaming is intentionally not broadcast in this build."""
        # Peer-visible AI streaming is intentionally disabled in this build.
        # Only the final user-facing AI result is broadcast to avoid leaking
        # internal edit prompts and to prevent duplicate/empty AI bubbles.
        return

    def broadcast_ai_stream_token(self, mid, chunk):
        """Disabled: AI stream tokens are not broadcast to peers in this build."""
        return

    def broadcast_ai_stream_end(self, mid):
        """Disabled: AI stream endings are not broadcast to peers in this build."""
        return

    def broadcast_ai(self, asker, prompt, answer, mid=None):
        """Broadcast the completed AI answer to all participants."""
        if not self.peer_id:
            return
        mid = mid or f"ai-{self.peer_id}-{time.time()}"
        self._seen.add(mid)
        # App collaboration traffic is WS-only in this build. Send the completed AI
        # result directly through the server relay so every participant sees it.
        self.broadcast({
            "type": "ai",
            "peerId": self.peer_id,
            "asker": asker,
            "prompt": prompt,
            "answer": answer,
            "id": mid,
        })


    @staticmethod
    def _text_hash(text: str) -> str:
        return hashlib.sha1((text or "").encode("utf-8", errors="replace")).hexdigest()

    @staticmethod
    def _make_edit_ops(old_text: str, new_text: str) -> list:
        old_text = old_text or ""
        new_text = new_text or ""
        # SequenceMatcher on large texts is expensive enough to freeze/crash the app.
        # For large files, force the caller to use full-text sync instead of diffing.
        if max(len(old_text), len(new_text)) >= 80_000:
            return []
        ops = []
        sm = difflib.SequenceMatcher(None, old_text, new_text, autojunk=False)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                continue
            ops.append({"tag": tag, "i1": i1, "i2": i2, "text": new_text[j1:j2]})
            if len(ops) > 64:
                return []
        return ops

    @staticmethod
    def _apply_edit_ops(base_text: str, ops: list) -> str:
        base_text = base_text or ""
        out = []
        pos = 0
        for op in ops or []:
            i1 = int(op.get("i1", pos))
            i2 = int(op.get("i2", i1))
            tag = op.get("tag", "")
            if i1 < pos or i1 > len(base_text) or i2 < i1 or i2 > len(base_text):
                raise ValueError("invalid delta range")
            out.append(base_text[pos:i1])
            if tag in ("replace", "insert"):
                out.append(op.get("text", ""))
            elif tag == "delete":
                pass
            else:
                raise ValueError(f"invalid delta tag: {tag}")
            pos = i2
        out.append(base_text[pos:])
        return "".join(out)

    def send_edit(self, file_rel: str, text: str):
        """
        Broadcast a text edit.

        Small changes may be sent as edit_delta messages if the delta is
        significantly smaller than the full file. Large files or large jumps
        fall back to full-text sync to avoid expensive diffing and resync bugs.
        """
        rel = (file_rel or "").replace("\\", "/")
        new_text = text or ""
        old_text = self._edit_shadow.get(rel, "")

        if not rel:
            return

        old_len = len(old_text)
        new_len = len(new_text)
        changed_span = abs(new_len - old_len)
        max_len = max(old_len, new_len)

        # Large texts or large jumps should avoid SequenceMatcher and delta payload churn.
        force_full = (
            max_len >= 80_000 or
            changed_span >= 8_000 or
            new_len >= 500_000
        )

        if not force_full:
            base_hash = self._text_hash(old_text)
            new_hash = self._text_hash(new_text)
            ops = self._make_edit_ops(old_text, new_text)
            use_delta = bool(old_text or new_text) and bool(ops) and len(ops) <= 64
            if use_delta:
                payload = {
                    "type": "edit_delta",
                    "file": rel,
                    "base_hash": base_hash,
                    "new_hash": new_hash,
                    "ops": ops,
                    "name": self.name,
                }
                raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
                full_raw = json.dumps({"type":"edit","file":rel,"text":new_text,"name":self.name}, separators=(",", ":"), ensure_ascii=False)
                if len(raw) < len(full_raw) * 0.92:
                    self.broadcast(payload)
                    self._edit_shadow[rel] = new_text
                    return

        self.broadcast({"type":"edit","file":rel,"text":new_text,"name":self.name})
        self._edit_shadow[rel] = new_text

    def send_commit_request(self, host_id: str, commit_id: str, file_rel: str, text: str, old_text: str = ""):
        """Send a commit-approval request to the host via the WebSocket relay."""
        payload = {
            "type": "commit_request",
            "commit_id": commit_id,
            "file": file_rel,
            "text": text,
            "old_text": old_text,
            "peerId": self.peer_id,
        }
        self._schedule_ws_send({**payload, "peerId": host_id, "token": self.token})

    def send_full_file(self, peer: str, rel: str, text: str):
        """Send a complete file directly to one peer over the relay."""
        self.send_to(peer, {"type": "fs_full", "path": rel, "text": text or ""})
