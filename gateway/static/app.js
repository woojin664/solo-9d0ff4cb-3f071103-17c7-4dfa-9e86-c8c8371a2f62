"use strict";

const els = {
  globalState: document.getElementById("global-state"),
  confirmedMgmt: document.getElementById("confirmed-mgmt"),
  effectiveMgmt: document.getElementById("effective-mgmt"),
  effectiveTag: document.getElementById("effective-tag"),
  businessTarget: document.getElementById("business-target"),
  trialForm: document.getElementById("trial-form"),
  candidateInput: document.getElementById("candidate-input"),
  deadlineInput: document.getElementById("deadline-input"),
  startBtn: document.getElementById("start-btn"),
  limitsHint: document.getElementById("limits-hint"),
  presets: document.getElementById("presets"),
  trialCard: document.getElementById("trial-card"),
  trialPill: document.getElementById("trial-pill"),
  countdown: document.getElementById("countdown"),
  meterFill: document.getElementById("meter-fill"),
  trialId: document.getElementById("trial-id"),
  trialCandidate: document.getElementById("trial-candidate"),
  trialOld: document.getElementById("trial-old"),
  probePath: document.getElementById("probe-path"),
  probeBtn: document.getElementById("probe-btn"),
  probeResult: document.getElementById("probe-result"),
  probeOkPill: document.getElementById("probe-ok-pill"),
  probeSummary: document.getElementById("probe-summary"),
  probeBody: document.getElementById("probe-body"),
  confirmBtn: document.getElementById("confirm-btn"),
  confirmHint: document.getElementById("confirm-hint"),
  cancelBtn: document.getElementById("cancel-btn"),
  businessForm: document.getElementById("business-form"),
  businessInput: document.getElementById("business-input"),
  businessBtn: document.getElementById("business-btn"),
  businessDuringTrial: document.getElementById("business-during-trial"),
  historyBody: document.getElementById("history-body"),
  toast: document.getElementById("toast"),
};

const state = {
  snapshot: null,
  busy: false,
  ticker: null,
  trialStartedAt: 0,
  trialDeadlineMs: 0,
};

// ----------------------------------------------------------------- helpers

let toastTimer = null;
function toast(message, kind = "ok") {
  els.toast.textContent = message;
  els.toast.className = `toast ${kind}`;
  els.toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { els.toast.hidden = true; }, 4200);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let payload = null;
  try { payload = await response.json(); } catch (_) { /* empty body */ }
  if (!response.ok) {
    const message = (payload && (payload.error || payload.message)) || `请求失败（HTTP ${response.status}）`;
    throw new Error(message);
  }
  return payload;
}

function setBusy(flag) {
  state.busy = flag;
  els.startBtn.disabled = flag;
  els.probeBtn.disabled = flag;
  els.cancelBtn.disabled = flag;
  els.businessBtn.disabled = flag;
  if (flag) els.confirmBtn.disabled = true;
}

function fmtTime(epochSeconds) {
  if (!epochSeconds) return "—";
  return new Date(epochSeconds * 1000).toLocaleTimeString("zh-CN", { hour12: false });
}

function escapeHtml(text) {
  return String(text ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

// ----------------------------------------------------------------- rendering

function renderPresets(presets) {
  els.presets.innerHTML = "";
  presets.forEach((preset) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "preset";
    button.innerHTML = `${escapeHtml(preset.name)}<small>${escapeHtml(preset.expect || preset.url)}</small>`;
    button.title = preset.url;
    button.addEventListener("click", () => {
      els.candidateInput.value = preset.url;
      els.candidateInput.focus();
    });
    els.presets.appendChild(button);
  });
}

function renderHistory(history) {
  if (!history || history.length === 0) {
    els.historyBody.innerHTML = '<tr><td colspan="4" class="empty">暂无记录</td></tr>';
    return;
  }
  els.historyBody.innerHTML = history.map((row) => {
    let detail = row.detail || "";
    if (row.target_key === "business_target" && row.new_value) {
      detail = `→ ${row.new_value}`;
    } else if (row.event === "trial_started" || row.event === "trial_probe_success" ||
               row.event === "trial_probe_failed" || row.event === "trial_confirmed") {
      try {
        const parsed = JSON.parse(row.detail || "{}");
        const pieces = [];
        if (parsed.path) pieces.push(`路径 ${parsed.path}`);
        if (parsed.status !== undefined && parsed.status !== null) pieces.push(`HTTP ${parsed.status}`);
        if (parsed.latency_ms !== undefined) pieces.push(`${parsed.latency_ms} ms`);
        if (parsed.deadline_seconds) pieces.push(`时限 ${parsed.deadline_seconds}s`);
        if (parsed.counts_for_confirmation === false) pieces.push("不计入确认");
        if (parsed.error) pieces.push(parsed.error);
        detail = pieces.join(" · ") || row.detail || "";
      } catch (_) { /* keep raw detail */ }
    } else if (row.event === "initialized") {
      detail = row.detail;
    } else if (row.event === "business_target_updated" && row.new_value) {
      detail = `→ ${row.new_value}`;
    }
    return `<tr>
      <td>${escapeHtml(fmtTime(row.created_at))}</td>
      <td><span class="event-badge event-${escapeHtml(row.event)}">${escapeHtml(row.event)}</span></td>
      <td>${escapeHtml(row.target_key || "—")}</td>
      <td>${escapeHtml(detail)}</td>
    </tr>`;
  }).join("");
}

function renderProbe(probe) {
  if (!probe) {
    els.probeResult.hidden = true;
    return;
  }
  els.probeResult.hidden = false;
  els.probeOkPill.className = `pill ${probe.ok ? "pill-ok" : "pill-bad"}`;
  els.probeOkPill.textContent = probe.ok ? (probe.counts_for_confirmation ? "成功" : "成功但未计入") : "失败";
  const latency = probe.latency_ms !== undefined ? `${Number(probe.latency_ms).toFixed(1)} ms` : "";
  const target = `${probe.url || ""} · HTTP ${probe.status ?? "—"} · ${latency}`;
  els.probeSummary.textContent = probe.reason ? `${target} · ${probe.reason}` : target;
  els.probeBody.textContent = probe.body_preview || (probe.error ? `错误：${probe.error}` : "（无响应体）");
}

function applyStatus(status) {
  const active = status.active;
  const trial = status.trial;

  els.confirmedMgmt.textContent = status.management_target;
  els.effectiveMgmt.textContent = status.effective_management_target;
  els.effectiveTag.textContent = active ? "试改中·未保存" : "";
  els.globalState.className = `pill ${active ? "pill-trial" : "pill-ok"}`;
  els.globalState.textContent = active ? "试改进行中" : "正常";

  els.candidateInput.disabled = active || state.busy;
  els.startBtn.disabled = active || state.busy;
  els.startBtn.textContent = active ? "已有进行中的试改" : "开始试改";

  els.trialCard.hidden = !active;
  if (active) {
    els.trialId.textContent = `试改 ${trial.id}`;
    els.trialCandidate.textContent = trial.candidate;
    els.trialOld.textContent = trial.old_target;
    state.trialStartedAt = trial.started_at * 1000;
    state.trialDeadlineMs = trial.expires_at * 1000;
    els.trialPill.textContent = trial.probe_inflight ? "探测中" : "试改中";
    els.probeBtn.disabled = state.busy || trial.probe_inflight;
    els.probeBtn.textContent = trial.probe_inflight ? "探测中…" : "发起探测";
    els.confirmBtn.disabled = state.busy || !trial.can_confirm;
    els.confirmHint.textContent = trial.can_confirm
      ? "探测成功且在限时内，可以确认保存。"
      : (trial.confirm_blocker || "确认前需要一次成功的试改探测。");
    renderProbe(trial.last_probe);
    tick();
  } else {
    stopTicker();
    els.confirmBtn.disabled = true;
    els.probeBtn.disabled = true;
    els.cancelBtn.disabled = true;
  }
}

function tick() {
  if (!state.trialDeadlineMs) return;
  const remaining = Math.max(0, state.trialDeadlineMs - Date.now());
  const total = Math.max(1, state.trialDeadlineMs - state.trialStartedAt);
  els.countdown.textContent = `${(remaining / 1000).toFixed(1)}s`;
  els.countdown.classList.toggle("urgent", remaining <= 10000);
  els.meterFill.style.width = `${Math.min(100, (remaining / total) * 100)}%`;
  if (remaining <= 0) {
    // Let the server produce the authoritative expiry state.
    refreshSoon();
  }
}

function startTicker() {
  stopTicker();
  state.ticker = setInterval(tick, 100);
}
function stopTicker() {
  if (state.ticker) clearInterval(state.ticker);
  state.ticker = null;
}

let refreshTimer = null;
function refreshSoon() {
  if (refreshTimer) return;
  refreshTimer = setTimeout(() => {
    refreshTimer = null;
    refresh();
  }, 300);
}

async function refresh() {
  try {
    const payload = await api("/api/status");
    state.snapshot = payload;
    els.businessTarget.textContent = payload.config.business_target;
    if (document.activeElement !== els.businessInput) {
      els.businessInput.value = payload.config.business_target;
    }
    if (els.limitsHint.textContent === "") {
      const limits = payload.limits;
      els.deadlineInput.min = limits.deadline_min_seconds;
      els.deadlineInput.max = limits.deadline_max_seconds;
      els.limitsHint.textContent =
        `确认时限可设 ${limits.deadline_min_seconds}–${limits.deadline_max_seconds} 秒；探测超时 ${limits.probe_timeout_seconds} 秒。`;
    }
    if (els.presets.childElementCount === 0) {
      renderPresets(payload.presets || []);
    }
    applyStatus(payload.status);
    if (payload.status.active) startTicker(); else stopTicker();
    if (payload.status.active) {
      els.businessDuringTrial.hidden = false;
      els.businessDuringTrial.textContent =
        "管理试改进行中：此处保存的业务入口会独立落库，管理入口回退或超时不会覆盖它。";
    } else {
      els.businessDuringTrial.hidden = true;
    }
    const history = await api("/api/history?limit=20");
    renderHistory(history.history);
  } catch (error) {
    els.globalState.className = "pill pill-bad";
    els.globalState.textContent = "网关不可达";
    toast(error.message, "err");
  }
}

// ------------------------------------------------------------------ actions

els.trialForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const target = els.candidateInput.value.trim();
  const deadline = Number(els.deadlineInput.value);
  if (!target) { toast("请填写试换目标", "err"); return; }
  if (!Number.isFinite(deadline) || deadline <= 0) { toast("确认时限无效", "err"); return; }
  setBusy(true);
  try {
    await api("/api/trials", {
      method: "POST",
      body: JSON.stringify({ target, deadline_seconds: deadline }),
    });
    toast("试改已开始：管理入口临时指向候选目标（尚未保存）");
    await refresh();
  } catch (error) {
    toast(error.message, "err");
  } finally {
    setBusy(false);
    await refresh();
  }
});

els.probeBtn.addEventListener("click", async () => {
  const trial = state.snapshot?.status?.trial;
  if (!trial) { toast("没有进行中的试改", "err"); return; }
  const path = els.probePath.value.trim() || "/";
  setBusy(true);
  try {
    const payload = await api(
      `/mgmt-trial/${encodeURIComponent(trial.id)}/probe?path=${encodeURIComponent(path)}`
    );
    state.snapshot.status = payload.status;
    applyStatus(payload.status);
    renderProbe(payload.probe);
    if (payload.probe.ok && payload.probe.counts_for_confirmation) {
      toast("探测成功，可在限时内确认保存");
    } else if (payload.probe.ok) {
      toast(`目标有应答，但${payload.probe.reason || "未计入确认"}`, "err");
    } else {
      toast(payload.probe.error ? `探测失败：${payload.probe.error}` : "探测失败", "err");
    }
    await refresh();
  } catch (error) {
    toast(error.message, "err");
    await refresh();
  } finally {
    setBusy(false);
  }
});

els.confirmBtn.addEventListener("click", async () => {
  const trial = state.snapshot?.status?.trial;
  if (!trial) return;
  if (!trial.can_confirm) { toast(trial.confirm_blocker || "当前不可确认", "err"); return; }
  setBusy(true);
  try {
    await api(`/api/trials/${encodeURIComponent(trial.id)}/confirm`, { method: "POST" });
    toast("已确认并保存新的管理入口目标");
    await refresh();
  } catch (error) {
    toast(error.message, "err");
    await refresh();
  } finally {
    setBusy(false);
  }
});

els.cancelBtn.addEventListener("click", async () => {
  const trial = state.snapshot?.status?.trial;
  if (!trial) return;
  setBusy(true);
  try {
    await api(`/api/trials/${encodeURIComponent(trial.id)}/cancel`, { method: "POST" });
    toast("已取消试改，管理入口恢复上次保存的目标");
    await refresh();
  } catch (error) {
    toast(error.message, "err");
    await refresh();
  } finally {
    setBusy(false);
  }
});

els.businessForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const target = els.businessInput.value.trim();
  if (!target) { toast("请填写业务入口目标", "err"); return; }
  setBusy(true);
  try {
    const payload = await api("/api/config/business", {
      method: "POST",
      body: JSON.stringify({ target }),
    });
    const during = payload.result.during_trial;
    toast(during ? "业务入口已保存（试改进行中，不受管理回退影响）" : "业务入口已保存");
    await refresh();
  } catch (error) {
    toast(error.message, "err");
  } finally {
    setBusy(false);
    await refresh();
  }
});

// Initial load and light polling while a trial is open.
refresh();
setInterval(() => {
  if (document.hidden) return;
  if (state.snapshot?.status?.active) refresh();
}, 2000);
