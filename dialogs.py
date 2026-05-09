from .shared import *
from .shared import _generate_meeting_password
from .editor import AvatarLabel


class LobbyWindow(QMainWindow):
    """
    First window shown to the user.

    Responsibilities:
    - lets the user sign in or register through the signaling server
    - lets an authenticated user create or join a meeting
    - manages the meeting password field
    - shows a local camera preview before entering the meeting
    - emits start_meeting when the main meeting window should open
    """

    # Signal emitted when the user creates/joins a meeting.
    # Arguments:
    #   ws URL, room ID, display name, meeting password, auth token, create-mode flag
    start_meeting = Signal(str, str, str, str, str, bool)

    def __init__(self):
        super().__init__()

        # Basic window setup.
        self.setWindowTitle("ViewShare")
        self.resize(860, 640)

        # Authentication state returned by the server after login/register.
        self.token = ""
        self.username = ""

        # Camera preview state.
        # _cap stores the OpenCV camera object, and _ct refreshes the preview.
        self._cap = None
        self._ct = QTimer()
        self._ct.timeout.connect(self._cam_tick)

        # Root layout: left branding panel + right form/tabs panel.
        root = QWidget()
        rl = QHBoxLayout(root)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)
        rl.addWidget(self._brand())
        rl.addWidget(self._form(), 1)

        self.setCentralWidget(root)

        # Try to open the camera after the UI is ready.
        self._try_cam()

    def _brand(self):
        """
        Build the left-side branding panel.

        This panel contains:
        - project name
        - feature highlights
        - live camera preview
        """
        f = QFrame()
        f.setFixedWidth(300)
        f.setStyleSheet("QFrame{background:#090d14;border-right:1px solid #21262d;}")

        l = QVBoxLayout(f)
        l.setContentsMargins(32, 44, 32, 32)
        l.setSpacing(14)

        # Product logo/title.
        logo = QLabel("⬡ VIEWSHARE")
        logo.setStyleSheet("font-size:20px;font-weight:800;letter-spacing:3px;color:#388bfd;")
        l.addWidget(logo)

        tag = QLabel("Collaborative Cloud IDE")
        tag.setStyleSheet("color:#30363d;font-size:12px;letter-spacing:1px;")
        l.addWidget(tag)
        l.addSpacing(28)

        # Static marketing/feature rows shown in the lobby.
        for ic, tt, dd in [
            ("◈", "Real-time OT editing", "Every keystroke synced, zero conflict"),
            ("⬡", "AI Code Agent", "Fix, explain, refactor with Claude"),
            ("◉", "Live Camera", "Square tiles; double-click to pop out"),
            ("⬟", "Delta persistence", "Op-log only — replay any past session"),
        ]:
            row = QWidget()
            rl2 = QHBoxLayout(row)
            rl2.setContentsMargins(0, 0, 0, 0)
            rl2.setSpacing(10)

            # Icon column.
            rl2.addWidget(QLabel(ic).also(
                lambda x: x.setStyleSheet("color:#388bfd;font-size:16px;") or x.setFixedWidth(22)
            ))

            # Text column: feature title + short description.
            tw = QWidget()
            tl = QVBoxLayout(tw)
            tl.setContentsMargins(0, 0, 0, 0)
            tl.setSpacing(0)
            tl.addWidget(QLabel(tt).also(
                lambda x: x.setStyleSheet("color:#c9d1d9;font-weight:700;font-size:12px;")
            ))
            tl.addWidget(QLabel(dd).also(
                lambda x: (x.setStyleSheet("color:#484f58;font-size:10px;"), x.setWordWrap(True))
            ))

            rl2.addWidget(tw, 1)
            l.addWidget(row)

        l.addStretch(1)

        # Camera preview placeholder. If camera opens successfully, _cam_tick replaces it with frames.
        self._cam_prev = QLabel("Camera preview")
        self._cam_prev.setFixedSize(236, 180)
        self._cam_prev.setAlignment(Qt.AlignCenter)
        self._cam_prev.setStyleSheet(
            "background:#0d1117;border:1px solid #21262d;border-radius:8px;"
            "color:#484f58;font-size:10px;"
        )
        l.addWidget(self._cam_prev)

        l.addWidget(QLabel("Your camera preview").also(
            lambda x: (x.setStyleSheet("color:#30363d;font-size:10px;"), x.setAlignment(Qt.AlignCenter))
        ))
        return f

    def _form(self):
        """
        Build the right-side tab layout.

        Tabs:
        - Sign In
        - Register
        - Meeting, disabled until authentication succeeds
        """
        f = QWidget()
        l = QVBoxLayout(f)
        l.setContentsMargins(36, 36, 36, 36)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._login_tab(), "Sign In")
        self.tabs.addTab(self._reg_tab(), "Register")

        self._meet_tab = self._meeting_tab()
        self.tabs.addTab(self._meet_tab, "Meeting")
        self.tabs.setTabEnabled(2, False)

        l.addWidget(self.tabs, 1)
        return f

    def _fld(self, ph, pw=False):
        """
        Create a standard input field.

        ph = placeholder text.
        pw = True means password mode, so typed characters are hidden.
        """
        f = QLineEdit()
        f.setPlaceholderText(ph)
        if pw:
            f.setEchoMode(QLineEdit.Password)
        return f

    def _sec(self, t):
        """Create a small section label used above form fields."""
        l = QLabel(t)
        l.setStyleSheet("color:#484f58;font-size:10px;font-weight:700;letter-spacing:1px;")
        return l

    def _login_tab(self):
        """Build the sign-in tab and wire the sign-in button to _do_login."""
        w = QWidget()
        l = QVBoxLayout(w)
        l.setSpacing(8)
        l.setContentsMargins(0, 16, 0, 0)

        l.addWidget(QLabel("Welcome back").also(
            lambda x: x.setStyleSheet("font-size:18px;font-weight:800;color:#e6edf3;")
        ))
        l.addWidget(QLabel("Sign in to collaborate").also(
            lambda x: x.setStyleSheet("color:#484f58;margin-bottom:12px;")
        ))

        # Signaling server URL. The server handles login/register and meeting signaling.
        l.addWidget(self._sec("SIGNALING SERVER"))
        self._ws = QLineEdit()
        self._ws.setText("wss://127.0.0.1:8443/ws")
        self._ws.setPlaceholderText("wss://server:8443/ws  or  ws://127.0.0.1:8080/ws")
        l.addWidget(self._ws)

        # Shows whether the local ViewShare CA/certificate is trusted/available.
        self._ca_status = QLabel(describe_ca_status())
        self._ca_status.setWordWrap(True)
        self._ca_status.setStyleSheet("color:#8b949e;font-size:10px;")
        l.addWidget(self._ca_status)

        l.addWidget(self._sec("USERNAME"))
        self._lu = self._fld("Username")
        l.addWidget(self._lu)

        l.addWidget(self._sec("PASSWORD"))
        self._lp = self._fld("Password", pw=True)
        l.addWidget(self._lp)

        l.addSpacing(6)

        self._lbtn = QPushButton("Sign In")
        self._lbtn.setObjectName("Accent")
        self._lbtn.setFixedHeight(40)
        l.addWidget(self._lbtn)

        self._lstatus = QLabel("")
        self._lstatus.setWordWrap(True)
        l.addWidget(self._lstatus)
        l.addStretch(1)

        # Run login asynchronously so the GUI does not freeze during network I/O.
        self._lbtn.clicked.connect(lambda: asyncio.create_task(self._do_login()))
        self._lp.returnPressed.connect(self._lbtn.click)
        return w

    def _reg_tab(self):
        """Build the registration tab and wire the create-account button."""
        w = QWidget()
        l = QVBoxLayout(w)
        l.setSpacing(8)
        l.setContentsMargins(0, 16, 0, 0)

        l.addWidget(QLabel("Create account").also(
            lambda x: x.setStyleSheet("font-size:18px;font-weight:800;color:#e6edf3;")
        ))
        l.addWidget(QLabel("Join ViewShare").also(
            lambda x: x.setStyleSheet("color:#484f58;margin-bottom:12px;")
        ))

        l.addWidget(self._sec("USERNAME"))
        self._ru = self._fld("3–24 chars")
        l.addWidget(self._ru)

        l.addWidget(self._sec("PASSWORD"))
        self._rp = self._fld("Min 4 chars", pw=True)
        l.addWidget(self._rp)

        l.addWidget(self._sec("CONFIRM"))
        self._rp2 = self._fld("Repeat", pw=True)
        l.addWidget(self._rp2)

        l.addSpacing(6)

        self._rbtn = QPushButton("Create Account")
        self._rbtn.setObjectName("Accent")
        self._rbtn.setFixedHeight(40)
        l.addWidget(self._rbtn)

        self._rstatus = QLabel("")
        self._rstatus.setWordWrap(True)
        l.addWidget(self._rstatus)
        l.addStretch(1)

        self._rbtn.clicked.connect(lambda: asyncio.create_task(self._do_register()))
        return w

    def _meeting_tab(self):
        """
        Build the meeting tab.

        The meeting tab is enabled only after successful authentication.
        It lets the user:
        - set display name
        - enter or auto-generate meeting ID
        - enter/show/copy/generate meeting password
        - create or join a meeting
        """
        w = QWidget()
        l = QVBoxLayout(w)
        l.setSpacing(8)
        l.setContentsMargins(0, 16, 0, 0)

        self._greet = QLabel("Ready to collaborate")
        self._greet.setStyleSheet("font-size:18px;font-weight:800;color:#e6edf3;")
        l.addWidget(self._greet)

        l.addWidget(QLabel("Create or join a meeting").also(
            lambda x: x.setStyleSheet("color:#484f58;margin-bottom:12px;")
        ))

        l.addWidget(self._sec("DISPLAY NAME"))
        self._dn = self._fld("Your name")
        l.addWidget(self._dn)

        l.addWidget(self._sec("MEETING ID (blank = auto)"))
        self._room = self._fld("e.g. team-sprint-42")
        l.addWidget(self._room)

        # Meeting password controls are grouped in a row:
        # input field + show/hide + copy + generate.
        l.addWidget(self._sec("MEETING PASSWORD"))
        mpw_row = QWidget()
        mpw_l = QHBoxLayout(mpw_row)
        mpw_l.setContentsMargins(0, 0, 0, 0)
        mpw_l.setSpacing(8)

        self._mpw = self._fld("Leave blank to auto-generate a secure password", pw=True)

        self._show_mpw_btn = QToolButton()
        self._show_mpw_btn.setText("Show")
        self._show_mpw_btn.setCheckable(True)
        self._show_mpw_btn.setFixedHeight(36)

        self._copy_mpw_btn = QPushButton("Copy")
        self._copy_mpw_btn.setFixedHeight(36)

        self._gen_mpw_btn = QPushButton("Generate")
        self._gen_mpw_btn.setFixedHeight(36)

        mpw_l.addWidget(self._mpw, 1)
        mpw_l.addWidget(self._show_mpw_btn)
        mpw_l.addWidget(self._copy_mpw_btn)
        mpw_l.addWidget(self._gen_mpw_btn)
        l.addWidget(mpw_row)

        # Toggle password visibility.
        self._show_mpw_btn.toggled.connect(
            lambda on: (
                self._mpw.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password),
                self._show_mpw_btn.setText("Hide" if on else "Show"),
            )
        )

        # Copy or generate the lobby password.
        self._copy_mpw_btn.clicked.connect(self._copy_lobby_password)
        self._gen_mpw_btn.clicked.connect(lambda: self._mpw.setText(_generate_meeting_password()))

        l.addWidget(QLabel("Only the host can view the meeting password after the meeting starts.").also(
            lambda x: x.setStyleSheet("color:#8b949e;font-size:11px;")
        ))

        l.addSpacing(6)

        # Create/join action buttons.
        brow = QWidget()
        brl = QHBoxLayout(brow)
        brl.setContentsMargins(0, 0, 0, 0)
        brl.setSpacing(8)

        self._cbtn = QPushButton("⬡  Create")
        self._cbtn.setObjectName("Accent")
        self._cbtn.setFixedHeight(40)

        self._jbtn = QPushButton("◉  Join")
        self._jbtn.setObjectName("Green")
        self._jbtn.setFixedHeight(40)

        brl.addWidget(self._cbtn, 1)
        brl.addWidget(self._jbtn, 1)
        l.addWidget(brow)
        l.addStretch(1)

        self._cbtn.clicked.connect(lambda: self._emit(True))
        self._jbtn.clicked.connect(lambda: self._emit(False))
        return w

    def _copy_lobby_password(self):
        """Copy the typed/generated meeting password into the system clipboard."""
        pwd = self._mpw.text()
        if not pwd:
            QMessageBox.information(self, "Copy Meeting Password", "There is no meeting password to copy yet.")
            return

        QApplication.clipboard().setText(pwd)
        QMessageBox.information(self, "Copy Meeting Password", "Meeting password copied.")

    def _try_cam(self):
        """
        Try to open the default webcam for the lobby preview.

        On Windows, DirectShow is tried before MSMF because it is often more stable.
        Failure is ignored because camera preview is optional.
        """
        try:
            backends = [cv2.CAP_DSHOW, cv2.CAP_MSMF] if os.name == "nt" else [None]
            self._cap = None

            for backend in backends:
                cap = cv2.VideoCapture(0, backend) if backend is not None else cv2.VideoCapture(0)

                # Accept this backend only if it opens and returns a real frame.
                if cap and cap.isOpened():
                    ok, _ = cap.read()
                    if ok:
                        self._cap = cap
                        break

                # Release failed camera attempts.
                try:
                    cap.release()
                except Exception:
                    pass

            # 66 ms is roughly 15 FPS.
            if self._cap and self._cap.isOpened():
                self._ct.start(66)
        except Exception:
            pass

    def _cam_tick(self):
        """Read one webcam frame and display it in the preview label."""
        if not self._cap or not self._cap.isOpened():
            return

        ok, fr = self._cap.read()
        if not ok:
            return

        # Mirror the camera, convert BGR -> RGB, crop to a square, then display.
        fr = cv2.cvtColor(cv2.flip(fr, 1), cv2.COLOR_BGR2RGB)
        h, w, _ = fr.shape
        side = min(w, h)
        ox, oy = (w - side) // 2, (h - side) // 2
        sq = fr[oy:oy + side, ox:ox + side]

        img = QImage(sq.tobytes(), side, side, QImage.Format_RGB888)
        p = self._cam_prev
        pix = QPixmap.fromImage(img).scaled(
            p.width(),
            p.height(),
            Qt.KeepAspectRatioByExpanding,
            Qt.SmoothTransformation,
        )
        p.setPixmap(pix)

    async def _ws_req(self, payload):
        """
        Send one authentication request to the signaling server.

        Used for:
        - login
        - register

        The method opens a temporary WebSocket connection, sends the payload,
        waits for auth_ok/auth_error, then closes the connection.
        """
        url = normalize_ws_url(self._ws.text())
        self._ws.setText(url)

        if not url:
            return {"type": "auth_error", "message": "Missing WS URL"}

        try:
            async with ClientSession() as s:
                ws = await s.ws_connect(url, ssl=ssl_context_for_url(url))

                # Some servers send a greeting first. Try to consume it, but do not require it.
                try:
                    await ws.receive(timeout=3)
                except Exception:
                    pass

                await ws.send_str(json.dumps(payload))

                # Wait until the server returns an authentication result.
                while True:
                    m = await ws.receive(timeout=8)
                    if m.type != WSMsgType.TEXT:
                        continue

                    d = json.loads(m.data)
                    if d.get("type") in ("auth_ok", "auth_error"):
                        await ws.close()
                        return d
        except Exception as e:
            return {"type": "auth_error", "message": format_ws_connect_error(url, e)}

    async def _do_login(self):
        """Validate login fields, ask the server to authenticate, and update the UI."""
        u, p = self._lu.text().strip(), self._lp.text()

        if not u or not p:
            self._lstatus.setText("Fill all fields.")
            return

        self._lbtn.setEnabled(False)
        self._lstatus.setText("Signing in…")

        r = await self._ws_req({"type": "login", "username": u, "password": p})

        self._lbtn.setEnabled(True)

        if r.get("type") == "auth_ok":
            self._set_authed(r.get("username", u), r.get("token", ""))
            self._lstatus.setStyleSheet("color:#3fb950;")
            self._lstatus.setText("✓ Signed in")
        else:
            self._lstatus.setStyleSheet("color:#f85149;")
            self._lstatus.setText(r.get("message", "Failed"))

    async def _do_register(self):
        """Validate registration fields, create an account, and authenticate the user."""
        u, p1, p2 = self._ru.text().strip(), self._rp.text(), self._rp2.text()

        # Client-side validation before contacting the server.
        if not u or not p1:
            self._rstatus.setText("Fill all fields.")
            return

        if len(u) < 3 or len(u) > 24:
            self._rstatus.setStyleSheet("color:#f85149;")
            self._rstatus.setText("Username must be 3–24 characters.")
            return

        if len(p1) < 4:
            self._rstatus.setStyleSheet("color:#f85149;")
            self._rstatus.setText("Password must be at least 4 characters.")
            return

        if p1 != p2:
            self._rstatus.setText("Passwords don't match.")
            return

        self._rbtn.setEnabled(False)
        self._rstatus.setText("Creating…")

        r = await self._ws_req({"type": "register", "username": u, "password": p1})

        self._rbtn.setEnabled(True)

        if r.get("type") == "auth_ok":
            self._set_authed(r.get("username", u), r.get("token", ""))
            self._rstatus.setStyleSheet("color:#3fb950;")
            self._rstatus.setText("✓ Account created")
        else:
            self._rstatus.setStyleSheet("color:#f85149;")
            self._rstatus.setText(r.get("message", "Failed"))

    def _set_authed(self, username, token):
        """
        Store successful authentication state and enable the Meeting tab.
        """
        self.username = username
        self.token = token

        # Default the display name to the authenticated username.
        self._dn.setText(username)
        self._greet.setText(f"Hello, {username} 👋")

        self.tabs.setTabEnabled(2, True)
        self.tabs.setCurrentIndex(2)

    def _emit(self, create):
        """
        Validate meeting details and emit start_meeting.

        create=True  -> user is hosting/creating a new meeting
        create=False -> user is joining an existing meeting
        """
        ws = normalize_ws_url(self._ws.text())
        self._ws.setText(ws)

        room = self._room.text().strip()
        dn = self._dn.text().strip() or self.username or "User"
        mpw = self._mpw.text()

        # The user must authenticate before entering any meeting.
        if not self.token:
            QMessageBox.warning(self, "Not signed in", "Sign in first.")
            return

        if not ws:
            QMessageBox.warning(self, "Missing", "Enter WS URL.")
            return

        # Warn the user if they use plaintext ws:// for a non-local server.
        # Localhost is allowed because it is usually used for development.
        if ws.startswith("ws://") and not ws.startswith("ws://127.") and not ws.startswith("ws://localhost"):
            reply = QMessageBox.warning(
                self,
                "⚠  Insecure connection",
                "You are connecting over ws:// (unencrypted WebSocket).\n\n"
                "The signaling server will receive your session token and SDP in plaintext.\n"
                "Use wss:// (TLS) for any non-localhost server.\n"
                "For local/private servers, generate ViewShare CA certificates and use wss://.\n\n"
                "Continue anyway?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        # Joining requires an explicit room ID.
        if not create and not room:
            QMessageBox.warning(self, "Required", "Enter a Meeting ID.")
            return

        # Creating can auto-generate a secure meeting password.
        if create and not mpw.strip():
            mpw = _generate_meeting_password()
            self._mpw.setText(mpw)
            QMessageBox.information(
                self,
                "Meeting password generated",
                "ViewShare generated a secure meeting password automatically. "
                "Share it only with invited participants.",
            )

        # Joining requires the participant to know the meeting password.
        elif not create and not mpw.strip():
            QMessageBox.warning(self, "Meeting password required", "Enter the meeting password to join this room.")
            return

        # Stop preview resources before switching to MainWindow.
        self._ct.stop()
        try:
            if self._cap:
                self._cap.release()
        except Exception:
            pass

        self.start_meeting.emit(ws, room, dn, mpw, self.token, create)


class MeetingSettingsDialog(QDialog):
    """
    Host-only meeting settings dialog.

    It has two tabs:
    - Edit Permissions: per-participant free-edit / needs-approval mode
    - General: global commit-approval mode for all participants

    The dialog edits working copies of the settings and applies them only
    when the user clicks Apply.
    """

    def __init__(self, parent, participants: Dict[str, str],
                 restricted_peers: Set[str], global_commit: bool):
        super().__init__(parent)

        self.setWindowTitle("⚙  Meeting Settings")
        self.resize(480, 420)

        # Dialog-specific styling. Keeps this settings window consistent
        # even if the global app theme changes.
        self.setStyleSheet("""
            QDialog  { background:#0d1117; color:#c9d1d9; }
            QTabWidget::pane { border:1px solid #30363d; border-radius:8px; background:#0d1117; top:-1px; }
            QTabBar::tab { background:#161b22; border:1px solid #30363d; border-bottom:none;
                           padding:6px 14px; border-top-left-radius:6px; border-top-right-radius:6px;
                           margin-right:2px; color:#8b949e; font-weight:600; }
            QTabBar::tab:selected { background:#0d1117; color:#e6edf3; }
            QScrollArea { border:none; background:transparent; }
            QFrame#PeerRow { background:#161b22; border:1px solid #30363d; border-radius:6px; }
            QLabel  { color:#c9d1d9; }
            QCheckBox { color:#c9d1d9; spacing:6px; }
            QCheckBox::indicator { width:14px; height:14px; background:#161b22;
                                   border:1px solid #30363d; border-radius:3px; }
            QCheckBox::indicator:checked { background:#388bfd; border-color:#388bfd; }
            QPushButton { background:#21262d; color:#c9d1d9; border:1px solid #30363d;
                          border-radius:6px; padding:5px 16px; font-weight:600; }
            QPushButton:hover { background:#30363d; border-color:#58a6ff; }
            QPushButton#Accent { background:#1f6feb; border:none; color:#fff; }
            QPushButton#Accent:hover { background:#388bfd; }
        """)

        # Working copies of state — only committed on OK/Apply.
        self.global_commit: bool = global_commit
        self.restricted_peers: Set[str] = set(restricted_peers)
        self._participants = dict(participants)  # pid -> participant display name

        vl = QVBoxLayout(self)
        vl.setContentsMargins(14, 14, 14, 14)
        vl.setSpacing(10)

        tabs = QTabWidget()
        tabs.addTab(self._build_permissions_tab(), "Edit Permissions")
        tabs.addTab(self._build_general_tab(), "General")
        vl.addWidget(tabs, 1)

        # Bottom action buttons.
        brow = QWidget()
        brl = QHBoxLayout(brow)
        brl.setContentsMargins(0, 0, 0, 0)
        brl.setSpacing(8)
        brl.addStretch(1)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)

        ok_btn = QPushButton("Apply")
        ok_btn.setObjectName("Accent")
        ok_btn.clicked.connect(self._apply)

        brl.addWidget(cancel_btn)
        brl.addWidget(ok_btn)
        vl.addWidget(brow)

    def _build_general_tab(self):
        """Build global meeting-permission controls."""
        w = QWidget()
        l = QVBoxLayout(w)
        l.setContentsMargins(16, 16, 16, 16)
        l.setSpacing(12)

        # If checked, every non-host participant must submit changes for approval.
        self._global_cb = QCheckBox("Require commit approval from ALL participants")
        self._global_cb.setChecked(self.global_commit)
        self._global_cb.setStyleSheet("font-size:12px;font-weight:600;")
        l.addWidget(self._global_cb)

        note = QLabel(
            "When enabled, every non-host edit must be submitted via the\n"
            "📤 Submit Commit button and approved by you before it takes effect.\n\n"
            "Individual overrides in the 'Edit Permissions' tab still apply\n"
            "even when global mode is OFF."
        )
        note.setStyleSheet("color:#484f58;font-size:11px;")
        note.setWordWrap(True)
        l.addWidget(note)
        l.addStretch(1)
        return w

    def _build_permissions_tab(self):
        """Build per-participant edit-permission controls."""
        w = QWidget()
        l = QVBoxLayout(w)
        l.setContentsMargins(10, 10, 10, 10)
        l.setSpacing(6)

        caption = QLabel("PARTICIPANT EDIT PERMISSIONS")
        caption.setStyleSheet("color:#484f58;font-size:10px;font-weight:700;letter-spacing:1px;")
        l.addWidget(caption)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)

        inner = QWidget()
        il = QVBoxLayout(inner)
        il.setContentsMargins(4, 4, 4, 4)
        il.setSpacing(6)

        # Maps participant ID -> combo box so _apply can read selected permissions.
        self._peer_combos: Dict[str, QComboBox] = {}

        if not self._participants:
            il.addWidget(QLabel("No other participants yet.").also(
                lambda x: x.setStyleSheet("color:#484f58;font-size:11px;")
            ))
        else:
            for pid, name in self._participants.items():
                row = QFrame()
                row.setObjectName("PeerRow")

                rl = QHBoxLayout(row)
                rl.setContentsMargins(10, 6, 10, 6)
                rl.setSpacing(10)

                # Participant avatar + name.
                av = AvatarLabel(name, 28)
                rl.addWidget(av)

                nl = QLabel(name)
                nl.setStyleSheet("font-weight:600;font-size:12px;")
                rl.addWidget(nl, 1)

                # Permission choice for this participant.
                combo = QComboBox()
                combo.addItem("✏  Free edit")
                combo.addItem("🔒  Needs approval")
                combo.setCurrentIndex(1 if pid in self.restricted_peers else 0)
                combo.setFixedWidth(160)

                self._peer_combos[pid] = combo
                rl.addWidget(combo)

                il.addWidget(row)

        il.addStretch(1)
        scroll.setWidget(inner)
        l.addWidget(scroll, 1)

        # Bulk actions help the host quickly switch all participants.
        bulk = QWidget()
        bl = QHBoxLayout(bulk)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(6)

        all_free_btn = QPushButton("All free")
        all_free_btn.setFixedHeight(26)

        all_locked_btn = QPushButton("All restricted")
        all_locked_btn.setFixedHeight(26)

        all_free_btn.clicked.connect(lambda: [c.setCurrentIndex(0) for c in self._peer_combos.values()])
        all_locked_btn.clicked.connect(lambda: [c.setCurrentIndex(1) for c in self._peer_combos.values()])

        bl.addWidget(all_free_btn)
        bl.addWidget(all_locked_btn)
        bl.addStretch(1)
        l.addWidget(bulk)

        return w

    def _apply(self):
        """Copy selected settings from the UI into dialog fields and close with accept()."""
        self.global_commit = self._global_cb.isChecked()
        self.restricted_peers = {
            pid for pid, combo in self._peer_combos.items()
            if combo.currentIndex() == 1
        }
        self.accept()


class AISettingsDialog(QDialog):
    """
    Dialog for configuring the AI backend.

    Supports:
    - Claude API key
    - Ollama server URL
    - Ollama model name
    - quick Ollama connection test
    """

    def __init__(self, parent, cfg: dict):
        super().__init__(parent)

        self.setWindowTitle("⚙  AI Engine Settings")
        self.resize(460, 400)

        # Dialog-specific style matching the dark ViewShare UI.
        self.setStyleSheet("""
            QDialog  { background:#0d1117; color:#c9d1d9; }
            QLabel   { color:#c9d1d9; }
            QLineEdit{ background:#161b22; color:#e6edf3; border:1px solid #30363d;
                       border-radius:6px; padding:6px 10px; }
            QLineEdit:focus { border-color:#388bfd; }
            QComboBox{ background:#161b22; border:1px solid #30363d; border-radius:6px;
                       padding:5px 10px; color:#c9d1d9; }
            QPushButton{ background:#21262d; color:#c9d1d9; border:1px solid #30363d;
                         border-radius:6px; padding:5px 14px; font-weight:600; }
            QPushButton:hover{ background:#30363d; border-color:#58a6ff; }
            QPushButton#Accent{ background:#1f6feb; border:none; color:#fff; }
            QPushButton#Accent:hover{ background:#388bfd; }
        """)

        # Copy config so the dialog can edit values safely.
        self._cfg = dict(cfg)

        vl = QVBoxLayout(self)
        vl.setContentsMargins(18, 18, 18, 18)
        vl.setSpacing(12)

        def row(label, widget):
            """Create one labeled form row."""
            w = QWidget()
            rl = QHBoxLayout(w)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(10)

            lbl = QLabel(label)
            lbl.setFixedWidth(110)
            lbl.setStyleSheet("color:#8b949e;font-size:11px;")

            rl.addWidget(lbl)
            rl.addWidget(widget, 1)
            return w

        # Engine picker.
        self._engine = QComboBox()
        self._engine.addItems(["Claude API", "Ollama (LangChain)", "Claude (LangChain)"])
        self._engine.setCurrentText(cfg.get("engine", "Ollama (LangChain)"))
        vl.addWidget(row("Engine", self._engine))

        # Claude API key input.
        self._key = QLineEdit()
        self._key.setPlaceholderText("sk-ant-…")
        self._key.setEchoMode(QLineEdit.Password)
        self._key.setText(cfg.get("claude_api_key", ""))
        vl.addWidget(row("Claude API Key", self._key))

        # Ollama URL input with a Test button on the same row.
        self._url = QLineEdit()
        self._url.setPlaceholderText("http://127.0.0.1:11434")
        self._url.setText(cfg.get("ollama_url", "http://127.0.0.1:11434"))

        self._test_btn = QPushButton("Test")
        self._test_btn.setFixedWidth(52)
        self._test_btn.setFixedHeight(30)
        self._test_btn.clicked.connect(self._test_ollama)

        url_row = QWidget()
        url_rl = QHBoxLayout(url_row)
        url_rl.setContentsMargins(0, 0, 0, 0)
        url_rl.setSpacing(6)

        url_lbl = QLabel("Ollama URL")
        url_lbl.setFixedWidth(110)
        url_lbl.setStyleSheet("color:#8b949e;font-size:11px;")

        url_rl.addWidget(url_lbl)
        url_rl.addWidget(self._url, 1)
        url_rl.addWidget(self._test_btn)
        vl.addWidget(url_row)

        # Inline connection-test result label.
        self._test_result = QLabel("")
        self._test_result.setStyleSheet("font-size:10px;padding-left:120px;")
        self._test_result.setWordWrap(True)
        vl.addWidget(self._test_result)

        # Ollama model input.
        self._model = QLineEdit()
        self._model.setPlaceholderText("qwen2.5")
        self._model.setText(cfg.get("ollama_model", "qwen2.5"))
        vl.addWidget(row("Ollama Model", self._model))

        # User guidance shown inside the dialog.
        note = QLabel(
            "Claude API: direct streaming, full tool loop, no extra deps.\n"
            "Ollama: run on any machine — enter its IP/hostname above, not\n"
            "        localhost unless Ollama is on THIS computer.\n"
            "        Install: pip install langchain-ollama\n"
            "Web search works automatically (no extra deps needed)."
        )
        note.setStyleSheet("color:#484f58;font-size:10px;")
        note.setWordWrap(True)
        vl.addWidget(note)

        vl.addStretch(1)

        # Save/cancel buttons.
        brow = QWidget()
        brl = QHBoxLayout(brow)
        brl.setContentsMargins(0, 0, 0, 0)
        brl.setSpacing(8)
        brl.addStretch(1)

        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)

        ok = QPushButton("Save")
        ok.setObjectName("Accent")
        ok.clicked.connect(self.accept)

        brl.addWidget(cancel)
        brl.addWidget(ok)
        vl.addWidget(brow)

    def _test_ollama(self):
        """
        Test the Ollama server URL immediately.

        It calls /api/tags and displays either:
        - connection success + available models
        - the error type/message
        """
        import urllib.request

        url = self._url.text().strip()
        if not url:
            self._test_result.setStyleSheet("color:#f85149;font-size:10px;padding-left:120px;")
            self._test_result.setText("✗ Enter a URL first")
            return

        self._test_btn.setEnabled(False)
        self._test_result.setStyleSheet("color:#8b949e;font-size:10px;padding-left:120px;")
        self._test_result.setText("Testing…")

        try:
            resp = urllib.request.urlopen(f"{url.rstrip('/')}/api/tags", timeout=5)
            data = json.loads(resp.read())

            models = [m["name"] for m in data.get("models", [])]
            model_str = ", ".join(models[:5]) or "(no models pulled yet)"

            self._test_result.setStyleSheet("color:#3fb950;font-size:10px;padding-left:120px;")
            self._test_result.setText(f"✓ Connected  |  Models: {model_str}")
        except Exception as ex:
            self._test_result.setStyleSheet("color:#f85149;font-size:10px;padding-left:120px;")
            self._test_result.setText(f"✗ {type(ex).__name__}: {ex}")
        finally:
            self._test_btn.setEnabled(True)

    def get_config(self) -> dict:
        """
        Return the selected AI configuration.

        Called by the main window after the dialog is accepted.
        """
        return {
            "engine": self._engine.currentText() or "Ollama (LangChain)",
            "claude_api_key": self._key.text().strip(),
            "ollama_url": self._url.text().strip() or "http://127.0.0.1:11434",
            "ollama_model": self._model.text().strip() or "qwen2.5",
        }
