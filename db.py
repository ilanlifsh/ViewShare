"""
Database and authentication helpers for the ViewShare server.

This file manages:
- SQLite connection setup.
- Creation of the users, sessions, and rooms tables.
- PBKDF2 password hashing and constant-time hash comparison.
- A small local TCP auth DB socket server for register/login requests.
- Session token creation and lookup.
- Room metadata persistence, including host peer id and meeting password hash.

The signaling server uses these helpers to authenticate users and protect room
creation/joining without storing plaintext passwords.
"""

from . import shared
from .shared import *
import threading


# Number of PBKDF2 iterations used when hashing account and room passwords.
PBKDF2_ITERS = 120_000
# Timeout for the small local auth DB TCP socket protocol.
AUTH_SOCKET_TIMEOUT = 10.0

# Process-local references for the auth DB socket server, so it is started only once.
auth_db_server_thread = None
auth_db_server_socket = None

# Kept for compatibility with server modules that import routes from db.py.
routes = web.RouteTableDef()


def secure_db_file_permissions() -> None:
    """Restrict the SQLite DB file so only the current OS user can read/write it."""
    try:
        db_path = pathlib.Path(shared.DB_PATH)
        if db_path.exists() and os.name != "nt":
            os.chmod(db_path, 0o600)
    except Exception:
        pass


def db_connect() -> sqlite3.Connection:
    """
    Open a SQLite connection to the configured ViewShare database.

    row_factory=sqlite3.Row allows accessing columns by name, and foreign keys
    are enabled for correctness if relational constraints are added later.
    """
    conn = sqlite3.connect(shared.DB_PATH, timeout=15)
    secure_db_file_permissions()
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db():
    """
    Create the required database tables if they do not already exist.

    Tables:
    - users: account username, password salt, and password hash.
    - sessions: login tokens mapped to usernames.
    - rooms: active room metadata and room password verification data.
    """
    with closing(db_connect()) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                salt BLOB NOT NULL,
                pwd_hash TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                created_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
            );

            CREATE TABLE IF NOT EXISTS rooms (
                room_id TEXT PRIMARY KEY,
                host_peer_id TEXT NOT NULL,
                has_pwd INTEGER NOT NULL DEFAULT 0,
                salt BLOB NOT NULL,
                pwd_hash TEXT NOT NULL DEFAULT ''
            );
            """
        )
        conn.commit()


def pbkdf2_hash(password: str, salt: bytes) -> str:
    """
    Hash a password using PBKDF2-HMAC-SHA256.

    The salt must be random per user/room. The returned value is hex text so it
    can be stored easily in SQLite.
    """
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERS, dklen=32).hex()


def secure_equal(a: str, b: str) -> bool:
    """Compare two hashes in constant time to reduce timing-leak risk."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


async def send(ws, msg: dict):
    """Send a JSON message through an aiohttp WebSocket."""
    await ws.send_str(json.dumps(msg))


# -----------------------------------------------------------------------------
# Simple DB-auth socket server
# -----------------------------------------------------------------------------
# The main ViewShare signaling server no longer checks username/password directly.
# It sends only register/login requests to this local TCP socket service.
# This small DB server owns the users table. The normal SQLite helpers below still
# manage sessions and meeting metadata in the regular project DB.
#
# Protocol: one JSON object per connection, terminated by \n.
# Request examples:
#   {"action":"register","username":"alice","password":"1234"}
#   {"action":"login","username":"alice","password":"1234"}
# Response examples:
#   {"ok":true,"username":"alice"}
#   {"ok":false,"error":"wrong_password"}


def _auth_get_user(username: str):
    """Return one user row by username, or None if the user does not exist."""
    with closing(db_connect()) as conn:
        return conn.execute(
            "SELECT username, salt, pwd_hash FROM users WHERE username = ?",
            (username,),
        ).fetchone()


def _auth_create_user(username: str, salt: bytes, pwd_hash: str):
    """Insert a new user record with salt and hashed password."""
    with closing(db_connect()) as conn:
        conn.execute(
            "INSERT INTO users(username, salt, pwd_hash) VALUES (?, ?, ?)",
            (username, salt, pwd_hash),
        )
        conn.commit()


def _auth_response_for_request(req: dict) -> dict:
    """
    Handle one secure register/login request for the auth socket server.

    The request must include AUTH_DB_SECRET, so the TLS socket is protected both
    by transport encryption and by an application-level shared secret.
    """
    supplied_secret = str(req.get("_auth_secret") or "")
    expected_secret = str(getattr(shared, "AUTH_DB_SECRET", "") or "")
    if not expected_secret or not hmac.compare_digest(supplied_secret, expected_secret):
        return {"ok": False, "error": "unauthorized", "message": "Unauthorized auth DB request."}

    # Normalize input from the JSON request.
    action = (req.get("action") or "").strip().lower()
    username = (req.get("username") or "").strip()
    password = req.get("password") or ""

    if action == "ping":
        return {"ok": True, "pong": True}

    # Only auth actions are accepted by this protocol.
    if action not in ("register", "login"):
        return {"ok": False, "error": "bad_action", "message": "Unsupported auth action."}

    # Server-side username validation mirrors the client-side restrictions.
    if not shared.USERNAME_RE.match(username):
        return {
            "ok": False,
            "error": "invalid_username",
            "message": "Invalid username (3-24 chars, letters/numbers/_/-).",
        }

    if len(password) < 4:
        return {"ok": False, "error": "password_too_short", "message": "Password too short (min 4)."}

    if action == "register":
        if _auth_get_user(username):
            return {"ok": False, "error": "username_exists", "message": "Username already exists."}
        # Create a fresh random salt for every new user.
        salt = os.urandom(16)
        pwd_hash = pbkdf2_hash(password, salt)
        try:
            _auth_create_user(username, salt, pwd_hash)
        except sqlite3.IntegrityError:
            return {"ok": False, "error": "username_exists", "message": "Username already exists."}
        return {"ok": True, "username": username}

    user = _auth_get_user(username)
    if not user:
        return {"ok": False, "error": "user_not_found", "message": "User not found."}

    # Hash the supplied password with the stored salt and compare to stored hash.
    got = pbkdf2_hash(password, user["salt"])
    if not secure_equal(got, user["pwd_hash"]):
        return {"ok": False, "error": "wrong_password", "message": "Wrong password."}

    return {"ok": True, "username": username}


def _recv_json_line(conn: socket.socket) -> dict:
    """
    Read one newline-terminated JSON object from a socket.

    Works for both plain sockets and ssl.SSLSocket. The message is bounded so a
    broken/malicious client cannot make the auth server wait forever.
    """
    chunks = []
    total = 0
    while True:
        data = conn.recv(4096)
        if not data:
            break
        chunks.append(data)
        total += len(data)
        if total > 64 * 1024:
            raise ValueError("auth request too large")
        if b"\\n" in data:
            break

    raw = b"".join(chunks).split(b"\\n", 1)[0].strip()
    if not raw:
        return {}
    return json.loads(raw.decode("utf-8"))


def _handle_auth_socket_client(conn: socket.socket, addr, ssl_context: ssl.SSLContext | None = None):
    """Process one Auth DB client request and send back one JSON response line."""
    try:
        if ssl_context is not None:
            conn.settimeout(AUTH_SOCKET_TIMEOUT)
            conn = ssl_context.wrap_socket(conn, server_side=True)

        with conn:
            conn.settimeout(AUTH_SOCKET_TIMEOUT)
            try:
                req = _recv_json_line(conn)
                resp = _auth_response_for_request(req)
            except Exception as exc:
                resp = {"ok": False, "error": "server_error", "message": str(exc)}

            # sendall is enough for sockets/SSLSockets; unwrap is intentionally
            # avoided because it can block if the peer closes immediately.
            conn.sendall((json.dumps(resp) + "\\n").encode("utf-8"))

            # Best effort graceful shutdown of the write side so the client sees EOF
            # after the JSON response if it keeps reading.
            try:
                conn.shutdown(socket.SHUT_WR)
            except Exception:
                pass

    except Exception as exc:
        try:
            print(f"Auth DB client handler error from {addr}: {exc}")
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass


def _auth_db_socket_loop(sock: socket.socket, ssl_context: ssl.SSLContext | None = None):
    """
    Accept Auth DB socket clients forever.

    The TLS handshake is done inside the per-client thread, not in the accept
    loop. This prevents one slow/failed handshake from blocking the whole auth
    server.
    """
    while True:
        try:
            conn, addr = sock.accept()
        except OSError:
            break
        threading.Thread(
            target=_handle_auth_socket_client,
            args=(conn, addr, ssl_context),
            daemon=True,
        ).start()


def start_auth_db_socket_server(
    host: str | None = None,
    port: int | None = None,
    *,
    use_tls: bool | None = None,
    certfile: str | os.PathLike | None = None,
    keyfile: str | os.PathLike | None = None,
) -> bool:
    """Start the TLS-protected internal Auth DB socket server.

    Returns True only if this process successfully started the server.
    If the port is already occupied, returns False so app.py can fail clearly.
    """
    global auth_db_server_thread, auth_db_server_socket

    if auth_db_server_thread and auth_db_server_thread.is_alive():
        return True

    host = host or shared.AUTH_DB_HOST
    port = int(port or shared.AUTH_DB_PORT)
    use_tls = shared.AUTH_DB_TLS if use_tls is None else bool(use_tls)

    if not use_tls and not shared.is_loopback_host(host):
        raise RuntimeError(
            "Refusing to start plaintext Auth DB socket on a non-loopback interface. "
            "Use TLS or bind to 127.0.0.1."
        )

    ssl_context = None
    if use_tls:
        ssl_context = shared.create_auth_db_server_ssl_context(
            certfile or shared.default_certfile(),
            keyfile or shared.default_keyfile(),
        )

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
        sock.listen(64)
    except OSError:
        sock.close()
        return False

    auth_db_server_socket = sock
    auth_db_server_thread = threading.Thread(
        target=_auth_db_socket_loop,
        args=(sock, ssl_context),
        daemon=True,
    )
    auth_db_server_thread.start()
    return True


def auth_db_socket_request(
    action: str,
    username: str,
    password: str,
    host: str | None = None,
    port: int | None = None,
    *,
    use_tls: bool | None = None,
    ca_certfile: str | os.PathLike | None = None,
) -> dict:
    """Send one secure request to the internal Auth DB socket server."""
    host = host or shared.AUTH_DB_HOST
    port = int(port or shared.AUTH_DB_PORT)
    use_tls = shared.AUTH_DB_TLS if use_tls is None else bool(use_tls)

    if not use_tls and not shared.is_loopback_host(host):
        raise RuntimeError(
            "Refusing to send plaintext credentials to Auth DB over a non-loopback interface."
        )

    payload = {
        "action": action,
        "username": username,
        "password": password,
        "_auth_secret": shared.AUTH_DB_SECRET,
    }

    raw_sock = socket.create_connection((host, port), timeout=AUTH_SOCKET_TIMEOUT)
    try:
        if use_tls:
            ctx = shared.create_auth_db_client_ssl_context(ca_certfile)
            with ctx.wrap_socket(raw_sock, server_hostname=host) as sock:
                sock.settimeout(AUTH_SOCKET_TIMEOUT)
                sock.sendall((json.dumps(payload) + "\\n").encode("utf-8"))
                return _recv_json_line(sock)
        else:
            with raw_sock as sock:
                sock.settimeout(AUTH_SOCKET_TIMEOUT)
                sock.sendall((json.dumps(payload) + "\\n").encode("utf-8"))
                return _recv_json_line(sock)
    except Exception:
        try:
            raw_sock.close()
        except Exception:
            pass
        raise


def auth_db_ping() -> dict:
    """Verify that the internal Auth DB socket is reachable and speaking TLS protocol."""
    return auth_db_socket_request("ping", "", "")


def auth_register(username: str, password: str) -> dict:
    """Register a new user through the local auth DB socket server."""
    return auth_db_socket_request("register", username, password)


def auth_login(username: str, password: str) -> dict:
    """Login an existing user through the local auth DB socket server."""
    return auth_db_socket_request("login", username, password)


# Backward-compatible local helpers. Auth traffic should use auth_register/auth_login,
# but keeping these avoids breaking old imports elsewhere in the project.
def get_user(username: str):
    """Backward-compatible wrapper for fetching a user row."""
    return _auth_get_user(username)


def create_user(username: str, salt: bytes, pwd_hash: str):
    """Backward-compatible wrapper for creating a user row."""
    return _auth_create_user(username, salt, pwd_hash)


def create_session(username: str) -> str:
    """
    Create and store a random session token for an authenticated username.

    The token is later sent by the client when creating or joining rooms.
    """
    # UUID hex is used as an opaque bearer session token.
    token = uuid.uuid4().hex
    with closing(db_connect()) as conn:
        conn.execute(
            "INSERT INTO sessions(token, username) VALUES (?, ?)",
            (token, username),
        )
        conn.commit()
    return token


def username_for_token(token: str) -> str | None:
    """Return the username for a session token, or None if the token is invalid."""
    if not token:
        return None
    with closing(db_connect()) as conn:
        row = conn.execute(
            "SELECT username FROM sessions WHERE token = ?",
            (token,),
        ).fetchone()
        return row["username"] if row else None


def room_exists(room_id: str) -> bool:
    """Return True if a room metadata row already exists."""
    with closing(db_connect()) as conn:
        row = conn.execute(
            "SELECT 1 FROM rooms WHERE room_id = ?",
            (room_id,),
        ).fetchone()
        return bool(row)


def get_room_meta(room_id: str):
    """Return stored metadata for a room, including host id and password hash."""
    with closing(db_connect()) as conn:
        row = conn.execute(
            "SELECT room_id, host_peer_id, has_pwd, salt, pwd_hash FROM rooms WHERE room_id = ?",
            (room_id,),
        ).fetchone()
        return row


def create_room_meta(room_id: str, host_peer_id: str, has_pwd: bool, salt: bytes, pwd_hash: str):
    """Create the database metadata row for a newly created room."""
    with closing(db_connect()) as conn:
        conn.execute(
            "INSERT INTO rooms(room_id, host_peer_id, has_pwd, salt, pwd_hash) VALUES (?, ?, ?, ?, ?)",
            (room_id, host_peer_id, 1 if has_pwd else 0, salt, pwd_hash),
        )
        conn.commit()


def update_room_host(room_id: str, host_peer_id: str):
    """Update the stored host peer id, usually after host transfer/reconnect."""
    with closing(db_connect()) as conn:
        conn.execute(
            "UPDATE rooms SET host_peer_id = ? WHERE room_id = ?",
            (host_peer_id, room_id),
        )
        conn.commit()


def delete_room_meta(room_id: str):
    """Delete room metadata when the meeting ends or is cleaned up."""
    with closing(db_connect()) as conn:
        conn.execute("DELETE FROM rooms WHERE room_id = ?", (room_id,))
        conn.commit()
