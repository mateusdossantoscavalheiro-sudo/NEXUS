"""
NEXUS — Live Ecosystem Connectivity Checker
Safely checks health and optional read-only authentication against VIGILIA (:8000),
PRAXIS (:8003), and NEXUS (:8050) without creating work orders or mutating plant state.

Usage:
    python scripts/verify_live_integration.py
"""

from __future__ import annotations

import os
from pathlib import Path
import sys

from dotenv import load_dotenv
import httpx

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT))

from engine.vigilia_advisor import VigiliaAdvisor  # noqa: E402


def check_health(name: str, url: str) -> bool:
    try:
        r = httpx.get(f"{url.rstrip('/')}/health", timeout=2.0)
        ok = r.status_code == 200
        print(f"[{'OK' if ok else 'ERR'}] {name:8s} {url}/health -> HTTP {r.status_code} {r.text}")
        return ok
    except Exception as exc:
        print(f"[OFF] {name:8s} {url}/health -> {exc}")
        return False


def main() -> int:
    vigilia_url = os.getenv("VIGILIA_API_URL", "http://127.0.0.1:8000")
    praxis_url = os.getenv("PRAXIS_API_URL", "http://127.0.0.1:8003")
    nexus_port = os.getenv("NEXUS_PORT", "8050")
    nexus_url = f"http://127.0.0.1:{nexus_port}"

    print("=== NEXUS Ecosystem Health Check ===")
    v_ok = check_health("VIGILIA", vigilia_url)
    p_ok = check_health("PRAXIS", praxis_url)
    n_ok = check_health("NEXUS", nexus_url)

    print("\n=== VIGILIA Read-Only Advisor Check ===")
    advisor = VigiliaAdvisor(base_url=vigilia_url)
    snap = advisor.get_health_snapshot()
    print(f"source_status={snap.source_status} risk_level={snap.risk_level} reason={snap.reason}")

    p_user = os.getenv("PRAXIS_USERNAME", "")
    p_pass = os.getenv("PRAXIS_PASSWORD", "")
    if p_ok and p_user and p_pass:
        print("\n=== PRAXIS Auth Check (read-only) ===")
        try:
            with httpx.Client(base_url=praxis_url.rstrip("/"), timeout=3.0) as client:
                resp = client.post(
                    "/api/auth/login",
                    json={"username": p_user, "password": p_pass},
                )
                print(f"[{'OK' if resp.status_code == 200 else 'ERR'}] PRAXIS login -> HTTP {resp.status_code}")
                if resp.status_code == 200:
                    dash = client.get("/api/dashboard")
                    print(f"[{'OK' if dash.status_code == 200 else 'ERR'}] PRAXIS /api/dashboard -> HTTP {dash.status_code}")
        except Exception as exc:
            print(f"[ERR] PRAXIS auth check failed: {exc}")
    elif p_ok:
        print("\n[INFO] PRAXIS is online; set PRAXIS_USERNAME/PRAXIS_PASSWORD in .env to test authenticated polling.")

    return 0 if (n_ok and (v_ok or p_ok or True)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
