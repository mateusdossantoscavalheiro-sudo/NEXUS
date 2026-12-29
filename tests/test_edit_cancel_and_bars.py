"""Tests for order editing, cancellation (with PRAXIS stop propagation), per-recipe bars, and DB migration."""

import json
from pathlib import Path
import sqlite3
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
from engine.rework_engine import process_op_completion
from engine.vigilia_advisor import VigiliaAdvisor

TRIO_TXT = """\
ORDER_ID=PED-2026-EDIT1
CUSTOMER=Viraldi Integrated
PRIORITY=2
DUE_DATE=2026-12-31T20:00:00Z
SPLIT_POLICY=SINGLE
MAX_REWORK_CYCLES=2
ITEMS=PART-A100:REC-FUR-01:8, PART-C300:REC-EST-01:12
"""

TRIO_EDITED_TXT = """\
ORDER_ID=PED-2026-EDIT1
CUSTOMER=Viraldi Updated GmbH
PRIORITY=1
DUE_DATE=2026-12-31T20:00:00Z
SPLIT_POLICY=SINGLE
MAX_REWORK_CYCLES=3
ITEMS=PART-A100:REC-FUR-01:5, PART-B200:REC-USI-01:7, PART-C300:REC-EST-01:10
"""


def _make_client(tmp_path: Path, bridge: PraxisBridge | None = None) -> TestClient:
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
    nexus_app.CONFIG.bridge = bridge or PraxisBridge(mock_enabled=True)
    client = TestClient(nexus_app.app)
    r = client.post("/api/v1/auth/setup", json={"username": "adm", "password": "AdminPassword!1"})
    assert r.status_code == 200
    return client


def test_legacy_db_migration_adds_cancel_reason_and_updated_at(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE customer_orders (
            order_id TEXT PRIMARY KEY,
            customer TEXT NOT NULL,
            sku TEXT NOT NULL,
            recipe_code TEXT NOT NULL,
            target_quantity INTEGER NOT NULL,
            priority INTEGER NOT NULL DEFAULT 3,
            due_date TEXT NOT NULL,
            split_policy TEXT NOT NULL DEFAULT 'AUTO',
            max_rework_cycles INTEGER NOT NULL DEFAULT 3,
            rework_cycles_used INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'RECEIVED',
            plan_rationale TEXT,
            vigilia_initial_snapshot TEXT,
            raw_txt_content TEXT,
            notes TEXT,
            created_at TEXT NOT NULL,
            completed_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()

    init_erp_db(db_path)
    conn = sqlite3.connect(db_path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(customer_orders)").fetchall()}
    conn.close()
    assert "cancel_reason" in cols
    assert "updated_at" in cols


def test_edit_before_dispatch_per_recipe_progress_and_block_after_dispatch(tmp_path: Path) -> None:
    client = _make_client(tmp_path)

    up = client.post("/api/v1/orders/upload-txt", json={"content": TRIO_TXT})
    assert up.status_code == 200
    assert len(up.json()["work_orders"]) == 2

    # Edit order while PLANNED -> now 3 recipes (bars)
    edited = client.put("/api/v1/orders/PED-2026-EDIT1", json={"content": TRIO_EDITED_TXT})
    assert edited.status_code == 200
    assert len(edited.json()["work_orders"]) == 3

    orders = client.get("/api/v1/orders").json()["orders"]
    row = next(o for o in orders if o["order_id"] == "PED-2026-EDIT1")
    assert row["customer"] == "Viraldi Updated GmbH"
    assert row["target_quantity"] == 22
    assert [(r["recipe_code"], r["target_qty"], r["ok_qty"]) for r in row["recipe_progress"]] == [
        ("REC-EST-01", 10, 0),
        ("REC-FUR-01", 5, 0),
        ("REC-USI-01", 7, 0),
    ]

    # Mismatched ORDER_ID rejected with 422
    bad_id = client.put(
        "/api/v1/orders/PED-2026-EDIT1",
        json={"content": TRIO_EDITED_TXT.replace("PED-2026-EDIT1", "PED-OTHER-999")},
    )
    assert bad_id.status_code == 422

    # Dispatch -> subsequent edit blocked with 409
    assert client.post("/api/v1/orders/PED-2026-EDIT1/dispatch", json={}).status_code == 200
    blocked = client.put("/api/v1/orders/PED-2026-EDIT1", json={"content": TRIO_EDITED_TXT})
    assert blocked.status_code == 409


def test_cancel_planned_and_live_praxis_propagation(tmp_path: Path) -> None:
    calls: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(
                200,
                json={"username": "nexus", "role": "operator"},
                headers={"Set-Cookie": "praxis_session=tok-cancel; Path=/; HttpOnly"},
            )
        if request.method == "POST" and request.url.path == "/api/work-orders":
            body = json.loads(request.content.decode("utf-8"))
            wo_id = "OP-0101" if body["recipe_id"] == "REC-FUR-01" else "OP-0102"
            st = "QUEUED" if wo_id == "OP-0102" else "RUNNING"
            return httpx.Response(200, json={"work_order_id": wo_id, "status": st})
        if request.method == "DELETE" and request.url.path == "/api/work-orders/OP-0102":
            calls.append(("DELETE", request.url.path, None))
            return httpx.Response(200, json={"deleted": True})
        if request.method == "POST" and request.url.path == "/api/work-orders/OP-0101/close":
            body = json.loads(request.content.decode("utf-8"))
            calls.append(("POST", request.url.path, body))
            return httpx.Response(200, json={"work_order_id": "OP-0101", "status": body["status"]})
        return httpx.Response(404)

    bridge = PraxisBridge(
        base_url="http://praxis.local:8003",
        username="nexus",
        password="secret",
        mock_enabled=False,
        transport=httpx.MockTransport(handler),
    )
    client = _make_client(tmp_path, bridge=bridge)

    # Cancel rejected without mandatory reason (>= 3 chars)
    client.post("/api/v1/orders/upload-txt", json={"content": TRIO_TXT})
    assert (
        client.post("/api/v1/orders/PED-2026-EDIT1/cancel", json={"reason": "ab", "mode": "ABORTED"}).status_code
        == 400
    )

    # Dispatch both OPs (OP-0101 RUNNING, OP-0102 QUEUED) then cancel mid-production
    disp = client.post("/api/v1/orders/PED-2026-EDIT1/dispatch", json={})
    assert disp.status_code == 200
    cancel = client.post(
        "/api/v1/orders/PED-2026-EDIT1/cancel",
        json={"reason": "PRIORITY_CHANGE", "mode": "SHORT_CLOSED"},
    )
    assert cancel.status_code == 200
    assert cancel.json()["status"] == "CANCELLED"
    assert cancel.json()["cancel_reason"] == "PRIORITY_CHANGE"
    # Critical ordering guarantee: QUEUED OP-0102 MUST be deleted BEFORE RUNNING OP-0101 is closed!
    assert calls == [
        ("DELETE", "/api/work-orders/OP-0102", None),
        ("POST", "/api/work-orders/OP-0101/close", {"status": "SHORT_CLOSED", "reason": "PRIORITY_CHANGE"}),
    ]
    # Audit log must explicitly record exact PRAXIS action per OP
    audit_rows = client.get("/api/v1/audit").json()["logs"]
    cancel_audit = next(a for a in audit_rows if a["action"] == "order_cancel")
    assert "OP-0102:PRAXIS_DELETED" in cancel_audit["details"]
    assert "OP-0101:PRAXIS_CLOSED" in cancel_audit["details"]

    # External SHORT_CLOSED must NOT spawn rework
    det = client.get("/api/v1/orders/PED-2026-EDIT1").json()
    assert det["order"]["status"] == "CANCELLED"
    assert det["order"]["cancel_reason"] == "PRIORITY_CHANGE"
    assert client.post("/api/v1/orders/PED-2026-EDIT1/cancel", json={"reason": "AGAIN"}).status_code == 409


def test_external_praxis_short_close_does_not_auto_rework(tmp_path: Path) -> None:
    db_path = tmp_path / "erp.db"
    init_erp_db(db_path)
    from engine.order_parser import parse_order_text
    from engine.planner import create_order_plan
    from engine.vigilia_advisor import build_fallback_snapshot

    order = parse_order_text(
        "ORDER_ID=PED-EXT-STOP\nCUSTOMER=Viraldi\nSKU=PART-C300\nRECIPE_CODE=REC-EST-01\nQUANTITY=5\nDUE_DATE=2026-12-31T20:00:00Z\nSPLIT_POLICY=SINGLE\n"
    )
    create_order_plan(db_path, order, build_fallback_snapshot("offline"))
    out = process_op_completion(
        db_path,
        "OP-PED-EXT-STOP-01",
        ok_qty=2,
        nok_qty=0,
        execution_time_sec=20.0,
        praxis_status="SHORT_CLOSED",
    )
    assert out["order_status"] == "CANCELLED"
    assert out["rework_op"] is None


def test_realistic_benchmark_fault_rates_and_high_risk_drift() -> None:
    from engine.praxis_bridge import resolve_effective_fault_rate

    assert resolve_effective_fault_rate("REC-FUR-01", "NOMINAL") == 0.045
    assert resolve_effective_fault_rate("REC-USI-01", "NOMINAL") == 0.06
    assert resolve_effective_fault_rate("REC-EST-01", "NOMINAL") == 0.04

    assert resolve_effective_fault_rate("REC-FUR-01", "HIGH") == 0.081
    assert resolve_effective_fault_rate("REC-USI-01", "HIGH") == 0.108
    assert resolve_effective_fault_rate("REC-EST-01", "HIGH") == 0.072

    # Explicit override is always respected
    assert resolve_effective_fault_rate("REC-FUR-01", "HIGH", explicit_fault_rate=0.0) == 0.0
    assert resolve_effective_fault_rate("REC-FUR-01", "NOMINAL", explicit_fault_rate=0.25) == 0.25
