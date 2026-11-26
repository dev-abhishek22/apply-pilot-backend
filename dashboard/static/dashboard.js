"use strict";

const state = { page: 1, pages: 1, jobs: [], selectedJob: null, searchTimer: null };
const $ = (selector) => document.querySelector(selector);

const elements = {
  rows: $("#jobRows"),
  loading: $("#loadingState"),
  empty: $("#emptyState"),
  resultCount: $("#resultCount"),
  platform: $("#platformFilter"),
  status: $("#statusFilter"),
  score: $("#scoreFilter"),
  scoreOutput: $("#scoreOutput"),
  search: $("#searchInput"),
  prev: $("#prevPage"),
  next: $("#nextPage"),
  pageLabel: $("#pageLabel"),
  dialog: $("#jobDialog"),
  dialogContent: $("#dialogContent"),
  toast: $("#toast"),
};

function text(value, fallback = "—") {
  const result = String(value ?? "").trim();
  return result || fallback;
}

function el(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

function scoreNumber(value) {
  const number = Number(value || 0);
  return Math.max(0, Math.min(100, Math.round(number <= 1 ? number * 100 : number)));
}

function label(value) {
  return text(value, "unknown").replaceAll("_", " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!response.ok) {
    let message = `Request failed (${response.status})`;
    try { message = (await response.json()).detail || message; } catch (_) {}
    throw new Error(message);
  }
  return response.json();
}

function showToast(message, isError = false) {
  elements.toast.textContent = message;
  elements.toast.classList.toggle("error", isError);
  elements.toast.classList.add("show");
  window.clearTimeout(showToast.timer);
  showToast.timer = window.setTimeout(() => elements.toast.classList.remove("show"), 2800);
}

function statusBadge(status) {
  const badge = el("span", `status-badge status-${status || "unknown"}`, label(status));
  return badge;
}

function platformBadge(platform) {
  return el("span", "platform-badge", text(platform, "Unknown"));
}

function metaLine(job) {
  const wrap = el("div", "job-meta");
  wrap.append(
    el("span", "", text(job.company, "Company not listed")),
    el("span", "", text(job.location, "Location not listed")),
  );
  if (job.posted_days_ago !== null && job.posted_days_ago !== undefined && Number(job.posted_days_ago) >= 0) {
    wrap.append(el("span", "", `${job.posted_days_ago}d ago`));
  }
  return wrap;
}

function scoreRing(job) {
  const value = scoreNumber(job.match_score);
  const wrap = el("div", "score");
  const ring = el("div", "score-ring");
  ring.style.setProperty("--score", value);
  ring.append(el("span", "", `${value}%`));
  wrap.append(ring);
  return wrap;
}

function actionButton(symbol, title, className, handler) {
  const button = el("button", `icon-button ${className || ""}`, symbol);
  button.type = "button";
  button.title = title;
  button.setAttribute("aria-label", title);
  button.addEventListener("click", (event) => {
    event.stopPropagation();
    handler();
  });
  return button;
}

function renderJobs() {
  elements.rows.replaceChildren();
  elements.empty.hidden = state.jobs.length !== 0;
  for (const job of state.jobs) {
    const row = el("tr", "job-row");
    row.tabIndex = 0;
    row.addEventListener("click", () => openDetails(job.id));
    row.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") openDetails(job.id);
    });

    const opportunity = el("td");
    opportunity.append(el("div", "job-title", text(job.title, "Untitled role")), metaLine(job));

    const platform = el("td");
    platform.append(platformBadge(job.platform));

    const match = el("td");
    match.append(scoreRing(job));

    const status = el("td");
    status.append(statusBadge(job.review_status));

    const actions = el("td");
    const actionWrap = el("div", "row-actions");
    actionWrap.append(
      actionButton("☆", "Save job", "save-action", () => updateStatus(job.id, "saved")),
      actionButton("↗", "Open job", "open-action", () => openJob(job)),
      actionButton("×", "Dismiss", "dismiss-action", () => updateStatus(job.id, "dismissed")),
    );
    actions.append(actionWrap);
    row.append(opportunity, platform, match, status, actions);
    elements.rows.append(row);
  }
}

function openJob(job) {
  const url = job.external_apply_url || job.source_url || job.apply_url;
  if (!url) return showToast("No valid job link is available", true);
  window.open(url, "_blank", "noopener,noreferrer");
}

async function updateStatus(jobId, status) {
  try {
    await api(`/api/jobs/${jobId}`, { method: "PATCH", body: JSON.stringify({ status }) });
    showToast(`Job marked ${label(status).toLowerCase()}`);
    await Promise.all([loadJobs(), loadStats()]);
  } catch (error) { showToast(error.message, true); }
}

function queryString() {
  const params = new URLSearchParams({
    page: String(state.page),
    page_size: "25",
    min_score: String(Number(elements.score.value) / 100),
  });
  if (elements.platform.value) params.set("platform", elements.platform.value);
  if (elements.status.value) params.set("status", elements.status.value);
  if (elements.search.value.trim()) params.set("q", elements.search.value.trim());
  return params.toString();
}

async function loadJobs() {
  elements.loading.hidden = false;
  elements.empty.hidden = true;
  try {
    const result = await api(`/api/jobs?${queryString()}`);
    state.jobs = result.items || [];
    state.pages = result.pages || 1;
    state.page = Math.min(result.page || 1, state.pages);
    elements.resultCount.textContent = `${Number(result.total || 0).toLocaleString()} opportunities`;
    elements.pageLabel.textContent = `Page ${state.page} of ${state.pages}`;
    elements.prev.disabled = state.page <= 1;
    elements.next.disabled = state.page >= state.pages;
    renderJobs();
  } catch (error) {
    state.jobs = [];
    renderJobs();
    elements.resultCount.textContent = "Unable to load jobs";
    showToast(error.message, true);
  } finally { elements.loading.hidden = true; }
}

function statValue(stats, keys, fallback = 0) {
  for (const key of keys) {
    if (stats[key] !== undefined) return Number(stats[key] || 0);
    if (stats.by_status && stats.by_status[key] !== undefined) return Number(stats.by_status[key] || 0);
  }
  return fallback;
}

async function loadStats() {
  try {
    const stats = await api("/api/stats");
    const total = statValue(stats, ["total", "total_jobs"]);
    const fresh = statValue(stats, ["new"]);
    const manual = statValue(stats, ["manual_required"]);
    const applied = statValue(stats, ["applied_recent", "applied"]);
    $("#statTotal").textContent = total.toLocaleString();
    $("#statNew").textContent = fresh.toLocaleString();
    $("#statManual").textContent = manual.toLocaleString();
    $("#statApplied").textContent = applied.toLocaleString();

    const platforms = stats.by_platform || stats.platforms || {};
    const names = Array.isArray(platforms) ? platforms : Object.keys(platforms);
    const selected = elements.platform.value;
    elements.platform.replaceChildren(new Option("All platforms", ""));
    for (const name of names.sort()) elements.platform.add(new Option(label(name), name));
    elements.platform.value = selected;
  } catch (error) { showToast(error.message, true); }
}

function appendMetric(grid, name, value) {
  const metric = el("div", "dialog-metric");
  metric.append(el("span", "", name), el("strong", "", text(value)));
  grid.append(metric);
}

async function openDetails(jobId) {
  try {
    const job = await api(`/api/jobs/${jobId}`);
    state.selectedJob = job;
    const content = elements.dialogContent;
    content.replaceChildren();
    content.append(el("p", "eyebrow", `${text(job.platform, "UNKNOWN").toUpperCase()} · ${label(job.apply_mode)}`));
    const title = el("h2", "", text(job.title, "Untitled role"));
    title.id = "dialogTitle";
    content.append(title, el("p", "dialog-company", text(job.company, "Company not listed")));

    const badges = el("div", "dialog-badges");
    badges.append(statusBadge(job.review_status), platformBadge(job.platform));
    if (job.apply_mode === "external") badges.append(el("span", "status-badge status-manual_required", "External apply"));
    content.append(badges);

    const metrics = el("div", "dialog-grid");
    appendMetric(metrics, "Match", `${scoreNumber(job.match_score)}%`);
    appendMetric(metrics, "Location", job.location);
    appendMetric(metrics, "Salary", job.salary);
    appendMetric(metrics, "Experience", job.experience_min !== null && job.experience_min !== undefined ? `${job.experience_min}${job.experience_max ? `–${job.experience_max}` : "+"} years` : "Not listed");
    appendMetric(metrics, "First seen", job.first_seen_at ? new Date(job.first_seen_at).toLocaleDateString() : null);
    appendMetric(metrics, "Posted", Number(job.posted_days_ago) >= 0 ? `${job.posted_days_ago} days ago` : null);
    content.append(metrics);

    content.append(el("h3", "dialog-section-title", "Job description"));
    content.append(el("div", "dialog-description", text(job.description, "No description was captured for this job.")));
    content.append(el("h3", "dialog-section-title", "Private notes"));
    const notes = document.createElement("textarea");
    notes.className = "notes";
    notes.placeholder = "Add interview context, recruiter names, or next steps…";
    notes.value = job.notes || "";
    content.append(notes);

    const actions = el("div", "dialog-actions");
    const open = el("a", "button button-primary", job.apply_mode === "external" ? "Open external application ↗" : "Open job ↗");
    const url = job.external_apply_url || job.source_url || job.apply_url;
    if (url) { open.href = url; open.target = "_blank"; open.rel = "noopener noreferrer"; }
    else { open.setAttribute("aria-disabled", "true"); open.addEventListener("click", (e) => e.preventDefault()); }

    const saveNotes = el("button", "button button-ghost", "Save notes");
    saveNotes.type = "button";
    saveNotes.addEventListener("click", async () => {
      try {
        await api(`/api/jobs/${job.id}`, { method: "PATCH", body: JSON.stringify({ notes: notes.value }) });
        showToast("Notes saved");
      } catch (error) { showToast(error.message, true); }
    });

    const markApplied = el("button", "button button-ghost", "Mark manually applied");
    markApplied.type = "button";
    markApplied.addEventListener("click", async () => {
      try {
        await api(`/api/jobs/${job.id}/mark-applied`, { method: "POST" });
        showToast("Job marked manually applied");
        elements.dialog.close();
        await Promise.all([loadJobs(), loadStats()]);
      } catch (error) { showToast(error.message, true); }
    });

    const dismiss = el("button", "button button-danger", "Dismiss");
    dismiss.type = "button";
    dismiss.addEventListener("click", async () => {
      await updateStatus(job.id, "dismissed");
      elements.dialog.close();
    });
    actions.append(open, saveNotes, markApplied, dismiss);
    content.append(actions);
    elements.dialog.showModal();
  } catch (error) { showToast(error.message, true); }
}

function resetAndLoad() { state.page = 1; loadJobs(); }

elements.platform.addEventListener("change", resetAndLoad);
elements.status.addEventListener("change", resetAndLoad);
$("#filterForm").addEventListener("submit", (event) => {
  event.preventDefault();
  resetAndLoad();
});
elements.score.addEventListener("input", () => {
  elements.scoreOutput.value = `${elements.score.value}%`;
  resetAndLoad();
});
elements.search.addEventListener("input", () => {
  window.clearTimeout(state.searchTimer);
  state.searchTimer = window.setTimeout(resetAndLoad, 280);
});
elements.prev.addEventListener("click", () => { if (state.page > 1) { state.page -= 1; loadJobs(); } });
elements.next.addEventListener("click", () => { if (state.page < state.pages) { state.page += 1; loadJobs(); } });
$("#refreshButton").addEventListener("click", () => Promise.all([loadJobs(), loadStats()]));
$("#dialogClose").addEventListener("click", () => elements.dialog.close());
elements.dialog.addEventListener("click", (event) => { if (event.target === elements.dialog) elements.dialog.close(); });

Promise.all([loadStats(), loadJobs()]);
