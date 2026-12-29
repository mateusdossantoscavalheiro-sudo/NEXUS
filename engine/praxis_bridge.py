"""
NEXUS — PRAXIS Execution Bridge & Standalone Mock Executor
Integrates with PRAXIS MES Core (default http://127.0.0.1:8003) using a
reusable session cookie (zero breaking changes to PRAXIS):
  - POST /api/work-orders  -> captures auto-generated work_order_id as praxis_ref_id
  - GET  /api/dashboard    -> polls live OK/NOK counts & completion state
Also includes a deterministic Mock Executor (PRAXIS_MOCK_ENABLED=true) so the
full .txt -> split -> OK/NOK -> REWORK -> Receipt loop can run standalone.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx

from engine.db import open_erp_db, utc_now_iso
from engine.rework_engine import process_op_completion

logger = logging.getLogger("nexus.praxis_bridge")

# Realistic baseline scrap/defect probabilities grounded in automotive benchmarks:
#   - CNC drilling / machining: 3% - 8% (FPY 93% - 97%)
#   - Hydraulic stamping:       2% - 6% (FPY 90% - 97%)
# Under VIGILIA HIGH risk (anomaly >= 60, OEE < 75%, or FAULT/OFFLINE), risk drift
# scales defect probability by 1.8x (capped at 18%) to reflect degraded equipment.
DEFAULT_RECIPE_FAULT_RATES: dict[str, float] = {
    "REC-FUR-01": 0.045,  # 4.5% (~1 in 22 pcs)
    "REC-USI-01": 0.060,  # 6.0% (~1 in 17 pcs)
    "REC-EST-01": 0.040,  # 4.0% (~1 in 25 pcs)
}
HIGH_RISK_FAULT_MULTIPLIER = 1.8
MAX_AUTO_FAULT_RATE = 0.18


def resolve_effective_fault_rate(
    recipe_code: str,
    risk_level: str = "NOMINAL",
    explicit_fault_rate: float | None = None,
) -> float:
    """Computes realistic defect probability for a dispatched OP."""
    if explicit_fault_rate is not None:
        return round(max(0.0, min(1.0, float(explicit_fault_rate))), 4)
    base = DEFAULT_RECIPE_FAULT_RATES.get(recipe_code.upper(), 0.045)
    if risk_level.upper() == "HIGH":
        return round(min(MAX_AUTO_FAULT_RATE, base * HIGH_RISK_FAULT_MULTIPLIER), 4)
    return round(base, 4)


def _calc_exec_duration_sec(dispatched_at: str | None, completed_at: str | None) -> float:
    if not dispatched_at:
        return 0.0
    start_s = dispatched_at[:-1] + "+00:00" if dispatched_at.endswith("Z") else dispatched_at
    end_raw = completed_at or utc_now_iso()
    end_s = end_raw[:-1] + "+00:00" if end_raw.endswith("Z") else end_raw
    try:
        start_dt = datetime.fromisoformat(start_s)
        end_dt = datetime.fromisoformat(end_s)
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        return round(max(0.0, (end_dt - start_dt).total_seconds()), 2)
    except ValueError:
        return 0.0


class MockPraxisExecutor:
    """In-memory mock executor for standalone NEXUS demos and automated tests."""

    def __init__(self) -> None:
        self._seq = 0
        self._orders: dict[str, dict[str, Any]] = {}

    def submit(self, op_id: str, recipe_code: str, target_qty: int, dispatch_mode: str) -> dict[str, Any]:
        self._seq += 1
        ref_id = f"MOCK-OP-{self._seq:04d}"
        status = "QUEUED" if dispatch_mode == "QUEUED" else "DISPATCHED"
        self._orders[ref_id] = {
            "work_order_id": ref_id,
            "nexus_op_id": op_id,
            "recipe_id": recipe_code,
            "target_qty": target_qty,
            "ok_qty": 0,
            "nok_qty": 0,
            "status": status,
        }
        return {"praxis_ref_id": ref_id, "status": status}

    def complete(
        self,
        db_path: Path | str,
        op_id: str,
        ok_qty: int,
        nok_qty: int,
        execution_time_sec: float = 12.0,
    ) -> dict[str, Any]:
        """Simulates PRAXIS finishing a dispatched OP and feeds rework_engine."""
        for rec in self._orders.values():
            if rec["nexus_op_id"] == op_id:
                rec["ok_qty"] = ok_qty
                rec["nok_qty"] = nok_qty
                rec["status"] = "COMPLETED"
        return process_op_completion(
            db_path=db_path,
            op_id=op_id,
            ok_qty=ok_qty,
            nok_qty=nok_qty,
            execution_time_sec=execution_time_sec,
        )


class PraxisBridge:
    """Dispatches planned OPs to PRAXIS (HTTP or Mock) and synchronizes completion state."""

    def __init__(
        self,
        base_url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        timeout_sec: float | None = None,
        mock_enabled: bool | None = None,
        default_fault_rate: float | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = (base_url or os.getenv("PRAXIS_API_URL", "http://127.0.0.1:8003")).rstrip("/")
        self.username = username if username is not None else os.getenv("PRAXIS_USERNAME", "")
        self.password = password if password is not None else os.getenv("PRAXIS_PASSWORD", "")
        self.timeout_sec = (
            timeout_sec
            if timeout_sec is not None
            else float(os.getenv("PRAXIS_TIMEOUT_SEC", "3.0"))
        )
        if mock_enabled is None:
            self.mock_enabled = os.getenv("PRAXIS_MOCK_ENABLED", "true").lower() in ("1", "true", "yes")
        else:
            self.mock_enabled = mock_enabled
        if default_fault_rate is None:
            env_fr = os.getenv("PRAXIS_DEFAULT_FAULT_RATE", "").strip()
            self.default_fault_rate = float(env_fr) if env_fr else None
        else:
            self.default_fault_rate = default_fault_rate
        self._transport = transport
        self._session_cookie: str | None = None
        self.mock = MockPraxisExecutor()

    def _new_client(self) -> httpx.Client:
        cookies = {"praxis_session": self._session_cookie} if self._session_cookie else None
        return httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout_sec,
            cookies=cookies,
            transport=self._transport,
        )

    def _login(self, client: httpx.Client) -> bool:
        if not self.username or not self.password:
            return False
        resp = client.post(
            "/api/auth/login",
            json={"username": self.username, "password": self.password},
        )
        if resp.status_code != 200:
            logger.warning("PRAXIS login failed with HTTP %s", resp.status_code)
            return False
        cookie_val = resp.cookies.get("praxis_session") or client.cookies.get("praxis_session")
        if cookie_val:
            self._session_cookie = cookie_val
            client.cookies.clear()
            client.cookies.set("praxis_session", cookie_val)
        return True

    def _submit_live(self, recipe_code: str, target_qty: int, fault_rate: float) -> dict[str, Any]:
        with self._new_client() as client:
            if not self._session_cookie and self.username and self.password:
                if not self._login(client):
                    raise RuntimeError("Failed to authenticate with PRAXIS MES Core.")

            payload = {
                "recipe_id": recipe_code,
                "target_qty": int(target_qty),
                "fault_rate": float(fault_rate),
            }
            resp = client.post("/api/work-orders", json=payload)
            if resp.status_code == 401 and self.username and self.password:
                self._session_cookie = None
                if self._login(client):
                    resp = client.post("/api/work-orders", json=payload)
            resp.raise_for_status()
            data = resp.json()
            return {
                "praxis_ref_id": data["work_order_id"],
                "status": str(data.get("status", "DISPATCHED")).upper(),
            }

    def dispatch_order(
        self,
        db_path: Path | str,
        order_id: str,
        *,
        fault_rate: float | None = None,
        include_rework: bool = True,
    ) -> dict[str, Any]:
        """Dispatches all PLANNED work orders belonging to parent order_id."""
        explicit_fault = self.default_fault_rate if fault_rate is None else fault_rate
        conn = open_erp_db(db_path)
        try:
            order = conn.execute(
                "SELECT * FROM customer_orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if not order:
                raise KeyError(f"Order '{order_id}' not found.")

            risk_level = "NOMINAL"
            if order["vigilia_initial_snapshot"]:
                try:
                    snap_data = json.loads(order["vigilia_initial_snapshot"])
                    risk_level = str(snap_data.get("risk_level", "NOMINAL")).upper()
                except Exception:
                    risk_level = "NOMINAL"

            type_filter = ("PRIMARY", "REWORK") if include_rework else ("PRIMARY",)
            placeholders = ",".join("?" for _ in type_filter)
            planned_ops = conn.execute(
                f"""
                SELECT * FROM work_orders
                WHERE parent_order_id = ?
                  AND status = 'PLANNED'
                  AND op_type IN ({placeholders})
                ORDER BY op_id ASC
                """,
                (order_id, *type_filter),
            ).fetchall()
        finally:
            conn.close()

        dispatched: list[dict[str, Any]] = []
        now = utc_now_iso()
        for op in planned_ops:
            effective_fault = resolve_effective_fault_rate(
                op["recipe_code"],
                risk_level=risk_level,
                explicit_fault_rate=explicit_fault,
            )
            if self.mock_enabled:
                ref = self.mock.submit(
                    op_id=op["op_id"],
                    recipe_code=op["recipe_code"],
                    target_qty=int(op["target_qty"]),
                    dispatch_mode=op["dispatch_mode"],
                )
            else:
                ref = self._submit_live(
                    recipe_code=op["recipe_code"],
                    target_qty=int(op["target_qty"]),
                    fault_rate=effective_fault,
                )

            conn = open_erp_db(db_path)
            try:
                conn.execute(
                    """
                    UPDATE work_orders
                    SET praxis_ref_id = ?, status = ?, dispatched_at = ?
                    WHERE op_id = ?
                    """,
                    (ref["praxis_ref_id"], ref["status"], now, op["op_id"]),
                )
                if order["status"] == "PLANNED":
                    conn.execute(
                        "UPDATE customer_orders SET status = 'IN_PRODUCTION' WHERE order_id = ?",
                        (order_id,),
                    )
                conn.commit()
            finally:
                conn.close()

            dispatched.append(
                {
                    "op_id": op["op_id"],
                    "op_type": op["op_type"],
                    "target_qty": int(op["target_qty"]),
                    "dispatch_mode": op["dispatch_mode"],
                    "fault_rate": effective_fault,
                    "praxis_ref_id": ref["praxis_ref_id"],
                    "status": ref["status"],
                }
            )

        return {
            "order_id": order_id,
            "mode": "MOCK" if self.mock_enabled else "LIVE",
            "dispatched_count": len(dispatched),
            "dispatched": dispatched,
        }

    def cancel_op(
        self,
        praxis_ref_id: str | None,
        current_status: str,
        *,
        mode: str = "SHORT_CLOSED",
        reason: str = "Cancelled by planner",
    ) -> dict[str, Any]:
        """
        Propagates cancellation/stop to PRAXIS so the OT Engine receives PackML ABORT via MQTT:
          - QUEUED OP -> tries DELETE /api/work-orders/{id}, falls back to POST /close on 409
          - DISPATCHED/RUNNING OP -> calls POST /api/work-orders/{id}/close with reason
        """
        clean_mode = mode.strip().upper()
        if clean_mode not in ("ABORTED", "SHORT_CLOSED"):
            clean_mode = "SHORT_CLOSED"
        if not praxis_ref_id:
            return {"action": "LOCAL_CANCEL", "status": "CANCELLED"}
        if self.mock_enabled:
            if praxis_ref_id in self.mock._orders:
                self.mock._orders[praxis_ref_id]["status"] = clean_mode
            return {"action": "MOCK_CLOSE", "status": clean_mode, "praxis_ref_id": praxis_ref_id}

        with self._new_client() as client:
            if not self._session_cookie and self.username and self.password:
                if not self._login(client):
                    raise RuntimeError("Failed to authenticate with PRAXIS MES Core.")

            def _do_close():
                return client.post(
                    f"/api/work-orders/{praxis_ref_id}/close",
                    json={"status": clean_mode, "reason": reason},
                )

            if current_status == "QUEUED":
                resp = client.delete(f"/api/work-orders/{praxis_ref_id}")
                if resp.status_code == 401 and self.username and self.password:
                    self._session_cookie = None
                    client.cookies.clear()
                    if self._login(client):
                        resp = client.delete(f"/api/work-orders/{praxis_ref_id}")
                if resp.status_code == 200:
                    return {"action": "PRAXIS_DELETED", "status": "CANCELLED", "praxis_ref_id": praxis_ref_id}
                if resp.status_code == 404:
                    return {"action": "PRAXIS_NOT_FOUND", "status": "CANCELLED", "praxis_ref_id": praxis_ref_id}
                if resp.status_code != 409:
                    resp.raise_for_status()

            resp = _do_close()
            if resp.status_code == 401 and self.username and self.password:
                self._session_cookie = None
                client.cookies.clear()
                if self._login(client):
                    resp = _do_close()
            if resp.status_code == 404:
                return {"action": "PRAXIS_NOT_FOUND", "status": clean_mode, "praxis_ref_id": praxis_ref_id}
            if resp.status_code == 409:
                # Already terminal inside PRAXIS
                return {"action": "PRAXIS_ALREADY_CLOSED", "status": clean_mode, "praxis_ref_id": praxis_ref_id}
            resp.raise_for_status()
            return {"action": "PRAXIS_CLOSED", "status": clean_mode, "praxis_ref_id": praxis_ref_id}

    def poll_active_ops(self, db_path: Path | str) -> list[dict[str, Any]]:
        """
        Polls PRAXIS GET /api/dashboard for active OPs mapped by praxis_ref_id.
        Updates live OK/NOK progress and invokes rework_engine upon OP completion.
        """
        if self.mock_enabled:
            return []

        conn = open_erp_db(db_path)
        try:
            active_ops = conn.execute(
                """
                SELECT w.*
                FROM work_orders w
                JOIN customer_orders o ON o.order_id = w.parent_order_id
                WHERE w.praxis_ref_id IS NOT NULL
                  AND w.status IN ('DISPATCHED', 'QUEUED', 'RUNNING')
                  AND o.status != 'CANCELLED'
                """
            ).fetchall()
        finally:
            conn.close()

        if not active_ops:
            return []

        with self._new_client() as client:
            if not self._session_cookie and self.username and self.password:
                if not self._login(client):
                    raise RuntimeError("Failed to authenticate with PRAXIS MES Core.")
            resp = client.get("/api/dashboard")
            if resp.status_code == 401 and self.username and self.password:
                self._session_cookie = None
                if self._login(client):
                    resp = client.get("/api/dashboard")
            resp.raise_for_status()
            dashboard = resp.json()

        praxis_by_id = {
            wo["work_order_id"]: wo for wo in (dashboard.get("work_orders") or []) if "work_order_id" in wo
        }
        events: list[dict[str, Any]] = []

        for op in active_ops:
            pwo = praxis_by_id.get(op["praxis_ref_id"])
            if not pwo:
                continue

            p_status = str(pwo.get("status", "")).upper()
            ok_qty = int(pwo.get("ok_qty") or 0)
            nok_qty = int(pwo.get("nok_qty") or 0)

            if p_status in ("COMPLETED", "SHORT_CLOSED", "ABORTED"):
                dur_sec = _calc_exec_duration_sec(op["dispatched_at"], pwo.get("finished_at"))
                outcome = process_op_completion(
                    db_path=db_path,
                    op_id=op["op_id"],
                    ok_qty=ok_qty,
                    nok_qty=nok_qty,
                    execution_time_sec=dur_sec,
                    praxis_status=p_status,
                )
                events.append(outcome)
            else:
                mapped_status = (
                    "QUEUED" if p_status == "QUEUED"
                    else "RUNNING" if p_status in ("RUNNING", "HOLDING", "HELD")
                    else "DISPATCHED"
                )
                conn = open_erp_db(db_path)
                try:
                    conn.execute(
                        """
                        UPDATE work_orders
                        SET ok_qty = ?, nok_qty = ?, status = ?
                        WHERE op_id = ? AND status != 'COMPLETED'
                        """,
                        (ok_qty, nok_qty, mapped_status, op["op_id"]),
                    )
                    conn.commit()
                finally:
                    conn.close()

        return events
