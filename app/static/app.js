"use strict";

const state = {
  activeTab: "billing",
  currentUser: null,
  eventSource: null,
  settings: {
    shop_name: "MediBook Pharmacy & Care",
    shop_tagline: "Offline Medical Assistance & Billing",
    shop_address: "",
    shop_phone: "",
    license_no: "",
    gstin: "",
    currency_symbol: "₹",
    expiry_warning_days: "60",
  },
  posFilter: "sellable",
  posMedicines: [],
  posHighlightIdx: 0,
  paymentMode: "CASH",
  customers: [],
  cart: [], // [{ medicine_id, name, generic_name, batch_no, expiry_date, expiry_status, days_to_expiry, stock_status, min_stock, rate_paise, gst_percent, max_stock, qty }]
  invMedicines: [],
  csvPreviewRows: [],
  usersData: {
    users: [],
    role_presets: {},
    permission_keys: [],
    audit_logs: [],
  },
  selectedUserId: null,
};

const TAB_TITLES = {
  home: ["Shop Home", "Daily collection, pending Udhaar, stock/expiry alerts & 1-click database backup"],
  billing: ["Billing Counter", "Keyboard: / or F2 search · ↑↓ + Enter add · Ctrl+Enter Save & Print"],
  udhaar: ["Udhaar Ledger", "Track customer credit balances and collect payments in 1 click"],
  medicines: ["Medicines Inventory", "Maintain rates, generic salts, stock levels, and expiry dates"],
  csv: ["Biller CSV Import", "Upload distributor/biller CSV files with automatic column & date parsing"],
  history: ["Bills History", "Search past invoices, reprint receipts, or void bills"],
  users: ["App Users & Privileges", "Design staff roles, toggle granular permissions, and watch live activity"],
  settings: ["Shop Settings", "Update store details shown on printed receipts and configure alerts"],
};

const PERM_LABELS = {
  can_bill: "Billing & Udhaar",
  can_manage_inventory: "Edit Inventory",
  can_import_csv: "CSV Import",
  can_void_bills: "Void Bills",
  can_view_reports: "Home & Reports",
  can_manage_settings: "Shop Settings",
  can_manage_users: "Admin Users",
};

const $ = (id) => document.getElementById(id);

function escapeHtml(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function toPaise(amount) {
  const n = Number(amount);
  if (!Number.isFinite(n) || n < 0) return 0;
  return Math.round(n * 100);
}

function fromPaise(paise) {
  return (Number(paise || 0) / 100).toFixed(2);
}

function currency(amount) {
  const sym = state.settings.currency_symbol || "₹";
  return `${sym}${Number(amount || 0).toFixed(2)}`;
}

function currencyPaise(paise) {
  const sym = state.settings.currency_symbol || "₹";
  return `${sym}${fromPaise(paise)}`;
}

function showToast(message, type = "info") {
  const host = $("toastHost");
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = message;
  host.appendChild(el);
  setTimeout(() => el.remove(), 3400);
}

async function apiFetch(url, options = {}) {
  const res = await fetch(url, options);
  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!res.ok) {
    if (res.status === 401 && state.currentUser) {
      handleSessionExpired();
    }
    const msg = (data && data.detail) || `Request failed (${res.status})`;
    throw new Error(msg);
  }
  return data;
}

function debounce(fn, delayMs = 130) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), delayMs);
  };
}

function hasPerm(permKey) {
  const u = state.currentUser;
  if (!u) return false;
  if (u.role === "admin") return true;
  return Boolean(u.permissions && u.permissions[permKey]);
}

function hasAnyPerm(permList) {
  return permList.some((p) => hasPerm(p));
}

function expiryBadgeHtml(item) {
  if (item.expiry_status === "expired") {
    return `<span class="badge badge-red">Expired (${escapeHtml(item.expiry_date)})</span>`;
  }
  if (item.expiry_status === "expiring_soon") {
    return `<span class="badge badge-amber">Near Exp ${item.days_to_expiry}d</span>`;
  }
  return `<span class="badge badge-green">Exp ${escapeHtml(item.expiry_date)}</span>`;
}

function stockBadgeHtml(item) {
  const stock = item.stock ?? item.max_stock ?? 0;
  const minStock = item.min_stock ?? 10;
  if (stock <= 0) {
    return `<span class="badge badge-red">Out of Stock</span>`;
  }
  if (stock <= minStock) {
    return `<span class="badge badge-amber">Low Stock: ${stock}</span>`;
  }
  return `<span class="badge badge-blue">Stock: ${stock}</span>`;
}

/* ---------------- Auth & RBAC ---------------- */
function showAuthGate(needsSetup) {
  disconnectEventStream();
  state.currentUser = null;
  $("appShell").classList.add("hidden");
  $("authGate").classList.remove("hidden");
  $("setupForm").classList.toggle("hidden", !needsSetup);
  $("loginForm").classList.toggle("hidden", needsSetup);
}

function handleSessionExpired() {
  showToast("Session ended or account updated. Please sign in again.", "error");
  showAuthGate(false);
}

async function enterAuthenticatedApp(user) {
  state.currentUser = user;
  $("authGate").classList.add("hidden");
  $("appShell").classList.remove("hidden");
  applyPermissionsToUi();
  await loadSettings();
  connectEventStream();
  loadCustomerSuggestions();
  refreshUdhaarBadge();

  switchTab(getFirstPermittedTab());
}

function getFirstPermittedTab() {
  const order = ["home", "billing", "udhaar", "medicines", "history", "csv", "users", "settings"];
  for (const tab of order) {
    const btn = document.querySelector(`.rail-btn[data-tab="${tab}"]`);
    if (btn && !btn.classList.contains("hidden")) return tab;
  }
  return "medicines";
}

function applyPermissionsToUi() {
  const u = state.currentUser;
  if (!u) return;

  $("activeUserName").textContent = u.full_name || u.username;
  const roleBadge = $("activeUserRole");
  roleBadge.textContent = u.role.toUpperCase();
  roleBadge.className = `badge ${
    u.role === "admin"
      ? "badge-blue"
      : u.role === "pharmacist"
      ? "badge-green"
      : u.role === "biller"
      ? "badge-amber"
      : "badge-gray"
  }`;

  document.querySelectorAll("[data-perm]").forEach((el) => {
    el.classList.toggle("hidden", !hasPerm(el.dataset.perm));
  });

  document.querySelectorAll("[data-perm-any]").forEach((el) => {
    const perms = el.dataset.permAny.split(",").map((s) => s.trim());
    el.classList.toggle("hidden", !hasAnyPerm(perms));
  });

  const activeBtn = document.querySelector(`.rail-btn[data-tab="${state.activeTab}"]`);
  if (!activeBtn || activeBtn.classList.contains("hidden")) {
    switchTab(getFirstPermittedTab());
  }
}

async function checkInitialAuth() {
  const status = await apiFetch("/api/auth/status");
  if (status.needs_setup) {
    showAuthGate(true);
    return;
  }
  if (!status.authenticated || !status.user) {
    showAuthGate(false);
    return;
  }
  await enterAuthenticatedApp(status.user);
}

/* ---------------- Realtime SSE ---------------- */
function connectEventStream() {
  disconnectEventStream();
  const es = new EventSource("/api/events");
  state.eventSource = es;

  es.addEventListener("inventory_updated", () => {
    if (state.activeTab === "billing") loadPosMedicines();
    if (state.activeTab === "medicines") loadInventory();
    if (state.activeTab === "home") loadDashboard();
  });

  es.addEventListener("bills_updated", () => {
    if (state.activeTab === "history") loadBillsHistory();
    if (state.activeTab === "home") loadDashboard();
    if (state.activeTab === "users") loadUsersPage();
  });

  es.addEventListener("udhaar_updated", () => {
    refreshUdhaarBadge();
    loadCustomerSuggestions();
    if (state.activeTab === "udhaar") loadUdhaarList();
    if (state.activeTab === "home") loadDashboard();
  });

  es.addEventListener("settings_updated", () => {
    loadSettings();
  });

  es.addEventListener("users_updated", async () => {
    try {
      const me = await apiFetch("/api/auth/me");
      state.currentUser = me;
      applyPermissionsToUi();
      if (state.activeTab === "users" && hasPerm("can_manage_users")) {
        loadUsersPage();
      }
    } catch {
      // handled in apiFetch
    }
  });
}

function disconnectEventStream() {
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
}

/* ---------------- Navigation ---------------- */
function switchTab(tabName) {
  const targetBtn = document.querySelector(`.rail-btn[data-tab="${tabName}"]`);
  if (targetBtn && targetBtn.classList.contains("hidden")) {
    return;
  }
  state.activeTab = tabName;
  document.querySelectorAll(".rail-btn").forEach((btn) => {
    const active = btn.dataset.tab === tabName;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", String(active));
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.classList.toggle("active", panel.id === `tab-${tabName}`);
  });

  const [title, sub] = TAB_TITLES[tabName] || ["MediBook", ""];
  $("pageHeading").textContent = title;
  $("pageSubheading").textContent = sub;

  if (tabName === "home" && hasPerm("can_view_reports")) loadDashboard();
  if (tabName === "billing" && hasPerm("can_bill")) {
    loadPosMedicines();
    setTimeout(() => $("posSearchInput").focus(), 20);
  }
  if (tabName === "udhaar") loadUdhaarList();
  if (tabName === "medicines") loadInventory();
  if (tabName === "history") loadBillsHistory();
  if (tabName === "users" && hasPerm("can_manage_users")) loadUsersPage();
  if (tabName === "settings" && hasPerm("can_manage_settings")) fillSettingsForm();
}

/* ---------------- Settings ---------------- */
async function loadSettings() {
  state.settings = await apiFetch("/api/settings");
  $("headerShopName").textContent = state.settings.shop_name || "MediBook";
  fillSettingsForm();
}

function fillSettingsForm() {
  const form = $("settingsForm");
  Object.entries(state.settings).forEach(([k, v]) => {
    if (form.elements[k]) form.elements[k].value = v ?? "";
  });
}

async function handleSaveSettings(ev) {
  ev.preventDefault();
  const payload = Object.fromEntries(new FormData(ev.target).entries());
  try {
    state.settings = await apiFetch("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    $("headerShopName").textContent = state.settings.shop_name || "MediBook";
    renderCart();
    if (hasPerm("can_bill")) loadPosMedicines();
    showToast("Shop settings saved offline", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

/* ---------------- Home Daily Cards & SQLite Backup ---------------- */
async function loadDashboard() {
  const data = await apiFetch("/api/dashboard");
  const inv = data.inventory;
  const sales = data.sales;
  const udhaar = data.udhaar;

  $("kpiPendingUdhaar").textContent = currency(udhaar.pending_amount);
  $("kpiUdhaarCustCount").textContent = `${udhaar.pending_customers} customer(s)`;

  const alertTotal =
    Number(inv.low_stock_count || 0) +
    Number(inv.out_of_stock_count || 0) +
    Number(inv.expiring_soon_count || 0) +
    Number(inv.expired_count || 0);
  $("kpiStockExpiryTotal").textContent = alertTotal;
  $("kpiExpiredBadge").textContent = `${inv.expired_count} expired`;
  $("kpiStockExpirySub").textContent = `${Number(inv.low_stock_count) + Number(inv.out_of_stock_count)} low/out stock · ${inv.expiring_soon_count} near expiry`;

  $("kpiTodayCollection").textContent = currency(sales.today_collection);
  $("kpiTodayBills").textContent = `${sales.today_bills} bill(s) today`;
  $("kpiCollectionBreakdown").textContent = `Cash ${currency(sales.today_cash)} · UPI ${currency(sales.today_upi)}`;

  $("dashExpiryList").innerHTML = data.expiry_alerts.length
    ? data.expiry_alerts
        .map(
          (m) => `
          <div class="alert-item">
            <div>
              <strong>${escapeHtml(m.name)}</strong>
              <div class="med-cell-sub">${escapeHtml(m.generic_name || "")} · Stock: ${m.stock}</div>
            </div>
            ${expiryBadgeHtml(m)}
          </div>
        `
        )
        .join("")
    : `<div class="muted">No expired or expiring medicines right now.</div>`;

  $("dashStockList").innerHTML = data.stock_alerts.length
    ? data.stock_alerts
        .map(
          (m) => `
          <div class="alert-item">
            <div>
              <strong>${escapeHtml(m.name)}</strong>
              <div class="med-cell-sub">Min alert: ${m.min_stock} · Rack: ${escapeHtml(m.rack_location || "—")}</div>
            </div>
            ${stockBadgeHtml(m)}
          </div>
        `
        )
        .join("")
    : `<div class="muted">All medicines are comfortably stocked.</div>`;
}

async function saveLocalBackupSnapshot() {
  try {
    const res = await apiFetch("/api/backup/local", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    showToast(`Backup saved: ${res.filename}`, "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

/* ---------------- Keyboard-First Billing Counter ---------------- */
async function loadCustomerSuggestions() {
  if (!hasAnyPerm(["can_bill", "can_view_reports"])) return;
  try {
    const res = await apiFetch("/api/customers");
    state.customers = res.items || [];
    $("customerSuggestions").innerHTML = state.customers
      .map((c) => `<option value="${escapeHtml(c.name)}">${escapeHtml(c.phone || "No phone")}</option>`)
      .join("");
  } catch {
    // ignore
  }
}

async function loadPosMedicines() {
  if (!hasPerm("can_bill")) return;
  const q = $("posSearchInput").value.trim();
  const params = new URLSearchParams({
    search: q,
    status: state.posFilter,
    sort: "name",
    limit: "100",
  });
  const data = await apiFetch(`/api/medicines?${params}`);
  state.posMedicines = data.items;
  state.posHighlightIdx = findFirstSelectableIndex();
  renderPosResults();
  checkEmptyShelfBanner(data.total, q);
}

function findFirstSelectableIndex() {
  const idx = state.posMedicines.findIndex((m) => m.expiry_status !== "expired" && m.stock > 0);
  return idx >= 0 ? idx : 0;
}

async function checkEmptyShelfBanner(currentCount, query) {
  if (query || state.posFilter !== "sellable") return;
  if (currentCount > 0) {
    $("emptyBanner").classList.add("hidden");
    return;
  }
  const all = await apiFetch("/api/medicines?limit=1");
  $("emptyBanner").classList.toggle("hidden", all.total > 0);
}

function renderPosResults() {
  const list = $("posSearchResults");
  if (!state.posMedicines.length) {
    list.innerHTML = `<div class="muted" style="padding:10px 4px;">No matching medicines found. Try switching to "Show All" or add a medicine.</div>`;
    return;
  }

  list.innerHTML = state.posMedicines
    .map((m, idx) => {
      const blocked = m.expiry_status === "expired" || m.stock <= 0;
      const highlighted = idx === state.posHighlightIdx ? "highlighted" : "";
      const warningBadges = [];
      if (m.stock <= 0 || m.stock <= m.min_stock) warningBadges.push(stockBadgeHtml(m));
      else warningBadges.push(`<span class="badge badge-blue">Qty: ${m.stock}</span>`);

      if (m.expiry_status === "expired" || m.expiry_status === "expiring_soon") {
        warningBadges.push(expiryBadgeHtml(m));
      } else {
        warningBadges.push(`<span class="badge badge-gray">Exp ${escapeHtml(m.expiry_date)}</span>`);
      }
      if (m.rack_location) {
        warningBadges.push(`<span class="badge badge-gray">Rack ${escapeHtml(m.rack_location)}</span>`);
      }

      return `
        <button type="button" class="search-result-row ${blocked ? "disabled" : ""} ${highlighted}" data-add-cart="${m.id}" data-idx="${idx}" ${blocked ? "disabled" : ""}>
          <div class="sr-main">
            <div class="sr-name">${escapeHtml(m.name)}</div>
            <div class="sr-sub">${escapeHtml(m.generic_name || "Generic not specified")}</div>
            <div class="sr-badges">${warningBadges.join("")}</div>
          </div>
          <div class="sr-price num">${currencyPaise(m.rate_paise)}</div>
        </button>
      `;
    })
    .join("");

  const activeEl = list.querySelector(".search-result-row.highlighted");
  if (activeEl) {
    activeEl.scrollIntoView({ block: "nearest" });
  }
}

function moveSearchHighlight(delta) {
  if (!state.posMedicines.length) return;
  const total = state.posMedicines.length;
  let next = state.posHighlightIdx;
  for (let step = 0; step < total; step++) {
    next = (next + delta + total) % total;
    const cand = state.posMedicines[next];
    if (cand.expiry_status !== "expired" && cand.stock > 0) {
      state.posHighlightIdx = next;
      renderPosResults();
      return;
    }
  }
}

function addToCart(medId) {
  const med = state.posMedicines.find((m) => m.id === medId);
  if (!med) return;
  if (med.expiry_status === "expired") {
    showToast(`Blocked: ${med.name} expired on ${med.expiry_date}`, "error");
    return;
  }
  if (med.stock <= 0) {
    showToast(`${med.name} is out of stock`, "error");
    return;
  }

  const existing = state.cart.find((c) => c.medicine_id === medId);
  if (existing) {
    if (existing.qty + 1 > med.stock) {
      showToast(`Only ${med.stock} units available in stock`, "error");
      return;
    }
    existing.qty += 1;
  } else {
    state.cart.push({
      medicine_id: med.id,
      name: med.name,
      generic_name: med.generic_name,
      batch_no: med.batch_no,
      expiry_date: med.expiry_date,
      expiry_status: med.expiry_status,
      days_to_expiry: med.days_to_expiry,
      stock_status: med.stock_status,
      min_stock: med.min_stock,
      rate_paise: Number(med.rate_paise || toPaise(med.rate)),
      gst_percent: Number(med.gst_percent || 0),
      max_stock: Number(med.stock),
      qty: 1,
    });
  }
  renderCart();

  // Clear searched text immediately so counter staff can type the next medicine cleanly
  const searchInput = $("posSearchInput");
  if (searchInput.value) {
    searchInput.value = "";
    loadPosMedicines();
  }
  searchInput.focus();
}

function updateCartItem(medId, nextQty, nextRatePaise = null) {
  const item = state.cart.find((c) => c.medicine_id === medId);
  if (!item) return;

  if (nextQty !== null) {
    const qty = Number(nextQty);
    if (!Number.isFinite(qty) || qty <= 0) {
      state.cart = state.cart.filter((c) => c.medicine_id !== medId);
      renderCart();
      return;
    }
    if (qty > item.max_stock) {
      showToast(`Max available stock for ${item.name} is ${item.max_stock}`, "error");
      item.qty = item.max_stock;
    } else {
      item.qty = Math.floor(qty);
    }
  }

  if (nextRatePaise !== null) {
    item.rate_paise = Math.max(0, Math.round(nextRatePaise));
  }
  renderCart();
}

function calculateCartTotals() {
  const discountPct = Math.max(0, Math.min(100, Number($("billDiscountPct").value || 0)));
  const taxInclusive = $("billTaxInclusive").checked;
  const subtotalPaise = state.cart.reduce((acc, it) => acc + it.rate_paise * it.qty, 0);
  const discountPaise = Math.round(subtotalPaise * (discountPct / 100));
  const factor = 1 - discountPct / 100;

  let taxFloat = 0;
  for (const it of state.cart) {
    const net = it.rate_paise * it.qty * factor;
    if (it.gst_percent > 0) {
      taxFloat += taxInclusive
        ? net - net / (1 + it.gst_percent / 100)
        : net * (it.gst_percent / 100);
    }
  }
  const taxPaise = Math.round(taxFloat);
  const grandTotalPaise = taxInclusive
    ? Math.max(0, subtotalPaise - discountPaise)
    : Math.max(0, subtotalPaise - discountPaise + taxPaise);

  return { subtotalPaise, discountPaise, taxPaise, grandTotalPaise, taxInclusive };
}

function renderCart() {
  const body = $("cartTableBody");
  const totalUnits = state.cart.reduce((s, i) => s + i.qty, 0);
  $("cartItemCountLabel").textContent = `${state.cart.length} item(s) · ${totalUnits} unit(s)`;
  $("generateBillBtn").disabled = state.cart.length === 0;

  if (!state.cart.length) {
    body.innerHTML = `<tr><td colspan="6" class="muted" style="text-align:center;padding:22px;">Search above (<kbd>/</kbd> or <kbd>F2</kbd>) and press <kbd>Enter</kbd> or click a medicine to start billing.</td></tr>`;
  } else {
    body.innerHTML = state.cart
      .map((it, idx) => {
        const inlineBadges = [];
        if (it.max_stock <= it.min_stock) {
          inlineBadges.push(`<span class="badge badge-amber">Low Stock (${it.max_stock})</span>`);
        }
        if (it.expiry_status === "expiring_soon") {
          inlineBadges.push(`<span class="badge badge-amber">Near Exp (${it.days_to_expiry}d)</span>`);
        }
        return `
          <tr>
            <td class="num muted">${idx + 1}</td>
            <td>
              <div class="med-cell-title">${escapeHtml(it.name)}</div>
              <div class="sr-badges" style="margin-top:2px;">
                <span class="med-cell-sub">${escapeHtml(it.generic_name || "—")}</span>
                ${inlineBadges.join("")}
              </div>
            </td>
            <td class="num">
              <input type="number" class="input inline-num-input" min="1" max="${it.max_stock}" step="1" value="${it.qty}" data-cart-qty="${it.medicine_id}" />
            </td>
            <td class="num">
              <input type="number" class="input inline-num-input" min="0" step="0.01" value="${fromPaise(it.rate_paise)}" data-cart-rate="${it.medicine_id}" />
            </td>
            <td class="num"><strong>${currencyPaise(it.rate_paise * it.qty)}</strong></td>
            <td>
              <button type="button" class="btn btn-ghost btn-sm text-red" data-cart-remove="${it.medicine_id}" title="Remove">&times;</button>
            </td>
          </tr>
        `;
      })
      .join("");
  }

  const t = calculateCartTotals();
  $("cartSubtotal").textContent = currencyPaise(t.subtotalPaise);
  $("cartDiscount").textContent = `-${currencyPaise(t.discountPaise)}`;
  $("cartTaxLabel").textContent = t.taxInclusive ? "GST (Incl)" : "GST (+)";
  $("cartTax").textContent = currencyPaise(t.taxPaise);
  $("cartGrandTotal").textContent = currencyPaise(t.grandTotalPaise);
}

function setPaymentMode(mode) {
  state.paymentMode = mode;
  document.querySelectorAll("[data-pay-mode]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.payMode === mode);
  });
  $("udhaarNameHint").textContent = mode === "UDHAAR" ? "(Required for Udhaar)" : "";
  if (mode === "UDHAAR" && !$("billCustomerName").value.trim()) {
    $("billCustomerName").focus();
  }
}

async function handleGenerateBill() {
  if (!state.cart.length) return;
  const custName = $("billCustomerName").value.trim();
  if (state.paymentMode === "UDHAAR" && (!custName || custName.toLowerCase() === "walk-in customer")) {
    showToast("Enter customer name for Udhaar credit bill", "error");
    $("billCustomerName").focus();
    return;
  }

  const btn = $("generateBillBtn");
  btn.disabled = true;
  try {
    const payload = {
      customer_name: custName || "Walk-in Customer",
      customer_phone: $("billCustomerPhone").value.trim(),
      doctor_name: $("billDoctorName").value.trim(),
      payment_mode: state.paymentMode,
      discount_percent: Number($("billDiscountPct").value || 0),
      tax_inclusive: $("billTaxInclusive").checked,
      items: state.cart.map((it) => ({
        medicine_id: it.medicine_id,
        qty: it.qty,
        rate_paise: it.rate_paise,
      })),
    };
    const bill = await apiFetch("/api/bills", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });

    state.cart = [];
    $("billCustomerName").value = "";
    $("billCustomerPhone").value = "";
    $("billDoctorName").value = "";
    $("billDiscountPct").value = "0";
    setPaymentMode("CASH");
    renderCart();
    loadPosMedicines();
    refreshUdhaarBadge();
    loadCustomerSuggestions();
    openReceiptModal(bill);
    showToast(`Bill ${bill.bill_no} saved (${bill.payment_mode})`, "success");
  } catch (err) {
    showToast(err.message, "error");
    btn.disabled = state.cart.length === 0;
  }
}

/* ---------------- Udhaar Ledger & 1-Click Payment Collection ---------------- */
async function refreshUdhaarBadge() {
  if (!hasAnyPerm(["can_bill", "can_view_reports"])) return;
  try {
    const data = await apiFetch("/api/udhaar?pending=1");
    const badge = $("railUdhaarCount");
    badge.textContent = data.pending_customers;
    badge.classList.toggle("hidden", data.pending_customers <= 0);
  } catch {
    // ignore
  }
}

async function loadUdhaarList() {
  const q = $("udhaarSearchInput").value.trim();
  const pendingOnly = $("udhaarShowAllCheck").checked ? "0" : "1";
  const data = await apiFetch(`/api/udhaar?search=${encodeURIComponent(q)}&pending=${pendingOnly}`);
  $("udhaarSummaryBadge").textContent = `Total Pending: ${currency(data.total_pending_amount)} (${data.pending_customers})`;

  const body = $("udhaarTableBody");
  const canCollect = hasPerm("can_bill");
  if (!data.items.length) {
    body.innerHTML = `<tr><td colspan="6" class="muted" style="text-align:center;padding:24px;">No Udhaar accounts match your filter.</td></tr>`;
    return;
  }

  body.innerHTML = data.items
    .map(
      (c) => `
      <tr>
        <td><strong>${escapeHtml(c.name)}</strong></td>
        <td>${escapeHtml(c.phone || "—")}</td>
        <td class="num">${c.pending_bills_count}</td>
        <td class="num">${escapeHtml((c.last_activity_at || c.updated_at || "").replace("T", " ").slice(0, 16))}</td>
        <td class="num">
          ${
            c.balance_paise > 0
              ? `<strong class="text-red">${currencyPaise(c.balance_paise)}</strong>`
              : `<span class="badge badge-green">Settled</span>`
          }
        </td>
        <td>
          <div class="row-actions">
            ${
              c.balance_paise > 0 && canCollect
                ? `<button type="button" class="btn btn-green btn-sm" data-collect-udhaar="${c.id}">Collect Payment</button>`
                : `<button type="button" class="btn btn-soft btn-sm" data-collect-udhaar="${c.id}">View Ledger</button>`
            }
          </div>
        </td>
      </tr>
    `
    )
    .join("");
}

async function openUdhaarCollectModal(customerId) {
  try {
    const ledger = await apiFetch(`/api/udhaar/${customerId}`);
    const cust = ledger.customer;
    $("udhaarCustId").value = String(cust.id);
    $("udhaarModalTitle").textContent = cust.balance_paise > 0 ? `Collect Udhaar — ${cust.name}` : `Udhaar Ledger — ${cust.name}`;
    $("udhaarCustomerSummary").innerHTML = `
      <strong>${escapeHtml(cust.name)} ${cust.phone ? `(${escapeHtml(cust.phone)})` : ""}</strong>
      <span>Pending Balance: <strong class="${cust.balance_paise > 0 ? "text-red" : "text-green"} num">${currencyPaise(cust.balance_paise)}</strong> · ${ledger.open_bills.length} open bill(s)</span>
    `;
    const payInput = $("udhaarPayAmount");
    payInput.value = cust.balance_paise > 0 ? fromPaise(cust.balance_paise) : "0.00";
    payInput.max = fromPaise(cust.balance_paise);
    payInput.disabled = cust.balance_paise <= 0;
    $("udhaarPayNotes").value = "";
    $("udhaarCollectForm").querySelector('button[type="submit"]').disabled = cust.balance_paise <= 0;

    $("udhaarLedgerHistory").innerHTML = ledger.transactions.length
      ? ledger.transactions
          .map(
            (tx) => `
            <div class="audit-item">
              <div>
                <span class="badge ${tx.tx_type === "PAYMENT" ? "badge-green" : tx.tx_type === "DEBIT" ? "badge-amber" : "badge-gray"}">${escapeHtml(tx.tx_type)}</span>
                <strong>${tx.bill_no ? escapeHtml(tx.bill_no) : escapeHtml(tx.payment_mode)}</strong>
                <span class="muted">${escapeHtml(tx.notes)}</span>
              </div>
              <strong class="num ${tx.tx_type === "PAYMENT" ? "text-green" : ""}">${currencyPaise(tx.amount_paise)}</strong>
            </div>
          `
          )
          .join("")
      : `<div class="muted">No ledger history yet.</div>`;

    $("udhaarCollectModal").showModal();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function handleCollectUdhaarSubmit(ev) {
  ev.preventDefault();
  const customerId = Number($("udhaarCustId").value);
  const payload = {
    amount: $("udhaarPayAmount").value,
    payment_mode: $("udhaarPayMode").value,
    notes: $("udhaarPayNotes").value.trim(),
  };
  try {
    await apiFetch(`/api/udhaar/${customerId}/collect`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    $("udhaarCollectModal").close();
    showToast("Udhaar payment collected", "success");
    loadUdhaarList();
    refreshUdhaarBadge();
  } catch (err) {
    showToast(err.message, "error");
  }
}

/* ---------------- Inventory CRUD & Substitutes ---------------- */
async function loadInventory() {
  const params = new URLSearchParams({
    search: $("invSearchInput").value.trim(),
    status: $("invStatusFilter").value,
    category: $("invCategoryFilter").value,
    sort: $("invSortSelect").value,
    limit: "500",
  });
  const data = await apiFetch(`/api/medicines?${params}`);
  state.invMedicines = data.items;
  $("invCountLabel").textContent = `Showing ${data.items.length} of ${data.total} medicine(s)`;
  renderInventoryTable();
}

function renderInventoryTable() {
  const body = $("invTableBody");
  const canEdit = hasPerm("can_manage_inventory");
  if (!state.invMedicines.length) {
    body.innerHTML = `<tr><td colspan="8" class="muted" style="text-align:center;padding:24px;">No medicines match the selected filter.</td></tr>`;
    return;
  }
  body.innerHTML = state.invMedicines
    .map(
      (m) => `
      <tr>
        <td>
          <div class="med-cell-title">${escapeHtml(m.name)}</div>
          <div class="med-cell-sub">${escapeHtml(m.manufacturer || "—")}</div>
        </td>
        <td>
          <div>${escapeHtml(m.generic_name || "—")}</div>
          ${m.generic_name ? `<button type="button" class="btn btn-ghost btn-sm" style="padding:2px 6px;font-size:11.5px;color:var(--blue-600);" data-alt-med="${m.id}">Find Same Generic</button>` : ""}
        </td>
        <td>
          <span class="badge badge-gray">${escapeHtml(m.category)}</span>
          <div class="med-cell-sub">${m.batch_no ? `Batch: ${escapeHtml(m.batch_no)}` : "No batch"}</div>
        </td>
        <td class="num">
          <strong>${currencyPaise(m.rate_paise)}</strong>
          <div class="med-cell-sub">GST ${m.gst_percent}%</div>
        </td>
        <td class="num">${stockBadgeHtml(m)}</td>
        <td>${expiryBadgeHtml(m)}</td>
        <td>${escapeHtml(m.rack_location || "—")}</td>
        <td>
          ${
            canEdit
              ? `<div class="row-actions">
                  <button type="button" class="btn btn-soft btn-sm" data-edit-med="${m.id}">Edit</button>
                  <button type="button" class="btn btn-danger-soft btn-sm" data-del-med="${m.id}">Delete</button>
                </div>`
              : `<span class="badge badge-gray">Read-only</span>`
          }
        </td>
      </tr>
    `
    )
    .join("");
}

function openMedicineModal(med = null) {
  const modal = $("medicineModal");
  const form = $("medicineForm");
  form.reset();
  form.elements.id.value = med ? med.id : "";
  $("medModalTitle").textContent = med ? `Edit ${med.name}` : "Add Medicine Tablet";
  if (med) {
    Object.entries(med).forEach(([k, v]) => {
      if (form.elements[k]) form.elements[k].value = v ?? "";
    });
  } else {
    form.elements.gst_percent.value = "12";
    form.elements.min_stock.value = "10";
  }
  modal.showModal();
}

async function handleSaveMedicine(ev) {
  ev.preventDefault();
  const payload = Object.fromEntries(new FormData(ev.target).entries());
  const medId = payload.id;
  delete payload.id;

  try {
    if (medId) {
      await apiFetch(`/api/medicines/${medId}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      showToast("Medicine updated", "success");
    } else {
      await apiFetch("/api/medicines", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      showToast("Medicine added to shelf", "success");
    }
    $("medicineModal").close();
    loadInventory();
    loadPosMedicines();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function handleDeleteMedicine(medId) {
  const med = state.invMedicines.find((m) => m.id === medId);
  if (!med) return;
  if (!confirm(`Delete "${med.name}" from inventory?`)) return;
  try {
    await apiFetch(`/api/medicines/${medId}`, { method: "DELETE" });
    showToast(`Deleted ${med.name}`, "success");
    loadInventory();
    loadPosMedicines();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function openAlternativesModal(medId) {
  try {
    const data = await apiFetch(`/api/medicines/${medId}/alternatives`);
    const body = $("alternativesBody");
    const target = data.target;
    let html = `
      <div class="tip-box">
        <strong>Selected: ${escapeHtml(target.name)} (${currency(target.rate)})</strong>
        <span>Generic / Salt: <b>${escapeHtml(target.generic_name || "N/A")}</b></span>
      </div>
    `;
    if (!data.alternatives.length) {
      html += `<p class="muted">No other brands in stock share this exact generic name.</p>`;
    } else {
      html += data.alternatives
        .map(
          (alt) => `
          <div class="alert-item">
            <div>
              <strong>${escapeHtml(alt.name)}</strong>
              <div class="med-cell-sub">${escapeHtml(alt.manufacturer || "")} · Rack ${escapeHtml(alt.rack_location || "—")}</div>
            </div>
            <div style="text-align:right;">
              <strong class="num">${currency(alt.rate)}</strong>
              <div style="margin-top:4px;display:flex;gap:4px;justify-content:flex-end;">
                ${stockBadgeHtml(alt)}
                ${expiryBadgeHtml(alt)}
              </div>
            </div>
          </div>
        `
        )
        .join("");
    }
    body.innerHTML = html;
    $("alternativesModal").showModal();
  } catch (err) {
    showToast(err.message, "error");
  }
}

/* ---------------- CSV Import ---------------- */
async function handleCsvFile(file) {
  if (!file) return;
  const fd = new FormData();
  fd.append("file", file);
  try {
    const preview = await apiFetch("/api/medicines/import/preview", {
      method: "POST",
      body: fd,
    });
    state.csvPreviewRows = preview.valid_rows || [];
    $("csvPreviewCard").classList.remove("hidden");
    $("csvPreviewSummary").textContent = `Parsed ${preview.total_rows} row(s): ${preview.valid_count} valid, ${preview.error_count} error(s).`;

    $("csvColumnBadges").innerHTML = Object.entries(preview.detected_columns)
      .map(([canon, orig]) => `<span class="badge badge-blue">${escapeHtml(canon)} &larr; ${escapeHtml(orig)}</span>`)
      .join("");

    const errBox = $("csvErrorsBox");
    if (preview.error_count > 0) {
      errBox.classList.remove("hidden");
      errBox.innerHTML =
        `<strong>Skipped ${preview.error_count} invalid row(s):</strong><br>` +
        preview.errors
          .slice(0, 8)
          .map((e) => `Row ${e.row} (${escapeHtml(e.name || "unnamed")}): ${escapeHtml(e.error)}`)
          .join("<br>");
    } else {
      errBox.classList.add("hidden");
    }

    $("csvPreviewBody").innerHTML = state.csvPreviewRows
      .slice(0, 100)
      .map(
        (r) => `
        <tr>
          <td><strong>${escapeHtml(r.name)}</strong></td>
          <td>${escapeHtml(r.generic_name || "—")}</td>
          <td>${escapeHtml(r.batch_no || "—")}</td>
          <td class="num">${currency(r.rate)}</td>
          <td class="num">${r.stock}</td>
          <td>${escapeHtml(r.expiry_date)}</td>
          <td>${escapeHtml(r.rack_location || "—")}</td>
        </tr>
      `
      )
      .join("");

    $("csvCommitBtn").disabled = state.csvPreviewRows.length === 0;
    showToast(`CSV parsed: ${preview.valid_count} ready to import`, "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function handleCommitCsv() {
  if (!state.csvPreviewRows.length) return;
  const btn = $("csvCommitBtn");
  btn.disabled = true;
  try {
    const res = await apiFetch("/api/medicines/import/commit", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        rows: state.csvPreviewRows,
        mode: $("csvImportMode").value,
      }),
    });
    showToast(`Imported: ${res.inserted} added, ${res.updated} updated`, "success");
    state.csvPreviewRows = [];
    $("csvPreviewCard").classList.add("hidden");
    $("csvFileInput").value = "";
    loadPosMedicines();
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    btn.disabled = false;
  }
}

/* ---------------- Bill History & Receipt ---------------- */
async function loadBillsHistory() {
  const q = $("billSearchInput").value.trim();
  const data = await apiFetch(`/api/bills?search=${encodeURIComponent(q)}&limit=100`);
  $("billHistoryCount").textContent = `${data.total} bill(s)`;
  const canVoid = hasPerm("can_void_bills");
  const body = $("billHistoryBody");
  if (!data.items.length) {
    body.innerHTML = `<tr><td colspan="9" class="muted" style="text-align:center;padding:24px;">No bills recorded yet.</td></tr>`;
    return;
  }
  body.innerHTML = data.items
    .map(
      (b) => `
      <tr>
        <td><strong>${escapeHtml(b.bill_no)}</strong></td>
        <td class="num">${escapeHtml(b.created_at.replace("T", " ").slice(0, 16))}</td>
        <td>
          <strong>${escapeHtml(b.customer_name)}</strong>
          ${b.customer_phone ? `<div class="med-cell-sub">${escapeHtml(b.customer_phone)}</div>` : ""}
        </td>
        <td>${escapeHtml(b.created_by_username || b.doctor_name || "—")}</td>
        <td>
          <span class="badge ${b.payment_mode === "UDHAAR" ? "badge-amber" : b.payment_mode === "UPI" ? "badge-blue" : "badge-green"}">${escapeHtml(b.payment_mode)}</span>
          ${b.balance_paise > 0 ? `<div class="med-cell-sub text-red">Due: ${currencyPaise(b.balance_paise)}</div>` : ""}
        </td>
        <td class="num">${b.item_units}</td>
        <td class="num"><strong>${currencyPaise(b.total_paise)}</strong></td>
        <td>
          ${b.status === "VOID" ? `<span class="badge badge-red">VOID</span>` : `<span class="badge badge-green">PAID</span>`}
        </td>
        <td>
          <div class="row-actions">
            <button type="button" class="btn btn-soft btn-sm" data-view-bill="${b.id}">Receipt</button>
            ${b.status === "PAID" && canVoid ? `<button type="button" class="btn btn-danger-soft btn-sm" data-void-bill="${b.id}">Void</button>` : ""}
          </div>
        </td>
      </tr>
    `
    )
    .join("");
}

function openReceiptModal(bill) {
  const s = state.settings;
  const created = (bill.created_at || "").replace("T", " ").slice(0, 16);
  const rowsHtml = (bill.items || [])
    .map(
      (it, idx) => `
      <tr>
        <td>${idx + 1}</td>
        <td>
          <strong>${escapeHtml(it.medicine_name)}</strong>
          ${it.generic_name ? `<div class="med-cell-sub">${escapeHtml(it.generic_name)}</div>` : ""}
        </td>
        <td>${escapeHtml(it.batch_no || "—")}<div class="med-cell-sub">${escapeHtml(it.expiry_date || "")}</div></td>
        <td class="num">${it.qty}</td>
        <td class="num">${currencyPaise(it.rate_paise)}</td>
        <td class="num"><strong>${currencyPaise(it.line_total_paise)}</strong></td>
      </tr>
    `
    )
    .join("");

  $("receiptContent").innerHTML = `
    <div class="receipt-header">
      <h4>${escapeHtml(s.shop_name || "MediBook Pharmacy")}</h4>
      ${s.shop_address ? `<p>${escapeHtml(s.shop_address)}</p>` : ""}
      <p>
        ${s.shop_phone ? `Ph: ${escapeHtml(s.shop_phone)}` : ""}
        ${s.license_no ? ` · DL: ${escapeHtml(s.license_no)}` : ""}
        ${s.gstin ? ` · GSTIN: ${escapeHtml(s.gstin)}` : ""}
      </p>
    </div>

    <div class="receipt-meta">
      <div><strong>Bill No:</strong> ${escapeHtml(bill.bill_no)}</div>
      <div><strong>Date:</strong> ${escapeHtml(created)}</div>
      <div><strong>Patient:</strong> ${escapeHtml(bill.customer_name)}</div>
      <div><strong>Payment:</strong> ${escapeHtml(bill.payment_mode)} (${escapeHtml(bill.status)})</div>
      ${bill.customer_phone ? `<div><strong>Phone:</strong> ${escapeHtml(bill.customer_phone)}</div>` : ""}
      ${bill.doctor_name ? `<div><strong>Doctor:</strong> ${escapeHtml(bill.doctor_name)}</div>` : ""}
      ${bill.created_by_username ? `<div><strong>Billed By:</strong> ${escapeHtml(bill.created_by_username)}</div>` : ""}
    </div>

    <table class="receipt-table">
      <thead>
        <tr>
          <th>#</th>
          <th>Medicine</th>
          <th>Batch / Exp</th>
          <th class="num">Qty</th>
          <th class="num">Rate</th>
          <th class="num">Amount</th>
        </tr>
      </thead>
      <tbody>${rowsHtml}</tbody>
    </table>

    <div class="receipt-totals">
      <div class="row"><span>Subtotal</span><span class="num">${currencyPaise(bill.subtotal_paise)}</span></div>
      ${bill.discount_paise > 0 ? `<div class="row"><span>Discount (${bill.discount_percent}%)</span><span class="num">-${currencyPaise(bill.discount_paise)}</span></div>` : ""}
      <div class="row"><span>${bill.tax_inclusive ? "GST (Included)" : "GST Added"}</span><span class="num">${currencyPaise(bill.tax_paise)}</span></div>
      <div class="row grand"><span>Net Payable</span><span class="num">${currencyPaise(bill.total_paise)}</span></div>
      ${bill.balance_paise > 0 ? `<div class="row text-red"><span>Udhaar Balance Due</span><strong class="num">${currencyPaise(bill.balance_paise)}</strong></div>` : ""}
    </div>

    <div class="receipt-footer">
      Get well soon! · Generated offline by MediBook
    </div>
  `;
  $("receiptModal").showModal();
}

/* ---------------- App Users, Realtime View & Privilege Designer ---------------- */
async function loadUsersPage() {
  if (!hasPerm("can_manage_users")) return;
  state.usersData = await apiFetch("/api/users");
  renderUsersTable();
  renderAuditLogs();
  if (!state.selectedUserId) {
    applyRolePreset($("designerRole").value);
  }
}

function renderUsersTable() {
  const users = state.usersData.users || [];
  const onlineCount = users.filter((u) => u.is_online).length;
  $("onlineUsersBadge").textContent = `${onlineCount} Online`;

  $("usersTableBody").innerHTML = users
    .map((u) => {
      const privPills = Object.entries(u.permissions || {})
        .filter(([, allowed]) => Boolean(allowed))
        .map(([k]) => `<span class="badge badge-blue">${escapeHtml(PERM_LABELS[k] || k)}</span>`)
        .join(" ");

      const statusBadge = !u.is_active
        ? `<span class="badge badge-red">Suspended</span>`
        : u.is_online
        ? `<span class="badge badge-green">Online (${u.active_sessions})</span>`
        : `<span class="badge badge-gray">Offline</span>`;

      const selectedCls = state.selectedUserId === u.id ? "user-row-selected" : "";
      return `
        <tr class="user-row-selectable ${selectedCls}" data-select-user="${u.id}">
          <td>
            <div class="med-cell-title">${escapeHtml(u.full_name)}</div>
            <div class="med-cell-sub">@${escapeHtml(u.username)}</div>
          </td>
          <td><span class="badge badge-blue">${escapeHtml(u.role.toUpperCase())}</span></td>
          <td>${statusBadge}</td>
          <td><div style="display:flex;flex-wrap:wrap;gap:4px;">${privPills || `<span class="muted">No privileges</span>`}</div></td>
          <td>
            <div class="row-actions">
              <button type="button" class="btn btn-soft btn-sm" data-select-user="${u.id}">Edit</button>
              ${u.active_sessions > 0 && u.id !== state.currentUser.id ? `<button type="button" class="btn btn-danger-soft btn-sm" data-revoke-user="${u.id}">Sign Out</button>` : ""}
            </div>
          </td>
        </tr>
      `;
    })
    .join("");
}

function renderAuditLogs() {
  const logs = state.usersData.audit_logs || [];
  $("auditLogList").innerHTML = logs.length
    ? logs
        .map(
          (l) => `
          <div class="audit-item">
            <div>
              <strong>${escapeHtml(l.actor_username || "system")}</strong>
              <span class="badge badge-blue" style="margin:0 4px;">${escapeHtml(l.action)}</span>
              <span>${escapeHtml(l.target)}</span>
              ${l.details ? `<span class="muted">· ${escapeHtml(l.details)}</span>` : ""}
            </div>
            <span class="muted num">${escapeHtml((l.created_at || "").replace("T", " ").slice(0, 16))}</span>
          </div>
        `
        )
        .join("")
    : `<div class="muted">No activity recorded yet.</div>`;
}

function resetUserDesigner() {
  state.selectedUserId = null;
  $("designerUserId").value = "";
  $("designerFullName").value = "";
  $("designerUsername").value = "";
  $("designerUsername").disabled = false;
  $("designerPassword").value = "";
  $("designerPassword").required = true;
  $("designerPasswordLabel").textContent = "Password / PIN *";
  $("designerRole").value = "biller";
  $("designerActive").value = "true";
  $("designerTitle").textContent = "Design New User";
  $("designerSubtitle").textContent = "Assign role presets or customize granular privileges";
  applyRolePreset("biller");
  renderUsersTable();
}

function selectUserForDesigner(userId) {
  const user = (state.usersData.users || []).find((u) => u.id === userId);
  if (!user) return;
  state.selectedUserId = user.id;
  $("designerUserId").value = String(user.id);
  $("designerFullName").value = user.full_name;
  $("designerUsername").value = user.username;
  $("designerUsername").disabled = true;
  $("designerPassword").value = "";
  $("designerPassword").required = false;
  $("designerPasswordLabel").textContent = "Reset Password (optional)";
  $("designerRole").value = user.role;
  $("designerActive").value = user.is_active ? "true" : "false";
  $("designerTitle").textContent = `Edit @${user.username}`;
  $("designerSubtitle").textContent = "Changes apply in real time to active sessions";

  setDesignerPermCheckboxes(user.permissions || {}, user.role === "admin");
  renderUsersTable();
}

function applyRolePreset(role) {
  const presets = state.usersData.role_presets || {};
  const preset = presets[role] || {};
  setDesignerPermCheckboxes(preset, role === "admin");
}

function setDesignerPermCheckboxes(perms, lockAllAdmin = false) {
  document.querySelectorAll("#designerPrivList input[data-perm-key]").forEach((cb) => {
    const k = cb.dataset.permKey;
    cb.checked = lockAllAdmin ? true : Boolean(perms[k]);
    cb.disabled = lockAllAdmin;
  });
  renderAccessPreview();
}

function getDesignerPermissions() {
  const out = {};
  document.querySelectorAll("#designerPrivList input[data-perm-key]").forEach((cb) => {
    out[cb.dataset.permKey] = cb.checked;
  });
  return out;
}

function renderAccessPreview() {
  const perms = getDesignerPermissions();
  $("designerAccessPreview").innerHTML = Object.entries(perms)
    .map(([k, on]) =>
      on
        ? `<span class="badge badge-green">&#10003; ${escapeHtml(PERM_LABELS[k] || k)}</span>`
        : `<span class="badge badge-gray">&times; ${escapeHtml(PERM_LABELS[k] || k)}</span>`
    )
    .join("");
}

async function handleSaveUser(ev) {
  ev.preventDefault();
  const userId = $("designerUserId").value;
  const payload = {
    full_name: $("designerFullName").value.trim(),
    role: $("designerRole").value,
    is_active: $("designerActive").value === "true",
    permissions: getDesignerPermissions(),
  };
  const pw = $("designerPassword").value;
  if (pw) payload.password = pw;

  try {
    if (userId) {
      await apiFetch(`/api/users/${userId}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      showToast("User privileges updated in real time", "success");
    } else {
      payload.username = $("designerUsername").value.trim();
      payload.password = pw;
      await apiFetch("/api/users", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      showToast(`Created user @${payload.username}`, "success");
    }
    resetUserDesigner();
    await loadUsersPage();
  } catch (err) {
    showToast(err.message, "error");
  }
}

/* ---------------- Event Wiring ---------------- */
function bindEvents() {
  $("setupForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const payload = Object.fromEntries(new FormData(ev.target).entries());
    try {
      const res = await apiFetch("/api/auth/setup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      showToast(`Admin @${res.user.username} created`, "success");
      await enterAuthenticatedApp(res.user);
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  $("loginForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const payload = Object.fromEntries(new FormData(ev.target).entries());
    try {
      const res = await apiFetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      ev.target.reset();
      showToast(`Signed in as ${res.user.full_name}`, "success");
      await enterAuthenticatedApp(res.user);
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  $("logoutBtn").addEventListener("click", async () => {
    try {
      await apiFetch("/api/auth/logout", { method: "POST" });
    } catch {
      // ignore
    }
    state.cart = [];
    showAuthGate(false);
  });

  document.querySelectorAll(".rail-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  $("brandHomeBtn").addEventListener("click", () => switchTab(getFirstPermittedTab()));

  // Home 4 card actions & Backup
  $("homeNewBillCard").addEventListener("click", () => switchTab("billing"));
  $("homeUdhaarCard").addEventListener("click", () => switchTab("udhaar"));
  $("homeAlertsCard").addEventListener("click", () => {
    $("invStatusFilter").value = "low_stock";
    switchTab("medicines");
  });
  $("localFolderBackupBtn").addEventListener("click", saveLocalBackupSnapshot);
  $("railBackupBtn").addEventListener("click", () => {
    window.location.href = "/api/backup/sqlite";
  });

  $("quickAddMedBtn").addEventListener("click", () => openMedicineModal());
  $("addMedicineBtn").addEventListener("click", () => openMedicineModal());
  $("goCsvBtn").addEventListener("click", () => switchTab("csv"));

  $("loadSampleBtn").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/medicines/seed", { method: "POST" });
      showToast(`Loaded ${res.total_processed} sample medicines`, "success");
      loadPosMedicines();
      loadInventory();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Keyboard-First POS Search
  const posInput = $("posSearchInput");
  posInput.addEventListener("input", debounce(loadPosMedicines, 100));
  posInput.addEventListener("keydown", (ev) => {
    if (ev.key === "ArrowDown") {
      ev.preventDefault();
      moveSearchHighlight(1);
    } else if (ev.key === "ArrowUp") {
      ev.preventDefault();
      moveSearchHighlight(-1);
    } else if (ev.key === "Enter" && !ev.ctrlKey) {
      ev.preventDefault();
      const target = state.posMedicines[state.posHighlightIdx];
      if (target) addToCart(target.id);
    }
  });

  $("posFilterChips").addEventListener("click", (ev) => {
    const chip = ev.target.closest("[data-pos-filter]");
    if (!chip) return;
    state.posFilter = chip.dataset.posFilter;
    document.querySelectorAll("#posFilterChips .chip").forEach((c) => {
      c.classList.toggle("active", c === chip);
    });
    loadPosMedicines();
  });

  $("posSearchResults").addEventListener("click", (ev) => {
    const row = ev.target.closest("[data-add-cart]");
    if (row) addToCart(Number(row.dataset.addCart));
  });

  // Customer auto-fill phone when choosing known customer
  $("billCustomerName").addEventListener("change", () => {
    const val = $("billCustomerName").value.trim().toLowerCase();
    const match = state.customers.find((c) => c.name.toLowerCase() === val);
    if (match && match.phone && !$("billCustomerPhone").value.trim()) {
      $("billCustomerPhone").value = match.phone;
    }
  });

  // Single-mode Payment Buttons
  document.querySelectorAll("[data-pay-mode]").forEach((btn) => {
    btn.addEventListener("click", () => setPaymentMode(btn.dataset.payMode));
  });

  // Middle Bill Table Inline Edits (Qty & Rate)
  $("cartTableBody").addEventListener("change", (ev) => {
    const qtyInp = ev.target.closest("[data-cart-qty]");
    const rateInp = ev.target.closest("[data-cart-rate]");
    if (qtyInp) {
      updateCartItem(Number(qtyInp.dataset.cartQty), qtyInp.value, null);
    } else if (rateInp) {
      updateCartItem(Number(rateInp.dataset.cartRate), null, toPaise(rateInp.value));
    }
  });

  $("cartTableBody").addEventListener("click", (ev) => {
    const rem = ev.target.closest("[data-cart-remove]");
    if (rem) updateCartItem(Number(rem.dataset.cartRemove), 0);
  });

  $("clearCartBtn").addEventListener("click", () => {
    state.cart = [];
    renderCart();
  });
  $("billDiscountPct").addEventListener("input", renderCart);
  $("billTaxInclusive").addEventListener("change", renderCart);
  $("generateBillBtn").addEventListener("click", handleGenerateBill);

  // Udhaar Ledger
  $("udhaarSearchInput").addEventListener("input", debounce(loadUdhaarList, 130));
  $("udhaarShowAllCheck").addEventListener("change", loadUdhaarList);
  $("udhaarTableBody").addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-collect-udhaar]");
    if (btn) openUdhaarCollectModal(Number(btn.dataset.collectUdhaar));
  });
  $("udhaarCollectForm").addEventListener("submit", handleCollectUdhaarSubmit);

  // Inventory controls
  $("invSearchInput").addEventListener("input", debounce(loadInventory, 140));
  $("invStatusFilter").addEventListener("change", loadInventory);
  $("invCategoryFilter").addEventListener("change", loadInventory);
  $("invSortSelect").addEventListener("change", loadInventory);

  $("invTableBody").addEventListener("click", (ev) => {
    const editBtn = ev.target.closest("[data-edit-med]");
    const delBtn = ev.target.closest("[data-del-med]");
    const altBtn = ev.target.closest("[data-alt-med]");
    if (editBtn) {
      const med = state.invMedicines.find((m) => m.id === Number(editBtn.dataset.editMed));
      if (med) openMedicineModal(med);
    } else if (delBtn) {
      handleDeleteMedicine(Number(delBtn.dataset.delMed));
    } else if (altBtn) {
      openAlternativesModal(Number(altBtn.dataset.altMed));
    }
  });

  $("medicineForm").addEventListener("submit", handleSaveMedicine);

  // CSV Dropzone
  const dz = $("csvDropZone");
  const fi = $("csvFileInput");
  dz.addEventListener("click", () => fi.click());
  dz.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" || ev.key === " ") fi.click();
  });
  dz.addEventListener("dragover", (ev) => {
    ev.preventDefault();
    dz.classList.add("dragover");
  });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", (ev) => {
    ev.preventDefault();
    dz.classList.remove("dragover");
    const file = ev.dataTransfer.files?.[0];
    if (file) handleCsvFile(file);
  });
  fi.addEventListener("change", () => {
    if (fi.files?.[0]) handleCsvFile(fi.files[0]);
  });
  $("csvCommitBtn").addEventListener("click", handleCommitCsv);

  // Dashboard shortcuts
  $("viewAllExpiringBtn").addEventListener("click", () => {
    $("invStatusFilter").value = "expiring_soon";
    switchTab("medicines");
  });
  $("viewAllLowStockBtn").addEventListener("click", () => {
    $("invStatusFilter").value = "low_stock";
    switchTab("medicines");
  });

  // Bill History
  $("billSearchInput").addEventListener("input", debounce(loadBillsHistory, 150));
  $("billHistoryBody").addEventListener("click", async (ev) => {
    const viewBtn = ev.target.closest("[data-view-bill]");
    const voidBtn = ev.target.closest("[data-void-bill]");
    if (viewBtn) {
      try {
        const bill = await apiFetch(`/api/bills/${viewBtn.dataset.viewBill}`);
        openReceiptModal(bill);
      } catch (err) {
        showToast(err.message, "error");
      }
    } else if (voidBtn) {
      if (!confirm("Void this bill and restore stock back to inventory?")) return;
      try {
        await apiFetch(`/api/bills/${voidBtn.dataset.voidBill}/void`, { method: "POST" });
        showToast("Bill voided & stock restored", "success");
        loadBillsHistory();
        loadPosMedicines();
        refreshUdhaarBadge();
      } catch (err) {
        showToast(err.message, "error");
      }
    }
  });

  // Users & Privilege Designer
  $("newUserModeBtn").addEventListener("click", resetUserDesigner);
  $("resetDesignerBtn").addEventListener("click", resetUserDesigner);
  $("designerRole").addEventListener("change", (ev) => applyRolePreset(ev.target.value));
  $("designerPrivList").addEventListener("change", renderAccessPreview);
  $("userDesignerForm").addEventListener("submit", handleSaveUser);

  $("usersTableBody").addEventListener("click", async (ev) => {
    const revokeBtn = ev.target.closest("[data-revoke-user]");
    if (revokeBtn) {
      ev.stopPropagation();
      try {
        await apiFetch(`/api/users/${revokeBtn.dataset.revokeUser}/revoke-sessions`, {
          method: "POST",
        });
        showToast("User signed out remotely", "success");
        loadUsersPage();
      } catch (err) {
        showToast(err.message, "error");
      }
      return;
    }
    const row = ev.target.closest("[data-select-user]");
    if (row) {
      selectUserForDesigner(Number(row.dataset.selectUser));
    }
  });

  $("printReceiptBtn").addEventListener("click", () => window.print());
  $("settingsForm").addEventListener("submit", handleSaveSettings);

  document.querySelectorAll("[data-close-modal]").forEach((btn) => {
    btn.addEventListener("click", () => $(btn.dataset.closeModal).close());
  });

  // Global Keyboard Shortcuts: F2 or / -> Search; Ctrl+Enter -> Save & Print on Billing Counter
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "F2") {
      ev.preventDefault();
      if (state.activeTab !== "billing" && hasPerm("can_bill")) switchTab("billing");
      $("posSearchInput").focus();
      return;
    }
    if (ev.ctrlKey && ev.key === "Enter" && state.activeTab === "billing" && state.cart.length > 0) {
      ev.preventDefault();
      handleGenerateBill();
      return;
    }
    if (ev.key === "/" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) {
      ev.preventDefault();
      if (state.activeTab === "billing") $("posSearchInput").focus();
      if (state.activeTab === "medicines") $("invSearchInput").focus();
      if (state.activeTab === "udhaar") $("udhaarSearchInput").focus();
      if (state.activeTab === "history") $("billSearchInput").focus();
    }
  });
}

async function initApp() {
  bindEvents();
  setPaymentMode("CASH");
  renderCart();
  await checkInitialAuth();
}

initApp();
