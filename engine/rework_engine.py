"""
NEXUS — Quality Evaluation & Automated Rework Engine (Contract v1 & v2)
Evaluates each recipe stream independently when a Parent Order spans multiple
PRAXIS processes (Contract v2). Automatically spawns a targeted REWORK OP for
the exact recipe experiencing scrap deficit, enforces max_rework_cycles, and
issues an immutable Fulfillment Receipt once all recipes meet their targets.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from engine.db import open_erp_db, utc_now_iso
from engine.receipt_generator import generate_receipt


def _recipe_short_tag(recipe_code: str) -> str:
    parts = recipe_code.upper().split("-")
    return parts[1] if len(parts) >= 2 and parts[1] else recipe_code[:4].upper()


def _has_higher_priority_waiting(conn, current_order_id: str, current_priority: int) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM customer_orders
        WHERE order_id != ?
          AND status IN ('PLANNED', 'IN_PRODUCTION', 'REWORKING')
          AND priority < ?
        LIMIT 1
        """,
        (current_order_id, current_priority),
    ).fetchone()
    return row is not None


TERMINAL_OP_STATES = ("COMPLETED", "CANCELLED", "ABORTED", "SHORT_CLOSED")


def process_op_completion(
    db_path: Path | str,
    op_id: str,
    ok_qty: int,
    nok_qty: int,
    execution_time_sec: float = 0.0,
    praxis_status: str = "COMPLETED",
) -> dict[str, Any]:
    """
    Records completion metrics for a child OP and evaluates the parent order:
      - Computes per-recipe OK vs PRIMARY target (handles both v1 single & v2 multi-process)
      - Respects CANCELLED / ABORTED / SHORT_CLOSED stops without spawning rework
      - If all recipes meet target -> COMPLETED + immutable Fulfillment Receipt
      - If the finished OP's recipe still has in-flight sibling OPs -> wait
      - If deficit > 0 for this recipe and cycles remain -> spawn targeted REWORK OP
      - If rework limit exceeded -> HOLD_QUALITY_ALERT
    """
    if ok_qty < 0 or nok_qty < 0:
        raise ValueError("ok_qty and nok_qty must be non-negative integers.")
    if execution_time_sec < 0:
        raise ValueError("execution_time_sec must be non-negative.")

    final_op_status = praxis_status.strip().upper()
    if final_op_status not in ("COMPLETED", "SHORT_CLOSED", "ABORTED"):
        final_op_status = "COMPLETED"

    now = utc_now_iso()
    should_generate_receipt = False
    parent_order_id = ""
    new_rework_op: dict[str, Any] | None = None
    result_status = ""
    total_ok = 0
    total_nok = 0
    deficit = 0

    conn = open_erp_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        op_row = conn.execute(
            "SELECT * FROM work_orders WHERE op_id = ?",
            (op_id,),
        ).fetchone()
        if not op_row:
            conn.execute("ROLLBACK;")
            raise KeyError(f"Work order '{op_id}' not found.")

        parent_order_id = op_row["parent_order_id"]
        op_recipe = op_row["recipe_code"]
        order = conn.execute(
            "SELECT * FROM customer_orders WHERE order_id = ?",
            (parent_order_id,),
        ).fetchone()
        if not order:
            conn.execute("ROLLBACK;")
            raise KeyError(f"Parent order '{parent_order_id}' not found.")

        # Idempotency guard: do not double-process terminal OPs or cancelled parent orders
        if op_row["status"] in TERMINAL_OP_STATES or order["status"] == "CANCELLED":
            totals = conn.execute(
                """
                SELECT COALESCE(SUM(ok_qty), 0) AS ok_sum, COALESCE(SUM(nok_qty), 0) AS nok_sum
                FROM work_orders WHERE parent_order_id = ?
                """,
                (parent_order_id,),
            ).fetchone()
            conn.execute("COMMIT;")
            return {
                "op_id": op_id,
                "parent_order_id": parent_order_id,
                "idempotent_skip": True,
                "order_status": order["status"],
                "total_ok": int(totals["ok_sum"]),
                "total_nok": int(totals["nok_sum"]),
                "deficit": max(0, int(order["target_quantity"]) - int(totals["ok_sum"])),
                "rework_op": None,
                "receipt_id": f"RCP-{parent_order_id}" if order["status"] == "COMPLETED" else None,
            }

        conn.execute(
            """
            UPDATE work_orders
            SET ok_qty = ?, nok_qty = ?, execution_time_sec = ?,
                status = ?, completed_at = ?
            WHERE op_id = ?
            """,
            (int(ok_qty), int(nok_qty), float(execution_time_sec), final_op_status, now, op_id),
        )

        # Parent-level aggregates
        totals = conn.execute(
            """
            SELECT COALESCE(SUM(ok_qty), 0) AS ok_sum, COALESCE(SUM(nok_qty), 0) AS nok_sum
            FROM work_orders WHERE parent_order_id = ?
            """,
            (parent_order_id,),
        ).fetchone()
        total_ok = int(totals["ok_sum"])
        total_nok = int(totals["nok_sum"])
        parent_target = int(order["target_quantity"])
        deficit = max(0, parent_target - total_ok)

        # Respect external operator stop from PRAXIS (SHORT_CLOSED / ABORTED): never auto-rework
        if final_op_status in ("SHORT_CLOSED", "ABORTED"):
            in_flight_after = conn.execute(
                """
                SELECT COUNT(*) FROM work_orders
                WHERE parent_order_id = ? AND status IN ('PLANNED', 'DISPATCHED', 'QUEUED', 'RUNNING')
                """,
                (parent_order_id,),
            ).fetchone()[0]
            if in_flight_after == 0 and order["status"] != "COMPLETED":
                result_status = "CANCELLED"
                conn.execute(
                    """
                    UPDATE customer_orders
                    SET status = 'CANCELLED',
                        cancel_reason = COALESCE(cancel_reason, ?),
                        completed_at = ?,
                        updated_at = ?
                    WHERE order_id = ?
                    """,
                    (f"Stopped externally in PRAXIS ({final_op_status})", now, now, parent_order_id),
                )
            else:
                result_status = order["status"]
            conn.execute("COMMIT;")
            return {
                "op_id": op_id,
                "parent_order_id": parent_order_id,
                "idempotent_skip": False,
                "order_status": result_status,
                "total_ok": total_ok,
                "total_nok": total_nok,
                "deficit": deficit,
                "rework_op": None,
                "receipt_id": None,
            }

        # Per-recipe aggregates (identical to parent-level for v1; independent per process for v2)
        recipe_stats = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN op_type = 'PRIMARY' THEN target_qty ELSE 0 END), 0) AS target_sum,
                COALESCE(SUM(ok_qty), 0) AS ok_sum,
                SUM(CASE WHEN status IN ('PLANNED', 'DISPATCHED', 'QUEUED', 'RUNNING') THEN 1 ELSE 0 END) AS in_flight
            FROM work_orders
            WHERE parent_order_id = ? AND recipe_code = ?
            """,
            (parent_order_id, op_recipe),
        ).fetchone()
        recipe_target = int(recipe_stats["target_sum"] or 0)
        recipe_ok = int(recipe_stats["ok_sum"] or 0)
        recipe_in_flight = int(recipe_stats["in_flight"] or 0)
        recipe_deficit = max(0, recipe_target - recipe_ok)

        # Determine distinct recipes for full multi-process completion check
        distinct_recipes = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT recipe_code FROM work_orders WHERE parent_order_id = ? AND op_type = 'PRIMARY'",
                (parent_order_id,),
            ).fetchall()
        ]
        is_multi = len(distinct_recipes) > 1

        all_recipes_met = True
        for rc in distinct_recipes:
            st = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN op_type = 'PRIMARY' THEN target_qty ELSE 0 END), 0) AS t_sum,
                    COALESCE(SUM(ok_qty), 0) AS o_sum
                FROM work_orders WHERE parent_order_id = ? AND recipe_code = ?
                """,
                (parent_order_id, rc),
            ).fetchone()
            if int(st["o_sum"] or 0) < int(st["t_sum"] or 0):
                all_recipes_met = False
                break

        any_in_flight = conn.execute(
            """
            SELECT COUNT(*) FROM work_orders
            WHERE parent_order_id = ? AND status IN ('PLANNED', 'DISPATCHED', 'QUEUED', 'RUNNING')
            """,
            (parent_order_id,),
        ).fetchone()[0]

        if all_recipes_met and total_ok >= parent_target:
            result_status = "COMPLETED"
            conn.execute(
                """
                UPDATE customer_orders
                SET status = 'COMPLETED', completed_at = ?
                WHERE order_id = ?
                """,
                (now, parent_order_id),
            )
            should_generate_receipt = True
        elif recipe_deficit == 0 or recipe_in_flight > 0:
            # Current recipe either passed or still has sibling batches running
            result_status = (
                "REWORKING"
                if (order["status"] == "REWORKING" and any_in_flight > 0)
                else "IN_PRODUCTION"
            )
            if order["status"] != "HOLD_QUALITY_ALERT":
                conn.execute(
                    "UPDATE customer_orders SET status = ? WHERE order_id = ?",
                    (result_status, parent_order_id),
                )
            else:
                result_status = "HOLD_QUALITY_ALERT"
        else:
            # Current recipe finished all its OPs with a deficit > 0
            cycles_used = int(order["rework_cycles_used"])
            max_cycles = int(order["max_rework_cycles"])
            if cycles_used >= max_cycles:
                result_status = "HOLD_QUALITY_ALERT"
                conn.execute(
                    "UPDATE customer_orders SET status = 'HOLD_QUALITY_ALERT' WHERE order_id = ?",
                    (parent_order_id,),
                )
            else:
                next_cycle = cycles_used + 1
                higher_prio = _has_higher_priority_waiting(
                    conn, parent_order_id, int(order["priority"])
                )
                dispatch_mode = "QUEUED" if higher_prio else "IMMEDIATE"
                rework_op_id = (
                    f"OP-{parent_order_id}-{_recipe_short_tag(op_recipe)}-RW{next_cycle:02d}"
                    if is_multi
                    else f"OP-{parent_order_id}-RW{next_cycle:02d}"
                )

                conn.execute(
                    """
                    INSERT INTO work_orders (
                        op_id, parent_order_id, praxis_ref_id, op_type, dispatch_mode,
                        recipe_code, target_qty, ok_qty, nok_qty, status, execution_time_sec
                    )
                    VALUES (?, ?, NULL, 'REWORK', ?, ?, ?, 0, 0, 'PLANNED', 0.0)
                    """,
                    (
                        rework_op_id,
                        parent_order_id,
                        dispatch_mode,
                        op_recipe,
                        recipe_deficit,
                    ),
                )
                conn.execute(
                    """
                    UPDATE customer_orders
                    SET status = 'REWORKING', rework_cycles_used = ?
                    WHERE order_id = ?
                    """,
                    (next_cycle, parent_order_id),
                )
                result_status = "REWORKING"
                new_rework_op = {
                    "op_id": rework_op_id,
                    "parent_order_id": parent_order_id,
                    "op_type": "REWORK",
                    "dispatch_mode": dispatch_mode,
                    "recipe_code": op_recipe,
                    "target_qty": recipe_deficit,
                    "status": "PLANNED",
                }

        conn.execute("COMMIT;")
    except Exception:
        try:
            conn.execute("ROLLBACK;")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    receipt_id = None
    if should_generate_receipt:
        receipt = generate_receipt(db_path, parent_order_id)
        receipt_id = receipt["receipt_id"]

    return {
        "op_id": op_id,
        "parent_order_id": parent_order_id,
        "idempotent_skip": False,
        "order_status": result_status,
        "total_ok": total_ok,
        "total_nok": total_nok,
        "deficit": deficit,
        "rework_op": new_rework_op,
        "receipt_id": receipt_id,
    }
