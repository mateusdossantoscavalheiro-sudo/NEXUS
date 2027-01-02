"""Tests for NEXUS user management: admin list/create/delete and loopback login self-service."""

from pathlib import Path
import sys

from fastapi.testclient import TestClient
import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dashboard import app as nexus_app
from dashboard import auth
from engine.db import init_erp_db
from engine.praxis_bridge import PraxisBridge
from engine.vigilia_advisor import VigiliaAdvisor


def _setup_app(tmp_path: Path) -> None:
    auth.reset_rate_limits()
    erp_db = tmp_path / "nexus_erp.db"
    auth_db = tmp_path / "nexus_auth.db"
    init_erp_db(erp_db)
    auth.init_auth_db(auth_db)
    nexus_app.CONFIG.erp_db = erp_db
    nexus_app.CONFIG.auth_db = auth_db
    nexus_app.CONFIG.advisor = VigiliaAdvisor(
        base_url="http://vigilia.offline",
        transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectError("offline"))),
    )
    nexus_app.CONFIG.bridge = PraxisBridge(mock_enabled=True)


def test_is_local_request_blocks_proxy_and_remote() -> None:
    assert auth.is_local_request("127.0.0.1", {}) is True
    assert auth.is_local_request("::1", {}) is True
    assert auth.is_local_request("127.0.0.1", {"cf-connecting-ip": "203.0.113.9"}) is False
    assert auth.is_local_request("127.0.0.1", {"x-forwarded-for": "198.51.100.4"}) is False
    assert auth.is_local_request("127.0.0.1", {"forwarded": "for=198.51.100.4"}) is False
    assert auth.is_local_request("192.168.1.50", {}) is False
    assert auth.is_local_request("testclient", {}) is False


def test_loopback_register_and_delete_self(tmp_path: Path) -> None:
    _setup_app(tmp_path)
    local = TestClient(nexus_app.app, client=("127.0.0.1", 50000))
    remote = TestClient(nexus_app.app, client=("198.51.100.25", 50000))

    # Loopback registration works right from the login screen even on a fresh empty DB
    assert (
        remote.post("/api/v1/auth/register", json={"username": "evil_first", "password": "Password!1", "role": "admin"}).status_code
        == 403
    )
    first_adm = local.post("/api/v1/auth/register", json={"username": "adm", "password": "AdminPassword!1", "role": "admin"})
    assert first_adm.status_code == 200
    assert first_adm.json()["role"] == "admin"

    # External / proxied requests must be blocked with 403
    assert (
        remote.post("/api/v1/auth/register", json={"username": "dromos", "password": "ViewerPass!1", "role": "viewer"}).status_code
        == 403
    )
    assert (
        local.post(
            "/api/v1/auth/register",
            json={"username": "dromos", "password": "ViewerPass!1", "role": "viewer"},
            headers={"CF-Connecting-IP": "203.0.113.10"},
        ).status_code
        == 403
    )
    assert local.get("/api/v1/auth/status", headers={"X-Forwarded-For": "203.0.113.10"}).json()["local_registration_enabled"] is False
    assert local.get("/api/v1/auth/status").json()["local_registration_enabled"] is True

    # Loopback registration succeeds for viewer account
    reg = local.post(
        "/api/v1/auth/register",
        json={"username": "dromos_view", "password": "ViewerPass!1", "role": "viewer"},
    )
    assert reg.status_code == 200
    assert reg.json()["username"] == "dromos_view"
    assert reg.json()["role"] == "viewer"

    # Cannot delete last remaining admin
    assert (
        local.post("/api/v1/auth/delete-self", json={"username": "adm", "password": "AdminPassword!1"}).status_code
        == 409
    )

    # Wrong password rejected
    assert (
        local.post("/api/v1/auth/delete-self", json={"username": "dromos_view", "password": "WrongPassword"}).status_code
        == 401
    )

    # Delete-self blocked over proxy header
    assert (
        local.post(
            "/api/v1/auth/delete-self",
            json={"username": "dromos_view", "password": "ViewerPass!1"},
            headers={"CF-Connecting-IP": "203.0.113.10"},
        ).status_code
        == 403
    )

    # Delete-self succeeds with valid password and revokes active login
    assert (
        local.post("/api/v1/auth/delete-self", json={"username": "dromos_view", "password": "ViewerPass!1"}).status_code
        == 200
    )
    assert (
        local.post("/api/v1/auth/login", json={"username": "dromos_view", "password": "ViewerPass!1"}).status_code
        == 401
    )


def test_admin_users_list_create_delete_and_session_revocation(tmp_path: Path) -> None:
    _setup_app(tmp_path)
    admin_client = TestClient(nexus_app.app, client=("127.0.0.1", 50001))
    viewer_client = TestClient(nexus_app.app, client=("127.0.0.1", 50002))

    assert admin_client.post("/api/v1/auth/setup", json={"username": "adm", "password": "AdminPassword!1"}).status_code == 200

    # Create viewer & verify non-admin cannot access /api/v1/users
    cr = admin_client.post(
        "/api/v1/users",
        json={"username": "dromos_ro", "password": "ViewerPass!1", "role": "viewer"},
    )
    assert cr.status_code == 200

    users_list = admin_client.get("/api/v1/users")
    assert users_list.status_code == 200
    users = users_list.json()["users"]
    assert {u["username"] for u in users} == {"adm", "dromos_ro"}
    assert all("password_hash" not in u for u in users)

    assert viewer_client.post("/api/v1/auth/login", json={"username": "dromos_ro", "password": "ViewerPass!1"}).status_code == 200
    assert viewer_client.get("/api/v1/users").status_code == 403
    assert viewer_client.delete("/api/v1/users/adm").status_code == 403

    # Admin cannot delete self
    assert admin_client.delete("/api/v1/users/adm").status_code == 409

    # Admin deletes viewer -> viewer's active session is immediately revoked (401)
    assert admin_client.delete("/api/v1/users/dromos_ro").status_code == 200
    assert viewer_client.get("/api/v1/orders").status_code == 401
    assert admin_client.delete("/api/v1/users/dromos_ro").status_code == 404
