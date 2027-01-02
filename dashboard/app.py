"""
NEXUS — Level 4 Order Orchestrator, APS & Closed-Loop Fulfillment Engine (FastAPI)
Serves the protected REST API and the flagship Dark/Light industrial HUD with
RBAC, isolated auth DB (WAL), opaque hashed sessions, rate limiting, strict CSP,
and background PRAXIS polling when live mode is active.

Usage:
    python dashboard/app.py
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import uvicorn

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent
STATIC_DIR = BASE_DIR / "static"

load_dotenv(PROJECT_ROOT / ".env")
sys.path.insert(0, str(PROJECT_ROOT))

from dashboard import auth  # noqa: E402
from engine.db import (  # noqa: E402
    VALID_RECIPES,
    get_valid_skus,
    init_erp_db,
    open_erp_db,
    utc_now_iso,
)
from engine.order_parser import (  # noqa: E402
    MAX_ORDER_FILE_BYTES,
    OrderValidationError,
    parse_order_bytes,
    parse_order_text,
)
from engine.planner import create_order_plan, update_order_plan  # noqa: E402
from engine.praxis_bridge import PraxisBridge  # noqa: E402
from engine.receipt_generator import get_receipt, render_receipt_html  # noqa: E402
from engine.rework_engine import process_op_completion  # noqa: E402
from engine.vigilia_advisor import VigiliaAdvisor, record_telemetry_sample  # noqa: E402

logger = logging.getLogger("nexus.app")

NEXUS_HOST = os.getenv("NEXUS_HOST", "127.0.0.1")
NEXUS_PORT = int(os.getenv("NEXUS_PORT", "8050"))
ERP_DB_PATH = Path(os.getenv("NEXUS_ERP_DB", PROJECT_ROOT / "nexus_erp.db"))
AUTH_DB_PATH = Path(os.getenv("NEXUS_AUTH_DB", PROJECT_ROOT / "nexus_auth.db"))
POLL_INTERVAL_SEC = float(os.getenv("PRAXIS_POLL_INTERVAL_SEC", "2.0"))
CALLBACK_TOKEN = os.getenv("PRAXIS_CALLBACK_TOKEN", "")


def _is_truthy(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


class NexusConfig:
    """Mutable runtime container to make isolated testing with TestClient trivial."""

    def __init__(self) -> None:
        self.erp_db: Path = ERP_DB_PATH
        self.auth_db: Path = AUTH_DB_PATH
        self.callback_token: str = CALLBACK_TOKEN
        self.poll_interval_sec: float = POLL_INTERVAL_SEC
        self.advisor: VigiliaAdvisor = VigiliaAdvisor()
        self.bridge: PraxisBridge = PraxisBridge(
            mock_enabled=_is_truthy(os.getenv("PRAXIS_MOCK_ENABLED", "true"))
        )


CONFIG = NexusConfig()


class SetupRequest(BaseModel):
    username: str
    password: str


class LoginRequest(BaseModel):
    username: str
    password: str


class CreateUserRequest(BaseModel):
    username: str
    password: str
    role: str = "viewer"


class DeleteSelfRequest(BaseModel):
    username: str
    password: str


class DispatchRequest(BaseModel):
    fault_rate: float | None = Field(default=None, ge=0.0, le=1.0)


class EditOrderRequest(BaseModel):
    content: str


class CancelOrderRequest(BaseModel):
    reason: str
    mode: str = "SHORT_CLOSED"  # SHORT_CLOSED | ABORTED
    force_local: bool = False


class PraxisCallbackRequest(BaseModel):
    op_id: str
    ok_qty: int = Field(ge=0)
    nok_qty: int = Field(ge=0)
    execution_time_sec: float = Field(default=0.0, ge=0.0)


class MockCompleteRequest(BaseModel):
    op_id: str
    ok_qty: int = Field(ge=0)
    nok_qty: int = Field(ge=0)
    execution_time_sec: float = Field(default=12.0, ge=0.0)


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=auth.SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=auth.COOKIE_SECURE,
        path="/",
        max_age=auth.SESSION_TTL_HOURS * 3600,
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        key=auth.SESSION_COOKIE_NAME,
        httponly=True,
        samesite="lax",
        secure=auth.COOKIE_SECURE,
        path="/",
    )


def require_auth(request: Request) -> dict[str, Any]:
    token = request.cookies.get(auth.SESSION_COOKIE_NAME)
    user = auth.get_session_user(CONFIG.auth_db, token)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def require_planner(user: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
    if user["role"] not in auth.PLAN_WRITE_ROLES:
        raise HTTPException(status_code=403, detail="Insufficient permissions (planner or admin required)")
    return user


def require_admin(user: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Insufficient permissions (admin required)")
    return user


def require_local_only(request: Request) -> None:
    """Blocks external / tunneled access to login-screen self-service account routes."""
    host = request.client.host if request.client else None
    if not auth.is_local_request(host, request.headers):
        raise HTTPException(
            status_code=403,
            detail="Local loopback access (127.0.0.1) only — proxy headers rejected.",
        )


async def _praxis_poll_loop() -> None:
    """Background task polling PRAXIS GET /api/dashboard when live mode is active."""
    while True:
        await asyncio.sleep(max(0.5, CONFIG.poll_interval_sec))
        if CONFIG.bridge.mock_enabled:
            continue
        try:
            events = await asyncio.to_thread(CONFIG.bridge.poll_active_ops, CONFIG.erp_db)
            for evt in events:
                if evt.get("rework_op"):
                    logger.info(
                        "Auto-rework OP created for %s: %s",
                        evt["parent_order_id"],
                        evt["rework_op"]["op_id"],
                    )
        except Exception as exc:
            logger.debug("PRAXIS background poll skipped: %s", exc)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_erp_db(CONFIG.erp_db)
    auth.init_auth_db(CONFIG.auth_db)
    poll_task: asyncio.Task | None = None
    if not CONFIG.bridge.mock_enabled:
        poll_task = asyncio.create_task(_praxis_poll_loop())
    try:
        yield
    finally:
        if poll_task is not None:
            poll_task.cancel()
            with suppress(asyncio.CancelledError):
                await poll_task


app = FastAPI(
    title="NEXUS — Level 4 Order Orchestrator & APS",
    version="1.0.0",
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "img-src 'self' data:; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "connect-src 'self'"
    )
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, must-revalidate"
    return response


# ─── Public / Auth Endpoints ─────────────────────────────────────────────────
@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/api/v1/auth/status")
def auth_status(request: Request):
    init_erp_db(CONFIG.erp_db)
    auth.init_auth_db(CONFIG.auth_db)
    needs_setup = auth.needs_initial_setup(CONFIG.auth_db)
    local_ok = auth.is_local_request(
        request.client.host if request.client else None,
        request.headers,
    )
    token = request.cookies.get(auth.SESSION_COOKIE_NAME)
    user = auth.get_session_user(CONFIG.auth_db, token)
    if user:
        return {
            "needs_setup": False,
            "authenticated": True,
            "username": user["username"],
            "role": user["role"],
            "local_registration_enabled": local_ok,
        }
    return {
        "needs_setup": needs_setup,
        "authenticated": False,
        "username": None,
        "role": None,
        "local_registration_enabled": local_ok,
    }


@app.post("/api/v1/auth/setup")
def auth_setup(body: SetupRequest, request: Request, response: Response):
    auth.init_auth_db(CONFIG.auth_db)
    client_ip = auth.get_client_ip(request.client.host if request.client else None, request.headers)
    try:
        user = auth.setup_first_user(CONFIG.auth_db, body.username, body.password, client_ip)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    token = auth.create_session(CONFIG.auth_db, user["id"])
    _set_session_cookie(response, token)
    return {"authenticated": True, "username": user["username"], "role": user["role"]}


@app.post("/api/v1/auth/login")
def auth_login(body: LoginRequest, request: Request, response: Response):
    client_ip = auth.get_client_ip(request.client.host if request.client else None, request.headers)
    if not auth.check_rate_limit(client_ip, body.username):
        auth.log_audit(CONFIG.auth_db, body.username.strip().lower(), client_ip, "login_rate_limited")
        raise HTTPException(status_code=429, detail="Too many login attempts. Try again in 1 minute.")

    user = auth.authenticate_user(CONFIG.auth_db, body.username, body.password)
    if not user:
        auth.log_audit(CONFIG.auth_db, body.username.strip().lower(), client_ip, "login_failed")
        raise HTTPException(status_code=401, detail="Invalid username or password")

    auth.clear_rate_limit(client_ip, body.username)
    token = auth.create_session(CONFIG.auth_db, user["id"])
    _set_session_cookie(response, token)
    auth.log_audit(CONFIG.auth_db, user["username"], client_ip, "login_success")
    return {"authenticated": True, "username": user["username"], "role": user["role"]}


@app.post("/api/v1/auth/logout")
def auth_logout(request: Request, response: Response):
    client_ip = auth.get_client_ip(request.client.host if request.client else None, request.headers)
    token = request.cookies.get(auth.SESSION_COOKIE_NAME)
    user = auth.get_session_user(CONFIG.auth_db, token)
    auth.delete_session(CONFIG.auth_db, token)
    _clear_session_cookie(response)
    if user:
        auth.log_audit(CONFIG.auth_db, user["username"], client_ip, "logout")
    return {"authenticated": False}


@app.post("/api/v1/auth/register", dependencies=[Depends(require_local_only)])
def auth_register(body: CreateUserRequest, request: Request):
    """Creates a new account from the login screen (strictly restricted to local 127.0.0.1)."""
    auth.init_auth_db(CONFIG.auth_db)
    client_ip = auth.get_client_ip(request.client.host if request.client else None, request.headers)
    if not auth.check_rate_limit(client_ip, f"reg:{body.username}"):
        raise HTTPException(status_code=429, detail="Too many registration attempts. Try again in 1 minute.")
    try:
        user = auth.create_user(CONFIG.auth_db, body.username, body.password, body.role)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    auth.clear_rate_limit(client_ip, f"reg:{body.username}")
    auth.log_audit(
        CONFIG.auth_db,
        user["username"],
        client_ip,
        "auth_register",
        target_id=user["username"],
        details=f"role={user['role']} (local loopback)",
    )
    return {"created": True, **user}


@app.post("/api/v1/auth/delete-self", dependencies=[Depends(require_local_only)])
def auth_delete_self(body: DeleteSelfRequest, request: Request, response: Response):
    """Deletes an account from the login screen after verifying its own password (127.0.0.1 only)."""
    client_ip = auth.get_client_ip(request.client.host if request.client else None, request.headers)
    if not auth.check_rate_limit(client_ip, f"del:{body.username}"):
        raise HTTPException(status_code=429, detail="Too many attempts. Try again in 1 minute.")
    verified = auth.authenticate_user(CONFIG.auth_db, body.username, body.password)
    if not verified:
        auth.log_audit(CONFIG.auth_db, body.username.strip().lower(), client_ip, "auth_delete_failed")
        raise HTTPException(status_code=401, detail="Invalid username or password")
    try:
        deleted = auth.delete_user(CONFIG.auth_db, verified["username"], prevent_last_admin=True)
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    auth.clear_rate_limit(client_ip, f"del:{body.username}")
    current_token = request.cookies.get(auth.SESSION_COOKIE_NAME)
    current_user = auth.get_session_user(CONFIG.auth_db, current_token)
    if current_token and (current_user is None or current_user["username"] == deleted["username"]):
        _clear_session_cookie(response)
    auth.log_audit(
        CONFIG.auth_db,
        deleted["username"],
        client_ip,
        "auth_delete_self",
        target_id=deleted["username"],
        details=f"role={deleted['role']} (local loopback)",
    )
    return {"deleted": True, **deleted}


@app.get("/api/v1/users")
def list_users(_admin: dict = Depends(require_admin)):
    return {"users": auth.list_users(CONFIG.auth_db)}


@app.post("/api/v1/users")
def create_user(body: CreateUserRequest, request: Request, admin: dict = Depends(require_admin)):
    try:
        user = auth.create_user(CONFIG.auth_db, body.username, body.password, body.role)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    client_ip = auth.get_client_ip(request.client.host if request.client else None, request.headers)
    auth.log_audit(
        CONFIG.auth_db,
        admin["username"],
        client_ip,
        "user_create",
        target_id=user["username"],
        details=f"role={user['role']}",
    )
    return user


@app.delete("/api/v1/users/{username}")
def delete_user_endpoint(username: str, request: Request, admin: dict = Depends(require_admin)):
    clean_target = username.strip().lower()
    if clean_target == admin["username"]:
        raise HTTPException(status_code=409, detail="You cannot delete your currently signed-in account.")
    try:
        deleted = auth.delete_user(CONFIG.auth_db, clean_target, prevent_last_admin=True)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    client_ip = auth.get_client_ip(request.client.host if request.client else None, request.headers)
    auth.log_audit(
        CONFIG.auth_db,
        admin["username"],
        client_ip,
        "user_delete",
        target_id=deleted["username"],
        details=f"role={deleted['role']}",
    )
    return {"deleted": True, **deleted}


# ─── Metadata & Read-Only Advisor ────────────────────────────────────────────
@app.get("/api/v1/meta")
def meta(_user: dict = Depends(require_auth)):
    conn = open_erp_db(CONFIG.erp_db)
    try:
        items = [
            dict(r)
            for r in conn.execute(
                "SELECT sku, description, default_recipe_code FROM items WHERE active = 1 ORDER BY sku"
            ).fetchall()
        ]
    finally:
        conn.close()
    return {
        "praxis_mock_enabled": CONFIG.bridge.mock_enabled,
        "praxis_api_url": CONFIG.bridge.base_url,
        "vigilia_api_url": CONFIG.advisor.base_url,
        "items": items,
        "recipes": [
            {"recipe_code": code, **info} for code, info in sorted(VALID_RECIPES.items())
        ],
    }


@app.get("/api/v1/vigilia/health")
def vigilia_health(_user: dict = Depends(require_auth)):
    return CONFIG.advisor.get_health_snapshot().to_dict()


@app.get("/api/v1/audit")
def audit_logs(_user: dict = Depends(require_planner)):
    return {"logs": auth.list_audit_logs(CONFIG.auth_db, limit=60)}


# ─── Order Intake, Tracking & Dispatch ───────────────────────────────────────
@app.post("/api/v1/orders/upload-txt")
async def upload_order_txt(
    request: Request,
    file: UploadFile | None = File(default=None),
    raw_text: str | None = Form(default=None),
    user: dict = Depends(require_planner),
):
    content_type = (request.headers.get("content-type") or "").lower()
    valid_skus = get_valid_skus(CONFIG.erp_db)

    try:
        if file is not None:
            raw_bytes = await file.read(MAX_ORDER_FILE_BYTES + 1)
            parsed = parse_order_bytes(raw_bytes, valid_skus=valid_skus)
        elif raw_text is not None:
            parsed = parse_order_text(raw_text, valid_skus=valid_skus)
        elif "application/json" in content_type:
            body = await request.json()
            text = str(body.get("content", "")) if isinstance(body, dict) else ""
            parsed = parse_order_text(text, valid_skus=valid_skus)
        else:
            raise OrderValidationError("Provide a .txt file upload or raw_text order payload.")
    except OrderValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": exc.message, "errors": exc.errors},
        )

    snapshot = CONFIG.advisor.get_health_snapshot()
    try:
        plan = create_order_plan(CONFIG.erp_db, parsed, snapshot)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    client_ip = auth.get_client_ip(request.client.host if request.client else None, request.headers)
    auth.log_audit(
        CONFIG.auth_db,
        user["username"],
        client_ip,
        "order_upload",
        target_id=parsed.order_id,
        details=(
            f"qty={parsed.quantity}, recipe={parsed.recipe_code}, "
            f"batches={len(plan['work_orders'])}, vigilia={snapshot.source_status}/{snapshot.risk_level}"
        ),
    )
    return plan


@app.get("/api/v1/orders")
def list_orders(_user: dict = Depends(require_auth)):
    conn = open_erp_db(CONFIG.erp_db)
    try:
        rows = conn.execute(
            """
            SELECT
                o.*,
                COALESCE(SUM(w.ok_qty), 0) AS ok_qty,
                COALESCE(SUM(w.nok_qty), 0) AS nok_qty,
                COUNT(w.op_id) AS op_count,
                SUM(CASE WHEN w.op_type = 'REWORK' THEN 1 ELSE 0 END) AS rework_op_count,
                SUM(CASE WHEN w.status = 'PLANNED' THEN 1 ELSE 0 END) AS planned_op_count,
                SUM(CASE WHEN w.status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed_op_count,
                r.receipt_id
            FROM customer_orders o
            LEFT JOIN work_orders w ON w.parent_order_id = o.order_id
            LEFT JOIN order_receipts r ON r.parent_order_id = o.order_id
            GROUP BY o.order_id
            ORDER BY o.created_at DESC
            """
        ).fetchall()

        rp_rows = conn.execute(
            """
            SELECT
                parent_order_id,
                recipe_code,
                COALESCE(SUM(CASE WHEN op_type = 'PRIMARY' THEN target_qty ELSE 0 END), 0) AS target_qty,
                COALESCE(SUM(ok_qty), 0) AS ok_qty,
                COALESCE(SUM(nok_qty), 0) AS nok_qty,
                SUM(CASE WHEN op_type = 'REWORK' THEN 1 ELSE 0 END) AS rework_op_count,
                SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed_op_count,
                COUNT(op_id) AS op_count
            FROM work_orders
            GROUP BY parent_order_id, recipe_code
            ORDER BY parent_order_id ASC, recipe_code ASC
            """
        ).fetchall()
        recipe_map: dict[str, list[dict[str, Any]]] = {}
        for r in rp_rows:
            recipe_map.setdefault(r["parent_order_id"], []).append(
                {
                    "recipe_code": r["recipe_code"],
                    "target_qty": int(r["target_qty"] or 0),
                    "ok_qty": int(r["ok_qty"] or 0),
                    "nok_qty": int(r["nok_qty"] or 0),
                    "rework_op_count": int(r["rework_op_count"] or 0),
                    "completed_op_count": int(r["completed_op_count"] or 0),
                    "op_count": int(r["op_count"] or 0),
                }
            )

        orders = []
        for row in rows:
            item = dict(row)
            item["ok_qty"] = int(item["ok_qty"] or 0)
            item["nok_qty"] = int(item["nok_qty"] or 0)
            item["op_count"] = int(item["op_count"] or 0)
            item["rework_op_count"] = int(item["rework_op_count"] or 0)
            item["planned_op_count"] = int(item["planned_op_count"] or 0)
            item["completed_op_count"] = int(item["completed_op_count"] or 0)
            item["recipe_progress"] = recipe_map.get(item["order_id"], [])
            if item.get("vigilia_initial_snapshot"):
                try:
                    snap = json.loads(item["vigilia_initial_snapshot"])
                    item["vigilia_source_status"] = snap.get("source_status")
                    item["vigilia_risk_level"] = snap.get("risk_level")
                except Exception:
                    item["vigilia_source_status"] = None
                    item["vigilia_risk_level"] = None
            item.pop("raw_txt_content", None)
            item.pop("vigilia_initial_snapshot", None)
            orders.append(item)

        return {"orders": orders}
    finally:
        conn.close()


@app.get("/api/v1/orders/{order_id}")
def get_order_detail(order_id: str, _user: dict = Depends(require_auth)):
    conn = open_erp_db(CONFIG.erp_db)
    try:
        order = conn.execute(
            "SELECT * FROM customer_orders WHERE order_id = ?",
            (order_id.strip().upper(),),
        ).fetchone()
        if not order:
            raise HTTPException(status_code=404, detail=f"Order '{order_id}' not found.")

        work_orders = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM work_orders
                WHERE parent_order_id = ?
                ORDER BY CASE WHEN op_type = 'PRIMARY' THEN 0 ELSE 1 END, op_id ASC
                """,
                (order["order_id"],),
            ).fetchall()
        ]
        samples = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM order_telemetry_samples
                WHERE parent_order_id = ?
                ORDER BY id ASC
                """,
                (order["order_id"],),
            ).fetchall()
        ]
    finally:
        conn.close()

    order_dict = dict(order)
    if order_dict.get("vigilia_initial_snapshot"):
        try:
            order_dict["vigilia_initial_snapshot"] = json.loads(order_dict["vigilia_initial_snapshot"])
        except Exception:
            order_dict["vigilia_initial_snapshot"] = None

    order_dict["ok_qty"] = sum(int(w["ok_qty"] or 0) for w in work_orders)
    order_dict["nok_qty"] = sum(int(w["nok_qty"] or 0) for w in work_orders)

    by_recipe: dict[str, dict[str, Any]] = {}
    for w in work_orders:
        rc = w["recipe_code"]
        entry = by_recipe.setdefault(
            rc,
            {
                "recipe_code": rc,
                "target_qty": 0,
                "ok_qty": 0,
                "nok_qty": 0,
                "rework_op_count": 0,
                "completed_op_count": 0,
                "op_count": 0,
            },
        )
        if w["op_type"] == "PRIMARY":
            entry["target_qty"] += int(w["target_qty"] or 0)
        else:
            entry["rework_op_count"] += 1
        entry["ok_qty"] += int(w["ok_qty"] or 0)
        entry["nok_qty"] += int(w["nok_qty"] or 0)
        if w["status"] == "COMPLETED":
            entry["completed_op_count"] += 1
        entry["op_count"] += 1
    order_dict["recipe_progress"] = [by_recipe[k] for k in sorted(by_recipe.keys())]

    return {
        "order": order_dict,
        "work_orders": work_orders,
        "telemetry_samples": samples,
        "receipt": get_receipt(CONFIG.erp_db, order["order_id"]),
    }


@app.put("/api/v1/orders/{order_id}")
def edit_order(
    order_id: str,
    body: EditOrderRequest,
    request: Request,
    user: dict = Depends(require_planner),
):
    target_id = order_id.strip().upper()
    valid_skus = get_valid_skus(CONFIG.erp_db)
    try:
        parsed = parse_order_text(body.content, valid_skus=valid_skus)
    except OrderValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": exc.message, "errors": exc.errors},
        )

    snapshot = CONFIG.advisor.get_health_snapshot()
    try:
        plan = update_order_plan(CONFIG.erp_db, target_id, parsed, snapshot)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc), "errors": [str(exc)]})

    client_ip = auth.get_client_ip(request.client.host if request.client else None, request.headers)
    auth.log_audit(
        CONFIG.auth_db,
        user["username"],
        client_ip,
        "order_edit",
        target_id=target_id,
        details=f"qty={parsed.quantity}, recipe={parsed.recipe_code}, batches={len(plan['work_orders'])}",
    )
    return plan


@app.post("/api/v1/orders/{order_id}/cancel")
def cancel_order(
    order_id: str,
    body: CancelOrderRequest,
    request: Request,
    user: dict = Depends(require_planner),
):
    target_id = order_id.strip().upper()
    reason = " ".join(body.reason.strip().split())
    if len(reason) < 3:
        raise HTTPException(status_code=400, detail="Cancellation reason is required (min 3 characters).")
    if len(reason) > 240:
        raise HTTPException(status_code=400, detail="Cancellation reason must not exceed 240 characters.")
    mode = body.mode.strip().upper()
    if mode not in ("SHORT_CLOSED", "ABORTED"):
        raise HTTPException(status_code=400, detail="mode must be SHORT_CLOSED or ABORTED.")

    conn = open_erp_db(CONFIG.erp_db)
    try:
        order = conn.execute(
            "SELECT * FROM customer_orders WHERE order_id = ?",
            (target_id,),
        ).fetchone()
        if not order:
            raise HTTPException(status_code=404, detail=f"Order '{target_id}' not found.")
        if order["status"] in ("COMPLETED", "CANCELLED"):
            raise HTTPException(
                status_code=409,
                detail=f"Order '{target_id}' is already finalized ({order['status']}).",
            )
        child_ops = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM work_orders WHERE parent_order_id = ? ORDER BY op_id ASC",
                (target_id,),
            ).fetchall()
        ]
    finally:
        conn.close()

    # Cancel QUEUED / PLANNED OPs BEFORE closing RUNNING/DISPATCHED ones so
    # PRAXIS never auto-promotes a sibling queued OP during cancellation.
    order_rank = {"QUEUED": 0, "PLANNED": 1, "DISPATCHED": 2, "RUNNING": 3}
    non_terminal = sorted(
        (
            op
            for op in child_ops
            if op["status"] not in ("COMPLETED", "CANCELLED", "ABORTED", "SHORT_CLOSED")
        ),
        key=lambda op: (order_rank.get(op["status"], 4), op["op_id"]),
    )
    praxis_actions: list[dict[str, Any]] = []
    op_final_statuses: dict[str, str] = {}

    for op in non_terminal:
        if op["praxis_ref_id"] and not body.force_local:
            try:
                res = CONFIG.bridge.cancel_op(
                    op["praxis_ref_id"],
                    op["status"],
                    mode=mode,
                    reason=reason,
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=502,
                    detail=f"Failed to stop PRAXIS OP '{op['praxis_ref_id']}': {exc}. Retry with force_local=true to cancel locally.",
                )
            praxis_actions.append({"op_id": op["op_id"], **res})
            op_final_statuses[op["op_id"]] = res.get("status", mode)
        else:
            praxis_actions.append(
                {
                    "op_id": op["op_id"],
                    "praxis_ref_id": op["praxis_ref_id"],
                    "action": "FORCED_LOCAL_CANCEL" if op["praxis_ref_id"] else "LOCAL_CANCEL",
                    "status": "CANCELLED",
                }
            )
            op_final_statuses[op["op_id"]] = "CANCELLED"

    now = utc_now_iso()
    conn = open_erp_db(CONFIG.erp_db)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        for op_id, new_st in op_final_statuses.items():
            conn.execute(
                """
                UPDATE work_orders
                SET status = ?, completed_at = COALESCE(completed_at, ?)
                WHERE op_id = ? AND status NOT IN ('COMPLETED', 'CANCELLED', 'ABORTED', 'SHORT_CLOSED')
                """,
                (new_st, now, op_id),
            )
        conn.execute(
            """
            UPDATE customer_orders
            SET status = 'CANCELLED', cancel_reason = ?, completed_at = ?, updated_at = ?
            WHERE order_id = ?
            """,
            (reason, now, now, target_id),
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

    client_ip = auth.get_client_ip(request.client.host if request.client else None, request.headers)
    refs = ",".join(
        f"{a.get('praxis_ref_id') or a['op_id']}:{a.get('action', 'LOCAL')}"
        for a in praxis_actions
    )
    auth.log_audit(
        CONFIG.auth_db,
        user["username"],
        client_ip,
        "order_cancel",
        target_id=target_id,
        details=f"mode={mode}, reason={reason}, ops={refs}",
    )
    return {
        "order_id": target_id,
        "status": "CANCELLED",
        "mode": mode,
        "cancel_reason": reason,
        "ops_cancelled": praxis_actions,
    }


@app.post("/api/v1/orders/{order_id}/dispatch")
def dispatch_order(
    order_id: str,
    request: Request,
    body: DispatchRequest | None = None,
    user: dict = Depends(require_planner),
):
    fault_rate = body.fault_rate if body else None
    try:
        result = CONFIG.bridge.dispatch_order(
            CONFIG.erp_db,
            order_id.strip().upper(),
            fault_rate=fault_rate,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to dispatch to PRAXIS: {exc}")

    client_ip = auth.get_client_ip(request.client.host if request.client else None, request.headers)
    rates = ",".join(
        f"{d['op_id']}={round(float(d.get('fault_rate', 0.0)) * 100, 1)}%"
        for d in result.get("dispatched", [])
    )
    auth.log_audit(
        CONFIG.auth_db,
        user["username"],
        client_ip,
        "order_dispatch",
        target_id=order_id.strip().upper(),
        details=f"mode={result['mode']}, dispatched_count={result['dispatched_count']}, fault_rates=[{rates}]",
    )
    return result


@app.post("/api/v1/praxis/callback")
def praxis_callback(body: PraxisCallbackRequest, request: Request):
    service_tok = request.headers.get("x-service-token")
    authorized_by_token = auth.verify_service_token(service_tok, CONFIG.callback_token)
    cookie_user = auth.get_session_user(
        CONFIG.auth_db, request.cookies.get(auth.SESSION_COOKIE_NAME)
    )
    authorized_by_admin = cookie_user is not None and cookie_user["role"] == "admin"

    if not (authorized_by_token or authorized_by_admin):
        raise HTTPException(status_code=401, detail="Valid service token or admin session required")

    try:
        outcome = process_op_completion(
            db_path=CONFIG.erp_db,
            op_id=body.op_id.strip().upper(),
            ok_qty=body.ok_qty,
            nok_qty=body.nok_qty,
            execution_time_sec=body.execution_time_sec,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Capture a fresh VIGILIA telemetry sample at completion time for receipt averaging
    snap = CONFIG.advisor.get_health_snapshot()
    record_telemetry_sample(CONFIG.erp_db, outcome["parent_order_id"], snap)

    client_ip = auth.get_client_ip(request.client.host if request.client else None, request.headers)
    actor = cookie_user["username"] if cookie_user else "praxis_service"
    auth.log_audit(
        CONFIG.auth_db,
        actor,
        client_ip,
        "op_callback",
        target_id=body.op_id.strip().upper(),
        details=f"ok={body.ok_qty}, nok={body.nok_qty}, status={outcome['order_status']}",
    )
    return outcome


@app.post("/api/v1/mock/complete")
def mock_complete_op(
    body: MockCompleteRequest,
    request: Request,
    user: dict = Depends(require_planner),
):
    if not CONFIG.bridge.mock_enabled:
        raise HTTPException(status_code=403, detail="Mock executor is disabled (PRAXIS_MOCK_ENABLED=false)")

    try:
        outcome = CONFIG.bridge.mock.complete(
            db_path=CONFIG.erp_db,
            op_id=body.op_id.strip().upper(),
            ok_qty=body.ok_qty,
            nok_qty=body.nok_qty,
            execution_time_sec=body.execution_time_sec,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    snap = CONFIG.advisor.get_health_snapshot()
    record_telemetry_sample(CONFIG.erp_db, outcome["parent_order_id"], snap)

    client_ip = auth.get_client_ip(request.client.host if request.client else None, request.headers)
    auth.log_audit(
        CONFIG.auth_db,
        user["username"],
        client_ip,
        "mock_complete",
        target_id=body.op_id.strip().upper(),
        details=f"ok={body.ok_qty}, nok={body.nok_qty}, status={outcome['order_status']}",
    )
    return outcome


# ─── Receipts ────────────────────────────────────────────────────────────────
@app.get("/api/v1/orders/{order_id}/receipt")
def get_order_receipt(order_id: str, _user: dict = Depends(require_auth)):
    receipt = get_receipt(CONFIG.erp_db, order_id.strip().upper())
    if not receipt:
        raise HTTPException(status_code=404, detail="Fulfillment receipt not yet generated for this order.")
    return receipt


@app.get("/api/v1/orders/{order_id}/receipt/print")
def print_order_receipt(order_id: str, _user: dict = Depends(require_auth)):
    receipt = get_receipt(CONFIG.erp_db, order_id.strip().upper())
    if not receipt:
        raise HTTPException(status_code=404, detail="Fulfillment receipt not yet generated for this order.")
    return HTMLResponse(render_receipt_html(receipt))


if __name__ == "__main__":
    uvicorn.run(app, host=NEXUS_HOST, port=NEXUS_PORT, log_level="info")
