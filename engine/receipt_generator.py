"""
NEXUS — Immutable Order Fulfillment Receipt Generator (JSON + Printable HTML)
Compiles order summary, PRAXIS execution breakdown (PRIMARY / REWORK OPs), and
averaged VIGILIA read-only plant-health context into order_receipts.
"""

from __future__ import annotations

from datetime import datetime, timezone
import html
import json
from pathlib import Path
import statistics
from typing import Any

from engine.db import open_erp_db, utc_now_iso


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.fromisoformat(normalized)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _avg_optional(values: list[float | int | None], digits: int = 2) -> float | None:
    clean = [float(v) for v in values if isinstance(v, (int, float))]
    if not clean:
        return None
    return round(statistics.fmean(clean), digits)


def _max_optional(values: list[float | int | None], digits: int = 1) -> float | None:
    clean = [float(v) for v in values if isinstance(v, (int, float))]
    if not clean:
        return None
    return round(max(clean), digits)


def generate_receipt(db_path: Path | str, parent_order_id: str) -> dict[str, Any]:
    """
    Compiles and persists an immutable fulfillment receipt for a COMPLETED order.
    Idempotent: returns the stored receipt if one was already generated.
    """
    conn = open_erp_db(db_path)
    try:
        existing = conn.execute(
            "SELECT receipt_json FROM order_receipts WHERE parent_order_id = ?",
            (parent_order_id,),
        ).fetchone()
        if existing:
            return json.loads(existing["receipt_json"])

        order = conn.execute(
            "SELECT * FROM customer_orders WHERE order_id = ?",
            (parent_order_id,),
        ).fetchone()
        if not order:
            raise ValueError(f"Order '{parent_order_id}' not found.")

        work_orders = conn.execute(
            """
            SELECT * FROM work_orders
            WHERE parent_order_id = ?
            ORDER BY CASE WHEN op_type = 'PRIMARY' THEN 0 ELSE 1 END, op_id ASC
            """,
            (parent_order_id,),
        ).fetchall()

        samples = conn.execute(
            """
            SELECT * FROM order_telemetry_samples
            WHERE parent_order_id = ?
            ORDER BY id ASC
            """,
            (parent_order_id,),
        ).fetchall()

        total_ok = sum(int(w["ok_qty"] or 0) for w in work_orders)
        total_nok = sum(int(w["nok_qty"] or 0) for w in work_orders)
        total_produced = total_ok + total_nok
        rework_rate_pct = (
            round((total_nok / total_produced) * 100.0, 2) if total_produced > 0 else 0.0
        )

        created_dt = _parse_iso_dt(order["created_at"])
        completed_at = order["completed_at"] or utc_now_iso()
        completed_dt = _parse_iso_dt(completed_at)
        lead_time_sec = (
            round(max(0.0, (completed_dt - created_dt).total_seconds()), 2)
            if created_dt and completed_dt
            else 0.0
        )

        has_live = any(s["source_status"] == "LIVE" for s in samples)
        health_source = "LIVE" if has_live else "FALLBACK"
        live_samples = [s for s in samples if s["source_status"] == "LIVE"]

        generated_at = utc_now_iso()
        receipt_id = f"RCP-{parent_order_id}"

        receipt: dict[str, Any] = {
            "receipt_id": receipt_id,
            "generated_at": generated_at,
            "order_summary": {
                "order_id": order["order_id"],
                "customer": order["customer"],
                "sku": order["sku"],
                "recipe_code": order["recipe_code"],
                "priority": int(order["priority"]),
                "due_date": order["due_date"],
                "target_quantity": int(order["target_quantity"]),
                "delivered_ok_qty": total_ok,
                "total_nok_qty": total_nok,
                "total_produced_qty": total_produced,
                "rework_rate_pct": rework_rate_pct,
                "rework_cycles_used": int(order["rework_cycles_used"]),
                "created_at": order["created_at"],
                "completed_at": completed_at,
                "total_lead_time_sec": lead_time_sec,
            },
            "execution_breakdown": [
                {
                    "op_id": w["op_id"],
                    "praxis_ref_id": w["praxis_ref_id"],
                    "op_type": w["op_type"],
                    "dispatch_mode": w["dispatch_mode"],
                    "recipe_code": w["recipe_code"],
                    "target_qty": int(w["target_qty"]),
                    "ok_qty": int(w["ok_qty"] or 0),
                    "nok_qty": int(w["nok_qty"] or 0),
                    "execution_time_sec": round(float(w["execution_time_sec"] or 0.0), 2),
                    "status": w["status"],
                    "dispatched_at": w["dispatched_at"],
                    "completed_at": w["completed_at"],
                }
                for w in work_orders
            ],
            "plant_health_context": {
                "source_status": health_source,
                "sample_count": len(samples),
                "avg_oee_pct": _avg_optional([s["avg_oee_pct"] for s in live_samples], 1),
                "avg_temperature_c": _avg_optional([s["avg_temperature_c"] for s in live_samples], 2),
                "avg_vibration_mm_s": _avg_optional([s["avg_vibration_mm_s"] for s in live_samples], 2),
                "peak_anomaly_score": _max_optional([s["max_anomaly_score"] for s in live_samples], 1),
                "plan_rationale": order["plan_rationale"] or "",
            },
        }

        conn.execute(
            """
            INSERT OR IGNORE INTO order_receipts (receipt_id, parent_order_id, generated_at, receipt_json)
            VALUES (?, ?, ?, ?)
            """,
            (receipt_id, parent_order_id, generated_at, json.dumps(receipt)),
        )
        conn.commit()
        return receipt
    finally:
        conn.close()


def get_receipt(db_path: Path | str, parent_order_id: str) -> dict[str, Any] | None:
    conn = open_erp_db(db_path)
    try:
        row = conn.execute(
            "SELECT receipt_json FROM order_receipts WHERE parent_order_id = ?",
            (parent_order_id,),
        ).fetchone()
        return json.loads(row["receipt_json"]) if row else None
    finally:
        conn.close()


def _fmt_val(val: Any, suffix: str = "") -> str:
    if val is None:
        return "N/A"
    return f"{val}{suffix}"


def render_receipt_html(receipt: dict[str, Any]) -> str:
    """Renders a clean, XSS-safe, print-ready HTML Fulfillment Receipt."""
    esc = html.escape
    summary = receipt["order_summary"]
    health = receipt["plant_health_context"]
    ops = receipt["execution_breakdown"]

    rows_html = "\n".join(
        f"""
        <tr>
          <td class="mono">{esc(str(op['op_id']))}</td>
          <td class="mono">{esc(str(op.get('praxis_ref_id') or '—'))}</td>
          <td><span class="tag tag-{esc(str(op['op_type']).lower())}">{esc(str(op['op_type']))}</span></td>
          <td>{esc(str(op['dispatch_mode']))}</td>
          <td class="num">{int(op['target_qty'])}</td>
          <td class="num ok">{int(op['ok_qty'])}</td>
          <td class="num nok">{int(op['nok_qty'])}</td>
          <td class="num">{float(op['execution_time_sec']):.1f}s</td>
          <td>{esc(str(op['status']))}</td>
        </tr>"""
        for op in ops
    )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>NEXUS Fulfillment Receipt — {esc(str(receipt['receipt_id']))}</title>
  <style>
    :root {{
      --bg: #f6f7f9;
      --paper: #ffffff;
      --ink: #111827;
      --muted: #6b7280;
      --line: #e5e7eb;
      --accent: #0f766e;
      --ok: #15803d;
      --nok: #b91c1c;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 28px 16px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--ink);
    }}
    .sheet {{
      max-width: 920px;
      margin: 0 auto;
      background: var(--paper);
      border: 1px solid var(--line);
      border-radius: 10px;
      padding: 32px 36px;
      box-shadow: 0 8px 28px rgba(17, 24, 39, 0.06);
    }}
    .header {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      border-bottom: 2px solid var(--ink);
      padding-bottom: 16px;
      margin-bottom: 24px;
      gap: 16px;
    }}
    .brand {{ font-size: 22px; font-weight: 800; letter-spacing: 0.04em; }}
    .sub {{ font-size: 12px; color: var(--muted); margin-top: 4px; }}
    .meta {{ text-align: right; font-size: 12px; color: var(--muted); }}
    .meta strong {{ color: var(--ink); font-size: 14px; display: block; }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 12px;
      margin-bottom: 24px;
    }}
    .kpi {{
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 12px 14px;
    }}
    .kpi label {{ display: block; font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }}
    .kpi strong {{ display: block; font-size: 18px; margin-top: 4px; }}
    h2 {{
      font-size: 13px;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--accent);
      margin: 22px 0 10px;
    }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ padding: 9px 8px; border-bottom: 1px solid var(--line); text-align: left; }}
    th {{ font-size: 11px; text-transform: uppercase; color: var(--muted); background: #f9fafb; }}
    .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }}
    .ok {{ color: var(--ok); font-weight: 600; }}
    .nok {{ color: var(--nok); font-weight: 600; }}
    .tag {{ display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: 600; }}
    .tag-primary {{ background: #e0f2fe; color: #075985; }}
    .tag-rework {{ background: #fef3c7; color: #92400e; }}
    .rationale {{
      background: #f9fafb;
      border-left: 3px solid var(--accent);
      padding: 10px 14px;
      font-size: 13px;
      color: #374151;
      margin-top: 10px;
    }}
    .actions {{ margin-top: 24px; text-align: right; }}
    .btn {{
      background: var(--ink);
      color: #fff;
      border: 0;
      border-radius: 6px;
      padding: 9px 16px;
      cursor: pointer;
      font-size: 13px;
      font-weight: 600;
    }}
    @media print {{
      body {{ background: #fff; padding: 0; }}
      .sheet {{ border: 0; box-shadow: none; padding: 0; max-width: none; }}
      .actions {{ display: none; }}
    }}
  </style>
</head>
<body>
  <article class="sheet">
    <header class="header">
      <div>
        <div class="brand">NEXUS // FULFILLMENT RECEIPT</div>
        <div class="sub">Level 4 Order Orchestrator · Closed-Loop Manufacturing Certificate</div>
      </div>
      <div class="meta">
        <strong>{esc(str(receipt['receipt_id']))}</strong>
        Generated: {esc(str(receipt['generated_at']))}<br />
        Order: {esc(str(summary['order_id']))}
      </div>
    </header>

    <section class="grid">
      <div class="kpi"><label>Customer</label><strong>{esc(str(summary['customer']))}</strong></div>
      <div class="kpi"><label>SKU / Recipe</label><strong class="mono">{esc(str(summary['sku']))} · {esc(str(summary['recipe_code']).replace(',', ', '))}</strong></div>
      <div class="kpi"><label>Target / OK / NOK</label><strong>{summary['target_quantity']} / <span class="ok">{summary['delivered_ok_qty']}</span> / <span class="nok">{summary['total_nok_qty']}</span></strong></div>
      <div class="kpi"><label>Rework Rate / Lead</label><strong>{summary['rework_rate_pct']}% · {summary['total_lead_time_sec']}s</strong></div>
    </section>

    <h2>Execution Breakdown (Source: PRAXIS)</h2>
    <table>
      <thead>
        <tr>
          <th>OP ID</th>
          <th>PRAXIS Ref</th>
          <th>Type</th>
          <th>Mode</th>
          <th class="num">Target</th>
          <th class="num">OK</th>
          <th class="num">NOK</th>
          <th class="num">Duration</th>
          <th>Status</th>
        </tr>
      </thead>
      <tbody>
        {rows_html}
      </tbody>
    </table>

    <h2>Plant Health Context (Source: VIGILIA — Read-Only)</h2>
    <section class="grid">
      <div class="kpi"><label>Source Status</label><strong>{esc(str(health['source_status']))} ({health['sample_count']} {"sample" if health["sample_count"] == 1 else "samples"})</strong></div>
      <div class="kpi"><label>Avg OEE</label><strong>{esc(_fmt_val(health['avg_oee_pct'], '%'))}</strong></div>
      <div class="kpi"><label>Avg Temp / Vib</label><strong>{esc(_fmt_val(health['avg_temperature_c'], ' °C'))} / {esc(_fmt_val(health['avg_vibration_mm_s'], ' mm/s'))}</strong></div>
      <div class="kpi"><label>Peak Anomaly</label><strong>{esc(_fmt_val(health['peak_anomaly_score']))}</strong></div>
    </section>
    <div class="rationale"><strong>Initial Plan Rationale:</strong> {esc(str(health['plan_rationale']))}</div>

    <div class="actions">
      <button class="btn" type="button" onclick="window.print()">Print / Save as PDF</button>
    </div>
  </article>
</body>
</html>
"""
