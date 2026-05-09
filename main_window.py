from .shared import *
from .shared import _AI_EXECUTOR, _he
from .editor import SyntaxHighlighter, AvatarLabel, TextStore
from .media import VideoTile, FloatingCameraWindow, FsHandler
from .mesh import Mesh
from .dialogs import MeetingSettingsDialog, AISettingsDialog
from .agent import ViewShareAgent
import difflib
from PySide6.QtCore import QSignalBlocker

# This file defines the main ViewShare meeting window.
#
# MainWindow is the central screen after a user creates or joins a meeting.
# It manages:
# - Meeting UI: toolbar, explorer, editor, chat, AI log, and participants.
# - Mesh networking events: signaling, chat, file sync, media, and commits.
# - Local/remote file editing, debounced sync, and disk writes.
# - Camera/microphone controls and participant video tiles.
# - Host permissions, commit approval flow, and settings dialogs.
# - AI agent configuration, prompts, logs, file edits, and revert flow.

class MainWindow(QMainWindow):
    """
    Main application window for an active ViewShare meeting.

    This class coordinates the live meeting features: UI panels, peer events,
    file sharing, collaborative editing, chat, media, permissions, commit
    approval, and the AI assistant.
    """

    # Emitted when the user should be returned to the lobby window.
    return_to_lobby = Signal()

    def __init__(self,ws,room,name,mpw,token,create):
        """Initialize meeting state, UI widgets, timers, and async connection startup."""
        super().__init__()
        # Basic meeting/session values received from the lobby.
        self.ws_url=ws; self.room=room; self.name=name
        self.mpw=mpw or ""; self.token=token or ""; self.create=create
        # Mesh is the networking/media/file-sync layer for the meeting.
        self.mesh: Optional[Mesh]=None
        self.is_host=False; self.host_id=""; self.self_pid=""
        # app_root stores ViewShare data; shared_root later points to the active room folder.
        self.workspace_base=app_root(); ensure_dir(self.workspace_base)
        self.shared_root: Optional[pathlib.Path]=None
        self.store: Optional[TextStore]=None
        self._net_write: Dict[str,float]={}
        self.tiles: Dict[str,VideoTile]={}
        self.float_wins: Dict[str,FloatingCameraWindow]={}
        self.participants: Dict[str,str]={}
        self.current_rel: Optional[str]=None
        # Prevent local textChanged handlers from rebroadcasting remote edits.
        self._edit_guard=False          # True while applying a remote edit
        self._cam_on=True; self._mic_on=True; self._show_peer_cams=True; self.observer=None
        self._hl: Optional[SyntaxHighlighter]=None
        self.store: Optional[TextStore]=None
        self._selected_peer: Optional[str]=None   # peer selected in participant panel
        # Commit/permission state. Host can force peers to submit changes for approval.
        self._commit_mode=False                    # host: global commit-approval mode
        self._restricted_peers: Set[str]=set()    # peer_ids that must always use commit
        self._pending_commits: Dict[str,dict]={}   # commit_id -> {peer, rel, text, old_text}
        self._pending_my_commits: Dict[str,str]={}  # commit_id -> rel (my own, awaiting approval)
        self._typing_sent_at: Dict[str,float] = {}
        self._last_broadcast_text: Dict[str, str] = {}
        self._last_edit_sent_at: Dict[str, float] = {}
        self._peer_synced_hashes: Dict[str, Dict[str, str]] = {}
        self._bulk_sync_until: float = 0.0
        self.typing_lbl = None
        self._typing_status_clear = QTimer(); self._typing_status_clear.setSingleShot(True)
        self._typing_status_clear.timeout.connect(lambda: self._set_typing_status(""))
        # Debounce: broadcast text 150ms after last keystroke
        self._edit_timer=QTimer(); self._edit_timer.setSingleShot(True)
        self._edit_timer.timeout.connect(self._broadcast_edit)
        # author_changes: line_no -> {author, color}
        self._author_changes: Dict[int,dict]={}
        self._gutter_dirty=False
        self._change_timer=QTimer(); self._change_timer.timeout.connect(self._maybe_repaint_gutters)
        self._change_timer.start(200)
        self._peer_ai_streams: Dict[str, dict] = {}
        self._ai_current_mid: str = ""
        # Conversation history for the AI agent — list of {"role": "user"|"assistant", "content": str}
        self._ai_history: list = []
        self._last_created_folder_rel: str = ""
        self._ai_cancel_requested = False
        self._ai_task = None
        self._ai_dialog = None
        self._ai_revert_stack: List[dict] = []
        self._pending_ai_commit_reverts: Dict[str, dict] = {}
        self._pending_ai_changes: List[dict] = []
        # Large-share safety limits
        # Folder sharing safety rules: skip generated/cache folders and sync only text-like files.
        self._share_ignored_dirs: Set[str] = {
            ".git", ".hg", ".svn", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache",
            ".ruff_cache", ".tox", ".nox", ".venv", "venv", "env", "dist", "build", "target",
            ".idea", ".vscode", ".next", ".nuxt", ".cache", "coverage", "tmp", "temp"
        }
        self._share_allowed_exts: Set[str] = {
            ".py", ".pyi", ".txt", ".md", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
            ".js", ".ts", ".jsx", ".tsx", ".html", ".css", ".scss", ".less", ".java", ".kt",
            ".c", ".h", ".cpp", ".hpp", ".cs", ".go", ".rs", ".php", ".rb", ".swift", ".sql",
            ".sh", ".bat", ".ps1", ".xml", ".csv", ".log", ".lua", ".luau"
        }
        self._share_text_exts = self._share_allowed_exts  # backward-compat alias
        self._share_max_file_bytes: int = 512 * 1024
        self._share_max_store_bytes: int = 256 * 1024
        self._share_max_initial_files: int = 1500
        self._last_edit_sent_at: Dict[str, float] = {}
        self._pending_disk_writes: Dict[str, str] = {}
        self._pending_remote_edits: Dict[str, tuple] = {}
        self._large_live_edit_chars: int = 120000
        self._huge_live_edit_chars: int = 350000
        self._syntax_highlight_limit: int = 180000
        # Timers coalesce expensive disk writes and remote editor updates so typing stays responsive.
        self._disk_flush_timer = QTimer(self)
        self._disk_flush_timer.setSingleShot(True)
        self._disk_flush_timer.timeout.connect(self._flush_pending_disk_writes)
        self._remote_apply_timer = QTimer(self)
        self._remote_apply_timer.setSingleShot(True)
        self._remote_apply_timer.timeout.connect(self._drain_pending_remote_edits)
        # Build the visual interface first, then start the async connection on the next Qt tick.
        self._build_ui()
        QTimer.singleShot(0, lambda: asyncio.create_task(self._connect()))

    # ── share guards ───────────────────────────
    # These helpers decide which files are safe/useful to share.
    # They avoid binary files, build folders, caches, virtual environments,
    # and files that are too large for comfortable live collaboration.

    def _ensure_share_limits(self):
        """Ensure share-limit attributes exist, including after older saved sessions or partial initialization."""
        if not hasattr(self, "_share_ignored_dirs") or not isinstance(self._share_ignored_dirs, set):
            self._share_ignored_dirs = {
                ".git", ".hg", ".svn", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache",
                ".ruff_cache", ".tox", ".nox", ".venv", "venv", "env", "dist", "build", "target",
                ".idea", ".vscode", ".next", ".nuxt", ".cache", "coverage", "tmp", "temp"
            }
        if not hasattr(self, "_share_allowed_exts") or not isinstance(self._share_allowed_exts, set):
            self._share_allowed_exts = {
                ".py", ".pyi", ".txt", ".md", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
                ".js", ".ts", ".jsx", ".tsx", ".html", ".css", ".scss", ".less", ".java", ".kt",
                ".c", ".h", ".cpp", ".hpp", ".cs", ".go", ".rs", ".php", ".rb", ".swift", ".sql",
                ".sh", ".bat", ".ps1", ".xml", ".csv", ".log", ".lua", ".luau"
            }
        if not hasattr(self, "_share_text_exts") or self._share_text_exts is None:
            self._share_text_exts = self._share_allowed_exts
        if not hasattr(self, "_share_max_file_bytes"):
            self._share_max_file_bytes = 512 * 1024
        if not hasattr(self, "_share_max_store_bytes"):
            self._share_max_store_bytes = 256 * 1024
        if not hasattr(self, "_share_max_initial_files"):
            self._share_max_initial_files = 1500

    def _is_probably_text_file(self, path: pathlib.Path) -> bool:
        self._ensure_share_limits()
        suf = path.suffix.lower()
        if suf in self._share_allowed_exts:
            return True
        try:
            with open(path, 'rb') as f:
                head = f.read(4096)
            if b'\x00' in head:
                return False
            textish = sum((32 <= b <= 126) or b in (9, 10, 13) for b in head)
            return (not head) or (textish / max(1, len(head)) >= 0.85)
        except Exception:
            return False

    def _is_shareable_text_file(self, path: pathlib.Path) -> bool:
        self._ensure_share_limits()
        try:
            if not path.is_file():
                return False
            if path.stat().st_size > self._share_max_file_bytes:
                return False
            return self._is_probably_text_file(path)
        except Exception:
            return False

    def _queue_disk_write(self, rel: str, text: str):
        """Queue a file write and delay the actual disk operation to avoid blocking the UI on every keystroke."""
        if not rel:
            return
        self._pending_disk_writes[rel] = text or ""
        delay = 140
        n = len(text or "")
        if n >= self._huge_live_edit_chars:
            delay = 700
        elif n >= self._large_live_edit_chars:
            delay = 350
        self._disk_flush_timer.start(delay)

    def _flush_pending_disk_writes(self):
        """Flush all queued file writes to the shared workspace and original real path."""
        pending = dict(self._pending_disk_writes)
        self._pending_disk_writes.clear()
        if not pending:
            return
        shared_root = self.shared_root
        for rel, text in pending.items():
            try:
                if shared_root:
                    out = shared_root / rel
                    ensure_dir(out.parent)
                    self._net_write[rel] = time.time() + 5
                    out.write_text(text, encoding="utf-8")
                self._write_to_real_path(rel, text)
            except Exception as e:
                print(f"flush write error {rel}: {e}")

    def _queue_remote_edit_apply(self, rel: str, text: str, author: str, color: str):
        """Queue an incoming remote edit so bursts of network updates are coalesced before touching the editor."""
        if not rel:
            return
        self._pending_remote_edits[rel] = (text or "", author, color)
        delay = 40
        n = len(text or "")
        if n >= self._huge_live_edit_chars:
            delay = 220
        elif n >= self._large_live_edit_chars:
            delay = 120
        self._remote_apply_timer.start(delay)

    def _drain_pending_remote_edits(self):
        """Apply the latest queued remote edit for the currently opened file."""
        if not self.current_rel:
            self._pending_remote_edits.clear()
            return
        rel = self.current_rel.replace("\\", "/")
        payload = self._pending_remote_edits.pop(rel, None)
        if not payload:
            return
        text, author, color = payload
        self._apply_remote_text(text, author, color)

    def _configure_highlighter(self, ext: str, text_len: int = 0):
        """Attach syntax highlighting unless the file is too large, where plain text is faster and safer."""
        if self._hl:
            self._hl.setDocument(None)
            self._hl = None
        lang = ext.lstrip(".").upper() if ext else ""
        if text_len and text_len > self._syntax_highlight_limit:
            self.lang_lbl.setText(f"{lang} (plain)" if lang else "PLAIN")
            return
        self._hl = SyntaxHighlighter(self.editor.document(), ext.lstrip("."))
        self.lang_lbl.setText(lang)

    # ── UI ────────────────────────────────────
    # The UI is split into builder methods to keep the large window readable.

    def _build_ui(self):
        """Build the full main-window layout."""
        self.setWindowTitle("ViewShare — Collaborative IDE"); self.resize(1720,980)
        sl=self._stlbl=QLabel("Connecting…"); sl.setStyleSheet("color:#388bfd;font-size:11px;padding:2px 8px;")
        self.statusBar().addWidget(sl); self.statusBar().setStyleSheet("background:#0d1117;border-top:1px solid #21262d;")
        spl=QSplitter(Qt.Horizontal)
        spl.addWidget(self._build_left()); spl.addWidget(self._build_center()); spl.addWidget(self._build_right())
        spl.setStretchFactor(0,0); spl.setStretchFactor(1,1); spl.setStretchFactor(2,0); spl.setSizes([260,1120,300])
        root=QWidget(); rl=QVBoxLayout(root); rl.setContentsMargins(0,0,0,0); rl.setSpacing(0)
        rl.addWidget(self._build_top()); rl.addWidget(spl,1); self.setCentralWidget(root)

    def _build_top(self):
        """Build the top toolbar with room status, media toggles, sharing, settings, and leave controls."""
        f=QFrame(); f.setFixedHeight(50); f.setStyleSheet("QFrame{background:#090d14;border-bottom:1px solid #21262d;}")
        l=QHBoxLayout(f); l.setContentsMargins(14,0,14,0); l.setSpacing(10)
        l.addWidget(QLabel("⬡ VIEWSHARE").also(lambda x: x.setStyleSheet("font-size:14px;font-weight:800;letter-spacing:2px;color:#388bfd;")))
        sep=QFrame(); sep.setFrameShape(QFrame.VLine); sep.setStyleSheet("color:#21262d;"); l.addWidget(sep)
        self.room_lbl=QLabel("Connecting…"); self.room_lbl.setStyleSheet("color:#58a6ff;font-weight:700;"); l.addWidget(self.room_lbl)
        self.host_badge=QLabel(""); self.host_badge.setStyleSheet("background:#1f4074;color:#79c0ff;border:1px solid #1f6feb;border-radius:8px;font-size:10px;font-weight:700;padding:2px 7px;"); l.addWidget(self.host_badge)
        self.typing_lbl = QLabel("")
        self.typing_lbl.setStyleSheet("color:#8b949e;font-size:11px;padding:0 8px;")
        self.typing_lbl.setMinimumWidth(220)
        l.addWidget(self.typing_lbl)
        l.addStretch(1)
        self.enc_badge=QLabel("🔒 E2E Encrypted"); self.enc_badge.setStyleSheet(
            "background:#0a2010;color:#3fb950;border:1px solid #238636;"
            "border-radius:8px;font-size:10px;font-weight:700;padding:2px 8px;")
        l.addWidget(self.enc_badge)
        self.cam_btn=QToolButton(); self.cam_btn.setText("📷  Cam"); self.cam_btn.setCheckable(True); self.cam_btn.setChecked(True); self.cam_btn.setFixedHeight(32)
        self.mic_btn=QToolButton(); self.mic_btn.setText("🎤  Mic"); self.mic_btn.setCheckable(True); self.mic_btn.setChecked(True); self.mic_btn.setFixedHeight(32)
        self.share_btn=QPushButton("📁  Share"); self.share_btn.setEnabled(False); self.share_btn.setFixedHeight(32); self.share_btn.setObjectName("Accent")
        self.remove_share_btn=QPushButton("🗑  Remove Folder"); self.remove_share_btn.setEnabled(False); self.remove_share_btn.setFixedHeight(32); self.remove_share_btn.setObjectName("Danger")
        self.settings_btn=QPushButton("⚙  Settings"); self.settings_btn.setFixedHeight(32); self.settings_btn.setEnabled(False)
        self.leave_btn=QPushButton("Leave"); self.leave_btn.setObjectName("Danger"); self.leave_btn.setFixedHeight(32)
        l.addWidget(self.cam_btn); l.addWidget(self.mic_btn); l.addWidget(self.share_btn); l.addWidget(self.remove_share_btn)
        l.addWidget(self.settings_btn); l.addWidget(self.leave_btn)
        self.cam_btn.toggled.connect(self._toggle_cam)
        self.mic_btn.toggled.connect(self._toggle_mic)
        self.share_btn.clicked.connect(self._pick_share)
        self.remove_share_btn.clicked.connect(self._remove_shared_folder)
        self.settings_btn.clicked.connect(self._open_settings)
        self.leave_btn.clicked.connect(self.close)
        return f

    def _build_left(self):
        """Build the left panel with file explorer and AI assistant controls."""
        p=QWidget(); l=QVBoxLayout(p); l.setContentsMargins(6,6,3,6); l.setSpacing(6)
        l.addWidget(QLabel("EXPLORER").also(lambda x: x.setStyleSheet("color:#484f58;font-size:10px;font-weight:700;letter-spacing:1px;")))
        self.fs_model=QFileSystemModel(); self.fs_model.setReadOnly(False)
        self.tree=QTreeView(); self.tree.setModel(self.fs_model); self.tree.setHeaderHidden(True)
        # Show only the filename column; keep size/type/date hidden
        for i in range(1,4): self.tree.hideColumn(i)
        # Indent more so nested folders are visually distinct from files
        self.tree.setIndentation(20)
        # Allow renaming and moving directly in the explorer.
        self.fs_model.setReadOnly(False)
        self.tree.setDragEnabled(True)
        self.tree.setAcceptDrops(True)
        self.tree.setDropIndicatorShown(True)
        self.tree.setDragDropMode(QAbstractItemView.InternalMove)
        self.tree.setDefaultDropAction(Qt.MoveAction)
        self.tree.setEditTriggers(QAbstractItemView.EditKeyPressed | QAbstractItemView.SelectedClicked)
        # Always expand one level so the root folder's children are visible
        self.tree.setAnimated(True)
        self.tree.doubleClicked.connect(self._open_file)
        l.addWidget(self.tree,1)

        # ── AI AGENT PANEL ────────────────────────────────────────────
        l.addWidget(QLabel("AI AGENT").also(lambda x: x.setStyleSheet(
            "color:#484f58;font-size:10px;font-weight:700;letter-spacing:1px;padding:4px;")))
        aif=QFrame(); aif.setObjectName("Card"); al=QVBoxLayout(aif)
        al.setContentsMargins(10,10,10,10); al.setSpacing(6)

        # Engine row
        er=QWidget(); erl=QHBoxLayout(er); erl.setContentsMargins(0,0,0,0); erl.setSpacing(6)
        erl.addWidget(QLabel("Engine"))
        self.ai_engine=QComboBox()
        self.ai_engine.addItems(["Claude API", "Ollama (LangChain)", "Claude (LangChain)"])
        erl.addWidget(self.ai_engine,1)
        cfg_btn=QPushButton("⚙"); cfg_btn.setFixedSize(26,26)
        cfg_btn.setToolTip("AI Engine Settings"); cfg_btn.clicked.connect(self._open_ai_settings)
        erl.addWidget(cfg_btn); al.addWidget(er)

        # Status indicator
        self.ai_status_lbl=QLabel("● Not configured")
        self.ai_status_lbl.setStyleSheet("color:#484f58;font-size:10px;")
        al.addWidget(self.ai_status_lbl)

        self.ai_prompt=QTextEdit(); self.ai_prompt.setFixedHeight(82)
        self.ai_prompt.setPlaceholderText(
            "Ask AI…  Ctrl+Enter\n\n"
            "• Fix bugs in current file\n"
            "• Explain this function\n"
            "• What does open file do?\n"
            "• Search project for TODO comments")
        al.addWidget(self.ai_prompt)
        self.ai_inc=QCheckBox("Include current file"); self.ai_inc.setChecked(True); al.addWidget(self.ai_inc)
        self.ai_btn=QPushButton("⬡  Ask AI"); self.ai_btn.setObjectName("Accent")
        self.ai_stop_btn=QPushButton("Stop"); self.ai_stop_btn.setObjectName("Danger"); self.ai_stop_btn.setEnabled(False)
        ai_btn_row=QHBoxLayout(); ai_btn_row.addWidget(self.ai_btn); ai_btn_row.addWidget(self.ai_stop_btn)
        al.addLayout(ai_btn_row)
        l.addWidget(aif)

        self.ai_btn.clicked.connect(lambda: asyncio.create_task(self._ask_ai()))
        self.ai_stop_btn.clicked.connect(self._stop_ai_generation)
        self.ai_prompt.installEventFilter(self)
        self.ai_engine.currentIndexChanged.connect(self._on_engine_changed)

        # Load config and initialise agent
        self._agent: Optional["ViewShareAgent"] = None
        QTimer.singleShot(100, self._init_agent)
        return p

    def eventFilter(self, obj, ev):
        """Handle Ctrl+Enter inside the AI prompt as a shortcut for asking the AI."""
        from PySide6.QtCore import QEvent
        if obj is self.ai_prompt and ev.type()==QEvent.KeyPress:
            if ev.key()==Qt.Key_Return and ev.modifiers()==Qt.ControlModifier:
                asyncio.create_task(self._ask_ai()); return True
        return super().eventFilter(obj, ev)

    def _build_center(self):
        """Build the central tab area: chat, editor, and AI log."""
        p=QWidget(); l=QVBoxLayout(p); l.setContentsMargins(3,3,3,3); l.setSpacing(0)
        self.tabs=QTabWidget()
        self.tabs.addTab(self._chat_tab(),"💬  Chat")
        self.tabs.addTab(self._editor_tab(),"◈  Editor")
        self.tabs.addTab(self._ai_log_tab(),"⬟  AI Log")
        l.addWidget(self.tabs,1); return p

    def _chat_tab(self):
        """Build the meeting chat tab."""
        w=QWidget(); l=QVBoxLayout(w); l.setContentsMargins(8,8,8,8); l.setSpacing(6)
        self.chat_view=QTextEdit(); self.chat_view.setReadOnly(True)
        self.chat_view.setStyleSheet("QTextEdit{background:#090d14;border:none;padding:8px;font-size:13px;}")
        self._chat("System","Welcome to ViewShare ⬡",system=True); l.addWidget(self.chat_view,1)
        row=QWidget(); rl=QHBoxLayout(row); rl.setContentsMargins(0,0,0,0); rl.setSpacing(6)
        self.chat_in=QLineEdit(); self.chat_in.setPlaceholderText("Send a message…"); self.chat_in.setFixedHeight(36)
        sb=QPushButton("Send"); sb.setObjectName("Accent"); sb.setFixedSize(64,36)
        rl.addWidget(self.chat_in,1); rl.addWidget(sb); l.addWidget(row)
        sb.clicked.connect(self._send_chat); self.chat_in.returnPressed.connect(self._send_chat)
        return w

    def _editor_tab(self):
        """Build the collaborative editor tab, including toolbar, line numbers, and text editor."""
        w=QWidget(); l=QVBoxLayout(w); l.setContentsMargins(0,0,0,0); l.setSpacing(0)
        # toolbar
        tb=QFrame(); tb.setFixedHeight(32); tb.setStyleSheet("QFrame{background:#090d14;border-bottom:1px solid #21262d;}")
        tbl=QHBoxLayout(tb); tbl.setContentsMargins(8,0,8,0); tbl.setSpacing(8)
        self.file_lbl=QLabel("No file open"); self.file_lbl.setStyleSheet("color:#484f58;font-size:11px;")
        self.lang_lbl=QLabel(""); self.lang_lbl.setStyleSheet("color:#58a6ff;font-size:10px;font-weight:700;")
        self.collab_lbl=QLabel(""); self.collab_lbl.setStyleSheet("color:#3fb950;font-size:10px;")
        save_btn=QPushButton("Save"); save_btn.setFixedHeight(22); save_btn.setFixedWidth(48); save_btn.clicked.connect(self._save_file)
        self.commit_submit_btn=QPushButton("📤  Submit Commit")
        self.commit_submit_btn.setObjectName("Accent"); self.commit_submit_btn.setFixedHeight(22)
        self.commit_submit_btn.setToolTip("Send your current changes to the host for approval")
        self.commit_submit_btn.setVisible(False)
        self.commit_submit_btn.clicked.connect(self._submit_commit)
        self.ai_accept_btn=None  # AI approval now uses a popup instead of a toolbar button
        self.ai_revert_btn=QPushButton("↩  Revert AI")
        self.ai_revert_btn.setFixedHeight(22)
        self.ai_revert_btn.setEnabled(False)
        self.ai_revert_btn.setToolTip("Restore the most recent applied AI file change")
        self.ai_revert_btn.clicked.connect(self._revert_last_ai_change)
        tbl.addWidget(self.file_lbl,1); tbl.addWidget(self.lang_lbl); tbl.addWidget(self.collab_lbl)
        tbl.addWidget(self.ai_revert_btn); tbl.addWidget(self.commit_submit_btn); tbl.addWidget(save_btn)
        l.addWidget(tb)
        # editor + line numbers
        er=QWidget(); erl=QHBoxLayout(er); erl.setContentsMargins(0,0,0,0); erl.setSpacing(0)
        self.line_nums=QPlainTextEdit(); self.line_nums.setReadOnly(True); self.line_nums.setFixedWidth(44)
        self.line_nums.setStyleSheet("QPlainTextEdit{background:#090d14;color:#484f58;border:none;border-right:1px solid #21262d;font-family:Consolas,'JetBrains Mono',monospace;font-size:12px;padding:0 4px;}")
        self.line_nums.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.line_nums.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.editor=QPlainTextEdit()
        self.editor.setStyleSheet("QPlainTextEdit{background:#0d1117;color:#e6edf3;border:none;font-family:Consolas,'JetBrains Mono','Courier New',monospace;font-size:12px;padding:0 8px;}")
        self.editor.setLineWrapMode(QPlainTextEdit.NoWrap)
        mf=QFont("Consolas"); mf.setStyleHint(QFont.Monospace); mf.setPointSize(12)
        self.editor.setFont(mf); self.line_nums.setFont(mf)
        self.editor.setTabStopDistance(QFontMetricsF(mf).horizontalAdvance(" ")*4)
        erl.addWidget(self.line_nums); erl.addWidget(self.editor,1); l.addWidget(er,1)
        self.editor.textChanged.connect(self._on_edit)
        self.editor.blockCountChanged.connect(self._update_lines)
        self.editor.verticalScrollBar().valueChanged.connect(
            lambda v: self.line_nums.verticalScrollBar().setValue(v))
        return w

    def _ai_log_tab(self):
        """Build the AI log tab and controls."""
        w=QWidget(); l=QVBoxLayout(w); l.setContentsMargins(8,8,8,8); l.setSpacing(6)
        l.addWidget(QLabel("AI AGENT LOG").also(lambda x: x.setStyleSheet("color:#484f58;font-size:10px;font-weight:700;letter-spacing:1px;")))
        self.ai_log=QTextEdit(); self.ai_log.setReadOnly(True)
        self.ai_log.setStyleSheet("QTextEdit{background:#090d14;border:none;font-family:Consolas,monospace;font-size:11px;padding:8px;}")
        l.addWidget(self.ai_log,1)
        btn_row = QWidget(); btn_rl = QHBoxLayout(btn_row); btn_rl.setContentsMargins(0,0,0,0); btn_rl.setSpacing(6)
        cb=QPushButton("Clear Log"); cb.setFixedHeight(26); cb.clicked.connect(self.ai_log.clear)
        ch=QPushButton("🗑 Clear History"); ch.setFixedHeight(26)
        ch.setToolTip("Clears the AI conversation memory so the next question starts fresh")
        ch.clicked.connect(self._clear_ai_history)
        self.ai_log_revert_btn=QPushButton("↩ Revert Last AI Change"); self.ai_log_revert_btn.setFixedHeight(26)
        self.ai_log_revert_btn.setEnabled(False)
        self.ai_log_revert_btn.setToolTip("Restore the most recent applied AI file change")
        self.ai_log_revert_btn.clicked.connect(self._revert_last_ai_change)
        btn_rl.addWidget(cb); btn_rl.addWidget(ch); btn_rl.addWidget(self.ai_log_revert_btn); l.addWidget(btn_row)
        return w

    def _build_right(self):
        """Build the participant/camera panel, pending commits area, and room info card."""
        p=QWidget(); l=QVBoxLayout(p); l.setContentsMargins(3,8,8,8); l.setSpacing(6)

        # Header
        hdr=QWidget(); hl=QHBoxLayout(hdr); hl.setContentsMargins(4,0,0,0); hl.setSpacing(4)
        hl.addWidget(QLabel("PARTICIPANTS").also(lambda x: x.setStyleSheet("color:#484f58;font-size:10px;font-weight:700;letter-spacing:1px;")),1)
        self.peer_cnt=QLabel("1"); self.peer_cnt.setStyleSheet("color:#484f58;font-size:10px;"); hl.addWidget(self.peer_cnt)
        self.cam_toggle_btn=QToolButton()
        self.cam_toggle_btn.setText("📷")
        self.cam_toggle_btn.setToolTip("Toggle peer cameras")
        self.cam_toggle_btn.setCheckable(True); self.cam_toggle_btn.setChecked(True)
        self.cam_toggle_btn.setFixedSize(22,22)
        self.cam_toggle_btn.setStyleSheet("QToolButton{background:transparent;border:none;font-size:13px;padding:0;}QToolButton:!checked{opacity:0.4;}")
        self.cam_toggle_btn.toggled.connect(self._toggle_peer_cams)
        hl.addWidget(self.cam_toggle_btn)
        l.addWidget(hdr)

        # Camera-tile grid replaces the old icon list.
        # Each participant appears as a square VideoTile (avatar until cam streams).
        # Double-click any tile to pop it into a floating window.
        self._cam_gw=QWidget(); self._cam_gw.setStyleSheet("background:transparent;")
        self._cam_grid=QGridLayout(self._cam_gw); self._cam_grid.setSpacing(6); self._cam_grid.setContentsMargins(0,0,0,0)
        self._cam_scroll=QScrollArea(); self._cam_scroll.setWidgetResizable(True)
        self._cam_scroll.setWidget(self._cam_gw)
        self._cam_scroll.setStyleSheet("QScrollArea{border:none;background:transparent;}")
        self._cam_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        l.addWidget(self._cam_scroll,1)

        # Self tile
        self.local_tile=VideoTile(f"{self.name} (You)","__local__")
        self.tiles["__local__"]=self.local_tile
        self.local_tile.double_clicked.connect(self._pop_cam)
        self._rebuild_cams()

        self.kick_btn=QPushButton("Kick Selected"); self.kick_btn.setObjectName("Danger")
        self.kick_btn.setFixedHeight(28); self.kick_btn.setEnabled(False); self.kick_btn.clicked.connect(self._kick)
        l.addWidget(self.kick_btn)

        # Pending commits area (host only — always visible so cards can appear)
        l.addWidget(QLabel("PENDING COMMITS").also(lambda x: x.setStyleSheet("color:#484f58;font-size:10px;font-weight:700;letter-spacing:1px;padding:2px 4px;")))
        self._commit_scroll=QScrollArea(); self._commit_scroll.setWidgetResizable(True)
        self._commit_scroll.setFixedHeight(120)
        self._commit_scroll.setStyleSheet("QScrollArea{border:1px solid #30363d;border-radius:6px;background:#0d1117;}")
        self._commit_inner=QWidget(); self._commit_layout=QVBoxLayout(self._commit_inner)
        self._commit_layout.setContentsMargins(4,4,4,4); self._commit_layout.setSpacing(4)
        self._commit_layout.addStretch(1)
        self._commit_scroll.setWidget(self._commit_inner)
        l.addWidget(self._commit_scroll)

        sep=QFrame(); sep.setFrameShape(QFrame.HLine); sep.setStyleSheet("color:#21262d;"); l.addWidget(sep)

        l.addWidget(QLabel("ROOM INFO").also(lambda x: x.setStyleSheet("color:#484f58;font-size:10px;font-weight:700;letter-spacing:1px;padding:2px 4px;")))
        ic=QFrame(); ic.setObjectName("Card"); icl=QVBoxLayout(ic); icl.setContentsMargins(10,8,10,8); icl.setSpacing(4)
        self.room_info=QLabel("Meeting: -"); self.room_info.setStyleSheet("color:#c9d1d9;font-size:11px;font-weight:600;"); self.room_info.setWordWrap(True)
        self.host_info=QLabel("Host: -"); self.host_info.setStyleSheet("color:#484f58;font-size:10px;"); self.host_info.setWordWrap(True)
        self.meeting_password_info=QLabel("Meeting password: ••••••••••••")
        self.meeting_password_info.setStyleSheet("color:#79c0ff;font-size:10px;font-weight:600;")
        self.meeting_password_info.setWordWrap(True)
        self.meeting_password_info.hide()
        self.toggle_password_btn=QToolButton(); self.toggle_password_btn.setText("Show password"); self.toggle_password_btn.setCheckable(True); self.toggle_password_btn.setFixedHeight(28)
        self.toggle_password_btn.hide()
        self.toggle_password_btn.toggled.connect(self._toggle_meeting_password)
        self.copy_password_btn=QPushButton("Copy Password"); self.copy_password_btn.setFixedHeight(28)
        self.copy_password_btn.hide()
        self.copy_password_btn.clicked.connect(self._copy_meeting_password)
        self.copy_meeting_btn=QPushButton("Copy Meeting ID"); self.copy_meeting_btn.setFixedHeight(28)
        self.copy_meeting_btn.clicked.connect(self._copy_meeting_id)
        icl.addWidget(self.room_info); icl.addWidget(self.host_info); icl.addWidget(self.meeting_password_info); icl.addWidget(self.toggle_password_btn); icl.addWidget(self.copy_password_btn); icl.addWidget(self.copy_meeting_btn)
        l.addWidget(ic); return p

    def _copy_meeting_id(self):
        """Copy the current meeting ID to the system clipboard."""
        meeting_id=(self.room or "").strip()
        if not meeting_id:
            QMessageBox.information(self,"Copy Meeting ID","No meeting ID is available yet.")
            return
        QApplication.clipboard().setText(meeting_id)
        self._chat("System", f"Meeting ID copied: {meeting_id}", system=True)

    def _copy_meeting_password(self):
        """Allow only the host to copy the meeting password after the meeting starts."""
        pwd=(self.mpw or "").strip()
        if not (self.is_host and pwd):
            QMessageBox.information(self,"Copy Password","Only the host can copy the meeting password after the meeting starts.")
            return
        QApplication.clipboard().setText(pwd)
        self._chat("System", "Meeting password copied.", system=True)

    def _toggle_meeting_password(self, checked):
        """Toggle whether the host sees the meeting password or masked bullets."""
        self._refresh_password_visibility(checked)

    def _refresh_password_visibility(self, reveal=False):
        """Show or hide password controls depending on host permissions and reveal state."""
        can_view = bool(self.is_host and (self.mpw or "").strip())
        if not can_view:
            self.meeting_password_info.hide()
            self.toggle_password_btn.blockSignals(True)
            self.toggle_password_btn.setChecked(False)
            self.toggle_password_btn.setText("Show password")
            self.toggle_password_btn.blockSignals(False)
            self.toggle_password_btn.hide()
            self.copy_password_btn.hide()
            return
        shown = self.mpw if reveal else ("•" * max(12, len(self.mpw)))
        self.meeting_password_info.setText(f"Meeting password: {shown}")
        self.meeting_password_info.show()
        self.toggle_password_btn.show()
        self.copy_password_btn.show()
        self.toggle_password_btn.blockSignals(True)
        self.toggle_password_btn.setChecked(bool(reveal))
        self.toggle_password_btn.setText("Hide password" if reveal else "Show password")
        self.toggle_password_btn.blockSignals(False)

    def _update_lines(self):
        """Refresh the left line-number gutter according to the editor block count."""
        self.line_nums.setPlainText("\n".join(str(i) for i in range(1, self.editor.blockCount()+1)))

    # ── CONNECTION ────────────────────────────
    # Mesh emits Qt signals for networking, media, chat, file, and commit events.
    # MainWindow connects those signals to UI/data handlers here.

    async def _connect(self):
        self.mesh=Mesh(self.ws_url,self.room,self.name,self.mpw,self.token,self.create)
        self.mesh.status.connect(lambda s: self._stlbl.setText(s))
        self.mesh.joined.connect(self._on_joined)
        self.mesh.join_failed.connect(self._on_join_failed)
        self.mesh.peer_joined.connect(self._on_peer_joined)
        self.mesh.peer_connected.connect(self._on_peer_connected)
        self.mesh.peer_left.connect(self._on_peer_left)
        self.mesh.kicked.connect(lambda r: QMessageBox.warning(self,"Kicked",f"Removed from {r}"))
        self.mesh.got_video.connect(self._on_video)
        self.mesh.peer_name_upd.connect(self._on_peer_name)
        self.mesh.peer_speaking.connect(self._on_speaking)
        self.mesh.got_fs_full.connect(self._fs_full)
        self.mesh.got_fs_del.connect(self._fs_del)
        self.mesh.got_fs_mkdir.connect(self._fs_mkdir)
        self.mesh.got_edit.connect(self._on_remote_edit)
        self.mesh.got_edit_resync_request.connect(self._on_edit_resync_request)
        self.mesh.peer_cam_state.connect(self._on_peer_cam_state)
        self.mesh.got_chat.connect(lambda n,t: self._chat(n,t))
        self.mesh.got_ai.connect(self._on_ai_log)
        self.mesh.got_ai_stream_start.connect(self._on_peer_ai_stream_start)
        self.mesh.got_ai_stream_token.connect(self._on_peer_ai_stream_token)
        self.mesh.got_ai_stream_end.connect(self._on_peer_ai_stream_end)
        self.mesh.commit_mode_changed.connect(self._on_commit_mode_changed)
        self.mesh.got_commit_request.connect(self._on_commit_request)
        self.mesh.got_commit_response.connect(self._on_commit_response)
        self.mesh.host_changed.connect(self._on_host_changed)
        self.mesh.meeting_ended.connect(self._on_meeting_ended)
        await self.mesh.start()
        self._update_commit_submit_visibility()
        can_share = self.is_host or (self.mesh and (not self._commit_mode) and self.mesh.peer_id not in self._restricted_peers)
        self.share_btn.setEnabled(bool(can_share))
        self.remove_share_btn.setEnabled(bool(can_share))
        if not can_share:
            self.share_btn.setToolTip("Restricted participants cannot share folders. Use Submit Commit instead.")
            self.remove_share_btn.setToolTip("Restricted participants cannot manage shared folders.")
        else:
            self.share_btn.setToolTip("")
            self.remove_share_btn.setToolTip("")
        if self.mesh.local_video:
            self.mesh.local_video.start()  # start the cam reader loop
            asyncio.create_task(self._local_cam_loop())
        if self.mesh.local_audio:
            asyncio.create_task(self._local_mic_monitor())

    async def _local_cam_loop(self):
        """Preview local camera. Loops forever, restarting monitor track if it dies."""
        src = self.mesh.local_video if self.mesh else None
        if not src: return
        while True:
            monitor = src.make_track()  # fresh queue each restart
            try:
                while True:
                    try:
                        vf, cam_off = await asyncio.wait_for(monitor._queue.get(), timeout=2.0)
                    except asyncio.TimeoutError:
                        # No frames for 2 s — source loop may have died; restart it
                        src.start()
                        continue
                    if cam_off or not src.enabled:
                        QTimer.singleShot(0, self.local_tile.show_avatar)
                    else:
                        img = vf.to_ndarray(format="rgb24"); h,w,_=img.shape; d=img.tobytes()
                        QTimer.singleShot(0, lambda dd=d,ww=w,hh=h: self.local_tile.set_frame(dd,ww,hh))
                        fw=self.float_wins.get("__local__")
                        if fw: QTimer.singleShot(0, lambda dd=d,ww=w,hh=h,f=fw: f.push_frame(dd,ww,hh))
            except asyncio.CancelledError:
                return   # deliberate shutdown — stop
            except Exception:
                # Something went wrong — remove dead monitor and retry after a short pause
                try: src._tracks.remove(monitor)
                except ValueError: pass
                await asyncio.sleep(0.5)
                src.start()  # ensure source loop is running before we make a new track

    async def _local_mic_monitor(self):
        """Monitor local mic volume and pulse the local tile on every voice frame."""
        src = self.mesh.local_audio
        if not src: return
        monitor = src.make_track()
        try:
            while True:
                f = await monitor._queue.get()
                try:
                    raw  = bytes(f.planes[0])
                    arr  = np.frombuffer(raw, dtype=np.int16)
                    rms  = float(np.sqrt(np.mean(arr.astype(np.float32) ** 2)))
                    speaking = rms > 300
                except Exception:
                    speaking = False
                if speaking:
                    QTimer.singleShot(0, self.local_tile.pulse)
                    fw = self.float_wins.get("__local__")
                    if fw:
                        QTimer.singleShot(0, fw.tile.pulse)
        except Exception:
            pass

    # ── SIGNAL HANDLERS ──────────────────────
    # These methods react to room and peer events produced by Mesh.

    def _on_joined(self,is_host,host_id,room,self_pid):
        """Handle successful room join and initialize host/share/encryption UI state."""
        self.is_host=is_host; self.host_id=host_id; self.self_pid=self_pid; self.room=room
        self.room_lbl.setText(f"Meeting: {room}"); self.room_info.setText(f"Meeting: {room}")
        self.host_info.setText(f"Host: {host_id[:14]}…" if len(host_id)>16 else f"Host: {host_id}")
        if is_host: self.host_badge.setText("⬡  HOST")
        self._refresh_password_visibility(False)
        can_share = self.is_host or (self.mesh and (not self._commit_mode) and self.mesh.peer_id not in self._restricted_peers)
        self.share_btn.setEnabled(bool(can_share))
        self.remove_share_btn.setEnabled(bool(can_share))
        self.kick_btn.setEnabled(is_host)
        self.settings_btn.setEnabled(is_host)
        self._init_workspace(room); self._chat("System",f"Joined: {room}",system=True)
        # Update encryption badge: green with padlock if password-protected, yellow if open
        if self.mpw:
            self.enc_badge.setText("🔒 E2E Encrypted")
            self.enc_badge.setStyleSheet(
                "background:#0a2010;color:#3fb950;border:1px solid #238636;"
                "border-radius:8px;font-size:10px;font-weight:700;padding:2px 8px;")
        else:
            self.enc_badge.setText("🔓 Encrypted (no password)")
            self.enc_badge.setStyleSheet(
                "background:#1a1400;color:#e3b341;border:1px solid #9e6a03;"
                "border-radius:8px;font-size:10px;font-weight:700;padding:2px 8px;")
            self._chat("System",
                "⚠  No meeting password set. Messages are AES-256 encrypted but all "
                "participants share the same key derived from the room name only. "
                "Set a meeting password for stronger security.", system=True)

    def _on_join_failed(self,msg):
        """Handle failed join, return to lobby, and close this window."""
        QMessageBox.critical(self,"Join failed",msg)
        try:
            if self.mesh:
                asyncio.create_task(self.mesh.stop())
        except Exception:
            pass
        self.hide()
        self.return_to_lobby.emit()
        self.close()

    def _on_peer_joined(self,pid):
        """Add a new peer to participant state and send permission state if host."""
        if not self.mesh: return
        name=self.mesh.peer_names.get(pid,pid[:12]+"…"); self.participants[pid]=name
        if pid not in self.tiles:
            t=VideoTile(name,pid); t.double_clicked.connect(self._pop_cam)
            self.tiles[pid]=t; self._rebuild_cams()
            self.peer_cnt.setText(str(len(self.tiles)))
            self._chat("System",f"{name} joined",system=True)
        else:
            # Peer already has a tile (name update or duplicate signal) — just refresh
            self._on_peer_name(pid, name)
        # Host re-sends the current commit/restriction state to every newly seen peer
        # so the Submit Commit button and share restrictions appear immediately.
        if self.is_host and self.mesh and pid:
            self.mesh.send_to(pid, {
                "type": "commit_mode",
                "enabled": self._commit_mode,
                "restricted": list(self._restricted_peers),
            })

    def _on_peer_connected(self, pid):
        """When a peer's datachannel opens, send them every file once as full text."""
        asyncio.create_task(self._send_all_files_to(pid))

    async def _send_all_files_to(self, pid):
        if not self.mesh or not self.shared_root:
            return
        await asyncio.sleep(0.25)
        try:
            files = self._iter_shareable_files()
        except Exception:
            return
        peer_hashes = self._peer_synced_hashes.setdefault(pid, {})
        count = 0
        for path in files:
            try:
                rel = path.relative_to(self.shared_root).as_posix()
                text = path.read_text(encoding="utf-8", errors="replace")
                digest = sha256b(text.encode("utf-8", errors="replace"))
                if peer_hashes.get(rel) == digest:
                    continue
                self.mesh.send_full_file(pid, rel, text)
                peer_hashes[rel] = digest
                count += 1
                if count % 10 == 0:
                    await asyncio.sleep(0.10)
                else:
                    await asyncio.sleep(0.01)
            except Exception as e:
                print(f"send_all_files: skipping {path}: {e}")
        if count:
            self._stlbl.setText(f"Synced {count} file(s) to peer")

    def _on_peer_left(self,pid):
        """Remove a peer participant, camera tile, and floating window."""
        name=self.participants.pop(pid,pid)
        t=self.tiles.pop(pid,None)
        if t: t.setParent(None)
        fw=self.float_wins.pop(pid,None)
        if fw:
            try: fw.close()
            except Exception: pass
        self._rebuild_cams()
        self.peer_cnt.setText(str(len(self.tiles)))
        self._chat("System",f"{name} left",system=True)

    def _on_peer_name(self,pid,name):
        """Update a peer display name and host badge text."""
        self.participants[pid]=name
        if pid in self.tiles:
            display=name+(" ⬡" if pid==self.host_id else "")
            self.tiles[pid].set_title(display)

    def _on_video(self,pid,rgb,w,h):
        """Push a received video frame into the peer tile and optional floating window."""
        t=self.tiles.get(pid)
        if t: t.set_frame(rgb,w,h)
        fw=self.float_wins.get(pid)
        if fw: fw.push_frame(rgb,w,h)

    def _on_speaking(self, pid, v):
        """Pulse a peer tile when voice activity is detected."""
        if not v:
            return   # fade handled by the tile's own QTimer — no explicit off needed
        t = self.tiles.get(pid)
        if t: t.pulse()
        fw = self.float_wins.get(pid)
        if fw: fw.tile.pulse()

    def _pop_cam(self,pid):
        """Open or focus a floating camera window for the selected participant."""
        if pid in self.float_wins:
            w=self.float_wins[pid]; w.raise_(); w.activateWindow(); return
        name=self.participants.get(pid,self.name if pid=="__local__" else pid)
        fw=FloatingCameraWindow(name,pid,self); self.float_wins[pid]=fw
        fw.destroyed.connect(lambda _,p=pid: self.float_wins.pop(p,None))
        fw.show()

    def _rebuild_cams(self):
        """Rebuild participant display as either camera tiles or compact rows."""
        # Clear grid
        for i in reversed(range(self._cam_grid.count())):
            item=self._cam_grid.itemAt(i)
            if item and item.widget(): item.widget().setParent(None)
        # Remove any compact rows
        for child in self._cam_gw.findChildren(QFrame, "CompactRow"):
            child.deleteLater()

        if self._show_peer_cams:
            # ── Camera tile grid (2 columns) ──────────────────
            tiles=list(self.tiles.items())
            for idx,(pid,tile) in enumerate(tiles):
                tile.setMinimumSize(120,130); tile.show()
                selected = (pid == self._selected_peer)
                border_color = "#388bfd" if selected else "#30363d"
                tile.setStyleSheet(
                    f"QFrame{{background:#161b22;border:2px solid {border_color};border-radius:8px;}}"
                )
                tile.mousePressEvent = (lambda e, p=pid: self._select_peer(p))
                r,c=divmod(idx,2); self._cam_grid.addWidget(tile,r,c)
        else:
            # ── Compact list: hide tiles, show name rows ───────
            for tile in self.tiles.values(): tile.hide()
            for idx,(pid,tile) in enumerate(self.tiles.items()):
                row=QFrame(self._cam_gw); row.setObjectName("CompactRow")
                row._peer_id = pid   # store for speaking indicator lookup
                row.setFixedHeight(44)
                selected = (pid == self._selected_peer)
                border_color = "#388bfd" if selected else "#30363d"
                row.setStyleSheet(f"QFrame#CompactRow{{background:#161b22;border:1px solid {border_color};border-radius:6px;}}")
                rl2=QHBoxLayout(row); rl2.setContentsMargins(8,4,8,4); rl2.setSpacing(8)
                av=AvatarLabel(tile.title.replace(" (You)",""),32); rl2.addWidget(av)
                is_you=pid=="__local__"
                name_txt=tile.title
                nl=QLabel(name_txt); nl.setStyleSheet("color:#e6edf3;font-weight:600;font-size:12px;"); rl2.addWidget(nl,1)
                if not is_you:
                    dot=QLabel("●"); dot.setStyleSheet("color:#3fb950;font-size:8px;"); rl2.addWidget(dot)
                row.mousePressEvent = (lambda e, p=pid: self._select_peer(p))
                self._cam_grid.addWidget(row,idx,0,1,2)

    # ── CAM/MIC ───────────────────────────────
    # Local media controls update both the local UI and remote peer state.

    def _toggle_cam(self,v):
        """Enable or disable local camera and broadcast camera state to peers."""
        self._cam_on=v; self.cam_btn.setText("📷  Cam" if v else "📷  Off")
        if self.mesh and self.mesh.local_video:
            src = self.mesh.local_video
            src.set_enabled(v)
            if v:
                # Re-open the capture device if it was released or never opened
                if not src.available or (src._cap is not None and not src._cap.isOpened()):
                    try:
                        import cv2 as _cv2
                        src._cap = None
                        backends = [_cv2.CAP_DSHOW, _cv2.CAP_MSMF] if os.name == "nt" else [None]
                        for backend in backends:
                            cap = _cv2.VideoCapture(0, backend) if backend is not None else _cv2.VideoCapture(0)
                            if cap and cap.isOpened():
                                ok, _ = cap.read()
                                if ok:
                                    src._cap = cap
                                    break
                            try:
                                cap.release()
                            except Exception:
                                pass
                        src.available = bool(src._cap and src._cap.isOpened())
                    except Exception:
                        pass
                # Restart the reader loop if it was cancelled or never ran
                src.start()
        # Immediately update local tile
        if not v:
            self.local_tile.show_avatar()
            fw=self.float_wins.get("__local__")
            if fw: fw.tile.show_avatar()
        # Broadcast so peers update our tile on their side
        if self.mesh and self.mesh.peer_id:
            self.mesh.broadcast({"type":"cam_state","enabled":v,"peerId":self.mesh.peer_id})

    def _toggle_mic(self,v):
        """Enable or disable local microphone capture."""
        self._mic_on=v; self.mic_btn.setText("🎤  Mic" if v else "🎤  Muted")
        if self.mesh and self.mesh.local_audio: self.mesh.local_audio.set_enabled(v)

    # ── CHAT ─────────────────────────────────
    # Chat messages are displayed locally and sent through Mesh to the meeting.

    def _chat(self,name,text,system=False):
        """Append a message to the chat view."""
        c=self.chat_view.textCursor(); c.movePosition(QTextCursor.End); self.chat_view.setTextCursor(c)
        if system:
            self.chat_view.append(f'<span style="color:#30363d;font-size:11px;">— {text} —</span>')
        else:
            r,g,b=avatar_color(name)
            self.chat_view.append(f'<b style="color:rgb({r},{g},{b});">{name}:</b> <span style="color:#c9d1d9;">{text}</span>')
        self.chat_view.verticalScrollBar().setValue(self.chat_view.verticalScrollBar().maximum())

    def _send_chat(self):
        """Send the typed chat message through Mesh and show it locally."""
        txt=self.chat_in.text().strip()
        if not txt: return
        if self.mesh: self.mesh.send_chat(self.name,txt)
        self._chat(self.name,txt); self.chat_in.clear()

    # ── REAL-TIME OT EDITING ─────────────────
    # Despite the old title, this code uses latest-full-text sync with debounce,
    # line-level visual markers, and optional host commit approval.

    def _on_edit(self):
        """Track local edits cheaply, and let the debounce timer do the heavy sync work."""
        if self._edit_guard or not self.current_rel or not self.store:
            return
        cur = self.editor.textCursor()
        line = cur.blockNumber()
        r,g,b = avatar_color(self.name)
        self._author_changes[line] = {"author": self.name, "color": f"#{r:02x}{g:02x}{b:02x}"}
        self._gutter_dirty = True
        if self.mesh:
            now = time.time()
            key = f"{self.current_rel}:{line}"
            if now - float(self._typing_sent_at.get(key, 0.0)) > 0.45:
                self._typing_sent_at[key] = now
                self.mesh.send_typing(self.current_rel, line, self.name)
        text_len = len(self.editor.toPlainText())
        delay = 120
        if text_len >= 500_000:
            delay = 950
        elif text_len >= 200_000:
            delay = 700
        elif text_len >= 80_000:
            delay = 450
        elif text_len >= 20_000:
            delay = 220
        self._edit_timer.start(delay)

    def _broadcast_edit(self):
        """Debounced latest-only editor sync."""
        if not self.current_rel or not self.store:
            return
        rel = self.current_rel
        text = self.editor.toPlainText()
        self.store.set(rel, text)

        needs_commit = (
            not self.is_host and self.mesh and
            (self._commit_mode or (self.mesh.peer_id in self._restricted_peers))
        )
        if needs_commit:
            return

        if self._last_broadcast_text.get(rel) == text:
            return

        now = time.time()
        last_sent = float(self._last_edit_sent_at.get(rel, 0.0))
        text_len = len(text or "")
        min_gap = 0.10
        if text_len >= 500_000:
            min_gap = 0.90
        elif text_len >= 200_000:
            min_gap = 0.65
        elif text_len >= 80_000:
            min_gap = 0.45
        elif text_len >= 20_000:
            min_gap = 0.25
        if (now - last_sent) < min_gap:
            self._edit_timer.start(int(min_gap * 1000))
            return

        self._queue_disk_write(rel, text)
        if self.mesh:
            self.mesh.send_edit(rel, text)
        self._last_broadcast_text[rel] = text
        self._last_edit_sent_at[rel] = now

    def _submit_commit(self):
        """Explicit 'Submit Commit' button: send current file to host for approval."""
        if not self.current_rel or not self.store or not self.mesh: return
        if not self.mesh.host_id:
            self._chat("System", "No host found — cannot submit commit.", system=True); return
        text = self.store.get(self.current_rel)
        import uuid as _uuid
        commit_id = _uuid.uuid4().hex[:12]
        # Remember old text so diff can be shown
        old_text = ""
        if self.shared_root:
            try:
                old_text = (self.shared_root / self.current_rel).read_text(encoding="utf-8", errors="replace")
            except Exception:
                pass
        self._pending_my_commits[commit_id] = self.current_rel
        self.mesh.send_commit_request(self.mesh.host_id, commit_id, self.current_rel, text, old_text)
        self.commit_submit_btn.setEnabled(False)
        self.commit_submit_btn.setText("⏳  Awaiting approval…")
        self._chat("System", f"Commit request sent for {self.current_rel} — awaiting host approval", system=True)

    def _update_commit_submit_visibility(self):
        """Show/hide the Submit Commit button depending on whether this peer is restricted."""
        if not self.mesh: return
        needs_commit = (
            not self.is_host and
            (self._commit_mode or (self.mesh.peer_id in self._restricted_peers))
        )
        self.commit_submit_btn.setVisible(needs_commit)
        if needs_commit:
            self.commit_submit_btn.setEnabled(True)
            self.commit_submit_btn.setText("📤  Submit Commit")

    def _on_peer_typing(self, peer_id: str, rel: str, line: int, name: str):
        """Show typing status when another peer edits the currently open file."""
        if not self.mesh or peer_id == self.mesh.peer_id:
            return
        if self.current_rel and rel and rel.replace("\\", "/") == self.current_rel.replace("\\", "/"):
            self._set_typing_status(f"{name} is typing…")
            self._typing_status_clear.start(1200)
            self._show_typing_label(name, max(0, int(line or 0)))


    def _on_edit_resync_request(self, requester_peer_id: str, rel: str):
        """A peer could not apply our delta; send them a full-file resync."""
        if not self.mesh:
            return
        rel_norm = (rel or "").replace("\\", "/")
        text = ""
        if self.store:
            text = self.store.get(rel_norm)
        if text == "" and self.shared_root:
            try:
                p = self.shared_root / rel_norm
                if p.exists() and p.is_file():
                    text = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                pass
        self.mesh._edit_shadow[rel_norm] = text
        self.mesh.send_to(requester_peer_id, {"type":"edit","file":rel_norm,"text":text,"name":self.name})

    def _on_remote_edit(self, peer_id: str, rel: str, text: str):
        """Receive full file text from a peer. Update store, disk, and editor."""
        if not self.store: return
        rel_norm = (rel or "").replace("\\", "/")
        cur_norm = (self.current_rel or "").replace("\\", "/")
        self.store.set(rel_norm or rel, text)
        self._last_broadcast_text[rel_norm or rel] = text
        if self.mesh:
            self.mesh._edit_shadow[rel_norm or rel] = text
        name = self.mesh.peer_names.get(peer_id, peer_id[:8]) if self.mesh else peer_id
        self._set_typing_status(f"{name} updated {rel_norm or rel}")
        self._typing_status_clear.start(1800)
        r,g,b = avatar_color(name)
        color = f"#{r:02x}{g:02x}{b:02x}"
        # Queue disk writes instead of blocking the UI thread on every incoming edit.
        self._queue_disk_write(rel_norm or rel, text)
        if self.shared_root:
            try:
                out = self.shared_root / (rel_norm or rel)
                self._refresh_tree_for_path(out)
            except Exception:
                pass
        # Apply to editor if this is the open file, but coalesce bursts.
        if (rel_norm or rel) == cur_norm:
            self._queue_remote_edit_apply(rel_norm or rel, text, name, color)

    def _apply_remote_text(self, new_text: str, author: str, color: str):
        """Patch the editor with new_text while keeping cursor/scroll stable and avoiding signal storms."""
        import difflib
        old_text = self.editor.toPlainText()
        if old_text == new_text:
            return
        cur = self.editor.textCursor()
        saved_line = cur.blockNumber()
        saved_col = cur.positionInBlock()
        vbar = self.editor.verticalScrollBar()
        saved_scroll = vbar.value() if vbar else 0

        self._edit_guard = True
        blocker = QSignalBlocker(self.editor)
        try:
            self.editor.setUpdatesEnabled(False)
            self.editor.setPlainText(new_text)
        finally:
            self.editor.setUpdatesEnabled(True)
            self._edit_guard = False
            del blocker

        doc = self.editor.document()
        block = doc.findBlockByNumber(min(saved_line, max(0, doc.blockCount() - 1)))
        rc = self.editor.textCursor()
        rc.setPosition(block.position() + min(saved_col, max(0, block.length() - 1)))
        self.editor.setTextCursor(rc)
        if vbar:
            vbar.setValue(min(saved_scroll, vbar.maximum()))
        self._update_lines()

        if len(new_text or "") <= 120000:
            old_lines = old_text.splitlines()
            new_lines = new_text.splitlines()
            first_changed = None
            for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
                if tag != "equal":
                    if first_changed is None:
                        first_changed = j1
                    for ln in range(j1, max(j1, j2)):
                        self._author_changes[ln] = {"author": author, "color": color}
            self._gutter_dirty = True
            if first_changed is not None:
                self._show_typing_label(author, first_changed)
        else:
            self._gutter_dirty = True

    # ── SYNTAX HIGHLIGHTING ──────────────────
    # Syntax highlighting is disabled for very large files to prevent editor lag.

    def _set_hl(self,ext):
        """Convenience wrapper for configuring syntax highlighting."""
        self._configure_highlighter(ext, len(self.editor.toPlainText() or ""))

    # ── FILE OPEN ────────────────────────────
    # Opening a file seeds both the TextStore and the editor with disk content.

    def _open_file(self,index):
        """Open a selected file from the shared workspace into the editor."""
        if not self.shared_root: return
        path=pathlib.Path(self.fs_model.filePath(index))
        if not path.is_file(): return
        try: rel=path.relative_to(self.shared_root).as_posix()
        except Exception: return
        self.current_rel=rel; self.file_lbl.setText(rel)

        # Always read the full file from disk — show everything to the user.
        # The delta engine is seeded with this content so future edits
        # are diffed against it; only the tiny diffs are sent over the wire.
        try:
            file_content=path.read_text(encoding="utf-8",errors="replace")
        except Exception:
            file_content=""

        if self.store:
            self.store.set(rel, file_content)
        self._last_broadcast_text[rel] = file_content
        display_content = file_content
        self._configure_highlighter(path.suffix, len(display_content or ""))

        self._edit_guard=True
        try:
            self.editor.setPlainText(display_content); self._update_lines()
        finally:
            self._edit_guard=False
        self.tabs.setCurrentIndex(1)

    def _save_file(self):
        """Write the current editor/store content to disk and clear author-change markers."""
        if not self.current_rel or not self.shared_root: return
        if self._pending_disk_writes:
            self._flush_pending_disk_writes()
        path=self.shared_root/self.current_rel
        try:
            content=self.store.get(self.current_rel) if self.store else self.editor.toPlainText()
            path.write_text(content,encoding="utf-8")
            # Commit: clear all pending change annotations
            self._author_changes.clear()
            self._gutter_dirty = True
        except Exception as e: QMessageBox.critical(self,"Save failed",str(e))

    def _set_typing_status(self, text: str):
        """Update the small typing/status label in the top bar."""
        lbl = getattr(self, "typing_lbl", None)
        if lbl is not None:
            try:
                lbl.setText(text)
            except Exception:
                pass

    def _show_typing_label(self, name: str, line: int, source: str = "user"):
        """Show a tiny floating label next to a changed line, then fade it out."""
        try:
            block = self.editor.document().findBlockByNumber(line)
            if not block.isValid(): return
            cur = self.editor.textCursor()
            cur.setPosition(block.position())
            rect = self.editor.cursorRect(cur)
        except Exception:
            return
        r,g,b = avatar_color(name)
        color = f"rgb({r},{g},{b})" if source != "ai" else "rgb(227,179,65)"
        icon = "🤖 " if source == "ai" else "✎ "
        lbl = QLabel(f"{icon}{name}", self.editor)
        lbl.setStyleSheet(
            f"background:rgba(13,17,23,0.92);color:{color};"
            "font-size:10px;font-weight:700;padding:2px 7px;border-radius:4px;"
            f"border:1px solid {color};"
        )
        lbl.adjustSize()
        # Place to the right of cursor, or left if near right edge
        ex = rect.right() + 6
        ey = rect.top()
        if ex + lbl.width() > self.editor.width() - 4:
            ex = max(0, rect.left() - lbl.width() - 6)
        lbl.move(max(0, ex), max(0, ey))
        lbl.show()
        lbl.raise_()
        # Disappear after 2 s
        QTimer.singleShot(2000, lambda: (lbl.deleteLater() if lbl else None))

    def _maybe_repaint_gutters(self):
        """Only repaint gutter if something changed and editor is visible."""
        if self._gutter_dirty and self.editor.isVisible():
            self._gutter_dirty = False
            self._repaint_gutters()

    def _repaint_gutters(self):
        """Overlay coloured author dots on the line-number gutter.
        Uses block geometry so positioning is accurate regardless of scroll position.
        """
        # Clear previous overlay dots
        try:
            for child in self.line_nums.findChildren(QLabel):
                try: child.deleteLater()
                except Exception: pass
        except Exception: pass
        try:
            self.line_nums.setPlainText("\n".join(str(i) for i in range(1, self.editor.blockCount()+1)))
        except Exception: pass
        if not self._author_changes or not self.editor.isVisible():
            return
        # Walk visible blocks and paint dots using editor's block geometry
        block = self.editor.document().begin()
        while block.isValid():
            line_no = block.blockNumber()
            if line_no in self._author_changes:
                info = self._author_changes[line_no]
                layout = block.layout()
                if layout:
                    # blockBoundingGeometry gives position relative to document
                    geo = self.editor.document().documentLayout().blockBoundingRect(block)
                    y_doc = int(geo.top())
                    # Convert doc-relative Y to viewport-relative Y
                    y_vp = y_doc - self.editor.verticalScrollBar().value()
                    if 0 <= y_vp < self.line_nums.height():
                        dot = QLabel("●", self.line_nums)
                        dot.setStyleSheet(
                            f"color:{info['color']};font-size:8px;"
                            "background:transparent;border:none;"
                        )
                        dot.move(1, y_vp + 2)
                        dot.show()
            block = block.next()

    # ── AI ENGINE MANAGEMENT ─────────────────
    # AI settings are saved locally and used to rebuild the agent on demand.

    def _ai_config_path(self) -> pathlib.Path:
        return app_root() / "ai_config.json"

    def _load_ai_config(self) -> dict:
        defaults = {
            "engine": "Ollama (LangChain)",
            "claude_api_key": "",
            "ollama_url": "http://127.0.0.1:11434",
            "ollama_model": "qwen2.5",
        }
        try:
            data = json.loads(self._ai_config_path().read_text())
            if not isinstance(data, dict):
                return dict(defaults)
            cfg = dict(defaults)
            cfg.update(data)
            if not cfg.get("ollama_url", "").strip():
                cfg["ollama_url"] = defaults["ollama_url"]
            if not cfg.get("ollama_model", "").strip():
                cfg["ollama_model"] = defaults["ollama_model"]
            return cfg
        except Exception:
            return dict(defaults)

    def _save_ai_config(self, cfg: dict):
        """Save AI engine configuration, filling missing values with defaults."""
        try:
            cfg = dict(cfg or {})
            if not str(cfg.get("ollama_url", "")).strip():
                cfg["ollama_url"] = "http://127.0.0.1:11434"
            if not str(cfg.get("ollama_model", "")).strip():
                cfg["ollama_model"] = "qwen2.5"
            if not str(cfg.get("engine", "")).strip():
                cfg["engine"] = "Ollama (LangChain)"
            self._ai_config_path().write_text(json.dumps(cfg, indent=2))
        except Exception:
            pass

    def _init_agent(self):
        """Load saved AI config and create the initial ViewShareAgent instance."""
        cfg = self._load_ai_config()
        engine_name = cfg.get("engine", "Claude API")
        idx = self.ai_engine.findText(engine_name)
        if idx >= 0:
            self.ai_engine.setCurrentIndex(idx)
        self._rebuild_agent(cfg)

    def _on_engine_changed(self):
        """Persist the selected AI engine and rebuild the agent."""
        cfg = self._load_ai_config()
        cfg["engine"] = self.ai_engine.currentText()
        self._save_ai_config(cfg)
        self._rebuild_agent(cfg)

    def _rebuild_agent(self, cfg: dict):
        """Create a ViewShareAgent and update the visible AI status label."""
        engine = cfg.get("engine", "Claude API")
        try:
            self._agent = ViewShareAgent(
                engine=engine,
                claude_api_key=cfg.get("claude_api_key", ""),
                ollama_url=cfg.get("ollama_url", ""),
                ollama_model=cfg.get("ollama_model", "qwen2.5"),
                workspace_getter=lambda: self.shared_root,
                store_getter=lambda: self.store,
                current_file_getter=lambda: self.current_rel,
                file_write_callback=self._on_agent_file_write,
                commit_required_getter=self._agent_requires_commit,
                commit_request_callback=self._queue_agent_commit_request,
            )
            ok, msg = self._agent.check()
            if ok:
                self.ai_status_lbl.setText(f"● {engine} ready")
                self.ai_status_lbl.setStyleSheet("color:#3fb950;font-size:10px;")
            else:
                self.ai_status_lbl.setText(f"● {msg}")
                self.ai_status_lbl.setStyleSheet("color:#e3b341;font-size:10px;")
        except Exception as e:
            self.ai_status_lbl.setText(f"● Error: {e}")
            self.ai_status_lbl.setStyleSheet("color:#f85149;font-size:10px;")

    def _open_ai_settings(self):
        """Open the AI settings dialog and apply saved changes."""
        cfg = self._load_ai_config()
        dlg = AISettingsDialog(self, cfg)
        if dlg.exec() == QDialog.Accepted:
            new_cfg = dlg.get_config()
            self._save_ai_config(new_cfg)
            idx = self.ai_engine.findText(new_cfg.get("engine", "Claude API"))
            if idx >= 0:
                self.ai_engine.setCurrentIndex(idx)
            self._rebuild_agent(new_cfg)

    # ── AI AGENT ─────────────────────────────
    # AI can answer questions and propose edits. Restricted users cannot apply
    # direct file changes; their AI edits go through the commit approval flow.

    def _agent_requires_commit(self) -> bool:
        return bool(
            self.mesh and not self.is_host and
            (self._commit_mode or (self.mesh.peer_id in self._restricted_peers))
        )

    def _ai_workspace_change_blocked(self) -> bool:
        return self._agent_requires_commit()

    def _notify_ai_workspace_change_blocked(self) -> None:
        msg = "AI blocked: you do not have permission to change workspace files or folders directly. Submit a commit request to the host instead."
        self._chat("System", msg, system=True)
        self.ai_log.append(
            '<div style="margin:6px 0;color:#f85149;">'
            'AI blocked: you do not have permission to change workspace files or folders directly. '
            'Use <b>Submit Commit</b> to ask the host for approval.'
            '</div>'
        )
        self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())

    def _encode_mkdir_commit_rel(self, rel: str) -> str:
        rel = (rel or "").strip().replace("\\", "/").lstrip("/")
        return f"__viewshare_mkdir__/{rel}"

    def _is_mkdir_commit_rel(self, rel: str) -> bool:
        return isinstance(rel, str) and rel.startswith("__viewshare_mkdir__/")

    def _decode_mkdir_commit_rel(self, rel: str) -> str:
        if self._is_mkdir_commit_rel(rel):
            return rel.split("/", 1)[1]
        return rel

    def _queue_agent_mkdir_commit_request(self, rel: str) -> str:
        if not self.mesh or not self.mesh.host_id:
            return "No host found — cannot submit AI folder creation request."
        rel = (rel or "").strip().replace("\\", "/").lstrip("/")
        import uuid as _uuid
        commit_id = _uuid.uuid4().hex[:12]
        encoded_rel = self._encode_mkdir_commit_rel(rel)
        self._pending_my_commits[commit_id] = encoded_rel
        self.mesh.send_commit_request(self.mesh.host_id, commit_id, encoded_rel, "", "")

        def _notify():
            self.commit_submit_btn.setVisible(True)
            self.commit_submit_btn.setEnabled(False)
            self.commit_submit_btn.setText("⏳  AI folder request awaiting approval…")
            self._chat("System",
                       f"⬡ AI requested folder creation for {rel} — awaiting host approval "
                       f"(the folder is unchanged until approved)",
                       system=True)
        QTimer.singleShot(0, _notify)
        return f"✓ Folder creation request sent for {rel} — awaiting host approval"

    def _queue_agent_commit_request(self, rel: str, new_content: str, old_text: str = "") -> str:
        """Queue an AI-generated edit through the normal host approval flow.

        SECURITY: does NOT apply the content to the local store or editor until
        the host approves it.  Previewing unapproved content locally would:
          1. Pollute the store so a subsequent manual keystroke could accidentally
             broadcast the AI content to peers.
          2. Mislead the user into thinking the change is already applied.
        The editor stays unchanged; the user sees a chat notice and the commit
        button becomes visible so they know a request is in flight.
        """
        if not self.mesh or not self.mesh.host_id:
            return "No host found — cannot submit AI commit request."

        import uuid as _uuid
        commit_id = _uuid.uuid4().hex[:12]
        self._pending_my_commits[commit_id] = rel
        existed_before = bool((self.store and (rel in getattr(self.store, "_texts", {}))) or (self.shared_root and (self.shared_root / rel).exists()))
        self._pending_ai_commit_reverts[commit_id] = {"rel": rel, "old_text": old_text or "", "new_text": new_content, "existed_before": existed_before}

        # Read the current on-disk version as the baseline for the diff shown to the host.
        if not old_text and self.shared_root:
            try:
                src = self.shared_root / rel
                existed_before = existed_before or src.exists()
                old_text = src.read_text(encoding="utf-8", errors="replace")
            except Exception:
                old_text = ""

        self.mesh.send_commit_request(self.mesh.host_id, commit_id, rel, new_content, old_text)

        def _notify():
            self.commit_submit_btn.setVisible(True)
            self.commit_submit_btn.setEnabled(False)
            self.commit_submit_btn.setText("⏳  AI commit awaiting approval…")
            self._chat("System",
                       f"⬡ AI requested commit for {rel} — awaiting host approval "
                       f"(your local file is unchanged until approved)",
                       system=True)
        QTimer.singleShot(0, _notify)

        return f"✓ Commit request sent for {rel} ({len(new_content)} chars) — awaiting host approval"

    def _friendly_ai_summary_from_actions(self, answer: str, fallback: str = "Applied AI workspace change(s).") -> str:
        text = (answer or "").strip()
        if not text:
            return fallback
        mkdirs, edits = self._extract_ai_actions(text)
        parts = []
        if mkdirs:
            parts.extend(f"AI created folder: {rel}/" for rel in mkdirs)
        if edits:
            parts.extend(f"AI updated file: {rel}" for rel, _ in edits)
        if parts:
            return "\n".join(parts)
        if "EDIT MODE RULES:" in text or "Resolved target path:" in text or "<viewshare-" in text:
            return fallback
        return text

    def _on_ai_log(self, asker, prompt, answer):
        """Called when a peer's completed AI answer arrives over P2P."""
        clean_answer = self._friendly_ai_summary_from_actions(answer, "Applied AI workspace change(s).")
        safe_prompt = html.escape(prompt[:200] + ("…" if len(prompt) > 200 else "")).replace("\n", "<br>")
        safe_answer = html.escape(clean_answer).replace(" ", "&nbsp;").replace("\n", "<br>")
        self.ai_log.append(
            f'<div style="margin:6px 0;border-left:2px solid #388bfd;padding-left:8px;">'
            f'<b style="color:#58a6ff;">{html.escape(asker)}</b> asked: '
            f'<span style="color:#8b949e;">{safe_prompt}</span><br>'
            f'<b style="color:#3fb950;">AI:</b> <span style="color:#e6edf3;white-space:pre-wrap;">{safe_answer}</span></div>'
        )
        self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())

    def _on_peer_ai_stream_start(self, mid: str, asker: str, prompt: str):
        self._peer_ai_streams[mid] = {"asker": asker, "prompt": prompt}
        safe_prompt = html.escape(prompt[:200] + ("…" if len(prompt) > 200 else "")).replace("\n", "<br>")
        self.ai_log.append(
            f'<div style="margin:6px 0;border-left:2px solid #58a6ff;padding-left:8px;">'
            f'<b style="color:#58a6ff;">{html.escape(asker)}</b> asked: '
            f'<span style="color:#8b949e;">{safe_prompt}</span><br>'
            f'<b style="color:#e3b341;">⬡ AI (streaming):</b> '
        )
        self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())

    def _on_peer_ai_stream_token(self, mid: str, chunk: str):
        return

    def _on_peer_ai_stream_end(self, mid: str):
        return

    # ── AI answer post-processing ──────────────────────────

    def _detect_prompt_language(self, prompt: str) -> str:
        """Return the main language of the user's request for same-language AI replies."""
        prompt = prompt or ""
        heb = len(re.findall(r"[\u0590-\u05FF]", prompt))
        cjk = len(re.findall(r"[\u4E00-\u9FFF]", prompt))
        arabic = len(re.findall(r"[\u0600-\u06FF]", prompt))
        latin = len(re.findall(r"[A-Za-z]", prompt))
        scores = {"he": heb, "zh": cjk, "ar": arabic, "en": latin}
        lang = max(scores, key=scores.get)
        return lang if scores[lang] > 0 else "en"

    def _line_matches_prompt_language(self, line: str, lang: str) -> bool:
        """Heuristic filter that removes accidental foreign-language lines."""
        if not line.strip():
            return True
        if re.search(r"[`{}<>();=]|^[\s\-•*\d.:/\\]+$|\b[A-Za-z_][A-Za-z0-9_]*\s*\(", line):
            return True
        heb = len(re.findall(r"[\u0590-\u05FF]", line))
        cjk = len(re.findall(r"[\u4E00-\u9FFF]", line))
        arabic = len(re.findall(r"[\u0600-\u06FF]", line))
        if lang == "he" and (cjk or arabic):
            return False
        if lang == "zh" and (heb or arabic):
            return False
        if lang == "ar" and (heb or cjk):
            return False
        if lang == "en" and (heb or cjk or arabic):
            return False
        return True

    def _post_process_answer(self, raw: str, user_prompt: str, edit_mode: bool = False, applied: bool = False) -> str:
        """Clean the model answer before it is shown or saved in AI history."""
        text = (raw or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        lang = self._detect_prompt_language(user_prompt)
        if not text or text.lower() in {"(no response)", "no response", "none", "null"}:
            messages = {
                "he": "לא התקבלה תשובה מה־AI. נסה שוב או פתח תיקייה/קובץ לפני השאלה.",
                "zh": "AI 没有返回有效回答。请重试，或先打开文件夹/文件。",
                "ar": "لم تصل إجابة صالحة من الذكاء الاصطناعي. حاول مرة أخرى أو افتح مجلدًا/ملفًا أولًا.",
                "en": "The AI did not return a usable response. Try again or open a folder/file first.",
            }
            return messages.get(lang, messages["en"])
        filler_patterns = [
            r"^\s*(sure|certainly|of course|here(?:'s| is) (?:the )?(?:answer|code|fix)|i can help with that)[.!,:\-\s]*",
            r"^\s*(hello|hi|hey)[!,.\s-]*",
            r"^\s*(שלום|בטח|כמובן|הנה(?: התשובה| הקוד| התיקון)?)[!,.\s:־-]*",
            r"^\s*(当然|可以|好的|你好|以下是)[，。!！\s:：-]*",
            r"^\s*(بالتأكيد|طبعًا|حسنًا|مرحبًا)[،.!\s:：-]*",
        ]
        changed = True
        while changed:
            changed = False
            for pat in filler_patterns:
                new = re.sub(pat, "", text, count=1, flags=re.IGNORECASE)
                if new != text:
                    text = new.strip()
                    changed = True
        cleaned_lines = []
        in_code = False
        for line in text.split("\n"):
            if line.strip().startswith("```"):
                in_code = not in_code
                cleaned_lines.append(line)
                continue
            if in_code or self._line_matches_prompt_language(line, lang):
                cleaned_lines.append(line)
        text = "\n".join(cleaned_lines).strip()
        if "<viewshare-edit" in text or "<viewshare-mkdir" in text:
            mkdirs, edits = self._extract_ai_actions(text)
            parts = []
            parts.extend(f"AI created folder: {rel}/" for rel in mkdirs)
            parts.extend(f"AI updated file: {rel}" for rel, _ in edits)
            text = "\n".join(parts).strip() or ("Applied AI workspace change(s)." if applied else "AI prepared workspace change(s).")
        if edit_mode and not applied and not re.search(r"```[\s\S]*?```", text):
            if lang == "he":
                text += "\n\nלא בוצע שינוי בקובץ. ה־AI לא החזיר בלוק שינוי תקין, ולכן לא היה מה להחיל."
            elif lang == "zh":
                text += "\n\n未修改文件：AI 没有返回有效的修改块。"
            else:
                text += "\n\nNo file was changed because the AI did not return a valid edit block."
        return text.strip()

    @staticmethod
    def _syntax_highlight(code: str, lang: str) -> str:
        """
        Apply basic syntax highlighting to a code string and return HTML.

        Handles: keywords, strings, comments, numbers, decorators, and operators.
        Works for Python, JS/TS, and falls back gracefully for other languages.
        Input code must NOT be pre-escaped — this function does the escaping.
        """
        import re as _re

        # Language-specific keyword sets
        PY_KW = {
            "False","None","True","and","as","assert","async","await","break","class",
            "continue","def","del","elif","else","except","finally","for","from",
            "global","if","import","in","is","lambda","nonlocal","not","or","pass",
            "raise","return","try","while","with","yield","self","cls",
        }
        JS_KW = {
            "break","case","catch","class","const","continue","debugger","default",
            "delete","do","else","export","extends","finally","for","function","if",
            "import","in","instanceof","let","new","return","static","super","switch",
            "this","throw","try","typeof","var","void","while","with","yield",
            "async","await","of","from","null","undefined","true","false",
        }
        lang_l = lang.lower()
        if lang_l in ("python", "py", "python3"):
            keywords = PY_KW
        elif lang_l in ("javascript", "js", "typescript", "ts", "jsx", "tsx"):
            keywords = JS_KW
        else:
            keywords = PY_KW | JS_KW   # best-effort for unknown languages

        # Colour palette (GitHub dark theme inspired)
        C = {
            "kw":      "#ff7b72",   # keywords          — red-orange
            "str":     "#a5d6ff",   # strings           — light blue
            "comment": "#8b949e",   # comments          — grey
            "number":  "#79c0ff",   # numbers           — blue
            "deco":    "#d2a8ff",   # decorators/class  — purple
            "op":      "#ff7b72",   # operators         — red-orange
            "builtin": "#ffa657",   # builtins          — orange
            "default": "#e6edf3",   # plain text        — off-white
        }
        BUILTINS = {
            "print","len","range","enumerate","zip","map","filter","sorted","list",
            "dict","set","tuple","int","str","float","bool","type","isinstance",
            "hasattr","getattr","setattr","super","open","abs","max","min","sum",
            "any","all","repr","id","hash","callable","iter","next","vars","dir",
        }

        def span(color: str, text: str) -> str:
            return f'<span style="color:{color};">{html.escape(text)}</span>'

        # Tokenise line by line to handle comments and strings safely
        TOKEN = _re.compile(
            r'("""[\s\S]*?"""|'          # triple-double string
            r"'''[\s\S]*?'''|"           # triple-single string
            r'"(?:[^"\\]|\\.)*"|'        # double-quoted string
            r"'(?:[^'\\]|\\.)*'|"        # single-quoted string
            r'`(?:[^`\\]|\\.)*`|'        # template literal (JS)
            r'#[^\n]*|'                  # Python comment
            r'//[^\n]*|'                 # JS comment
            r'/\*[\s\S]*?\*/|'           # block comment
            r'\b0x[0-9a-fA-F]+\b|'      # hex number
            r'\b\d+\.?\d*\b|'           # decimal number
            r'@\w+|'                     # decorator
            r'\b[A-Za-z_]\w*\b|'        # identifier / keyword
            r'[+\-*/%=<>!&|^~?:]+|'     # operators
            r'.)',                       # any other char
            _re.DOTALL,
        )

        out = []
        for tok in TOKEN.findall(code):
            if tok.startswith(('"""', "'''", '"', "'", '`')):
                out.append(span(C["str"], tok))
            elif tok.startswith(('#', '//')):
                out.append(span(C["comment"], tok))
            elif tok.startswith('/*'):
                out.append(span(C["comment"], tok))
            elif tok.startswith('@'):
                out.append(span(C["deco"], tok))
            elif _re.fullmatch(r'0x[0-9a-fA-F]+|\d+\.?\d*', tok):
                out.append(span(C["number"], tok))
            elif tok in keywords:
                out.append(span(C["kw"], tok))
            elif tok in BUILTINS:
                out.append(span(C["builtin"], tok))
            elif _re.fullmatch(r'[+\-*/%=<>!&|^~?:]+', tok):
                out.append(span(C["op"], tok))
            else:
                out.append(html.escape(tok))
        return "".join(out)

    @staticmethod
    def _highlight_diff_lines(code_html_lines: list) -> list:
        """
        Given a list of already-highlighted HTML lines, wrap diff lines
        (+/-/@@) with background colours to make changes immediately obvious.

        +  added lines   → green tint background
        -  removed lines → red tint background
        @@ hunk header   → blue tint background
        """
        result = []
        for line in code_html_lines:
            # Strip HTML tags to check the first character of the raw line
            import re as _re
            raw = _re.sub(r'<[^>]+>', '', line)
            if raw.startswith('+') and not raw.startswith('+++'):
                result.append(
                    f'<div style="background:#1a3a2a;display:block;">{line}</div>'
                )
            elif raw.startswith('-') and not raw.startswith('---'):
                result.append(
                    f'<div style="background:#3a1a1a;display:block;">{line}</div>'
                )
            elif raw.startswith('@@'):
                result.append(
                    f'<div style="background:#0d2a3a;display:block;">{line}</div>'
                )
            else:
                result.append(f'<div style="display:block;">{line}</div>')
        return result

    @staticmethod
    def _md_code_to_html(text: str) -> str:
        """
        Convert markdown fenced code blocks into styled, syntax-highlighted HTML frames.

        Features:
        - Distinct bordered frame with a coloured language badge
        - Syntax highlighting for keywords, strings, comments, numbers, decorators
        - Diff-aware line colouring: green for added lines, red for removed lines
        - Plain text between fences is escaped and newlines become <br>
        """
        import re as _re

        # Language label → colour for the badge strip at the top of each code frame
        LANG_COLORS = {
            "python": "#3572A5", "py": "#3572A5",
            "javascript": "#f1e05a", "js": "#f1e05a",
            "typescript": "#2b7489", "ts": "#2b7489",
            "jsx": "#61dafb", "tsx": "#61dafb",
            "html": "#e34c26", "css": "#563d7c",
            "json": "#292929", "yaml": "#cb171e", "yml": "#cb171e",
            "bash": "#89e051", "sh": "#89e051",
            "diff": "#f0c040", "patch": "#f0c040",
            "sql": "#e38c00", "go": "#00ADD8",
            "rust": "#dea584", "rs": "#dea584",
            "java": "#b07219", "cpp": "#f34b7d", "c": "#555555",
        }
        DEFAULT_BADGE = "#388bfd"

        fence_re = _re.compile(r'```([^\n`]*)\n(.*?)```', _re.DOTALL)

        parts = []
        last_end = 0

        for m in fence_re.finditer(text):
            before = text[last_end:m.start()]
            if before:
                parts.append(html.escape(before).replace("\n", "<br>"))

            lang = m.group(1).strip()
            raw_code = m.group(2)
            lang_key = lang.lower()
            badge_color = LANG_COLORS.get(lang_key, DEFAULT_BADGE)
            badge_label = lang.upper() if lang else "CODE"

            # Detect diff/patch content even if not labelled as such
            is_diff = lang_key in ("diff", "patch") or (
                not lang and bool(_re.search(r'^[+\-]{3} ', raw_code, _re.MULTILINE))
            )

            # Syntax highlight the code
            highlighted = MainWindow._syntax_highlight(raw_code, lang_key)

            # Split into lines, apply diff bg if needed
            lines = highlighted.split("\n")
            if raw_code.rstrip().endswith("\n"):
                lines = lines[:-1]   # drop trailing empty from split

            if is_diff:
                lines = MainWindow._highlight_diff_lines(lines)
                line_html = "".join(lines)
            else:
                line_html = "\n".join(lines)

            parts.append(
                # Outer frame — left accent border + rounded box
                f'<div style="margin:8px 0 8px 0;'
                f'border:1px solid #30363d;border-left:3px solid {badge_color};'
                f'border-radius:6px;overflow:hidden;'
                f'background:#0d1117;">'
                # Language badge bar
                f'<div style="background:#161b22;padding:4px 10px 4px 10px;'
                f'display:flex;align-items:center;gap:8px;">'
                f'<span style="display:inline-block;width:8px;height:8px;border-radius:50%;'
                f'background:{badge_color};"></span>'
                f'<span style="font-family:Consolas,monospace;font-size:10px;'
                f'font-weight:700;color:{badge_color};">{html.escape(badge_label)}</span>'
                f'</div>'
                # Code body
                f'<div style="padding:10px 12px;font-family:Consolas,monospace;'
                f'font-size:11px;line-height:1.6;white-space:pre;'
                f'color:#e6edf3;overflow-x:auto;">'
                f'{line_html}'
                f'</div>'
                f'</div>'
            )
            last_end = m.end()

        tail = text[last_end:]
        if tail:
            parts.append(html.escape(tail).replace("\n", "<br>"))

        return "".join(parts)

    def _render_ai_final_response(self, answer: str, title: str = "AI Response"):
        """Render the cleaned final response in a compact GUI card, with code blocks framed."""
        body_html = self._md_code_to_html(answer or "")
        self.ai_log.append(
            f'<div style="margin:8px 0;border:1px solid #30363d;border-radius:8px;'
            f'background:#0d1117;padding:10px;">'
            f'<div style="color:#58a6ff;font-weight:700;margin-bottom:6px;">⬡ {html.escape(title)}</div>'
            f'<div style="color:#e6edf3;line-height:1.45;">{body_html}</div>'
            f'</div>'
        )
        self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())

    # ── streaming AI helpers ──────────────────────────────

    def _ai_stream_start(self, prompt: str, edit_mode: bool = False):
        """Open a live-updating block for the current AI run."""
        self._ai_stream_prompt = prompt
        self._ai_stream_accum  = ""
        self._ai_edit_mode = bool(edit_mode)
        self._ai_current_mid = f"ai-live-{time.time()}"
        if self.mesh:
            self.mesh.broadcast_ai_stream_start(self._ai_current_mid, self.name, prompt)
        status = ""   # edit card below gives all the info; no inline status needed
        header = (
            f'<div id="ai_live" style="margin:6px 0;border-left:2px solid #e3b341;padding-left:8px;">'
            f'<b style="color:#e3b341;">⬡ AI (streaming):</b> '
            f'<span style="color:#8b949e;">{html.escape(prompt[:120])}{"…" if len(prompt)>120 else ""}</span><br>'
            f'<span id="ai_live_text" style="color:#e6edf3;white-space:pre-wrap;">{html.escape(status)}</span>'
            f'</div>'
        )
        self.ai_log.append(header)
        # Remember the block position so we can replace it efficiently
        cur = self.ai_log.textCursor()
        cur.movePosition(QTextCursor.End)
        self._ai_stream_block_pos = cur.position()
        self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())

    def _on_ai_stream_token(self, chunk: str):
        """Append a streamed token chunk to the live block — called on the Qt thread."""
        if getattr(self, "_ai_cancel_requested", False):
            return
        self._ai_stream_accum += chunk
        if self.mesh and self._ai_current_mid:
            self.mesh.broadcast_ai_stream_token(self._ai_current_mid, chunk)
        if getattr(self, "_ai_edit_mode", False):
            return
        # insertHtml collapses whitespace and creates a new paragraph on every call,
        # causing words to run together.  insertPlainText appends raw characters at
        # the cursor position and preserves every space and newline exactly.
        cursor = self.ai_log.textCursor()
        cursor.movePosition(QTextCursor.End)
        self.ai_log.setTextCursor(cursor)
        # Apply the response colour via the char format, then write raw text
        fmt = cursor.charFormat()
        fmt.setForeground(QColor("#e6edf3"))
        cursor.setCharFormat(fmt)
        cursor.insertText(chunk)          # preserves spaces, tabs, newlines
        self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())

    def _ai_stream_end(self):
        """Finalise the streaming block — add a separator line.
        NOTE: intentionally does NOT clear _ai_current_mid here.
        _ask_ai clears it after broadcast_ai() has fired so that any
        token callbacks still in the Qt event queue can still broadcast.
        If the accumulated streamed text contains code fences, append a
        formatted card below the raw stream so code blocks get styled frames.
        """
        if self.mesh and self._ai_current_mid:
            self.mesh.broadcast_ai_stream_end(self._ai_current_mid)
        cursor = self.ai_log.textCursor()
        cursor.movePosition(QTextCursor.End)
        self.ai_log.insertHtml('<span style="color:#30363d;"> ◼</span><br>')

        # If the streamed text had code fences, append a nicely framed HTML version.
        accum = getattr(self, "_ai_stream_accum", "")
        if "```" in accum and not getattr(self, "_ai_edit_mode", False):
            body_html = self._md_code_to_html(accum)
            self.ai_log.append(
                f'<div style="margin:4px 0 8px 0;border:1px solid #21262d;border-radius:8px;'
                f'background:#090d14;padding:8px;">'
                f'<div style="color:#484f58;font-size:10px;margin-bottom:4px;">⬡ AI Response</div>'
                f'<div style="color:#e6edf3;line-height:1.5;">{body_html}</div>'
                f'</div>'
            )

        self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
        self._ai_edit_mode = False

    def _clear_ai_history(self):
        """Wipe the in-memory conversation history so the next AI call starts fresh."""
        self._ai_history.clear()
        self.ai_log.append('<span style="color:#484f58;font-size:10px;">— conversation history cleared —</span><br>')
        self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())

    def _prompt_looks_like_edit(self, prompt: str) -> bool:
        q = self._normalize_workspace_prompt(prompt)
        ql = q.lower()

        # Strong read-only detection.
        read_only = bool(re.search(
            r"\b(explain|describe|summari[sz]e|what\s+is|what\s+are|why|how|list|show|purpose|contents?|review|analy[sz]e|find\s+the\s+bugs|find\s+bugs|what\s+bugs)\b",
            ql,
        ))

        explicit_no_change = (
            "do not change" in ql
            or "dont change" in ql
            or "don't change" in ql
            or "without changing" in ql
            or "without modifying" in ql
        )
        if explicit_no_change:
            return False

        explicit_write = bool(re.search(
            r"\b(fix|change|modify|update|edit|rewrite|refactor|implement|add|remove|rename|patch|replace|create|make|mkdir|write|put|save|generate)\b",
            ql,
        )) or bool(re.search(
            r"(תשנה|שנה|לשנות|תחליף|החלף|להחליף|עדכן|תעדכן|ערוך|תערוך|כתוב|תכתוב|שים|תשים|צור|תיצור|מחק|תמחק)",
            q,
        ))

        # If the user is clearly asking for explanation/summary/review, keep it read-only
        # unless they also explicitly asked to change content.
        if read_only and not explicit_write:
            return False

        return explicit_write or bool(re.search(r"\b(new\s+file|folder|directory)\b", ql))

    def _existing_workspace_files(self, force: bool = False) -> Set[str]:
        """Return known workspace files with a small in-memory cache.

        Fast path:
        - reuse the last disk scan for a short interval
        - merge in-memory store keys immediately so recently shared/opened files
          appear without waiting for another recursive scan
        """
        now = time.time()
        cached_ts = float(getattr(self, "_workspace_files_cache_ts", 0.0) or 0.0)
        cached: Set[str] = set(getattr(self, "_workspace_files_cache", set()) or set())

        if force or not cached or (now - cached_ts) > 1.25:
            files: Set[str] = set()
            if self.shared_root and self.shared_root.exists():
                try:
                    root = self.shared_root.resolve()
                    for fp in root.rglob("*"):
                        if fp.is_file():
                            files.add(fp.relative_to(root).as_posix())
                except Exception:
                    pass
            self._workspace_files_cache = set(files)
            self._workspace_files_cache_ts = now
            cached = files

        if self.store and getattr(self.store, "_texts", None):
            cached.update(k.replace("\\", "/").lstrip("/") for k in self.store._texts.keys())

        return set(cached)

    def _normalize_ai_rel_path(self, rel: str) -> str:
        rel = (rel or "").strip().replace("\\", "/").lstrip("/")
        if not rel:
            raise ValueError("empty path")
        parts = [part for part in pathlib.PurePosixPath(rel).parts if part not in ("", ".")]
        if ".." in parts:
            raise ValueError(f"unsafe path: {rel}")

        rel_norm = pathlib.PurePosixPath(*parts).as_posix()
        existing = self._existing_workspace_files()
        if rel_norm in existing:
            return rel_norm

        cparts = list(pathlib.PurePosixPath(rel_norm).parts)
        for window in range(1, max(1, len(cparts) // 2) + 1):
            if len(cparts) >= window * 2 and cparts[:window] == cparts[window:window * 2]:
                candidate = pathlib.PurePosixPath(*cparts[window:]).as_posix()
                if candidate in existing:
                    return candidate

        # IMPORTANT:
        # Only collapse by basename when the AI did NOT specify any folder.
        # If it said mainui/newfile.txt, keep mainui/newfile.txt even if test/newfile.txt exists.
        if "/" not in rel_norm:
            basename = pathlib.PurePosixPath(rel_norm).name.lower()
            same_name = sorted(path for path in existing if pathlib.PurePosixPath(path).name.lower() == basename)
            if len(same_name) == 1:
                return same_name[0]

            if self.current_rel:
                parent = pathlib.PurePosixPath(self.current_rel).parent
                if str(parent) not in ("", "."):
                    return pathlib.PurePosixPath(parent, rel_norm).as_posix()

        return rel_norm

    def _extract_ai_actions(self, answer: str) -> Tuple[List[str], List[Tuple[str, str]]]:
        # Normalize common malformed/HTML-escaped model output before parsing.
        # Some models return &viewshare-edit or &lt;viewshare-edit instead of a real tag.
        answer = (answer or "")
        answer = html.unescape(answer)
        answer = re.sub(r'(?m)^\s*&(?=/?viewshare-(?:edit|mkdir)\b)', '<', answer)
        answer = re.sub(r'(?m)^\s*<\s+', '<', answer)
        mkdirs: List[str] = []
        edits: List[Tuple[str, str]] = []

        # Preferred explicit folder tag.
        for m in re.finditer(
            r'<viewshare-mkdir\s+path="([^"]+)"\s*/?>',
            answer,
            re.DOTALL | re.IGNORECASE,
        ):
            rel = m.group(1).strip().replace("\\", "/")
            if rel:
                mkdirs.append(rel)

        # File edits. Also detect shell-like mkdir fallbacks and reinterpret them as folder creates.
        for m in re.finditer(
            r'<viewshare-edit\s+file="([^"]+)"\s*>(.*?)</viewshare-edit>',
            answer,
            re.DOTALL | re.IGNORECASE,
        ):
            rel = m.group(1).strip().replace("\\", "/")
            body = m.group(2).strip("\n")
            if not rel:
                continue

            body_stripped = body.strip()
            mkdir_match = re.fullmatch(r'(?:mkdir|create\s+folder|make\s+folder)\s+(.+)', body_stripped, re.IGNORECASE)
            if mkdir_match:
                wanted = mkdir_match.group(1).strip().strip('"\'').replace("\\", "/").strip("/")
                rel_name = pathlib.PurePosixPath(rel).name
                if wanted and pathlib.PurePosixPath(wanted).name.lower() == rel_name.lower():
                    mkdirs.append(rel)
                    continue
                parent = pathlib.PurePosixPath(rel).parent
                mkdirs.append(pathlib.PurePosixPath(parent, wanted).as_posix() if str(parent) not in ("", ".") else wanted)
                continue

            if body:
                edits.append((rel, body))

        # Fallback: tolerate an unclosed edit tag. This fixes cases where a model returns
        # <viewshare-edit file="x.py">```python ... ``` but forgets </viewshare-edit>.
        if not edits:
            m = re.search(r'<viewshare-edit\s+file="([^"]+)"\s*>([\s\S]+)$', answer, re.IGNORECASE)
            if m:
                rel = m.group(1).strip().replace("\\", "/")
                body = m.group(2).strip()
                fence = re.search(r"```(?:[A-Za-z0-9_+-]+)?\s*\n([\s\S]*?)```", body)
                if fence:
                    body = fence.group(1).strip("\n")
                else:
                    body = body.strip("\n")
                if rel and body:
                    edits.append((rel, body))

        # Fallback: a bare "mkdir x" answer becomes a folder create.
        if not mkdirs and not edits:
            bare = re.fullmatch(r'\s*(?:mkdir|create\s+folder|make\s+folder)\s+(.+?)\s*', answer, re.IGNORECASE | re.DOTALL)
            if bare:
                wanted = bare.group(1).strip().strip('"\'').replace("\\", "/").strip("/")
                if wanted:
                    mkdirs.append(wanted)

        if not mkdirs and not edits and self.current_rel and self.store:
            m = re.search(r"```(?:\w+)?\n(.*?)```", answer, re.DOTALL)
            if m:
                edits.append((self.current_rel, m.group(1).strip("\n")))

        # Deduplicate mkdirs while preserving order.
        seen = set()
        uniq_mkdirs = []
        for rel in mkdirs:
            if rel not in seen:
                seen.add(rel)
                uniq_mkdirs.append(rel)

        return uniq_mkdirs, edits


    def _render_ai_mkdir_preview(self, rel: str):
        self.ai_log.append(
            f'<div style="margin:6px 0;border-left:2px solid #58a6ff;padding-left:8px;">'
            f'<b style="color:#58a6ff;">AI created folder:</b> '
            f'<span style="color:#79c0ff;">{html.escape(rel)}/</span>'
            f'</div>'
        )
        self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())


    def _rel_exists_on_disk(self, rel: str) -> bool:
        try:
            rel = (rel or "").strip().replace("\\", "/").lstrip("/")
            return bool(rel) and bool(self.shared_root) and (self.shared_root / rel).exists()
        except Exception:
            return False

    def _ai_creation_requires_approval(self) -> bool:
        try:
            return bool(self._agent_requires_commit())
        except Exception:
            return False

    def _ai_can_create_folder_now(self, rel: str) -> bool:
        if self._ai_workspace_change_blocked():
            self._notify_ai_workspace_change_blocked()
            return False
        if self._rel_exists_on_disk(rel):
            return True
        if not self._ai_creation_requires_approval():
            return True
        self._chat("System", f"AI folder create blocked for {rel} — this participant requires approval for new creations.", system=True)
        self.ai_log.append(
            f'<div style="margin:6px 0;color:#f85149;">AI blocked: creating new folder <b>{html.escape(rel)}</b> requires approval.</div>'
        )
        self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
        return False

    def _apply_ai_mkdir(self, rel: str):
        rel = (rel or "").strip().replace("\\", "/").lstrip("/")
        if not rel:
            return False
        parts = [part for part in pathlib.PurePosixPath(rel).parts if part not in ("", ".")]
        if ".." in parts:
            self._chat("System", f"AI folder create blocked (unsafe path): {rel}", system=True)
            return False
        rel_norm = pathlib.PurePosixPath(*parts).as_posix()

        if self._rel_exists_on_disk(rel_norm):
            # Already exists; treat as a handled no-op so the AI action does not look broken.
            return True

        if self._agent_requires_commit():
            msg = self._queue_agent_mkdir_commit_request(rel_norm)
            self.ai_log.append(
                f'<div style="margin:6px 0;color:#e3b341;">AI requested approval to create folder <b>{html.escape(rel_norm)}</b>.</div>'
            )
            self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
            self._chat("System", msg, system=True)
            return True

        if self.shared_root:
            out = self.shared_root / rel_norm
            try:
                if out.exists() and out.is_file():
                    self._chat("System", f"AI folder create blocked because a file already exists at {rel_norm}", system=True)
                    self.ai_log.append(
                        f'<div style="margin:6px 0;color:#f85149;">'
                        f'Folder create failed: a file already exists at <b>{html.escape(rel_norm)}</b>'
                        f'</div>'
                    )
                    self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
                    return False
                ensure_dir(out)
                self._refresh_tree_for_path(out)
            except FileExistsError:
                self._chat("System", f"AI folder create blocked because a file already exists at {rel_norm}", system=True)
                self.ai_log.append(
                    f'<div style="margin:6px 0;color:#f85149;">'
                    f'Folder create failed: a file already exists at <b>{html.escape(rel_norm)}</b>'
                    f'</div>'
                )
                self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
                return False
            except Exception as e:
                self._chat("System", f"AI folder create error for {rel_norm}: {e}", system=True)
                return False

        self._mkdir_in_real_path(rel_norm)

        if self.mesh:
            try:
                self.mesh.broadcast({"type": "fs_mkdir", "path": rel_norm})
            except Exception:
                pass

        self._last_created_folder_rel = rel_norm
        self._refresh_ai_workspace_snapshot(force=True)
        self._render_ai_mkdir_preview(rel_norm)
        self._chat("System", f"⬡ AI created folder {rel_norm}", system=True)
        return True

    def _can_revert_ai_changes(self) -> bool:
        if self.is_host:
            return True
        if not self.mesh:
            return True
        return bool((not self._commit_mode) and (self.mesh.peer_id not in self._restricted_peers))

    def _update_ai_revert_buttons(self):
        has_revert = bool(self._ai_revert_stack)
        can_revert = self._can_revert_ai_changes()
        btn = getattr(self, "ai_revert_btn", None)
        if btn is not None:
            btn.setEnabled(has_revert and can_revert)
            btn.setToolTip("Restore the most recent applied AI file change" if can_revert else "Restricted participants cannot revert AI changes.")
        log_btn = getattr(self, "ai_log_revert_btn", None)
        if log_btn is not None:
            log_btn.setEnabled(has_revert and can_revert)
            log_btn.setToolTip("Restore the most recent applied AI file change" if can_revert else "Restricted participants cannot revert AI changes.")

    def _push_ai_revert_state(self, rel: str, old_text: str, new_text: str, existed_before: bool):
        self._ai_revert_stack.append({
            "rel": rel,
            "old_text": old_text or "",
            "new_text": new_text or "",
            "existed_before": bool(existed_before),
        })
        if len(self._ai_revert_stack) > 30:
            self._ai_revert_stack = self._ai_revert_stack[-30:]
        self._update_ai_revert_buttons()

    def _delete_ai_target_file(self, rel: str):
        if self.shared_root:
            try:
                out = self.shared_root / rel
                if out.exists():
                    out.unlink()
                    self._refresh_tree_for_path(out.parent if out.parent.exists() else out)
            except Exception as e:
                print(f"ai revert delete error {rel}: {e}")

        for mount_name, meta in getattr(self, "_shared_mounts", {}).items():
            try:
                real_root = meta.get("path")
                prefix = pathlib.PurePosixPath((meta.get("workspace_prefix") or mount_name or "").strip("/"))
                rel_path = pathlib.PurePosixPath(rel)
                parts = rel_path.parts
                prefix_parts = prefix.parts
                if prefix_parts:
                    if tuple(parts[:len(prefix_parts)]) != prefix_parts:
                        continue
                    inner_parts = parts[len(prefix_parts):]
                else:
                    inner_parts = parts
                inner = pathlib.PurePosixPath(*inner_parts) if inner_parts else pathlib.PurePosixPath()
                target = pathlib.Path(real_root) / inner
                root_resolved = pathlib.Path(real_root).resolve()
                target_resolved = target.resolve(strict=False)
                if not str(target_resolved).startswith(str(root_resolved)):
                    print(f"ai revert delete blocked (traversal): {rel}")
                    return
                if target.exists():
                    target.unlink()
                return
            except Exception as e:
                print(f"ai revert real delete error {rel}: {e}")
                return

    def _apply_ai_revert_state(self, rel: str, text: str, existed_before: bool):
        if existed_before:
            if self.shared_root:
                out = self.shared_root / rel
                ensure_dir(out.parent)
                out.write_text(text, encoding="utf-8")
                self._net_write[rel] = time.time() + 5
                self._write_to_real_path(rel, text)
                self._refresh_tree_for_path(out)
            if self.store:
                self.store.set(rel, text)
            if rel == self.current_rel:
                self._apply_remote_text(text, "AI Revert", "#f0883e")
            if self.mesh:
                self.mesh.send_edit(rel, text)
        else:
            self._delete_ai_target_file(rel)
            if self.store:
                try:
                    self.store._texts.pop(rel, None)
                    if self.store._on_change:
                        self.store._on_change(rel, "")
                except Exception:
                    pass
            if rel == self.current_rel:
                self._edit_guard = True
                try:
                    self.editor.setPlainText("")
                    self._update_lines()
                finally:
                    self._edit_guard = False
            if self.mesh:
                self.mesh.send_edit(rel, "")
        self._refresh_ai_workspace_snapshot(force=True)

    def _revert_last_ai_change(self):
        if not self._can_revert_ai_changes():
            self._chat("System", "Restricted participants cannot revert AI changes.", system=True)
            self._update_ai_revert_buttons()
            return
        if not self._ai_revert_stack:
            self._chat("System", "No applied AI change is available to revert.", system=True)
            self._update_ai_revert_buttons()
            return
        entry = self._ai_revert_stack.pop()
        rel = entry.get("rel", "")
        old_text = entry.get("old_text", "")
        existed_before = bool(entry.get("existed_before", False))
        try:
            self._apply_ai_revert_state(rel, old_text, existed_before)
            safe_rel = html.escape(rel)
            if existed_before:
                msg = f"⬡ Reverted AI change in {rel}"
                detail = f"restored previous contents of <b>{safe_rel}</b>."
            else:
                msg = f"⬡ Reverted AI-created file {rel}"
                detail = f"removed AI-created file <b>{safe_rel}</b>."
            self.ai_log.append(
                f'<div style="margin:6px 0;border-left:2px solid #f0883e;padding-left:8px;">'
                f'<b style="color:#f0883e;">AI revert:</b> {detail}'
                f'</div>'
            )
            self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
            self._chat("System", msg, system=True)
        except Exception as e:
            self._chat("System", f"AI revert failed for {rel}: {e}", system=True)
        finally:
            self._update_ai_revert_buttons()

    def _render_ai_edit_preview(self, rel: str, old_text: str, new_text: str):
        """
        Render a side-by-side BEFORE / AFTER diff card in the AI log.

        Uses a row-per-line <table> so Qt's limited HTML renderer keeps the two
        columns truly side by side.  Each diff chunk produces one <tr> per line
        pair, with background colours indicating the change type:

            unchanged  →  muted grey text, no highlight
            removed    →  dark red bg  (#3a1a1a) with red   − glyph
            added      →  dark green bg (#1a3a2a) with green + glyph
            blank fill →  dark panel bg, no text (alignment padding)

        Qt QTextEdit understands <table>, <tr>, <td> with HTML *attributes*
        (width, bgcolor, valign) better than CSS properties, so we use both.
        """
        import difflib

        old_lines = (old_text or "").splitlines()
        new_lines = (new_text or "").splitlines()

        matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        opcodes = matcher.get_opcodes()

        def esc(s: str) -> str:
            return html.escape(s) if s else "&nbsp;"

        # Each entry: (left_cell_html, right_cell_html)
        rows: list = []
        MAX_ROWS = 150

        for tag, i1, i2, j1, j2 in opcodes:
            if len(rows) >= MAX_ROWS:
                rows.append((
                    '<td><span style="color:#484f58;font-size:10px;">… truncated …</span></td>',
                    '<td><span style="color:#484f58;font-size:10px;">… truncated …</span></td>',
                ))
                break

            if tag == "equal":
                for line in old_lines[i1:i2]:
                    cell = (f'<td width="50%" valign="top" style="'
                            f'font-family:Consolas,monospace;font-size:11px;'
                            f'color:#484f58;white-space:pre;padding:1px 8px;">'
                            f'{esc(line)}</td>')
                    rows.append((cell, cell))

            elif tag in ("replace", "delete"):
                left_lines  = old_lines[i1:i2]
                right_lines = new_lines[j1:j2] if tag == "replace" else []

                # Pad the shorter side with blank cells
                maxlen = max(len(left_lines), len(right_lines))
                left_lines  += [""] * (maxlen - len(left_lines))
                right_lines += [""] * (maxlen - len(right_lines))

                for ll, rl in zip(left_lines, right_lines):
                    # LEFT cell — removed line (or blank padding)
                    if ll:
                        lc = (f'<td width="50%" valign="top" bgcolor="#3a1a1a" style="'
                              f'background:#3a1a1a;font-family:Consolas,monospace;font-size:11px;'
                              f'color:#ffa8a8;white-space:pre;padding:1px 8px;">'
                              f'<span style="color:#f85149;">− </span>{esc(ll)}</td>')
                    else:
                        lc = (f'<td width="50%" valign="top" bgcolor="#161b22" style="'
                              f'background:#161b22;padding:1px 8px;">&nbsp;</td>')

                    # RIGHT cell — added line (or blank padding)
                    if rl:
                        rc = (f'<td width="50%" valign="top" bgcolor="#1a3a2a" style="'
                              f'background:#1a3a2a;font-family:Consolas,monospace;font-size:11px;'
                              f'color:#aaffaa;white-space:pre;padding:1px 8px;">'
                              f'<span style="color:#3fb950;">+ </span>{esc(rl)}</td>')
                    else:
                        rc = (f'<td width="50%" valign="top" bgcolor="#161b22" style="'
                              f'background:#161b22;padding:1px 8px;">&nbsp;</td>')

                    rows.append((lc, rc))

            elif tag == "insert":
                for line in new_lines[j1:j2]:
                    lc = (f'<td width="50%" valign="top" bgcolor="#161b22" style="'
                          f'background:#161b22;padding:1px 8px;">&nbsp;</td>')
                    rc = (f'<td width="50%" valign="top" bgcolor="#1a3a2a" style="'
                          f'background:#1a3a2a;font-family:Consolas,monospace;font-size:11px;'
                          f'color:#aaffaa;white-space:pre;padding:1px 8px;">'
                          f'<span style="color:#3fb950;">+ </span>{esc(line)}</td>')
                    rows.append((lc, rc))

        # --- stats for the header ---
        n_added   = sum(1 for t, *_ in opcodes if t in ("insert",  "replace"))
        n_removed = sum(1 for t, *_ in opcodes if t in ("delete",  "replace"))
        diff_lines_delta = len(new_lines) - len(old_lines)
        delta_str = ""
        if diff_lines_delta > 0:
            delta_str = f'&nbsp;<span style="color:#3fb950;">+{diff_lines_delta}</span>'
        elif diff_lines_delta < 0:
            delta_str = f'&nbsp;<span style="color:#f85149;">{diff_lines_delta}</span>'

        # --- assemble the row HTML ---
        tr_html = "\n".join(f"<tr>{lc}{rc}</tr>" for lc, rc in rows)
        if not rows:
            tr_html = (
                '<tr>'
                '<td width="50%" style="color:#484f58;padding:6px 8px;font-size:11px;">(no change)</td>'
                '<td width="50%" style="color:#484f58;padding:6px 8px;font-size:11px;">(no change)</td>'
                '</tr>'
            )

        self.ai_log.append(
            # ── outer card ───────────────────────────────────────────────
            f'<div style="margin:8px 0;border:1px solid #238636;border-radius:10px;'
            f'background:#0d1117;padding:10px 10px 6px 10px;">'

            # header
            f'<div style="margin-bottom:6px;line-height:1.6;">'
            f'<b style="color:#3fb950;">⬡ AI applied code change</b>'
            f'&nbsp;&nbsp;'
            f'<span style="color:#79c0ff;font-family:Consolas,monospace;font-size:11px;">'
            f'{html.escape(rel)}</span>'
            f'<span style="color:#8b949e;font-size:10px;">'
            f'&nbsp;·&nbsp;{len(old_lines)}&nbsp;→&nbsp;{len(new_lines)}&nbsp;lines'
            f'{delta_str}'
            f'&nbsp;·&nbsp;use <b>Revert AI</b> to undo'
            f'</span>'
            f'</div>'

            # ── side-by-side table ────────────────────────────────────────
            # Column header row
            f'<table width="100%" cellspacing="0" cellpadding="0" '
            f'style="border-collapse:collapse;font-family:Consolas,monospace;">'
            f'<tr>'
            f'<td width="50%" bgcolor="#21262d" style="background:#21262d;'
            f'padding:3px 8px;border:1px solid #3a1a1a;border-bottom:none;border-radius:6px 0 0 0;">'
            f'<span style="color:#f85149;font-size:10px;font-weight:700;">▶ BEFORE</span></td>'
            f'<td width="50%" bgcolor="#21262d" style="background:#21262d;'
            f'padding:3px 8px;border:1px solid #1a3a2a;border-left:none;border-bottom:none;'
            f'border-radius:0 6px 0 0;">'
            f'<span style="color:#3fb950;font-size:10px;font-weight:700;">▶ AFTER</span></td>'
            f'</tr>'

            # diff rows
            f'{tr_html}'

            f'</table>'
            f'</div>'
        )
        self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())

    async def _ask_yes_no_async(self, title: str, body: str, default_yes: bool = True) -> bool:
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(title)
        box.setText(body)
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.Yes if default_yes else QMessageBox.No)
        box.setModal(True)
        self._ai_dialog = box

        def _done(result):
            if not fut.done():
                fut.set_result(result == QMessageBox.Yes)
            self._ai_dialog = None
            box.deleteLater()

        box.finished.connect(_done)
        box.open()
        return await fut

    def _apply_ai_file_change_now(self, rel: str, file_content: str):
        try:
            rel = self._normalize_ai_rel_path(rel)
        except ValueError:
            self._chat("System", f"AI edit blocked (unsafe path): {rel}", system=True)
            return False

        old_text = self.store.get(rel) if self.store else ""
        existed_before = bool(old_text)
        if not existed_before and self.shared_root:
            try:
                p = self.shared_root / rel
                if p.exists() and p.is_file():
                    old_text = p.read_text(encoding="utf-8", errors="replace")
                    existed_before = True
            except Exception:
                pass

        if self.store:
            self.store.set(rel, file_content)

        if self.shared_root:
            try:
                out = self.shared_root / rel
                ensure_dir(out.parent)
                self._net_write[rel] = time.time() + 5
                out.write_text(file_content, encoding="utf-8")
                self._write_to_real_path(rel, file_content)
                self._refresh_tree_for_path(out)
            except Exception as e:
                print(f"AI file write error {rel}: {e}")

        if rel == self.current_rel:
            self._edit_guard = True
            blocker = QSignalBlocker(self.editor)
            try:
                self.editor.setUpdatesEnabled(False)
                self.editor.setPlainText(file_content)
                self._update_lines()
            finally:
                self.editor.setUpdatesEnabled(True)
                self._edit_guard = False
                del blocker

        if self.mesh:
            self.mesh.send_edit(rel, file_content)
        self._last_broadcast_text[rel] = file_content
        self._push_ai_revert_state(rel, old_text, file_content, existed_before)
        self._render_ai_edit_preview(rel, old_text, file_content)
        self._chat("System", f"⬡ AI wrote {rel}", system=True)
        return True

    async def _apply_ai_file_change_async(self, rel: str, file_content: str, require_accept: bool = True):
        try:
            rel = self._normalize_ai_rel_path(rel)
        except ValueError:
            self._chat("System", f"AI edit blocked (unsafe path): {rel}", system=True)
            return False

        old_text = self.store.get(rel) if self.store else ""
        if not old_text and self.shared_root:
            try:
                p = self.shared_root / rel
                if p.exists() and p.is_file():
                    old_text = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                pass

        if require_accept:
            diff_lines = list(difflib.unified_diff(
                (old_text or "").splitlines(),
                (file_content or "").splitlines(),
                fromfile=f"current/{rel}",
                tofile=f"ai/{rel}",
                lineterm="",
                n=2,
            ))
            preview = "\n".join(diff_lines[:80]) if diff_lines else "(no visible diff)"
            if len(preview) > 4000:
                preview = preview[:4000] + "\n… diff truncated …"
            accepted = await self._ask_yes_no_async(
                "Accept AI changes?",
                f"AI wants to change:\n\n{rel}\n\nAccept these changes?\n\nPreview:\n{preview}",
                default_yes=True,
            )
            if not accepted:
                self.ai_log.append(
                    f'<div style="margin:6px 0;border-left:2px solid #f85149;padding-left:8px;">'
                    f'<b style="color:#f85149;">AI change rejected:</b> '
                    f'<span style="color:#79c0ff;">{html.escape(rel)}</span>'
                    f'</div>'
                )
                self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
                return False

        return self._apply_ai_file_change_now(rel, file_content)

    def _apply_ai_file_change(self, rel: str, file_content: str, require_accept: bool = True):
        if require_accept:
            raise RuntimeError("Use _apply_ai_file_change_async() from async AI flows when acceptance is required.")
        return self._apply_ai_file_change_now(rel, file_content)

    def _update_ai_accept_button(self):
        return

    def _accept_pending_ai_changes(self):
        return

    def _refresh_tree_for_path(self, file_path: "pathlib.Path"):

        """Force the QFileSystemModel to notice a newly written file and expand
        its parent folder in the tree so the file is immediately visible.

        QFileSystemModel is driven by inotify/FSEvents/ReadDirectoryChangesW.
        On some platforms (especially Windows) the watcher fires after a short
        delay, so we also poke the model manually by re-seeding the root path
        and scheduling a one-shot expand of the parent directory.
        """
        def _expand():
            try:
                parent_idx = self.fs_model.index(str(file_path.parent))
                if parent_idx.isValid():
                    self.tree.expand(parent_idx)
                    # Scroll so the parent is visible
                    self.tree.scrollTo(parent_idx)
            except Exception:
                pass

        # Give the OS watcher ~200 ms to pick up the new file, then expand
        QTimer.singleShot(220, _expand)
        # Also invalidate the model directory cache right now
        try:
            parent_idx = self.fs_model.index(str(file_path.parent))
            if parent_idx.isValid():
                # Touching the column count forces a refresh of that directory entry
                self.fs_model.fetchMore(parent_idx)
        except Exception:
            pass

    def _apply_ai_answer(self, answer: str) -> bool:
        if getattr(self, "_ai_cancel_requested", False):
            return False
        mkdirs, edits = self._extract_ai_actions(answer)
        if not mkdirs and not edits:
            return False
        changed = 0
        for rel in mkdirs:
            if self._apply_ai_mkdir(rel):
                changed += 1
        for rel, body in edits:
            before = len(getattr(self, '_pending_my_commits', {}))
            self._apply_ai_file_change(rel, body)
            after = len(getattr(self, '_pending_my_commits', {}))
            # Count both applied edits and queued approval requests as handled AI actions.
            if after > before or self._rel_exists_on_disk(rel):
                changed += 1
        if changed:
            summary = "Applied" if not self._agent_requires_commit() else "Queued"
            self.ai_log.append(f'<div style="margin:6px 0;color:#6e7681;">{summary} {changed} AI workspace change(s).</div>')
            self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
        return changed > 0

    def _refresh_ai_workspace_snapshot(self, force: bool = False):
        """Refresh the AI workspace snapshot from disk.

        We prefer correctness over stale context here, especially right after
        the AI creates folders/files and the next prompt refers to "there".
        """
        if not self.shared_root or not self.store:
            return
        now = time.time()
        try:
            self._seed_store_from_disk()
            self._workspace_files_cache_ts = 0.0
            self._workspace_files_cache = set()
            self._last_ai_workspace_refresh = now
        except Exception as e:
            print(f"ai workspace refresh failed: {e}")

    def _workspace_file_list(self) -> List[str]:
        """Return every shared file, recursively, as normalized relative POSIX paths."""
        return sorted(self._existing_workspace_files())

    def _workspace_read_text(self, rel: str) -> str:
        rel = self._normalize_ai_rel_path(rel)
        if self.store:
            cached = self.store.get(rel)
            if cached:
                return cached
        if not self.shared_root:
            raise FileNotFoundError("No shared workspace is open.")
        path = (self.shared_root / rel).resolve()
        root = self.shared_root.resolve()
        if path != root and root not in path.parents:
            raise ValueError(f"Path escapes workspace: {rel}")
        return path.read_text(encoding="utf-8", errors="replace")

    def _workspace_search_text(self, needle: str, limit: int = 200) -> List[Tuple[str, int, str]]:
        hits: List[Tuple[str, int, str]] = []
        if not needle:
            return hits
        low = needle.lower()
        for rel in self._workspace_file_list():
            try:
                content = self._workspace_read_text(rel)
            except Exception:
                continue
            for lineno, line in enumerate(content.splitlines(), 1):
                if low in line.lower():
                    hits.append((rel, lineno, line))
                    if len(hits) >= limit:
                        return hits
        return hits

    def _workspace_find_named_files(self, name: str, limit: int = 50) -> List[str]:
        if not name:
            return []
        target = name.replace("\\", "/").strip().strip("\"'")
        target_low = target.lower()
        out: List[str] = []
        for rel in self._workspace_file_list():
            rel_low = rel.lower()
            base_low = pathlib.PurePosixPath(rel).name.lower()
            if target_low == rel_low or target_low == base_low or target_low in rel_low:
                out.append(rel)
                if len(out) >= limit:
                    break
        return out

    def _try_answer_with_workspace_tools(self, prompt: str) -> Optional[str]:
        """Answer workspace/file questions deterministically before calling the model."""
        q = (prompt or "").strip()
        if not q:
            return None
        ql = q.lower()
        files = self._workspace_file_list()

        if re.search(r"\b(explain|describe|summari[sz]e|what do)\b", ql) and re.search(r"\bfiles?\b", ql):
            return None

        file_list_patterns = [
            r"\blist\s+(?:all\s+)?(?:the\s+)?files\b",
            r"\bshow\s+(?:all\s+)?(?:the\s+)?files\b",
            r"\bwhat files\b",
            r"\bwhich files\b",
            r"\bfiles in this folder\b",
            r"\bfiles in the shared folder\b",
            r"\bfiles in the workspace\b",
            r"\blist .*shared with you\b",
        ]
        if any(re.search(pat, ql) for pat in file_list_patterns):
            if not files:
                return "No shared workspace files were found. Open or share a folder first."
            return "Files in shared workspace:\n" + "\n".join(files)

        m = re.search(r"\b(?:read|open|show|print|display|cat)\s+(?:the\s+)?file\s+([^\n]+)", q, re.IGNORECASE)
        if m:
            target = m.group(1).strip().strip("\"'")
            matches = self._workspace_find_named_files(target)
            if not matches:
                return f"File not found in shared workspace: {target}"
            if len(matches) > 1:
                return "Multiple matching files found:\n" + "\n".join(matches)
            rel = matches[0]
            try:
                content = self._workspace_read_text(rel)
            except Exception as ex:
                return f"Could not read {rel}: {ex}"
            if len(content) > 20000:
                content = content[:20000] + "\n... [truncated]"
            return f"File: {rel}\n\n{content}"

        m = re.search(r"\b(?:find|search|grep|look for)\s+[\"']?([^\"'\n]+)[\"']?\s+(?:in|inside|across)\s+(?:the\s+)?(?:files|workspace|project)", q, re.IGNORECASE)
        if not m:
            m = re.search(r"\b(?:find|search|grep|look for)\s+[\"']?([^\"'\n]+)[\"']?\b", q, re.IGNORECASE)
        if m and not self._prompt_looks_like_edit(q):
            needle = m.group(1).strip()
            if needle and len(needle) >= 2:
                hits = self._workspace_search_text(needle)
                if not hits:
                    return f"No matches found for '{needle}' in the shared workspace."
                rows = [f"{rel}:{lineno}: {line}" for rel, lineno, line in hits[:100]]
                extra = ""
                if len(hits) > 100:
                    extra = f"\n... and {len(hits) - 100} more matches"
                return "Matches in shared workspace:\n" + "\n".join(rows) + extra

        m = re.search(r"\bwhat does\s+([A-Za-z_][A-Za-z0-9_./-]*)\s+do\b", q, re.IGNORECASE)
        if m:
            symbol = m.group(1).strip()
            hits = self._workspace_search_text(symbol)
            if not hits:
                return f"'{symbol}' was not found in the shared workspace."
            rows = [f"{rel}:{lineno}: {line}" for rel, lineno, line in hits[:80]]
            return "I found these references in the shared workspace:\n" + "\n".join(rows)

        return None

    def _on_agent_file_write(self, rel: str, file_content: str):
        """Called (from the AI executor thread) when the agent writes a file.
        Schedules all UI + mesh updates safely on the Qt thread.

        SECURITY: re-evaluates the commit requirement on the Qt thread before
        broadcasting.  _exec_tool already checked it, but the state may have
        changed in the meantime, so we enforce it a second time here.
        A peer that requires host approval must NEVER reach mesh.send_edit.
        """
        def _apply():
            # Re-check commit requirement on the Qt thread (authoritative check).
            if self._agent_requires_commit():
                # Defensive fallback: exec_tool should have routed to the commit
                # callback already, but if it somehow didn't, route correctly now.
                self._queue_agent_commit_request(rel, file_content)
                return

            # Update store and disk (already done by the tool, but sync the editor)
            if self.store:
                self.store.set(rel, file_content)
            self._last_broadcast_text[rel] = file_content
            # If this file is open in the editor, refresh it
            if rel == self.current_rel:
                self._edit_guard = True
                try:
                    self.editor.setPlainText(file_content)
                    self._update_lines()
                finally:
                    self._edit_guard = False
                for i in range(self.editor.blockCount()):
                    self._author_changes[i] = {"author": "AI Agent", "color": "#e3b341"}
                self._gutter_dirty = True
            # Broadcast to peers only when commit is NOT required
            if self.mesh:
                self.mesh.send_edit(rel, file_content)
            self._chat("System", f"⬡ AI wrote {rel}", system=True)
            # Refresh tree so the new/updated file is visible immediately
            if self.shared_root:
                self._refresh_tree_for_path(self.shared_root / rel)
        QTimer.singleShot(0, _apply)

    def _stop_ai_generation(self):
        self._ai_cancel_requested = True
        try:
            if self._ai_task and not self._ai_task.done():
                self._ai_task.cancel()
        except Exception:
            pass
        self.ai_btn.setEnabled(True)
        self.ai_btn.setText("⬡  Ask AI")
        if hasattr(self, "ai_stop_btn"):
            self.ai_stop_btn.setEnabled(False)
        self.ai_log.append('<div style="margin:6px 0;color:#f85149;">AI generation stopped.</div>')
        self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
        try:
            self._ai_stream_end()
        except Exception:
            pass
        self._ai_current_mid = ""

    async def _ask_ai(self):
        prompt = self.ai_prompt.toPlainText().strip()
        if not prompt:
            return

        if self._ai_task and not self._ai_task.done():
            return

        self._ai_cancel_requested = False
        self._ai_task = asyncio.current_task()
        if hasattr(self, "ai_stop_btn"):
            self.ai_stop_btn.setEnabled(True)

        # Always refresh the workspace view first so "there", new files, and new folders
        # are visible to both deterministic handlers and the model.
        self._refresh_ai_workspace_snapshot(force=True)

        edit_mode = self._prompt_looks_like_edit(prompt)
        answer = ""
        applied = False

        # Fast path: deterministic whole-file content replacement.
        # Example: "change the file content inside run_client to sigma".
        replacement = self._resolve_content_replacement_request(prompt) if edit_mode else None
        if replacement:
            rel, body = replacement
            self._ai_stream_start(prompt, edit_mode=True)
            self.ai_btn.setEnabled(False)
            self.ai_btn.setText("⬡  Thinking…")
            self.tabs.setCurrentIndex(2)
            try:
                applied = await self._apply_ai_file_change_async(rel, body, require_accept=False)
                verified = self._verify_ai_file_content(rel, body) if applied else False
                if applied and verified:
                    self.current_rel = rel
                    self._refresh_ai_workspace_snapshot(force=True)
                    answer = f"AI updated file: {rel}\nVerified: file content now matches the requested content."
                elif applied:
                    answer = f"AI attempted to update file: {rel}, but verification failed."
                else:
                    answer = f"No file was changed. The AI edit was rejected or could not be applied: {rel}"
                answer = self._post_process_answer(answer, prompt, edit_mode=True, applied=bool(applied and verified))
                # The edit card (_render_ai_edit_preview) already shows the change clearly,
                # so skip the redundant plain-text status card here.
                return
            finally:
                self.ai_btn.setEnabled(True)
                self.ai_btn.setText("⬡  Ask AI")
                if hasattr(self, "ai_stop_btn"):
                    self.ai_stop_btn.setEnabled(False)
                self._ai_stream_end()
                self._ai_current_mid = ""
                self._ai_task = None

        # Read-only questions should be answered from the current workspace snapshot before any edit logic.
        if not self._prompt_looks_like_edit(prompt):
            try:
                direct_answer = self._try_answer_with_workspace_tools(prompt)
            except Exception as ex:
                direct_answer = f"Workspace tool error: {ex}"
            if direct_answer is not None:
                self._ai_stream_start(prompt, edit_mode=False)
                self.ai_btn.setEnabled(False)
                self.ai_btn.setText("⬡  Thinking…")
                self.tabs.setCurrentIndex(2)
                answer = self._post_process_answer(direct_answer, prompt, edit_mode=False, applied=False)
                try:
                    self._render_ai_final_response(answer)
                finally:
                    self.ai_btn.setEnabled(True)
                    self.ai_btn.setText("⬡  Ask AI")
                    if hasattr(self, "ai_stop_btn"):
                        self.ai_stop_btn.setEnabled(False)
                    self._ai_stream_end()
                    self._ai_current_mid = ""
                    self._ai_task = None
                if prompt and answer and not answer.startswith("AI error:"):
                    self._ai_history.append({"role": "user", "content": prompt})
                    self._ai_history.append({"role": "assistant", "content": answer})
                    if len(self._ai_history) > 40:
                        self._ai_history = self._ai_history[-40:]
                return

        # Fast path: handle structured create requests deterministically.
        spec = self._structured_creation_spec(prompt)
        if spec:
            spec_dirs, spec_files = spec.get("folders", []), spec.get("files", [])
            self._ai_stream_start(prompt, edit_mode=True)
            self.ai_btn.setEnabled(False)
            self.ai_btn.setText("⬡  Thinking…")
            self.tabs.setCurrentIndex(2)
            try:
                changed = 0
                for rel in spec_dirs:
                    if self._apply_ai_mkdir(rel):
                        changed += 1
                for rel, body in spec_files:
                    await self._apply_ai_file_change_async(rel, body)
                    changed += 1
                if changed:
                    self.current_rel = spec_files[-1][0] if spec_files else pathlib.PurePosixPath(spec_dirs[-1], "__folder_context__.txt").as_posix()
                    self._refresh_ai_workspace_snapshot(force=True)
                    folder_msgs = [f"AI created folder: {rel}/" for rel in spec_dirs]
                    file_msgs = [f"AI updated file: {rel}" for rel, _ in spec_files]
                    answer = "\n".join(folder_msgs + file_msgs) or f"Applied {changed} deterministic workspace change(s)."
                    self.ai_log.append(f'<div style="margin:6px 0;color:#6e7681;">{html.escape(answer)}</div>')
                    self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
                    return
            finally:
                self.ai_btn.setEnabled(True)
                self.ai_btn.setText("⬡  Ask AI")
                if hasattr(self, "ai_stop_btn"):
                    self.ai_stop_btn.setEnabled(False)
                self._ai_stream_end()
                self._ai_current_mid = ""
                self._ai_task = None

        # Fast path: handle combined folder+file one-shot commands deterministically.
        combo = self._resolve_simple_folder_and_file_request(prompt)
        if combo:
            combo_dirs, combo_files = combo
            self._ai_stream_start(prompt, edit_mode=True)
            self.ai_btn.setEnabled(False)
            self.ai_btn.setText("⬡  Thinking…")
            self.tabs.setCurrentIndex(2)
            try:
                changed = 0
                for rel in combo_dirs:
                    if self._apply_ai_mkdir(rel):
                        changed += 1
                for rel, body in combo_files:
                    await self._apply_ai_file_change_async(rel, body)
                    changed += 1
                if changed:
                    self.current_rel = combo_files[-1][0] if combo_files else pathlib.PurePosixPath(combo_dirs[-1], "__folder_context__.txt").as_posix()
                    self._refresh_ai_workspace_snapshot(force=True)
                    folder_msgs = [f"AI created folder: {rel}/" for rel in combo_dirs]
                    file_msgs = [f"AI updated file: {rel}" for rel, _ in combo_files]
                    answer = "\n".join(folder_msgs + file_msgs) or f"Applied {changed} deterministic workspace change(s)."
                    self.ai_log.append(f'<div style="margin:6px 0;color:#6e7681;">{html.escape(answer)}</div>')
                    self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
                    return
            finally:
                self.ai_btn.setEnabled(True)
                self.ai_btn.setText("⬡  Ask AI")
                if hasattr(self, "ai_stop_btn"):
                    self.ai_stop_btn.setEnabled(False)
                self._ai_stream_end()
                self._ai_current_mid = ""
                self._ai_task = None

        # Fast path: deterministically create simple folders without relying on the model.
        simple_dirs = None
        normalized_prompt = self._normalize_workspace_prompt(prompt)
        # If the prompt clearly also asks for a file, let the combo/file handlers handle it.
        if not re.search(r'\bfile\b|\b[A-Za-z0-9_-]+\.[A-Za-z0-9_]+\b', normalized_prompt, re.IGNORECASE):
            simple_dirs = self._resolve_simple_folder_request(prompt)
        if simple_dirs:
            self._ai_stream_start(prompt, edit_mode=True)
            self.ai_btn.setEnabled(False)
            self.ai_btn.setText("⬡  Thinking…")
            self.tabs.setCurrentIndex(2)
            try:
                changed = 0
                for rel in simple_dirs:
                    if self._apply_ai_mkdir(rel):
                        changed += 1
                if changed:
                    # Keep the newly created folder as context for follow-up prompts like "put it there".
                    self.current_rel = pathlib.PurePosixPath(simple_dirs[-1], "__folder_context__.txt").as_posix()
                    self._refresh_ai_workspace_snapshot(force=True)
                    answer = "\n".join(f"AI created folder: {rel}/" for rel in simple_dirs) or f"Applied {changed} deterministic folder change(s)."
                    self.ai_log.append(f'<div style="margin:6px 0;color:#6e7681;">{html.escape(answer).replace(chr(10), "<br>")}</div>')
                    self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
                    return
            finally:
                self.ai_btn.setEnabled(True)
                self.ai_btn.setText("⬡  Ask AI")
                if hasattr(self, "ai_stop_btn"):
                    self.ai_stop_btn.setEnabled(False)
                self._ai_stream_end()
                self._ai_current_mid = ""
                self._ai_task = None

        # Fast path: deterministically create simple files without relying on the model.
        simple_files = self._resolve_simple_file_request(prompt)
        if simple_files:
            self._ai_stream_start(prompt, edit_mode=True)
            self.ai_btn.setEnabled(False)
            self.ai_btn.setText("⬡  Thinking…")
            self.tabs.setCurrentIndex(2)
            try:
                changed = 0
                for rel, body in simple_files:
                    await self._apply_ai_file_change_async(rel, body)
                    changed += 1
                if changed:
                    # Make the newly created file the current context for follow-up "there" prompts.
                    self.current_rel = simple_files[-1][0]
                    self._refresh_ai_workspace_snapshot(force=True)
                    answer = "\n".join(f"AI updated file: {rel}" for rel, _ in simple_files) or f"Applied {changed} deterministic file change(s)."
                    self.ai_log.append(f'<div style="margin:6px 0;color:#6e7681;">{html.escape(answer).replace(chr(10), "<br>")}</div>')
                    self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
                    return
            finally:
                self.ai_btn.setEnabled(True)
                self.ai_btn.setText("⬡  Ask AI")
                if hasattr(self, "ai_stop_btn"):
                    self.ai_stop_btn.setEnabled(False)
                self._ai_stream_end()
                self._ai_current_mid = ""
                self._ai_task = None

        # Read-only questions are handled earlier.

        self._refresh_ai_workspace_snapshot()
        self._ai_stream_start(prompt, edit_mode=edit_mode)
        self.ai_btn.setEnabled(False)
        self.ai_btn.setText("⬡  Thinking…")
        self.tabs.setCurrentIndex(2)

        try:
            answer = await self._run_agent(prompt, edit_mode=edit_mode)
            if answer and not answer.startswith("AI error:"):
                applied = False
                if edit_mode:
                    applied = self._apply_ai_answer(answer)
                    if applied:
                        self._refresh_ai_workspace_snapshot(force=True)
                        answer = self._friendly_ai_summary_from_actions(answer, "Applied AI workspace change(s).")
                answer = self._post_process_answer(answer, prompt, edit_mode=edit_mode, applied=applied)
                self._render_ai_final_response(answer)
        except asyncio.CancelledError:
            answer = "AI generation stopped."
        except Exception as ex:
            answer = f"AI error: {ex}"
            self._on_ai_stream_token(answer)
        finally:
            self.ai_btn.setEnabled(True)
            self.ai_btn.setText("⬡  Ask AI")
            if hasattr(self, "ai_stop_btn"):
                self.ai_stop_btn.setEnabled(False)
            self._ai_stream_end()
            self._ai_current_mid = ""
            self._ai_task = None
            self._ai_task = None

        if prompt and answer and not answer.startswith("AI error:"):
            self._ai_history.append({"role": "user", "content": prompt})
            self._ai_history.append({"role": "assistant", "content": answer})
            if len(self._ai_history) > 40:
                self._ai_history = self._ai_history[-40:]

        if edit_mode and self.current_rel and self.store and not applied:
            m = re.search(r"```(?:\w+)?\n(.*?)```", answer, re.DOTALL)
            if m:
                code = m.group(1).strip()
                QTimer.singleShot(0, lambda c=code: self._offer_apply(c))

    def _offer_apply(self, code: str):
        """Show the apply-code dialog outside any running coroutine."""
        if QMessageBox.question(
            self,
            "Apply AI fix",
            "The AI returned a code block for an edit request. Apply that code block to the current file?",
            QMessageBox.Yes | QMessageBox.No,
        ) == QMessageBox.Yes:
            self._apply_full_text(code)

    def _workspace_directory_list(self) -> List[str]:
        """Return visible workspace directories, including empty folders."""
        out: Set[str] = set()
        if self.shared_root and self.shared_root.exists():
            root = self.shared_root.resolve()
            for p in root.rglob("*"):
                try:
                    if p.is_dir():
                        rel = p.relative_to(root).as_posix()
                        if rel and rel not in (".",):
                            out.add(rel)
                except Exception:
                    pass
        # Also derive parent directories from known files.
        for rel in self._workspace_file_list():
            pp = pathlib.PurePosixPath(rel)
            for parent in pp.parents:
                ps = parent.as_posix()
                if ps not in ("", "."):
                    out.add(ps)
        return sorted(out)



    def _visible_top_level_dirs(self) -> List[str]:
        dirs = sorted({pathlib.PurePosixPath(d).parts[0] for d in self._workspace_directory_list() if pathlib.PurePosixPath(d).parts})
        return dirs


    def _structured_creation_spec(self, prompt: str) -> Optional[dict]:
        """Parse common create file/folder requests deterministically.

        Returns a dict like:
          {"folders": [...], "files": [(rel, body), ...]}
        or None.
        """
        q = self._normalize_workspace_prompt(prompt)
        ql = q.lower()
        if not q or not re.search(r'\b(create|make|add|put|write|save)\b', ql):
            return None

        file_match = re.search(r'\bfile\s+(?:called|named)\s+([A-Za-z0-9_.-]+)', q, re.IGNORECASE)
        file_name = file_match.group(1).strip().strip('"\'') if file_match else None

        # Prefer explicit "folder named X" if present.
        folder_match = re.search(r'\b(?:folder|directory)\s+(?:called|named)\s+([A-Za-z0-9_./\\-]+)', q, re.IGNORECASE)
        folder_name = folder_match.group(1).strip().strip('"\'') if folder_match else None

        # Also support "create a new folder X ..."
        if not folder_name:
            m2 = re.search(r'\b(?:create|make|add)\s+(?:a\s+new\s+|a\s+)?(?:folder|directory)\s+([A-Za-z0-9_./\\-]+)', q, re.IGNORECASE)
            if m2:
                cand = m2.group(1).strip().strip('"\'')
                cand = re.split(r'\s+(?:outside|inside|in|under|to|and)\b', cand, maxsplit=1, flags=re.IGNORECASE)[0].strip()
                if cand:
                    folder_name = cand

        if file_name and "." not in file_name:
            file_name = file_name + ".txt"
        if folder_name:
            folder_name = folder_name.replace("\\", "/").split("/")[-1].strip("/")

        excludes = self._extract_excluded_folder_names(q)
        current_dir = pathlib.PurePosixPath(self.current_rel).parent.as_posix() if self.current_rel else ""

        def choose_base() -> str:
            dirs = set(self._workspace_directory_list())
            # Explicit "inside there" or "there" should prefer last created folder/current dir
            if re.search(r'\bthere\b', ql):
                last_created = getattr(self, "_last_created_folder_rel", "")
                if last_created:
                    return last_created
                if current_dir and current_dir not in ("", "."):
                    return current_dir

            # If prompt says inside a folder named X, use that existing folder.
            m_named_inside = re.search(r'\b(?:inside|in|under|to)\s+(?:a\s+new\s+|a\s+)?(?:folder|directory)\s+(?:called|named)\s+([A-Za-z0-9_./\\ -]+)', q, re.IGNORECASE)
            if m_named_inside:
                wanted = m_named_inside.group(1).strip().strip('"\'')
                wanted_low = wanted.lower().replace("\\", "/").strip("/")
                matches = sorted(d for d in dirs if pathlib.PurePosixPath(d).name.lower() == wanted_low or d.lower() == wanted_low)
                if len(matches) == 1:
                    return matches[0]

            # Handle excludes against top-level dirs/current dir.
            if excludes:
                tops = sorted({pathlib.PurePosixPath(d).parts[0] for d in dirs if pathlib.PurePosixPath(d).parts})
                ex = set(excludes)
                candidates = [d for d in tops if d.lower() not in ex]
                if len(candidates) == 1:
                    return candidates[0]
                if current_dir and current_dir not in ("", "."):
                    cur_top = pathlib.PurePosixPath(current_dir).parts[0].lower() if pathlib.PurePosixPath(current_dir).parts else ""
                    cur_name = pathlib.PurePosixPath(current_dir).name.lower()
                    if cur_top not in ex and cur_name not in ex:
                        return current_dir
                return ""

            # If prompt says inside existing folder X (generic)
            m_in = re.search(r'\b(?:inside|in|under|to)\s+(?:the\s+)?(?:folder\s+)?([A-Za-z0-9_./\\ -]+)', q, re.IGNORECASE)
            if m_in:
                wanted = m_in.group(1).strip().strip('"\'').replace("\\", "/").strip("/")
                matches = sorted(d for d in dirs if pathlib.PurePosixPath(d).name.lower() == wanted.lower() or d.lower() == wanted.lower())
                if len(matches) == 1:
                    return matches[0]

            if current_dir and current_dir not in ("", "."):
                return current_dir

            tops = self._visible_top_level_dirs()
            if len(tops) == 1:
                return tops[0]
            return ""

        base = choose_base()
        folders = []
        files = []

        if folder_name and file_name:
            folder_rel = pathlib.PurePosixPath(base, folder_name).as_posix() if base and pathlib.PurePosixPath(base).name.lower() != folder_name.lower() else (pathlib.PurePosixPath(base).as_posix() if base and pathlib.PurePosixPath(base).name.lower() == folder_name.lower() else folder_name)
            folders.append(folder_rel)
            body = f"This is the content of the {pathlib.PurePosixPath(file_name).stem} file."
            files.append((pathlib.PurePosixPath(folder_rel, file_name).as_posix(), body))
            return {"folders": folders, "files": files}

        if folder_name and not file_name:
            folder_rel = pathlib.PurePosixPath(base, folder_name).as_posix() if base and pathlib.PurePosixPath(base).name.lower() != folder_name.lower() else (pathlib.PurePosixPath(base).as_posix() if base and pathlib.PurePosixPath(base).name.lower() == folder_name.lower() else folder_name)
            folders.append(folder_rel)
            return {"folders": folders, "files": []}

        if file_name:
            # "create file X in a folder named Y" without explicit create-folder wording still means create the folder if needed
            if folder_match:
                folder_rel = pathlib.PurePosixPath(base, folder_name).as_posix() if base and pathlib.PurePosixPath(base).name.lower() != folder_name.lower() else (pathlib.PurePosixPath(base).as_posix() if base and pathlib.PurePosixPath(base).name.lower() == folder_name.lower() else folder_name)
                folders.append(folder_rel)
                body = f"This is the content of the {pathlib.PurePosixPath(file_name).stem} file."
                files.append((pathlib.PurePosixPath(folder_rel, file_name).as_posix(), body))
                return {"folders": folders, "files": files}
        return None

    def _strip_requested_file_content(self, value: str) -> str:
        """Clean short natural-language replacement content extracted from a prompt."""
        value = (value or "").strip()
        # Remove common Hebrew prepositions that attach to the requested content, e.g. "לסיגמה".
        if re.fullmatch(r"ל[\u0590-\u05FFA-Za-z0-9_.-]+", value):
            value = value[1:]
        # Remove wrapping quotes/backticks only when they wrap the whole content.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'", "`"):
            value = value[1:-1]
        # Let users type \n in a prompt to mean real newlines.
        value = value.replace("\\n", "\n")
        # In simple commands like "to sigma." the final period is usually punctuation, not content.
        if "\n" not in value and len(value) > 1 and value.endswith("."):
            value = value[:-1].rstrip()
        # Small practical transliterations for common code-like values typed in Hebrew.
        translit = {"סיגמה": "sigma"}
        return translit.get(value.strip(), value)

    def _resolve_existing_file_reference(self, raw: str) -> str:
        """Resolve a human file reference like run_client to one existing workspace file."""
        ref = (raw or "").strip().strip('"\'`').replace("\\", "/").strip("/")
        ref = re.sub(r"\s+", " ", ref).strip()
        if not ref:
            return ""
        files = sorted(self._existing_workspace_files(force=True))
        if self.store:
            files = sorted(set(files) | set(getattr(self.store, "_texts", {}).keys()))
        if not files:
            return ""

        ref_low = ref.lower()
        ref_name = pathlib.PurePosixPath(ref).name.lower()
        ref_stem = pathlib.PurePosixPath(ref_name).stem.lower()

        def uniq(items):
            items = sorted(set(items), key=lambda x: (x.count("/"), len(x), x.lower()))
            if len(items) == 1:
                return items[0]
            # Prefer the currently open file if it is one of the matches.
            cur = (self.current_rel or "").replace("\\", "/")
            if cur in items:
                return cur
            return ""

        # Exact visible path match.
        exact = [f for f in files if f.lower() == ref_low]
        if exact:
            return uniq(exact)

        # Match by basename, e.g. run_client.py.
        basename = [f for f in files if pathlib.PurePosixPath(f).name.lower() == ref_name]
        if basename:
            return uniq(basename)

        # Match by stem when the user omits extension, e.g. run_client -> run_client.py.
        stem = [f for f in files if pathlib.PurePosixPath(f).stem.lower() == ref_stem]
        if stem:
            return uniq(stem)

        # Last resort: contains match, but only if it is unambiguous.
        contains = [f for f in files if ref_low in f.lower() or ref_low in pathlib.PurePosixPath(f).stem.lower()]
        return uniq(contains)

    def _resolve_content_replacement_request(self, prompt: str) -> Optional[Tuple[str, str]]:
        """Deterministically handle commands like:
        - change the file content inside run_client to sigma
        - תשנה את התוכן של הקובץ run_client לסיגמה
        """
        q = self._normalize_workspace_prompt(prompt)
        if not q:
            return None
        ql = q.lower()
        english_write = re.search(r"\b(change|replace|update|set|modify|rewrite)\b", ql)
        hebrew_write = re.search(r"(תשנה|שנה|לשנות|תחליף|החלף|להחליף|עדכן|תעדכן|ערוך|תערוך|שים|תשים)", q)
        if not (english_write or hebrew_write):
            return None
        if not (re.search(r"\b(content|contents|text|file)\b", ql) or re.search(r"(תוכן|קובץ|הקובץ|טקסט)", q)):
            return None

        patterns = [
            # English: change the content of the file run_client with sigma
            r"\b(?:change|replace|update|set|modify|rewrite)\s+(?:the\s+)?(?:content|contents|text)\s+(?:of|inside|in|for)\s+(?:the\s+)?(?:file\s+)?([A-Za-z0-9_./\\-]+)\s+(?:to|with|into|as)\s+([\s\S]+)$",
            # English: change the file content inside run_client to sigma
            r"\b(?:change|replace|update|set|modify|rewrite)\s+(?:the\s+)?(?:file\s+)?(?:content|contents|text)\s+(?:inside|in|of|for)\s+([A-Za-z0-9_./\\-]+)\s+(?:to|with|into|as)\s+([\s\S]+)$",
            # English: change file run_client content to sigma
            r"\b(?:change|replace|update|set|modify|rewrite)\s+(?:the\s+)?(?:file\s+)?([A-Za-z0-9_./\\-]+)\s+(?:content|contents|text)\s+(?:to|with|into|as)\s+([\s\S]+)$",
            # English: replace run_client with sigma / set run_client to sigma
            r"\b(?:replace|set|rewrite)\s+(?:the\s+)?(?:file\s+)?([A-Za-z0-9_./\\-]+)\s+(?:to|with|into|as)\s+([\s\S]+)$",
            # Hebrew: תשנה את התוכן של הקובץ run_client לסיגמה / ל sigma
            r"(?:תשנה|שנה|תחליף|החלף|עדכן|תעדכן|ערוך|תערוך|שים|תשים)\s+(?:את\s+)?(?:ה)?(?:תוכן|טקסט)\s+(?:של\s+)?(?:ה)?קובץ\s+([A-Za-z0-9_./\\-]+)\s+ל\s*([\s\S]+)$",
            # Hebrew: תשנה את הקובץ run_client לסיגמה
            r"(?:תשנה|שנה|תחליף|החלף|עדכן|תעדכן|ערוך|תערוך|שים|תשים)\s+(?:את\s+)?(?:ה)?קובץ\s+([A-Za-z0-9_./\\-]+)\s+ל\s*([\s\S]+)$",
        ]
        for pat in patterns:
            m = re.search(pat, q, re.IGNORECASE)
            if not m:
                continue
            target_raw = m.group(1).strip()
            body = self._strip_requested_file_content(m.group(2))
            if not body:
                return None
            rel = self._resolve_existing_file_reference(target_raw)
            if rel:
                return rel, body
        return None

    def _verify_ai_file_content(self, rel: str, expected: str) -> bool:
        """Check that the workspace/store now really contains the requested content."""
        rel = (rel or "").replace("\\", "/").strip("/")
        actual = None
        if self.store and rel in getattr(self.store, "_texts", {}):
            actual = self.store.get(rel)
        if actual is None and self.shared_root:
            try:
                p = self.shared_root / rel
                if p.exists() and p.is_file():
                    actual = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                actual = None
        ok = (actual == expected)
        if not ok:
            self.ai_log.append(
                f'<div style="margin:8px 0;border:1px solid #f85149;border-radius:8px;'
                f'background:#1a0d0d;padding:10px;color:#ffdcd7;">'
                f'<b>AI edit verification failed</b><br>'
                f'The app attempted to update <span style="color:#79c0ff;">{html.escape(rel)}</span>, '
                f'but the stored content did not match the requested result.'
                f'</div>'
            )
            self.ai_log.verticalScrollBar().setValue(self.ai_log.verticalScrollBar().maximum())
        return ok

    def _resolve_simple_file_request(self, prompt: str) -> Optional[List[Tuple[str, str]]]:
        """Deterministically handle simple file creation requests.

        Supports:
        - put/create/make/write a file named sigma inside caca
        - put caca.lua also in test
        - put a file inside caca dir
        - put a file called newfile both in test and mainui
        - put a file inside caca dir that is not inside test
        """
        q = self._normalize_workspace_prompt(prompt)
        ql = q.lower()
        if not q:
            return None
        if not re.search(r'\b(create|make|add|put|write|save)\b', ql):
            return None

        # If the user is asking about folders, leave it to the folder handler.
        if re.search(r'\b(folder|directory)\b', ql) and not re.search(r'\bfile\b', ql):
            return None

        # We allow prompts without the literal word "file" when a file name with extension appears.
        explicit_filename_in_prompt = bool(re.search(r'\b[A-Za-z0-9_-]+\.[A-Za-z0-9_]+\b', q))
        if "file" not in ql and not explicit_filename_in_prompt:
            return None

        dirs = set(self._workspace_directory_list())
        current_dir = pathlib.PurePosixPath(self.current_rel).parent.as_posix() if self.current_rel else ""

        def _clean_folder_phrase(value: str) -> str:
            value = value.strip().strip('"\'').replace("\\", "/").strip("/")
            value = re.sub(r'\s+(?:folder|directory|dir)\b.*$', '', value, flags=re.IGNORECASE).strip()
            return value

        def match_dir(name: str) -> Optional[str]:
            name_low = _clean_folder_phrase(name).lower()
            if not name_low:
                return None
            exact = sorted(d for d in dirs if d.lower() == name_low)
            if len(exact) == 1:
                return exact[0]
            basename = sorted(d for d in dirs if pathlib.PurePosixPath(d).name.lower() == name_low)
            if len(basename) == 1:
                return basename[0]
            contains = sorted(d for d in dirs if name_low in d.lower())
            if len(contains) == 1:
                return contains[0]
            if current_dir:
                local = [d for d in basename if d == current_dir or d.startswith(current_dir + "/") or current_dir.startswith(d + "/")]
                if len(local) == 1:
                    return local[0]
            # If there are several matches, prefer the shortest visible path.
            if basename:
                return sorted(basename, key=lambda x: (x.count("/"), len(x)))[0]
            return None

        # detect file name
        file_name = None
        m = re.search(r'\bfile\s+(?:called|named)\s+([A-Za-z0-9_.-]+)', q, re.IGNORECASE)
        if m:
            file_name = m.group(1).strip().strip('"\'')
        if not file_name:
            m = re.search(r'\b(?:called|named)\s+([A-Za-z0-9_.-]+)', q, re.IGNORECASE)
            if m and ("file" in ql or explicit_filename_in_prompt):
                file_name = m.group(1).strip().strip('"\'')
        if not file_name:
            m = re.search(r'\b([A-Za-z0-9_-]+\.[A-Za-z0-9_]+)\b', q)
            if m:
                file_name = m.group(1).strip().strip('"\'')
        if not file_name:
            # fallback default file name
            file_name = "newfile.txt"
        elif "." not in file_name:
            file_name = file_name + ".txt"

        exclude = None
        m_ex = re.search(r'\b(?:outside|not\s+inside)\s+(?:of\s+)?(?:the\s+)?(?:folder\s+)?([A-Za-z0-9_./\\ -]+)', q, re.IGNORECASE)
        if m_ex:
            exclude = _clean_folder_phrase(m_ex.group(1)).lower()

        targets = []

        # both in A and B
        m_both = re.search(r'\bboth\s+in\s+([A-Za-z0-9_./\\ -]+?)\s+and\s+([A-Za-z0-9_./\\ -]+)', q, re.IGNORECASE)
        if m_both:
            a = match_dir(m_both.group(1))
            b = match_dir(m_both.group(2))
            for d in (a, b):
                if d:
                    targets.append(d)
        else:
            m_also = re.search(r'\balso\s+in\s+([A-Za-z0-9_./\\ -]+)', q, re.IGNORECASE)
            if m_also:
                wanted = match_dir(m_also.group(1))
                if wanted:
                    targets.append(wanted)

            if not targets:
                m_in = re.search(r'\b(?:inside|in|under|to)\s+(?:the\s+)?(?:folder\s+)?([A-Za-z0-9_./\\ -]+)', q, re.IGNORECASE)
                if m_in:
                    wanted = match_dir(m_in.group(1))
                    if wanted:
                        targets.append(wanted)

        # Handle "there" as current folder if current_rel was set by prior deterministic action/open file
        if not targets and re.search(r'\bthere\b', ql):
            if current_dir and current_dir not in ("", "."):
                targets.append(current_dir)
            else:
                # Also support a last-created-folder hint if available.
                last_created_folder = getattr(self, "_last_created_folder_rel", "")
                if last_created_folder:
                    targets.append(last_created_folder)

        if exclude:
            targets = [t for t in targets if pathlib.PurePosixPath(t).name.lower() != exclude and t.lower() != exclude]
            if not targets:
                visible_tops = self._visible_top_level_dirs()
                candidates = [d for d in visible_tops if d.lower() != exclude]
                if len(candidates) == 1:
                    targets = [candidates[0]]

        if not targets:
            if current_dir and current_dir not in ("", "."):
                targets = [current_dir]
            else:
                visible_tops = self._visible_top_level_dirs()
                if len(visible_tops) == 1:
                    targets = [visible_tops[0]]

        if not targets:
            return None

        body = f"This is the content of the {pathlib.PurePosixPath(file_name).stem} file."
        out = []
        seen = set()
        for target in targets:
            rel = pathlib.PurePosixPath(target, file_name).as_posix()
            if rel not in seen:
                seen.add(rel)
                out.append((rel, body))
        return out or None

    def _normalize_workspace_prompt(self, prompt: str) -> str:
        """Best-effort normalization for common short typos in workspace commands."""
        q = (prompt or "").strip()
        if not q:
            return q
        fixes = [
            (r"\bcreatea\b", "create a"),
            (r"\bputr\b", "put"),
            (r"\bfiole\b", "file"),
            (r"\binsidfe\b", "inside"),
            (r"\bdescreiption\b", "description"),
            (r"\bnameds\b", "named"),
            (r"\bfdolder\b", "folder"),
            (r"\boutsidfe\b", "outside"),
            (r"\bexplkain\b", "explain"),
            (r"\brespoinse\b", "response"),
            (r"\bcanyou\b", "can you"),
            (r"\brthe\b", "the"),
            (r"\bfodlers\b", "folders"),
        ]
        for pat, repl in fixes:
            q = re.sub(pat, repl, q, flags=re.IGNORECASE)
        q = re.sub(r"\s+", " ", q).strip()
        return q

    def _extract_excluded_folder_names(self, q: str) -> List[str]:
        """Return every folder name mentioned in outside/not inside clauses."""
        out: List[str] = []
        for m in re.finditer(
            r'\b(?:outside|not\s+inside)\s+(?:of\s+)?(?:the\s+)?(?:folder\s+)?([A-Za-z0-9_./\\ -]+?)(?=\s+and\s+(?:outside|not\s+inside)\b|$)',
            q,
            re.IGNORECASE,
        ):
            val = m.group(1).strip().strip('"\'').replace("\\", "/").strip("/")
            val = re.sub(r'\s+(?:folder|directory)\b.*$', '', val, flags=re.IGNORECASE).strip()
            if val:
                out.append(val.lower())
        return out

    def _resolve_simple_folder_and_file_request(self, prompt: str) -> Optional[Tuple[List[str], List[Tuple[str, str]]]]:
        """Handle one-shot commands that create both a folder and a file."""
        q = self._normalize_workspace_prompt(prompt)
        ql = q.lower()
        if not q:
            return None
        if not re.search(r'\b(create|make|add|put|write)\b', ql):
            return None
        if not re.search(r'\b(folder|directory)\b', ql):
            return None
        if not re.search(r'\bfile\b|\b[A-Za-z0-9_-]+\.[A-Za-z0-9_]+\b', q, re.IGNORECASE):
            return None

        # Pattern 1: create a file named X inside a folder named Y outside ...
        m_nested = re.search(
            r'\bfile\s+(?:called|named)\s+([A-Za-z0-9_.-]+)\s+inside\s+(?:a\s+)?(?:folder|directory)\s+(?:called|named)\s+([A-Za-z0-9_./\\-]+)(.*)$',
            q,
            re.IGNORECASE,
        )
        if m_nested:
            raw_file = m_nested.group(1).strip().strip('"\'')
            raw_folder = m_nested.group(2).strip().strip('"\'')
            tail = (m_nested.group(3) or "").strip()
            folder_prompt = f"create a folder named {raw_folder} {tail}".strip()
            folders = self._resolve_simple_folder_request(folder_prompt)
            if not folders:
                return None
            file_name = raw_file if "." in raw_file else raw_file + ".txt"
            body = f"This is the content of the {pathlib.PurePosixPath(file_name).stem} file."
            return folders, [(pathlib.PurePosixPath(folders[-1], file_name).as_posix(), body)]

        # Pattern 2: create folder ... and put there a file ...
        m_split = re.search(r'\b(and\s+(?:put|write|create|make|add)\b.*)$', q, re.IGNORECASE)
        if m_split:
            folder_part = q[:m_split.start()].strip()
            file_part = q[m_split.start():].strip()
            file_part = re.sub(r'^and\s+', '', file_part, flags=re.IGNORECASE).strip()

            folders = self._resolve_simple_folder_request(folder_part)
            if not folders:
                return None

            created_folder = folders[-1]
            if "there" in file_part.lower():
                file_part = re.sub(r'\bthere\b', f'inside {created_folder}', file_part, flags=re.IGNORECASE)

            files = self._resolve_simple_file_request(file_part)
            if not files:
                return None
            return folders, files

        return None

    def _resolve_simple_folder_request(self, prompt: str) -> Optional[List[str]]:
        """Deterministically handle simple folder-creation commands."""
        q = self._normalize_workspace_prompt(prompt)
        ql = q.lower()
        if not q:
            return None
        if not re.search(r'\b(create|make|add)\b', ql):
            return None
        if not re.search(r'\b(folder|directory)\b', ql):
            return None

        dirs = set(self._workspace_directory_list())
        current_dir = pathlib.PurePosixPath(self.current_rel).parent.as_posix() if self.current_rel else ""

        def _clean_folder_phrase(value: str) -> str:
            value = value.strip().strip('"\'').replace("\\", "/").strip("/")
            value = re.sub(r'\s+(?:folder|directory)\b.*$', '', value, flags=re.IGNORECASE).strip()
            return value

        def match_dir(name: str) -> Optional[str]:
            name_low = _clean_folder_phrase(name).lower()
            if not name_low:
                return None
            exact = sorted(d for d in dirs if d.lower() == name_low)
            if len(exact) == 1:
                return exact[0]
            basename = sorted(d for d in dirs if pathlib.PurePosixPath(d).name.lower() == name_low)
            if len(basename) == 1:
                return basename[0]
            contains = sorted(d for d in dirs if name_low in d.lower())
            if len(contains) == 1:
                return contains[0]
            if current_dir:
                local = [d for d in basename if d == current_dir or d.startswith(current_dir + "/") or current_dir.startswith(d + "/")]
                if len(local) == 1:
                    return local[0]
            return None

        names: List[str] = []
        m = re.search(r'\b(?:folder|directory)\s+(?:called|named)\s+([A-Za-z0-9_./\\-]+)', q, re.IGNORECASE)
        if m:
            names = [m.group(1).strip().strip('"\'')]
        else:
            m = re.search(r'\b(?:create|make|add)\s+(?:a\s+new\s+)?(?:folder|directory)\s+([A-Za-z0-9_./\\-]+)', q, re.IGNORECASE)
            if m:
                candidate = m.group(1).strip().strip('"\'')
                candidate = re.split(r'\s+(?:outside|inside|in|under|to|and)\b', candidate, maxsplit=1, flags=re.IGNORECASE)[0].strip()
                if candidate:
                    names = [candidate]

        if not names:
            m2 = re.search(r'\bfolders?\s+([A-Za-z0-9_./\\-]+)\s+and\s+([A-Za-z0-9_./\\-]+)', q, re.IGNORECASE)
            if m2:
                names = [m2.group(1).strip().strip('"\''), m2.group(2).strip().strip('"\'')]

        names = [n.replace("\\", "/").split("/")[-1].strip("/") for n in names if n.strip()]
        if not names:
            return None

        excludes = self._extract_excluded_folder_names(q)
        include = None
        if not excludes:
            m_in = re.search(r'\b(?:inside|in|under|to)\s+(?:the\s+)?(?:folder\s+)?([A-Za-z0-9_./\\ -]+)', q, re.IGNORECASE)
            if m_in:
                include = _clean_folder_phrase(m_in.group(1))

        base = ""
        if excludes:
            matched_excludes = [match_dir(ex) for ex in excludes]
            excluded_top_names = {ex for ex in excludes}
            excluded_top_names.update(
                pathlib.PurePosixPath(mx).parts[0].lower() for mx in matched_excludes if mx and pathlib.PurePosixPath(mx).parts
            )
            top_levels = sorted({pathlib.PurePosixPath(d).parts[0] for d in dirs if pathlib.PurePosixPath(d).parts})
            candidates = [d for d in top_levels if d.lower() not in excluded_top_names]
            if len(candidates) == 1:
                base = candidates[0]
            elif current_dir and current_dir not in ("", "."):
                cur_parts = pathlib.PurePosixPath(current_dir).parts
                cur_top = cur_parts[0].lower() if cur_parts else ""
                cur_name = pathlib.PurePosixPath(current_dir).name.lower()
                if cur_top not in excluded_top_names and cur_name not in excluded_top_names:
                    base = current_dir
                else:
                    base = ""
            else:
                base = ""
        elif include:
            matched = match_dir(include)
            if matched:
                base = matched
        elif current_dir and current_dir not in ("", "."):
            base = current_dir
        else:
            top_levels = sorted({pathlib.PurePosixPath(d).parts[0] for d in dirs if pathlib.PurePosixPath(d).parts})
            if len(top_levels) == 1:
                base = top_levels[0]

        out = []
        for name in names:
            if base and pathlib.PurePosixPath(base).name.lower() == name.lower():
                rel = pathlib.PurePosixPath(base).as_posix()
            else:
                rel = pathlib.PurePosixPath(base, name).as_posix() if base else pathlib.PurePosixPath(name).as_posix()
            out.append(rel)
        return out or None

    def _resolve_explicit_target_path(self, prompt: str) -> str:
        """Best-effort deterministic target path for simple create requests."""
        q = self._normalize_workspace_prompt(prompt)
        if not q:
            return ""
        try:
            spec = self._structured_creation_spec(q)
        except Exception:
            spec = None
        if spec:
            folders = spec.get("folders", []) or []
            files = spec.get("files", []) or []
            if len(files) == 1:
                return files[0][0]
            if len(folders) == 1:
                return folders[0]
        try:
            combo = self._resolve_simple_folder_and_file_request(q)
        except Exception:
            combo = None
        if combo:
            folders, files = combo
            if len(files) == 1:
                return files[0][0]
            if len(folders) == 1:
                return folders[0]
        try:
            files = self._resolve_simple_file_request(q)
        except Exception:
            files = None
        if files and len(files) == 1:
            return files[0][0]
        try:
            folders = self._resolve_simple_folder_request(q)
        except Exception:
            folders = None
        if folders and len(folders) == 1:
            return folders[0]
        return ""

    async def _run_agent(self, prompt: str, edit_mode: bool = False) -> str:
        """Run the agent on the dedicated AI executor, streaming tokens to the UI."""
        if not self._agent:
            return "AI engine not initialised. Click ⚙ next to Engine to configure."
        loop = asyncio.get_event_loop()
        history_snapshot = list(self._ai_history[-40:])

        def _token_cb(chunk: str):
            # Do not render raw model tokens directly. The final text is cleaned
            # by _post_process_answer before it is shown in the GUI.
            return None

        agent_prompt = prompt
        if edit_mode:
            file_list = "\n".join(f"- {path}" for path in sorted(self._existing_workspace_files())[:500]) or "- (no files found)"
            folder_list = "\n".join(f"- {path}" for path in self._workspace_directory_list()[:500]) or "- (no folders found)"
            current_dir = pathlib.PurePosixPath(self.current_rel).parent.as_posix() if self.current_rel else ""
            top_folders = sorted({pathlib.PurePosixPath(p).parts[0] for p in self._workspace_directory_list() if pathlib.PurePosixPath(p).parts})
            resolved_target = self._resolve_explicit_target_path(prompt)
            mount_info = ", ".join(
                f"{name}→{meta.get('workspace_prefix')}"
                for name, meta in sorted(getattr(self, "_shared_mounts", {}).items())
            ) or "(none)"
            agent_prompt = (
                f"{prompt}\n\n"
                "EDIT MODE RULES:\n"
                "1. Edit only existing workspace files unless the user explicitly asked to create a new file.\n"
                "2. Use exact existing relative paths from this list. Do not duplicate folder prefixes.\n"
                "3. The per-meeting storage wrapper on disk is hidden from the UI. Use only the visible workspace paths exactly as listed below. Do not invent extra wrapper folders such as Shared/.\n"
                "4. When the user says outside/not inside a folder, do NOT place the file in that folder.\n"
                "5. If a resolved target path is provided below, you MUST use exactly that path for a new file.\n"
                "6. If the user asked to create a folder, return ONLY this exact tag for folders:\n"
                "<viewshare-mkdir path=\"relative/folder/path\"/>\n"
                "7. For files, return ONLY one or more blocks in this exact format:\n"
                "<viewshare-edit file=\"relative/path.ext\">\nFULL NEW FILE CONTENT\n</viewshare-edit>\n"
                "8. NEVER write shell commands like mkdir inside a file block. A folder must use <viewshare-mkdir .../>.\n"
                "9. Only use subfolders that already exist unless the user explicitly asked to create a new folder.\n"
                "10. No commentary, no markdown fences, no explanations.\n"
                "11. If you cannot safely edit, return a short reason in the same language as the user instead of fake code.\n"
                "12. IMPORTANT: when an edit is requested, you must either return at least one valid <viewshare-edit> or <viewshare-mkdir> action, or clearly say why no change can be made.\n\n"
                f"Current file folder: {current_dir or '(none)'}\n"
                f"Top-level folders currently visible: {', '.join(top_folders) if top_folders else '(none)'}\n"
                f"Shared mounts: {mount_info}\n"
                f"Resolved target path: {resolved_target or '(none)'}\n"
                "Use the resolved target exactly when it is provided for a single new file or folder.\n\n"
                "Existing workspace folders:\n"
                f"{folder_list}\n\n"
                "Existing workspace files:\n"
                f"{file_list}"
            )

        try:
            return await loop.run_in_executor(
                _AI_EXECUTOR,
                lambda: self._agent.run_stream(agent_prompt, _token_cb, history=history_snapshot),
            )
        except Exception as e:
            return f"Agent error: {e}"

    def _apply_full_text(self, text):
        if not self.current_rel or not self.store: return
        self.store.set(self.current_rel, text)
        self._edit_guard = True
        try:
            self.editor.setPlainText(text)
            self._update_lines()
        finally:
            self._edit_guard = False
        for i in range(self.editor.blockCount()):
            self._author_changes[i] = {"author": "AI Agent", "color": "#e3b341"}
        self._gutter_dirty = True
        if self.mesh:
            self.mesh.send_edit(self.current_rel, text)

    # ── FILE SYNC ────────────────────────────

    def _remove_shared_folder(self):
        mounts = getattr(self, "_shared_mounts", {})
        if not mounts:
            QMessageBox.information(self, "Remove shared folder", "There are no shared folders to remove.")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("Remove shared folder")
        dlg.resize(460, 140)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("Select a shared folder source to remove from this meeting workspace:"))

        combo = QComboBox()
        for mount_name in sorted(mounts.keys()):
            meta = mounts[mount_name]
            combo.addItem(f"{mount_name}  →  {meta.get('workspace_prefix')}", mount_name)
        lay.addWidget(combo)

        row = QHBoxLayout()
        remove_btn = QPushButton("Remove")
        remove_btn.setObjectName("Danger")
        cancel_btn = QPushButton("Cancel")
        row.addWidget(remove_btn)
        row.addWidget(cancel_btn)
        lay.addLayout(row)

        remove_btn.clicked.connect(dlg.accept)
        cancel_btn.clicked.connect(dlg.reject)

        if dlg.exec() != QDialog.Accepted:
            return

        self._remove_shared_mount_by_name(str(combo.currentData()))

    def _remove_shared_mount_by_name(self, mount_name: str):
        meta = getattr(self, "_shared_mounts", {}).get(mount_name)
        if not meta:
            return

        prefix = (meta.get("workspace_prefix") or mount_name or "").strip("/")
        target_root = self.shared_root / prefix if prefix else self.shared_root

        try:
            if target_root.exists():
                shutil.rmtree(target_root)
        except Exception as e:
            print(f"remove shared folder error {mount_name}: {e}")

        self._shared_mounts.pop(mount_name, None)
        self._restart_watchers()
        try:
            self._seed_store_from_disk()
        except Exception:
            pass
        self._refresh_tree_for_path(self.shared_root)

        if self.mesh:
            try:
                asyncio.create_task(self._broadcast_all_files())
            except Exception:
                pass

        self._chat("System", f"Removed shared folder: {mount_name}", system=True)

    def _pick_share(self):
        restricted = (not self.is_host and self.mesh and (self._commit_mode or (self.mesh.peer_id in self._restricted_peers)))
        if restricted:
            self._chat("System", "You are restricted and cannot share folders. Submit a commit request to the host instead.", system=True)
            return
        ps = QFileDialog.getExistingDirectory(self, "Share a folder")
        if not (ps and self.shared_root):
            return
        src = pathlib.Path(ps)

        # Disk layout:   ~/ViewShare/<room>/Shared/<mount_name>/...
        # UI layout:     <mount_name>/...
        mount_name = self._unique_mount_name(src.name)
        workspace_prefix = mount_name

        self._chat("System", f"Sharing folder: {workspace_prefix}/", system=True)

        asyncio.create_task(
            self._copy_share(
                src,
                mount_name=mount_name,
                workspace_prefix=workspace_prefix,
                clear_existing=False,
            )
        )
        self._restart_watchers()

    def _unique_mount_name(self, base_name: str) -> str:
        base = re.sub(r"[^A-Za-z0-9._ -]+", "_", (base_name or "folder")).strip() or "folder"
        base = base.replace("\\", "/").split("/")[-1]
        taken = {p.parts[0] for p in map(pathlib.PurePosixPath, self._existing_workspace_files()) if p.parts}
        if base not in taken:
            return base
        i = 2
        while f"{base}_{i}" in taken:
            i += 1
        return f"{base}_{i}"

    def _iter_shareable_files(self):
        if not self.shared_root or not self.shared_root.exists():
            return []
        out = []
        try:
            for p in self.shared_root.rglob("*"):
                if not p.is_file():
                    continue
                rel_parts = p.relative_to(self.shared_root).parts
                if any(part in self._share_ignored_dirs for part in rel_parts[:-1]):
                    continue
                try:
                    size = p.stat().st_size
                except Exception:
                    continue
                rel = p.relative_to(self.shared_root).as_posix()
                suffix = p.suffix.lower()
                name_low = p.name.lower()
                if size > self._share_max_file_bytes:
                    continue
                if suffix and suffix not in self._share_allowed_exts and name_low not in {"dockerfile", ".env", ".gitignore"}:
                    continue
                out.append(p)
                if len(out) >= self._share_max_initial_files:
                    break
        except Exception:
            return []
        return sorted(out)

    def _copy_share_ignore(self, dirpath: str, names: list[str]):
        ignored = []
        for name in names:
            if name in self._share_ignored_dirs:
                ignored.append(name)
                continue
            try:
                full = pathlib.Path(dirpath) / name
                if full.is_file() and full.stat().st_size > self._share_max_file_bytes:
                    ignored.append(name)
                    continue
            except Exception:
                pass
        return ignored

    async def _copy_share(self, src, mount_name: str = "", workspace_prefix: str = "", clear_existing: bool = False):
        """Mirror the selected folder into the per-meeting storage root.

        Disk:
            ~/ViewShare/<room>/Shared/<visible-folder>/...
        UI:
            <visible-folder>/...
        """
        if not self.shared_root:
            return

        workspace_prefix = (workspace_prefix or mount_name).strip("/")
        dest_root = self.shared_root / workspace_prefix

        def _clear_path(target_root: pathlib.Path):
            if not target_root.exists():
                return
            for child in list(target_root.iterdir()):
                try:
                    if child.is_dir():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                except Exception:
                    pass

        def _copy_dir_contents(source: pathlib.Path, dest_root: pathlib.Path):
            ensure_dir(dest_root)
            for item in source.iterdir():
                if item.name in self._share_ignored_dirs:
                    continue
                dest = dest_root / item.name
                if item.is_dir():
                    shutil.copytree(item, dest, dirs_exist_ok=True, ignore=self._copy_share_ignore)
                else:
                    try:
                        if item.stat().st_size > self._share_max_file_bytes:
                            continue
                    except Exception:
                        continue
                    suffix = item.suffix.lower()
                    name_low = item.name.lower()
                    if suffix and suffix not in self._share_allowed_exts and name_low not in {"dockerfile", ".env", ".gitignore"}:
                        continue
                    ensure_dir(dest.parent)
                    shutil.copy2(item, dest)

        try:
            self._bulk_sync_until = time.time() + 60.0
            ensure_dir(self.shared_root)
            if clear_existing:
                await asyncio.to_thread(_clear_path, self.shared_root)
                self._shared_mounts = {}

            await asyncio.to_thread(lambda: ensure_dir(dest_root))
            await asyncio.to_thread(_clear_path, dest_root)

            if src.is_dir():
                await asyncio.to_thread(_copy_dir_contents, src, dest_root)
            else:
                ensure_dir(dest_root)
                await asyncio.to_thread(shutil.copy2, src, dest_root / src.name)

            effective_prefix = f"Shared/{mount_name}" if workspace_prefix == "Shared" else workspace_prefix
            self._shared_mounts[mount_name] = {
                "path": src,
                "workspace_prefix": workspace_prefix,
            }
        except Exception as e:
            print("Copy:", e)
            return

        self._restart_watchers()
        self._bulk_sync_until = time.time() + 20.0
        await asyncio.to_thread(self._purge_nested_duplicates)
        await asyncio.to_thread(self._seed_store_from_disk)
        self._refresh_tree_for_path(self.shared_root)
        await self._broadcast_all_files()

    def _seed_store_from_disk(self):
        """Populate the TextStore from every file currently on disk in shared_root.
        Called after copying a folder so the AI sees files without waiting for
        peer round-trips or the user to manually open each file."""
        if not self.shared_root or not self.store:
            return
        root = self.shared_root.resolve()
        for p in self._iter_shareable_files():
            try:
                rel  = p.relative_to(root).as_posix()
                text = p.read_text(encoding="utf-8", errors="replace")
                if len(text.encode("utf-8", errors="replace")) > self._share_max_store_bytes:
                    text = text[:self._share_max_store_bytes]
                self.store.set(rel, text)
            except Exception:
                pass

    def _purge_nested_duplicates(self):
        """Delete files that are exact duplicate copies of a shallower file with the
        same name AND identical content.  Files that merely share a filename but have
        different content are kept — they are distinct files, not duplicates.
        Also removes empty directories left behind."""
        if not self.shared_root or not self.shared_root.exists():
            return
        root = self.shared_root.resolve()
        # Group files by bare filename
        by_name: dict = {}  # name -> list of (depth, path)
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            try:
                rel = p.relative_to(root).as_posix()
            except ValueError:
                continue
            depth = rel.count("/")
            by_name.setdefault(p.name, []).append((depth, p))
        to_delete = set()
        for name, entries in by_name.items():
            if len(entries) < 2:
                continue
            # Sort by depth; the shallowest copy is the canonical one
            entries.sort(key=lambda x: x[0])
            canonical_path = entries[0][1]
            try:
                canonical_content = canonical_path.read_bytes()
            except Exception:
                continue
            # Only delete deeper copies that are byte-for-byte identical to the canonical
            for depth, p in entries[1:]:
                try:
                    if p.read_bytes() == canonical_content:
                        to_delete.add(p)
                except Exception:
                    pass
        for p in to_delete:
            try:
                p.unlink()
            except Exception as e:
                print(f"purge_nested: could not delete {p}: {e}")
        # Remove empty directories (bottom-up)
        for d in sorted(root.rglob("*"), key=lambda x: len(x.parts), reverse=True):
            if d.is_dir() and d != root:
                try:
                    d.rmdir()   # only succeeds if empty
                except OSError:
                    pass

    async def _broadcast_all_files(self):
        """Send every file in shared_root to all currently connected peers.
        Files are sent one at a time with a 50 ms drain gap to prevent
        messages from different files interleaving on the datachannel.
        Also seeds the local store so the AI agent can read files immediately.
        """
        if not self.shared_root: return
        try:
            files = self._iter_shareable_files()
        except Exception:
            return
        count = 0
        for path in files:
            try:
                rel = path.relative_to(self.shared_root).as_posix()
                text = path.read_text(encoding="utf-8", errors="replace")
                # Always seed local store (AI needs this even with no peers connected)
                if self.store:
                    seed_text = text
                    if len(seed_text.encode("utf-8", errors="replace")) > self._share_max_store_bytes:
                        seed_text = seed_text[:self._share_max_store_bytes]
                    self.store.set(rel, seed_text)
                if self.mesh:
                    peer_ids = list(self.mesh.channels.keys())
                    for pid in peer_ids:
                        self.mesh.send_full_file(pid, rel, text)
                    peer_factor = max(1, len(peer_ids))
                else:
                    peer_factor = 1
                count += 1
                if count % 10 == 0:
                    await asyncio.sleep(min(0.35, 0.04 * peer_factor))
                else:
                    await asyncio.sleep(min(0.12, 0.01 * peer_factor))
            except Exception as e:
                print(f"broadcast_all_files: skipping {path}: {e}")
        if count:
            self._stlbl.setText(f"Shared {count} file(s) with all peers")


    def _mkdir_in_real_path(self, rel: str):
        try:
            rel_path = pathlib.PurePosixPath(rel)
        except Exception:
            return

        for mount_name, meta in getattr(self, "_shared_mounts", {}).items():
            try:
                real_root = meta.get("path")
                prefix = pathlib.PurePosixPath((meta.get("workspace_prefix") or mount_name or "").strip("/"))
                parts = rel_path.parts
                prefix_parts = prefix.parts
                if prefix_parts:
                    if tuple(parts[:len(prefix_parts)]) != prefix_parts:
                        continue
                    inner_parts = parts[len(prefix_parts):]
                else:
                    inner_parts = parts
                inner = pathlib.PurePosixPath(*inner_parts) if inner_parts else pathlib.PurePosixPath()
                target = pathlib.Path(real_root) / inner
                root_resolved = pathlib.Path(real_root).resolve()
                target_resolved = target.resolve(strict=False)
                if not str(target_resolved).startswith(str(root_resolved)):
                    print(f"real-path mkdir blocked (traversal): {rel}")
                    return
                ensure_dir(target)
                return
            except Exception as e:
                print(f"real-path mkdir error {rel}: {e}")
                return

        mirror = getattr(self, "_mirror_save_root", None)
        if mirror:
            try:
                target = pathlib.Path(mirror) / rel_path
                root_resolved = pathlib.Path(mirror).resolve()
                target_resolved = target.resolve(strict=False)
                if not str(target_resolved).startswith(str(root_resolved)):
                    print(f"mirror mkdir blocked (traversal): {rel}")
                    return
                ensure_dir(target)
            except Exception as e:
                print(f"mirror mkdir error {rel}: {e}")

    def _write_to_real_path(self, rel: str, text: str):
        """Write to the matching host source folder, or to a non-host mirror folder if configured."""
        try:
            rel_path = pathlib.PurePosixPath(rel)
        except Exception:
            return

        # Host mode: mirror back into the original shared source folder.
        for mount_name, meta in getattr(self, "_shared_mounts", {}).items():
            try:
                real_root = meta.get("path")
                prefix = pathlib.PurePosixPath((meta.get("workspace_prefix") or mount_name or "").strip("/"))
                parts = rel_path.parts
                prefix_parts = prefix.parts
                if prefix_parts:
                    if tuple(parts[:len(prefix_parts)]) != prefix_parts:
                        continue
                    inner_parts = parts[len(prefix_parts):]
                else:
                    inner_parts = parts
                inner = pathlib.PurePosixPath(*inner_parts) if inner_parts else pathlib.PurePosixPath()
                target = pathlib.Path(real_root) / inner
                root_resolved = pathlib.Path(real_root).resolve()
                target_resolved = target.resolve(strict=False)
                if not str(target_resolved).startswith(str(root_resolved)):
                    print(f"real-path write blocked (traversal): {rel}")
                    return
                ensure_dir(target.parent)
                target.write_text(text, encoding="utf-8")
                return
            except Exception as e:
                print(f"real-path write error {rel}: {e}")
                return

        # Non-host optional local mirror.
        mirror = getattr(self, "_mirror_save_root", None)
        if mirror:
            try:
                target = pathlib.Path(mirror) / rel_path
                root_resolved = pathlib.Path(mirror).resolve()
                target_resolved = target.resolve(strict=False)
                if not str(target_resolved).startswith(str(root_resolved)):
                    print(f"mirror write blocked (traversal): {rel}")
                    return
                ensure_dir(target.parent)
                target.write_text(text, encoding="utf-8")
            except Exception as e:
                print(f"mirror write error {rel}: {e}")

    def _init_workspace(self, room):
        self.room = room
        rd = self.workspace_base / room
        self.shared_root = rd / "Shared"
        ensure_dir(self.shared_root)
        # Clean up any duplicate-nested files left from previous sessions
        self._purge_nested_duplicates()
        self.store = TextStore()
        self.fs_model.setRootPath(str(self.shared_root))
        root_idx = self.fs_model.index(str(self.shared_root))
        self.tree.setRootIndex(root_idx)
        # Expand the root one level after the model has had time to populate
        QTimer.singleShot(400, lambda: self.tree.expandToDepth(0))
        # Shared source folders mounted into the workspace.
        # The actual storage root on disk is hidden from the UI:
        #   ~/ViewShare/<room>/Shared/<visible-folder>/...
        # Users only see <visible-folder>/... in the explorer.
        self._shared_mounts: Dict[str, Dict[str, Any]] = {}
        # For non-hosts: optional local mirror target where received files are written.
        self._mirror_save_root: Optional[pathlib.Path] = None
        self._asked_save_path = False
        self._last_fs_event_at: Dict[str, float] = {}
        self._restart_watchers()

    def _restart_watchers(self):
        """Watch the internal workspace plus every host source folder."""
        try:
            if self.observer:
                self.observer.stop()
                self.observer.join(timeout=1.0)
        except Exception:
            pass
        self.observer = Observer()
        h = FsHandler(self._on_fs_event)
        watched = set()
        mount_roots = [meta.get("path") for meta in getattr(self, "_shared_mounts", {}).values() if meta.get("path")]
        roots = mount_roots if mount_roots else [self.shared_root]
        for root in roots:
            try:
                if root:
                    rp = pathlib.Path(root).resolve()
                    if rp.exists():
                        key = str(rp)
                        if key not in watched:
                            self.observer.schedule(h, key, recursive=True)
                            watched.add(key)
            except Exception:
                pass
        try:
            self.observer.start()
        except Exception as e:
            print(f"watcher start error: {e}")

    def _shared_rel_from_any_path(self, path: pathlib.Path) -> Optional[str]:
        """Map a path from the workspace or any host source folder into a workspace-relative path."""
        if not self.shared_root:
            return None
        try:
            p = pathlib.Path(path).resolve()
        except Exception:
            return None

        try:
            shared_root = self.shared_root.resolve()
            rel = p.relative_to(shared_root)
            return rel.as_posix()
        except Exception:
            pass

        for mount_name, meta in getattr(self, "_shared_mounts", {}).items():
            try:
                real_root = meta.get("path")
                prefix = (meta.get("workspace_prefix") or mount_name or "").strip("/")
                rr = pathlib.Path(real_root).resolve()
                rel = p.relative_to(rr)
                return pathlib.PurePosixPath(prefix, rel.as_posix()).as_posix() if prefix else rel.as_posix()
            except Exception:
                pass

        return None

    def _on_fs_event(self, kind, event):
        if not self.shared_root:
            return
        if time.time() < float(getattr(self, "_bulk_sync_until", 0.0)):
            return
        if (not self.is_host) and (self._commit_mode or (self.mesh and self.mesh.peer_id in self._restricted_peers)):
            return

        raw_path = getattr(event, "dest_path", None) if kind == "moved" else getattr(event, "src_path", None)
        if not raw_path:
            return

        try:
            src_path = pathlib.Path(raw_path)
        except Exception:
            return

        rel = self._shared_rel_from_any_path(src_path)
        if not rel:
            return

        if getattr(event, "is_directory", False):
            if kind in ("created", "moved") and self.mesh:
                try:
                    self.mesh.broadcast({"type": "fs_mkdir", "path": rel})
                except Exception:
                    pass
            return

        now = time.time()
        if now - float(self._last_fs_event_at.get(rel, 0.0)) < 0.20:
            return
        self._last_fs_event_at[rel] = now

        if now < float(self._net_write.get(rel, 0.0)):
            return

        shared_path = self.shared_root / rel

        if kind == "deleted":
            try:
                if shared_path.exists():
                    self._net_write[rel] = time.time() + 1.0
                    shared_path.unlink()
            except Exception:
                pass
            if self.store and rel in getattr(self.store, "_texts", {}):
                self.store._texts.pop(rel, None)
            if self.mesh:
                try:
                    self.mesh.broadcast({"type": "fs_del", "path": rel})
                except Exception:
                    pass
            return

        candidate = src_path if src_path.exists() else shared_path
        try:
            if not candidate.exists():
                return
            try:
                if candidate.stat().st_size > self._share_max_file_bytes:
                    return
            except Exception:
                return
            suffix = candidate.suffix.lower()
            name_low = candidate.name.lower()
            if suffix and suffix not in self._share_allowed_exts and name_low not in {"dockerfile", ".env", ".gitignore"}:
                return
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return

        try:
            ensure_dir(shared_path.parent)
            self._net_write[rel] = time.time() + 1.0
            shared_path.write_text(text, encoding="utf-8")
            self._refresh_tree_for_path(shared_path)
        except Exception as e:
            print(f"fs sync write error {rel}: {e}")
            return

        # Mirror back to the real project folder when one is mapped.
        self._write_to_real_path(rel, text)

        if self.store:
            self.store.set(rel, text)
        self._last_broadcast_text[rel] = text

        if rel == (self.current_rel or "").replace("\\", "/"):
            name = (self.name or "You").strip() or "You"
            r,g,b = avatar_color(name)
            self._apply_remote_text(text, name, f"#{r:02x}{g:02x}{b:02x}")

        if self.mesh:
            try:
                self.mesh.send_edit(rel, text)
            except Exception:
                pass

    # _sync_files_to and _send_file removed — see _send_all_files_to

    def _peer_can_share_files(self, peer_id: str) -> bool:
        if not peer_id:
            return False
        if peer_id == getattr(self, 'host_id', None):
            return True
        if self._commit_mode:
            return False
        return peer_id not in self._restricted_peers

    def _fs_full(self, peer, msg):
        """Receive a complete file from a peer. Write it to disk and seed the OT engine."""
        if not self.shared_root: return
        if not self._peer_can_share_files(peer):
            self._chat("System", "Blocked shared file from restricted participant.", system=True)
            return
        rel  = (msg.get("path", "") or "").replace("\\", "/")
        text = msg.get("text", "")
        if not rel: return

        out = self.shared_root / rel
        try:
            ensure_dir(out.parent)
            self._net_write[rel] = time.time() + 10
            out.write_text(text, encoding="utf-8")
            self._refresh_tree_for_path(out)
        except Exception as e:
            print(f"_fs_full write error {rel}: {e}")
            return

        self._queue_disk_write(rel, text)

        # Update the text store
        if self.store:
            self.store.set(rel, text)

        # Track received files for the one-time save-path prompt
        if not self.is_host:
            if not hasattr(self, "_received_files"):
                self._received_files = []
            self._received_files.append(rel)
            # Ask where to save once, after a short idle (all files arrive in a burst)
            if not self._asked_save_path:
                self._asked_save_path = True
                QTimer.singleShot(600, self._ask_save_path_once)

        # If this is the currently open file, refresh the editor
        if rel == self.current_rel:
            peer_name = self.mesh.peer_names.get(peer, peer[:8]) if self.mesh else (peer[:8] if peer else "Peer")
            r, g, b = avatar_color(peer_name)
            self._queue_remote_edit_apply(rel, text, peer_name, f"#{r:02x}{g:02x}{b:02x}")

    def _ask_save_path_once(self):
        """One-time prompt asking non-host where to mirror received files. Runs after the
        initial file burst has finished (600 ms debounce), so no re-entrant dialog issues."""
        if self.is_host:
            return
        answer = QMessageBox.question(
            self, "Save received files",
            "You are receiving shared files.\n\n"
            "Would you like to save them to a custom folder on your disk?\n"
            "(Otherwise they go to ~/ViewShare/<room>/Shared/ only)",
            QMessageBox.Yes | QMessageBox.No
        )
        if answer == QMessageBox.Yes:
            chosen = QFileDialog.getExistingDirectory(
                self, "Choose or create a folder to save project files")
            if chosen:
                self._mirror_save_root = pathlib.Path(chosen)
                # Write all files received so far to the chosen path
                for rel in getattr(self, "_received_files", []):
                    if self.store:
                        self._write_to_real_path(rel, self.store.get(rel))


    def _fs_mkdir(self, peer, msg):
        if not self.shared_root:
            return
        if not self._peer_can_share_files(peer):
            return
        path = msg.get("path")
        if not path:
            return
        out = self.shared_root / path
        try:
            ensure_dir(out)
            self._refresh_tree_for_path(out)
            self._mkdir_in_real_path(str(path))
        except Exception as e:
            print(f"_fs_mkdir error {path}: {e}")

    def _fs_del(self,peer,msg):
        if not self.shared_root: return
        if not self._peer_can_share_files(peer): return
        path=msg.get("path")
        if not path: return
        out=self.shared_root/path
        if out.exists() and out.is_file():
            try: self._net_write[str(path)]=time.time(); out.unlink()
            except Exception: pass

    def _toggle_peer_cams(self, show: bool):
        """Show/hide peer cameras. When hidden, show a compact name list instead."""
        self._show_peer_cams = show
        self._rebuild_cams()

    def _on_peer_cam_state(self, pid: str, enabled: bool):
        """When a peer turns their camera off, show their avatar tile."""
        t = self.tiles.get(pid)
        if t:
            if not enabled:
                t.show_avatar()
            # enabled=True: frames will arrive and auto-switch to video

    def _on_commit_mode_changed(self, enabled: bool, restricted: list):
        """Host broadcast that commit approval mode changed."""
        self._commit_mode = enabled
        self._restricted_peers = set(restricted)
        self._update_commit_submit_visibility()
        can_share = self.is_host or (self.mesh and (not self._commit_mode) and self.mesh.peer_id not in self._restricted_peers)
        self.share_btn.setEnabled(bool(can_share))
        self.remove_share_btn.setEnabled(bool(can_share))
        needs_commit = bool((not self.is_host) and self.mesh and (self._commit_mode or (self.mesh.peer_id in self._restricted_peers)))
        if not can_share:
            self.share_btn.setToolTip("Restricted participants cannot share folders. Use Submit Commit instead.")
            self.remove_share_btn.setToolTip("Restricted participants cannot manage shared folders.")
        else:
            self.share_btn.setToolTip("")
            self.remove_share_btn.setToolTip("")
        self._set_typing_status("Meeting settings changed")
        self._typing_status_clear.start(2500)
        if needs_commit:
            self._chat("System", "Meeting settings changed: you must now use Submit Commit and cannot share folders.", system=True)
        else:
            self._chat("System", f"Meeting settings changed: commit approval {'enabled' if enabled else 'disabled'}.", system=True)

    def _on_commit_request(self, peer_id: str, commit_id: str, rel: str, text: str, old_text: str):
        """Host receives a commit request from a peer — show approval UI."""
        if not self.is_host:
            return
        self._add_commit_notification(commit_id, peer_id, rel, text, old_text)

    def _select_peer(self, pid: str):
        """Select a peer tile (for kick, etc)."""
        if pid == "__local__":
            return
        self._selected_peer = pid if self._selected_peer != pid else None
        self._rebuild_cams()

    def _kick(self):
        if not self.is_host or not self.mesh:
            return
        pid = self._selected_peer
        if not pid or pid == "__local__":
            QMessageBox.information(self, "Kick", "Click a participant tile to select them first.")
            return
        name = self.participants.get(pid, pid[:10])
        reply = QMessageBox.question(self, "Kick participant",
                                     f"Remove {name} from the meeting?",
                                     QMessageBox.Yes | QMessageBox.No)
        if reply == QMessageBox.Yes:
            asyncio.create_task(self.mesh.kick(pid))
            self._selected_peer = None

    def _toggle_commit_mode(self, checked: bool):
        self._commit_mode = checked
        self._on_commit_mode_changed(self._commit_mode, list(self._restricted_peers))
        if self.mesh:
            self.mesh.broadcast({"type": "commit_mode", "enabled": checked,
                                 "restricted": list(self._restricted_peers)})

    def _open_settings(self):
        """Meeting settings dialog — host only. Controls per-peer edit permissions."""
        if not self.is_host: return
        dlg = MeetingSettingsDialog(self, self.participants, self._restricted_peers, self._commit_mode)
        if dlg.exec() == QDialog.Accepted:
            self._commit_mode = dlg.global_commit
            self._restricted_peers = dlg.restricted_peers
            self._on_commit_mode_changed(self._commit_mode, list(self._restricted_peers))
            if self.mesh:
                self.mesh.broadcast({
                    "type": "commit_mode",
                    "enabled": self._commit_mode,
                    "restricted": list(self._restricted_peers),
                })

    def _add_commit_notification(self, commit_id: str, peer_id: str, rel: str, text: str, old_text: str = ""):
        """Add a pending commit card to the right panel (host only)."""
        name = self.participants.get(peer_id, peer_id[:10])
        card = QFrame()
        card.setObjectName("CommitCard")
        card.setStyleSheet(
            "QFrame#CommitCard{background:#1a2332;border:1px solid #1f6feb;border-radius:6px;}"
        )
        cl = QVBoxLayout(card); cl.setContentsMargins(8, 6, 8, 6); cl.setSpacing(4)
        display_rel = f"[Create folder] {self._decode_mkdir_commit_rel(rel)}" if self._is_mkdir_commit_rel(rel) else rel
        info = QLabel(f"<b style='color:#58a6ff;'>{name}</b> → <span style='color:#e3b341;'>{display_rel}</span>")
        info.setWordWrap(True); info.setStyleSheet("font-size:10px;")
        cl.addWidget(info)
        brow = QWidget(); brl = QHBoxLayout(brow); brl.setContentsMargins(0,0,0,0); brl.setSpacing(4)
        diff_btn   = QPushButton("🔍 Diff");    diff_btn.setFixedHeight(22)
        accept_btn = QPushButton("✓");          accept_btn.setObjectName("Green"); accept_btn.setFixedHeight(22); accept_btn.setFixedWidth(28)
        reject_btn = QPushButton("✗");          reject_btn.setObjectName("Danger"); reject_btn.setFixedHeight(22); reject_btn.setFixedWidth(28)
        brl.addWidget(diff_btn,1); brl.addWidget(accept_btn); brl.addWidget(reject_btn)
        cl.addWidget(brow)

        diff_btn.clicked.connect(lambda: self._show_diff_dialog(name, rel, old_text, text) if not self._is_mkdir_commit_rel(rel) else QMessageBox.information(self, 'Folder create request', f'Create folder: {self._decode_mkdir_commit_rel(rel)}'))
        accept_btn.clicked.connect(lambda: self._resolve_commit(commit_id, True, card))
        reject_btn.clicked.connect(lambda: self._resolve_commit(commit_id, False, card))

        count = self._commit_layout.count()
        self._commit_layout.insertWidget(count - 1, card)
        self._pending_commits[commit_id] = {
            "peer": peer_id, "rel": rel, "text": text, "old_text": old_text, "card": card
        }
        # Switch to right panel so host sees the notification immediately
        self.tabs.parentWidget().parentWidget()  # just ensure visible

    def _show_diff_dialog(self, author: str, rel: str, old_text: str, new_text: str):
        """Open a modal diff viewer showing old vs new file side by side with coloured lines."""
        import difflib
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Diff — {rel}  (by {author})")
        dlg.resize(1100, 680)
        dlg.setStyleSheet("""
            QDialog { background:#0d1117; color:#c9d1d9; }
            QTextEdit { background:#0d1117; border:none;
                        font-family:Consolas,'JetBrains Mono',monospace; font-size:11px; }
            QPushButton { background:#21262d; color:#c9d1d9; border:1px solid #30363d;
                          border-radius:6px; padding:5px 14px; font-weight:600; }
            QPushButton:hover { background:#30363d; }
            QLabel { color:#484f58; font-size:10px; font-weight:700; letter-spacing:1px; }
        """)
        vl = QVBoxLayout(dlg); vl.setContentsMargins(12,12,12,12); vl.setSpacing(8)

        hdr = QWidget(); hl2 = QHBoxLayout(hdr); hl2.setContentsMargins(0,0,0,0)
        hl2.addWidget(QLabel("BEFORE  (current on disk)"), 1)
        hl2.addWidget(QLabel("AFTER  (proposed changes)"), 1)
        vl.addWidget(hdr)

        spl = QSplitter(Qt.Horizontal)
        old_view = QTextEdit(); old_view.setReadOnly(True)
        new_view = QTextEdit(); new_view.setReadOnly(True)

        old_lines = old_text.splitlines()
        new_lines = new_text.splitlines()
        opcodes = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes()

        old_html = []; new_html = []
        for tag, i1, i2, j1, j2 in opcodes:
            if tag == "equal":
                for ln in old_lines[i1:i2]:
                    old_html.append(f'<div style="color:#8b949e;white-space:pre;">{_he(ln)}</div>')
                for ln in new_lines[j1:j2]:
                    new_html.append(f'<div style="color:#8b949e;white-space:pre;">{_he(ln)}</div>')
            elif tag in ("replace", "delete"):
                for ln in old_lines[i1:i2]:
                    old_html.append(f'<div style="background:#3d1c1c;color:#f85149;white-space:pre;">- {_he(ln)}</div>')
                if tag == "replace":
                    for ln in new_lines[j1:j2]:
                        new_html.append(f'<div style="background:#0f2d1a;color:#3fb950;white-space:pre;">+ {_he(ln)}</div>')
                else:
                    for _ in range(i2-i1):
                        new_html.append('<div style="color:#21262d;white-space:pre;">&nbsp;</div>')
            elif tag == "insert":
                for _ in range(j2-j1):
                    old_html.append('<div style="color:#21262d;white-space:pre;">&nbsp;</div>')
                for ln in new_lines[j1:j2]:
                    new_html.append(f'<div style="background:#0f2d1a;color:#3fb950;white-space:pre;">+ {_he(ln)}</div>')

        old_view.setHtml("<html><body style='margin:0;padding:4px;'>" + "".join(old_html) + "</body></html>")
        new_view.setHtml("<html><body style='margin:0;padding:4px;'>" + "".join(new_html) + "</body></html>")

        # Sync scrollbars
        old_view.verticalScrollBar().valueChanged.connect(new_view.verticalScrollBar().setValue)
        new_view.verticalScrollBar().valueChanged.connect(old_view.verticalScrollBar().setValue)

        spl.addWidget(old_view); spl.addWidget(new_view)
        vl.addWidget(spl, 1)

        close_btn = QPushButton("Close"); close_btn.setFixedHeight(32); close_btn.clicked.connect(dlg.accept)
        vl.addWidget(close_btn, 0, Qt.AlignRight)
        dlg.exec()

    def _resolve_commit(self, commit_id: str, accepted: bool, card: QFrame):
        info = self._pending_commits.pop(commit_id, None)
        if not info: return
        try: card.deleteLater()
        except Exception: pass
        if not self.mesh: return
        peer_id = info["peer"]
        payload = {
            "type": "commit_response",
            "commit_id": commit_id,
            "accepted": accepted,
            "file": info["rel"],
            "text": info["text"] if accepted else "",
        }
        self.mesh._schedule_ws_send(
            {**payload, "peerId": peer_id, "token": self.mesh.token})
        if accepted:
            if self._is_mkdir_commit_rel(info["rel"]):
                mkdir_rel = self._decode_mkdir_commit_rel(info["rel"])
                try:
                    if self.shared_root:
                        out = self.shared_root / mkdir_rel
                        ensure_dir(out)
                        self._refresh_tree_for_path(out)
                    self._mkdir_in_real_path(mkdir_rel)
                    if self.mesh:
                        self.mesh.broadcast({"type": "fs_mkdir", "path": mkdir_rel})
                except Exception as e:
                    self._chat("System", f"Folder create accept error: {mkdir_rel} — {e}", system=True)
                self._chat("System", f"✓ Commit accepted: create folder {mkdir_rel}", system=True)
            else:
                self._on_remote_edit(peer_id, info["rel"], info["text"])
                self._chat("System", f"✓ Commit accepted: {info['rel']}", system=True)
        else:
            rej_rel = self._decode_mkdir_commit_rel(info['rel']) if self._is_mkdir_commit_rel(info['rel']) else info['rel']
            self._chat("System", f"✗ Commit rejected: {rej_rel}", system=True)

    def _on_commit_response(self, accepted: bool, commit_id: str, rel: str, text: str):
        """Non-host receives the host's decision on a commit request."""
        # Reset the submit button regardless of outcome
        self.commit_submit_btn.setEnabled(True)
        self.commit_submit_btn.setText("📤  Submit Commit")
        self._pending_my_commits.pop(commit_id, None)
        ai_revert_info = self._pending_ai_commit_reverts.pop(commit_id, None)

        if accepted:
            if self._is_mkdir_commit_rel(rel):
                mkdir_rel = self._decode_mkdir_commit_rel(rel)
                try:
                    if self.shared_root:
                        out = self.shared_root / mkdir_rel
                        ensure_dir(out)
                        self._refresh_tree_for_path(out)
                    self._mkdir_in_real_path(mkdir_rel)
                except Exception as e:
                    print(f"commit mkdir error: {e}")
                self._chat("System", f"✓ Your commit was accepted: create folder {mkdir_rel}", system=True)
            else:
                if self.store and rel:
                    self.store.set(rel, text)
                if self.shared_root and rel:
                    try:
                        out = self.shared_root / rel
                        ensure_dir(out.parent)
                        self._net_write[rel] = time.time() + 5
                        out.write_text(text, encoding="utf-8")
                        self._write_to_real_path(rel, text)
                    except Exception as e:
                        print(f"commit write error: {e}")
                if rel == self.current_rel and self.store:
                    self._apply_remote_text(text, "Host (approved)", "#3fb950")
                if ai_revert_info:
                    self._push_ai_revert_state(rel, ai_revert_info.get("old_text", ""), text, ai_revert_info.get("existed_before", True))
                self._chat("System", f"✓ Your commit was accepted: {rel}", system=True)
        else:
            rej_rel = self._decode_mkdir_commit_rel(rel) if self._is_mkdir_commit_rel(rel) else rel
            self._chat("System", f"✗ Your commit was rejected: {rej_rel} — your local edits are still here, revise and resubmit.", system=True)
        self._update_ai_revert_buttons()

    def _on_host_changed(self, new_host_pid: str, new_host_name: str):
        """Called when the server confirms a host transfer."""
        old_host = self.host_id
        self.host_id = new_host_pid
        # Clear host status from whoever held it before
        if self.self_pid == old_host and self.self_pid != new_host_pid:
            self.is_host = False
            self.host_badge.setText("")
            self.kick_btn.setEnabled(False)
            self.settings_btn.setEnabled(False)
        if self.self_pid == new_host_pid:
            self.is_host = True
            self.host_badge.setText("⬡  HOST")
            self.kick_btn.setEnabled(True)
            self.settings_btn.setEnabled(True)
            self._chat("System", "You are now the host.", system=True)
        else:
            display = new_host_name or self.participants.get(new_host_pid, new_host_pid[:12])
            self._chat("System", f"{display} is now the host.", system=True)
        # Update host info label
        self.host_info.setText(
            f"Host: {new_host_pid[:14]}…" if len(new_host_pid) > 16 else f"Host: {new_host_pid}"
        )
        self._refresh_password_visibility(False)
        # Refresh tile labels so ⬡ badge moves to new host and clears from old
        for pid, name in self.participants.items():
            display = name + (" ⬡" if pid == new_host_pid else "")
            if pid in self.tiles:
                self.tiles[pid].set_title(display)

    def _on_meeting_ended(self):
        """Called when the host ended the meeting for everyone."""
        QMessageBox.information(self, "Meeting ended", "The host has ended this meeting.")
        self.close()

    def _host_leave_dialog(self) -> bool:
        """Show dialog asking host what to do before leaving.
        Returns True if the host confirmed leaving, False to cancel."""
        if not self.is_host or not self.mesh:
            return True  # not host — just leave normally

        # Build list of other participants
        others = {pid: name for pid, name in self.participants.items() if pid != "__local__"}

        if not others:
            # No one else — just close
            return True

        dlg = QDialog(self)
        dlg.setWindowTitle("Leave Meeting")
        dlg.resize(420, 260)
        dlg.setStyleSheet("""
            QDialog { background:#0d1117; color:#c9d1d9; }
            QLabel  { color:#c9d1d9; }
            QComboBox { background:#161b22; border:1px solid #30363d; border-radius:6px;
                        padding:5px 10px; color:#c9d1d9; }
            QPushButton { background:#21262d; color:#c9d1d9; border:1px solid #30363d;
                          border-radius:6px; padding:6px 16px; font-weight:600; }
            QPushButton:hover { background:#30363d; border-color:#58a6ff; }
            QPushButton#Accent { background:#1f6feb; border:none; color:#fff; }
            QPushButton#Accent:hover { background:#388bfd; }
            QPushButton#Danger { background:#1a0a0a; border:1px solid #6e2929; color:#f85149; }
            QPushButton#Danger:hover { background:#2d1010; border-color:#f85149; }
        """)

        vl = QVBoxLayout(dlg); vl.setContentsMargins(20, 20, 20, 20); vl.setSpacing(14)
        vl.addWidget(QLabel("You are the host. What would you like to do?"))

        # Option A: transfer host
        cohost_row = QWidget(); cr = QHBoxLayout(cohost_row); cr.setContentsMargins(0,0,0,0); cr.setSpacing(8)
        combo = QComboBox()
        for pid, name in others.items():
            combo.addItem(name, pid)
        promote_btn = QPushButton("Transfer host & Leave"); promote_btn.setObjectName("Accent")
        cr.addWidget(combo, 1); cr.addWidget(promote_btn)
        vl.addWidget(QLabel("Assign a co-host before leaving:"))
        vl.addWidget(cohost_row)

        # Option B: end for everyone
        end_btn = QPushButton("End meeting for everyone"); end_btn.setObjectName("Danger")
        vl.addWidget(end_btn)

        # Option C: cancel
        cancel_btn = QPushButton("Cancel (stay in meeting)")
        vl.addWidget(cancel_btn)

        result = {"action": None}

        def do_promote():
            result["action"] = "transfer"
            result["pid"] = combo.currentData()
            dlg.accept()

        def do_end():
            result["action"] = "end"
            dlg.accept()

        def do_cancel():
            result["action"] = "cancel"
            dlg.reject()

        promote_btn.clicked.connect(do_promote)
        end_btn.clicked.connect(do_end)
        cancel_btn.clicked.connect(do_cancel)

        dlg.exec()

        if result["action"] == "cancel" or result["action"] is None:
            return False  # Don't leave

        if result["action"] == "transfer":
            new_host_pid = result.get("pid")
            if new_host_pid and self.mesh:
                self.mesh._schedule_ws_send({
                    "type": "transfer_host",
                    "peerId": new_host_pid,
                    "token": self.mesh.token,
                })
            return True

        if result["action"] == "end":
            if self.mesh:
                self.mesh._schedule_ws_send({
                    "type": "end_meeting",
                    "token": self.mesh.token,
                })
            return True

        return True

    def closeEvent(self, ev):
        if self.is_host and self.mesh and self.participants:
            # Check if there are other peers besides __local__
            others = {pid for pid in self.participants if pid != "__local__"}
            if others:
                if not self._host_leave_dialog():
                    ev.ignore()
                    return
        if self.observer:
            try: self.observer.stop()
            except Exception: pass
        if self.mesh: asyncio.create_task(self.mesh.stop())
        ev.accept()

        if self.mesh: asyncio.create_task(self.mesh.stop())
        ev.accept()
