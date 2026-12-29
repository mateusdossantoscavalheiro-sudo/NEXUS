"""Phase 4 integration tests for NEXUS FastAPI backend, RBAC, security headers, and i18n assets."""

import json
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

VALID_ORDER = """\
ORDER_ID=PED-2026-0777
CUSTOMER=Viraldi Automotive
SKU=PART-A100
RECIPE_CODE=REC-FUR-01
QUANTITY=20
PRIORITY=1
DUE_DATE=2026-12-30T18:00:00Z
SPLIT_POLICY=SINGLE
MAX_REWORK_CYCLES=3
NOTES=End-to-end API test
"""


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    auth.reset_rate_limits()
    erp_db = tmp_path / "nexus_erp.db"
    auth_db = tmp_path / "nexus_auth.db"
    init_erp_db(erp_db)
    auth.init_auth_db(auth_db)

    nexus_app.CONFIG.erp_db = erp_db
    nexus_app.CONFIG.auth_db = auth_db
    nexus_app.CONFIG.callback_token = "svc-secret-token"
    nexus_app.CONFIG.advisor = VigiliaAdvisor(
        base_url="http://vigilia.offline",
        transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectError("offline"))),
    )
    nexus_app.CONFIG.bridge = PraxisBridge(mock_enabled=True)
    return TestClient(nexus_app.app)


def test_security_headers_and_static_i18n_parity(client: TestClient) -> None:
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert health.headers["x-content-type-options"] == "nosniff"
    assert health.headers["x-frame-options"] == "DENY"
    assert "content-security-policy" in health.headers

    page = client.get("/")
    assert page.status_code == 200
    assert "NEXUS — Level 4 Order Orchestrator" in page.text

    # All 4 i18n bundles must share identical key sets
    base_keys = None
    for code in ("en", "pt-BR", "de", "es"):
        res = client.get(f"/static/i18n/{code}.json")
        assert res.status_code == 200
        bundle = json.loads(res.text)
        if base_keys is None:
            base_keys = set(bundle.keys())
        else:
            assert set(bundle.keys()) == base_keys, f"Key mismatch in {code}.json"


def test_full_api_flow_rbac_and_callback_security(client: TestClient) -> None:
    # Protected routes reject unauthenticated access
    assert client.get("/api/v1/orders").status_code == 401
    assert client.get("/api/v1/vigilia/health").status_code == 401

    # Initial setup
    status_before = client.get("/api/v1/auth/status").json()
    assert status_before["needs_setup"] is True

    setup_r = client.post("/api/v1/auth/setup", json={"username": "boss", "password": "AdminPassword!1"})
    assert setup_r.status_code == 200
    assert setup_r.json()["role"] == "admin"

    # Setup locks permanently
    assert client.post("/api/v1/auth/setup", json={"username": "evil", "password": "EvilPassword!1"}).status_code == 403

    # Upload malformed .txt -> 422
    bad_upload = client.post(
        "/api/v1/orders/upload-txt",
        files={"file": ("bad.txt", b"ORDER_ID=BAD\n", "text/plain")},
    )
    assert bad_upload.status_code == 422

    # Upload valid .txt -> 200 (FALLBACK NOMINAL)
    ok_upload = client.post(
        "/api/v1/orders/upload-txt",
        files={"file": ("order.txt", VALID_ORDER.encode("utf-8"), "text/plain")},
    )
    assert ok_upload.status_code == 200
    plan = ok_upload.json()
    assert plan["order_id"] == "PED-2026-0777"
    assert plan["source_status"] == "FALLBACK"
    assert len(plan["work_orders"]) == 1
    primary_op = plan["work_orders"][0]["op_id"]

    # Duplicate order -> 409
    dup = client.post("/api/v1/orders/upload-txt", json={"content": VALID_ORDER})
    assert dup.status_code == 409

    # Dispatch PRIMARY
    disp = client.post("/api/v1/orders/PED-2026-0777/dispatch", json={})
    assert disp.status_code == 200
    assert disp.json()["dispatched_count"] == 1

    # Complete PRIMARY with 15 OK / 5 NOK via mock endpoint -> auto REWORK 5 pcs
    comp1 = client.post(
        "/api/v1/mock/complete",
        json={"op_id": primary_op, "ok_qty": 15, "nok_qty": 5, "execution_time_sec": 35.0},
    )
    assert comp1.status_code == 200
    rw_op = comp1.json()["rework_op"]["op_id"]
    assert comp1.json()["order_status"] == "REWORKING"

    # Dispatch REWORK and complete via service-token callback
    disp2 = client.post("/api/v1/orders/PED-2026-0777/dispatch", json={})
    assert disp2.status_code == 200
    assert disp2.json()["dispatched"][0]["op_id"] == rw_op

    # Bad service token rejected when logged out
    client.post("/api/v1/auth/logout")
    bad_cb = client.post(
        "/api/v1/praxis/callback",
        json={"op_id": rw_op, "ok_qty": 5, "nok_qty": 0, "execution_time_sec": 9.5},
        headers={"X-Service-Token": "wrong"},
    )
    assert bad_cb.status_code == 401

    good_cb = client.post(
        "/api/v1/praxis/callback",
        json={"op_id": rw_op, "ok_qty": 5, "nok_qty": 0, "execution_time_sec": 9.5},
        headers={"X-Service-Token": "svc-secret-token"},
    )
    assert good_cb.status_code == 200
    assert good_cb.json()["order_status"] == "COMPLETED"
    assert good_cb.json()["receipt_id"] == "RCP-PED-2026-0777"

    # Create viewer account and verify RBAC read-only restriction
    auth.create_user(nexus_app.CONFIG.auth_db, "viewer1", "ViewerPass!1", role="viewer")
    v_login = client.post("/api/v1/auth/login", json={"username": "viewer1", "password": "ViewerPass!1"})
    assert v_login.status_code == 200

    # Viewer CAN read receipts (JSON + HTML)
    rcp_json = client.get("/api/v1/orders/PED-2026-0777/receipt")
    assert rcp_json.status_code == 200
    assert rcp_json.json()["order_summary"]["delivered_ok_qty"] == 20

    rcp_html = client.get("/api/v1/orders/PED-2026-0777/receipt/print")
    assert rcp_html.status_code == 200
    assert "NEXUS // FULFILLMENT RECEIPT" in rcp_html.text

    # Viewer CANNOT upload or dispatch
    assert client.post("/api/v1/orders/upload-txt", json={"content": VALID_ORDER}).status_code == 403
    assert client.post("/api/v1/orders/PED-2026-0777/dispatch", json={}).status_code == 403
