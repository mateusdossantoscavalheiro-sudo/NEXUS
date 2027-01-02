/* ═══════════════════════════════════════════════════════════════════════════
   NEXUS — Architectural Industrial Planning Console (Client Logic)
   Sidebar Navigation · Kanban Lifecycle Board · Live Contract Preview · Gantt
   i18n (EN | PT-BR | DE | ES) · Dark/Light Theme · Polling Gate (halts on 401)
   ═══════════════════════════════════════════════════════════════════════════ */

(() => {
  "use strict";

  const PRESETS = {
    urgent: `# NEXUS Standardized Customer Order v1
ORDER_ID=PED-2026-0042
CUSTOMER=Viraldi Automotive
SKU=PART-A100
RECIPE_CODE=REC-FUR-01
QUANTITY=20
PRIORITY=1
DUE_DATE=2026-12-30T18:00:00Z
SPLIT_POLICY=AUTO
MAX_REWORK_CYCLES=3
NOTES=Urgent drilling batch for stamping assembly line`,
    split: `# NEXUS Standardized Customer Order v1
ORDER_ID=PED-2026-0099
CUSTOMER=Metallbau Nord GmbH
SKU=PART-C300
RECIPE_CODE=REC-EST-01
QUANTITY=30
PRIORITY=2
DUE_DATE=2026-12-31T12:00:00Z
SPLIT_POLICY=FORCE_SPLIT
MAX_REWORK_CYCLES=2
NOTES=Stamped chassis brackets requiring tight dimensional inspection`,
    trio: `# NEXUS Standardized Customer Order v2 — Multi-Process (All 3 PRAXIS Cells!)
ORDER_ID=PED-2026-TRIO
CUSTOMER=Viraldi Integrated Line
PRIORITY=1
DUE_DATE=2026-12-31T20:00:00Z
SPLIT_POLICY=SINGLE
MAX_REWORK_CYCLES=2
ITEMS=PART-A100:REC-FUR-01:8, PART-B200:REC-USI-01:6, PART-C300:REC-EST-01:12
NOTES=Single customer order executing drilling (8), machining (6), and stamping (12) simultaneously`,
  };

  const TAB_TITLES = {
    command: "tab.command",
    intake: "intake.title",
    tracker: "tab.tracker",
    vigilia: "tab.vigilia",
    receipts: "tab.receipts",
    users: "tab.users",
  };

  const state = {
    lang: localStorage.getItem("nexus_lang") || "en",
    theme: localStorage.getItem("nexus_theme") || "dark",
    dict: {},
    user: null,
    needsSetup: false,
    localRegEnabled: false,
    authMode: "login", // "login" | "register" | "delete"
    meta: { praxis_mock_enabled: true, items: [], recipes: [] },
    vigilia: null,
    orders: [],
    users: [],
    selectedOrderId: null,
    selectedDetail: null,
    statusFilter: "ALL",
    search: "",
    ordersPage: 1,
    ordersPageSize: 5,
    activeTab: "command",
    auditLogs: [],
    pollTimer: null,
    receiptViewMode: "summary",
    activeReceipt: null,
    editingOrderId: null,
    cancellingOrderId: null,
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(val) {
    return String(val ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function t(key, fallback = "") {
    return state.dict[key] || fallback || key;
  }

  function applyTheme(theme) {
    state.theme = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", state.theme);
    localStorage.setItem("nexus_theme", state.theme);
    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      btn.textContent = state.theme === "dark" ? t("theme.light", "Light") : t("theme.dark", "Dark");
    });
  }

  async function loadLanguage(lang) {
    const valid = ["en", "pt-BR", "de", "es"];
    const target = valid.includes(lang) ? lang : "en";
    try {
      const res = await fetch(`/static/i18n/${target}.json`, { cache: "no-store" });
      if (res.ok) {
        state.dict = await res.json();
        state.lang = target;
        localStorage.setItem("nexus_lang", target);
        document.documentElement.lang = target;
      }
    } catch {
      /* keep previous dictionary */
    }
    document.querySelectorAll("[data-lang-select]").forEach((sel) => {
      sel.value = state.lang;
    });
    applyTranslations();
    applyTheme(state.theme);
    renderAll();
  }

  function applyTranslations() {
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      el.textContent = t(el.dataset.i18n, el.textContent);
    });
    document.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
      el.placeholder = t(el.dataset.i18nPlaceholder, el.placeholder);
    });
    const pt = $("pageTitle");
    if (pt) pt.textContent = t(TAB_TITLES[state.activeTab] || "tab.command");
    if (!state.user) renderAuthModeUI();
  }

  function toast(msg, kind = "info") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    $("toastStack").appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      setTimeout(() => el.remove(), 220);
    }, 3500);
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function startPolling() {
    stopPolling();
    state.pollTimer = setInterval(() => {
      if (state.user) refreshDashboardData(true);
    }, 4500);
  }

  async function apiFetch(url, opts = {}) {
    const res = await fetch(url, { credentials: "same-origin", ...opts });
    if (res.status === 401 && !url.includes("/api/v1/auth/")) {
      stopPolling();
      state.user = null;
      showAuthView(false);
      throw new Error("Session expired");
    }
    return res;
  }

  function canWrite() {
    return state.user && (state.user.role === "admin" || state.user.role === "planner");
  }

  // ─── Auth Gate ────────────────────────────────────────────────────────────
  function renderAuthModeUI() {
    const showTabs = state.localRegEnabled;
    $("authModeTabs").classList.toggle("hidden", !showTabs);
    $("authLocalNote").classList.toggle("hidden", !showTabs || state.authMode === "login");

    document.querySelectorAll(".auth-mode-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.authMode === state.authMode);
    });

    const btn = $("authSubmitBtn");
    if (state.authMode === "register" && showTabs) {
      $("authEyebrow").textContent = t("auth.register_eyebrow");
      $("authTitle").textContent = t("auth.register_title");
      $("authDesc").textContent = t("auth.register_desc");
      $("authRoleField").classList.remove("hidden");
      btn.textContent = t("auth.register_btn");
      btn.className = "btn btn-primary btn-block";
    } else if (state.authMode === "delete" && showTabs) {
      $("authEyebrow").textContent = t("auth.delete_eyebrow");
      $("authTitle").textContent = t("auth.delete_title");
      $("authDesc").textContent = t("auth.delete_desc");
      $("authRoleField").classList.add("hidden");
      btn.textContent = t("auth.delete_btn");
      btn.className = "btn btn-danger btn-block";
    } else if (state.needsSetup && !showTabs) {
      $("authEyebrow").textContent = t("auth.setup_eyebrow");
      $("authTitle").textContent = t("auth.setup_title");
      $("authDesc").textContent = t("auth.setup_desc");
      $("authRoleField").classList.add("hidden");
      btn.textContent = t("auth.setup_btn");
      btn.className = "btn btn-primary btn-block";
    } else {
      state.authMode = "login";
      $("authEyebrow").textContent = t("auth.login_eyebrow");
      $("authTitle").textContent = t("auth.login_title");
      $("authDesc").textContent = t("auth.login_desc");
      $("authRoleField").classList.add("hidden");
      btn.textContent = t("auth.login_btn");
      btn.className = "btn btn-primary btn-block";
    }
  }

  function showAuthView(needsSetup, localRegEnabled = state.localRegEnabled) {
    state.needsSetup = needsSetup;
    state.localRegEnabled = Boolean(localRegEnabled);
    if (!state.localRegEnabled) {
      state.authMode = "login";
    } else if (needsSetup) {
      state.authMode = "register";
      $("authRoleSelect").value = "admin";
    }
    $("authScreen").classList.remove("hidden");
    $("appScreen").classList.add("hidden");
    $("authBanner").classList.add("hidden");
    renderAuthModeUI();
  }

  function isAdmin() {
    return state.user && state.user.role === "admin";
  }

  function showAppView() {
    $("authScreen").classList.add("hidden");
    $("appScreen").classList.remove("hidden");
    const initials = (state.user.username || "NX").slice(0, 2).toUpperCase();
    $("userAvatar").textContent = initials;
    $("userName").textContent = state.user.username;
    $("userRole").textContent = t(`role.${state.user.role}`, state.user.role.toUpperCase());
    $("readonlyHint").classList.toggle("hidden", canWrite());
    $("intakeSubmitBtn").disabled = !canWrite();
    $("quickIntakeBtn").disabled = !canWrite();
    $("navUsersBtn").classList.toggle("hidden", !isAdmin());
  }

  async function checkAuthStatus() {
    const res = await fetch("/api/v1/auth/status", { credentials: "same-origin" });
    const data = await res.json();
    state.localRegEnabled = Boolean(data.local_registration_enabled);
    if (data.authenticated) {
      state.user = { username: data.username, role: data.role };
      showAppView();
      await refreshDashboardData(false);
      startPolling();
    } else {
      stopPolling();
      showAuthView(Boolean(data.needs_setup), state.localRegEnabled);
    }
  }

  async function handleAuthSubmit(e) {
    e.preventDefault();
    const username = $("authUsername").value.trim();
    const password = $("authPassword").value;
    const banner = $("authBanner");
    $("authSubmitBtn").disabled = true;
    banner.classList.add("hidden");

    try {
      let endpoint = "/api/v1/auth/login";
      let payload = { username, password };
      if (state.authMode === "register" && state.localRegEnabled) {
        endpoint = "/api/v1/auth/register";
        payload = { username, password, role: $("authRoleSelect").value };
      } else if (state.authMode === "delete" && state.localRegEnabled) {
        endpoint = "/api/v1/auth/delete-self";
      } else if (state.needsSetup) {
        endpoint = "/api/v1/auth/setup";
      }

      const res = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) {
        banner.className = "banner err";
        banner.textContent = data.detail || "Authentication failed";
        banner.classList.remove("hidden");
        return;
      }

      if (state.authMode === "register") {
        state.needsSetup = false;
        banner.className = "banner ok";
        banner.textContent = `${t("auth.register_ok")} ${data.username} (${data.role})`;
        banner.classList.remove("hidden");
        $("authPassword").value = "";
        return;
      }
      if (state.authMode === "delete") {
        banner.className = "banner ok";
        banner.textContent = `${t("auth.delete_ok")} ${data.username}`;
        banner.classList.remove("hidden");
        $("authPassword").value = "";
        return;
      }

      state.user = { username: data.username, role: data.role };
      $("authPassword").value = "";
      showAppView();
      await refreshDashboardData(false);
      startPolling();
    } catch {
      banner.className = "banner err";
      banner.textContent = "Network error communicating with NEXUS server.";
      banner.classList.remove("hidden");
    } finally {
      $("authSubmitBtn").disabled = false;
    }
  }

  async function handleLogout() {
    stopPolling();
    await fetch("/api/v1/auth/logout", { method: "POST", credentials: "same-origin" });
    state.user = null;
    state.orders = [];
    state.selectedDetail = null;
    showAuthView(false);
  }

  // ─── Data Sync ────────────────────────────────────────────────────────────
  async function refreshDashboardData(silent = false) {
    try {
      const [metaRes, vigRes, ordRes] = await Promise.all([
        apiFetch("/api/v1/meta"),
        apiFetch("/api/v1/vigilia/health"),
        apiFetch("/api/v1/orders"),
      ]);
      if (metaRes.ok) state.meta = await metaRes.json();
      if (vigRes.ok) state.vigilia = await vigRes.json();
      if (ordRes.ok) {
        const body = await ordRes.json();
        state.orders = body.orders || [];
      }
      if (canWrite()) {
        const audRes = await apiFetch("/api/v1/audit");
        if (audRes.ok) state.auditLogs = (await audRes.json()).logs || [];
      }
      if (isAdmin()) {
        const usrRes = await apiFetch("/api/v1/users");
        if (usrRes.ok) state.users = (await usrRes.json()).users || [];
      }
      if (state.selectedOrderId) {
        const exists = state.orders.some((o) => o.order_id === state.selectedOrderId);
        if (exists) {
          const detRes = await apiFetch(`/api/v1/orders/${encodeURIComponent(state.selectedOrderId)}`);
          if (detRes.ok) state.selectedDetail = await detRes.json();
        } else {
          state.selectedOrderId = null;
          state.selectedDetail = null;
        }
      } else if (state.orders.length > 0 && !silent) {
        state.selectedOrderId = state.orders[0].order_id;
        const detRes = await apiFetch(`/api/v1/orders/${encodeURIComponent(state.selectedOrderId)}`);
        if (detRes.ok) state.selectedDetail = await detRes.json();
      }
      renderAll();
    } catch (err) {
      if (!silent && err.message !== "Session expired") {
        toast(err.message || "Failed to refresh data", "err");
      }
    }
  }

  async function selectOrder(orderId, switchTab = false) {
    state.selectedOrderId = orderId;
    if (switchTab) setTab("tracker");
    try {
      const res = await apiFetch(`/api/v1/orders/${encodeURIComponent(orderId)}`);
      if (res.ok) {
        state.selectedDetail = await res.json();
        renderTracker();
      }
    } catch {
      /* handled */
    }
  }

  // ─── Actions ──────────────────────────────────────────────────────────────
  async function submitOrderText(fileObj = null) {
    const banner = $("intakeBanner");
    banner.classList.add("hidden");
    $("intakeSubmitBtn").disabled = true;
    try {
      let res;
      if (fileObj) {
        const fd = new FormData();
        fd.append("file", fileObj);
        res = await apiFetch("/api/v1/orders/upload-txt", { method: "POST", body: fd });
      } else {
        res = await apiFetch("/api/v1/orders/upload-txt", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ content: $("orderEditor").value }),
        });
      }
      const data = await res.json();
      if (!res.ok) {
        const errors = data?.detail?.errors || [data?.detail?.message || data?.detail || "Validation error"];
        banner.className = "banner err";
        banner.innerHTML = `<strong>HTTP ${res.status}</strong><ul>${errors.map((e) => `<li>${escapeHtml(e)}</li>`).join("")}</ul>`;
        banner.classList.remove("hidden");
        return;
      }
      const batchTxt = (data.work_orders || []).map((w) => `${w.target_qty} pcs`).join(" + ");
      banner.className = "banner ok";
      banner.innerHTML = `<strong>${escapeHtml(t("intake.success_msg"))}</strong> ${escapeHtml(data.order_id)} → ${escapeHtml(batchTxt)} (${escapeHtml(data.source_status)}/${escapeHtml(data.risk_level)})`;
      banner.classList.remove("hidden");
      toast(`${data.order_id} planned (${batchTxt})`, "ok");
      state.selectedOrderId = data.order_id;
      await refreshDashboardData(true);
    } catch (err) {
      if (err.message !== "Session expired") {
        banner.className = "banner err";
        banner.textContent = err.message || "Upload failed";
        banner.classList.remove("hidden");
      }
    } finally {
      $("intakeSubmitBtn").disabled = !canWrite();
    }
  }

  async function dispatchOrder(orderId) {
    try {
      const res = await apiFetch(`/api/v1/orders/${encodeURIComponent(orderId)}/dispatch`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      const data = await res.json();
      if (!res.ok) {
        toast(data.detail || "Dispatch failed", "err");
        return;
      }
      toast(`${orderId}: ${data.dispatched_count} OP(s) dispatched (${data.mode})`, "ok");
      await refreshDashboardData(true);
    } catch (err) {
      if (err.message !== "Session expired") toast(err.message, "err");
    }
  }

  async function submitMockComplete(e) {
    e.preventDefault();
    const opId = $("mockOpSelect").value;
    const okQty = Number($("mockOkQty").value);
    const nokQty = Number($("mockNokQty").value);
    const durSec = Number($("mockDurSec").value || 12);
    if (!opId) return;
    try {
      const res = await apiFetch("/api/v1/mock/complete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ op_id: opId, ok_qty: okQty, nok_qty: nokQty, execution_time_sec: durSec }),
      });
      const data = await res.json();
      if (!res.ok) {
        toast(data.detail || "Simulation error", "err");
        return;
      }
      if (data.rework_op) {
        toast(`REWORK ${data.rework_op.op_id} opened (${data.rework_op.target_qty} pcs · ${data.rework_op.dispatch_mode})`, "warn");
      } else if (data.receipt_id) {
        toast(`Completed! Receipt ${data.receipt_id} generated.`, "ok");
      } else {
        toast(`${opId} completed (${data.order_status})`, "ok");
      }
      await refreshDashboardData(true);
    } catch (err) {
      if (err.message !== "Session expired") toast(err.message, "err");
    }
  }

  function recipeBarClass(recipeCode) {
    const code = String(recipeCode || "").toUpperCase();
    if (code.includes("FUR")) return "rec-fur";
    if (code.includes("USI")) return "rec-usi";
    if (code.includes("EST")) return "rec-est";
    return "rec-default";
  }

  function renderRecipeBars(order, compact = false) {
    const list = order.recipe_progress || [];
    if (!list.length) {
      const pct = order.target_quantity > 0 ? Math.min(100, Math.round(((order.ok_qty || 0) / order.target_quantity) * 100)) : 0;
      return `
        <div class="proc-bars">
          <div class="proc-bar-item">
            <div class="proc-bar-meta"><span>${escapeHtml(order.recipe_code)}</span><span>${order.ok_qty || 0}/${order.target_quantity} OK</span></div>
            <div class="proc-bar-track"><div class="proc-bar-fill ${recipeBarClass(order.recipe_code)}" style="width:${pct}%"></div></div>
          </div>
        </div>`;
    }
    return `
      <div class="proc-bars">
        ${list
          .map((rp) => {
            const target = Number(rp.target_qty || 0);
            const ok = Number(rp.ok_qty || 0);
            const nok = Number(rp.nok_qty || 0);
            const pct = target > 0 ? Math.min(100, Math.round((ok / target) * 100)) : 0;
            const nokTxt = !compact && nok > 0 ? ` <span class="err-text">(${nok} NOK)</span>` : "";
            return `
              <div class="proc-bar-item">
                <div class="proc-bar-meta">
                  <span>${escapeHtml(rp.recipe_code)}</span>
                  <span><strong>${ok}</strong>/${target} OK${nokTxt}</span>
                </div>
                <div class="proc-bar-track">
                  <div class="proc-bar-fill ${recipeBarClass(rp.recipe_code)}" style="width:${pct}%"></div>
                </div>
              </div>`;
          })
          .join("")}
      </div>`;
  }

  async function openEditModal(orderId) {
    try {
      const res = await apiFetch(`/api/v1/orders/${encodeURIComponent(orderId)}`);
      if (!res.ok) {
        toast("Failed to load order for editing", "err");
        return;
      }
      const det = await res.json();
      state.editingOrderId = orderId;
      $("editModalTitle").textContent = `${t("action.edit")} — ${orderId}`;
      $("editOrderTextarea").value = det.order?.raw_txt_content || "";
      $("editModalBanner").classList.add("hidden");
      $("editModal").classList.remove("hidden");
    } catch {
      /* handled */
    }
  }

  async function submitEditOrder() {
    if (!state.editingOrderId) return;
    const banner = $("editModalBanner");
    banner.classList.add("hidden");
    $("editModalSaveBtn").disabled = true;
    try {
      const res = await apiFetch(`/api/v1/orders/${encodeURIComponent(state.editingOrderId)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: $("editOrderTextarea").value }),
      });
      const data = await res.json();
      if (!res.ok) {
        const errors = data?.detail?.errors || [data?.detail?.message || data?.detail || "Edit failed"];
        banner.className = "banner err";
        banner.innerHTML = `<strong>HTTP ${res.status}</strong><ul>${errors.map((e) => `<li>${escapeHtml(e)}</li>`).join("")}</ul>`;
        banner.classList.remove("hidden");
        return;
      }
      $("editModal").classList.add("hidden");
      toast(`${state.editingOrderId} updated & re-planned`, "ok");
      await refreshDashboardData(true);
    } catch (err) {
      if (err.message !== "Session expired") {
        banner.className = "banner err";
        banner.textContent = err.message || "Network error";
        banner.classList.remove("hidden");
      }
    } finally {
      $("editModalSaveBtn").disabled = false;
    }
  }

  function openCancelModal(orderId) {
    const order = state.orders.find((o) => o.order_id === orderId) || state.selectedDetail?.order;
    state.cancellingOrderId = orderId;
    $("cancelModalTitle").textContent = `${t("action.cancel")} — ${orderId}`;
    $("cancelReasonInput").value = "";
    $("cancelModeSelect").value = order && order.status === "PLANNED" ? "ABORTED" : "SHORT_CLOSED";
    $("cancelForceLocalCheck").checked = false;
    // Keep force_local hidden until PRAXIS actually fails (prevents accidental local-only cancel)
    $("cancelForceLocalRow").classList.add("hidden");
    $("cancelModalBanner").classList.add("hidden");
    $("cancelModal").classList.remove("hidden");
    $("cancelReasonInput").focus();
  }

  async function submitCancelOrder() {
    if (!state.cancellingOrderId) return;
    const banner = $("cancelModalBanner");
    const reason = $("cancelReasonInput").value.trim();
    if (reason.length < 3) {
      banner.className = "banner err";
      banner.textContent = t("cancel.reason_label");
      banner.classList.remove("hidden");
      return;
    }
    banner.classList.add("hidden");
    $("cancelModalConfirmBtn").disabled = true;
    try {
      const res = await apiFetch(`/api/v1/orders/${encodeURIComponent(state.cancellingOrderId)}/cancel`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          reason,
          mode: $("cancelModeSelect").value,
          force_local: $("cancelForceLocalCheck").checked,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        banner.className = "banner err";
        banner.textContent = data.detail || "Cancel failed";
        banner.classList.remove("hidden");
        if (res.status === 502) {
          $("cancelForceLocalRow").classList.remove("hidden");
        }
        return;
      }
      const actionsSummary = (data.ops_cancelled || [])
        .map((a) => `${a.praxis_ref_id || a.op_id}:${a.action}`)
        .join(", ");
      $("cancelModal").classList.add("hidden");
      toast(`${state.cancellingOrderId} cancelled (${reason}) — ${actionsSummary}`, "warn");
      await refreshDashboardData(true);
    } catch (err) {
      if (err.message !== "Session expired") {
        banner.className = "banner err";
        banner.textContent = err.message || "Network error";
        banner.classList.remove("hidden");
      }
    } finally {
      $("cancelModalConfirmBtn").disabled = false;
    }
  }

  async function openReceiptModal(orderId) {
    try {
      const res = await apiFetch(`/api/v1/orders/${encodeURIComponent(orderId)}/receipt`);
      if (!res.ok) {
        toast("Receipt not available yet", "warn");
        return;
      }
      state.activeReceipt = await res.json();
      state.receiptViewMode = "summary";
      renderReceiptModal();
      $("receiptModal").classList.remove("hidden");
    } catch {
      /* handled */
    }
  }

  function setTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".view-panel").forEach((p) => p.classList.toggle("hidden", p.id !== `panel-${tab}`));
    $("pageTitle").textContent = t(TAB_TITLES[tab] || "tab.command");
    if (tab === "tracker" && state.selectedOrderId && !state.selectedDetail) {
      selectOrder(state.selectedOrderId, false);
    }
  }

  // ─── Renderers ────────────────────────────────────────────────────────────
  function statusBadge(st) {
    const cls = `badge badge-${String(st || "").toLowerCase()}`;
    return `<span class="${cls}">${escapeHtml(t(`status.${st}`, st))}</span>`;
  }

  function renderSidebarStatus() {
    const total = state.orders.length;
    const active = state.orders.filter((o) => ["PLANNED", "IN_PRODUCTION", "REWORKING"].includes(o.status)).length;
    const receipts = state.orders.filter((o) => Boolean(o.receipt_id)).length;
    $("navCountOrders").textContent = String(total);
    $("navCountActive").textContent = String(active);
    $("navCountReceipts").textContent = String(receipts);

    const live = state.vigilia?.source_status === "LIVE";
    $("vigDot").className = `link-dot ${live ? "ok" : "warn"}`;
    $("vigLinkText").textContent = live ? t("badge.live") : t("badge.fallback");

    const mock = Boolean(state.meta.praxis_mock_enabled);
    $("prxDot").className = `link-dot ${mock ? "info" : "ok"}`;
    $("prxLinkText").textContent = mock ? t("badge.mock") : t("badge.live");
  }

  function renderMetrics() {
    const totalOrders = state.orders.length;
    const completed = state.orders.filter((o) => o.status === "COMPLETED").length;
    const active = state.orders.filter((o) => ["PLANNED", "IN_PRODUCTION", "REWORKING"].includes(o.status)).length;
    const totalOk = state.orders.reduce((s, o) => s + (o.ok_qty || 0), 0);
    const totalNok = state.orders.reduce((s, o) => s + (o.nok_qty || 0), 0);
    const totalProd = totalOk + totalNok;
    const fulfillPct = totalOrders ? Math.round((completed / totalOrders) * 100) : 0;
    const reworkPct = totalProd ? ((totalNok / totalProd) * 100).toFixed(1) : "0.0";
    const riskLevel = state.vigilia?.risk_level || "NOMINAL";
    const riskColor = riskLevel === "HIGH" ? "var(--warn)" : "var(--ok)";

    $("metricStrip").innerHTML = `
      <div class="metric-cell">
        <div class="metric-label">${escapeHtml(t("kpi.fulfillment"))}</div>
        <div class="metric-val">${fulfillPct}%</div>
        <div class="metric-bar"><span style="width:${fulfillPct}%;background:var(--ok)"></span></div>
        <div class="metric-foot">${completed} / ${totalOrders} orders</div>
      </div>
      <div class="metric-cell">
        <div class="metric-label">${escapeHtml(t("kpi.active_orders"))}</div>
        <div class="metric-val">${active}</div>
        <div class="metric-bar"><span style="width:${totalOrders ? Math.round((active / totalOrders) * 100) : 0}%"></span></div>
        <div class="metric-foot">${state.orders.reduce((s, o) => s + (o.op_count || 0), 0)} child OPs</div>
      </div>
      <div class="metric-cell">
        <div class="metric-label">${escapeHtml(t("kpi.delivered_ok"))}</div>
        <div class="metric-val ok-text">${totalOk}</div>
        <div class="metric-bar"><span style="width:${totalProd ? Math.round((totalOk / totalProd) * 100) : 100}%;background:var(--ok)"></span></div>
        <div class="metric-foot">${totalNok} NOK total</div>
      </div>
      <div class="metric-cell">
        <div class="metric-label">${escapeHtml(t("kpi.rework_rate"))}</div>
        <div class="metric-val">${reworkPct}%</div>
        <div class="metric-bar"><span style="width:${Math.min(100, Number(reworkPct) * 2)}%;background:var(--err)"></span></div>
        <div class="metric-foot">${state.orders.reduce((s, o) => s + (o.rework_op_count || 0), 0)} rework OPs</div>
      </div>
      <div class="metric-cell">
        <div class="metric-label">${escapeHtml(t("kpi.plant_risk"))}</div>
        <div class="metric-val" style="font-size:20px;color:${riskColor};padding-top:4px">${escapeHtml(t(`status.${riskLevel}`, riskLevel))}</div>
        <div class="metric-bar"><span style="width:${state.vigilia?.max_anomaly_score ?? 18}%;background:${riskColor}"></span></div>
        <div class="metric-foot">${escapeHtml(state.vigilia?.source_status || "FALLBACK")}${state.vigilia?.max_anomaly_score != null ? ` · σ=${state.vigilia.max_anomaly_score}` : ""}</div>
      </div>
    `;
  }

  function renderKanban() {
    const cols = [
      { key: "PLANNED", statuses: ["PLANNED"], label: t("status.PLANNED") },
      { key: "IN_PRODUCTION", statuses: ["IN_PRODUCTION"], label: t("status.IN_PRODUCTION") },
      { key: "REWORKING", statuses: ["REWORKING", "HOLD_QUALITY_ALERT"], label: t("status.REWORKING") },
      { key: "COMPLETED", statuses: ["COMPLETED", "CANCELLED"], label: `${t("status.COMPLETED")} / ${t("status.CANCELLED")}` },
    ];
    const KANBAN_CAP = 5;
    $("kanbanBoard").innerHTML = cols
      .map((c) => {
        const items = state.orders.filter((o) => c.statuses.includes(o.status));
        const visible = items.slice(0, KANBAN_CAP);
        const hiddenCount = Math.max(0, items.length - visible.length);
        const cards = visible.length
          ? visible
              .map((o) => {
                const tagCls =
                  o.status === "HOLD_QUALITY_ALERT" || o.status === "CANCELLED"
                    ? "hold_quality_alert"
                    : "primary";
                const tagTxt = o.status === "CANCELLED" ? t("status.CANCELLED") : `P${o.priority}`;
                return `
                  <div class="kcard" data-kcard="${escapeHtml(o.order_id)}">
                    <div class="kcard-top">
                      <span class="kcard-id">${escapeHtml(o.order_id)}</span>
                      <span class="badge badge-${tagCls}">${escapeHtml(tagTxt)}</span>
                    </div>
                    <div class="kcard-cust">${escapeHtml(o.customer)}</div>
                    ${renderRecipeBars(o, true)}
                  </div>`;
              })
              .join("")
          : `<div class="muted mono" style="font-size:10.5px;text-align:center;padding:18px 0">—</div>`;
        const moreBtn = hiddenCount > 0
          ? `<button class="kanban-more" type="button" data-kanban-more="${escapeHtml(c.key)}">+${hiddenCount} ${escapeHtml(t("kanban.more_in_queue"))}</button>`
          : "";
        return `
          <div class="kanban-col" data-col="${c.key}">
            <div class="kanban-head">
              <div class="kanban-head-title"><span class="kdot"></span>${escapeHtml(c.label)}</div>
              <span class="kanban-count">${items.length}</span>
            </div>
            ${cards}
            ${moreBtn}
          </div>`;
      })
      .join("");

    $("kanbanBoard").querySelectorAll("[data-kcard]").forEach((el) => {
      el.addEventListener("click", () => selectOrder(el.dataset.kcard, true));
    });
    $("kanbanBoard").querySelectorAll("[data-kanban-more]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const colKey = btn.dataset.kanbanMore;
        state.statusFilter = colKey === "COMPLETED" ? "ALL" : colKey;
        state.ordersPage = 1;
        document.querySelectorAll("[data-status-filter]").forEach((c) =>
          c.classList.toggle("active", c.dataset.statusFilter === state.statusFilter)
        );
        renderOrdersTable();
        $("ordersPagination").scrollIntoView({ behavior: "smooth", block: "nearest" });
      });
    });
  }

  function filteredOrders() {
    const q = state.search.trim().toLowerCase();
    return state.orders.filter((o) => {
      if (state.statusFilter !== "ALL" && o.status !== state.statusFilter) return false;
      if (!q) return true;
      return (
        o.order_id.toLowerCase().includes(q) ||
        o.customer.toLowerCase().includes(q) ||
        o.sku.toLowerCase().includes(q) ||
        o.recipe_code.toLowerCase().includes(q)
      );
    });
  }

  function renderOrdersTable() {
    const list = filteredOrders();
    const body = $("ordersTableBody");
    const pager = $("ordersPagination");
    if (!list.length) {
      body.innerHTML = `<tr><td colspan="7" class="empty-state">${escapeHtml(t("orders.empty"))}</td></tr>`;
      pager.classList.add("hidden");
      return;
    }

    const totalPages = Math.max(1, Math.ceil(list.length / state.ordersPageSize));
    if (state.ordersPage > totalPages) state.ordersPage = totalPages;
    if (state.ordersPage < 1) state.ordersPage = 1;
    const startIdx = (state.ordersPage - 1) * state.ordersPageSize;
    const pageItems = list.slice(startIdx, startIdx + state.ordersPageSize);

    body.innerHTML = pageItems
      .map((o) => {
        const canDispatch = canWrite() && o.planned_op_count > 0 && o.status !== "CANCELLED";
        const canEdit = canWrite() && o.status === "PLANNED" && o.op_count > 0 && o.planned_op_count === o.op_count;
        const canCancel = canWrite() && !["COMPLETED", "CANCELLED"].includes(o.status);
        const cancelSub = o.status === "CANCELLED" && o.cancel_reason
          ? `<div class="err-text mono" style="font-size:10px;margin-top:3px">${escapeHtml(o.cancel_reason)}</div>`
          : "";
        return `
          <tr>
            <td>
              <div class="mono" style="font-weight:600">${escapeHtml(o.order_id)}</div>
              <div class="muted" style="font-size:11.5px">${escapeHtml(o.customer)} · P${o.priority}</div>
              ${cancelSub}
            </td>
            <td class="mono"><div>${escapeHtml(o.sku)}</div><div class="muted" style="font-size:10.5px">${escapeHtml((o.recipe_progress || []).length || 1)} proc</div></td>
            <td style="min-width:195px">${renderRecipeBars(o, false)}</td>
            <td>${statusBadge(o.vigilia_risk_level || "NOMINAL")}</td>
            <td class="mono">${o.op_count}${o.rework_op_count ? ` <span class="err-text">(+${o.rework_op_count} RW)</span>` : ""}</td>
            <td>${statusBadge(o.status)}</td>
            <td>
              <div class="row-actions">
                ${canDispatch ? `<button class="btn btn-primary btn-sm" data-dispatch="${escapeHtml(o.order_id)}">${escapeHtml(t("action.dispatch"))}</button>` : ""}
                ${canEdit ? `<button class="btn btn-sm" data-edit="${escapeHtml(o.order_id)}">${escapeHtml(t("action.edit"))}</button>` : ""}
                <button class="btn btn-sm" data-inspect="${escapeHtml(o.order_id)}">${escapeHtml(t("action.inspect"))}</button>
                ${o.receipt_id ? `<button class="btn btn-sm" data-receipt="${escapeHtml(o.order_id)}">${escapeHtml(t("action.receipt"))}</button>` : ""}
                ${canCancel ? `<button class="btn btn-danger btn-sm" data-cancel="${escapeHtml(o.order_id)}">${escapeHtml(t("action.cancel"))}</button>` : ""}
              </div>
            </td>
          </tr>`;
      })
      .join("");

    body.querySelectorAll("[data-dispatch]").forEach((b) => b.addEventListener("click", () => dispatchOrder(b.dataset.dispatch)));
    body.querySelectorAll("[data-edit]").forEach((b) => b.addEventListener("click", () => openEditModal(b.dataset.edit)));
    body.querySelectorAll("[data-inspect]").forEach((b) => b.addEventListener("click", () => selectOrder(b.dataset.inspect, true)));
    body.querySelectorAll("[data-receipt]").forEach((b) => b.addEventListener("click", () => openReceiptModal(b.dataset.receipt)));
    body.querySelectorAll("[data-cancel]").forEach((b) => b.addEventListener("click", () => openCancelModal(b.dataset.cancel)));

    const endIdx = Math.min(list.length, startIdx + pageItems.length);
    pager.classList.toggle("hidden", list.length <= state.ordersPageSize && totalPages === 1);
    const pageNums = [];
    for (let p = 1; p <= totalPages; p += 1) {
      pageNums.push(`<button class="page-btn ${p === state.ordersPage ? "active" : ""}" type="button" data-page="${p}">${p}</button>`);
    }
    pager.innerHTML = `
      <span class="pagination-info">${escapeHtml(t("pagination.showing"))} ${startIdx + 1}–${endIdx} / ${list.length}</span>
      <div class="pagination-controls">
        <button class="page-btn" type="button" data-page="${state.ordersPage - 1}" ${state.ordersPage <= 1 ? "disabled" : ""}>‹</button>
        ${pageNums.join("")}
        <button class="page-btn" type="button" data-page="${state.ordersPage + 1}" ${state.ordersPage >= totalPages ? "disabled" : ""}>›</button>
      </div>`;
    pager.querySelectorAll("[data-page]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextPage = Number(btn.dataset.page);
        if (nextPage >= 1 && nextPage <= totalPages) {
          state.ordersPage = nextPage;
          renderOrdersTable();
        }
      });
    });
  }

  function renderContractPreview() {
    const raw = $("orderEditor").value || "";
    const fields = {};
    for (const line of raw.split(/\r?\n/)) {
      const s = line.trim();
      if (!s || s.startsWith("#") || !s.includes("=")) continue;
      const idx = s.indexOf("=");
      fields[s.slice(0, idx).trim().toUpperCase()] = s.slice(idx + 1).trim();
    }
    const isV2 = Boolean(fields.ITEMS);
    const rows = [
      { k: "CONTRACT", v: isV2 ? "v2 (Multi-Process)" : "v1 (Single-Process)" },
    ];
    const baseKeys = isV2
      ? ["ORDER_ID", "CUSTOMER", "PRIORITY", "DUE_DATE", "SPLIT_POLICY", "MAX_REWORK_CYCLES", "NOTES"]
      : ["ORDER_ID", "CUSTOMER", "SKU", "RECIPE_CODE", "QUANTITY", "PRIORITY", "DUE_DATE", "SPLIT_POLICY", "MAX_REWORK_CYCLES", "NOTES"];
    for (const k of baseKeys) {
      rows.push({ k, v: fields[k] || "" });
    }
    if (isV2) {
      const entries = fields.ITEMS.split(",").map((e) => e.trim()).filter(Boolean);
      let total = 0;
      entries.forEach((entry, idx) => {
        const parts = entry.split(":").map((p) => p.trim());
        const q = Number(parts[2] || 0);
        if (Number.isFinite(q)) total += q;
        rows.push({
          k: `ITEM #${idx + 1}`,
          v: parts.length === 3 ? `${parts[0]} · ${parts[1]} · ${parts[2]} pcs` : entry,
        });
      });
      rows.push({ k: "TOTAL_QTY", v: `${total} pcs (${entries.length} processes)` });
    }
    $("contractPreview").innerHTML = rows
      .map(
        (r) => `
          <div class="preview-item">
            <span class="k">${escapeHtml(r.k)}</span>
            <strong class="v">${r.v ? escapeHtml(r.v) : '<span class="muted">—</span>'}</strong>
          </div>`
      )
      .join("");
  }

  function renderTracker() {
    const listEl = $("trackerOrderList");
    if (!state.orders.length) {
      listEl.innerHTML = `<div class="empty-state">${escapeHtml(t("orders.empty"))}</div>`;
      $("trackerDetail").innerHTML = `<div class="panel empty-state">${escapeHtml(t("tracker.empty_detail"))}</div>`;
      return;
    }
    listEl.innerHTML = state.orders
      .map(
        (o) => `
      <div class="order-item ${o.order_id === state.selectedOrderId ? "active" : ""}" data-pick="${escapeHtml(o.order_id)}">
        <div class="order-item-top">
          <span class="order-item-id">${escapeHtml(o.order_id)}</span>
          ${statusBadge(o.status)}
        </div>
        <div class="order-item-sub">${escapeHtml(o.customer)} · <span class="mono">${o.ok_qty}/${o.target_quantity} OK</span></div>
      </div>`
      )
      .join("");
    listEl.querySelectorAll("[data-pick]").forEach((el) => el.addEventListener("click", () => selectOrder(el.dataset.pick, false)));

    const det = state.selectedDetail;
    if (!det) {
      $("trackerDetail").innerHTML = `<div class="panel empty-state">${escapeHtml(t("tracker.empty_detail"))}</div>`;
      return;
    }

    const o = det.order;
    const ops = det.work_orders || [];
    const maxQty = Math.max(1, ...ops.map((w) => Number(w.target_qty || 1)));
    const activeMockOps = ops.filter((w) => ["DISPATCHED", "QUEUED", "RUNNING"].includes(w.status));
    const hasPlanned = ops.some((w) => w.status === "PLANNED") && o.status !== "CANCELLED";
    const canEditDetail = canWrite() && o.status === "PLANNED" && ops.length > 0 && ops.every((w) => w.status === "PLANNED");
    const canCancelDetail = canWrite() && !["COMPLETED", "CANCELLED"].includes(o.status);
    const cancelBanner = o.status === "CANCELLED" && o.cancel_reason
      ? `<div class="banner err" style="margin-top:10px"><strong>${escapeHtml(t("status.CANCELLED"))}:</strong> ${escapeHtml(o.cancel_reason)}</div>`
      : "";

    const ganttRows = ops
      .map((w) => {
        const widthPct = Math.max(16, Math.round((Number(w.target_qty) / maxQty) * 100));
        const okShare = w.target_qty > 0 ? Math.round((w.ok_qty / w.target_qty) * 100) : 0;
        const nokShare = w.target_qty > 0 ? Math.round((w.nok_qty / w.target_qty) * 100) : 0;
        const barCls = w.op_type === "REWORK" ? "rework" : "primary";
        return `
          <div class="gantt-row">
            <div class="gantt-label" title="${escapeHtml(w.op_id)}">${escapeHtml(w.op_id)}</div>
            <div class="gantt-track">
              <div class="gantt-bar ${barCls}" style="width:${widthPct}%">${escapeHtml(w.op_type)} · ${w.target_qty} pcs (${escapeHtml(w.dispatch_mode)})</div>
              ${nokShare > 0 ? `<div class="gantt-bar nok-seg" style="width:${Math.max(8, Math.round((nokShare / 100) * widthPct))}%">${w.nok_qty} NOK</div>` : ""}
            </div>
            <div class="gantt-meta">${w.ok_qty} OK · ${okShare}%</div>
          </div>`;
      })
      .join("");

    const opsRows = ops
      .map(
        (w) => `
      <tr>
        <td class="mono">${escapeHtml(w.op_id)}</td>
        <td class="mono muted">${escapeHtml(w.praxis_ref_id || "—")}</td>
        <td><span class="badge badge-${escapeHtml(w.op_type.toLowerCase())}">${escapeHtml(w.op_type)}</span></td>
        <td class="mono">${escapeHtml(w.dispatch_mode)}</td>
        <td class="mono">${w.target_qty}</td>
        <td class="mono ok-text">${w.ok_qty}</td>
        <td class="mono err-text">${w.nok_qty}</td>
        <td class="mono">${Number(w.execution_time_sec || 0).toFixed(1)}s</td>
        <td>${statusBadge(w.status)}</td>
      </tr>`
      )
      .join("");

    const mockSection =
      state.meta.praxis_mock_enabled && canWrite() && activeMockOps.length
        ? `
      <div class="mock-box">
        <div class="panel-title" style="color:var(--accent)">${escapeHtml(t("tracker.mock_title"))}</div>
        <div class="panel-sub">${escapeHtml(t("tracker.mock_desc"))}</div>
        <form id="mockCompleteForm" class="mock-form">
          <div class="field" style="margin:0"><label>OP</label>
            <select id="mockOpSelect">${activeMockOps.map((w) => `<option value="${escapeHtml(w.op_id)}">${escapeHtml(w.op_id)} (${w.target_qty} pcs)</option>`).join("")}</select>
          </div>
          <div class="field" style="margin:0"><label>${escapeHtml(t("tracker.mock_ok"))}</label><input id="mockOkQty" type="number" min="0" value="${Math.max(0, Number(activeMockOps[0].target_qty) - 2)}" required /></div>
          <div class="field" style="margin:0"><label>${escapeHtml(t("tracker.mock_nok"))}</label><input id="mockNokQty" type="number" min="0" value="${Math.min(2, Number(activeMockOps[0].target_qty))}" required /></div>
          <div class="field" style="margin:0"><label>${escapeHtml(t("tracker.mock_dur"))}</label><input id="mockDurSec" type="number" min="0" step="0.5" value="18.5" required /></div>
          <button type="submit" class="btn btn-primary">${escapeHtml(t("tracker.mock_submit"))}</button>
        </form>
      </div>`
        : "";

    $("trackerDetail").innerHTML = `
      <div class="panel">
        <div class="panel-head">
          <div>
            <div class="panel-title mono">${escapeHtml(o.order_id)} — ${escapeHtml(o.customer)}</div>
            <div class="panel-sub mono">${escapeHtml(o.sku)} · ${escapeHtml(o.recipe_code)} · P${o.priority} · Due ${escapeHtml(o.due_date)}</div>
          </div>
          <div class="row-actions">
            ${statusBadge(o.status)}
            ${canWrite() && hasPlanned ? `<button id="detailDispatchBtn" class="btn btn-primary btn-sm">${escapeHtml(t("action.dispatch"))}</button>` : ""}
            ${canEditDetail ? `<button id="detailEditBtn" class="btn btn-sm">${escapeHtml(t("action.edit"))}</button>` : ""}
            ${canCancelDetail ? `<button id="detailCancelBtn" class="btn btn-danger btn-sm">${escapeHtml(t("action.cancel"))}</button>` : ""}
            ${det.receipt ? `<button id="detailReceiptBtn" class="btn btn-sm">${escapeHtml(t("action.receipt"))}</button>` : ""}
            ${det.receipt ? `<a class="btn btn-sm" href="/api/v1/orders/${encodeURIComponent(o.order_id)}/receipt/print" target="_blank" rel="noopener">${escapeHtml(t("action.print"))}</a>` : ""}
          </div>
        </div>
        <div style="margin-top:10px">${renderRecipeBars(o, false)}</div>
        ${cancelBanner}
        ${mockSection}
      </div>
      <div class="panel">
        <div class="panel-head"><div class="panel-title">${escapeHtml(t("tracker.gantt_title"))}</div></div>
        <div class="gantt-list">${ganttRows}</div>
      </div>
      <div class="panel">
        <div class="panel-head"><div class="panel-title">${escapeHtml(t("tracker.rationale_title"))}</div></div>
        <div class="rationale-box">${escapeHtml(o.plan_rationale || "")}</div>
      </div>
      <div class="panel">
        <div class="panel-head"><div class="panel-title">${escapeHtml(t("tracker.ops_table_title"))}</div></div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>OP ID</th><th>PRAXIS Ref</th><th>Type</th><th>Mode</th><th>Target</th><th>OK</th><th>NOK</th><th>Duration</th><th>Status</th></tr></thead>
            <tbody>${opsRows}</tbody>
          </table>
        </div>
      </div>`;

    const dBtn = $("detailDispatchBtn");
    if (dBtn) dBtn.addEventListener("click", () => dispatchOrder(o.order_id));
    const eBtn = $("detailEditBtn");
    if (eBtn) eBtn.addEventListener("click", () => openEditModal(o.order_id));
    const cBtn = $("detailCancelBtn");
    if (cBtn) cBtn.addEventListener("click", () => openCancelModal(o.order_id));
    const rBtn = $("detailReceiptBtn");
    if (rBtn) rBtn.addEventListener("click", () => openReceiptModal(o.order_id));
    const mForm = $("mockCompleteForm");
    if (mForm) mForm.addEventListener("submit", submitMockComplete);
  }

  function renderVigilia() {
    const v = state.vigilia;
    if (v) {
      $("vigiliaSummaryBox").innerHTML = `
        <div class="rationale-box" style="border-left-color:${v.risk_level === "HIGH" ? "var(--warn)" : "var(--ok)"}">
          <div style="display:flex;gap:8px;align-items:center;margin-bottom:6px;flex-wrap:wrap">
            <span class="badge ${v.source_status === "LIVE" ? "badge-completed" : "badge-high"}">${escapeHtml(v.source_status)}</span>
            ${statusBadge(v.risk_level)}
            <span class="muted mono">${escapeHtml(v.ts_utc)}</span>
          </div>
          <div>${escapeHtml(v.reason)}</div>
        </div>`;
    }
    const devs = v?.devices || [];
    $("vigiliaAssetGrid").innerHTML = devs.length
      ? devs
          .map((d) => {
            const oee = Number(d.oee_pct ?? 0);
            const anom = Number(d.anomaly_score ?? 0);
            const anomColor = anom >= 80 ? "var(--err)" : anom >= 60 ? "var(--warn)" : "var(--ok)";
            const stLabel = d.online_state === "OFFLINE" ? "OFFLINE" : String(d.status || "UNKNOWN").toUpperCase();
            const stCls =
              stLabel === "OFFLINE" || stLabel === "FAULT"
                ? "badge-fault"
                : stLabel === "IDLE"
                  ? "badge-idle"
                  : "badge-run";
            return `
            <div class="asset-card">
              <div class="asset-card-head"><div class="asset-id">${escapeHtml(d.device_id)}</div><span class="badge ${stCls}">${escapeHtml(stLabel)}</span></div>
              <div class="metric-row"><span>OEE</span><strong>${d.oee_pct != null ? `${d.oee_pct}%` : "N/A"}</strong></div>
              <div class="progress-bar"><div class="progress-fill" style="width:${Math.min(100, oee)}%;background:var(--ok)"></div></div>
              <div class="metric-row"><span>Anomaly Score</span><strong style="color:${anomColor}">${d.anomaly_score != null ? d.anomaly_score : "N/A"}</strong></div>
              <div class="progress-bar"><div class="progress-fill" style="width:${Math.min(100, anom)}%;background:${anomColor}"></div></div>
              <div class="metric-row" style="margin-top:10px"><span>Temp</span><strong>${d.temperature_c != null ? `${d.temperature_c} °C` : "N/A"}</strong></div>
              <div class="metric-row"><span>Vibration</span><strong>${d.vibration_mm_s != null ? `${d.vibration_mm_s} mm/s` : "N/A"}</strong></div>
            </div>`;
          })
          .join("")
      : `<div class="panel empty-state" style="grid-column:1/-1">${escapeHtml(t("vigilia.no_devices"))}</div>`;
  }

  function renderReceiptsAndAudit() {
    const done = state.orders.filter((o) => Boolean(o.receipt_id));
    $("receiptGrid").innerHTML = done.length
      ? done
          .map((o) => {
            const prod = (o.ok_qty || 0) + (o.nok_qty || 0);
            const rwPct = prod > 0 ? ((o.nok_qty / prod) * 100).toFixed(1) : "0.0";
            return `
            <div class="receipt-card">
              <div class="order-item-top"><strong class="mono">${escapeHtml(o.receipt_id)}</strong>${statusBadge("COMPLETED")}</div>
              <div class="muted">${escapeHtml(o.customer)} · <span class="mono">${escapeHtml(o.sku)}</span></div>
              <div class="receipt-stats">
                <div><span>OK</span><strong class="ok-text">${o.ok_qty}</strong></div>
                <div><span>NOK</span><strong class="err-text">${o.nok_qty}</strong></div>
                <div><span>REWORK</span><strong>${rwPct}%</strong></div>
              </div>
              <div class="row-actions">
                <button class="btn btn-primary btn-sm" data-open-rcp="${escapeHtml(o.order_id)}">${escapeHtml(t("action.receipt"))}</button>
                <a class="btn btn-sm" href="/api/v1/orders/${encodeURIComponent(o.order_id)}/receipt/print" target="_blank" rel="noopener">${escapeHtml(t("action.print"))}</a>
              </div>
            </div>`;
          })
          .join("")
      : `<div class="empty-state" style="grid-column:1/-1">${escapeHtml(t("receipts.empty"))}</div>`;

    $("receiptGrid").querySelectorAll("[data-open-rcp]").forEach((b) => b.addEventListener("click", () => openReceiptModal(b.dataset.openRcp)));

    $("auditTableBody").innerHTML = state.auditLogs.length
      ? state.auditLogs
          .map(
            (l) => `
          <tr>
            <td class="mono muted">${escapeHtml(l.ts_utc)}</td>
            <td class="mono">${escapeHtml(l.username)}</td>
            <td class="mono">${escapeHtml(l.action)}</td>
            <td class="mono">${escapeHtml(l.target_id || "—")}</td>
            <td class="muted">${escapeHtml(l.details || "")}</td>
          </tr>`
          )
          .join("")
      : `<tr><td colspan="5" class="empty-state">—</td></tr>`;
  }

  function renderReceiptModal() {
    const rcp = state.activeReceipt;
    if (!rcp) return;
    $("receiptModalTitle").textContent = `${rcp.receipt_id} — ${rcp.order_summary.customer}`;
    $("receiptPrintLink").href = `/api/v1/orders/${encodeURIComponent(rcp.order_summary.order_id)}/receipt/print`;
    if (state.receiptViewMode === "json") {
      $("receiptModalBody").innerHTML = `<pre class="json-pre">${escapeHtml(JSON.stringify(rcp, null, 2))}</pre>`;
      return;
    }
    const s = rcp.order_summary;
    const h = rcp.plant_health_context;
    const opsHtml = (rcp.execution_breakdown || [])
      .map(
        (op) => `
      <tr>
        <td class="mono">${escapeHtml(op.op_id)}</td>
        <td class="mono muted">${escapeHtml(op.praxis_ref_id || "—")}</td>
        <td><span class="badge badge-${escapeHtml(op.op_type.toLowerCase())}">${escapeHtml(op.op_type)}</span></td>
        <td class="mono">${op.target_qty}</td>
        <td class="mono ok-text">${op.ok_qty}</td>
        <td class="mono err-text">${op.nok_qty}</td>
        <td class="mono">${Number(op.execution_time_sec || 0).toFixed(1)}s</td>
      </tr>`
      )
      .join("");
    $("receiptModalBody").innerHTML = `
      <div class="receipt-stats" style="margin-bottom:14px">
        <div><span>TARGET / OK / NOK</span><strong style="white-space:nowrap">${s.target_quantity} / <span class="ok-text">${s.delivered_ok_qty}</span> / <span class="err-text">${s.total_nok_qty}</span></strong></div>
        <div><span>REWORK RATE</span><strong>${s.rework_rate_pct}% (${s.rework_cycles_used} cyc)</strong></div>
        <div><span>LEAD TIME</span><strong>${s.total_lead_time_sec}s</strong></div>
      </div>
      <div class="table-wrap" style="margin-bottom:14px">
        <table><thead><tr><th>OP ID</th><th>PRAXIS</th><th>Type</th><th>Target</th><th>OK</th><th>NOK</th><th>Duration</th></tr></thead><tbody>${opsHtml}</tbody></table>
      </div>
      <div class="rationale-box">
        <strong>VIGILIA (${escapeHtml(h.source_status)} · ${h.sample_count} ${h.sample_count === 1 ? "sample" : "samples"})</strong> —
        OEE: ${h.avg_oee_pct ?? "N/A"}% · Temp: ${h.avg_temperature_c ?? "N/A"} °C ·
        Vib: ${h.avg_vibration_mm_s ?? "N/A"} mm/s · Peak Anomaly: ${h.peak_anomaly_score ?? "N/A"}
        <br /><br />${escapeHtml(h.plan_rationale)}
      </div>`;
  }

  async function handleAdminCreateUser(e) {
    e.preventDefault();
    const banner = $("adminUserBanner");
    banner.classList.add("hidden");
    const username = $("newUserName").value.trim();
    const password = $("newUserPass").value;
    const role = $("newUserRole").value;
    try {
      const res = await apiFetch("/api/v1/users", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password, role }),
      });
      const data = await res.json();
      if (!res.ok) {
        banner.className = "banner err";
        banner.textContent = data.detail || "Failed to create user";
        banner.classList.remove("hidden");
        return;
      }
      $("newUserName").value = "";
      $("newUserPass").value = "";
      banner.className = "banner ok";
      banner.textContent = `${t("auth.register_ok")} ${data.username} (${data.role})`;
      banner.classList.remove("hidden");
      toast(`User ${data.username} (${data.role}) created`, "ok");
      await refreshDashboardData(true);
    } catch (err) {
      if (err.message !== "Session expired") {
        banner.className = "banner err";
        banner.textContent = err.message || "Network error";
        banner.classList.remove("hidden");
      }
    }
  }

  async function handleAdminDeleteUser(username) {
    try {
      const res = await apiFetch(`/api/v1/users/${encodeURIComponent(username)}`, {
        method: "DELETE",
      });
      const data = await res.json();
      if (!res.ok) {
        toast(data.detail || "Failed to delete user", "err");
        return;
      }
      toast(`${t("auth.delete_ok")} ${data.username}`, "warn");
      await refreshDashboardData(true);
    } catch (err) {
      if (err.message !== "Session expired") toast(err.message, "err");
    }
  }

  function renderUsers() {
    if (!isAdmin()) return;
    $("navCountUsers").textContent = String(state.users.length);
    const body = $("usersTableBody");
    if (!body) return;
    const adminCount = state.users.filter((u) => u.role === "admin").length;
    body.innerHTML = state.users
      .map((u) => {
        const isSelf = state.user && u.username === state.user.username;
        const isLastAdmin = u.role === "admin" && adminCount <= 1;
        const disabledAttr = isSelf || isLastAdmin ? "disabled" : "";
        const roleBadgeCls = u.role === "admin" ? "badge-high" : u.role === "planner" ? "badge-in_production" : "badge-planned";
        return `
          <tr>
            <td class="mono" style="font-weight:600">${escapeHtml(u.username)}${isSelf ? ` <span class="muted">(you)</span>` : ""}</td>
            <td><span class="badge ${roleBadgeCls}">${escapeHtml(t(`role.${u.role}`, u.role.toUpperCase()))}</span></td>
            <td class="mono muted">${escapeHtml(u.created_at)}</td>
            <td><button class="btn btn-danger btn-sm" type="button" data-del-user="${escapeHtml(u.username)}" ${disabledAttr}>${escapeHtml(t("users.delete_btn"))}</button></td>
          </tr>`;
      })
      .join("");
    body.querySelectorAll("[data-del-user]").forEach((btn) => {
      btn.addEventListener("click", () => handleAdminDeleteUser(btn.dataset.delUser));
    });
  }

  function renderAll() {
    if (!state.user) return;
    renderSidebarStatus();
    renderMetrics();
    renderKanban();
    renderOrdersTable();
    renderContractPreview();
    renderTracker();
    renderVigilia();
    renderReceiptsAndAudit();
    renderUsers();
  }

  function updateClock() {
    const now = new Date();
    const hh = String(now.getUTCHours()).padStart(2, "0");
    const mm = String(now.getUTCMinutes()).padStart(2, "0");
    const ss = String(now.getUTCSeconds()).padStart(2, "0");
    const el = $("liveClock");
    if (el) el.textContent = `${hh}:${mm}:${ss} UTC`;
  }

  function bindEvents() {
    $("authForm").addEventListener("submit", handleAuthSubmit);
    $("adminCreateUserForm").addEventListener("submit", handleAdminCreateUser);
    document.querySelectorAll(".auth-mode-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.authMode = btn.dataset.authMode;
        $("authBanner").classList.add("hidden");
        renderAuthModeUI();
      });
    });
    $("logoutBtn").addEventListener("click", handleLogout);
    $("refreshBtn").addEventListener("click", () => refreshDashboardData(false));
    $("vigiliaRefreshBtn").addEventListener("click", () => refreshDashboardData(false));
    $("quickIntakeBtn").addEventListener("click", () => setTab("intake"));

    document.querySelectorAll("[data-theme-toggle]").forEach((b) =>
      b.addEventListener("click", () => applyTheme(state.theme === "dark" ? "light" : "dark"))
    );
    document.querySelectorAll("[data-lang-select]").forEach((s) =>
      s.addEventListener("change", (e) => loadLanguage(e.target.value))
    );
    document.querySelectorAll(".nav-item").forEach((b) =>
      b.addEventListener("click", () => setTab(b.dataset.tab))
    );

    $("orderEditor").value = PRESETS.urgent;
    $("orderEditor").addEventListener("input", renderContractPreview);
    $("presetUrgentBtn").addEventListener("click", () => {
      $("orderEditor").value = PRESETS.urgent;
      renderContractPreview();
    });
    $("presetSplitBtn").addEventListener("click", () => {
      $("orderEditor").value = PRESETS.split;
      renderContractPreview();
    });
    $("presetTrioBtn").addEventListener("click", () => {
      $("orderEditor").value = PRESETS.trio;
      renderContractPreview();
    });
    $("intakeSubmitBtn").addEventListener("click", () => submitOrderText(null));

    const dz = $("dropzone");
    const fi = $("txtFileInput");
    dz.addEventListener("click", () => fi.click());
    fi.addEventListener("change", async () => {
      const f = fi.files?.[0];
      if (!f) return;
      $("orderEditor").value = await f.text();
      renderContractPreview();
      fi.value = "";
      if (canWrite()) submitOrderText(f);
    });
    dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("drag"); });
    dz.addEventListener("dragleave", () => dz.classList.remove("drag"));
    dz.addEventListener("drop", async (e) => {
      e.preventDefault();
      dz.classList.remove("drag");
      const f = e.dataTransfer?.files?.[0];
      if (!f) return;
      $("orderEditor").value = await f.text();
      renderContractPreview();
      if (canWrite()) submitOrderText(f);
    });

    $("orderSearch").addEventListener("input", (e) => {
      state.search = e.target.value;
      state.ordersPage = 1;
      renderOrdersTable();
    });
    document.querySelectorAll("[data-status-filter]").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.statusFilter = chip.dataset.statusFilter;
        state.ordersPage = 1;
        document.querySelectorAll("[data-status-filter]").forEach((c) => c.classList.toggle("active", c === chip));
        renderOrdersTable();
      });
    });

    $("receiptModalClose").addEventListener("click", () => $("receiptModal").classList.add("hidden"));
    $("receiptModal").addEventListener("click", (e) => {
      if (e.target === $("receiptModal")) $("receiptModal").classList.add("hidden");
    });
    $("receiptToggleJson").addEventListener("click", () => {
      state.receiptViewMode = state.receiptViewMode === "json" ? "summary" : "json";
      renderReceiptModal();
    });

    // Edit Order Modal
    $("editModalClose").addEventListener("click", () => $("editModal").classList.add("hidden"));
    $("editModalCancelBtn").addEventListener("click", () => $("editModal").classList.add("hidden"));
    $("editModal").addEventListener("click", (e) => {
      if (e.target === $("editModal")) $("editModal").classList.add("hidden");
    });
    $("editModalSaveBtn").addEventListener("click", submitEditOrder);

    // Cancel / Stop Order Modal
    $("cancelModalClose").addEventListener("click", () => $("cancelModal").classList.add("hidden"));
    $("cancelModalDismissBtn").addEventListener("click", () => $("cancelModal").classList.add("hidden"));
    $("cancelModal").addEventListener("click", (e) => {
      if (e.target === $("cancelModal")) $("cancelModal").classList.add("hidden");
    });
    $("cancelModalConfirmBtn").addEventListener("click", submitCancelOrder);
    document.querySelectorAll("[data-reason-chip]").forEach((chip) => {
      chip.addEventListener("click", () => {
        $("cancelReasonInput").value = chip.dataset.reasonChip;
        $("cancelReasonInput").focus();
      });
    });
  }

  async function init() {
    applyTheme(state.theme);
    bindEvents();
    updateClock();
    setInterval(updateClock, 1000);
    renderContractPreview();
    await loadLanguage(state.lang);
    await checkAuthStatus();
  }

  init();
})();
