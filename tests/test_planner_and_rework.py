"""Phase 2 & 3 tests: VIGILIA advisor, batch splitter, PRAXIS bridge, rework engine, and receipts."""

from pathlib import Path
import sys

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine.db import init_erp_db, open_erp_db
from engine.order_parser import parse_order_text
from engine.planner import compute_batch_sizes, create_order_plan
from engine.praxis_bridge import PraxisBridge
from engine.receipt_generator import get_receipt, render_receipt_html
from engine.rework_engine import process_op_completion
from engine.vigilia_advisor import (
    VigiliaAdvisor,
    build_fallback_snapshot,
    evaluate_snapshot,
    record_telemetry_sample,
)


def _sample_order(
    order_id: str = "PED-2026-0042",
    quantity: int = 20,
    priority: int = 1,
    split_policy: str = "AUTO",
    max_rework_cycles: int = 3,
    customer: str = "Viraldi Automotive",
):
    return parse_order_text(
        f"""
        ORDER_ID={order_id}
        CUSTOMER={customer}
        SKU=PART-A100
        RECIPE_CODE=REC-FUR-01
        QUANTITY={quantity}
        PRIORITY={priority}
        DUE_DATE=2026-12-30T18:00:00Z
        SPLIT_POLICY={split_policy}
        MAX_REWORK_CYCLES={max_rework_cycles}
        """
    )


def _vigilia_payloads(
    oee: float = 84.5,
    anomaly: float = 28.0,
    temp: float = 49.0,
    vib: float = 2.1,
    online_state: str = "ONLINE",
    status: str = "RUN",
):
    overview = {
        "devices": [
            {
                "device_id": "press_01",
                "online_state": online_state,
                "latest": {
                    "status": status,
                    "temperature_c": temp,
                    "vibration_mm_s": vib,
                },
            }
        ]
    }
    oee_data = {"devices": [{"device_id": "press_01", "oee": oee}]}
    ml_data = {
        "devices": [
            {
                "device_id": "press_01",
                "anomaly_score": anomaly,
                "severity": "CRITICAL" if anomaly >= 80 else "WARNING" if anomaly >= 50 else "NORMAL",
            }
        ]
    }
    return overview, oee_data, ml_data


@pytest.fixture()
def erp_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "nexus_erp.db"
    init_erp_db(db_path)
    return db_path


# ─── Phase 2: VIGILIA Advisor & Planner ──────────────────────────────────────
def test_vigilia_advisor_risk_evaluation() -> None:
    nominal = evaluate_snapshot(*_vigilia_payloads(oee=86.0, anomaly=25.0))
    assert nominal.source_status == "LIVE"
    assert nominal.risk_level == "NOMINAL"
    assert nominal.avg_oee_pct == 86.0
    assert nominal.max_anomaly_score == 25.0

    high_anom = evaluate_snapshot(*_vigilia_payloads(oee=88.0, anomaly=65.0))
    assert high_anom.risk_level == "HIGH"
    assert "anomaly_score=65.0" in high_anom.reason

    low_oee = evaluate_snapshot(*_vigilia_payloads(oee=70.0, anomaly=20.0))
    assert low_oee.risk_level == "HIGH"
    assert "avg_oee=70.0%" in low_oee.reason

    offline = evaluate_snapshot(*_vigilia_payloads(oee=90.0, anomaly=10.0, online_state="OFFLINE"))
    assert offline.risk_level == "HIGH"
    assert offline.fault_or_offline_assets == ["press_01(OFFLINE)"]


def _get_cookie(request: httpx.Request, name: str) -> str | None:
    raw = request.headers.get("cookie", "")
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            if k == name:
                return v
    return None


def test_vigilia_advisor_cookie_reuse_and_relogin_on_401() -> None:
    state = {"logins": 0, "token": "tok-1", "force_expire_once": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/login":
            state["logins"] += 1
            state["token"] = f"tok-{state['logins']}"
            return httpx.Response(
                200,
                json={"authenticated": True},
                headers={"Set-Cookie": f"vigilia_session={state['token']}; Path=/; HttpOnly"},
            )
        cookie = _get_cookie(request, "vigilia_session")
        if cookie != state["token"] or state["force_expire_once"]:
            state["force_expire_once"] = False
            return httpx.Response(401, json={"detail": "Authentication required"})
        ov, oee, ml = _vigilia_payloads(oee=81.0, anomaly=33.0)
        if request.url.path == "/api/v1/overview":
            return httpx.Response(200, json=ov)
        if request.url.path == "/api/v1/oee":
            return httpx.Response(200, json=oee)
        if request.url.path == "/api/v1/ml/anomaly":
            return httpx.Response(200, json=ml)
        return httpx.Response(404)

    advisor = VigiliaAdvisor(
        base_url="http://vigilia.local",
        username="viewer_bot",
        password="secret",
        transport=httpx.MockTransport(handler),
    )

    snap1 = advisor.get_health_snapshot()
    snap2 = advisor.get_health_snapshot()
    assert snap1.source_status == "LIVE"
    assert snap2.source_status == "LIVE"
    assert state["logins"] == 1  # Cookie reused!

    state["force_expire_once"] = True
    snap3 = advisor.get_health_snapshot()
    assert snap3.source_status == "LIVE"
    assert state["logins"] == 2  # Re-authenticated once after 401


def test_vigilia_advisor_timeout_returns_fallback() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Timed out", request=request)

    advisor = VigiliaAdvisor(
        base_url="http://vigilia.local",
        timeout_sec=1.5,
        transport=httpx.MockTransport(timeout_handler),
    )
    snap = advisor.get_health_snapshot()
    assert snap.source_status == "FALLBACK"
    assert snap.risk_level == "NOMINAL"
    assert "timed out" in snap.reason.lower()


@pytest.mark.parametrize(
    "qty,policy,risk,expected",
    [
        (20, "AUTO", "HIGH", [10, 10]),
        (25, "AUTO", "HIGH", [9, 8, 8]),
        (12, "AUTO", "NOMINAL", [12]),
        (20, "AUTO", "NOMINAL", [10, 10]),
        (31, "AUTO", "NOMINAL", [11, 10, 10]),
        (20, "SINGLE", "HIGH", [20]),
        (12, "FORCE_SPLIT", "NOMINAL", [6, 6]),
        (1, "FORCE_SPLIT", "HIGH", [1]),
    ],
)
def test_batch_split_rules(qty: int, policy: str, risk: str, expected: list[int]) -> None:
    sizes, rationale = compute_batch_sizes(qty, policy, risk)
    assert sizes == expected
    assert sum(sizes) == qty
    assert rationale


def test_create_order_plan_persists_high_risk_and_fallback(erp_db: Path) -> None:
    high_snap = evaluate_snapshot(*_vigilia_payloads(oee=72.0, anomaly=68.0))
    plan = create_order_plan(erp_db, _sample_order("PED-2026-0042", 20), high_snap)
    assert plan["status"] == "PLANNED"
    assert plan["risk_level"] == "HIGH"
    assert [w["target_qty"] for w in plan["work_orders"]] == [10, 10]
    assert "HIGH plant risk" in plan["plan_rationale"]

    # Duplicate order_id must fail cleanly
    with pytest.raises(ValueError):
        create_order_plan(erp_db, _sample_order("PED-2026-0042", 20), high_snap)

    # Fallback snapshot still plans cleanly
    fb_snap = build_fallback_snapshot("VIGILIA offline")
    fb_plan = create_order_plan(erp_db, _sample_order("PED-2026-0043", 12), fb_snap)
    assert fb_plan["source_status"] == "FALLBACK"
    assert fb_plan["risk_level"] == "NOMINAL"
    assert [w["target_qty"] for w in fb_plan["work_orders"]] == [12]


# ─── Phase 3: PRAXIS Bridge, Rework Engine & Receipts ────────────────────────
def test_full_mock_rework_and_receipt_flow(erp_db: Path) -> None:
    # Single 20-piece order returning 15 OK / 5 NOK -> auto REWORK 5 pcs -> 5 OK -> Receipt
    snap = evaluate_snapshot(*_vigilia_payloads(oee=82.0, anomaly=40.0, temp=50.5, vib=2.0))
    order = _sample_order(
        "PED-2026-0050",
        quantity=20,
        split_policy="SINGLE",
        customer='Viraldi <script>alert(1)</script>',
    )
    create_order_plan(erp_db, order, snap)
    record_telemetry_sample(
        erp_db,
        "PED-2026-0050",
        evaluate_snapshot(*_vigilia_payloads(oee=86.0, anomaly=55.0, temp=52.5, vib=2.4)),
    )

    bridge = PraxisBridge(mock_enabled=True)
    dispatch = bridge.dispatch_order(erp_db, "PED-2026-0050")
    assert dispatch["mode"] == "MOCK"
    assert dispatch["dispatched_count"] == 1
    primary_op_id = dispatch["dispatched"][0]["op_id"]

    # Complete PRIMARY with 15 OK / 5 NOK
    outcome1 = bridge.mock.complete(erp_db, primary_op_id, ok_qty=15, nok_qty=5, execution_time_sec=40.0)
    assert outcome1["order_status"] == "REWORKING"
    assert outcome1["deficit"] == 5
    assert outcome1["rework_op"] is not None
    rework_op_id = outcome1["rework_op"]["op_id"]
    assert outcome1["rework_op"]["op_type"] == "REWORK"
    assert outcome1["rework_op"]["dispatch_mode"] == "IMMEDIATE"
    assert outcome1["rework_op"]["target_qty"] == 5

    # Idempotency: re-delivering the same PRIMARY completion must not duplicate rework
    dup_outcome = process_op_completion(erp_db, primary_op_id, ok_qty=15, nok_qty=5, execution_time_sec=40.0)
    assert dup_outcome["idempotent_skip"] is True
    assert dup_outcome["rework_op"] is None

    # Dispatch and complete REWORK OP with 5 OK / 0 NOK
    rw_dispatch = bridge.dispatch_order(erp_db, "PED-2026-0050")
    assert rw_dispatch["dispatched_count"] == 1
    assert rw_dispatch["dispatched"][0]["op_id"] == rework_op_id

    outcome2 = bridge.mock.complete(erp_db, rework_op_id, ok_qty=5, nok_qty=0, execution_time_sec=11.5)
    assert outcome2["order_status"] == "COMPLETED"
    assert outcome2["total_ok"] == 20
    assert outcome2["total_nok"] == 5
    assert outcome2["receipt_id"] == "RCP-PED-2026-0050"

    receipt = get_receipt(erp_db, "PED-2026-0050")
    assert receipt is not None
    assert receipt["order_summary"]["delivered_ok_qty"] == 20
    assert receipt["order_summary"]["total_nok_qty"] == 5
    assert receipt["order_summary"]["rework_rate_pct"] == 20.0
    assert receipt["order_summary"]["rework_cycles_used"] == 1
    assert len(receipt["execution_breakdown"]) == 2
    assert receipt["plant_health_context"]["source_status"] == "LIVE"
    assert receipt["plant_health_context"]["sample_count"] == 2
    assert receipt["plant_health_context"]["avg_oee_pct"] == 84.0
    assert receipt["plant_health_context"]["avg_temperature_c"] == 51.5
    assert receipt["plant_health_context"]["avg_vibration_mm_s"] == 2.2
    assert receipt["plant_health_context"]["peak_anomaly_score"] == 55.0

    html_doc = render_receipt_html(receipt)
    assert "NEXUS // FULFILLMENT RECEIPT" in html_doc
    assert "<script>alert(1)</script>" not in html_doc
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_doc


def test_split_order_waits_for_sibling_and_enforces_rework_limit(erp_db: Path) -> None:
    snap = evaluate_snapshot(*_vigilia_payloads(oee=65.0, anomaly=70.0))
    create_order_plan(erp_db, _sample_order("PED-2026-0060", quantity=20, max_rework_cycles=1), snap)

    bridge = PraxisBridge(mock_enabled=True)
    d = bridge.dispatch_order(erp_db, "PED-2026-0060")
    op1, op2 = d["dispatched"][0]["op_id"], d["dispatched"][1]["op_id"]

    # OP1 finishes with scrap while OP2 is still in-flight -> wait, no rework yet
    out1 = bridge.mock.complete(erp_db, op1, ok_qty=8, nok_qty=2)
    assert out1["order_status"] == "IN_PRODUCTION"
    assert out1["rework_op"] is None

    # OP2 finishes with scrap -> consolidated deficit = 20 - 15 = 5 -> spawns 1 rework cycle
    out2 = bridge.mock.complete(erp_db, op2, ok_qty=7, nok_qty=3)
    assert out2["order_status"] == "REWORKING"
    assert out2["rework_op"]["target_qty"] == 5

    # Rework still falls short (3 OK / 2 NOK) and max_rework_cycles=1 is exhausted -> HOLD_QUALITY_ALERT
    rw_id = out2["rework_op"]["op_id"]
    out3 = bridge.mock.complete(erp_db, rw_id, ok_qty=3, nok_qty=2)
    assert out3["order_status"] == "HOLD_QUALITY_ALERT"
    assert out3["rework_op"] is None
    assert get_receipt(erp_db, "PED-2026-0060") is None


def test_rework_queued_when_higher_priority_order_waiting(erp_db: Path) -> None:
    snap = build_fallback_snapshot("offline")
    create_order_plan(erp_db, _sample_order("PED-LOW-001", quantity=10, priority=3), snap)
    create_order_plan(erp_db, _sample_order("PED-HIGH-001", quantity=10, priority=1), snap)

    bridge = PraxisBridge(mock_enabled=True)
    low_d = bridge.dispatch_order(erp_db, "PED-LOW-001")
    out = bridge.mock.complete(erp_db, low_d["dispatched"][0]["op_id"], ok_qty=8, nok_qty=2)
    assert out["order_status"] == "REWORKING"
    assert out["rework_op"]["dispatch_mode"] == "QUEUED"


def test_live_praxis_http_bridge_dispatch_and_polling(erp_db: Path) -> None:
    snap = build_fallback_snapshot("offline")
    create_order_plan(erp_db, _sample_order("PED-LIVE-001", quantity=10, split_policy="SINGLE"), snap)

    fake_praxis: dict = {"logins": 0, "orders": {}, "seq": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            fake_praxis["logins"] += 1
            return httpx.Response(
                200,
                json={"username": "nexus", "role": "operator"},
                headers={"Set-Cookie": "praxis_session=prx-tok-1; Path=/; HttpOnly"},
            )
        if _get_cookie(request, "praxis_session") != "prx-tok-1":
            return httpx.Response(401, json={"detail": "Auth required"})
        if request.method == "POST" and request.url.path == "/api/work-orders":
            import json

            body = json.loads(request.content.decode("utf-8"))
            fake_praxis["seq"] += 1
            wo_id = f"OP-{fake_praxis['seq']:04d}"
            fake_praxis["orders"][wo_id] = {
                "work_order_id": wo_id,
                "recipe_id": body["recipe_id"],
                "target_qty": body["target_qty"],
                "ok_qty": 0,
                "nok_qty": 0,
                "status": "DISPATCHED",
                "finished_at": None,
            }
            return httpx.Response(200, json={"work_order_id": wo_id, "status": "DISPATCHED"})
        if request.method == "GET" and request.url.path == "/api/dashboard":
            return httpx.Response(200, json={"work_orders": list(fake_praxis["orders"].values())})
        return httpx.Response(404)

    bridge = PraxisBridge(
        base_url="http://praxis.local:8003",
        username="nexus",
        password="secret",
        mock_enabled=False,
        transport=httpx.MockTransport(handler),
    )

    disp = bridge.dispatch_order(erp_db, "PED-LIVE-001")
    assert disp["mode"] == "LIVE"
    assert disp["dispatched"][0]["praxis_ref_id"] == "OP-0001"
    assert fake_praxis["logins"] == 1

    # Simulate partial progress
    fake_praxis["orders"]["OP-0001"].update({"status": "RUNNING", "ok_qty": 6, "nok_qty": 1})
    assert bridge.poll_active_ops(erp_db) == []
    conn = open_erp_db(erp_db)
    try:
        row = conn.execute("SELECT status, ok_qty, nok_qty FROM work_orders WHERE praxis_ref_id = 'OP-0001'").fetchone()
        assert (row["status"], row["ok_qty"], row["nok_qty"]) == ("RUNNING", 6, 1)
    finally:
        conn.close()

    # Simulate completion with deficit (8 OK / 2 NOK) -> spawns rework OP
    fake_praxis["orders"]["OP-0001"].update({"status": "COMPLETED", "ok_qty": 8, "nok_qty": 2})
    events = bridge.poll_active_ops(erp_db)
    assert len(events) == 1
    assert events[0]["order_status"] == "REWORKING"
    assert events[0]["rework_op"]["target_qty"] == 2
