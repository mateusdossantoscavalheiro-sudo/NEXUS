"""Tests for NEXUS Contract v2 multi-process orders (simultaneous recipes in one .txt)."""

from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine.db import init_erp_db
from engine.order_parser import OrderValidationError, parse_order_bytes, parse_order_text
from engine.planner import create_order_plan
from engine.praxis_bridge import PraxisBridge
from engine.receipt_generator import get_receipt
from engine.vigilia_advisor import build_fallback_snapshot, evaluate_snapshot


def _high_risk_snapshot():
    return evaluate_snapshot(
        {
            "devices": [
                {
                    "device_id": "press_01",
                    "online_state": "ONLINE",
                    "latest": {"status": "RUN", "temperature_c": 52.0, "vibration_mm_s": 2.4},
                }
            ]
        },
        {"devices": [{"device_id": "press_01", "oee": 62.0}]},
        {"devices": [{"device_id": "press_01", "anomaly_score": 85.0, "severity": "CRITICAL"}]},
    )


def test_parse_v2_trio_example_file() -> None:
    raw = (ROOT / "examples" / "order_v2_trio_all3.txt").read_bytes()
    order = parse_order_bytes(raw)
    assert order.contract_version == 2
    assert order.order_id == "PED-2026-TRIO"
    assert order.sku == "MULTI"
    assert order.recipe_code == "REC-FUR-01,REC-USI-01,REC-EST-01"
    assert order.quantity == 26
    assert [(i.sku, i.recipe_code, i.quantity) for i in order.items] == [
        ("PART-A100", "REC-FUR-01", 8),
        ("PART-B200", "REC-USI-01", 6),
        ("PART-C300", "REC-EST-01", 12),
    ]


@pytest.mark.parametrize(
    "bad_text,expected",
    [
        (
            "ORDER_ID=PED-V2-BAD1\nCUSTOMER=Test Co\nDUE_DATE=2026-12-31T20:00:00Z\nITEMS=PART-A100:REC-FUR-01:5\nSKU=PART-A100\n",
            "cannot be combined",
        ),
        (
            "ORDER_ID=PED-V2-BAD2\nCUSTOMER=Test Co\nDUE_DATE=2026-12-31T20:00:00Z\nITEMS=PART-A100:REC-FUR-01\n",
            "SKU:RECIPE_CODE:QTY",
        ),
        (
            "ORDER_ID=PED-V2-BAD3\nCUSTOMER=Test Co\nDUE_DATE=2026-12-31T20:00:00Z\nITEMS=PART-A100:REC-FUR-01:4,PART-A100:REC-FUR-01:6\n",
            "duplicate RECIPE_CODE",
        ),
        (
            "ORDER_ID=PED-V2-BAD4\nCUSTOMER=Test Co\nDUE_DATE=2026-12-31T20:00:00Z\nITEMS=PART-BAD:REC-FUR-01:4\n",
            "SKU",
        ),
        (
            "ORDER_ID=PED-V2-BAD5\nCUSTOMER=Test Co\nDUE_DATE=2026-12-31T20:00:00Z\nITEMS=PART-A100:REC-FUR-01:0\n",
            "QTY",
        ),
        (
            "ORDER_ID=PED-V2-BAD6\nCUSTOMER=Test Co\nDUE_DATE=2026-12-31T20:00:00Z\nITEMS=\n",
            "ITEMS",
        ),
    ],
)
def test_v2_validation_errors(bad_text: str, expected: str) -> None:
    with pytest.raises(OrderValidationError) as exc:
        parse_order_text(bad_text)
    assert any(expected.lower() in e.lower() for e in exc.value.errors)


def test_v2_high_risk_splits_only_oversized_process(tmp_path: Path) -> None:
    db_path = tmp_path / "nexus_erp.db"
    init_erp_db(db_path)

    order = parse_order_text(
        """
        ORDER_ID=PED-V2-SPLIT
        CUSTOMER=Viraldi Integrated
        PRIORITY=1
        DUE_DATE=2026-12-31T20:00:00Z
        SPLIT_POLICY=AUTO
        ITEMS=PART-A100:REC-FUR-01:8, PART-B200:REC-USI-01:6, PART-C300:REC-EST-01:12
        """
    )
    plan = create_order_plan(db_path, order, _high_risk_snapshot())
    assert plan["contract_version"] == 2
    by_recipe: dict[str, list[int]] = {}
    for w in plan["work_orders"]:
        by_recipe.setdefault(w["recipe_code"], []).append(w["target_qty"])

    assert by_recipe == {
        "REC-FUR-01": [8],
        "REC-USI-01": [6],
        "REC-EST-01": [6, 6],  # Split under HIGH risk (> 10 pcs)!
    }


def test_v2_targeted_per_process_rework_and_receipt(tmp_path: Path) -> None:
    db_path = tmp_path / "nexus_erp.db"
    init_erp_db(db_path)

    order = parse_order_bytes((ROOT / "examples" / "order_v2_trio_all3.txt").read_bytes())
    create_order_plan(db_path, order, build_fallback_snapshot("offline"))

    bridge = PraxisBridge(mock_enabled=True)
    disp = bridge.dispatch_order(db_path, "PED-2026-TRIO")
    assert disp["dispatched_count"] == 3
    op_map = {w["op_id"].split("-")[4]: w["op_id"] for w in disp["dispatched"]}
    assert set(op_map.keys()) == {"FUR", "USI", "EST"}

    # Drilling & Machining finish clean
    o1 = bridge.mock.complete(db_path, op_map["FUR"], ok_qty=8, nok_qty=0, execution_time_sec=22.0)
    assert o1["order_status"] == "IN_PRODUCTION"
    assert o1["rework_op"] is None

    o2 = bridge.mock.complete(db_path, op_map["USI"], ok_qty=6, nok_qty=0, execution_time_sec=19.0)
    assert o2["order_status"] == "IN_PRODUCTION"
    assert o2["rework_op"] is None

    # Stamping finishes with 2 NOK -> ONLY REC-EST-01 gets a targeted 2-piece REWORK OP!
    o3 = bridge.mock.complete(db_path, op_map["EST"], ok_qty=10, nok_qty=2, execution_time_sec=31.0)
    assert o3["order_status"] == "REWORKING"
    assert o3["rework_op"] is not None
    assert o3["rework_op"]["recipe_code"] == "REC-EST-01"
    assert o3["rework_op"]["target_qty"] == 2
    assert o3["rework_op"]["op_id"] == "OP-PED-2026-TRIO-EST-RW01"

    # Dispatch and finish the targeted stamping rework
    rw_disp = bridge.dispatch_order(db_path, "PED-2026-TRIO")
    assert rw_disp["dispatched_count"] == 1
    o4 = bridge.mock.complete(db_path, o3["rework_op"]["op_id"], ok_qty=2, nok_qty=0, execution_time_sec=7.5)
    assert o4["order_status"] == "COMPLETED"
    assert o4["total_ok"] == 26
    assert o4["total_nok"] == 2
    assert o4["receipt_id"] == "RCP-PED-2026-TRIO"

    receipt = get_receipt(db_path, "PED-2026-TRIO")
    assert receipt is not None
    assert receipt["order_summary"]["delivered_ok_qty"] == 26
    assert len(receipt["execution_breakdown"]) == 4
