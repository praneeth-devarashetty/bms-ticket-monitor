/* Plain vanilla JS frontend for BookMyShow Ticket Monitor */

let settingsLoaded = false;
let toastTimer = null;
let selectedPreviewRows = new Set();
let selectedTheatres = new Set();
let selectedDates = new Set();
let cachedCatalogTheatres = [];
let cachedTheatreScreens = {};

function showToast(msg, isError = false) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.className = "toast " + (isError ? "err" : "ok");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.className = "toast hidden";
  }, 4200);
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.error || `HTTP ${resp.status}`);
  }
  return data;
}

function statusBadge(watch) {
  if (!watch.enabled) {
    return `<span class="badge badge-paused">Paused</span>`;
  }
  const labels = {
    pending: "Pending",
    watching: "Watching",
    open: "Showtime Open",
    seats_available: "Seats Available",
    sold_out: "Sold Out",
    error: "Check Failed",
  };
  const st = watch.status || "pending";
  return `<span class="badge badge-${escapeHtml(st)}">${escapeHtml(labels[st] || st)}</span>`;
}

function renderFilterChips(w) {
  const chips = [];
  if (w.filter_date) chips.push(`Date: ${w.filter_date}`);
  if (w.filter_theatres) chips.push(`Theatres: ${w.filter_theatres}`);
  if (w.filter_screen) chips.push(`Screen: ${w.filter_screen}`);
  if (w.filter_showtime) chips.push(`Time: ${w.filter_showtime}`);
  if (w.filter_rows) chips.push(`Rows: ${w.filter_rows}`);
  else if (w.watch_single_seat && w.row_zone) {
    const zLabels = {
      top_65: "Zone: Top 65%",
      top_50: "Zone: Top 50%",
      top_35: "Zone: Top 35%",
      middle: "Zone: Middle Rows",
      all: "Zone: All Rows",
      custom: "Zone: Custom",
    };
    chips.push(zLabels[w.row_zone] || `Zone: ${w.row_zone}`);
  }
  if (w.filter_seat_range) chips.push(`Seats: ${w.filter_seat_range}`);
  if (w.watch_single_seat) chips.push("Any 1+ seat in row(s)");
  else if (w.min_consecutive_seats > 1) chips.push(`Min Consecutive: ${w.min_consecutive_seats}`);
  if (w.watch_new_shows) chips.push("New Shows/Screens");
  if (w.watch_reopened) chips.push("Sold-out Reopen");
  if (!chips.length) chips.push("Any matching showtime");
  return chips.map((c) => `<span class="chip">${escapeHtml(c)}</span>`).join("");
}

function renderWatches(watches) {
  document.getElementById("watch-count").textContent = watches.length;
  const container = document.getElementById("watchlist-container");
  if (!watches.length) {
    container.innerHTML = `<div class="empty-state">No BookMyShow links in your watchlist yet. Paste a movie, cinema, or seat-layout URL above.</div>`;
    return;
  }

  container.innerHTML = watches
    .map((w) => {
      const title = w.label || w.url;
      const errHtml = w.last_error
        ? `<div class="error-banner"><strong>Check failed (${w.consecutive_failures}x):</strong> ${escapeHtml(w.last_error)}</div>`
        : "";
      return `
        <div class="watch-item status-${escapeHtml(w.enabled ? w.status : "paused")}">
          <div class="watch-top">
            <div>
              <div class="watch-title-row">
                <span class="watch-title">${escapeHtml(title)}</span>
                <span class="badge badge-type">${escapeHtml(w.url_type.replace("_", " "))}</span>
                ${statusBadge(w)}
              </div>
              <div class="watch-url"><a href="${escapeHtml(w.url)}" target="_blank" rel="noopener">${escapeHtml(w.url)}</a></div>
            </div>
            <div class="watch-actions">
              ${w.url_type === "seat_layout" ? `<button class="btn btn-secondary btn-sm" onclick="openSeatPreview('${escapeHtml(w.url)}')">Preview Seats</button>` : ""}
              <button class="btn btn-secondary btn-sm" onclick="checkWatch(${w.id})">Check Now</button>
              <button class="btn btn-secondary btn-sm" onclick="simulateWatch(${w.id})">Simulate Opening</button>
              <button class="btn btn-secondary btn-sm" onclick="toggleWatch(${w.id}, ${!w.enabled})">${w.enabled ? "Pause" : "Resume"}</button>
              <button class="btn btn-danger btn-sm" onclick="deleteWatch(${w.id})">Delete</button>
            </div>
          </div>
          <div class="chips">${renderFilterChips(w)}</div>
          <div class="watch-meta">
            <span><strong>Status:</strong> ${escapeHtml(w.status_detail || "—")}</span>
            <span><strong>Last Successful Check:</strong> ${escapeHtml(w.last_success_at || "Never")}</span>
            <span><strong>Last Attempt:</strong> ${escapeHtml(w.last_checked_at || "Never")}</span>
          </div>
          ${errHtml}
        </div>
      `;
    })
    .join("");
}

function renderAlerts(alerts) {
  document.getElementById("alert-count").textContent = alerts.length;
  const container = document.getElementById("alerts-container");
  if (!alerts.length) {
    container.innerHTML = `<div class="empty-state">No alerts sent yet. Configure your ntfy topic and click "Send Test Notification" or "Simulate Opening".</div>`;
    return;
  }

  container.innerHTML = alerts
    .map((a) => {
      const badge = a.delivered
        ? `<span class="badge badge-open">Delivered via ntfy</span>`
        : `<span class="badge badge-error">Delivery Failed: ${escapeHtml(a.delivery_error || "error")}</span>`;
      const targetUrl = a.seat_url || a.fallback_url;
      return `
        <div class="alert-item">
          <div class="alert-head">
            <div>
              <strong>${escapeHtml(a.title)}</strong>
              ${badge}
            </div>
            <span class="hint">${escapeHtml(a.created_at)}</span>
          </div>
          <div class="alert-body">${escapeHtml(a.body)}</div>
          <div class="watch-meta">
            ${targetUrl ? `<span><strong>BookMyShow:</strong> <a href="${escapeHtml(targetUrl)}" target="_blank" rel="noopener" style="color:#0066cc">${escapeHtml(targetUrl)}</a></span>` : ""}
            ${a.deep_link ? `<span><strong>Companion URI:</strong> <code>${escapeHtml(a.deep_link.slice(0, 90))}${a.deep_link.length > 90 ? "..." : ""}</code></span>` : ""}
          </div>
        </div>
      `;
    })
    .join("");
}

function populateSettings(settings) {
  if (settingsLoaded) return;
  document.getElementById("set-interval").value = settings.poll_interval_seconds || "60";
  document.getElementById("set-ntfy-server").value = settings.ntfy_server || "https://ntfy.sh";
  document.getElementById("set-ntfy-topic").value = settings.ntfy_topic || "";
  document.getElementById("set-ntfy-priority").value = settings.ntfy_priority || "5";
  document.getElementById("set-ntfy-token").value = settings.ntfy_token || "";
  document.getElementById("set-cookie").value = settings.custom_cookie || "";
  document.getElementById("set-cdp-url").value = settings.cdp_url || "";
  document.getElementById("set-telegram-enabled").checked = (settings.telegram_enabled || "").toLowerCase() === "true";
  document.getElementById("set-telegram-token").value = settings.telegram_bot_token || "";
  document.getElementById("set-telegram-chat-id").value = settings.telegram_chat_id || "";
  document.getElementById("set-telegram-discussion-url").value = settings.telegram_discussion_url || "";
  settingsLoaded = true;
}

async function refreshState() {
  try {
    const data = await api("/api/state");
    document.getElementById("server-clock").textContent = data.server_time_ist;
    populateSettings(data.settings);
    if (data.theatre_screens) {
      cachedTheatreScreens = data.theatre_screens;
    }
    if (data.catalog) {
      renderCatalog(data.catalog);
    }
    renderWatches(data.watches);
    renderAlerts(data.alerts);
  } catch (err) {
    console.error("Failed to refresh state:", err);
  }
}

async function checkWatch(id) {
  try {
    showToast("Running check...");
    const res = await api(`/api/watches/${id}/check`, { method: "POST" });
    if (res.error) {
      showToast(`Check failed: ${res.error}`, true);
    } else {
      showToast(`Check complete (${res.alerts_sent?.length || 0} alert(s) sent)`);
    }
    await refreshState();
  } catch (err) {
    showToast(err.message, true);
  }
}

async function simulateWatch(id) {
  try {
    const res = await api(`/api/watches/${id}/simulate`, { method: "POST" });
    const count = res.alerts_sent ? res.alerts_sent.length : 0;
    showToast(`Simulated opening processed (${count} alert(s) dispatched)`);
    await refreshState();
  } catch (err) {
    showToast(err.message, true);
  }
}

async function toggleWatch(id, enabled) {
  try {
    await api(`/api/watches/${id}`, {
      method: "PUT",
      body: JSON.stringify({ enabled }),
    });
    showToast(enabled ? "Watch resumed" : "Watch paused");
    await refreshState();
  } catch (err) {
    showToast(err.message, true);
  }
}

async function deleteWatch(id) {
  if (!confirm("Delete this watch from your watchlist?")) return;
  try {
    await api(`/api/watches/${id}`, { method: "DELETE" });
    showToast("Watch deleted");
    await refreshState();
  } catch (err) {
    showToast(err.message, true);
  }
}

async function sendTestNotification() {
  try {
    const res = await api("/api/test-notification", { method: "POST" });
    showToast("High-priority test notification sent via ntfy!");
    await refreshState();
  } catch (err) {
    showToast(`Test notification failed: ${err.message}`, true);
    await refreshState();
  }
}

document.getElementById("settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/settings", {
      method: "PUT",
      body: JSON.stringify({
        poll_interval_seconds: document.getElementById("set-interval").value,
        ntfy_server: document.getElementById("set-ntfy-server").value,
        ntfy_topic: document.getElementById("set-ntfy-topic").value,
        ntfy_priority: document.getElementById("set-ntfy-priority").value,
        ntfy_token: document.getElementById("set-ntfy-token").value,
        custom_cookie: document.getElementById("set-cookie").value,
        cdp_url: document.getElementById("set-cdp-url").value,
        telegram_enabled: document.getElementById("set-telegram-enabled").checked ? "true" : "false",
        telegram_bot_token: document.getElementById("set-telegram-token").value,
        telegram_chat_id: document.getElementById("set-telegram-chat-id").value,
        telegram_discussion_url: document.getElementById("set-telegram-discussion-url").value,
      }),
    });
    showToast("Settings saved to SQLite");
    await refreshState();
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("add-watch-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const watchSingleSeat = document.getElementById("w-watch-single-seat").checked;
    await api("/api/watches", {
      method: "POST",
      body: JSON.stringify({
        url: document.getElementById("w-url").value,
        label: document.getElementById("w-label").value,
        filter_date: Array.from(selectedDates).sort().join(", "),
        filter_screen: document.getElementById("w-screen").value,
        filter_showtime: document.getElementById("w-showtime").value,
        filter_rows: document.getElementById("w-rows").value,
        row_zone: document.getElementById("w-row-zone").value,
        filter_seat_range: document.getElementById("w-seat-range").value,
        filter_theatres: Array.from(selectedTheatres).join(" | "),
        min_consecutive_seats: watchSingleSeat ? 1 : Number(document.getElementById("w-min-consec").value || 1),
        watch_new_shows: document.getElementById("w-watch-new-shows").checked,
        watch_reopened: document.getElementById("w-watch-reopened").checked,
        watch_single_seat: watchSingleSeat,
      }),
    });
    e.target.reset();
    selectedTheatres = new Set();
    selectedDates = new Set();
    renderTheatreCheckboxes();
    renderDatePills();
    renderSelectedScreenChips();
    document.getElementById("w-min-consec").value = "2";
    document.getElementById("w-min-consec").disabled = false;
    document.getElementById("w-watch-new-shows").checked = true;
    document.getElementById("w-watch-reopened").checked = true;
    showToast("Added to watchlist");
    await refreshState();
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("btn-check-all").addEventListener("click", async () => {
  try {
    showToast("Checking all enabled watches...");
    await api("/api/check-all", { method: "POST" });
    showToast("Finished checking all watches");
    await refreshState();
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("btn-test-ntfy").addEventListener("click", sendTestNotification);
document.getElementById("btn-test-ntfy-inline").addEventListener("click", sendTestNotification);
document.getElementById("btn-test-telegram").addEventListener("click", async () => {
  try {
    await api("/api/test-telegram", { method: "POST" });
    showToast("Test post published to Telegram!");
  } catch (err) {
    showToast(`Telegram post failed: ${err.message}`, true);
  }
});

function renderCatalog(catalog) {
  if (!catalog) return;
  const cityEl = document.getElementById("cat-city");
  if (catalog.city && Array.from(cityEl.options).some((o) => o.value === catalog.city)) {
    cityEl.value = catalog.city;
  }
  document.getElementById("catalog-synced-at").textContent = catalog.synced_at
    ? `Synced: ${catalog.synced_at}`
    : "Not synced yet";

  const movies = catalog.movies || [];
  const theatres = catalog.theatres || [];
  document.getElementById("cat-movie-count").textContent = movies.length;
  document.getElementById("cat-theatre-count").textContent = theatres.length;

  const mSel = document.getElementById("cat-movie-select");
  const prevMovie = mSel.value;
  const movieOpts = `<option value="">-- Select a saved movie --</option>` +
    movies.map((m) => `<option value="${escapeHtml(m.url)}" data-title="${escapeHtml(m.title)}">${escapeHtml(m.title)} (${escapeHtml(m.event_code)})</option>`).join("");
  mSel.innerHTML = movieOpts;
  if (prevMovie) mSel.value = prevMovie;

  const wMovieSel = document.getElementById("w-movie-select");
  const prevWMovie = wMovieSel.value;
  wMovieSel.innerHTML = `<option value="">-- Choose a saved movie (or paste URL below) --</option>` +
    movies.map((m) => `<option value="${escapeHtml(m.url)}" data-title="${escapeHtml(m.title)}">${escapeHtml(m.title)}</option>`).join("");
  if (prevWMovie) wMovieSel.value = prevWMovie;

  const tSel = document.getElementById("cat-theatre-select");
  const prevTheatre = tSel.value;
  tSel.innerHTML = `<option value="">-- Select a synced theatre --</option>` +
    theatres.map((t) => `<option value="${escapeHtml(t.url)}" data-name="${escapeHtml(t.name)}">${escapeHtml(t.name)} (${escapeHtml(t.venue_code)})</option>`).join("");
  if (prevTheatre) tSel.value = prevTheatre;

  cachedCatalogTheatres = theatres;
  renderTheatreCheckboxes();
  renderScreenDropdown();
}

function renderTheatreCheckboxes() {
  const countEl = document.getElementById("w-theatres-selected-count");
  const chipsEl = document.getElementById("w-selected-theatres-chips");

  if (countEl) {
    countEl.textContent = selectedTheatres.size
      ? `${selectedTheatres.size} selected`
      : "All theatres";
  }

  if (chipsEl) {
    chipsEl.innerHTML = Array.from(selectedTheatres)
      .map(
        (name) =>
          `<span class="chip">${escapeHtml(name)} <button type="button" style="background:none;border:none;color:inherit;cursor:pointer;margin-left:4px" onclick="removeWatchTheatre('${escapeHtml(name)}')">&times;</button></span>`
      )
      .join("");
  }
}

function removeWatchTheatre(name) {
  selectedTheatres.delete(name);
  if (!selectedTheatres.size) {
    document.getElementById("cat-theatre-select").value = "";
  }
  renderTheatreCheckboxes();
  renderScreenDropdown();
}

function getSelectedVenueCodes() {
  if (!selectedTheatres.size) return [];
  return cachedCatalogTheatres
    .filter((t) => selectedTheatres.has(t.name))
    .map((t) => t.venue_code);
}

function renderScreenDropdown() {
  const sel = document.getElementById("w-screen-select");
  if (!sel) return;
  const prev = sel.value;
  const vCodes = getSelectedVenueCodes();
  const targetCodes = vCodes.length ? vCodes : Object.keys(cachedTheatreScreens);
  const nameByCode = {};
  for (const t of cachedCatalogTheatres) {
    nameByCode[t.venue_code] = t.name;
  }

  const seenScreens = new Set();
  const options = [];
  for (const code of targetCodes) {
    const list = cachedTheatreScreens[code] || [];
    for (const sc of list) {
      const sname = sc.screen_name;
      if (!sname || seenScreens.has(`${code}|${sname}`)) continue;
      seenScreens.add(`${code}|${sname}`);
      const tier = sc.effective_tier || sc.tier || "Normal";
      const tLabel = nameByCode[code] || code;
      options.push(
        `<option value="${escapeHtml(sname)}">${escapeHtml(tLabel)} — ${escapeHtml(sname)} [${escapeHtml(tier)}]</option>`
      );
    }
  }
  sel.innerHTML = `<option value="">-- All screens (pick to add) --</option>` + options.join("");
  if (prev) sel.value = prev;
  renderSelectedScreenChips();
}

function getSelectedScreensList() {
  return document.getElementById("w-screen").value
    .split(",")
    .map((x) => x.trim())
    .filter(Boolean);
}

function renderSelectedScreenChips() {
  const chipsEl = document.getElementById("w-selected-screens-chips");
  if (!chipsEl) return;
  const list = getSelectedScreensList();
  chipsEl.innerHTML = list
    .map(
      (sname) =>
        `<span class="chip">Screen: ${escapeHtml(sname)} <button type="button" style="background:none;border:none;color:inherit;cursor:pointer;margin-left:4px" onclick="removeWatchScreen('${escapeHtml(sname)}')">&times;</button></span>`
    )
    .join("");
}

function removeWatchScreen(sname) {
  const next = getSelectedScreensList().filter((x) => x !== sname);
  document.getElementById("w-screen").value = next.join(", ");
  renderSelectedScreenChips();
}

document.getElementById("w-screen").addEventListener("input", renderSelectedScreenChips);

document.getElementById("btn-clear-screens").addEventListener("click", () => {
  document.getElementById("w-screen").value = "";
  document.getElementById("w-screen-select").value = "";
  renderSelectedScreenChips();
});

document.getElementById("w-screen-select").addEventListener("change", (e) => {
  const val = e.target.value;
  if (!val) return;
  const input = document.getElementById("w-screen");
  const existing = getSelectedScreensList();
  if (!existing.includes(val)) {
    existing.push(val);
    input.value = existing.join(", ");
  }
  e.target.value = "";
  renderSelectedScreenChips();
});

document.getElementById("btn-sync-screens").addEventListener("click", async () => {
  const vCodes = getSelectedVenueCodes();
  if (!vCodes.length) {
    showToast("Select at least one theatre above first to sync its screens", true);
    return;
  }
  const btn = document.getElementById("btn-sync-screens");
  btn.disabled = true;
  btn.textContent = "Syncing...";
  try {
    const res = await api("/api/theatres/screens/sync", {
      method: "POST",
      body: JSON.stringify({
        city: document.getElementById("cat-city").value,
        venue_codes: vCodes,
      }),
    });
    Object.assign(cachedTheatreScreens, res.theatre_screens || {});
    renderScreenDropdown();
    if (res.errors && res.errors.length) {
      showToast(`Synced with warnings: ${res.errors[0]}`, true);
    } else {
      showToast(`Synced screens for ${vCodes.length} theatre(s)`);
    }
  } catch (err) {
    showToast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "Sync Screens";
  }
});

document.getElementById("btn-clear-theatres").addEventListener("click", () => {
  selectedTheatres = new Set();
  document.getElementById("cat-theatre-select").value = "";
  renderTheatreCheckboxes();
  renderScreenDropdown();
});

document.getElementById("w-movie-select").addEventListener("change", (e) => {
  const opt = e.target.selectedOptions[0];
  if (!opt || !opt.value) return;
  document.getElementById("w-url").value = opt.value;
  document.getElementById("cat-movie-select").value = opt.value;
  document.getElementById("w-label").value = opt.dataset.title || "";
});

document.getElementById("w-row-zone").addEventListener("change", (e) => {
  const rowsInput = document.getElementById("w-rows");
  if (e.target.value === "custom") {
    rowsInput.focus();
  } else {
    rowsInput.value = "";
  }
});

document.getElementById("w-rows").addEventListener("input", (e) => {
  if (e.target.value.trim()) {
    document.getElementById("w-row-zone").value = "custom";
  }
});

document.getElementById("w-watch-single-seat").addEventListener("change", (e) => {
  const minEl = document.getElementById("w-min-consec");
  if (e.target.checked) {
    minEl.value = "1";
    minEl.disabled = true;
    if (document.getElementById("w-row-zone").value === "custom") {
      document.getElementById("w-rows").focus();
    }
  } else {
    minEl.disabled = false;
    if (minEl.value === "1") minEl.value = "2";
  }
});

document.getElementById("btn-save-movie").addEventListener("click", async () => {
  const title = document.getElementById("manual-movie-name").value.trim();
  const url = document.getElementById("manual-movie-url").value.trim();
  const city = document.getElementById("cat-city").value;
  if (!title || !url) {
    showToast("Enter both Movie name and BookMyShow URL", true);
    return;
  }
  try {
    const res = await api("/api/catalog/movies", {
      method: "POST",
      body: JSON.stringify({ city, title, url }),
    });
    renderCatalog(res.catalog);
    document.getElementById("manual-movie-name").value = "";
    document.getElementById("manual-movie-url").value = "";
    document.getElementById("w-movie-select").value = url;
    document.getElementById("w-url").value = url;
    document.getElementById("w-label").value = title;
    showToast(`Saved "${title}" to catalog & selected for Watchlist`);
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("cat-city").addEventListener("change", async (e) => {
  try {
    const cat = await api(`/api/catalog?city=${encodeURIComponent(e.target.value)}`);
    renderCatalog(cat);
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("btn-sync-city").addEventListener("click", async () => {
  const city = document.getElementById("cat-city").value;
  const btn = document.getElementById("btn-sync-city");
  btn.disabled = true;
  btn.textContent = "Syncing...";
  try {
    const res = await api("/api/catalog/sync", {
      method: "POST",
      body: JSON.stringify({ city }),
    });
    renderCatalog(res.catalog);
    if (res.warning) {
      showToast(`Partial sync: ${res.warning}`, true);
    } else {
      showToast(`Synced ${res.catalog.movies.length} movies & ${res.catalog.theatres.length} theatres for ${city}`);
    }
  } catch (err) {
    showToast(`Sync failed: ${err.message}`, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "Sync City Data";
  }
});

document.getElementById("cat-movie-select").addEventListener("change", (e) => {
  const opt = e.target.selectedOptions[0];
  if (!opt || !opt.value) return;
  document.getElementById("w-url").value = opt.value;
  document.getElementById("w-movie-select").value = opt.value;
  document.getElementById("w-label").value = opt.dataset.title || "";
});

document.getElementById("cat-theatre-select").addEventListener("change", (e) => {
  const opt = e.target.selectedOptions[0];
  if (!opt || !opt.value) {
    selectedTheatres = new Set();
    renderTheatreCheckboxes();
    renderScreenDropdown();
    return;
  }
  const tName = opt.dataset.name || "";
  if (tName) {
    selectedTheatres.add(tName);
    renderTheatreCheckboxes();
    renderScreenDropdown();
  }
  // Only populate w-url with theatre URL if no movie URL is already chosen
  if (!document.getElementById("w-url").value.trim()) {
    document.getElementById("w-url").value = opt.value;
    document.getElementById("w-label").value = tName;
  }
});

async function openSeatPreview(url) {
  if (!url) {
    showToast("Enter a BookMyShow seat-layout URL first", true);
    return;
  }
  const modal = document.getElementById("seat-modal");
  const body = document.getElementById("seat-modal-body");
  selectedPreviewRows = new Set();
  document.getElementById("seat-modal-title").textContent = "Loading Seat Layout...";
  document.getElementById("seat-modal-sub").textContent = url;
  document.getElementById("seat-modal-selected").textContent = "Click row labels to select target rows";
  body.innerHTML = `<div class="empty-state">Fetching live seat map...</div>`;
  modal.classList.remove("hidden");

  try {
    const data = await api("/api/seat-preview", {
      method: "POST",
      body: JSON.stringify({ url }),
    });
    document.getElementById("seat-modal-title").textContent =
      `${data.movie || "Seat Layout"} — ${data.theatre || ""}`;
    document.getElementById("seat-modal-sub").textContent =
      `${data.screen || "Screen"} | ${data.date || ""} ${data.time_ist || ""} | ${data.total_available}/${data.total_seats} seats available`;

    if (!data.rows || !data.rows.length) {
      body.innerHTML = `<div class="empty-state">No seats rendered for this showtime.</div>`;
      return;
    }
    body.innerHTML = data.rows
      .map((r) => `
        <div class="seat-row-line">
          <button type="button" class="seat-row-btn" onclick="togglePreviewRow('${escapeHtml(r.row)}', this)">${escapeHtml(r.row)}</button>
          <div class="seat-cells">
            ${r.seats.map((s) => `<span class="seat-pill ${s.available ? "avail" : "booked"}">${escapeHtml(s.number)}</span>`).join("")}
          </div>
        </div>
      `)
      .join("");
  } catch (err) {
    body.innerHTML = `<div class="error-banner">${escapeHtml(err.message)}</div>`;
  }
}

function togglePreviewRow(row, btn) {
  if (selectedPreviewRows.has(row)) {
    selectedPreviewRows.delete(row);
    btn.classList.remove("selected");
  } else {
    selectedPreviewRows.add(row);
    btn.classList.add("selected");
  }
  const list = Array.from(selectedPreviewRows);
  document.getElementById("seat-modal-selected").textContent = list.length
    ? `Selected rows: ${list.join(", ")}`
    : "Click row labels to select target rows";
}

function closeSeatModal() {
  document.getElementById("seat-modal").classList.add("hidden");
}

document.getElementById("btn-preview-url").addEventListener("click", () => {
  openSeatPreview(document.getElementById("w-url").value.trim());
});

document.getElementById("btn-apply-rows").addEventListener("click", () => {
  if (selectedPreviewRows.size) {
    document.getElementById("w-rows").value = Array.from(selectedPreviewRows).join(", ");
    showToast("Applied selected rows to Watchlist form");
  }
  closeSeatModal();
});

function renderDatePills() {
  const row = document.getElementById("w-date-pills");
  const label = document.getElementById("w-dates-selected-label");
  const sorted = Array.from(selectedDates).sort();
  label.textContent = sorted.length ? sorted.join(", ") : "All dates";

  const base = new Date();
  const quickDates = [];
  const quickSet = new Set();
  for (let i = 0; i < 7; i++) {
    const d = new Date(base.getFullYear(), base.getMonth(), base.getDate() + i);
    const iso = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    const text = i === 0 ? "Today" : (i === 1 ? "Tomorrow" : d.toLocaleDateString("en-IN", { weekday: "short", day: "numeric", month: "short" }));
    quickDates.push({ iso, text });
    quickSet.add(iso);
  }
  for (const extra of sorted) {
    if (!quickSet.has(extra)) {
      quickDates.push({ iso: extra, text: extra });
    }
  }

  row.innerHTML = quickDates
    .map((qd) => {
      const cls = selectedDates.has(qd.iso) ? "date-pill selected" : "date-pill";
      return `<button type="button" class="${cls}" onclick="toggleWatchDate('${qd.iso}')">${escapeHtml(qd.text)} (${qd.iso.slice(5)})</button>`;
    })
    .join("");
}

function toggleWatchDate(iso) {
  if (selectedDates.has(iso)) {
    selectedDates.delete(iso);
  } else {
    selectedDates.add(iso);
  }
  renderDatePills();
}

document.getElementById("btn-add-custom-date").addEventListener("click", () => {
  const val = document.getElementById("w-date-custom").value;
  if (!val) return;
  selectedDates.add(val);
  document.getElementById("w-date-custom").value = "";
  renderDatePills();
});

document.getElementById("btn-clear-dates").addEventListener("click", () => {
  selectedDates = new Set();
  renderDatePills();
});

renderDatePills();
refreshState();
setInterval(refreshState, 10000);
