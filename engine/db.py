"""
NEXUS — ERP/APS SQLite Database Layer (WAL Mode)
Manages items catalog, customer orders, work orders, VIGILIA telemetry samples,
and immutable order fulfillment receipts.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3

VALID_RECIPES: dict[str, dict[str, str]] = {
    "REC-FUR-01": {"process_type": "FURACAO", "target_asset": "cnc_01"},
    "REC-USI-01": {"process_type": "USINAGEM", "target_asset": "cnc_01"},
    "REC-EST-01": {"process_type": "ESTAMPAGEM", "target_asset": "press_01"},
}

DEFAULT_ITEMS_SEED: list[tuple[str, str, str]] = [
    ("PART-A100", "Motor End-Bell Housing (Drilled)", "REC-FUR-01"),
    ("PART-B200", "Rotor Hub Flange (Machined)", "REC-USI-01"),
    ("PART-C300", "Ribbed Chassis Tray (Stamped)", "REC-EST-01"),
]

ORDER_STATUSES = {
    "RECEIVED",
    "PLANNED",
    "IN_PRODUCTION",
    "REWORKING",
    "COMPLETED",
    "HOLD_QUALITY_ALERT",
    "CANCELLED",
}

WORK_ORDER_STATUSES = {
    "PLANNED",
    "DISPATCHED",
    "QUEUED",
    "RUNNING",
    "COMPLETED",
    "FAILED",
    "CANCELLED",
    "ABORTED",
    "SHORT_CLOSED",
}


def utc_now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def open_erp_db(db_path: Path | str) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_erp_db(db_path: Path | str) -> None:
    conn = open_erp_db(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS items (
                sku TEXT PRIMARY KEY,
                description TEXT NOT NULL,
                default_recipe_code TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS customer_orders (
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
                cancel_reason TEXT,
                updated_at TEXT,
                created_at TEXT NOT NULL,
                completed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS work_orders (
                op_id TEXT PRIMARY KEY,
                parent_order_id TEXT NOT NULL,
                praxis_ref_id TEXT,
                op_type TEXT NOT NULL,
                dispatch_mode TEXT NOT NULL,
                recipe_code TEXT NOT NULL,
                target_qty INTEGER NOT NULL,
                ok_qty INTEGER NOT NULL DEFAULT 0,
                nok_qty INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'PLANNED',
                execution_time_sec REAL DEFAULT 0.0,
                dispatched_at TEXT,
                completed_at TEXT,
                FOREIGN KEY (parent_order_id) REFERENCES customer_orders(order_id)
            );

            CREATE TABLE IF NOT EXISTS order_telemetry_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                parent_order_id TEXT NOT NULL,
                ts_utc TEXT NOT NULL,
                source_status TEXT NOT NULL,
                avg_oee_pct REAL,
                avg_temperature_c REAL,
                avg_vibration_mm_s REAL,
                max_anomaly_score REAL,
                FOREIGN KEY (parent_order_id) REFERENCES customer_orders(order_id)
            );

            CREATE TABLE IF NOT EXISTS order_receipts (
                receipt_id TEXT PRIMARY KEY,
                parent_order_id TEXT UNIQUE NOT NULL,
                generated_at TEXT NOT NULL,
                receipt_json TEXT NOT NULL,
                FOREIGN KEY (parent_order_id) REFERENCES customer_orders(order_id)
            );

            CREATE INDEX IF NOT EXISTS idx_wo_parent ON work_orders(parent_order_id);
            CREATE INDEX IF NOT EXISTS idx_wo_status ON work_orders(status);
            CREATE INDEX IF NOT EXISTS idx_telemetry_parent ON order_telemetry_samples(parent_order_id);
            """
        )

        now = utc_now_iso()
        conn.executemany(
            """
            INSERT OR IGNORE INTO items (sku, description, default_recipe_code, active, created_at)
            VALUES (?, ?, ?, 1, ?)
            """,
            [(sku, desc, recipe, now) for sku, desc, recipe in DEFAULT_ITEMS_SEED],
        )

        # Safe migrations for pre-existing databases created before edit/cancel support
        existing_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(customer_orders)").fetchall()
        }
        if "cancel_reason" not in existing_cols:
            conn.execute("ALTER TABLE customer_orders ADD COLUMN cancel_reason TEXT")
        if "updated_at" not in existing_cols:
            conn.execute("ALTER TABLE customer_orders ADD COLUMN updated_at TEXT")

        conn.commit()
    finally:
        conn.close()


def get_valid_skus(db_path: Path | str) -> set[str]:
    conn = open_erp_db(db_path)
    try:
        rows = conn.execute("SELECT sku FROM items WHERE active = 1").fetchall()
        return {row["sku"] for row in rows}
    finally:
        conn.close()


def get_sku_recipe_map(db_path: Path | str) -> dict[str, str]:
    conn = open_erp_db(db_path)
    try:
        rows = conn.execute(
            "SELECT sku, default_recipe_code FROM items WHERE active = 1"
        ).fetchall()
        return {row["sku"]: row["default_recipe_code"] for row in rows}
    finally:
        conn.close()
