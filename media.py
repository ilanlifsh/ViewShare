from .shared import *
from .shared import _AUDIO_EXECUTOR
from .editor import AvatarLabel

# This file contains media and filesystem helper classes for ViewShare.
#
# Main responsibilities:
# - VideoTile: square participant tile that shows avatar/video and speaking glow.
# - FloatingCameraWindow: pop-out camera window opened by double-clicking a tile.
# - LocalAudioSource/FanoutAudioTrack: read one microphone source and fan it out
#   to multiple WebRTC peer connections.
# - SpeakerPlayer: play incoming remote audio without blocking the asyncio loop.
# - LocalVideoSource/FanoutVideoTrack: read one webcam source and fan it out to
#   multiple WebRTC peer connections.
# - FsHandler: small watchdog adapter that forwards file events to a callback.


class VideoTile(QFrame):
    """
    UI tile for one participant's camera area.

    The tile shows either:
    - an AvatarLabel when the camera is disabled or no valid frame exists, or
    - a cropped square video frame when camera frames arrive.

    It also renders a green speaking border that pulses when voice activity is
    detected, and emits double_clicked so the main window can open a pop-out
    camera window.
    """

    # Emits the peer_id when the tile is double-clicked.
    double_clicked = Signal(str)

    def __init__(self, title: str, peer_id: str = "", parent=None):
        """Create the participant tile, avatar view, video view, and speaking timer."""
        super().__init__(parent)
        # Display title and peer identifier used by MainWindow.
        self.title = title; self.peer_id = peer_id
        self._speaking = False; self.last_frame_ts = 0.0
        self._last_render_ts = 0.0
        self._last_size = QSize()

        # Speaking indicator: lights green instantly, fades 800 ms after last voice
        self._speak_level  = 0.0      # 0.0 – 1.0 current brightness
        self._speak_timer  = QTimer(self)
        self._speak_timer.setInterval(30)   # 30 ms tick → ~33 fps fade
        self._speak_timer.timeout.connect(self._fade_tick)

        self.setMinimumSize(180, 200)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        # QLabel used for rendered RGB video frames.
        self.video = QLabel()
        self.video.setAlignment(Qt.AlignCenter)
        self.video.setStyleSheet("background:transparent;border:none;")
        self.video.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        # Avatar fallback shown when no camera frame is available.
        av_w = QWidget(); av_w.setStyleSheet("background:transparent;")
        avl = QVBoxLayout(av_w); avl.setAlignment(Qt.AlignCenter)
        self.avatar = AvatarLabel(title, 72)
        self.no_cam = QLabel("No camera"); self.no_cam.setStyleSheet("color:#484f58;font-size:10px;")
        self.no_cam.setAlignment(Qt.AlignCenter)
        avl.addWidget(self.avatar, 0, Qt.AlignCenter)
        avl.addWidget(self.no_cam, 0, Qt.AlignCenter)

        # Stack switches between avatar page index 0 and video page index 1.
        self._stack = QStackedLayout()
        self._stack.setContentsMargins(0,0,0,0)
        self._stack.addWidget(av_w)
        self._stack.addWidget(self.video)

        # Name bar shown under the avatar/video area.
        self.name_lbl = QLabel(title)
        self.name_lbl.setAlignment(Qt.AlignCenter)
        self.name_lbl.setFixedHeight(24)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0,0,0,0); outer.setSpacing(0)
        outer.addLayout(self._stack, 1)
        outer.addWidget(self.name_lbl)

        self._style(False)

    def _fade_tick(self):
        """Called every 30 ms to decay the speaking glow."""
        self._speak_level = max(0.0, self._speak_level - 0.045)   # ~800 ms to zero
        self._apply_level()
        if self._speak_level <= 0.0:
            self._speak_timer.stop()
            self._speaking = False

    def _apply_level(self):
        """Paint the border and name bar according to current speak level (0–1)."""
        lvl = self._speak_level
        if lvl <= 0.0:
            self.setStyleSheet(
                "QFrame{background:#0d1117;border:1px solid #30363d;border-radius:8px;}"
            )
            self.name_lbl.setStyleSheet(
                "color:#e6edf3;background:rgba(13,17,23,0.85);padding:3px 6px;"
                "font-weight:600;font-size:11px;"
                "border-bottom-left-radius:8px;border-bottom-right-radius:8px;"
            )
        else:
            # Interpolate border: #30363d → #3fb950, width 1→3 px
            g  = int(57  + (185 - 57)  * lvl)   # green channel
            r  = int(48  + (63  - 48)  * lvl)
            b  = int(61  + (80  - 61)  * lvl)
            bw = 1 + int(2 * lvl)                # 1–3 px
            # Name bar background: dark → dark-green tint
            bg_g = int(23 + (48  - 23)  * lvl)
            self.setStyleSheet(
                f"QFrame{{background:#0d1117;"
                f"border:{bw}px solid rgb({r},{g},{b});"
                f"border-radius:8px;}}"
            )
            self.name_lbl.setStyleSheet(
                f"color:#e6edf3;background:rgba(10,{bg_g},16,0.92);padding:3px 6px;"
                f"font-weight:{'700' if lvl > 0.5 else '600'};font-size:11px;"
                f"border-bottom-left-radius:8px;border-bottom-right-radius:8px;"
            )

    def _style(self, speaking: bool):
        """Legacy helper kept for backward compat — routes through _apply_level."""
        if speaking:
            self._speak_level = 1.0
            self._apply_level()
        else:
            self._speak_level = 0.0
            self._apply_level()

    def mouseDoubleClickEvent(self, _):
        """Notify MainWindow that this participant tile should be popped out."""
        self.double_clicked.emit(self.peer_id)

    def set_title(self, t: str):
        """Update the visible participant title and regenerate the avatar initials."""
        self.title = t; self.name_lbl.setText(t); self.avatar.set_name(t)

    def set_speaking(self, v: bool):
        """Called with True/False from peer_speaking signal — kept for compat."""
        self._speaking = v
        if v:
            self.pulse()

    def pulse(self):
        """Instant green flash that then fades — call on every voice-detected frame."""
        self._speak_level = 1.0
        self._apply_level()
        if not self._speak_timer.isActive():
            self._speak_timer.start()

    def show_avatar(self):
        """Switch back to avatar (cam disabled)."""
        self._stack.setCurrentIndex(0)

    def set_frame(self, rgb: bytes, w: int, h: int):
        """Render an RGB camera frame into the square video tile at a capped frame rate."""
        if not rgb or w <= 0 or h <= 0:
            return
        now = time.time()
        if (now - self._last_render_ts) < (1.0 / 15.0):
            return
        self._last_render_ts = now

        if len(rgb) >= 96 and max(rgb[:96]) < 8:
            self.show_avatar()
            return

        self.last_frame_ts = now
        side = min(w, h)
        ox, oy = (w - side) // 2, (h - side) // 2
        img = QImage(rgb, w, h, QImage.Format_RGB888).copy(ox, oy, side, side)
        vw = self.video.width()
        vh = self.video.height()
        tile_side = min(vw, vh) if (vw > 0 and vh > 0) else side
        if tile_side < 10:
            tile_side = side
        pix = QPixmap.fromImage(img).scaled(
            tile_side, tile_side, Qt.KeepAspectRatioByExpanding, Qt.FastTransformation
        )
        self.video.setPixmap(pix)
        self._stack.setCurrentIndex(1)


class FloatingCameraWindow(QDialog):
    """
    Separate pop-out camera window.

    MainWindow opens this when the user double-clicks a participant tile. It
    contains another VideoTile instance so frames and speaking pulses can be
    rendered independently from the participant grid.
    """
    def __init__(self, title: str, peer_id: str, parent=None):
        super().__init__(parent, Qt.Window)
        self.setWindowTitle(f"Camera — {title}")
        self.resize(360, 390)
        self.setStyleSheet("background:#0d1117;")
        self.tile = VideoTile(title, peer_id)
        l = QVBoxLayout(self); l.setContentsMargins(0,0,0,0); l.addWidget(self.tile)

    def push_frame(self, rgb, w, h): self.tile.set_frame(rgb, w, h)
    def set_speaking(self, v):
        if v: self.tile.pulse()


# ═══════════════════════════════════════════════════════════
#  AUDIO / VIDEO TRACKS
# ═══════════════════════════════════════════════════════════

class LocalAudioSource:
    """
    Reads from the default microphone once, fans AudioFrames out to all
    FanoutAudioTrack instances — one per RTCPeerConnection.
    Mirrors the LocalVideoSource / FanoutVideoTrack pattern exactly.
    """
    # Audio format expected by WebRTC/Opus: 48 kHz, stereo, 20 ms chunks.
    RATE    = 48000
    CH      = 2          # stereo
    CHUNK   = 960        # 20 ms @ 48 kHz
    LAYOUT  = "stereo"
    FORMAT  = "s16"

    def __init__(self):
        self.enabled = True
        # Every peer connection gets its own FanoutAudioTrack queue.
        self._tracks: List["FanoutAudioTrack"] = []
        self._task:   Optional[asyncio.Task]   = None
        self._stream = None
        self._pa     = None
        self._blank  = np.zeros((self.CHUNK, self.CH), dtype=np.int16)
        try:
            # Open the default microphone once. Frames are then copied to all peers.
            self._pa = pyaudio.PyAudio()
            self._stream = self._pa.open(
                format=pyaudio.paInt16,
                channels=self.CH,
                rate=self.RATE,
                input=True,
                frames_per_buffer=self.CHUNK,
            )
        except Exception as e:
            print(f"Mic open error: {e}")

    def make_track(self) -> "FanoutAudioTrack":
        t = FanoutAudioTrack(self)
        self._tracks.append(t)
        return t

    def set_enabled(self, v: bool):
        """Enable or mute this local media source without destroying the tracks."""
        self.enabled = bool(v)

    def start(self):
        """Start the background capture loop if it is not already running."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    def _read_chunk(self) -> bytes:
        """Blocking mic read — runs in _AUDIO_EXECUTOR."""
        return self._stream.read(self.CHUNK, exception_on_overflow=False)

    async def _loop(self):
        """Background async loop that captures frames/chunks and fans them out to tracks."""
        # PyAudio reads are blocking, so they run in _AUDIO_EXECUTOR.
        loop   = asyncio.get_event_loop()
        pts    = 0
        blank  = self._blank
        chunk_count = 0

        while True:
            if self.enabled and self._stream:
                try:
                    raw = await loop.run_in_executor(_AUDIO_EXECUTOR, self._read_chunk)
                    arr = np.frombuffer(raw, dtype=np.int16).reshape(1, -1)  # packed: (1, samples*ch)
                    f   = AudioFrame.from_ndarray(arr, layout=self.LAYOUT, format=self.FORMAT)
                    if chunk_count == 1:
                        print(f"🎤 Mic reading OK: first chunk {len(raw)} bytes, "
                              f"{len(self._tracks)} track(s) registered")
                except Exception as e:
                    if chunk_count == 0:
                        print(f"🎤 Mic read error: {e}")
                    f = AudioFrame.from_ndarray(blank, layout=self.LAYOUT, format=self.FORMAT)
            else:
                await asyncio.sleep(self.CHUNK / self.RATE)
                f = AudioFrame.from_ndarray(blank, layout=self.LAYOUT, format=self.FORMAT)

            f.sample_rate = self.RATE
            f.pts         = pts
            f.time_base   = fractions.Fraction(1, self.RATE)
            pts          += self.CHUNK          # advance by exactly one chunk of samples

            # Fan out the same audio frame to every live WebRTC audio track.
            for t in list(self._tracks):
                try:
                    t._queue.put_nowait(f)
                except asyncio.QueueFull:
                    pass  # drop oldest rather than blocking

    def stop(self):
        """Stop capture/playback resources and release OS devices safely."""
        if self._task:
            self._task.cancel()
        try:
            if self._stream:
                self._stream.stop_stream()
                self._stream.close()
        except Exception: pass
        try:
            if self._pa:
                self._pa.terminate()
        except Exception: pass


class FanoutAudioTrack(MediaStreamTrack):
    """
    WebRTC audio track for a single peer connection.

    It receives frames from LocalAudioSource through an asyncio queue. If the
    queue is temporarily empty, it returns silence so the WebRTC connection does
    not stall.
    """
    kind = "audio"

    def __init__(self, source: "LocalAudioSource"):
        super().__init__()
        self._source = source
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=8)
        # Pre-build a blank frame to return when the queue is empty
        self._blank_arr = np.zeros(
            (source.CHUNK, source.CH), dtype=np.int16)

    async def recv(self) -> AudioFrame:
        try:
            f = await asyncio.wait_for(self._queue.get(), timeout=0.1)
            return f
        except asyncio.TimeoutError:
            # Return silence so aiortc doesn't stall
            f = AudioFrame.from_ndarray(
                self._blank_arr,
                layout=self._source.LAYOUT,
                format=self._source.FORMAT,
            )
            f.sample_rate = self._source.RATE
            f.pts         = 0
            f.time_base   = fractions.Fraction(1, self._source.RATE)
            return f


# Keep old name as alias so nothing else breaks
MicTrack = LocalAudioSource


class SpeakerPlayer:
    """
    Plays incoming PCM audio from remote peers without blocking the event loop.

    aiortc Opus decoder delivers AudioFrame(format='s16', layout='stereo').
    av's to_ndarray() for packed s16 stereo returns shape (1, samples*2) —
    i.e. one row of interleaved int16 samples.  We flatten to bytes directly.

    A background daemon thread drains a queue and writes to PyAudio so the
    asyncio event loop is never stalled.
    """
    RATE   = 48000
    CH     = 2
    CHUNK  = 960

    def __init__(self):
        import threading, queue
        self._pa     = pyaudio.PyAudio()
        self._s      = None
        # Queue decouples asyncio receiving from blocking speaker writes.
        self._q      = queue.Queue(maxsize=32)
        self._thread = threading.Thread(target=self._drain, daemon=True, name="speaker")
        self._first  = True   # diagnostic: print first frame received
        try:
            self._s = self._pa.open(
                format=pyaudio.paInt16,
                channels=self.CH,
                rate=self.RATE,
                output=True,
                frames_per_buffer=self.CHUNK,
            )
            self._thread.start()
            print("🔊 SpeakerPlayer opened OK")
        except Exception as e:
            print(f"🔊 Speaker open error: {e}")

    def play(self, f: AudioFrame):
        """Non-blocking — called from the asyncio event loop."""
        if not self._s:
            return
        try:
            # av packed s16 stereo → ndarray shape (1, N*channels) or (N,)
            # We just want the raw bytes regardless of shape.
            raw = bytes(f.planes[0])   # fastest path — direct memoryview of plane 0
            if self._first:
                print(f"🔊 First audio frame: fmt={f.format.name} "
                      f"layout={f.layout.name} rate={f.sample_rate} "
                      f"samples={f.samples} bytes={len(raw)}")
                self._first = False
            try:
                self._q.put_nowait(raw)
            except Exception:
                pass  # queue full — drop oldest, never block
        except Exception as e:
            print(f"🔊 play() error: {e}")

    def _drain(self):
        """Background thread that writes queued PCM audio bytes to PyAudio."""
        import queue as _q
        while True:
            try:
                data = self._q.get(timeout=1.0)
                if data is None:
                    break
                if self._s:
                    self._s.write(data)
            except _q.Empty:
                pass
            except Exception:
                pass

    def stop(self):
        try: self._q.put_nowait(None)
        except Exception: pass
        try:
            if self._s:
                self._s.stop_stream(); self._s.close()
        except Exception: pass
        try: self._pa.terminate()
        except Exception: pass


class LocalVideoSource:
    """
    Reads from one webcam, fans frames out to all FanoutVideoTrack instances.
    Only one reader loop — all peer connections share the same raw frames.
    """
    def __init__(self, idx=0, fps=15):
        # Capture one webcam only once; individual peer tracks receive copies.
        self._fps = fps; self._cap = None; self.enabled = True
        self._tracks: List["FanoutVideoTrack"] = []
        self._task: Optional[asyncio.Task] = None
        self._blank = np.zeros((240, 320, 3), dtype=np.uint8)
        self._idx = idx
        self._read_failures = 0
        try:
            # On Windows prefer DirectShow first; MSMF often opens but then fails every read.
            cap = None
            backends = []
            try:
                if os.name == "nt":
                    backends = [cv2.CAP_DSHOW, cv2.CAP_MSMF]
            except Exception:
                backends = []
            if not backends:
                backends = [None]
            for backend in backends:
                try:
                    cap = cv2.VideoCapture(idx, backend) if backend is not None else cv2.VideoCapture(idx)
                    if cap and cap.isOpened():
                        ok, _fr = cap.read()
                        if ok and _fr is not None:
                            self._cap = cap
                            break
                    if cap:
                        cap.release()
                except Exception:
                    try:
                        if cap: cap.release()
                    except Exception:
                        pass
                    cap = None
        except Exception:
            self._cap = None
        self.available = bool(self._cap and self._cap.isOpened())
        if self.available:
            try:
                self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
                self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
                self._cap.set(cv2.CAP_PROP_FPS, fps)
            except Exception:
                pass

    def make_track(self) -> "FanoutVideoTrack":
        t = FanoutVideoTrack(self)
        self._tracks.append(t)
        return t

    def set_enabled(self, v: bool):
        self.enabled = bool(v)

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def _loop(self):
        interval = 1.0 / max(1, self._fps)
        pts = 0
        while True:
            await asyncio.sleep(interval)
            if self.enabled and self.available and self._cap:
                ok, fr = await asyncio.to_thread(self._cap.read)
                if ok and fr is not None:
                    self._read_failures = 0
                    frame_arr = cv2.cvtColor(fr, cv2.COLOR_BGR2RGB)
                else:
                    self._read_failures += 1
                    frame_arr = self._blank
                    if self._read_failures >= 5:
                        try:
                            self._cap.release()
                        except Exception:
                            pass
                        self._cap = None
                        self.available = False
            else:
                frame_arr = None  # None = cam off, tracks show avatar signal

            # WebRTC expects VideoFrame objects, even when the camera is off.
            vf = VideoFrame.from_ndarray(
                frame_arr if frame_arr is not None else self._blank,
                format="rgb24"
            )
            vf.pts = pts; vf.time_base = fractions.Fraction(1, 90000); pts += 3000
            # Remove tracks for closed peer connections so the list does not grow forever.
            dead = []
            for t in list(self._tracks):
                # Skip tracks that have been stopped (peer left / pc closed)
                if getattr(t, "readyState", "live") == "ended":
                    dead.append(t)
                    continue
                try:
                    t._queue.put_nowait((vf, frame_arr is None))
                except Exception:
                    pass  # queue full — drop frame, never block the source loop
            # Prune dead tracks so they don't accumulate
            for t in dead:
                try: self._tracks.remove(t)
                except ValueError: pass

    def stop(self):
        if self._task: self._task.cancel()
        try:
            if self._cap: self._cap.release()
        except Exception: pass


class FanoutVideoTrack(MediaStreamTrack):
    """
    WebRTC video track for a single peer connection.

    Frames arrive from LocalVideoSource through an asyncio queue. On timeout,
    a blank frame is returned to keep the connection alive.
    """
    kind = "video"

    def __init__(self, source: "LocalVideoSource"):
        super().__init__()
        self._source = source
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=4)

    async def recv(self):
        """Return the next media frame to aiortc, using silence/blank fallback when needed."""
        while True:
            try:
                vf, cam_off = await asyncio.wait_for(self._queue.get(), timeout=0.5)
                return vf
            except asyncio.TimeoutError:
                # Return blank frame so connection stays alive
                vf = VideoFrame.from_ndarray(self._source._blank, format="rgb24")
                vf.pts = 0; vf.time_base = fractions.Fraction(1, 90000)
                return vf


# Keep CamTrack name as alias for backward compat (lobby preview still uses cv2 directly)
CamTrack = LocalVideoSource


# ═══════════════════════════════════════════════════════════
#  FS WATCHER
# ═══════════════════════════════════════════════════════════

class FsHandler(FileSystemEventHandler):
    """
    Watchdog file-system event adapter.

    The main window passes a callback, and this class converts watchdog events
    into simple event names: created, modified, moved, deleted.
    """

    def __init__(self, cb):
        """Store the callback that receives filesystem event notifications."""
        self._cb = cb
    def on_created(self, e):  self._cb("created", e)   # New file/folder appeared.
    def on_modified(self, e): self._cb("modified", e)  # File content or metadata changed.
    def on_moved(self, e):    self._cb("moved", e)     # File/folder was renamed or moved.
    def on_deleted(self, e):  self._cb("deleted", e)   # File/folder was removed.
