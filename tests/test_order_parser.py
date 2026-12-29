"""Phase 1 tests for standardized .txt order parsing and ERP SQLite WAL schema."""

from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine.db import get_sku_recipe_map, get_valid_skus, init_erp_db, open_erp_db
from engine.order_parser import (
    MAX_ORDER_FILE_BYTES,
    OrderValidationError,
    parse_order_bytes,
    parse_order_text,
)

VALID_SAMPLE = """\
# NEXUS Standardized Customer Order v1
ORDER_ID=PED-2026-0042
CUSTOMER=Viraldi Automotive
SKU=PART-A100
RECIPE_CODE=REC-FUR-01
QUANTITY=20
PRIORITY=1
DUE_DATE=2026-12-30T18:00:00Z
SPLIT_POLICY=AUTO
MAX_REWORK_CYCLES=3
NOTES=Urgent drilling batch for stamping assembly line
"""


def test_parse_example_files() -> None:
    sample_1 = (ROOT / "examples" / "order_PED-2026-0042.txt").read_bytes()
    order_1 = parse_order_bytes(sample_1)
    assert order_1.order_id == "PED-2026-0042"
    assert order_1.customer == "Viraldi Automotive"
    assert order_1.sku == "PART-A100"
    assert order_1.recipe_code == "REC-FUR-01"
    assert order_1.quantity == 20
    assert order_1.priority == 1
    assert order_1.due_date == "2026-12-30T18:00:00Z"
    assert order_1.split_policy == "AUTO"
    assert order_1.max_rework_cycles == 3

    sample_2 = (ROOT / "examples" / "order_urgent_split.txt").read_bytes()
    order_2 = parse_order_bytes(sample_2)
    assert order_2.order_id == "PED-2026-0099"
    assert order_2.recipe_code == "REC-EST-01"
    assert order_2.split_policy == "FORCE_SPLIT"
    assert order_2.quantity == 30


def test_optional_defaults_and_bom() -> None:
    minimal = (
        "\ufeff"
        "# Comment line\n\n"
        "ORDER_ID=ped-2026-0100\n"
        "CUSTOMER=  Acme   Industrial  \n"
        "SKU=part-b200\n"
        "RECIPE_CODE=rec-usi-01\n"
        "QUANTITY=12\n"
        "DUE_DATE=2026-12-31T08:30:00+00:00\n"
    ).encode("utf-8")
    order = parse_order_bytes(minimal)
    assert order.order_id == "PED-2026-0100"
    assert order.customer == "Acme Industrial"
    assert order.sku == "PART-B200"
    assert order.recipe_code == "REC-USI-01"
    assert order.priority == 3
    assert order.split_policy == "AUTO"
    assert order.max_rework_cycles == 3
    assert order.due_date == "2026-12-31T08:30:00Z"
    assert order.notes == ""


@pytest.mark.parametrize(
    "bad_payload",
    [
        b"",
        b"A" * (MAX_ORDER_FILE_BYTES + 1),
        b"ORDER_ID=PED-1234\x00\n",
        b"\xff\xfe\x00\x01",
    ],
)
def test_rejects_bad_raw_bytes(bad_payload: bytes) -> None:
    with pytest.raises(OrderValidationError):
        parse_order_bytes(bad_payload)


@pytest.mark.parametrize(
    "override_line,expected_substring",
    [
        ("ORDER_ID=BAD", "ORDER_ID"),
        ("ORDER_ID=PED@2026", "ORDER_ID"),
        ("CUSTOMER=A", "CUSTOMER"),
        ("SKU=PART-UNKNOWN", "SKU"),
        ("RECIPE_CODE=REC-BAD-99", "RECIPE_CODE"),
        ("QUANTITY=0", "QUANTITY"),
        ("QUANTITY=501", "QUANTITY"),
        ("QUANTITY=12.5", "QUANTITY"),
        ("PRIORITY=0", "PRIORITY"),
        ("PRIORITY=6", "PRIORITY"),
        ("DUE_DATE=2026-12-30T18:00:00", "UTC"),
        ("DUE_DATE=2026-12-30T18:00:00-03:00", "UTC"),
        ("DUE_DATE=not-a-date", "ISO-8601"),
        ("SPLIT_POLICY=RANDOM", "SPLIT_POLICY"),
        ("MAX_REWORK_CYCLES=6", "MAX_REWORK_CYCLES"),
        ("MAX_REWORK_CYCLES=-1", "MAX_REWORK_CYCLES"),
    ],
)
def test_field_validation_errors(override_line: str, expected_substring: str) -> None:
    key = override_line.split("=", 1)[0]
    lines = [
        override_line if line.startswith(f"{key}=") else line
        for line in VALID_SAMPLE.splitlines()
    ]
    with pytest.raises(OrderValidationError) as exc_info:
        parse_order_text("\n".join(lines))
    assert any(expected_substring in err for err in exc_info.value.errors)


def test_rejects_missing_unknown_duplicate_and_malformed_lines() -> None:
    # Missing required field
    missing = "\n".join(
        line for line in VALID_SAMPLE.splitlines() if not line.startswith("QUANTITY=")
    )
    with pytest.raises(OrderValidationError) as exc_missing:
        parse_order_text(missing)
    assert any("QUANTITY" in e for e in exc_missing.value.errors)

    # Unknown field
    with pytest.raises(OrderValidationError) as exc_unknown:
        parse_order_text(VALID_SAMPLE + "\nEXTRA_FIELD=oops\n")
    assert any("EXTRA_FIELD" in e for e in exc_unknown.value.errors)

    # Duplicate field
    with pytest.raises(OrderValidationError) as exc_dup:
        parse_order_text(VALID_SAMPLE + "\nPRIORITY=2\n")
    assert any("duplicate" in e.lower() for e in exc_dup.value.errors)

    # Malformed line without '='
    with pytest.raises(OrderValidationError) as exc_fmt:
        parse_order_text(VALID_SAMPLE + "\nNOT_A_PAIR\n")
    assert any("KEY=VALUE" in e for e in exc_fmt.value.errors)


def test_erp_db_initializes_wal_and_seeds_catalog(tmp_path: Path) -> None:
    db_path = tmp_path / "nexus_erp.db"
    init_erp_db(db_path)

    conn = open_erp_db(db_path)
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert mode.lower() == "wal"
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {
            "items",
            "customer_orders",
            "work_orders",
            "order_telemetry_samples",
            "order_receipts",
        }.issubset(tables)
    finally:
        conn.close()

    skus = get_valid_skus(db_path)
    assert {"PART-A100", "PART-B200", "PART-C300"} == skus
    recipe_map = get_sku_recipe_map(db_path)
    assert recipe_map["PART-A100"] == "REC-FUR-01"
    assert recipe_map["PART-B200"] == "REC-USI-01"
    assert recipe_map["PART-C300"] == "REC-EST-01"
