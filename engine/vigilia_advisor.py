"""
NEXUS — Read-Only VIGILIA Health Advisor (Level 2/3 UNS Context)
Queries VIGILIA's protected REST API with a reusable session cookie (respecting
VIGILIA's 5/min login rate limit) and falls back gracefully to NOMINAL risk
whenever VIGILIA is offline, unreachable, or times out (> 1.5s).

Strictly read-only: never writes to VIGILIA databases or publishes to spBv1.0/#.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import logging
import os
from pathlib import Path
import statistics
from typing import Any

import httpx

from engine.db import open_erp_db, utc_now_iso

logger = logging.getLogger("nexus.vigilia_advisor")

HIGH_RISK_ANOMALY_THRESHOLD = 60.0
HIGH_RISK_OEE_THRESHOLD = 75.0


@dataclass(frozen=True)
class VigiliaHealthSnapshot:
    ts_utc: str
    source_status: str  # "LIVE" | "FALLBACK"
    risk_level: str     # "NOMINAL" | "HIGH"
    avg_oee_pct: float | None = None
    avg_temperature_c: float | None = None
    avg_vibration_mm_s: float | None = None
    max_anomaly_score: float | None = None
    fault_or_offline_assets: list[str] = field(default_factory=list)
    reason: str = ""
    devices: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_fallback_snapshot(reason: str = "VIGILIA unavailable; using NOMINAL fallback.") -> VigiliaHealthSnapshot:
    return VigiliaHealthSnapshot(
        ts_utc=utc_now_iso(),
        source_status="FALLBACK",
        risk_level="NOMINAL",
        avg_oee_pct=None,
        avg_temperature_c=None,
        avg_vibration_mm_s=None,
        max_anomaly_score=None,
        fault_or_offline_assets=[],
        reason=reason,
        devices=[],
    )


def evaluate_snapshot(
    overview_payload: dict[str, Any],
    oee_payload: dict[str, Any],
    ml_payload: dict[str, Any],
) -> VigiliaHealthSnapshot:
    """Combines VIGILIA's overview, OEE, and ML anomaly JSON into a risk snapshot."""
    overview_devices = overview_payload.get("devices") or []
    oee_by_id = {
        d["device_id"]: d for d in (oee_payload.get("devices") or []) if "device_id" in d
    }
    ml_by_id = {
        d["device_id"]: d for d in (ml_payload.get("devices") or []) if "device_id" in d
    }

    all_ids = sorted(
        {d.get("device_id") for d in overview_devices if d.get("device_id")}
        | set(oee_by_id.keys())
        | set(ml_by_id.keys())
    )
    overview_by_id = {
        d["device_id"]: d for d in overview_devices if "device_id" in d
    }

    temps: list[float] = []
    vibs: list[float] = []
    oees: list[float] = []
    anomalies: list[float] = []
    fault_or_offline: list[str] = []
    merged_devices: list[dict[str, Any]] = []

    for did in all_ids:
        ov = overview_by_id.get(did, {})
        latest = ov.get("latest") or {}
        oee_row = oee_by_id.get(did, {})
        ml_row = ml_by_id.get(did, {})

        online_state = str(ov.get("online_state", "ONLINE")).upper()
        machine_status = str(latest.get("status", "UNKNOWN")).upper()
        if online_state == "OFFLINE" or machine_status == "FAULT":
            fault_or_offline.append(f"{did}({online_state if online_state == 'OFFLINE' else machine_status})")

        temp = latest.get("temperature_c")
        vib = latest.get("vibration_mm_s")
        oee_val = oee_row.get("oee")
        anom_val = ml_row.get("anomaly_score")

        if isinstance(temp, (int, float)):
            temps.append(float(temp))
        if isinstance(vib, (int, float)):
            vibs.append(float(vib))
        if isinstance(oee_val, (int, float)):
            oees.append(float(oee_val))
        if isinstance(anom_val, (int, float)):
            anomalies.append(float(anom_val))

        merged_devices.append(
            {
                "device_id": did,
                "online_state": online_state,
                "status": machine_status,
                "temperature_c": round(float(temp), 2) if isinstance(temp, (int, float)) else None,
                "vibration_mm_s": round(float(vib), 2) if isinstance(vib, (int, float)) else None,
                "oee_pct": round(float(oee_val), 1) if isinstance(oee_val, (int, float)) else None,
                "anomaly_score": round(float(anom_val), 1) if isinstance(anom_val, (int, float)) else None,
                "severity": ml_row.get("severity"),
            }
        )

    avg_oee = round(statistics.fmean(oees), 1) if oees else None
    avg_temp = round(statistics.fmean(temps), 2) if temps else None
    avg_vib = round(statistics.fmean(vibs), 2) if vibs else None
    max_anom = round(max(anomalies), 1) if anomalies else None

    triggers: list[str] = []
    if max_anom is not None and max_anom >= HIGH_RISK_ANOMALY_THRESHOLD:
        triggers.append(f"anomaly_score={max_anom:.1f} >= {HIGH_RISK_ANOMALY_THRESHOLD:.0f}")
    if avg_oee is not None and avg_oee < HIGH_RISK_OEE_THRESHOLD:
        triggers.append(f"avg_oee={avg_oee:.1f}% < {HIGH_RISK_OEE_THRESHOLD:.0f}%")
    if fault_or_offline:
        triggers.append(f"degraded_assets={', '.join(fault_or_offline)}")

    if triggers:
        risk_level = "HIGH"
        reason = "High plant risk detected: " + "; ".join(triggers) + "."
    else:
        risk_level = "NOMINAL"
        if not all_ids:
            reason = "VIGILIA reachable with no active telemetry rows yet; treating as NOMINAL."
        else:
            oee_txt = f"{avg_oee:.1f}%" if avg_oee is not None else "n/a"
            anom_txt = f"{max_anom:.1f}" if max_anom is not None else "n/a"
            reason = f"Plant operating nominally (avg OEE={oee_txt}, peak anomaly={anom_txt})."

    return VigiliaHealthSnapshot(
        ts_utc=utc_now_iso(),
        source_status="LIVE",
        risk_level=risk_level,
        avg_oee_pct=avg_oee,
        avg_temperature_c=avg_temp,
        avg_vibration_mm_s=avg_vib,
        max_anomaly_score=max_anom,
        fault_or_offline_assets=fault_or_offline,
        reason=reason,
        devices=merged_devices,
    )


class VigiliaAdvisor:
    """Reusable HTTP client for read-only VIGILIA health snapshots."""

    def __init__(
        self,
        base_url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        timeout_sec: float | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = (base_url or os.getenv("VIGILIA_API_URL", "http://127.0.0.1:8000")).rstrip("/")
        self.username = username if username is not None else os.getenv("VIGILIA_USERNAME", "")
        self.password = password if password is not None else os.getenv("VIGILIA_PASSWORD", "")
        self.timeout_sec = (
            timeout_sec
            if timeout_sec is not None
            else float(os.getenv("VIGILIA_TIMEOUT_SEC", "1.5"))
        )
        self._transport = transport
        self._session_cookie: str | None = None

    def _new_client(self) -> httpx.Client:
        cookies = {"vigilia_session": self._session_cookie} if self._session_cookie else None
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
            "/api/v1/auth/login",
            json={"username": self.username, "password": self.password},
        )
        if resp.status_code != 200:
            logger.warning("VIGILIA login failed with HTTP %s", resp.status_code)
            return False
        cookie_val = resp.cookies.get("vigilia_session") or client.cookies.get("vigilia_session")
        if cookie_val:
            self._session_cookie = cookie_val
            client.cookies.clear()
            client.cookies.set("vigilia_session", cookie_val)
        return True

    def _fetch_all(self, client: httpx.Client) -> tuple[int, dict | None, dict | None, dict | None]:
        overview_r = client.get("/api/v1/overview")
        if overview_r.status_code == 401:
            return 401, None, None, None
        overview_r.raise_for_status()

        oee_r = client.get("/api/v1/oee")
        if oee_r.status_code == 401:
            return 401, None, None, None
        oee_r.raise_for_status()

        ml_r = client.get("/api/v1/ml/anomaly")
        if ml_r.status_code == 401:
            return 401, None, None, None
        ml_r.raise_for_status()

        return 200, overview_r.json(), oee_r.json(), ml_r.json()

    def get_health_snapshot(self) -> VigiliaHealthSnapshot:
        """Fetches a read-only plant health snapshot, falling back cleanly on any failure."""
        try:
            with self._new_client() as client:
                if not self._session_cookie and self.username and self.password:
                    if not self._login(client):
                        return build_fallback_snapshot(
                            "VIGILIA authentication failed; using NOMINAL fallback."
                        )

                status, ov, oee, ml = self._fetch_all(client)
                if status == 401:
                    self._session_cookie = None
                    if self.username and self.password and self._login(client):
                        status, ov, oee, ml = self._fetch_all(client)

                if status != 200 or ov is None or oee is None or ml is None:
                    return build_fallback_snapshot(
                        "VIGILIA returned HTTP 401 (configure read-only viewer credentials); using NOMINAL fallback."
                    )
                return evaluate_snapshot(ov, oee, ml)
        except httpx.TimeoutException:
            return build_fallback_snapshot(
                f"VIGILIA request timed out (> {self.timeout_sec:.1f}s); using NOMINAL fallback."
            )
        except Exception as exc:
            logger.debug("VIGILIA advisor fallback triggered: %s", exc)
            return build_fallback_snapshot(
                "VIGILIA unreachable; using NOMINAL fallback."
            )


def record_telemetry_sample(
    db_path: Path | str,
    parent_order_id: str,
    snapshot: VigiliaHealthSnapshot,
) -> None:
    """Stores a VIGILIA snapshot row tied to a parent customer order for receipt averages."""
    conn = open_erp_db(db_path)
    try:
        conn.execute(
            """
            INSERT INTO order_telemetry_samples (
                parent_order_id, ts_utc, source_status,
                avg_oee_pct, avg_temperature_c, avg_vibration_mm_s, max_anomaly_score
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                parent_order_id,
                snapshot.ts_utc,
                snapshot.source_status,
                snapshot.avg_oee_pct,
                snapshot.avg_temperature_c,
                snapshot.avg_vibration_mm_s,
                snapshot.max_anomaly_score,
            ),
        )
        conn.commit()
    finally:
        conn.close()
