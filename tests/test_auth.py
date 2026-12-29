"""Phase 1 tests for NEXUS hardened authentication, RBAC, sessions, and audit logs."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dashboard import auth


@pytest.fixture()
def auth_db(tmp_path: Path) -> Path:
    auth.reset_rate_limits()
    db_path = tmp_path / "nexus_auth.db"
    auth.init_auth_db(db_path)
    return db_path


def test_atomic_initial_setup_and_lockout(auth_db: Path) -> None:
    assert auth.needs_initial_setup(auth_db) is True

    admin = auth.setup_first_user(auth_db, "AdminUser", "supersecret123", "127.0.0.1")
    assert admin["username"] == "adminuser"
    assert admin["role"] == "admin"
    assert auth.needs_initial_setup(auth_db) is False

    # Second setup attempt must fail permanently
    with pytest.raises(PermissionError):
        auth.setup_first_user(auth_db, "attacker", "password123", "198.51.100.10")

    logs = auth.list_audit_logs(auth_db)
    assert len(logs) == 1
    assert logs[0]["action"] == "setup"
    assert logs[0]["username"] == "adminuser"


def test_password_hashing_and_session_storage(auth_db: Path) -> None:
    admin = auth.setup_first_user(auth_db, "ops_admin", "StrongPass!9", "127.0.0.1")
    assert auth.authenticate_user(auth_db, "ops_admin", "WrongPass") is None
    authenticated = auth.authenticate_user(auth_db, "OPS_ADMIN", "StrongPass!9")
    assert authenticated is not None
    assert authenticated["id"] == admin["id"]

    # Raw token must never be stored in SQLite
    raw_token = auth.create_session(auth_db, admin["id"])
    conn = auth.open_auth_db(auth_db)
    try:
        stored_hashes = [
            r["token_hash"]
            for r in conn.execute("SELECT token_hash FROM auth_sessions").fetchall()
        ]
    finally:
        conn.close()
    assert raw_token not in stored_hashes
    assert len(stored_hashes[0]) == 64  # SHA-256 hex digest

    session_user = auth.get_session_user(auth_db, raw_token)
    assert session_user is not None
    assert session_user["username"] == "ops_admin"

    # Expired session must be rejected and cleaned up
    conn = auth.open_auth_db(auth_db)
    try:
        expired_ts = (datetime.now(tz=timezone.utc) - timedelta(seconds=5)).isoformat()
        conn.execute("UPDATE auth_sessions SET expires_at = ?", (expired_ts,))
    finally:
        conn.close()
    assert auth.get_session_user(auth_db, raw_token) is None

    # Logout deletes session
    token2 = auth.create_session(auth_db, admin["id"])
    assert auth.get_session_user(auth_db, token2) is not None
    auth.delete_session(auth_db, token2)
    assert auth.get_session_user(auth_db, token2) is None


def test_create_user_roles_and_duplicates(auth_db: Path) -> None:
    planner = auth.create_user(auth_db, "planner_1", "PlanPass!1", role="planner")
    assert planner["role"] == "planner"
    viewer = auth.create_user(auth_db, "viewer_1", "ViewPass!1", role="viewer")
    assert viewer["role"] == "viewer"

    with pytest.raises(ValueError):
        auth.create_user(auth_db, "planner_1", "OtherPass!1", role="admin")

    with pytest.raises(ValueError):
        auth.create_user(auth_db, "badrole", "GoodPass!1", role="superuser")


def test_rate_limit_proxy_headers_and_service_token() -> None:
    auth.reset_rate_limits()
    for _ in range(5):
        assert auth.check_rate_limit("203.0.113.5", "admin") is True
    assert auth.check_rate_limit("203.0.113.5", "admin") is False
    # Different user/IP pair is unaffected
    assert auth.check_rate_limit("203.0.113.5", "planner") is True
    auth.clear_rate_limit("203.0.113.5", "admin")
    assert auth.check_rate_limit("203.0.113.5", "admin") is True

    # Trust CF-Connecting-IP only from loopback proxy
    assert (
        auth.get_client_ip("127.0.0.1", {"cf-connecting-ip": "198.51.100.7"})
        == "198.51.100.7"
    )
    assert (
        auth.get_client_ip("10.0.0.5", {"cf-connecting-ip": "198.51.100.7"})
        == "10.0.0.5"
    )

    assert auth.verify_service_token("secret-token-1", "secret-token-1") is True
    assert auth.verify_service_token("wrong", "secret-token-1") is False
    assert auth.verify_service_token("", "") is False
