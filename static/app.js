(function () {
  "use strict";

  const PAGE_SIZES = [10, 20, 50, 100];

  const state = {
    health: null,
    dashboard: null,
    refreshing: false,
    tables: {
      accounts: { page: 1, perPage: 10, total: 0, totalPages: 0 },
      downloads: { page: 1, perPage: 20, total: 0, totalPages: 0, status: "", q: "" },
      activities: { page: 1, perPage: 20, total: 0, totalPages: 0, status: "", q: "" }
    },
    seq: { accounts: 0, downloads: 0, activities: 0 },
    earnonSettings: null,
    earnonAccounts: [],
    earnonSettingsDirty: false,
    earnonStatusByDownload: {},
    earnonStatusSeq: 0,
    lastAccountsPayload: null,
    lastDownloadsPayload: null,
    modalStack: []
  };

  const el = (id) => document.getElementById(id);

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatNum(n) {
    const num = Number(n || 0);
    return Number.isFinite(num) ? num.toLocaleString() : "0";
  }

  function formatBytes(bytes) {
    const b = Number(bytes || 0);
    if (!b || !Number.isFinite(b)) return "—";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let idx = 0;
    let val = b;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx++;
    }
    return `${val.toFixed(val >= 10 || idx === 0 ? 0 : 1)} ${units[idx]}`;
  }

  function formatTime(value) {
    if (!value) return "—";
    try {
      const d = new Date(value);
      if (Number.isNaN(d.getTime())) return String(value);
      return d.toLocaleString(undefined, {
        month: "short",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit"
      });
    } catch (_) {
      return String(value);
    }
  }

  function relativeTime(value) {
    if (!value) return "Never";
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return formatTime(value);
    const diffSec = Math.max(0, (Date.now() - d.getTime()) / 1000);
    if (diffSec < 60) return "Just now";
    const mins = Math.floor(diffSec / 60);
    if (mins < 60) return `${mins}m ago`;
    const hrs = Math.floor(mins / 60);
    if (hrs < 24) return `${hrs}h ago`;
    const days = Math.floor(hrs / 24);
    return `${days}d ago`;
  }

  function setMsg(containerId, type, html) {
    const box = el(containerId);
    box.className = "msg show " + type;
    box.innerHTML = html;
  }

  function clearMsg(containerId) {
    const box = el(containerId);
    box.className = "msg";
    box.innerHTML = "";
  }

  let toastTimer = null;
  function toast(text, isError = false) {
    const t = el("toast");
    t.textContent = text;
    t.className = "toast show" + (isError ? " error" : "");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      t.className = "toast";
    }, 3500);
  }

  async function api(url, options = {}) {
    const opts = { ...options };
    if (opts.body && typeof opts.body === "object") {
      opts.headers = {
        "Content-Type": "application/json",
        ...(opts.headers || {})
      };
      opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(url, opts);
    const contentType = res.headers.get("content-type") || "";
    if (!contentType.includes("application/json")) {
      if (!res.ok) throw new Error(`Request failed (${res.status})`);
      return res;
    }
    const data = await res.json();
    if (!res.ok || data.success === false) {
      const err = new Error(data.error || `Request failed (${res.status})`);
      err.data = data;
      err.status = res.status;
      throw err;
    }
    return data;
  }

  function statusBadge(status) {
    const s = String(status || "queued").toLowerCase();
    let cls = "info";
    if (s === "downloaded" || s === "success" || s === "active") cls = "ok";
    else if (s === "failed" || s === "s3_failed" || s === "paused") cls = "err";
    else if (s === "queued" || s === "pending" || s === "started") cls = "warn";
    return `<span class="badge ${cls}">${escapeHtml(s)}</span>`;
  }

  function storageLabel() {
    if (!state.dashboard) return "—";
    if (state.dashboard.storage_mode === "s3") return "S3";
    return "Local";
  }

  function renderOverview(health, dash) {
    if (!dash) return;
    el("statAccounts").textContent = formatNum(dash.accounts?.total);
    el("statAccountsMeta").textContent = `${formatNum(dash.accounts?.active)} active`;

    el("statDownloads").textContent = formatNum(dash.downloads?.total);
    el("statDownloadsMeta").textContent =
      `${formatNum(dash.downloads?.successful)} successful · ${formatNum(dash.downloads?.failed)} failed · ${formatBytes(dash.downloads?.total_bytes)}`;

    el("statStorage").textContent = storageLabel();
    el("statStorageMeta").textContent = dash.bucket
      ? `${dash.storage_mode || "storage"} · ${dash.bucket}`
      : (dash.env || "development");

    el("statActivity").textContent = formatNum(dash.activities);
    el("statHealthMeta").textContent = health?.scheduler_running
      ? "Scheduler running"
      : "Scheduler stopped";

    const isProd = dash.env === "production" || dash.env === "prod";
    el("envLabel").textContent = `${dash.env || "development"} · ${storageLabel().toLowerCase()} storage`;
    el("envDot").className = "dot " + (isProd ? (dash.s3_enabled ? "ok" : "bad") : "warn");

    el("manualBehavior").textContent = isProd
      ? "In production, videos are uploaded to S3 (local copies deleted by default)."
      : "In development, videos are stored locally on this server.";

    el("footerMeta").textContent = `Env: ${dash.env || "development"} · Storage: ${storageLabel()}`;
  }

  // ---------------------------------------------------------
  // Pagination helpers
  // ---------------------------------------------------------

  function syncPageMeta(key, pagination, fallbackCount) {
    const s = state.tables[key];
    const total = Number(pagination?.total ?? fallbackCount) || 0;
    const perPage = Number(pagination?.per_page ?? s.perPage) || s.perPage;
    const totalPages = Number(pagination?.total_pages ?? (perPage ? Math.ceil(total / perPage) : 0)) || 0;
    s.total = total;
    s.perPage = perPage;
    s.totalPages = totalPages;
  }

  function getPageWindow(page, totalPages) {
    if (totalPages <= 7) {
      return Array.from({ length: totalPages }, (_, i) => i + 1);
    }
    const pages = new Set([1, totalPages, page - 1, page, page + 1]);
    if (page <= 4) {
      for (let i = 1; i <= 5; i++) pages.add(i);
    }
    if (page >= totalPages - 3) {
      for (let i = totalPages - 4; i <= totalPages; i++) pages.add(i);
    }
    const sorted = [...pages].filter((p) => p >= 1 && p <= totalPages).sort((a, b) => a - b);
    const out = [];
    let prev = 0;
    for (const p of sorted) {
      if (p - prev > 1) out.push("ellipsis");
      out.push(p);
      prev = p;
    }
    return out;
  }

  function renderPager(key) {
    const container = el(`${key}Pager`);
    if (!container) return;

    const s = state.tables[key];
    const total = s.total;
    const from = total > 0 ? (s.page - 1) * s.perPage + 1 : 0;
    const to = total > 0 ? Math.min(s.page * s.perPage, total) : 0;

    const sizeOptions = PAGE_SIZES.map((size) =>
      `<option value="${size}"${size === s.perPage ? " selected" : ""}>${size}</option>`
    ).join("");

    let pageButtonsHtml = "";
    if (total > 0 && s.totalPages > 0) {
      const items = getPageWindow(s.page, s.totalPages);
      pageButtonsHtml = items.map((item) => {
        if (item === "ellipsis") {
          return `<span class="page-ellipsis" aria-hidden="true">…</span>`;
        }
        const active = item === s.page;
        return `<button type="button" class="btn btn-small btn-ghost page-btn${active ? " active" : ""}" data-page-key="${key}" data-page-num="${item}"${active ? ' aria-current="page" aria-disabled="true"' : ` aria-label="Go to page ${item}"`}>${item}</button>`;
      }).join("");
    }

    const prevDisabled = s.page <= 1 || total === 0;
    const nextDisabled = !s.totalPages || s.page >= s.totalPages;

    container.innerHTML = `
      <div class="pager-info">
        Showing <strong>${formatNum(from)}–${formatNum(to)}</strong> of <strong>${formatNum(total)}</strong>
      </div>
      <div class="pager-controls">
        <label class="per-page-label">Per page
          <select class="select-page-size" data-per-page-key="${key}" aria-label="Items per page">${sizeOptions}</select>
        </label>
        <div class="pager-buttons">
          <button type="button" class="btn btn-small btn-ghost page-btn" data-page-key="${key}" data-page-nav="prev"${prevDisabled ? " disabled" : ""} aria-label="Previous page">Prev</button>
          ${pageButtonsHtml}
          <button type="button" class="btn btn-small btn-ghost page-btn" data-page-key="${key}" data-page-nav="next"${nextDisabled ? " disabled" : ""} aria-label="Next page">Next</button>
        </div>
      </div>`;
  }

  function setTableLoading(tableId, loading) {
    const table = el(tableId);
    if (table) table.classList.toggle("table-loading", loading);
  }

  function buildQuery(paramsObj) {
    const params = new URLSearchParams();
    Object.entries(paramsObj).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "") params.set(k, String(v));
    });
    const qs = params.toString();
    return qs ? `?${qs}` : "";
  }

  const TABLE_CONFIG = {
    accounts: {
      endpoint: "/accounts",
      listKey: "accounts",
      tableId: "accountsTable",
      render: renderAccounts,
      extraParams: () => ({})
    },
    downloads: {
      endpoint: "/downloads",
      listKey: "downloads",
      tableId: "downloadsTable",
      render: renderDownloads,
      extraParams: (s) => ({ status: s.status, q: s.q })
    },
    activities: {
      endpoint: "/activities",
      listKey: "activities",
      tableId: "activitiesTable",
      render: renderActivities,
      extraParams: (s) => ({ status: s.status, q: s.q })
    }
  };

  async function loadTable(key, { notifyError = false, retriesLeft = 1 } = {}) {
    const cfg = TABLE_CONFIG[key];
    const s = state.tables[key];
    const seq = ++state.seq[key];
    setTableLoading(cfg.tableId, true);

    const query = buildQuery({
      page: s.page,
      per_page: s.perPage,
      ...cfg.extraParams(s)
    });

    try {
      const payload = await api(cfg.endpoint + query);
      if (seq !== state.seq[key]) return undefined; // superseded by a newer request

      const items = payload[cfg.listKey] || [];
      syncPageMeta(key, payload.pagination, items.length);

      // If rows were removed and the current page went past the last page, step back once.
      if (!items.length && s.page > 1 && s.total > 0 && retriesLeft > 0) {
        s.page = Math.max(1, s.totalPages || 1);
        renderPager(key);
        return loadTable(key, { notifyError, retriesLeft: retriesLeft - 1 });
      }

      if (key === "accounts") state.lastAccountsPayload = payload;
      if (key === "downloads") state.lastDownloadsPayload = payload;
      cfg.render(payload);
      if (key === "downloads") {
        setTimeout(() => refreshEarnonStatuses(), 30);
      }
      renderPager(key);
      return true;
    } catch (err) {
      if (seq !== state.seq[key]) return undefined;
      if (notifyError) {
        toast(err.message || `Could not load ${key}.`, true);
      }
      return false;
    } finally {
      if (seq === state.seq[key]) setTableLoading(cfg.tableId, false);
    }
  }

  async function loadOverview() {
    try {
      const [healthRes, dashRes] = await Promise.all([
        fetch("/health"),
        fetch("/dashboard")
      ]);
      const health = await healthRes.json();
      const dash = await dashRes.json();
      if (!healthRes.ok || !dashRes.ok) {
        throw new Error(dash.error || health.error || "Overview request failed.");
      }
      state.health = health;
      state.dashboard = dash;
      renderOverview(health, dash);
      return true;
    } catch (err) {
      el("envLabel").textContent = "connection issue";
      el("envDot").className = "dot bad";
      return false;
    }
  }

  async function refreshAll(showFeedback = false) {
    if (state.refreshing) return;
    state.refreshing = true;
    const btn = el("refreshBtn");
    btn.disabled = true;
    try {
      const results = await Promise.all([
        loadOverview(),
        loadTable("accounts", { notifyError: showFeedback }),
        loadTable("downloads", { notifyError: showFeedback }),
        loadTable("activities", { notifyError: showFeedback }),
        loadEarnonData({ silent: true })
      ]);
      if (showFeedback) {
        if (results.every((r) => r !== false)) toast("Data refreshed.");
        else toast("Some sections could not be refreshed.", true);
      }
    } finally {
      state.refreshing = false;
      btn.disabled = false;
    }
  }

  function goToPage(key, targetPage) {
    const s = state.tables[key];
    let nextPage = targetPage;
    if (targetPage === "prev") nextPage = Math.max(1, s.page - 1);
    else if (targetPage === "next") nextPage = s.totalPages ? Math.min(s.totalPages, s.page + 1) : s.page + 1;

    nextPage = Math.max(1, Number(nextPage) || 1);
    if (nextPage === s.page) return;
    s.page = nextPage;
    loadTable(key).then(() => {
      const panelId = key === "accounts" ? "accountsPanel" : key === "downloads" ? "downloadsPanel" : "activitiesPanel";
      const panel = el(panelId);
      if (panel) panel.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }

  // ---------------------------------------------------------
  // Table renderers
  // ---------------------------------------------------------

  function renderAccounts(payload) {
    const accounts = payload.accounts || [];
    const total = payload.pagination ? Number(payload.pagination.total) : accounts.length;
    el("accountsCount").textContent = formatNum(total);
    const body = el("accountsBody");

    if (!accounts.length) {
      body.innerHTML = `<tr><td colspan="8" class="empty">No monitored channels yet. Add one above.</td></tr>`;
      return;
    }

    body.innerHTML = accounts.map((a) => {
      const active = Number(a.active) === 1;
      const statusHtml = active
        ? `<span class="badge ok">Active</span>`
        : `<span class="badge warn">Paused</span>`;
      const handleUrl = escapeHtml(a.channel_url);
      const cleanHandle = String(a.handle || "").replace(/^@+/, "");
      return `
        <tr>
          <td>
            <div class="handle-cell">
              <strong>@${escapeHtml(cleanHandle)}</strong>
              <a href="${handleUrl}" target="_blank" rel="noopener noreferrer">${escapeHtml(a.channel_url)}</a>
            </div>
          </td>
          <td>${escapeHtml(a.quality)}</td>
          <td>${escapeHtml(a.interval_minutes)} min</td>
          <td>${statusHtml}</td>
          <td title="${escapeHtml(a.last_checked || "")}">${relativeTime(a.last_checked)}</td>
          <td>${formatNum(a.total_downloads)}</td>
          <td>${renderAccountEarnonCell(a.id, active)}</td>
          <td class="right">
            <div class="actions">
              <button class="btn btn-small btn-soft" data-action="toggle" data-id="${a.id}">${active ? "Pause" : "Resume"}</button>
              <button class="btn btn-small btn-danger" data-action="delete" data-id="${a.id}">Remove</button>
            </div>
          </td>
        </tr>`;
    }).join("");
  }

  function renderDownloads(payload) {
    const downloads = payload.downloads || [];
    const total = payload.pagination ? Number(payload.pagination.total) : downloads.length;
    el("downloadsCount").textContent = formatNum(total);
    el("downloadsCount").title = `${formatNum(total)} matching download(s)`;
    const body = el("downloadsBody");
    const s = state.tables.downloads;

    el("clearDownloadFilters").hidden = !(s.status || s.q);

    if (!downloads.length) {
      const emptyText = (s.status || s.q) ? "No downloads match your filters." : "No downloads yet.";
      body.innerHTML = `<tr><td colspan="9" class="empty">${emptyText}</td></tr>`;
      return;
    }

    body.innerHTML = downloads.map((d) => {
      const hasStorage = d.s3_key || d.status === "downloaded";
      const linkBtn = hasStorage
        ? `<button class="btn btn-small btn-ghost" data-action="link" data-id="${d.id}">Open</button>`
        : `<span class="muted">—</span>`;
      const cleanHandle = String(d.handle || "").replace(/^@+/, "");
      const sourceLabel = d.handle ? `@${cleanHandle}` : (d.platform || "manual");
      const jobs = state.earnonStatusByDownload[String(d.id)] || [];
      return `
        <tr>
          <td class="title-cell">
            <a class="title" href="${escapeHtml(d.video_url || "#")}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(d.title)}">${escapeHtml(d.title || "Untitled")}</a>
            <span class="sub">#${d.id} · ${escapeHtml(sourceLabel)}</span>
          </td>
          <td>${escapeHtml(d.platform || "—")}</td>
          <td>${escapeHtml(d.resolution || "—")}</td>
          <td>${statusBadge(d.status)}</td>
          <td>${escapeHtml(d.storage_backend || (d.s3_key ? "s3" : "local"))}</td>
          <td>${formatBytes(d.file_size)}</td>
          <td class="msg-time" title="${escapeHtml(d.created_at)}">${formatTime(d.created_at)}</td>
          <td data-earnon-cell="${d.id}">${renderEarnonCellInner(d.id, jobs, d.status)}</td>
          <td class="right">${linkBtn}</td>
        </tr>`;
    }).join("");
  }

  function renderActivities(payload) {
    const activities = payload.activities || [];
    const total = payload.pagination ? Number(payload.pagination.total) : activities.length;
    el("activitiesCount").textContent = formatNum(total);
    el("activitiesCount").title = `${formatNum(total)} matching event(s)`;
    const body = el("activitiesBody");
    const s = state.tables.activities;

    el("clearActivityFilters").hidden = !(s.status || s.q);

    if (!activities.length) {
      const emptyText = (s.status || s.q) ? "No activity matches your filters." : "No activity logged yet.";
      body.innerHTML = `<tr><td colspan="5" class="empty">${emptyText}</td></tr>`;
      return;
    }

    body.innerHTML = activities.map((a) => {
      const cleanHandle = String(a.handle || "").replace(/^@+/, "");
      return `
      <tr>
        <td class="msg-time" title="${escapeHtml(a.created_at)}">${formatTime(a.created_at)}</td>
        <td>${escapeHtml(a.event_type)}</td>
        <td>${statusBadge(a.status)}</td>
        <td>${cleanHandle ? "@" + escapeHtml(cleanHandle) : "<span class='muted'>—</span>"}</td>
        <td title="${escapeHtml(a.message || "")}">${escapeHtml(a.message || "")}</td>
      </tr>`;
    }).join("");
  }

  // ---------------------------------------------------------
  // Filter & pagination events
  // ---------------------------------------------------------

  function debounce(fn, delay) {
    let timer = null;
    return function (...args) {
      clearTimeout(timer);
      timer = setTimeout(() => fn.apply(this, args), delay);
    };
  }

  const onDownloadSearch = debounce((value) => {
    const s = state.tables.downloads;
    s.q = value.trim();
    s.page = 1;
    loadTable("downloads");
  }, 300);

  el("downloadSearch").addEventListener("input", (e) => onDownloadSearch(e.target.value));

  el("downloadStatus").addEventListener("change", (e) => {
    const s = state.tables.downloads;
    s.status = e.target.value;
    s.page = 1;
    loadTable("downloads");
  });

  el("clearDownloadFilters").addEventListener("click", () => {
    const s = state.tables.downloads;
    s.status = "";
    s.q = "";
    s.page = 1;
    el("downloadSearch").value = "";
    el("downloadStatus").value = "";
    el("clearDownloadFilters").hidden = true;
    loadTable("downloads");
  });

  const onActivitySearch = debounce((value) => {
    const s = state.tables.activities;
    s.q = value.trim();
    s.page = 1;
    loadTable("activities");
  }, 300);

  el("activitySearch").addEventListener("input", (e) => onActivitySearch(e.target.value));

  el("activityStatus").addEventListener("change", (e) => {
    const s = state.tables.activities;
    s.status = e.target.value;
    s.page = 1;
    loadTable("activities");
  });

  el("clearActivityFilters").addEventListener("click", () => {
    const s = state.tables.activities;
    s.status = "";
    s.q = "";
    s.page = 1;
    el("activitySearch").value = "";
    el("activityStatus").value = "";
    el("clearActivityFilters").hidden = true;
    loadTable("activities");
  });

  document.addEventListener("click", (e) => {
    const pageBtn = e.target.closest("button[data-page-key]");
    if (!pageBtn || pageBtn.disabled) return;
    const key = pageBtn.getAttribute("data-page-key");
    if (!state.tables[key]) return;

    if (pageBtn.hasAttribute("data-page-nav")) {
      goToPage(key, pageBtn.getAttribute("data-page-nav"));
    } else {
      const target = Number(pageBtn.getAttribute("data-page-num"));
      if (target && target !== state.tables[key].page) goToPage(key, target);
    }
  });

  document.addEventListener("change", (e) => {
    const select = e.target.closest("select[data-per-page-key]");
    if (!select) return;
    const key = select.getAttribute("data-per-page-key");
    const s = state.tables[key];
    if (!s) return;

    const nextSize = Math.max(1, Number(select.value) || s.perPage);
    // Keep the user's position near the same record when page size changes.
    const firstVisibleIndex = (s.page - 1) * s.perPage;
    s.perPage = nextSize;
    s.page = Math.floor(firstVisibleIndex / nextSize) + 1;
    loadTable(key);
  });

  // ---------------------------------------------------------
  // Forms
  // ---------------------------------------------------------

  el("accountForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    clearMsg("accountMsg");
    const form = e.currentTarget;
    const fd = new FormData(form);
    const btn = el("addAccountBtn");
    btn.disabled = true;
    btn.textContent = "Adding…";
    try {
      const result = await api("/accounts", {
        method: "POST",
        body: {
          handle: fd.get("handle"),
          quality: fd.get("quality"),
          interval_minutes: Number(fd.get("interval_minutes") || 30)
        }
      });
      setMsg("accountMsg", "success", `${escapeHtml(result.message)} Initial check has been queued.`);
      form.reset();
      form.elements.quality.value = "best";
      form.elements.interval_minutes.value = "30";
      // New accounts are ordered id DESC -> show page 1 so the user sees it.
      state.tables.accounts.page = 1;
      setTimeout(() => refreshAll(false), 500);
      setTimeout(() => refreshAll(false), 4000);
    } catch (err) {
      setMsg("accountMsg", "error", escapeHtml(err.message));
    } finally {
      btn.disabled = false;
      btn.textContent = "Add account";
    }
  });

  el("manualForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    clearMsg("manualMsg");
    const form = e.currentTarget;
    const fd = new FormData(form);

    const earnonSelectVal = el("manualEarnonAccount").value;
    if (state.earnonSettings && state.earnonSettings.enabled && earnonSelectVal === "") {
      setMsg(
        "manualMsg",
        "error",
        "Please map an Earnon account for this manual download, or choose 'Do not post to Earnon'."
      );
      el("manualEarnonAccount").focus();
      return;
    }

    const btn = el("manualBtn");
    btn.disabled = true;
    btn.textContent = "Downloading…";
    setMsg("manualMsg", "info", "Downloading video now — please keep this page open…");
    const bodyPayload = { url: fd.get("url"), quality: fd.get("quality") };
    if (earnonSelectVal === "none") {
      bodyPayload.earnon_account_id = "none";
    } else if (earnonSelectVal !== "") {
      bodyPayload.earnon_account_id = Number(earnonSelectVal);
      bodyPayload.earnon_destination = el("manualEarnonDestination").value || "feed";
    }

    try {
      const result = await fetch("/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(bodyPayload)
      });

      const ctype = result.headers.get("content-type") || "";
      if (result.ok && !ctype.includes("application/json")) {
        const blob = await result.blob();
        const dispo = result.headers.get("content-disposition") || "";
        const match = dispo.match(/filename\*=UTF-8''([^;]+)|filename="?([^";]+)"?/i);
        const filename = match ? decodeURIComponent(match[1] || match[2]) : "video.mp4";
        const objUrl = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = objUrl;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(objUrl), 30000);
        setMsg("manualMsg", "success", "Download complete. Your file download has started.");
        state.tables.downloads.page = 1;
        refreshAll(false);
        appendManualEarnonNote();
        return;
      }

      const data = await result.json();
      if (!result.ok || data.success === false) {
        throw new Error(data.error || `Download failed (${result.status})`);
      }

      setMsg(
        "manualMsg",
        "success",
        data.storage === "s3"
          ? `Uploaded to S3 (record #${data.download_id}). Find it in Recent downloads to get a link.`
          : `Download complete (record #${data.download_id}). Find it in Recent downloads.`
      );
      state.tables.downloads.page = 1;
      refreshAll(false);
      appendManualEarnonNote();
    } catch (err) {
      setMsg("manualMsg", "error", escapeHtml(err.message || "Download failed."));
      refreshAll(false);
    } finally {
      btn.disabled = false;
      btn.textContent = "Download now";
    }
  });

  // ---------------------------------------------------------
  // Delegated table row actions (unchanged behavior)
  // ---------------------------------------------------------

  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-action]");
    if (!btn) return;
    const id = btn.getAttribute("data-id");
    const action = btn.getAttribute("data-action");

    if (action === "toggle") {
      btn.disabled = true;
      try {
        await api(`/accounts/${id}/toggle`, { method: "POST" });
        await Promise.all([
          loadTable("accounts"),
          loadTable("activities"),
          loadOverview()
        ]);
        toast("Account updated.");
      } catch (err) {
        toast(err.message, true);
      } finally {
        btn.disabled = false;
      }
    }

    if (action === "delete") {
      const confirmed = window.confirm("Remove this account from monitoring? Download and activity history will be kept.");
      if (!confirmed) return;
      btn.disabled = true;
      try {
        await api(`/accounts/${id}`, { method: "DELETE" });
        await refreshAll(false);
        toast("Account removed.");
      } catch (err) {
        toast(err.message, true);
      } finally {
        btn.disabled = false;
      }
    }

    if (action === "link") {
      const original = btn.textContent;
      btn.disabled = true;
      btn.textContent = "…";
      try {
        const data = await api(`/downloads/${id}/link`);
        if (data.url) {
          window.open(data.url, "_blank", "noopener");
        } else if (data.local_file_available) {
          window.location.href = `/downloads/${id}/file`;
          toast("Starting download…");
        } else {
          toast("No download URL available for this record.", true);
        }
      } catch (err) {
        toast(err.message, true);
      } finally {
        btn.disabled = false;
        btn.textContent = original;
      }
    }
  });

  // ---------------------------------------------------------
  // Earnon integration UI
  // ---------------------------------------------------------

  const EARNON_DEST_LABELS = { feed: "Feed", "show-off": "Show-off", story: "Story" };
  let earnonChannelsSeq = 0;
  const queueState = { page: 1, perPage: 20, status: "", destination: "", timer: null };
  let postModalTriggerForce = false;

  function destLabel(dest) {
    return EARNON_DEST_LABELS[dest] || dest || "Feed";
  }

  // Live countdowns: the server sends seconds left; the browser ticks them down.
  // The due time is remembered per job so table refreshes don't make it jump.
  const countdownDue = new Map();

  function countdownText(dueAt) {
    const s = Math.ceil((dueAt - Date.now()) / 1000);
    if (s <= 0) return "checking…";
    const pad = (n) => String(n).padStart(2, "0");
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (h) return `${h}h ${pad(m)}m ${pad(s % 60)}s`;
    return m ? `${m}m ${pad(s % 60)}s` : `${s}s`;
  }

  function countdownHtml(job) {
    const saved = countdownDue.get(job.id);
    let dueAt = saved && saved.key === job.next_retry_at ? saved.dueAt : null;
    if (dueAt === null) {
      dueAt = Date.now() + Number(job.retry_in_seconds || 0) * 1000;
      countdownDue.set(job.id, { key: job.next_retry_at, dueAt });
    }
    return `<span class="countdown" data-due="${dueAt}">${countdownText(dueAt)}</span>`;
  }

  setInterval(() => {
    let reachedZero = false;
    document.querySelectorAll(".countdown[data-due]").forEach((node) => {
      const text = countdownText(Number(node.dataset.due));
      if (node.textContent === text) return;
      node.textContent = text;
      if (text === "checking…") reachedZero = true;
    });
    if (reachedZero) {
      refreshEarnonStatuses();
      if (!el("earnonQueueModal").hidden) loadEarnonQueue();
    }
  }, 1000);

  function avatarHtml(m) {
    const name = m.earnon_name || m.earnon_username || m.email || "?";
    const initial = escapeHtml(name.trim().charAt(0).toUpperCase() || "?");
    let src = String(m.earnon_avatar || "").trim();
    if (src.startsWith("/") && state.earnonSettings && state.earnonSettings.base_url) {
      src = state.earnonSettings.base_url.replace(/\/api\/?$/, "") + src;
    }
    if (!src) return `<div class="earnon-avatar-fallback">${initial}</div>`;
    return `<div style="position:relative;width:40px;height:40px;flex-shrink:0"><div class="earnon-avatar-fallback">${initial}</div><img class="earnon-avatar" src="${escapeHtml(src)}" alt="" style="position:absolute;inset:0" onerror="this.remove()" /></div>`;
  }

  // -------------------- Modal helpers --------------------

  function syncRadioCards(scope) {
    (scope || document).querySelectorAll(".radio-cards").forEach((group) => {
      group.querySelectorAll(".radio-card").forEach((card) => {
        const input = card.querySelector('input[type="radio"]');
        card.classList.toggle("checked", !!(input && input.checked));
      });
    });
  }

  function openModal(id) {
    const backdrop = el(id);
    if (!backdrop) return;
    backdrop.hidden = false;
    if (!state.modalStack.includes(id)) state.modalStack.push(id);
    document.body.classList.add("modal-open");
    syncRadioCards(backdrop);
  }

  function closeModal(id) {
    const backdrop = el(id);
    if (backdrop) backdrop.hidden = true;
    state.modalStack = state.modalStack.filter((m) => m !== id);
    if (!state.modalStack.length) document.body.classList.remove("modal-open");
    if (id === "earnonQueueModal" && queueState.timer) {
      clearInterval(queueState.timer);
      queueState.timer = null;
    }
  }

  document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) closeModal(backdrop.id);
    });
  });

  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (!state.modalStack.length) return;
    e.preventDefault();
    closeModal(state.modalStack[state.modalStack.length - 1]);
  });

  document.addEventListener("change", (e) => {
    if (e.target && e.target.matches('.radio-cards input[type="radio"]')) {
      syncRadioCards(e.target.closest("form") || document);
    }
  });

  // -------------------- Settings & user cards --------------------

  async function loadEarnonData({ silent = true } = {}) {
    try {
      const [settingsRes, accountsRes] = await Promise.all([
        api("/earnon/settings"),
        api("/earnon/accounts")
      ]);
      state.earnonSettings = settingsRes.settings;
      state.earnonStats = settingsRes.stats || null;
      state.earnonAccounts = accountsRes.accounts || [];
      renderEarnonSettingsForm();
      renderEarnonUsersList();
      renderManualEarnonOptions();
      if (state.lastAccountsPayload) renderAccounts(state.lastAccountsPayload);
      if (state.lastDownloadsPayload) renderDownloads(state.lastDownloadsPayload);
      return true;
    } catch (err) {
      if (!silent) toast(err.message || "Could not load Earnon settings.", true);
      return false;
    }
  }

  function updateEarnonResolvedPreview() {
    const s = state.earnonSettings;
    const mode = el("earnonEnvMode").value || "auto";
    el("earnonLocalUrlWrap").hidden = mode !== "local";
    el("earnonCustomUrlWrap").hidden = mode !== "custom";

    const localUrl = (el("earnonLocalBaseUrl").value || s?.local_base_url || "http://127.0.0.1:8000/api").trim().replace(/\/+$/, "");
    const customUrl = (el("earnonCustomBaseUrl").value || "").trim().replace(/\/+$/, "");
    const defaults = s?.defaults || {};
    let preview = "—";

    if (mode === "local") preview = localUrl;
    else if (mode === "custom") preview = customUrl || "(enter custom URL)";
    else if (mode === "dev") preview = defaults.dev || "https://dev.earnon.ai/api";
    else if (mode === "prod") preview = defaults.prod || "https://earnon.ai/api";
    else {
      const appEnv = String(s?.app_env || "").toLowerCase();
      if (s && mode === s.env_mode && s.base_url) preview = s.base_url;
      else preview = (appEnv === "production" || appEnv === "prod") ? (defaults.prod || "https://earnon.ai/api") : (defaults.dev || "https://dev.earnon.ai/api");
    }

    el("earnonResolvedUrl").textContent = preview;
    el("earnonAppEnvNote").textContent = s?.app_env ? `(APP_ENV=${s.app_env})` : "";
  }

  function renderEarnonSettingsForm() {
    const s = state.earnonSettings;
    if (!s) return;

    el("earnonEnabled").checked = !!s.enabled;
    const activeJobs = state.earnonStats ? Number(state.earnonStats.active_jobs || 0) : 0;
    el("earnonQueueCount").textContent = formatNum(activeJobs);

    const form = el("earnonSettingsForm");
    const focusInside = form.contains(document.activeElement);
    if (!state.earnonSettingsDirty && !focusInside) {
      el("earnonEnvMode").value = s.env_mode || "auto";
      el("earnonLocalBaseUrl").value = s.local_base_url || "";
      el("earnonCustomBaseUrl").value = s.custom_base_url || "";
      el("earnonMaxAttempts").value = s.max_attempts || 5;
      el("earnonCaptionTemplate").value = s.caption_template || "";
    }
    updateEarnonResolvedPreview();
  }

  el("earnonSettingsForm").addEventListener("input", () => {
    state.earnonSettingsDirty = true;
  });
  el("earnonSettingsForm").addEventListener("change", (e) => {
    if (e.target && e.target.id === "earnonEnvMode") {
      state.earnonSettingsDirty = true;
    }
    updateEarnonResolvedPreview();
  });
  el("earnonEnvMode").addEventListener("change", updateEarnonResolvedPreview);
  el("earnonLocalBaseUrl").addEventListener("input", updateEarnonResolvedPreview);
  el("earnonCustomBaseUrl").addEventListener("input", updateEarnonResolvedPreview);

  el("earnonEnabled").addEventListener("change", async (e) => {
    const enabled = e.target.checked;
    try {
      const res = await api("/earnon/settings", {
        method: "POST",
        body: { enabled }
      });
      state.earnonSettings = res.settings;
      renderManualEarnonHint();
      if (state.lastAccountsPayload) renderAccounts(state.lastAccountsPayload);
      toast(enabled ? "Auto-post to Earnon enabled for mapped channels." : "Auto-post to Earnon disabled.");
    } catch (err) {
      e.target.checked = !enabled;
      toast(err.message || "Could not update auto-post toggle.", true);
    }
  });

  el("earnonSettingsForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    clearMsg("earnonSettingsMsg");
    const btn = el("saveEarnonSettingsBtn");
    btn.disabled = true;
    btn.textContent = "Saving…";
    try {
      const payload = {
        env_mode: el("earnonEnvMode").value,
        local_base_url: el("earnonLocalBaseUrl").value.trim(),
        custom_base_url: el("earnonCustomBaseUrl").value.trim(),
        max_attempts: Number(el("earnonMaxAttempts").value || 5),
        caption_template: el("earnonCaptionTemplate").value
      };
      const res = await api("/earnon/settings", { method: "POST", body: payload });
      state.earnonSettings = res.settings;
      state.earnonStats = res.stats || state.earnonStats;
      state.earnonSettingsDirty = false;
      renderEarnonSettingsForm();
      renderManualEarnonHint();
      setMsg("earnonSettingsMsg", "success", escapeHtml(res.message || "Earnon settings saved."));
      toast("Earnon settings saved.");
    } catch (err) {
      setMsg("earnonSettingsMsg", "error", escapeHtml(err.message || "Could not save settings."));
    } finally {
      btn.disabled = false;
      btn.textContent = "Save Earnon settings";
    }
  });

  function eligibilityBadges(m) {
    const out = [`<span class="badge info">${escapeHtml(destLabel(m.destination))}</span>`];
    const note = String(m.eligibility_note || "");
    const creatorBlocked = note.includes("NOT_A_CREATOR");
    if (creatorBlocked) out.push(`<span class="badge err">Creator required</span>`);
    else if (m.is_creator === true) out.push(`<span class="badge ok">Creator</span>`);

    if (m.can_post === true) out.push(`<span class="badge ok">Can post</span>`);
    else if (m.can_post === false) {
      let label = "Cannot post";
      let cls = "warn";
      if (note.includes("DAILY_LIMIT_REACHED")) label = "Daily limit";
      else if (note.includes("COOLING_PERIOD_ACTIVE")) label = "Cooldown active";
      else if (creatorBlocked) { label = "No creator access"; cls = "err"; }
      out.push(`<span class="badge ${cls}">${label}</span>`);
    }
    if (m.posts_remaining_today !== null && m.posts_remaining_today !== undefined) {
      out.push(`<span class="badge">${formatNum(m.posts_remaining_today)} left today</span>`);
    }
    if (m.two_factor_enabled) out.push(`<span class="badge warn" title="Disable 2FA on this Earnon account for API posting">2FA on</span>`);
    if (m.email_verified === false) out.push(`<span class="badge warn">Email unverified</span>`);
    if (!m.active) out.push(`<span class="badge">Auto-post OFF</span>`);
    return out.join("");
  }

  function renderEarnonUsersList() {
    const container = el("earnonUsersList");
    if (!container) return;
    const items = state.earnonAccounts || [];
    if (!items.length) {
      container.innerHTML = `<div class="earnon-user-card"><p class="earnon-note" style="margin:0">No Earnon users saved yet. Click <strong>+ Add Earnon user</strong> to connect one — credentials are verified with Earnon before being saved. Auto-post only uses users linked to a YouTube channel.</p></div>`;
      return;
    }

    container.innerHTML = items.map((m) => {
      const username = m.earnon_username ? "@" + String(m.earnon_username).replace(/^@/, "") : "Not verified yet";
      const displayName = m.earnon_name ? `<span class="muted">· ${escapeHtml(m.earnon_name)}</span>` : "";
      const linked = m.account_id
        ? `Linked YouTube channel: <strong>${escapeHtml(m.youtube_handle || ("#" + m.account_id))}</strong>`
        : `Standalone user — choose manually on downloads or "Post to Earnon"`;
      const noteHtml = m.eligibility_note
        ? `<p class="earnon-note" title="${escapeHtml(m.eligibility_note)}">${escapeHtml(m.eligibility_note)}</p>`
        : "";
      const errHtml = m.last_error
        ? `<p class="earnon-note error" title="${escapeHtml(m.last_error)}">${escapeHtml(m.last_error)}</p>`
        : "";
      return `
        <div class="earnon-user-card">
          <div class="earnon-user-top">
            ${avatarHtml(m)}
            <div class="earnon-user-meta">
              <div class="username">${escapeHtml(username)}</div>
              <div class="email">${escapeHtml(m.email)} ${displayName}</div>
            </div>
          </div>
          <div class="badge-row">${eligibilityBadges(m)}</div>
          <p class="earnon-note" style="margin:0">${linked}</p>
          ${noteHtml}
          ${errHtml}
          <p class="earnon-note" style="margin:0">Checked ${escapeHtml(relativeTime(m.last_verified_at))}</p>
          <div class="earnon-card-actions">
            <button class="btn btn-small btn-soft" type="button" data-earnon-action="verify" data-earnon-id="${m.id}">Verify</button>
            <button class="btn btn-small btn-ghost" type="button" data-earnon-action="edit" data-earnon-id="${m.id}">Edit</button>
            <button class="btn btn-small btn-danger" type="button" data-earnon-action="remove" data-earnon-id="${m.id}">Delete</button>
          </div>
        </div>`;
    }).join("");
  }

  function renderUserResultCard(m) {
    if (!m) return "";
    return `
      <div class="earnon-user-top">
        ${avatarHtml(m)}
        <div class="earnon-user-meta">
          <div class="username">${escapeHtml(m.earnon_username ? "@" + m.earnon_username : m.email)}</div>
          <div class="email">${escapeHtml(m.earnon_name || "")} · ID ${escapeHtml(m.earnon_user_id || "—")}</div>
        </div>
      </div>
      <div class="badge-row">${eligibilityBadges(m)}</div>
      <p class="earnon-note" style="margin:0">Email verified: ${m.email_verified === null || m.email_verified === undefined ? "—" : (m.email_verified ? "Yes" : "No")} · 2FA: ${m.two_factor_enabled ? "Enabled" : "Off"}</p>
      ${m.eligibility_note ? `<p class="earnon-note" style="margin:0">${escapeHtml(m.eligibility_note)}</p>` : ""}
      ${m.last_error ? `<p class="earnon-note error" style="margin:0">${escapeHtml(m.last_error)}</p>` : ""}
    `;
  }

  // -------------------- Manual download Earnon fields --------------------

  function renderManualEarnonOptions() {
    const select = el("manualEarnonAccount");
    if (!select) return;
    const prev = select.value;
    const opts = [`<option value="">Choose an Earnon account…</option>`];
    state.earnonAccounts.forEach((m) => {
      const label = m.earnon_username ? "@" + String(m.earnon_username).replace(/^@/, "") : m.email;
      const ytPart = m.youtube_handle ? ` · ${m.youtube_handle}` : "";
      const pausedPart = m.active ? "" : " (paused)";
      opts.push(`<option value="${m.id}">${escapeHtml(label + ytPart + " — default: " + destLabel(m.destination) + pausedPart)}</option>`);
    });
    opts.push(`<option value="none">Do not post to Earnon</option>`);
    select.innerHTML = opts.join("");

    const stillValid = prev === "" || prev === "none" || state.earnonAccounts.some((m) => String(m.id) === prev);
    select.value = stillValid ? prev : "";
    renderManualEarnonHint();
  }

  function renderManualEarnonHint() {
    const hint = el("manualEarnonHint");
    if (!hint) return;
    if (state.earnonSettings && state.earnonSettings.enabled) {
      hint.textContent = "Auto-post is ON: select an Earnon account for this manual download, or choose 'Do not post to Earnon'.";
    } else {
      hint.textContent = "Manual downloads only post to Earnon when you pick an Earnon account above (auto-post is OFF).";
    }
  }

  el("manualEarnonAccount").addEventListener("change", (e) => {
    const val = e.target.value;
    if (!val || val === "none") return;
    const m = state.earnonAccounts.find((a) => String(a.id) === val);
    if (m) el("manualEarnonDestination").value = m.destination || "feed";
  });

  let manualNoteSeq = 0;
  async function appendManualEarnonNote() {
    const seq = ++manualNoteSeq;
    try {
      await new Promise((r) => setTimeout(r, 900));
      const res = await api("/downloads?per_page=1&page=1");
      const latest = (res.downloads || [])[0];
      if (!latest || seq !== manualNoteSeq) return;
      const st = await api(`/earnon/status?download_ids=${latest.id}`);
      if (seq !== manualNoteSeq) return;
      const jobs = (st.by_download && st.by_download[String(latest.id)]) || [];
      if (!jobs.length) return;
      const j = jobs[0];
      const box = el("manualMsg");
      if (box && box.classList.contains("show")) {
        box.innerHTML += ` <span class="muted">Earnon: queued for ${escapeHtml(destLabel(j.destination))}${j.earnon_username ? " as @" + escapeHtml(String(j.earnon_username)) : ""}.</span>`;
      }
    } catch (_) {
      // Non-critical convenience note only.
    }
  }

  // -------------------- Table Earnon cells & status --------------------

  function renderAccountEarnonCell(ytAccountId, channelActive) {
    const mappings = state.earnonAccounts.filter((m) => Number(m.account_id) === Number(ytAccountId));
    if (!mappings.length) {
      return `
        <div class="handle-cell" style="min-width:120px">
          <span class="muted" style="font-size:12px">Not mapped</span>
          <div style="margin-top:4px"><button class="btn btn-small btn-ghost" type="button" data-action="map-earnon" data-id="${ytAccountId}" data-earnon-id="">Map</button></div>
        </div>`;
    }
    const m = mappings[0];
    const uname = m.earnon_username ? "@" + m.earnon_username : m.email;
    const creatorBlocked = String(m.eligibility_note || "").includes("NOT_A_CREATOR");
    const masterOn = !!(state.earnonSettings && state.earnonSettings.enabled);
    let autoText = "auto ON";
    if (!m.active) autoText = "auto OFF";
    else if (!masterOn) autoText = "auto OFF (main switch is off)";
    else if (!channelActive) autoText = "auto paused";
    const statusBadgeHtml = m.can_post === true
      ? `<span class="badge ok">Can post</span>`
      : (creatorBlocked ? `<span class="badge err">Creator req.</span>` : `<span class="badge warn">${m.active ? "Check" : "Paused"}</span>`);
    return `
      <div class="handle-cell" style="min-width:135px">
        <strong>${escapeHtml(uname)}</strong>
        <span class="sub">${escapeHtml(destLabel(m.destination))} · ${autoText}</span>
        <div class="actions" style="justify-content:flex-start;margin-top:4px">
          <button class="btn btn-small btn-soft" type="button" data-action="map-earnon" data-id="${ytAccountId}" data-earnon-id="${m.id}">Configure</button>
          ${statusBadgeHtml}
        </div>
      </div>`;
  }

  function renderJobBadge(job) {
    const status = String(job.status || "");
    const dest = destLabel(job.destination);
    if (status === "posted") {
      const label = `Posted ✓`;
      return job.post_url
        ? `<a class="badge ok" href="${escapeHtml(job.post_url)}" target="_blank" rel="noopener noreferrer" title="Open Earnon post (${escapeHtml(dest)})">${label}</a>`
        : `<span class="badge ok" title="${escapeHtml(dest)}">${label}</span>`;
    }
    if (status === "queued") return `<span class="badge warn" title="${escapeHtml(dest)}">Queued</span>`;
    if (status === "uploading") {
      const parts = job.parts_completed ? ` (${job.parts_completed} parts)` : "";
      return `<span class="badge info" title="${escapeHtml(dest)}">Uploading${parts}</span>`;
    }
    if (status === "retry") {
      if (job.defer_reason === "cooldown" || job.display_status === "cooldown") {
        return `<span class="badge warn" title="Waiting for Earnon cooldown">Cooldown ${countdownHtml(job)}</span>`;
      }
      if (job.defer_reason === "daily_limit" || job.display_status === "daily_limit") {
        return `<span class="badge warn" title="Earnon daily limit reached">Daily limit ${countdownHtml(job)}</span>`;
      }
      return `<span class="badge warn" title="${escapeHtml(job.last_error || "")}">Retry ${job.attempts}/${job.max_attempts} ${countdownHtml(job)}</span>`;
    }
    if (status === "failed") return `<span class="badge err" title="${escapeHtml(job.last_error || job.result_note || "Failed")}">Failed</span>`;
    if (status === "cancelled") return `<span class="badge" title="Cancelled">Cancelled</span>`;
    return `<span class="badge info">${escapeHtml(status)}</span>`;
  }

  function jobInlineActions(job) {
    if (["queued", "uploading", "retry"].includes(job.status)) {
      return `<button class="btn btn-small btn-ghost" type="button" data-action="earnon-cancel-job" data-job-id="${job.id}">Cancel</button>`;
    }
    if (["failed", "cancelled"].includes(job.status)) {
      return `<button class="btn btn-small btn-ghost" type="button" data-action="earnon-retry-job" data-job-id="${job.id}" title="Re-queue job (already-uploaded parts and completed attachment are reused)">Retry</button>`;
    }
    return "";
  }

  function renderEarnonCellInner(downloadId, jobs, dlStatus) {
    const list = jobs || [];
    const parts = [];
    list.slice(0, 2).forEach((job) => {
      const tip = job.last_error || job.result_note || "";
      const userTag = job.earnon_username ? `@${String(job.earnon_username).replace(/^@/, "")}` : `job #${job.id}`;
      parts.push(`
        <div class="earnon-job-line" title="${escapeHtml(tip)}">
          ${renderJobBadge(job)}
          <span class="earnon-job-user">${escapeHtml(userTag)} · ${escapeHtml(destLabel(job.destination))}</span>
          ${jobInlineActions(job)}
        </div>`);
    });
    if (list.length > 2) {
      parts.push(`<button class="btn btn-small btn-ghost js-open-earnon-queue" type="button" style="align-self:flex-start">+${list.length - 2} more jobs</button>`);
    }
    if (dlStatus === "downloaded") {
      parts.push(`<div><button class="btn btn-small btn-soft" type="button" data-action="earnon-post" data-id="${downloadId}">Post to Earnon</button></div>`);
    }
    if (!parts.length) return `<span class="muted">—</span>`;
    return `<div class="earnon-cell-inner">${parts.join("")}</div>`;
  }

  async function refreshEarnonStatuses() {
    const cells = [...document.querySelectorAll("td[data-earnon-cell]")];
    const ids = [...new Set(cells.map((c) => c.getAttribute("data-earnon-cell")).filter(Boolean))];
    if (!ids.length) return;

    const seq = ++state.earnonStatusSeq;
    try {
      const res = await api(`/earnon/status?download_ids=${encodeURIComponent(ids.join(","))}`);
      if (seq !== state.earnonStatusSeq) return;
      const byDownload = res.by_download || {};
      ids.forEach((id) => {
        state.earnonStatusByDownload[id] = byDownload[id] || [];
      });

      const dlMap = {};
      ((state.lastDownloadsPayload && state.lastDownloadsPayload.downloads) || []).forEach((d) => {
        dlMap[String(d.id)] = d.status;
      });

      document.querySelectorAll("td[data-earnon-cell]").forEach((td) => {
        const id = td.getAttribute("data-earnon-cell");
        if (id && Object.prototype.hasOwnProperty.call(byDownload, id)) {
          td.innerHTML = renderEarnonCellInner(id, byDownload[id] || [], dlMap[id] || "");
        }
      });

      if (res.summary) {
        el("earnonQueueCount").textContent = formatNum(res.summary.active_jobs || 0);
      }
    } catch (_) {
      // Keep prior badges on transient status failures.
    }
  }

  // -------------------- Earnon user add/edit modal --------------------

  function populateChannelSelectOptions(select, channels, selectedValue) {
    const opts = [`<option value="">None — standalone / manual use only</option>`];
    (channels || []).forEach((c) => {
      opts.push(`<option value="${c.id}">${escapeHtml(c.handle)}${Number(c.active) ? "" : " (paused)"}</option>`);
    });
    const sel = selectedValue !== null && selectedValue !== undefined && selectedValue !== "" ? String(selectedValue) : "";
    if (sel && !(channels || []).some((c) => String(c.id) === sel)) {
      opts.push(`<option value="${escapeHtml(sel)}">Channel #${escapeHtml(sel)}</option>`);
    }
    select.innerHTML = opts.join("");
    select.value = sel;
  }

  async function loadEarnonChannelOptionsIntoModal(selectedValue) {
    try {
      const res = await api("/accounts?per_page=500&page=1");
      populateChannelSelectOptions(el("earnonMapChannelSelect"), res.accounts || [], selectedValue);
    } catch (_) {
      populateChannelSelectOptions(el("earnonMapChannelSelect"), [], selectedValue);
    }
  }

  function setEarnonChannelIdOptions(currentId, channels) {
    const select = el("earnonChannelIdSelect");
    const opts = [`<option value="">No specific channel</option>`];
    (channels || []).forEach((c) => {
      const name = c.name || c.slug || `Channel ${c.id}`;
      opts.push(`<option value="${c.id}">${escapeHtml(name)}${c.is_adult ? " (adult)" : ""}</option>`);
    });
    const cur = currentId !== null && currentId !== undefined && currentId !== "" ? String(currentId) : "";
    if (cur && !(channels || []).some((c) => String(c.id) === cur)) {
      opts.push(`<option value="${escapeHtml(cur)}">Channel #${escapeHtml(cur)}</option>`);
    }
    select.innerHTML = opts.join("");
    select.value = cur;
  }

  async function loadEarnonChannelsForSavedAccount(earnonAccountId, { silent = true } = {}) {
    if (!earnonAccountId) {
      if (!silent) setMsg("earnonUserModalMsg", "info", "Click 'Save & Fetch User' first, then load channels from that Earnon account.");
      return;
    }
    const seq = ++earnonChannelsSeq;
    const current = el("earnonChannelIdSelect").value;
    try {
      const res = await api(`/earnon/accounts/${earnonAccountId}/channels`);
      if (seq !== earnonChannelsSeq) return;
      setEarnonChannelIdOptions(current, res.channels || []);
      if (!silent) setMsg("earnonUserModalMsg", "success", `Loaded ${(res.channels || []).length} Earnon channel(s).`);
    } catch (err) {
      if (seq !== earnonChannelsSeq) return;
      if (!silent) setMsg("earnonUserModalMsg", "error", escapeHtml(err.message || "Could not load Earnon channels."));
    }
  }

  function setRadioValue(scope, name, value) {
    const radios = scope.querySelectorAll(`input[name="${name}"]`);
    radios.forEach((r) => { r.checked = r.value === value; });
    syncRadioCards(scope);
  }

  function setEarnonPasswordVisible(visible) {
    const btn = el("toggleEarnonPassword");
    const label = visible ? "Hide password" : "Show password";
    el("earnonMapPassword").type = visible ? "text" : "password";
    btn.setAttribute("aria-pressed", String(visible));
    btn.setAttribute("aria-label", label);
    btn.title = label;
  }

  el("toggleEarnonPassword").addEventListener("click", () => {
    setEarnonPasswordVisible(el("earnonMapPassword").type === "password");
  });

  // One entry per Earnon login. Prefers an unlinked row, so mapping links that
  // row instead of making a second copy of the same user.
  function savedEarnonUsers() {
    const byEmail = new Map();
    state.earnonAccounts.forEach((m) => {
      const key = String(m.email || "").toLowerCase();
      const known = byEmail.get(key);
      if (!known || (known.account_id && !m.account_id)) byEmail.set(key, m);
    });
    return [...byEmail.values()];
  }

  function pickedSavedUser() {
    if (el("earnonSavedUserField").hidden) return null;
    const val = el("earnonSavedUserSelect").value;
    return state.earnonAccounts.find((m) => String(m.id) === val) || null;
  }

  // Shows email/password only when a new login is being typed.
  function syncSavedUserChoice() {
    const choosing = !el("earnonSavedUserField").hidden;
    const typing = !choosing || el("earnonSavedUserSelect").value === "new";
    el("earnonCredentialsRow").hidden = !typing;
    el("earnonMapEmail").required = typing;
    el("saveEarnonUserBtn").textContent = typing ? "Save & Fetch User" : "Map user";

    const m = pickedSavedUser();
    if (choosing) {
      setRadioValue(el("earnonUserForm"), "destination", (m && m.destination) || "feed");
      el("earnonMapPrice").value = (m && m.price) || 0;
      el("earnonMapIsAdult").checked = !!(m && m.is_adult);
      earnonChannelsSeq++;
      setEarnonChannelIdOptions(m ? m.channel_id : null, []);
      el("testEarnonConnectionBtn").disabled = !m;
      el("testEarnonConnectionBtn").title = m
        ? "Sign in with saved credentials and refresh profile"
        : "Save the Earnon user first, then test connection";
    }
    el("earnonUserResultCard").innerHTML = m ? renderUserResultCard(m) : "";
    el("earnonUserResultCard").hidden = !m;
  }

  function showSavedUserPicker(ytAccountId) {
    const users = savedEarnonUsers();
    const select = el("earnonSavedUserSelect");
    const opts = [`<option value="">Choose a saved user…</option>`];
    users.forEach((m) => {
      const name = m.earnon_username ? `@${String(m.earnon_username).replace(/^@/, "")} (${m.email})` : m.email;
      opts.push(`<option value="${m.id}">${escapeHtml(name)}</option>`);
    });
    opts.push(`<option value="new">+ Add a new Earnon user</option>`);
    select.innerHTML = opts.join("");
    select.value = !ytAccountId || !users.length ? "new" : (users.length === 1 ? String(users[0].id) : "");
    el("earnonSavedUserField").hidden = !users.length;
    syncSavedUserChoice();
  }

  el("earnonSavedUserSelect").addEventListener("change", () => {
    clearMsg("earnonUserModalMsg");
    syncSavedUserChoice();
    if (el("earnonSavedUserSelect").value === "new") el("earnonMapEmail").focus();
  });

  async function openEarnonUserModal({ ytAccountId = null, earnonId = null } = {}) {
    if (!state.earnonAccounts.length) {
      try { await loadEarnonData({ silent: true }); } catch (_) {}
    }
    const form = el("earnonUserForm");
    form.reset();
    setEarnonPasswordVisible(false);
    clearMsg("earnonUserModalMsg");
    el("earnonUserResultCard").hidden = true;
    el("earnonUserResultCard").innerHTML = "";
    el("earnonMapId").value = "";
    el("earnonMapPassword").value = "";
    el("earnonMapPassword").placeholder = "Enter Earnon password";
    el("earnonMapPrice").value = "0";
    el("earnonMapActive").checked = true;
    el("earnonMapIsAdult").checked = false;
    el("earnonAdvanced").open = false;
    setRadioValue(form, "destination", "feed");
    setEarnonChannelIdOptions(null, []);

    await loadEarnonChannelOptionsIntoModal(ytAccountId || null);

    el("earnonSavedUserField").hidden = true;
    syncSavedUserChoice();
    el("earnonUserModalSub").textContent = "Verify credentials with Earnon and fetch profile & posting eligibility before saving.";

    const m = earnonId ? state.earnonAccounts.find((a) => Number(a.id) === Number(earnonId)) : null;
    if (m) {
      el("earnonUserModalTitle").textContent = "Edit Earnon user";
      el("earnonMapId").value = m.id;
      el("earnonMapEmail").value = m.email || "";
      el("earnonMapPassword").placeholder = "Leave blank to keep saved password";
      setRadioValue(form, "destination", m.destination || "feed");
      el("earnonMapPrice").value = m.price ?? 0;
      el("earnonMapIsAdult").checked = !!m.is_adult;
      el("earnonMapActive").checked = !!m.active;
      el("earnonMapChannelSelect").value = m.account_id ? String(m.account_id) : "";
      setEarnonChannelIdOptions(m.channel_id, []);
      if (m.channel_id) {
        el("earnonAdvanced").open = true;
        loadEarnonChannelsForSavedAccount(m.id, { silent: true });
      }
      el("testEarnonConnectionBtn").disabled = false;
      el("testEarnonConnectionBtn").title = "Sign in with saved credentials and refresh profile";
      el("earnonUserResultCard").innerHTML = renderUserResultCard(m);
      el("earnonUserResultCard").hidden = false;
      openModal("earnonUserModal");
      el("earnonMapPassword").focus();
      return;
    }

    el("earnonUserModalTitle").textContent = ytAccountId ? "Map Earnon user" : "Add Earnon user";
    if (ytAccountId) {
      el("earnonUserModalSub").textContent = "Choose which Earnon user this YouTube channel posts to.";
    }
    el("testEarnonConnectionBtn").disabled = true;
    el("testEarnonConnectionBtn").title = "Save the Earnon user first, then test connection";
    showSavedUserPicker(ytAccountId);
    openModal("earnonUserModal");
    (el("earnonCredentialsRow").hidden ? el("earnonSavedUserSelect") : el("earnonMapEmail")).focus();
  }

  el("addEarnonUserBtn").addEventListener("click", () => openEarnonUserModal({}));
  el("loadEarnonChannelsBtn").addEventListener("click", () => {
    const picked = pickedSavedUser();
    loadEarnonChannelsForSavedAccount(Number(el("earnonMapId").value) || (picked && picked.id) || null, { silent: false });
  });

  el("testEarnonConnectionBtn").addEventListener("click", async () => {
    const picked = pickedSavedUser();
    const id = Number(el("earnonMapId").value) || (picked && picked.id);
    if (!id) return;
    const btn = el("testEarnonConnectionBtn");
    btn.disabled = true;
    btn.textContent = "Testing…";
    clearMsg("earnonUserModalMsg");
    try {
      const res = await api(`/earnon/accounts/${id}/verify`, { method: "POST" });
      setMsg("earnonUserModalMsg", "success", escapeHtml(res.message || "Connection OK."));
      el("earnonUserResultCard").innerHTML = renderUserResultCard(res.account);
      el("earnonUserResultCard").hidden = false;
      await loadEarnonData({ silent: true });
    } catch (err) {
      setMsg("earnonUserModalMsg", "error", escapeHtml(err.message || "Connection test failed."));
      if (err.data && err.data.account) {
        el("earnonUserResultCard").innerHTML = renderUserResultCard(err.data.account);
        el("earnonUserResultCard").hidden = false;
      }
      await loadEarnonData({ silent: true });
    } finally {
      btn.disabled = false;
      btn.textContent = "Test connection";
    }
  });

  el("earnonUserForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    clearMsg("earnonUserModalMsg");
    const saved = pickedSavedUser();
    // An unlinked saved user is linked as is; one already used by another channel
    // keeps that link and gets a second mapping with the same login.
    const id = Number(el("earnonMapId").value) || (saved && !saved.account_id ? saved.id : null);
    const email = saved ? saved.email : el("earnonMapEmail").value.trim();
    const password = saved ? "" : el("earnonMapPassword").value;

    if (!el("earnonSavedUserField").hidden && !el("earnonSavedUserSelect").value) {
      setMsg("earnonUserModalMsg", "error", "Choose a saved Earnon user, or add a new one.");
      el("earnonSavedUserSelect").focus();
      return;
    }
    if (saved && !el("earnonMapChannelSelect").value) {
      setMsg("earnonUserModalMsg", "error", "Choose the YouTube channel to map this user to.");
      el("earnonMapChannelSelect").focus();
      return;
    }
    if (!email) {
      setMsg("earnonUserModalMsg", "error", "Enter the Earnon account email.");
      return;
    }
    if (!id && !saved && !password) {
      setMsg("earnonUserModalMsg", "error", "Enter the Earnon account password.");
      el("earnonMapPassword").focus();
      return;
    }

    const form = el("earnonUserForm");
    const dest = (form.querySelector('input[name="destination"]:checked') || {}).value || "feed";
    const ytVal = el("earnonMapChannelSelect").value;
    const chVal = el("earnonChannelIdSelect").value;
    const payload = {
      email,
      account_id: ytVal ? Number(ytVal) : null,
      destination: dest,
      channel_id: chVal ? Number(chVal) : null,
      price: Number(el("earnonMapPrice").value || 0),
      is_adult: el("earnonMapIsAdult").checked,
      active: el("earnonMapActive").checked
    };
    if (password) payload.password = password;
    if (saved && !id) payload.saved_user_id = saved.id;

    const btn = el("saveEarnonUserBtn");
    btn.disabled = true;
    btn.textContent = "Verifying…";
    try {
      const res = await api(id ? `/earnon/accounts/${id}` : "/earnon/accounts", {
        method: "POST",
        body: payload
      });
      setMsg("earnonUserModalMsg", "success", escapeHtml(res.message || "Earnon user saved."));
      el("earnonSavedUserField").hidden = true;
      syncSavedUserChoice();
      el("earnonMapEmail").value = res.account.email;
      el("earnonMapPassword").value = "";
      el("earnonMapPassword").placeholder = "Leave blank to keep saved password";
      el("earnonMapId").value = res.account.id;
      el("earnonUserModalTitle").textContent = "Edit Earnon user";
      el("testEarnonConnectionBtn").disabled = false;
      el("earnonUserResultCard").innerHTML = renderUserResultCard(res.account);
      el("earnonUserResultCard").hidden = false;
      await loadEarnonData({ silent: true });
      await loadTable("accounts");
    } catch (err) {
      let extra = "";
      if (err.data && err.data.code === "mapping_exists" && err.data.existing_id) {
        extra = ` <button type="button" class="btn btn-small btn-soft" data-earnon-action="edit" data-earnon-id="${err.data.existing_id}" style="margin-left:8px">Open existing mapping</button>`;
      }
      setMsg("earnonUserModalMsg", "error", escapeHtml(err.message || "Could not save Earnon user.") + extra);
    } finally {
      btn.disabled = false;
      btn.textContent = el("earnonCredentialsRow").hidden ? "Map user" : "Save & Fetch User";
    }
  });

  // -------------------- Post to Earnon modal (single download) --------------------

  function populateEarnonPostAccounts(selectedId) {
    const select = el("earnonPostAccountSelect");
    const items = state.earnonAccounts;
    if (!items.length) {
      select.innerHTML = `<option value="">No saved Earnon users yet</option>`;
      el("confirmEarnonPostBtn").disabled = true;
      setMsg("earnonPostMsg", "info", `Add an Earnon user in the portal first. <button type="button" class="btn btn-small btn-soft" id="postModalAddUserBtn" style="margin-left:6px">Add Earnon user</button>`);
      const addBtn = el("postModalAddUserBtn");
      if (addBtn) addBtn.addEventListener("click", () => { closeModal("earnonPostModal"); openEarnonUserModal({}); });
      return;
    }
    el("confirmEarnonPostBtn").disabled = false;
    clearMsg("earnonPostMsg");
    select.innerHTML = items.map((m) => {
      const label = m.earnon_username ? "@" + m.earnon_username : m.email;
      return `<option value="${m.id}">${escapeHtml(label)} (${escapeHtml(m.email)}) — default: ${escapeHtml(destLabel(m.destination))}</option>`;
    }).join("");
    const pick = selectedId || items[0].id;
    select.value = String(pick);
    const m = items.find((a) => String(a.id) === String(pick));
    setRadioValue(el("earnonPostForm"), "post_destination", (m && m.destination) || "feed");
  }

  function openEarnonPostModal(downloadId) {
    const dl = ((state.lastDownloadsPayload && state.lastDownloadsPayload.downloads) || [])
      .find((d) => Number(d.id) === Number(downloadId));
    el("earnonPostDownloadId").value = downloadId;
    el("earnonPostDownloadLabel").textContent = dl
      ? `#${dl.id} — ${dl.title || "Untitled"}`
      : `Download #${downloadId}`;
    el("forceEarnonPostBtn").hidden = true;
    populateEarnonPostAccounts(null);
    openModal("earnonPostModal");
  }

  el("earnonPostAccountSelect").addEventListener("change", (e) => {
    const m = state.earnonAccounts.find((a) => String(a.id) === e.target.value);
    if (m) setRadioValue(el("earnonPostForm"), "post_destination", m.destination || "feed");
    el("forceEarnonPostBtn").hidden = true;
    clearMsg("earnonPostMsg");
  });

  async function submitEarnonPost(force) {
    const downloadId = Number(el("earnonPostDownloadId").value);
    const accountId = Number(el("earnonPostAccountSelect").value);
    if (!accountId) return;
    const dest = (el("earnonPostForm").querySelector('input[name="post_destination"]:checked') || {}).value || "feed";
    const btn = force ? el("forceEarnonPostBtn") : el("confirmEarnonPostBtn");
    btn.disabled = true;
    clearMsg("earnonPostMsg");
    try {
      const res = await api(`/earnon/downloads/${downloadId}/post`, {
        method: "POST",
        body: { earnon_account_id: accountId, destination: dest, force: !!force }
      });
      closeModal("earnonPostModal");
      toast(res.already_queued
        ? "Already queued for this Earnon user and destination."
        : (res.message || "Queued for Earnon."));
      await refreshEarnonStatuses();
      loadTable("activities");
    } catch (err) {
      if (err.data && err.data.already_posted) {
        const job = err.data.job || {};
        const linkHtml = job.post_url
          ? ` <a class="msg-link" href="${escapeHtml(job.post_url)}" target="_blank" rel="noopener noreferrer">View existing post</a>`
          : "";
        setMsg(
          "earnonPostMsg",
          "info",
          `${escapeHtml(err.message)}${linkHtml} Click "Post anyway" to post it again.`
        );
        el("forceEarnonPostBtn").hidden = false;
      } else {
        setMsg("earnonPostMsg", "error", escapeHtml(err.message || "Could not queue Earnon post."));
      }
    } finally {
      btn.disabled = false;
      postModalTriggerForce = false;
    }
  }

  el("earnonPostForm").addEventListener("submit", (e) => {
    e.preventDefault();
    submitEarnonPost(false);
  });
  el("forceEarnonPostBtn").addEventListener("click", () => submitEarnonPost(true));

  // -------------------- Earnon queue modal --------------------

  function renderQueuePager(total, totalPages) {
    const s = queueState;
    const from = total > 0 ? (s.page - 1) * s.perPage + 1 : 0;
    const to = total > 0 ? Math.min(s.page * s.perPage, total) : 0;
    const opts = [10, 20, 50].map((n) => `<option value="${n}"${n === s.perPage ? " selected" : ""}>${n}</option>`).join("");
    el("earnonQueuePager").innerHTML = `
      <div class="pager-info">Showing <strong>${formatNum(from)}–${formatNum(to)}</strong> of <strong>${formatNum(total)}</strong> · Page ${s.page} of ${Math.max(1, totalPages)}</div>
      <div class="pager-controls">
        <label class="per-page-label">Per page <select class="select-page-size" id="earnonQueuePerPage">${opts}</select></label>
        <div class="pager-buttons">
          <button type="button" class="btn btn-small btn-ghost" data-eq-page="${s.page - 1}" ${s.page <= 1 ? "disabled" : ""}>Prev</button>
          <button type="button" class="btn btn-small btn-ghost" data-eq-page="${s.page + 1}" ${!totalPages || s.page >= totalPages ? "disabled" : ""}>Next</button>
        </div>
      </div>`;
  }

  async function loadEarnonQueue() {
    const s = queueState;
    const qs = buildQuery({
      page: s.page,
      per_page: s.perPage,
      status: s.status,
      destination: s.destination
    });
    try {
      const res = await api("/earnon/jobs" + qs);
      const jobs = res.jobs || [];
      const body = el("earnonQueueBody");
      if (!jobs.length) {
        body.innerHTML = `<tr><td colspan="7" class="empty">No Earnon jobs found.</td></tr>`;
      } else {
        body.innerHTML = jobs.map((j) => {
          const info = j.status === "retry"
            ? (j.result_note || j.last_error || "")
            : (j.status === "posted" ? formatTime(j.posted_at) : (j.last_error || j.result_note || ""));
          const actions = [];
          const inline = jobInlineActions(j);
          if (inline) actions.push(inline);
          if (j.status === "posted" && j.post_url) {
            actions.push(`<a class="btn btn-small btn-ghost" href="${escapeHtml(j.post_url)}" target="_blank" rel="noopener noreferrer">Open</a>`);
          }
          return `
            <tr>
              <td>#${j.id}<div class="muted" style="font-size:11px">${escapeHtml(j.source || "")}</div></td>
              <td class="title-cell" style="max-width:240px">
                <a class="title" style="max-width:240px" href="${escapeHtml(j.post_url || "#")}" ${j.post_url ? 'target="_blank" rel="noopener noreferrer"' : ""} title="${escapeHtml(j.download_title || "")}">${escapeHtml(j.download_title || `Download #${j.download_id}`)}</a>
                <span class="sub">Download #${j.download_id}${j.youtube_handle ? " · " + escapeHtml(j.youtube_handle) : ""}</span>
              </td>
              <td>${j.earnon_username ? "@" + escapeHtml(j.earnon_username) : "<span class='muted'>—</span>"}</td>
              <td>${escapeHtml(destLabel(j.destination))}</td>
              <td title="${escapeHtml(j.last_error || j.result_note || "")}">${renderJobBadge(j)}</td>
              <td style="max-width:220px"><span style="font-size:12px;display:inline-block;max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(info)}">${escapeHtml(info || "—")}</span></td>
              <td class="right"><div class="actions">${actions.join("") || "<span class='muted'>—</span>"}</div></td>
            </tr>`;
        }).join("");
      }
      const pg = res.pagination || {};
      renderQueuePager(Number(pg.total || 0), Number(pg.total_pages || 0));
    } catch (err) {
      el("earnonQueueBody").innerHTML = `<tr><td colspan="7" class="empty">${escapeHtml(err.message || "Could not load queue.")}</td></tr>`;
    }
  }

  function openEarnonQueueModal() {
    queueState.page = 1;
    openModal("earnonQueueModal");
    loadEarnonQueue();
    if (queueState.timer) clearInterval(queueState.timer);
    queueState.timer = setInterval(() => {
      if (!el("earnonQueueModal").hidden) loadEarnonQueue();
    }, 8000);
  }

  el("earnonQueueStatus").addEventListener("change", (e) => {
    queueState.status = e.target.value;
    queueState.page = 1;
    loadEarnonQueue();
  });
  el("earnonQueueDestination").addEventListener("change", (e) => {
    queueState.destination = e.target.value;
    queueState.page = 1;
    loadEarnonQueue();
  });
  el("refreshEarnonQueueBtn").addEventListener("click", () => loadEarnonQueue());
  el("earnonQueuePager").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-eq-page]");
    if (!btn || btn.disabled) return;
    const next = Number(btn.getAttribute("data-eq-page"));
    if (next >= 1 && next !== queueState.page) {
      queueState.page = next;
      loadEarnonQueue();
    }
  });
  el("earnonQueuePager").addEventListener("change", (e) => {
    if (e.target && e.target.id === "earnonQueuePerPage") {
      queueState.perPage = Number(e.target.value) || 20;
      queueState.page = 1;
      loadEarnonQueue();
    }
  });

  // -------------------- Earnon action dispatch --------------------

  document.addEventListener("click", async (e) => {
    const closeBtn = e.target.closest("[data-close-modal]");
    if (closeBtn) {
      closeModal(closeBtn.getAttribute("data-close-modal"));
      return;
    }

    const queueBtn = e.target.closest(".js-open-earnon-queue");
    if (queueBtn) {
      openEarnonQueueModal();
      return;
    }

    const earnonActionBtn = e.target.closest("[data-earnon-action]");
    if (earnonActionBtn) {
      const id = Number(earnonActionBtn.getAttribute("data-earnon-id"));
      const action = earnonActionBtn.getAttribute("data-earnon-action");
      if (action === "edit") {
        openEarnonUserModal({ earnonId: id });
      } else if (action === "verify") {
        earnonActionBtn.disabled = true;
        const orig = earnonActionBtn.textContent;
        earnonActionBtn.textContent = "Checking…";
        try {
          const res = await api(`/earnon/accounts/${id}/verify`, { method: "POST" });
          toast(res.message || "Connection OK.");
        } catch (err) {
          toast(err.message || "Verification failed.", true);
        } finally {
          await loadEarnonData({ silent: true });
        }
      } else if (action === "remove") {
        const m = state.earnonAccounts.find((a) => Number(a.id) === id);
        const label = m ? (m.earnon_username ? "@" + m.earnon_username : m.email) : "this Earnon user";
        if (!window.confirm(`Remove ${label} from saved Earnon users? Past job history is kept.`)) return;
        try {
          await api(`/earnon/accounts/${id}`, { method: "DELETE" });
          toast("Earnon user removed.");
          await loadEarnonData({ silent: true });
          await loadTable("accounts");
        } catch (err) {
          toast(err.message || "Could not remove Earnon user.", true);
        }
      }
      return;
    }

    const btn = e.target.closest("button[data-action]");
    if (!btn) return;
    const action = btn.getAttribute("data-action");
    const id = btn.getAttribute("data-id");
    const jobId = btn.getAttribute("data-job-id");

    if (action === "map-earnon") {
      const earnonId = btn.getAttribute("data-earnon-id");
      openEarnonUserModal({
        ytAccountId: earnonId ? null : Number(id),
        earnonId: earnonId ? Number(earnonId) : null
      });
    }

    if (action === "earnon-post") {
      openEarnonPostModal(Number(id));
    }

    if (action === "earnon-cancel-job") {
      btn.disabled = true;
      try {
        await api(`/earnon/jobs/${jobId}/cancel`, { method: "POST" });
        toast("Earnon job cancelled.");
        await refreshEarnonStatuses();
        if (!el("earnonQueueModal").hidden) loadEarnonQueue();
      } catch (err) {
        toast(err.message || "Could not cancel job.", true);
        btn.disabled = false;
      }
    }

    if (action === "earnon-retry-job") {
      btn.disabled = true;
      try {
        await api(`/earnon/jobs/${jobId}/retry`, { method: "POST" });
        toast("Earnon job queued for retry.");
        await refreshEarnonStatuses();
        if (!el("earnonQueueModal").hidden) loadEarnonQueue();
      } catch (err) {
        toast(err.message || "Could not retry job.", true);
        btn.disabled = false;
      }
    }
  });

  el("refreshBtn").addEventListener("click", () => refreshAll(true));
  refreshAll(false);
  setInterval(() => refreshAll(false), 20000);
})();
