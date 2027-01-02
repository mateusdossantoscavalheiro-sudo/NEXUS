"""
NEXUS — Authentication, RBAC, Session Management & Audit Trail
Adapted from the hardened VIGILIA cybersecurity baseline.
Backed by an isolated SQLite database (nexus_auth.db) in WAL mode.

Password hashing:
  - Uses argon2-cffi (Argon2id) when installed.
  - Falls back to PBKDF2-HMAC-SHA256 (310,000 iterations, random 16-byte salt).
"""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import os
from pathlib import Path
import secrets
import sqlite3
import time

try:
    from argon2 import PasswordHasher  # type: ignore
    from argon2.exceptions import InvalidHashError, VerifyMismatchError  # type: ignore

    _ARGON2 = PasswordHasher()
    HASH_ALGO = "argon2id"
except Exception:
    _ARGON2 = None
    HASH_ALGO = "pbkdf2_sha256"

SESSION_COOKIE_NAME = "nexus_session"
SESSION_TTL_HOURS = int(os.getenv("NEXUS_SESSION_TTL_HOURS", "24"))
COOKIE_SECURE = os.getenv("NEXUS_COOKIE_SECURE", "false").lower() in ("1", "true", "yes")
RATE_LIMIT_MAX = 5
RATE_LIMIT_WINDOW_S = 60.0

VALID_ROLES = {"admin", "planner", "operator", "viewer"}
PLAN_WRITE_ROLES = {"admin", "planner"}
TRUSTED_LOCAL_PROXIES = {"127.0.0.1", "::1"}

_login_attempts: dict[str, deque[float]] = defaultdict(deque)


def _now_utc() -> datetime:
    return datetime.now(tz=timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat()


def open_auth_db(db_path: Path | str) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_auth_db(db_path: Path | str) -> None:
    conn = open_auth_db(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS auth_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'viewer',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS auth_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES auth_users(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_utc TEXT NOT NULL,
                username TEXT NOT NULL,
                client_ip TEXT NOT NULL,
                action TEXT NOT NULL,
                target_id TEXT,
                details TEXT
            )
            """
        )
    finally:
        conn.close()


def hash_password(password: str) -> str:
    if _ARGON2 is not None:
        return _ARGON2.hash(password)
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 310_000)
    return f"pbkdf2_sha256$310000${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if stored_hash.startswith("$argon2"):
        if _ARGON2 is None:
            return False
        try:
            return _ARGON2.verify(stored_hash, password)
        except (VerifyMismatchError, InvalidHashError, Exception):
            return False

    if stored_hash.startswith("pbkdf2_sha256$"):
        try:
            _, iter_s, salt, digest_hex = stored_hash.split("$", 3)
            dk = hashlib.pbkdf2_hmac(
                "sha256",
                password.encode("utf-8"),
                salt.encode("utf-8"),
                int(iter_s),
            )
            return hmac.compare_digest(dk.hex(), digest_hex)
        except Exception:
            return False
    return False


def verify_service_token(provided: str | None, expected: str | None) -> bool:
    """Constant-time check for optional PRAXIS callback service token."""
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.strip(), expected.strip())


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def get_client_ip(request_client_host: str | None, headers) -> str:
    remote = request_client_host or "unknown"
    if remote in TRUSTED_LOCAL_PROXIES:
        cf_ip = headers.get("cf-connecting-ip")
        if cf_ip:
            return cf_ip.strip()
        xff = headers.get("x-forwarded-for")
        if xff:
            return xff.split(",")[0].strip()
    return remote


def is_local_request(request_client_host: str | None, headers) -> bool:
    """
    Returns True only for direct loopback requests (127.0.0.1 / ::1) with no
    reverse-proxy / tunnel forwarding headers (CF-Connecting-IP, X-Forwarded-For, Forwarded).
    Matches the IEC 62443 Zone 3 local-admin rule from PRAXIS.
    """
    remote = request_client_host or ""
    if remote not in TRUSTED_LOCAL_PROXIES:
        return False
    for hdr in ("cf-connecting-ip", "x-forwarded-for", "forwarded"):
        if headers.get(hdr):
            return False
    return True


def check_rate_limit(client_ip: str, username: str) -> bool:
    """Returns True if allowed, False when the per-(IP, username) limit is exceeded."""
    key = f"{client_ip}:{username.strip().lower()}"
    now = time.monotonic()
    bucket = _login_attempts[key]
    while bucket and (now - bucket[0]) > RATE_LIMIT_WINDOW_S:
        bucket.popleft()
    if len(bucket) >= RATE_LIMIT_MAX:
        return False
    bucket.append(now)
    return True


def clear_rate_limit(client_ip: str, username: str) -> None:
    key = f"{client_ip}:{username.strip().lower()}"
    _login_attempts.pop(key, None)


def reset_rate_limits() -> None:
    """Clears in-memory rate limit buckets (intended for unit tests)."""
    _login_attempts.clear()


def log_audit(
    db_path: Path | str,
    username: str,
    client_ip: str,
    action: str,
    target_id: str | None = None,
    details: str | None = None,
) -> None:
    conn = open_auth_db(db_path)
    try:
        conn.execute(
            """
            INSERT INTO audit_logs (ts_utc, username, client_ip, action, target_id, details)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (_now_iso(), username, client_ip, action, target_id, details),
        )
    finally:
        conn.close()


def needs_initial_setup(db_path: Path | str) -> bool:
    conn = open_auth_db(db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM auth_users").fetchone()[0]
        return count == 0
    finally:
        conn.close()


def setup_first_user(db_path: Path | str, username: str, password: str, client_ip: str) -> dict:
    clean_user = username.strip().lower()
    if len(clean_user) < 3:
        raise ValueError("Username must be at least 3 characters.")
    if len(password) < 6:
        raise ValueError("Password must be at least 6 characters.")

    pw_hash = hash_password(password)
    now_iso = _now_iso()

    conn = open_auth_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        count = conn.execute("SELECT COUNT(*) FROM auth_users").fetchone()[0]
        if count > 0:
            conn.execute("ROLLBACK;")
            raise PermissionError("Initial setup has already been completed.")

        cur = conn.execute(
            """
            INSERT INTO auth_users (username, password_hash, role, created_at)
            VALUES (?, ?, 'admin', ?)
            """,
            (clean_user, pw_hash, now_iso),
        )
        user_id = cur.lastrowid
        conn.execute(
            """
            INSERT INTO audit_logs (ts_utc, username, client_ip, action, target_id, details)
            VALUES (?, ?, ?, 'setup', ?, ?)
            """,
            (now_iso, clean_user, client_ip, str(user_id), f"Initial admin created ({HASH_ALGO})"),
        )
        conn.execute("COMMIT;")
        return {"id": user_id, "username": clean_user, "role": "admin"}
    except Exception:
        try:
            conn.execute("ROLLBACK;")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def create_user(db_path: Path | str, username: str, password: str, role: str = "viewer") -> dict:
    clean_user = username.strip().lower()
    clean_role = role.strip().lower()
    if len(clean_user) < 3:
        raise ValueError("Username must be at least 3 characters.")
    if len(password) < 6:
        raise ValueError("Password must be at least 6 characters.")
    if clean_role not in VALID_ROLES:
        raise ValueError(f"Role '{clean_role}' is invalid. Allowed: {sorted(VALID_ROLES)}.")

    pw_hash = hash_password(password)
    now_iso = _now_iso()
    conn = open_auth_db(db_path)
    try:
        cur = conn.execute(
            """
            INSERT INTO auth_users (username, password_hash, role, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (clean_user, pw_hash, clean_role, now_iso),
        )
        return {"id": cur.lastrowid, "username": clean_user, "role": clean_role}
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"Username '{clean_user}' already exists.") from exc
    finally:
        conn.close()


def authenticate_user(db_path: Path | str, username: str, password: str) -> dict | None:
    clean_user = username.strip().lower()
    conn = open_auth_db(db_path)
    try:
        row = conn.execute(
            "SELECT id, username, password_hash, role FROM auth_users WHERE username = ?",
            (clean_user,),
        ).fetchone()
        if not row or not verify_password(password, row["password_hash"]):
            return None
        return {"id": row["id"], "username": row["username"], "role": row["role"]}
    finally:
        conn.close()


def create_session(db_path: Path | str, user_id: int) -> str:
    raw_token = secrets.token_urlsafe(32)
    token_hash = _hash_token(raw_token)
    now = _now_utc()
    expires = now + timedelta(hours=SESSION_TTL_HOURS)
    conn = open_auth_db(db_path)
    try:
        conn.execute(
            """
            INSERT INTO auth_sessions (token_hash, user_id, expires_at, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (token_hash, user_id, expires.isoformat(), now.isoformat()),
        )
        return raw_token
    finally:
        conn.close()


def get_session_user(db_path: Path | str, raw_token: str | None) -> dict | None:
    if not raw_token:
        return None
    token_hash = _hash_token(raw_token)
    conn = open_auth_db(db_path)
    try:
        row = conn.execute(
            """
            SELECT u.id, u.username, u.role, s.expires_at
            FROM auth_sessions s
            JOIN auth_users u ON u.id = s.user_id
            WHERE s.token_hash = ?
            """,
            (token_hash,),
        ).fetchone()
        if not row:
            return None
        try:
            exp = datetime.fromisoformat(row["expires_at"])
        except Exception:
            conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,))
            return None
        if exp <= _now_utc():
            conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,))
            return None
        return {"id": row["id"], "username": row["username"], "role": row["role"]}
    finally:
        conn.close()


def delete_session(db_path: Path | str, raw_token: str | None) -> None:
    if not raw_token:
        return
    token_hash = _hash_token(raw_token)
    conn = open_auth_db(db_path)
    try:
        conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,))
    finally:
        conn.close()


def list_users(db_path: Path | str) -> list[dict]:
    """Returns all registered user accounts (never exposing password hashes)."""
    conn = open_auth_db(db_path)
    try:
        rows = conn.execute(
            """
            SELECT id, username, role, created_at
            FROM auth_users
            ORDER BY id ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def delete_user(
    db_path: Path | str,
    username: str,
    *,
    prevent_last_admin: bool = True,
) -> dict:
    """
    Atomically deletes a user account and revokes all of its active sessions.
    Raises KeyError if missing, or PermissionError if it is the last remaining admin.
    """
    clean_user = username.strip().lower()
    conn = open_auth_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        row = conn.execute(
            "SELECT id, username, role FROM auth_users WHERE username = ?",
            (clean_user,),
        ).fetchone()
        if not row:
            conn.execute("ROLLBACK;")
            raise KeyError(f"User '{clean_user}' not found.")

        if prevent_last_admin and row["role"] == "admin":
            admin_count = conn.execute(
                "SELECT COUNT(*) FROM auth_users WHERE role = 'admin'"
            ).fetchone()[0]
            if admin_count <= 1:
                conn.execute("ROLLBACK;")
                raise PermissionError("Cannot delete the last remaining admin account.")

        conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (row["id"],))
        conn.execute("DELETE FROM auth_users WHERE id = ?", (row["id"],))
        conn.execute("COMMIT;")
        return {"id": row["id"], "username": row["username"], "role": row["role"]}
    except Exception:
        try:
            conn.execute("ROLLBACK;")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def list_audit_logs(db_path: Path | str, limit: int = 50) -> list[dict]:
    conn = open_auth_db(db_path)
    try:
        rows = conn.execute(
            """
            SELECT id, ts_utc, username, client_ip, action, target_id, details
            FROM audit_logs
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
