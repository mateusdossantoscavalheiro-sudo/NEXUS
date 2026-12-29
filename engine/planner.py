"""
NEXUS — Batch Splitter & Deterministic APS Planner (Contract v1 & v2)
Turns a validated ParsedOrder (single-process v1 or multi-process v2) plus a
VIGILIA read-only health snapshot into PRIMARY work orders persisted in WAL SQLite.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any

from engine.db import open_erp_db, utc_now_iso
from engine.order_parser import ParsedOrder
from engine.vigilia_advisor import VigiliaHealthSnapshot

HIGH_RISK_MAX_BATCH = 10
NOMINAL_SINGLE_THRESHOLD = 15
NOMINAL_MAX_BATCH = 15


@dataclass(frozen=True)
class PlannedBatch:
    op_id: str
    recipe_code: str
    target_qty: int
    op_type: str = "PRIMARY"
    dispatch_mode: str = "IMMEDIATE"


@dataclass(frozen=True)
class OrderPlan:
    order_id: str
    batches: list[PlannedBatch]
    rationale: str
    risk_level: str
    source_status: str


def _recipe_short_tag(recipe_code: str) -> str:
    parts = recipe_code.upper().split("-")
    return parts[1] if len(parts) >= 2 and parts[1] else recipe_code[:4].upper()


def compute_batch_sizes(
    quantity: int,
    split_policy: str,
    risk_level: str,
) -> tuple[list[int], str]:
    """Deterministically splits total quantity into balanced batch sizes."""
    if quantity <= 0:
        raise ValueError("Quantity must be strictly positive.")

    policy = split_policy.upper()
    risk = risk_level.upper()

    if policy == "SINGLE":
        return [quantity], f"SPLIT_POLICY=SINGLE forced 1 single OP of {quantity} pcs."

    if policy == "FORCE_SPLIT":
        if quantity == 1:
            return [1], "SPLIT_POLICY=FORCE_SPLIT requested, but quantity=1 cannot be split."
        num_batches = max(2, math.ceil(quantity / HIGH_RISK_MAX_BATCH))
        sizes = _distribute_balanced(quantity, num_batches)
        return (
            sizes,
            f"SPLIT_POLICY=FORCE_SPLIT divided {quantity} pcs into {len(sizes)} OPs ({_fmt_sizes(sizes)}).",
        )

    # AUTO policy
    if risk == "HIGH":
        num_batches = math.ceil(quantity / HIGH_RISK_MAX_BATCH)
        sizes = _distribute_balanced(quantity, num_batches)
        if len(sizes) == 1:
            return (
                sizes,
                f"HIGH plant risk detected, but quantity={quantity} <= {HIGH_RISK_MAX_BATCH}; keeping 1 OP.",
            )
        return (
            sizes,
            f"HIGH plant risk triggered risk-mitigated split (max {HIGH_RISK_MAX_BATCH} pcs/OP): "
            f"{quantity} pcs -> {_fmt_sizes(sizes)}.",
        )

    # NOMINAL risk (including FALLBACK)
    if quantity <= NOMINAL_SINGLE_THRESHOLD:
        return (
            [quantity],
            f"NOMINAL plant risk with quantity={quantity} <= {NOMINAL_SINGLE_THRESHOLD}; dispatched as 1 single OP.",
        )

    num_batches = math.ceil(quantity / NOMINAL_MAX_BATCH)
    sizes = _distribute_balanced(quantity, num_batches)
    return (
        sizes,
        f"NOMINAL plant risk with quantity={quantity} > {NOMINAL_SINGLE_THRESHOLD}; "
        f"balanced into {len(sizes)} OPs ({_fmt_sizes(sizes)}).",
    )


def _distribute_balanced(total: int, num_batches: int) -> list[int]:
    base, remainder = divmod(total, num_batches)
    return [base + (1 if idx < remainder else 0) for idx in range(num_batches)]


def _fmt_sizes(sizes: list[int]) -> str:
    return " + ".join(str(s) for s in sizes)


def build_plan(parsed_order: ParsedOrder, snapshot: VigiliaHealthSnapshot) -> OrderPlan:
    items = parsed_order.items
    is_multi = len(items) > 1
    batches: list[PlannedBatch] = []
    reasons: list[str] = []

    for item in items:
        sizes, split_reason = compute_batch_sizes(
            quantity=item.quantity,
            split_policy=parsed_order.split_policy,
            risk_level=snapshot.risk_level,
        )
        short = _recipe_short_tag(item.recipe_code)
        for idx, qty in enumerate(sizes, start=1):
            op_id = (
                f"OP-{parsed_order.order_id}-{short}-{idx:02d}"
                if is_multi
                else f"OP-{parsed_order.order_id}-{idx:02d}"
            )
            batches.append(
                PlannedBatch(
                    op_id=op_id,
                    recipe_code=item.recipe_code,
                    target_qty=qty,
                    op_type="PRIMARY",
                    dispatch_mode="IMMEDIATE",
                )
            )
        reasons.append(
            f"{item.recipe_code}: {split_reason}" if is_multi else split_reason
        )

    prefix = (
        f"[VIGILIA:{snapshot.source_status}/{snapshot.risk_level}] "
        + (f"[MULTI-PROCESS v2 · {len(items)} recipes] " if is_multi else "")
    )
    rationale = f"{prefix}{' | '.join(reasons)} Context: {snapshot.reason}"
    return OrderPlan(
        order_id=parsed_order.order_id,
        batches=batches,
        rationale=rationale,
        risk_level=snapshot.risk_level,
        source_status=snapshot.source_status,
    )


def create_order_plan(
    db_path: Path | str,
    parsed_order: ParsedOrder,
    snapshot: VigiliaHealthSnapshot,
) -> dict[str, Any]:
    """Persists the parent customer order, planned PRIMARY work orders, and initial telemetry sample."""
    plan = build_plan(parsed_order, snapshot)
    now = utc_now_iso()
    snapshot_json = json.dumps(snapshot.to_dict())

    conn = open_erp_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        existing = conn.execute(
            "SELECT order_id FROM customer_orders WHERE order_id = ?",
            (parsed_order.order_id,),
        ).fetchone()
        if existing:
            conn.execute("ROLLBACK;")
            raise ValueError(f"Order '{parsed_order.order_id}' already exists.")

        conn.execute(
            """
            INSERT INTO customer_orders (
                order_id, customer, sku, recipe_code, target_quantity, priority,
                due_date, split_policy, max_rework_cycles, rework_cycles_used,
                status, plan_rationale, vigilia_initial_snapshot, raw_txt_content,
                notes, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'PLANNED', ?, ?, ?, ?, ?)
            """,
            (
                parsed_order.order_id,
                parsed_order.customer,
                parsed_order.sku,
                parsed_order.recipe_code,
                parsed_order.quantity,
                parsed_order.priority,
                parsed_order.due_date,
                parsed_order.split_policy,
                parsed_order.max_rework_cycles,
                plan.rationale,
                snapshot_json,
                parsed_order.raw_txt_content,
                parsed_order.notes,
                now,
            ),
        )

        for batch in plan.batches:
            conn.execute(
                """
                INSERT INTO work_orders (
                    op_id, parent_order_id, praxis_ref_id, op_type, dispatch_mode,
                    recipe_code, target_qty, ok_qty, nok_qty, status, execution_time_sec
                )
                VALUES (?, ?, NULL, ?, ?, ?, ?, 0, 0, 'PLANNED', 0.0)
                """,
                (
                    batch.op_id,
                    parsed_order.order_id,
                    batch.op_type,
                    batch.dispatch_mode,
                    batch.recipe_code,
                    batch.target_qty,
                ),
            )

        conn.execute(
            """
            INSERT INTO order_telemetry_samples (
                parent_order_id, ts_utc, source_status,
                avg_oee_pct, avg_temperature_c, avg_vibration_mm_s, max_anomaly_score
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                parsed_order.order_id,
                snapshot.ts_utc,
                snapshot.source_status,
                snapshot.avg_oee_pct,
                snapshot.avg_temperature_c,
                snapshot.avg_vibration_mm_s,
                snapshot.max_anomaly_score,
            ),
        )
        conn.execute("COMMIT;")
    except Exception:
        try:
            conn.execute("ROLLBACK;")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    return {
        "contract_version": parsed_order.contract_version,
        "order_id": parsed_order.order_id,
        "status": "PLANNED",
        "risk_level": plan.risk_level,
        "source_status": plan.source_status,
        "plan_rationale": plan.rationale,
        "vigilia_snapshot": snapshot.to_dict(),
        "work_orders": [
            {
                "op_id": b.op_id,
                "op_type": b.op_type,
                "dispatch_mode": b.dispatch_mode,
                "recipe_code": b.recipe_code,
                "target_qty": b.target_qty,
                "status": "PLANNED",
            }
            for b in plan.batches
        ],
    }


def update_order_plan(
    db_path: Path | str,
    order_id: str,
    parsed_order: ParsedOrder,
    snapshot: VigiliaHealthSnapshot,
) -> dict[str, Any]:
    """
    Re-plans a PLANNED customer order before any child OP has been dispatched.
    Replaces its PLANNED work orders atomically and records a fresh VIGILIA sample.
    """
    target_id = order_id.strip().upper()
    if parsed_order.order_id != target_id:
        raise ValueError(
            f"ORDER_ID in payload ('{parsed_order.order_id}') must match '{target_id}'."
        )

    plan = build_plan(parsed_order, snapshot)
    now = utc_now_iso()
    snapshot_json = json.dumps(snapshot.to_dict())

    conn = open_erp_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        existing = conn.execute(
            "SELECT status FROM customer_orders WHERE order_id = ?",
            (target_id,),
        ).fetchone()
        if not existing:
            conn.execute("ROLLBACK;")
            raise KeyError(f"Order '{target_id}' not found.")

        if existing["status"] != "PLANNED":
            conn.execute("ROLLBACK;")
            raise PermissionError(
                f"Order '{target_id}' cannot be edited in status '{existing['status']}'. Only PLANNED orders are editable."
            )

        non_planned = conn.execute(
            "SELECT COUNT(*) FROM work_orders WHERE parent_order_id = ? AND status != 'PLANNED'",
            (target_id,),
        ).fetchone()[0]
        if non_planned > 0:
            conn.execute("ROLLBACK;")
            raise PermissionError(
                f"Order '{target_id}' already has dispatched work orders and cannot be edited."
            )

        conn.execute(
            "DELETE FROM work_orders WHERE parent_order_id = ?",
            (target_id,),
        )
        conn.execute(
            """
            UPDATE customer_orders
            SET customer = ?, sku = ?, recipe_code = ?, target_quantity = ?,
                priority = ?, due_date = ?, split_policy = ?, max_rework_cycles = ?,
                plan_rationale = ?, vigilia_initial_snapshot = ?, raw_txt_content = ?,
                notes = ?, updated_at = ?
            WHERE order_id = ?
            """,
            (
                parsed_order.customer,
                parsed_order.sku,
                parsed_order.recipe_code,
                parsed_order.quantity,
                parsed_order.priority,
                parsed_order.due_date,
                parsed_order.split_policy,
                parsed_order.max_rework_cycles,
                plan.rationale,
                snapshot_json,
                parsed_order.raw_txt_content,
                parsed_order.notes,
                now,
                target_id,
            ),
        )
        for batch in plan.batches:
            conn.execute(
                """
                INSERT INTO work_orders (
                    op_id, parent_order_id, praxis_ref_id, op_type, dispatch_mode,
                    recipe_code, target_qty, ok_qty, nok_qty, status, execution_time_sec
                )
                VALUES (?, ?, NULL, ?, ?, ?, ?, 0, 0, 'PLANNED', 0.0)
                """,
                (
                    batch.op_id,
                    target_id,
                    batch.op_type,
                    batch.dispatch_mode,
                    batch.recipe_code,
                    batch.target_qty,
                ),
            )
        conn.execute(
            """
            INSERT INTO order_telemetry_samples (
                parent_order_id, ts_utc, source_status,
                avg_oee_pct, avg_temperature_c, avg_vibration_mm_s, max_anomaly_score
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                target_id,
                snapshot.ts_utc,
                snapshot.source_status,
                snapshot.avg_oee_pct,
                snapshot.avg_temperature_c,
                snapshot.avg_vibration_mm_s,
                snapshot.max_anomaly_score,
            ),
        )
        conn.execute("COMMIT;")
    except Exception:
        try:
            conn.execute("ROLLBACK;")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    return {
        "contract_version": parsed_order.contract_version,
        "order_id": target_id,
        "status": "PLANNED",
        "risk_level": plan.risk_level,
        "source_status": plan.source_status,
        "plan_rationale": plan.rationale,
        "vigilia_snapshot": snapshot.to_dict(),
        "work_orders": [
            {
                "op_id": b.op_id,
                "op_type": b.op_type,
                "dispatch_mode": b.dispatch_mode,
                "recipe_code": b.recipe_code,
                "target_qty": b.target_qty,
                "status": "PLANNED",
            }
            for b in plan.batches
        ],
    }
