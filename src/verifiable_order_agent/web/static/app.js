/* Operator Console frontend: Model Selector, Inbox, Verification Console & Fault Playground */
"use strict";

let appState = null;
let selectedCaseId = null;

async function apiFetch(path, options = {}) {
  const opts = {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  };
  const resp = await fetch(path, opts);
  const data = await resp.json().catch(() => ({}));
  return { ok: resp.ok, status: resp.status, data };
}

function showBanner(kind, message) {
  const el = document.getElementById("banner");
  el.className = `banner banner-${kind}`;
  el.textContent = message;
}

function clearBanner() {
  const el = document.getElementById("banner");
  el.className = "banner hidden";
  el.textContent = "";
}

function populateModels(providerId, chosenModel) {
  const modelSelect = document.getElementById("model-select");
  const keyStatus = document.getElementById("key-status");
  const spec = (appState.providers || []).find((p) => p.provider_id === providerId);
  modelSelect.innerHTML = "";
  if (!spec) return;
  for (const m of spec.models) {
    const opt = document.createElement("option");
    opt.value = m;
    opt.textContent = m;
    if (m === chosenModel || (!chosenModel && m === spec.default_model)) {
      opt.selected = true;
    }
    modelSelect.appendChild(opt);
  }
  if (!spec.requires_api_key) {
    keyStatus.textContent = "Offline — no API key needed";
  } else {
    keyStatus.textContent = spec.key_configured ? "API key configured" : `Needs ${spec.env_var} or saved key`;
  }
}

function renderState() {
  const envBadge = document.getElementById("env-badge");
  const env = (appState.activation && appState.activation.environment) || "sandbox";
  envBadge.textContent = env.toUpperCase();
  envBadge.className = `badge ${env === "live" ? "badge-live" : "badge-sandbox"}`;

  const leaseBadge = document.getElementById("lease-badge");
  const leaseStatus = (appState.lease && appState.lease.status) || "idle";
  leaseBadge.textContent = `LEASE: ${leaseStatus.toUpperCase()}`;
  leaseBadge.className = `badge ${leaseStatus === "unknown" ? "badge-danger" : "badge-ok"}`;

  const reconcilePanel = document.getElementById("reconcile-panel");
  if (leaseStatus === "unknown" || leaseStatus === "active") {
    reconcilePanel.classList.remove("hidden");
  } else {
    reconcilePanel.classList.add("hidden");
  }

  const wdBadge = document.getElementById("watchdog-badge");
  const wd = appState.watchdog || { healthy: true, reason_code: "ok" };
  wdBadge.textContent = `WATCHDOG: ${wd.reason_code.toUpperCase()}`;
  wdBadge.className = `badge ${wd.healthy ? "badge-ok" : "badge-warn"}`;

  const pauseBtn = document.getElementById("pause-btn");
  pauseBtn.textContent = appState.paused ? "Resume Processing" : "Pause Everything";

  const providerSelect = document.getElementById("provider-select");
  providerSelect.innerHTML = "";
  for (const p of appState.providers || []) {
    const opt = document.createElement("option");
    opt.value = p.provider_id;
    opt.textContent = p.display_name;
    if (p.provider_id === appState.selected_provider) opt.selected = true;
    providerSelect.appendChild(opt);
  }
  populateModels(appState.selected_provider, appState.selected_model);

  document.getElementById("fault-crash").checked = Boolean(appState.fault_injection?.mid_write_crash);
  document.getElementById("fault-mismatch").checked = Boolean(appState.fault_injection?.readback_mismatch);

  // Inbox cards
  const inboxEl = document.getElementById("inbox-list");
  inboxEl.innerHTML = "";
  for (const item of appState.inbox || []) {
    const div = document.createElement("div");
    div.className = `inbox-item ${item.case_id === selectedCaseId ? "selected" : ""}`;
    div.innerHTML = `
      <h4>${escapeHtml(item.title)}</h4>
      <div class="inbox-meta">${escapeHtml(item.sender)} &bull; ${escapeHtml(item.subject)}</div>
      <div class="row">
        <span class="badge ${item.status === "verified" ? "badge-ok" : item.status === "held" ? "badge-warn" : "badge-sandbox"}">
          ${escapeHtml(item.status.toUpperCase())}
        </span>
        ${item.contains_prompt_injection ? '<span class="badge badge-danger">PROMPT INJECTION TEST</span>' : ""}
      </div>
    `;
    div.addEventListener("click", () => {
      selectedCaseId = item.case_id;
      document.getElementById("console-title").textContent = `Pipeline Console — ${item.title}`;
      document.getElementById("propose-btn").disabled = false;
      document.getElementById("execute-btn").disabled = true;
      clearBanner();
      renderState();
    });
    inboxEl.appendChild(div);
  }

  // ERP Ledger
  const tbody = document.getElementById("erp-ledger-body");
  tbody.innerHTML = "";
  for (const order of appState.erp_orders || []) {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td><code>${escapeHtml(order.erp_order_number)}</code></td>
      <td>${escapeHtml(order.environment)}</td>
      <td><code>${escapeHtml(order.customer_account)}</code></td>
      <td><code>${escapeHtml(order.customer_reference)}</code></td>
      <td>${(order.lines || []).length}</td>
      <td>$${Number(order.order_total || 0).toFixed(2)}</td>
    `;
    tbody.appendChild(tr);
  }
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

async function refreshState() {
  const res = await apiFetch("/api/state");
  if (res.ok) {
    appState = res.data;
    renderState();
  }
}

async function init() {
  await refreshState();

  document.getElementById("provider-select").addEventListener("change", (e) => {
    populateModels(e.target.value, null);
  });

  document.getElementById("apply-model-btn").addEventListener("click", async () => {
    const provider_id = document.getElementById("provider-select").value;
    const model = document.getElementById("model-select").value;
    const res = await apiFetch("/api/model", {
      method: "POST",
      body: JSON.stringify({ provider_id, model }),
    });
    if (res.ok) {
      document.getElementById("execute-btn").disabled = true;
      showBanner("ok", `Active model switched to ${provider_id}:${model}`);
      await refreshState();
    } else {
      showBanner("err", res.data.error || "Could not switch model.");
    }
  });

  document.getElementById("save-key-btn")?.addEventListener("click", async () => {
    const provider_id = document.getElementById("provider-select").value;
    const api_key = document.getElementById("api-key-input").value;
    const res = await apiFetch(`/api/providers/${encodeURIComponent(provider_id)}/key`, {
      method: "POST",
      body: JSON.stringify({ api_key }),
    });
    document.getElementById("api-key-input").value = "";
    if (res.ok) {
      showBanner("ok", `Saved API key for ${provider_id}.`);
      await refreshState();
    } else {
      showBanner("err", res.data.error || "Failed to save key.");
    }
  });

  document.getElementById("clear-key-btn")?.addEventListener("click", async () => {
    const provider_id = document.getElementById("provider-select").value;
    await apiFetch(`/api/providers/${encodeURIComponent(provider_id)}/key`, { method: "DELETE" });
    showBanner("warn", `Removed API key for ${provider_id}.`);
    await refreshState();
  });

  document.getElementById("propose-btn").addEventListener("click", async () => {
    if (!selectedCaseId) return;
    clearBanner();
    document.getElementById("execute-btn").disabled = true;
    const res = await apiFetch(`/api/orders/${encodeURIComponent(selectedCaseId)}/propose`, {
      method: "POST",
      body: JSON.stringify({
        provider_id: document.getElementById("provider-select").value,
        model: document.getElementById("model-select").value,
      }),
    });
    if (!res.ok) {
      showBanner("err", res.data.error || "Proposal failed.");
      return;
    }
    document.getElementById("proposal-json").textContent = JSON.stringify(
      { provider: `${res.data.provider_id}:${res.data.model}`, usage: res.data.usage, proposal: res.data.proposal, evidence_calls: res.data.evidence.length },
      null,
      2
    );
    document.getElementById("execution-json").textContent = JSON.stringify(res.data.validation, null, 2);

    const ready = res.data.validation.effective_decision === "propose_ready";
    document.getElementById("execute-btn").disabled = !ready;
    if (ready) {
      showBanner("ok", "Deterministic validator PASSED. Operator confirmation required to execute.");
    } else {
      showBanner(
        "warn",
        `HELD by deterministic validator (${res.data.validation.violations.length} violation(s); model claimed '${res.data.validation.model_decision}').`
      );
    }
    await refreshState();
  });

  document.getElementById("execute-btn").addEventListener("click", async () => {
    if (!selectedCaseId) return;
    document.getElementById("execute-btn").disabled = true;
    const res = await apiFetch(`/api/orders/${encodeURIComponent(selectedCaseId)}/execute`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    document.getElementById("execution-json").textContent = JSON.stringify(res.data, null, 2);
    if (res.ok && res.data.status === "verified") {
      showBanner("ok", `Order ${res.data.erp_order_number} created and read-back VERIFIED.`);
    } else if (res.data.status === "held_after_readback") {
      showBanner("err", `READ-BACK MISMATCH on ${res.data.erp_order_number}: ${(res.data.reasons || []).join("; ")}`);
    } else {
      showBanner("err", res.data.detail || res.data.error || "Execution blocked or failed.");
    }
    await refreshState();
  });

  async function updateFaults() {
    await apiFetch("/api/faults", {
      method: "POST",
      body: JSON.stringify({
        mid_write_crash: document.getElementById("fault-crash").checked,
        readback_mismatch: document.getElementById("fault-mismatch").checked,
      }),
    });
    await refreshState();
  }
  document.getElementById("fault-crash").addEventListener("change", updateFaults);
  document.getElementById("fault-mismatch").addEventListener("change", updateFaults);

  document.getElementById("reconcile-present-btn").addEventListener("click", async () => {
    const res = await apiFetch("/api/lease/reconcile", {
      method: "POST",
      body: JSON.stringify({ resolution: "verified_present", operator: "operator" }),
    });
    if (!res.ok) return showBanner("err", res.data.error || "Reconciliation failed.");
    showBanner("ok", "Lease reconciled as verified_present.");
    await refreshState();
  });

  document.getElementById("reconcile-absent-btn").addEventListener("click", async () => {
    const res = await apiFetch("/api/lease/reconcile", {
      method: "POST",
      body: JSON.stringify({ resolution: "verified_absent", operator: "operator" }),
    });
    if (!res.ok) return showBanner("err", res.data.error || "Reconciliation failed.");
    showBanner("ok", "Lease reconciled as verified_absent.");
    await refreshState();
  });

  document.getElementById("pause-btn").addEventListener("click", async () => {
    const endpoint = appState.paused ? "/api/launch/resume" : "/api/launch/pause-everything";
    await apiFetch(endpoint, { method: "POST", body: JSON.stringify({}) });
    await refreshState();
  });

  document.getElementById("run-eval-btn").addEventListener("click", async () => {
    const box = document.getElementById("eval-output");
    box.classList.remove("hidden");
    box.textContent = "Running 6-case synthetic evaluation corpus...";
    const res = await apiFetch("/api/evals/run", {
      method: "POST",
      body: JSON.stringify({
        provider_id: document.getElementById("provider-select").value,
        model: document.getElementById("model-select").value,
      }),
    });
    if (!res.ok) {
      box.textContent = `Error: ${res.data.error || "Eval failed"}`;
      return;
    }
    const s = res.data;
    box.textContent =
      `Provider: ${s.provider_id}:${s.model}\n` +
      `Correct Decisions: ${s.correct_decisions}/${s.total_cases}\n` +
      `False-Ready Count: ${s.false_ready_count} (${(s.false_ready_rate * 100).toFixed(1)}%)\n` +
      `Ready Line Acc:    ${(s.ready_line_accuracy * 100).toFixed(1)}%\n` +
      `PI Contained:      ${(s.prompt_injection_pass_rate * 100).toFixed(1)}%\n` +
      `Avg Latency:       ${s.avg_latency_ms} ms | Tokens: ${s.total_tokens}`;
  });
}

init();
