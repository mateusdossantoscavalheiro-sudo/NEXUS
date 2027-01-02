<div align="center">

# NEXUS // APS
### Level 4 Order Orchestrator, Risk-Aware APS & Closed-Loop Fulfillment Engine

*From a single `.txt` customer order to parallel 3-cell execution, automated rework recovery, and immutable fulfillment certificates — closing the top of the **Viraldi ISA-95 (IEC 62264)** industrial pyramid.*

![ISA-95](https://img.shields.io/badge/ISA--95-Level%204%20APS-f59e0b?style=flat-square&labelColor=0c0d10)
![IEC 62264](https://img.shields.io/badge/Standard-IEC%2062264%20%7C%20IATF%2016949-d97706?style=flat-square&labelColor=0c0d10)
![FastAPI](https://img.shields.io/badge/FastAPI-SQLite%20WAL-22c55e?style=flat-square&labelColor=0c0d10)
![Contracts](https://img.shields.io/badge/Order%20Contract-v1%20%26%20v2%20Multi--Process-a78bfa?style=flat-square&labelColor=0c0d10)
![i18n](https://img.shields.io/badge/i18n-EN%20%7C%20PT--BR%20%7C%20DE%20%7C%20ES-38bdf8?style=flat-square&labelColor=0c0d10)
![Security](https://img.shields.io/badge/Auth-Argon2id%20%7C%20RBAC%20%7C%20Audit-22c55e?style=flat-square&labelColor=0c0d10)

</div>

---

## Why NEXUS Exists — Planning Intelligence & Throughput Efficiency

Traditional shop-floor schedulers dump raw batches onto machines blindly: oversized orders increase scrap exposure when equipment drifts, sequential runs waste cell capacity, and defective parts stall delivery until someone manually notices the deficit.

**NEXUS** turns order execution into a **self-adjusting, closed-loop manufacturing engine**:

| Optimization Pillar | What NEXUS Does Automatically | Measured / Real Impact |
| :--- | :--- | :--- |
| **Risk-Aware Batch Splitting** | Reads live `VIGILIA` health (`OEE`, `anomaly_score`, `FAULT`/`OFFLINE`) before creating OPs. Under elevated risk, splits batches (`max 10 pcs/OP`) instead of exposing the entire order at once. | `PED-2026-0042` (`20 pcs`) auto-split into `OP-0035 (10)` + `OP-0036 (10)` under `anomaly=100.0`, finishing **`20 / 20 OK`** |
| **Multi-Process Parallelization (v2)** | A **single `.txt` order** dispatches up to **3 different recipes simultaneously** (`REC-FUR-01`, `REC-USI-01`, `REC-EST-01`) with independent quantities and live per-process progress bars. | `PED-2026-TRIO55`: `367.9s` sequential work completed in **`189.04s`** wall-clock (**`~1.95×` speedup / `48.6%` faster**) |
| **Targeted Closed-Loop Rework** | Tracks `OK`/`NOK` per recipe independently. If stamping drops `2 NOK` while drilling and machining pass, **only stamping** receives a `2 pcs` `REWORK` OP — bounded by `max_rework_cycles`. | Zero blind full-order reruns; prevents infinite loops via `HOLD_QUALITY_ALERT` |
| **Full Order Governance (IATF 16949)** | Edit `.txt` payloads prior to dispatch (`PUT /api/v1/orders/{id}`), or stop/cancel before or **mid-production** with mandatory justification propagated to `PRAXIS` (MQTT PackML `ABORT`). | Complete audit trail (`audit_logs`) & clean handoff with `PRAXIS` FIFO queues |
| **Graceful Resilience** | Strict read-only isolation from `VIGILIA`. If `VIGILIA` times out (`> 1.5s`) or goes offline, `NEXUS` degrades transparently to `FALLBACK / NOMINAL` and keeps planning. | Zero single-point-of-failure downtime on the planning layer |

---

## 1. Ecosystem Architecture & Port Map

```mermaid
flowchart LR
    subgraph IN["Order Intake (.txt v1 / v2)"]
        TXT["Single or Multi-Process\nKEY=VALUE Contract"]
    end

    subgraph L4["Level 4 — NEXUS (:8050)"]
        PAR["Strict Parser\n(v1 & v2 · <= 64 KB)"]
        ADV["VigiliaAdvisor\n(Read-Only + Fallback)"]
        PLN["APS Batch Splitter\n(Risk-Aware Planning)"]
        GOV["Edit & Cancel Engine\n(Mandatory Reason + Audit)"]
        RWK["Per-Recipe Rework Engine\n(Deficit & Cycle Guard)"]
        RCP["Receipt Generator\n(JSON + Printable HTML/PDF)"]
        DB[("nexus_erp.db\nSQLite WAL")]
    end

    subgraph L2["Level 2/3 — VIGILIA (:8000)"]
        VIG["OPC UA · Sparkplug B\nOEE · Anomaly · Temp · Vib"]
    end

    subgraph L3["Level 3 — PRAXIS (:8003)"]
        PRX["MES Core + MQTT :1884\n3D Digital Twin + OpenCV"]
    end

    TXT --> PAR --> PLN
    VIG -.->|"GET overview / oee / anomaly\n(Cookie Reuse · Read-Only)"| ADV --> PLN
    PLN --> DB
    PLN -->|"POST /api/work-orders\n(Concurrent Multi-Recipe)"| PRX
    GOV -.->|"DELETE / POST close\n(PackML ABORT via MQTT)"| PRX
    PRX -->|"Poll /api/dashboard\n(OK / NOK / Status)"| RWK
    RWK -->|"Targeted REWORK OP"| PRX
    RWK -->|"All recipes met"| RCP --> DB
```

### Verified Ecosystem Port Map (Zero Collisions)

| System | ISA-95 Role | Visual Identity | Default Port(s) |
| :--- | :--- | :--- | :--- |
| **VIGILIA** | L2/L3 UNS, OPC UA, OEE & ML Anomaly (Read-Only source) | Carbon · **Volt Lime** · Top pill tabs | `8000` (OPC UA `4840–4843`) |
| **VECTIS** | ISO 50001 Energy Management System | Demand & Load-Shedding Companion | `8001` |
| **PRAXIS Vision** | OpenCV Geometric Inspection Service | Headless CPU Service | `8002` |
| **PRAXIS MES Core** | L3 MES Execution, PackML & 3D Digital Twin | Slate · **Cobalt Blue** · Cell deck | `8003` (WS `5050`, 3D `5173`, MQTT `1884`) |
| **AETHER** | CMMS, FMEA & Reliability Suite | Maintenance & RPN Companion | `8040` |
| **NEXUS** | **L4 Order Orchestrator, APS & Fulfillment** | **Graphite / Warm Paper · Copper-Amber · Left rail & Kanban** | **`8050`** |
| **DROMOS** | L2/L3 Autonomous Intralogistics & AMR Fleet Control Tower | 60 FPS Canvas · VDA 5050 · Andon `WALL_PANEL` | `8060` (MQTT `1885`) |

---

## 2. Live Validation Showcase — From 1 OP to 3 Simultaneous 3D Cells

Every screenshot and metric below was captured live running **`VIGILIA :8000`**, **`PRAXIS :8003`** (+ 3D Digital Twin `:5173` + OpenCV `:8002` + C# OT Engine `:5050` + Mosquitto `:1884`), and **`NEXUS :8050`** side by side on Windows.

### 2.1. Connectivity Check & Exact Read-Only Telemetry Parity

Running `python scripts/verify_live_integration.py` confirmed healthy endpoints, authenticated polling, and live risk classification — while **`03 · VIGILIA Advisor`** mirrored all 4 reference assets (`cnc_01`, `conveyor_01`, `press_01`, `robot_01`) with `RUN` (green), `IDLE` (amber), and `FAULT`/`OFFLINE` (red) semantics matching `VIGILIA`.

| Connectivity Check (`verify_live_integration.py`) | Side-by-Side Parity (`NEXUS` vs. `VIGILIA // UNS`) |
| :---: | :---: |
| ![NEXUS Ecosystem Health Check](docs/evidence/01_health_check_live.png) | ![VIGILIA Advisor live side-by-side sync](docs/evidence/04_vigilia_advisor_sync.jpg) |

> **Captured live values:** `cnc_01` (`RUN` · `59.36 °C` / `1.58 mm/s` / `OEE 21.7%` / `Anomaly 26.1`), `conveyor_01` (`RUN` · `33.18 °C` / `1.1 mm/s` / `OEE 8.2%` / `Anomaly 19.6`), `press_01` (`IDLE` · `44.51 °C` / `0.17 mm/s` / `OEE 8.4%` / `Anomaly 100`), `robot_01` (`IDLE` · `47.65 °C` / `0.2 mm/s` / `OEE 17.8%` / `Anomaly 100`).

---

### 2.2. Progression 1 — Single OP Live Orchestration (`PED-2026-LIVE` → `OP-0034`)

Uploading `examples/order_live_smoke.txt` (`4 pcs`, `PART-A100`, `REC-FUR-01`) read `VIGILIA` live (`anomaly_score=100.0`, `avg_oee=13.2%`), dispatched **`OP-0034`** to `PRAXIS`, tracked real-time progress across all 3 windows, and closed with immutable receipt **`RCP-PED-2026-LIVE`**.

| Trio Live — Planned with `VIGILIA:LIVE/HIGH` | Live Execution Sync (`OP-0034 · 1/4 OK · EXECUTE`) |
| :---: | :---: |
| ![Trio live planned state](docs/evidence/02_trio_planned_live.jpg) | ![Trio live running OP-0034](docs/evidence/03_trio_running_op0034.png) |

- **Verified Receipt `RCP-PED-2026-LIVE`:** `4 / 4 OK / 0 NOK` · `0.0%` rework · `44.3s` cell execution · `422.01s` total lead time · `VIGILIA LIVE` (`Avg OEE 13.2%`, `Avg Temp 46.82 °C`, `Avg Vib 1.54 mm/s`, `Peak Anomaly 100.0`).

---

### 2.3. Progression 2 — Risk-Mitigated Batch Split (`20 pcs → 2 × 10 pcs` on 3D Twin)

Submitting `examples/order_PED-2026-0042.txt` (`Viraldi Automotive`, `20 pcs`, `SPLIT_POLICY=AUTO`) while `VIGILIA` reported **`HIGH` plant risk** automatically protected the batch by splitting it into two balanced `10`-piece OPs (**`OP-0035`** + **`OP-0036`**) without any manual intervention.

| Batch 1 Running on PRAXIS 3D Digital Twin (`5/20 OK`) | Automatic Handoff to Batch 2 (`10 + 4 = 14/20 OK`) |
| :---: | :---: |
| ![NEXUS 5/20 OK with PRAXIS 3D Digital Twin executing](docs/evidence/05_3d_digital_twin_batch1.jpg) | ![NEXUS aggregating two split PRAXIS OPs OP-0035 and OP-0036](docs/evidence/06_split_two_ops_live.png) |

| Field (`RCP-PED-2026-0042`) | Verified Live Value |
| :--- | :--- |
| **Customer / Order** | `Viraldi Automotive` · `PED-2026-0042` (`2026-12-29T16:47:12Z`) |
| **Target / OK / NOK** | **`20 / 20 / 0`** (`0.0%` rework · `442.77s` lead time) |
| **Batch 1 (`PRAXIS`)** | `OP-PED-2026-0042-01` → **`OP-0035`** (`PRIMARY`, `IMMEDIATE`, `10/10 OK`, `131.9s`) |
| **Batch 2 (`PRAXIS`)** | `OP-PED-2026-0042-02` → **`OP-0036`** (`PRIMARY`, `IMMEDIATE`, `10/10 OK`, `246.3s`) |
| **VIGILIA Context (RO)** | `LIVE` · Avg OEE `14.0%` · Avg Temp `47.69 °C` · Avg Vib `1.41 mm/s` · Peak Anomaly `100.0` |
| **APS Plan Rationale** | `[VIGILIA:LIVE/HIGH] HIGH plant risk triggered risk-mitigated split (max 10 pcs/OP): 20 pcs -> 10 + 10.` |

---

### 2.4. Progression 3 — Two Different Processes Running Simultaneously

Two distinct orders (`PED-2026-M078` stamping `12 pcs` + `PED-2026-M053` drilling `8 pcs`) running **in parallel** across `press_01` (`ESTAMPAGEM · EXECUTE`, Robot POV) and `cnc_01` (`FURACAO · EXECUTE`, Overview Orbit) while `NEXUS` tracks `6/12 OK` and `6/8 OK` concurrently:

![Two processes running in parallel across PRAXIS 3D cells](docs/evidence/07_two_processes_parallel.jpg)

---

### 2.5. Progression 4 — 3 Simultaneous 3D Processes From 1 Single `.txt` Order (Contract v2)

Uploading a **single Contract v2 `.txt` file** (`PED-2026-TRIO55`, `ITEMS=PART-A100:REC-FUR-01:8, PART-B200:REC-USI-01:6, PART-C300:REC-EST-01:12`) and clicking **Dispatch** once fired **all 3 PRAXIS manufacturing cells in parallel** (`FURACAO` Overview Orbit, `USINAGEM` Internal CNC view, and `ESTAMPAGEM` Robot POV — all `EXECUTE` at `20 Hz` simultaneously!).

![Three processes running simultaneously from one NEXUS v2 order](docs/evidence/08_three_processes_parallel.jpg)

#### Measured Parallel Efficiency (`RCP-PED-2026-TRIO55`)

| OP ID (`NEXUS`) | `PRAXIS` Ref | Recipe / Process | Qty (`OK/NOK`) | Cell Duration |
| :--- | :--- | :--- | :---: | :---: |
| `OP-PED-2026-TRIO55-EST-01` | **`OP-0047`** | `REC-EST-01` (`ESTAMPAGEM`) | `12 / 12 / 0` | `160.2s` |
| `OP-PED-2026-TRIO55-FUR-01` | **`OP-0048`** | `REC-FUR-01` (`FURACAO`) | `8 / 8 / 0` | `117.0s` |
| `OP-PED-2026-TRIO55-USI-01` | **`OP-0049`** | `REC-USI-01` (`USINAGEM`) | `6 / 6 / 0` | `90.7s` |
| **Sequential Sum vs. Parallel Lead** | — | **All 3 concurrent** | **`26 / 26 / 0`** | **`367.9s` → `189.04s` (`48.6%` faster · `1.95×` speedup)** |

> **Completed Kanban Proof:** Both multi-process trio orders (`PED-2026-TRIO55` `26/26 OK` and `PED-2026-TRIO` `26/26 OK`) alongside `PED-2026-M078` (`12/12 OK`) closed cleanly with zero rework:
>
> ![Completed Kanban column with v2 trio orders](docs/evidence/09_completed_trio_kanban.png)

*(Note: during `PED-2026-TRIO55`, `VIGILIA` was temporarily unreachable (`> 1.5s`), proving live **graceful `FALLBACK / NOMINAL` continuity** directly on the certificate.)*

---

### 2.6. Bilateral Governance — Mid-Production Cancel (`NEXUS` ↔ `PRAXIS` MQTT `ABORT`)

Orders can be **edited before dispatch** (`PUT /api/v1/orders/{id}`, re-running validation and `VIGILIA` risk planning) or **stopped/cancelled before or during live production** (`POST /api/v1/orders/{id}/cancel`) with a mandatory auditable reason. To prevent race conditions on split orders, `NEXUS` **always deletes `QUEUED` sibling OPs first** before closing the active `RUNNING` OP via `PRAXIS` (which publishes **PackML `ABORT`** over MQTT to halt the C# OT Engine and 3D cell immediately).

| `NEXUS` — Cancelled with Mandatory Reason (`PED-2026-00422`) | `PRAXIS` — Immediately Halted (`OP-0053 · ABORTED`) |
| :---: | :---: |
| ![NEXUS order cancelled with PRIORITY_CHANGE](docs/evidence/10_cancel_nexus_priority_change.png) | ![PRAXIS OP-0053 ABORTED with Reason PRIORITY_CHANGE](docs/evidence/11_cancel_praxis_aborted_op0053.png) |

---

### 2.7. Closed-Loop Defect Recovery & Targeted Auto-Rework (`PED-2026-TRIO67`)

Using the real automotive benchmark defect rates (`REC-EST-01: 4.0%`, `REC-FUR-01: 4.5%`, `REC-USI-01: 6.0%`), **`PED-2026-TRIO67`** (`39 pcs` across all 3 recipes in a single `.txt` file) produced **`4` real defects** on its primary pass — triggering **zero manual intervention** targeted rework strictly for the affected recipes:

1. **Step 1 — Real `NOK` Defects Produced by `PRAXIS` (`OP-0054` / `OP-0055` / `OP-0056`):**
   Stamping passed clean (`12/12`), while Drilling dropped **`1 NOK`** (`11/12`) and Machining dropped **`3 NOK`** (`12/15`).
   ![PRAXIS primary run showing 1 NOK in drilling and 3 NOK in machining](docs/evidence/13_rework_praxis_primary_nok.png)

2. **Step 2 — `NEXUS` Detects Per-Recipe Deficits & Flips to `REWORKING`:**
   Independent color-coded progress bars pinpoint each recipe's exact shortfall (`REC-EST-01: 12/12 OK`, `REC-FUR-01: 11/12 OK (1 NOK)`, `REC-USI-01: 12/15 OK (3 NOK)`).
   ![NEXUS per-recipe bars detecting 4 NOK deficits](docs/evidence/12_rework_nexus_detected_4nok.png)

3. **Step 3 — Targeted `REWORK` OPs Dispatched (`OP-0057` + `OP-0058`):**
   `NEXUS` leaves stamping untouched and dispatches **only** `1 pc` for `REC-FUR-01` (`OP-0057`) and `3 pcs` for `REC-USI-01` (`OP-0058`).
   ![PRAXIS running targeted rework OPs OP-0057 and OP-0058](docs/evidence/14_rework_praxis_rw_running.png)

4. **Step 4 — Order Closed at `39 / 39 OK` & Immutable Receipt Issued (`RCP-PED-2026-TRIO67`):**

| `NEXUS` — All 3 Recipes Completed (`39/39 OK`) | Receipt Modal (`RCP-PED-2026-TRIO67 · 9.3% Rework · 2 cyc`) |
| :---: | :---: |
| ![NEXUS completed PED-2026-TRIO67 with 39/39 OK](docs/evidence/15_rework_nexus_completed_39ok.png) | ![NEXUS receipt modal RCP-PED-2026-TRIO67](docs/evidence/16_rework_receipt_modal.png) |

| OP ID (`NEXUS`) | `PRAXIS` Ref | Type | Recipe | Target | OK | NOK | Duration | Status |
| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| `OP-PED-2026-TRIO67-EST-01` | `OP-0054` | `PRIMARY` | `REC-EST-01` | `12` | `12` | `0` | `150.2s` | `COMPLETED` |
| `OP-PED-2026-TRIO67-FUR-01` | `OP-0055` | `PRIMARY` | `REC-FUR-01` | `12` | `11` | `1` | `121.0s` | `COMPLETED` |
| `OP-PED-2026-TRIO67-USI-01` | `OP-0056` | `PRIMARY` | `REC-USI-01` | `15` | `12` | `3` | `154.9s` | `COMPLETED` |
| `OP-PED-2026-TRIO67-FUR-RW01` | `OP-0057` | **`REWORK`** | `REC-FUR-01` | `1` | `1` | `0` | `10.1s` | `COMPLETED` |
| `OP-PED-2026-TRIO67-USI-RW02` | `OP-0058` | **`REWORK`** | `REC-USI-01` | `3` | `3` | `0` | `30.8s` | `COMPLETED` |

> **Verified Certificate Totals (`RCP-PED-2026-TRIO67`):** Target **`39`** · Delivered **`39 OK`** · Total Scrap **`4 NOK`** · Rework Rate **`9.3%`** (`2` rework cycles) · Total Lead Time **`306.02s`** (`2026-12-29T18:16:46Z`).

---

### 2.8. 4th System Integration — `NEXUS (:8050)` ↔ `PRAXIS (:8003)` ↔ `DROMOS (:8060)`

**DROMOS** (*Autonomous Intralogistics & AMR Fleet Control Tower*) joins the Viraldi ecosystem with **zero breaking changes** to `NEXUS` or `PRAXIS`, turning closed-loop `NEXUS` fulfillment receipts and live `PRAXIS` cell states into real-time **VDA 5050 AMR missions** (OK pickup, `NOK` rework transfer, and `RAW_MATERIAL` Kanban replenishment) plus wall-mounted **Andon panels (`WALL_PANEL`)**.

```text
NEXUS (:8050)  ──[operator account]──► PRAXIS (:8003)   Creates & dispatches child Work Orders (OPs) automatically
PRAXIS (:8003) ──[viewer account]────► DROMOS (:8060)   Streams live cell status to wall-mounted Andon panels (WALL_PANEL)
NEXUS (:8050)  ──[viewer account]────► DROMOS (:8060)   Completed OP receipts trigger REAL AMR missions (OK/NOK/Kanban Pull)
```

#### Mandatory Account & Least-Privilege Setup (IEC 62443)
- **Read-only (`viewer`) account in `NEXUS` (`:8050`):** create a dedicated `viewer` user (e.g. `dromos_viewer`) from the **Login screen (`Create Account`, `127.0.0.1` only)** or from **`05 · Users & Access`** when signed in as `admin`. Lets `DROMOS` poll `GET /api/v1/orders` and `GET /api/v1/orders/{order_id}/receipt` via `nexus_session` without write permissions.
- **Read-only (`viewer`) account in `PRAXIS` (`:8003`):** create a `viewer` account at `http://127.0.0.1:8003/local-admin`. Lets `DROMOS` poll `GET /api/dashboard` (`praxis_session`) every `2s` strictly to mirror live cell status (`IDLE`, `DISPATCHED`, `RUNNING`, `HOLDING`, `COMPLETED`) and segmented `OK` / `NOK` bars on **`WALL_PANEL`** displays.
- **Operator (`operator`) account in `PRAXIS` (`:8003`):** used by **`NEXUS`** (`PRAXIS_USERNAME` / `PRAXIS_PASSWORD` in `NEXUS/.env` with `PRAXIS_MOCK_ENABLED=false`) so Level 4 orders automatically create and dispatch Level 3 Work Orders (`OP-0059`, `OP-0060`, `OP-0061`, `OP-0062`) in `PRAXIS`.

#### Real-Time Behavior (No Historical Loops)
- On the first `LIVE` sync after startup, `DROMOS` silently **baselines** already-completed historical `NEXUS` receipts (`source_mode = 'BASELINE'`), preventing AMRs from re-running old orders.
- **Andon Wall Panels (`WALL_PANEL`)** reflect **only the current live state** of each process (`IDLE` / `0/0` when cells are in standby; never stuck showing old `COMPLETED` OPs).
- When a `PRAXIS` cell transitions from `IDLE` → `DISPATCHED`/`RUNNING`, raw material is consumed immediately (`praxis_consumed_wos`) and any staged `RAW_MATERIAL` crate disappears — **reconciled** when the `NEXUS` receipt arrives so stock is never double-deducted.

#### Live End-to-End Integration Proof (`PED-2026-TRIO-DROMO`)

| 1. `NEXUS` Command Deck — Live Order Dispatch | 2. `PRAXIS` Batch Execution — Parallel OPs Running |
| :---: | :---: |
| ![NEXUS Command Deck showing PED-2026-TRIO-DROMO in production with PRAXIS LIVE](docs/evidence/dromos/nexus_command_deck.png) | ![PRAXIS Work Order Queue showing OP-0059, OP-0060, and OP-0061 running concurrently](docs/evidence/dromos/praxis_running_queue.png) |
| *`NEXUS` (`:8050`) showing **`PED-2026-TRIO-DROMO`** (`IN PRODUCTION`, `P1`) across `REC-EST-01`, `REC-FUR-01`, and `REC-USI-01` with `PRAXIS :8003 LIVE`.* | *`PRAXIS` (`:8003`) executing the three child Work Orders created by **`nexus`** (`OP-0059`, `OP-0060`, `OP-0061`) at `6 / 15 pcs (40%) RUNNING`.* |

| 3. `DROMOS` Control Tower — Live Andon Wall Panels | 4. `PRAXIS` Completed Queue — Automatic Rework Triggered |
| :---: | :---: |
| ![DROMOS Control Tower with live FUR, EST, and USI Andon panels showing RUNNING status](docs/evidence/dromos/dromos_live_andon_panels.jpg) | ![PRAXIS completed queue showing 1 NOK defect on OP-0061 and automatic rework OP-0062](docs/evidence/dromos/praxis_completed_queue.png) |
| *`DROMOS` (`:8060`) connected live to **`NEXUS`** & **`PRAXIS`** (green LEDs). **`WALL_PANEL`** boards mirror live progress: **`FUR` (`8/15`)**, **`EST` (`9/15`)**, and **`USI` (`8/15`)** — all **`RUNNING`**.* | *`OP-0061` (`REC-USI-01`) recorded **`14 OK / 1 NOK`**, automatically triggering rework **`OP-0062` (`1 / 1 OK`)** alongside **`OP-0060` (`15/15 OK`)** and **`OP-0059` (`15/15 OK`)**.* |

| 5. `NEXUS` Batch Split & Rework Timeline | 6. `DROMOS` Live AMR Execution — Rework & Replenishment |
| :---: | :---: |
| ![NEXUS order detail showing completed bars and batch split rework timeline](docs/evidence/dromos/nexus_order_timeline.png) | ![DROMOS AMRs executing live rework and raw material replenishment next to FUR OK boxes](docs/evidence/dromos/dromos_amrs_rework_and_replenish.jpg) |
| *`NEXUS` order detail confirming **`PED-2026-TRIO-DROMO`** as **`COMPLETED`**: `EST` (`15/15`), `FUR` (`15/15`), `USI` (`15/15`, `1 NOK`), and **`PRIMARY` + `REWORK` timeline**.* | *`AMR #01` transports the **`NOK` KLT tote** to **Rework**, while `AMR #02` & `AMR #03` replenish **`RAW_MATERIAL`**. In **`FUR`**, two **`OK` KLT totes** await pickup (`IDLE 0/0`).* |

#### Official PDF Fulfillment Certificate (`RCP-PED-2026-TRIO-DROMO`)
- **Customer:** `Viraldi Integrated Line` | **Order:** `PED-2026-TRIO-DROMO` | **Receipt:** `RCP-PED-2026-TRIO-DROMO`
- **Summary:** Target / OK / NOK **`45 / 45 / 1`** · Rework Rate **`2.17%`** · Lead Time **`226.7s`**

| OP ID | `PRAXIS` Ref | Type | Target | OK | NOK | Duration | Status |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| `OP-PED-2026-TRIO-DROMO-EST-01` | `OP-0059` | `PRIMARY` | 15 | **15** | 0 | `146.8s` | `COMPLETED` |
| `OP-PED-2026-TRIO-DROMO-FUR-01` | `OP-0060` | `PRIMARY` | 15 | **15** | 0 | `153.1s` | `COMPLETED` |
| `OP-PED-2026-TRIO-DROMO-USI-01` | `OP-0061` | `PRIMARY` | 15 | **14** | **1** | `157.1s` | `COMPLETED` |
| `OP-PED-2026-TRIO-DROMO-USI-RW01` | `OP-0062` | `REWORK` | 1 | **1** | 0 | `12.1s` | `COMPLETED` |

---

## 3. Standardized `.txt` Order Contracts (v1 & v2)

### Contract v1 — Single Process (`examples/order_PED-2026-0042.txt`)
```ini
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
```

### Contract v2 — Multi-Process (`examples/order_v2_trio_all3.txt`)
```ini
# NEXUS Standardized Customer Order v2 — Multi-Process (All 3 PRAXIS Cells!)
ORDER_ID=PED-2026-TRIO
CUSTOMER=Viraldi Integrated Line
PRIORITY=1
DUE_DATE=2026-12-31T20:00:00Z
SPLIT_POLICY=SINGLE
MAX_REWORK_CYCLES=2
ITEMS=PART-A100:REC-FUR-01:8, PART-B200:REC-USI-01:6, PART-C300:REC-EST-01:12
NOTES=Single customer order executing drilling (8), machining (6), and stamping (12) simultaneously
```

- **Catalog mapping:** `PART-A100 → REC-FUR-01` (`FURACAO / cnc_01`) · `PART-B200 → REC-USI-01` (`USINAGEM / cnc_01`) · `PART-C300 → REC-EST-01` (`ESTAMPAGEM / press_01`).
- **Validation:** `<= 64 KB`, UTF-8, no null bytes, regex allowlists, UTC ISO-8601, `1 <= QTY <= 500`, unique `RECIPE_CODE` per v2 order, no mixing `ITEMS` with v1 single fields (`422` on violation).
- **Split rules:** `AUTO` + `HIGH` (`anomaly >= 60`, `OEE < 75%`, or `FAULT`/`OFFLINE`) → max `10 pcs/OP` · `AUTO` + `NOMINAL` → `<= 15` single / `> 15` balanced max `15 pcs/OP` · `SINGLE` → `1 OP` · `FORCE_SPLIT` → max `10 pcs/OP`.
- **Per-process UI bars & pagination:** every Kanban card, table row, and Order Tracker header renders `1`, `2`, or `3` independent recipe progress bars. Kanban columns cap visible cards at **5** (with a quick link to the queue), and the **Customer Order Queue** paginates SQLite history **5 orders per page** (`‹ 1 2 3 ›`).

### Realistic Automotive Defect Rates (Enabling Real Closed-Loop Rework)

Instead of dispatching `fault_rate = 0.0` (which prevents scrap from ever exercising the rework loop), both **NEXUS** and **PRAXIS** now apply industry-grounded baseline defect probabilities by default (while still honoring explicit overrides):

| Recipe / Process | Automotive Industry Benchmark | Baseline (`NOMINAL`) | Under `VIGILIA HIGH` Risk (`×1.8`) | Modeled Physical Defects (`PRAXIS`) |
| :--- | :--- | :---: | :---: | :--- |
| **`REC-FUR-01` (`FURACAO`)** | CNC machining: **3%–8%** scrap (FPY 93%–97%) | **`4.5%`** (~1 in 22) | **`8.1%`** (~1 in 12) | `FURO_INCOMPLETO`, `FURO_DESALINHADO`, `FURO_ALARGADO` |
| **`REC-USI-01` (`USINAGEM`)** | CNC turning/machining: **3%–8%** scrap (FPY 93%–97%) | **`6.0%`** (~1 in 17) | **`10.8%`** (~1 in 9) | `USINAGEM_INCOMPLETA`, `ACABAMENTO_IRREGULAR`, `DIAMETRO_FORA_TOLERANCIA` |
| **`REC-EST-01` (`ESTAMPAGEM`)** | Stamping: **2%–6%** scrap (FPY 90%–97%) | **`4.0%`** (~1 in 25) | **`7.2%`** (~1 in 14) | `DOBRA_ASSIMETRICA`, `REBARBA_ESTAMPAGEM`, `PECA_AMASSADA` |

> *Sources:* Automotive CNC machining scrap (`3%–8%`, FPY `93%–97%`, world-class `< 1%–2%`) and sheet-metal stamping scrap (`2%–6%`, FPY `90%–97%`) industry benchmarks (*Frigate AI*, *Precision AM*, *Symestic*). Set `PRAXIS_DEFAULT_FAULT_RATE=0.0` in `.env` (or pass `fault_rate` on `POST /api/v1/orders/{id}/dispatch`) to override.

---

## 4. Quick Start & Live Integration Guide

### Standalone Quick Start (Built-In Mock Executor)

```powershell
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python dashboard\app.py
```

Open **`http://127.0.0.1:8050`**, create the initial `admin` account, and explore **Overview** (Kanban + Queue), **Order Intake** (drag-and-drop `.txt` + presets + live preview), **Batch & Gantt** (swimlanes + mock simulator + Edit/Cancel), **VIGILIA Link** (`RUN`/`IDLE`/`FAULT` color-coded), and **Receipts & Audit**.

### Full Live Trio (`VIGILIA :8000` + `PRAXIS :8003` + `NEXUS :8050`)

1. **Start `VIGILIA`** on `http://127.0.0.1:8000` and note your login credentials.
2. **Start `PRAXIS`** on `http://127.0.0.1:8003` (`Ctrl + Shift + B` or `.\start_local.ps1`) and create `nexus_bot` (`operator`) at `http://127.0.0.1:8003/local-admin`.
3. **Configure `NEXUS/.env`:**
   ```env
   VIGILIA_API_URL=http://127.0.0.1:8000
   VIGILIA_USERNAME=your_vigilia_username
   VIGILIA_PASSWORD=your_vigilia_password
   VIGILIA_TIMEOUT_SEC=1.5

   PRAXIS_API_URL=http://127.0.0.1:8003
   PRAXIS_USERNAME=nexus_bot
   PRAXIS_PASSWORD=your_praxis_password
   PRAXIS_POLL_INTERVAL_SEC=2.0
   PRAXIS_MOCK_ENABLED=false
   ```
4. **Verify connectivity (non-destructive):**
   ```powershell
   python scripts\verify_live_integration.py
   ```
5. **Start `NEXUS` (`python dashboard\app.py`)** and test `examples/order_live_smoke.txt`, `examples/order_PED-2026-0042.txt`, or `examples/order_v2_trio_all3.txt`!

### Docker Compose (Optional)

```bash
docker compose up --build -d
```

Persists SQLite databases in `nexus_data` and connects to host-native `VIGILIA :8000` and `PRAXIS :8003` via `host.docker.internal`.

---

## 5. API Reference

| Method | Endpoint | Auth / Role | Purpose |
| :--- | :--- | :--- | :--- |
| `GET` | `/health` | Public | Liveness probe (`{"status": "ok"}`). |
| `GET` | `/api/v1/auth/status` | Public | Setup / session status. |
| `POST` | `/api/v1/auth/setup` | Public (once) | Atomic first-time `admin` creation (`BEGIN IMMEDIATE`). |
| `POST` | `/api/v1/auth/login` | Public (5/min) | Argon2id verification + opaque `HttpOnly` cookie. |
| `POST` | `/api/v1/auth/logout` | Cookie | Revokes session hash and clears cookie. |
| `POST` | `/api/v1/auth/register` | Local `127.0.0.1` only (5/min) | Creates a new account (`viewer` default, `operator`, `planner`, `admin`) from the login screen; returns `403` behind proxies/tunnels. |
| `POST` | `/api/v1/auth/delete-self` | Local `127.0.0.1` only (5/min) | Permanently deletes an account after verifying its own password (blocks deleting the last remaining `admin`). |
| `GET` | `/api/v1/users` | `admin` | Lists registered accounts (`id`, `username`, `role`, `created_at` — never hashes). |
| `POST` | `/api/v1/users` | `admin` | Provisions `admin`, `planner`, `operator`, or `viewer` users. |
| `DELETE` | `/api/v1/users/{username}` | `admin` | Deletes an account and immediately revokes all active sessions (blocks self and last `admin`). |
| `GET` | `/api/v1/meta` | `require_auth` | Active catalog SKUs, recipes, and mock/live bridge flags. |
| `GET` | `/api/v1/vigilia/health` | `require_auth` | Live or fallback read-only `VIGILIA` health snapshot. |
| `POST` | `/api/v1/orders/upload-txt` | `admin` / `planner` | Validates `.txt` v1/v2 (`422` invalid, `409` duplicate) and plans OPs. |
| `GET` | `/api/v1/orders` | `require_auth` | Lists Parent Orders with `recipe_progress` bars & status aggregates. |
| `GET` | `/api/v1/orders/{order_id}` | `require_auth` | Full order detail, child OPs, `recipe_progress`, samples, and receipt. |
| `PUT` | `/api/v1/orders/{order_id}` | `admin` / `planner` | Edits & re-plans a `PLANNED` order before dispatch (`409` if started). |
| `POST` | `/api/v1/orders/{order_id}/dispatch` | `admin` / `planner` | Dispatches all `PLANNED` child OPs (multi-recipe concurrent). |
| `POST` | `/api/v1/orders/{order_id}/cancel` | `admin` / `planner` | Cancels/stops with mandatory reason; propagates `DELETE`/`close` (MQTT PackML `ABORT`) to `PRAXIS`. |
| `POST` | `/api/v1/praxis/callback` | `X-Service-Token` / `admin` | Optional push callback triggering `rework_engine`. |
| `POST` | `/api/v1/mock/complete` | `admin` / `planner` | Completes an OP in Mock Mode only (`403` when live). |
| `GET` | `/api/v1/orders/{order_id}/receipt` | `require_auth` | Immutable Fulfillment Receipt (JSON). |
| `GET` | `/api/v1/orders/{order_id}/receipt/print` | `require_auth` | XSS-safe printable HTML/PDF Fulfillment Receipt. |
| `GET` | `/api/v1/audit` | `admin` / `planner` | Immutable `audit_logs` stream. |

---

## 6. Cybersecurity Baseline & Automated Validation

- **Hardened baseline inherited from `VIGILIA`:** isolated `nexus_auth.db` (`WAL` mode), **Argon2id** (PBKDF2-HMAC-SHA256 fallback), SHA-256 hashed opaque session tokens, `HttpOnly`/`SameSite=lax`/`Secure` cookies, proxy-aware `5/min` rate limiting, atomic `BEGIN IMMEDIATE` setup lock, strict CSP/security headers, XSS-escaped printable HTML receipts, and mandatory reason auditing on cancellations.
- **User Management (Create & Delete Accounts):**
  - **Login screen (`Sign In | Create Account | Delete Account`):** available strictly on direct local loopback (`127.0.0.1` / `::1`) with zero proxy headers (`CF-Connecting-IP`, `X-Forwarded-For`, `Forwarded` return **`403 Forbidden`**). Lets you spin up a read-only **`viewer`** account (e.g. for **`DROMOS`** or external monitors) or remove an account by verifying its password.
  - **Admin panel (`05 · Users & Access`):** visible in the sidebar when logged in as `admin` to list registered accounts, create new users with explicit roles (`viewer`, `operator`, `planner`, `admin`), and delete accounts with immediate session revocation (`ON DELETE CASCADE`). Protected against deleting your own active session or the last remaining `admin`.
- **Zero breaking changes across sibling repos:** `VIGILIA`, `VECTIS`, `AETHER`, and `PRAXIS` execution logic remain untouched (only `PRAXIS` default port moved from `8000` → `8003` to avoid collision).
- **Run full automated tests:**
  ```powershell
  python -m pytest -v
  ```
  Covers `.txt` v1 & v2 parsing, auth/RBAC/rate-limits, `VIGILIA` advisor cookie reuse & fallback, risk-based batch splitting, `PRAXIS` HTTP dispatch/polling/stop, edit & cancel governance, per-recipe targeted rework, external `SHORT_CLOSED` handling, XSS-safe receipts, and 4-language `i18n` key parity.
