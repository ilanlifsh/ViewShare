"""
╔══════════════════════════════════════════════════════════════════╗
║  VIEWSHARE  ·  Shared imports, constants, helpers, and theme     ║
╚══════════════════════════════════════════════════════════════════╝

This module is imported by most client-side files.

It centralizes:
  • Common imports used across the ViewShare client.
  • Qt theme/style constants.
  • Small utility helpers such as app_root(), ensure_dir(), sha256b().
  • Avatar color generation.
  • HTML escaping for diff displays.
  • AES-256-GCM encryption helpers for protected channel messages.
  • TLS / Certificate Authority helpers for secure WebSocket connections.

Note:
  Some older project-description text mentioned CRDT/OT and op-log behavior.
  The current client code mostly uses debounced full-text sync plus optional
  edit-delta messages, so comments in this file describe the current helpers
  rather than outdated architecture text.
"""

# Standard-library imports shared by the client modules.
import asyncio
import base64
import concurrent.futures
import fractions
import hashlib
import html
import json
import os
import pathlib
import re
import shutil
import ssl
import time
from functools import partial
from typing import Any, Dict, List, Optional, Set, Tuple

# Third-party media/networking/UI dependencies.
import cv2
import numpy as np
import pyaudio

from aiohttp import ClientSession, WSMsgType
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from PySide6.QtCore import QModelIndex, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontMetricsF, QImage, QLinearGradient,
    QPainter, QPainterPath, QPen, QPixmap, QSyntaxHighlighter,
    QTextCharFormat, QTextCursor, QTextDocument,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog,
    QFileDialog, QFileSystemModel, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QMainWindow,
    QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy,
    QSplitter, QStackedLayout, QTabWidget, QTextEdit, QToolButton,
    QTreeView, QVBoxLayout, QWidget,
)

from qasync import QEventLoop
from aiortc import (
    RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription,
)
from aiortc.sdp import candidate_from_sdp
from aiortc.contrib.media import MediaStreamTrack
from av import AudioFrame, VideoFrame


def _also(self, fn):
    """
    Tiny fluent helper used throughout the UI code.

    Example:
        QLabel("Text").also(lambda x: x.setStyleSheet("..."))

    It applies the function to the widget and returns the same widget, allowing
    short inline widget setup inside layout code.
    """
    fn(self)
    return self

# Add the helper only once so repeated imports do not overwrite QWidget unnecessarily.
if not hasattr(QWidget, "also"):
    QWidget.also = _also


# Dedicated single-thread executor for blocking/long AI work so the Qt UI stays responsive.
_AI_EXECUTOR    = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="viewshare_ai")
# Dedicated single-thread executor for blocking mic reads.
_AUDIO_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="viewshare_mic")

# ═══════════════════════════════════════════════════════════
#  THEME  —  GitHub Dark-inspired + ViewShare blue accents
# ═══════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════
#  CHANNEL ENCRYPTION  (AES-256-GCM, key from meeting password)
#
#  Every P2P datachannel message is encrypted with AES-256-GCM.
#  Key = PBKDF2-SHA256(meeting_password, room_id, 260_000 iters, 32 bytes).
#  If no meeting password is set a random 32-byte key is generated per session.
#  Nonce is 12 random bytes prepended to every ciphertext.
#  Format on wire: base64( nonce[12] + ciphertext + tag[16] )
#  WebSocket signaling should always use wss:// (enforced with a warning).
# ═══════════════════════════════════════════════════════════

import base64 as _b64
import hashlib as _hl
import os as _os

def _derive_key(password: str, room: str) -> bytes:
    """
    Derive a 256-bit AES key from the meeting password and room id.

    PBKDF2-HMAC-SHA256 slows down brute-force attempts. The room id is used as
    a public salt so the same password in different rooms produces a different
    key.
    """
    pwd = (password or "").encode("utf-8")
    salt = room.encode("utf-8")         # room id is the public salt
    return _hl.pbkdf2_hmac("sha256", pwd, salt, 260_000, dklen=32)

def _encrypt_msg(key: bytes, plaintext: str) -> str:
    """
    Encrypt a JSON string using AES-256-GCM.

    Returns a base64 string containing nonce + ciphertext + authentication tag.
    GCM provides both confidentiality and tamper detection.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = _os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), None)
    return _b64.b64encode(nonce + ct).decode("ascii")

def _decrypt_msg(key: bytes, ciphertext_b64: str) -> str:
    """
    Decrypt an AES-256-GCM message.

    Returns the plaintext JSON string. If the key is wrong or the message was
    modified, AESGCM.decrypt raises an exception.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw   = _b64.b64decode(ciphertext_b64)
    nonce = raw[:12]
    ct    = raw[12:]
    return AESGCM(key).decrypt(nonce, ct, None).decode("utf-8")


def _generate_meeting_password(length: int = 16) -> str:
    """Generate a cryptographically secure meeting password.

    Uses secrets.token_urlsafe so the result is URL-safe base64 with only
    alphanumeric characters and '-'/'_'.  The raw byte source is 32 bytes of
    OS entropy, giving ≥256 bits of security before truncation.
    Truncated to *length* characters (default 16) for usability.
    """
    import secrets
    return secrets.token_urlsafe(32)[:length]


# Global Qt stylesheet used by the lobby, main window, dialogs, and controls.
THEME = """
QMainWindow, QDialog, QWidget {
    background: #0d1117;
    color: #c9d1d9;
    font-family: "Segoe UI", Arial, sans-serif;
    font-size: 12px;
}
QLabel { color: #c9d1d9; }
QLineEdit, QTextEdit, QPlainTextEdit {
    background: #161b22;
    color: #e6edf3;
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 6px 10px;
    selection-background-color: #1f6feb;
}
QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus {
    border: 1px solid #388bfd;
}
QPushButton {
    background: #21262d;
    color: #c9d1d9;
    border: 1px solid #30363d;
    border-radius: 6px;
    padding: 6px 16px;
    font-weight: 600;
}
QPushButton:hover { background: #30363d; border-color: #58a6ff; color: #79c0ff; }
QPushButton:pressed { background: #0d1117; }
QPushButton:disabled { color: #484f58; border-color: #21262d; }
QPushButton#Accent { background: #1f6feb; border: none; color: #fff; }
QPushButton#Accent:hover { background: #388bfd; }
QPushButton#Green { background: #0a3020; border: 1px solid #238636; color: #3fb950; }
QPushButton#Green:hover { background: #12422c; border-color: #3fb950; }
QPushButton#Danger { background: #1a0a0a; border: 1px solid #6e2929; color: #f85149; }
QPushButton#Danger:hover { background: #2d1010; border-color: #f85149; }
QToolButton {
    background: #21262d; color: #c9d1d9; border: 1px solid #30363d; border-radius: 6px; padding: 5px 10px;
}
QToolButton:hover { background: #30363d; border-color: #58a6ff; }
QToolButton:checked { background: #1f4074; border-color: #388bfd; color: #79c0ff; }
QTabWidget::pane { border: 1px solid #30363d; border-radius: 8px; background: #0d1117; top: -1px; }
QTabBar::tab { background: #161b22; border: 1px solid #30363d; border-bottom: none; padding: 7px 14px; border-top-left-radius: 6px; border-top-right-radius: 6px; margin-right: 2px; color: #8b949e; font-weight: 600; }
QTabBar::tab:selected { background: #0d1117; color: #e6edf3; }
QTabBar::tab:hover:!selected { background: #21262d; color: #c9d1d9; }
QTreeView, QListWidget { background: #161b22; border: 1px solid #30363d; border-radius: 6px; padding: 2px; }
QTreeView::item:hover, QListWidget::item:hover { background: #21262d; }
QTreeView::item:selected, QListWidget::item:selected { background: #1f4074; color: #79c0ff; }
QScrollBar:vertical { background: #0d1117; width: 8px; border: none; }
QScrollBar::handle:vertical { background: #30363d; border-radius: 4px; min-height: 24px; }
QScrollBar::handle:vertical:hover { background: #484f58; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal { background: #0d1117; height: 8px; border: none; }
QScrollBar::handle:horizontal { background: #30363d; border-radius: 4px; min-width: 24px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QComboBox { background: #161b22; border: 1px solid #30363d; border-radius: 6px; padding: 5px 10px; color: #c9d1d9; }
QComboBox:hover { border-color: #388bfd; }
QComboBox QAbstractItemView { background: #161b22; border: 1px solid #30363d; }
QSplitter::handle { background: #21262d; }
QSplitter::handle:horizontal { width: 1px; }
QFrame#Card { background: #161b22; border: 1px solid #30363d; border-radius: 10px; }
QCheckBox { color: #c9d1d9; spacing: 6px; }
QCheckBox::indicator { width: 14px; height: 14px; background: #161b22; border: 1px solid #30363d; border-radius: 3px; }
QCheckBox::indicator:checked { background: #388bfd; border-color: #388bfd; }
"""


# ═══════════════════════
#  UTILITIES
# ═══════════════════════

def ensure_dir(p: pathlib.Path):
    """Create a directory and all missing parents; do nothing if it already exists."""
    p.mkdir(parents=True, exist_ok=True)


def app_root() -> pathlib.Path:
    """Return the local ViewShare data folder in the user's home directory."""
    return pathlib.Path.home() / "ViewShare"


def sha256b(b: bytes) -> str:
    """Return the SHA-256 hex digest for raw bytes."""
    return hashlib.sha256(b).hexdigest()


def avatar_color(name: str) -> Tuple[int, int, int]:
    """
    Pick a stable RGB color for a participant name.

    The same name always maps to the same palette color, which keeps avatars
    visually consistent across the UI.
    """
    pal = [(31,111,235),(124,58,237),(5,150,105),(217,70,239),
           (234,88,12),(6,182,212),(239,68,68),(132,204,22),(245,158,11)]
    return pal[sum(ord(c) for c in name) % len(pal)]

def _he(text: str) -> str:
    """Minimal HTML escape for diff viewer lines."""
    return (text
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace(" ", "&nbsp;")
            .replace("\t", "&nbsp;&nbsp;&nbsp;&nbsp;"))


# ═══════════════════════════════════════════════════════════
#  CERTIFICATE AUTHORITY / TLS HELPERS
# ═══════════════════════════════════════════════════════════

# Optional environment variable pointing to a ViewShare CA certificate file.
VIEWSHARE_CA_ENV = "VIEWSHARE_CA_CERT"

def project_root() -> pathlib.Path:
    """Return the repository root when running from the source tree."""
    # shared.py lives in viewshare_client/, so parent.parent is the project root.
    return pathlib.Path(__file__).resolve().parent.parent

def default_ca_cert_candidates() -> List[pathlib.Path]:
    """
    Return possible CA certificate locations in priority order.

    Search order:
    1. Explicit VIEWSHARE_CA_CERT environment variable.
    2. Project certs folder.
    3. Current working directory certs folder.
    4. User ViewShare data folder.
    """
    # Build candidates from explicit env config first, then common local paths.
    candidates: List[pathlib.Path] = []
    env_path = os.environ.get(VIEWSHARE_CA_ENV, "").strip()
    if env_path:
        candidates.append(pathlib.Path(env_path).expanduser())
    candidates.extend([
        project_root() / "certs" / "viewshare_ca.crt.pem",
        pathlib.Path.cwd() / "certs" / "viewshare_ca.crt.pem",
        app_root() / "certs" / "viewshare_ca.crt.pem",
    ])
    # Preserve order while removing duplicates.
    seen: Set[str] = set()
    out: List[pathlib.Path] = []
    for c in candidates:
        key = str(c.resolve()) if c.exists() else str(c)
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out

def find_ca_cert() -> Optional[pathlib.Path]:
    """Return the first existing ViewShare CA certificate, if available."""
    for candidate in default_ca_cert_candidates():
        try:
            if candidate.exists() and candidate.is_file():
                return candidate
        except Exception:
            pass
    return None

def create_client_ssl_context(ca_file: Optional[str | os.PathLike] = None) -> ssl.SSLContext:
    """Create an SSL context for aiohttp clients.

    For normal public certificates, the system trust store is enough.
    For a local/self-signed ViewShare server certificate, this loads the
    project CA certificate generated by create_viewshare_ca.py.
    """
    ctx = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
    ca_path = pathlib.Path(ca_file).expanduser() if ca_file else find_ca_cert()
    if ca_path:
        ctx.load_verify_locations(cafile=str(ca_path))
    # Keep certificate and hostname validation enabled; do not silently trust bad TLS.
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def normalize_ws_url(url: str) -> str:
    """Normalize common ViewShare signaling URL mistakes.

    The secure server now defaults to wss://...:8443/ws.
    The old plain dev server used ws://...:8080/ws.
    If the user types wss://host:8080/ws, aiohttp sends a TLS ClientHello
    to a plain HTTP port and the server logs BadStatusLine b'\x16\x03'.
    This helper silently moves that common mistake to port 8443.
    """
    url = (url or "").strip()
    if not url:
        return url
    # If the user typed only host:port, assume secure WebSocket.
    if "://" not in url:
        url = "wss://" + url
    # Common mistake: wss on the old plain 8080 port. Move secure traffic to 8443.
    if url.lower().startswith("wss://"):
        url = re.sub(r":8080(?=/|$)", ":8443", url, count=1)
    # The signaling endpoint is always /ws.
    if not url.endswith("/ws"):
        url = url.rstrip("/") + "/ws"
    return url

def ssl_context_for_url(url: str) -> Optional[ssl.SSLContext]:
    """Return an SSL context only for secure websocket URLs."""
    if (url or "").lower().startswith("wss://"):
        return create_client_ssl_context()
    return None

def describe_ca_status() -> str:
    """Short user-facing CA status.

    Do not expose local certificate paths in the UI; the user only needs to
    know whether ViewShare found a trusted CA for local/private TLS.
    """
    return "CA trusted" if find_ca_cert() else "CA not trusted"


def format_ws_connect_error(url: str, exc: Exception) -> str:
    """Human friendly connection/TLS error for the lobby and Mesh connection."""
    msg = str(exc) or exc.__class__.__name__
    lower = msg.lower()
    url = normalize_ws_url(url)
    # TLS/certificate failures get a detailed checklist because they are common in local deployments.
    if (url or "").lower().startswith("wss://") and ("ssl" in lower or "certificate" in lower or "verify" in lower or "hostname" in lower or "ip address" in lower or "remote host" in lower):
        ca_status = describe_ca_status()
        return (
            f"Cannot connect with TLS/SSL to {url}.\n\n"
            f"Reason: {msg}\n\n"
            f"CA status: {ca_status}\n\n"
            "Fix checklist:\n"
            "1. Make sure the server is running with TLS: python run_server.py\n"
            "2. Use the exact wss:// URL printed by the server, usually wss://127.0.0.1:8443/ws.\n"
            "3. If connecting from another computer, the server certificate must include that IP/domain. Start server with:\n"
            "   python run_server.py --cert-host <SERVER_IP_OR_DOMAIN>\n"
            "4. Copy the server's ViewShare CA certificate into the client project, or set VIEWSHARE_CA_CERT.\n"
        )
    # Plain connection failures usually mean wrong server, wrong port, or server not running.
    if "connect call failed" in lower or "cannot connect" in lower or "remote host" in lower:
        return (
            f"Cannot connect to {url}.\n\n"
            f"Reason: {msg}\n\n"
            "Check that the server is running and that the URL scheme/port match it:\n"
            "• TLS default: wss://127.0.0.1:8443/ws  with  python run_server.py\n"
            "• Plain dev mode: ws://127.0.0.1:8080/ws  with  python run_server.py --no-ssl"
        )
    return msg
