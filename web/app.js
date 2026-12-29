const $ = (selector) => document.querySelector(selector);
let money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
let transactionTotal = 0;
let searchTimer;

function setCurrency(currency) {
  try {
    money = new Intl.NumberFormat(undefined, { style: "currency", currency });
  } catch {
    money = new Intl.NumberFormat(undefined, { style: "currency", currency: "USD" });
  }
  document.querySelectorAll("[data-currency-label]").forEach((element) => {
    element.textContent = element.dataset.currencyLabel.replace("{currency}", currency);
  });
}
const displayDate = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric" });

let allTransactions = [];
let toastTimer;

async function request(path, options = {}, retry = true) {
  const headers = { ...(options.body ? { "Content-Type": "application/json" } : {}), ...(options.headers || {}) };
  const token = sessionStorage.getItem("financeApiToken");
  if (token) headers.Authorization = `Bearer ${token}`;
  const response = await fetch(path, { ...options, headers });
  const data = await response.json().catch(() => ({}));
  if (response.status === 401 && retry) {
    const supplied = window.prompt("Enter the finance API token for this session:");
    if (supplied) {
      sessionStorage.setItem("financeApiToken", supplied);
      return request(path, options, false);
    }
  }
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status}).`);
  return data;
}

function notify(message, error = false) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.classList.toggle("error", error);
  toast.classList.add("visible");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove("visible"), 3000);
}

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  element.textContent = text;
  return element;
}

async function loadOverview() {
  const overview = await request("/api/overview");
  setCurrency(overview.currency || "USD");
  $("#balance").textContent = money.format(overview.balance);
  $("#expenses").textContent = money.format(overview.monthlyExpenses);
  $("#transaction-count").textContent = String(overview.transactionCount);
  $("#pending-count").textContent = `${overview.pendingCount} pending`;
  $("#budget-count").textContent = String(overview.budgetCount);
  $("#account-name").textContent = `${overview.accountName} · ${overview.currency}`;
  $("#month-label").textContent = `${overview.month} · posted expenses`;
  $("#budget-period").textContent = overview.month;
  renderCashflow(overview.monthlyTrend);
}

async function loadTransactions() {
  const params = new URLSearchParams({ limit: "100" });
  const search = $("#search").value.trim();
  const category = $("#category-filter").value;
  const status = $("#status-filter").value;
  const dateFrom = $("#date-from").value;
  const dateTo = $("#date-to").value;
  if (search) params.set("search", search);
  if (category) params.set("category", category);
  if (status) params.set("status", status);
  if (dateFrom) params.set("from", dateFrom);
  if (dateTo) params.set("to", dateTo);
  const exportParams = new URLSearchParams();
  if (dateFrom) exportParams.set("from", dateFrom);
  if (dateTo) exportParams.set("to", dateTo);
  $("#export-csv").href = `/api/transactions/export${exportParams.size ? `?${exportParams}` : ""}`;
  const result = await request(`/api/transactions?${params}`);
  allTransactions = result.transactions;
  transactionTotal = result.total ?? allTransactions.length;
  const selectedCategory = $("#category-filter").value;
  const existingCategories = [...$("#category-filter").options].map((option) => option.value).filter(Boolean);
  const categories = [...new Set([...existingCategories, ...allTransactions.map((transaction) => transaction.category)])].sort();
  const categoryFilter = $("#category-filter");
  categoryFilter.replaceChildren(node("option", "", "All categories"));
  categoryFilter.options[0].value = "";
  for (const category of categories) {
    const option = node("option", "", category.replaceAll("_", " "));
    option.value = category;
    categoryFilter.append(option);
  }
  categoryFilter.value = categories.includes(selectedCategory) ? selectedCategory : "";
  renderTransactions();
}

function renderTransactions() {
  const transactions = allTransactions;
  const body = $("#transactions");
  body.replaceChildren();

  if (!transactions.length) {
    const row = document.createElement("tr");
    const cell = node("td", "empty-cell", transactionTotal ? "No matching transactions." : "No transactions yet. Add one above to get started.");
    cell.colSpan = 5;
    row.append(cell);
    body.append(row);
  } else {
    for (const transaction of transactions) {
      const row = document.createElement("tr");
      const merchant = document.createElement("td");
      const merchantLabel = node("span", "merchant-label", "");
      merchantLabel.append(node("span", "merchant-icon", transaction.merchant.slice(0, 1).toUpperCase()));
      merchantLabel.append(node("span", "", transaction.merchant));
      merchant.append(merchantLabel);
      row.append(merchant);
      row.append(node("td", "", transaction.category.replaceAll("_", " ")));
      row.append(node("td", "", displayDate.format(new Date(`${transaction.date}T12:00:00`))));

      const status = document.createElement("td");
      status.append(node("span", `status-tag ${transaction.status}`, transaction.status));
      if (transaction.status === "pending") {
        const postButton = node("button", "post-button", "Mark posted");
        postButton.type = "button";
        postButton.dataset.postTransaction = transaction.id;
        postButton.setAttribute("aria-label", `Mark ${transaction.merchant} as posted`);
        status.append(postButton);
      }
      const deleteButton = node("button", "post-button", "Delete");
      deleteButton.type = "button";
      deleteButton.dataset.deleteTransaction = transaction.id;
      deleteButton.setAttribute("aria-label", `Delete ${transaction.merchant} transaction`);
      status.append(deleteButton);
      row.append(status);
      const amount = transaction.kind === "expense" ? -transaction.amount : transaction.amount;
      row.append(node("td", "right amount", money.format(amount)));
      body.append(row);
    }
  }
  $("#table-caption").textContent = `Showing ${transactions.length} of ${transactionTotal} transactions`;
}

function renderCashflow(months) {
  const container = $("#cashflow-chart");
  container.replaceChildren();
  if (!Array.isArray(months) || !months.length) {
    container.append(node("p", "empty-note", "No monthly activity yet. Add transactions to build your cash-flow history."));
    return;
  }
  const namespace = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(namespace, "svg");
  svg.setAttribute("viewBox", "0 0 720 190");
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("aria-hidden", "true");

  const maximum = Math.max(1, ...months.flatMap((month) => [month.income, month.expenses]));
  const chartTop = 13;
  const chartHeight = 137;
  const baseline = chartTop + chartHeight;
  for (let index = 0; index < 4; index += 1) {
    const y = chartTop + (chartHeight / 3) * index;
    const gridLine = document.createElementNS(namespace, "line");
    gridLine.setAttribute("x1", "32");
    gridLine.setAttribute("x2", "710");
    gridLine.setAttribute("y1", String(y));
    gridLine.setAttribute("y2", String(y));
    gridLine.setAttribute("stroke", "#edf1ee");
    gridLine.setAttribute("stroke-dasharray", "3 5");
    svg.append(gridLine);
  }

  const groupWidth = 680 / months.length;
  months.forEach((month, index) => {
    const center = 42 + groupWidth * index + groupWidth / 2;
    for (const [offset, key, color] of [
      [-14, "income", "#78a889"],
      [10, "expenses", "#d9a36e"],
    ]) {
      const bar = document.createElementNS(namespace, "rect");
      const height = month[key] > 0 ? Math.max(2, (month[key] / maximum) * chartHeight) : 0;
      bar.setAttribute("x", String(center + offset));
      bar.setAttribute("y", String(baseline - height));
      bar.setAttribute("width", "17");
      bar.setAttribute("height", String(height));
      bar.setAttribute("rx", "3");
      bar.setAttribute("fill", color);
      bar.setAttribute("opacity", ".92");
      const title = document.createElementNS(namespace, "title");
      title.textContent = `${month.month} ${key}: ${money.format(month[key])}`;
      bar.append(title);
      svg.append(bar);
    }
    const [year, monthNumber] = month.month.split("-").map(Number);
    const label = document.createElementNS(namespace, "text");
    label.setAttribute("x", String(center + 4));
    label.setAttribute("y", "177");
    label.setAttribute("text-anchor", "middle");
    label.setAttribute("fill", "#87958c");
    label.setAttribute("font-size", "10");
    label.textContent = new Intl.DateTimeFormat("en-US", { month: "short" })
      .format(new Date(year, monthNumber - 1, 1));
    svg.append(label);
  });
  container.append(svg);
  const firstMonth = months[0].month;
  const lastMonth = months[months.length - 1].month;
  $("#trend-range").textContent = `${firstMonth} — ${lastMonth}`;
}

async function loadBudgets() {
  const [budgetResponse, overview] = await Promise.all([
    request("/api/budgets"),
    request("/api/overview"),
  ]);
  const amounts = new Map(
    overview.budgetUtilization.map((item) => [item.category, item]),
  );
  const list = $("#budgets");
  list.replaceChildren();
  if (!budgetResponse.budgets.length) {
    list.append(node("p", "empty-note", "Add a budget to track category spending."));
    return;
  }
  for (const budget of budgetResponse.budgets) {
    const spent = amounts.get(budget.category);
    const percentage = spent ? spent.utilizationPercent : 0;
    const row = document.createElement("div");
    row.className = "budget-item";
    const heading = document.createElement("div");
    heading.className = "budget-item-heading";
    heading.append(node("strong", "", budget.category.replaceAll("_", " ")));
    heading.append(node("span", "", `${money.format(spent?.spent || 0)} / ${money.format(budget.limit)}`));
    const track = document.createElement("div");
    track.className = "progress-track";
    const bar = document.createElement("span");
    bar.style.width = `${Math.min(percentage, 100)}%`;
    if (percentage >= (budget.alertPercent ?? 100)) bar.classList.add("over");
    else if (percentage >= (budget.warnPercent ?? 80)) bar.classList.add("watch");
    track.append(bar);
    row.append(heading, track);
    list.append(row);
  }
}

async function loadBudgetAlerts() {
  const { alerts, summary } = await request("/api/budgets/alerts");
  const open = alerts.filter((alert) => alert.status !== "resolved");
  $("#budget-alert-summary").textContent = open.length
    ? `${summary.critical} critical · ${summary.warning} warning`
    : "";
  const list = $("#budget-alerts");
  list.replaceChildren();
  if (!open.length) {
    list.append(node("p", "empty-note", "No budget alerts this month."));
    return;
  }
  for (const alert of open) {
    const row = document.createElement("div");
    row.className = `budget-alert ${alert.level} ${alert.status}`;
    row.append(node("span", "", alert.message));
    if (alert.status === "active") {
      const button = node("button", "secondary-button", "Acknowledge");
      button.type = "button";
      button.addEventListener("click", async () => {
        try {
          await request(`/api/budgets/alerts/${alert.id}/acknowledge`, {
            method: "POST", body: "{}",
          });
          await loadBudgetAlerts();
        } catch (error) {
          notify(error.message, true);
        }
      });
      row.append(button);
    }
    list.append(row);
  }
}

async function loadWorkflowHistory() {
  const { workflows } = await request("/api/workflows");
  const container = $("#workflow-history");
  container.replaceChildren();
  if (!workflows.length) {
    container.append(node("p", "empty-note", "No reviews run yet."));
    return;
  }
  for (const workflow of workflows) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "history-item";
    button.dataset.workflowId = workflow.id;
    const copy = document.createElement("span");
    copy.append(node("strong", "", new Date(workflow.started_at).toLocaleString()));
    copy.append(node("small", "", workflow.id.slice(0, 8)));
    button.append(copy);
    button.append(node("span", `history-status ${workflow.status}`, workflow.status));
    container.append(button);
  }
}

async function loadOrchestratorStatus() {
  const status = await request("/api/agent/status");
  const badge = $("#orchestrator-status");
  const button = $("#orchestrator-submit");
  badge.classList.toggle("not-ready", !status.llm.configured);
  badge.replaceChildren();
  badge.append(node("i", "", ""));
  badge.append(document.createTextNode(status.llm.configured ? " LLM READY" : " LLM NOT CONFIGURED"));
  button.disabled = !status.llm.configured;
  const mcpNames = ["finance", ...status.mcpServers];
  const a2aNames = status.a2aAgents;
  const model = status.llm.configured ? ` · ${status.llm.model}` : "";
  const connections = [
    `LLM${model}`,
    `${mcpNames.length} MCP server${mcpNames.length === 1 ? "" : "s"} (${mcpNames.join(", ")})`,
    `${a2aNames.length} A2A agent${a2aNames.length === 1 ? "" : "s"}${a2aNames.length ? ` (${a2aNames.join(", ")})` : ""}`,
  ];
  if (status.configurationErrors.length) connections.push(status.configurationErrors.join(" "));
  if (!status.llm.configured) connections.push("Set LLM_BASE_URL and LLM_MODEL to enable orchestration.");
  $("#orchestrator-connections").textContent = connections.join(" · ");
}

function showOrchestration(run) {
  const panel = $("#orchestrator-result");
  panel.replaceChildren();
  if (run.answer) {
    const answer = node("p", "orchestrator-answer", run.answer);
    panel.append(answer);
  } else if (run.error) {
    panel.append(node("p", "orchestrator-error", run.error));
  }
  if (run.plan.length) {
    const plan = document.createElement("details");
    plan.className = "event-trace";
    plan.open = true;
    plan.append(node("summary", "", `LLM plan · ${run.plan.length} decisions`));
    for (const decision of run.plan) {
      let description = "Coordinator finished evidence gathering.";
      if (decision.action === "mcp") {
        description = `Call ${decision.tool} with ${JSON.stringify(decision.arguments || {})}`;
      } else if (decision.action === "a2a") {
        description = `Delegate to ${decision.agent}: ${decision.task}`;
      } else if (decision.reason) {
        description = decision.reason;
      }
      const line = document.createElement("div");
      line.className = "event";
      line.append(node("strong", "", decision.action || "decision"));
      line.append(node("span", "", description));
      plan.append(line);
    }
    panel.append(plan);
  }
  const trace = document.createElement("details");
  trace.className = "event-trace";
  trace.open = true;
  trace.append(node("summary", "", `View ${run.events.length} orchestration events`));
  for (const event of run.events) {
    const line = document.createElement("div");
    line.className = `event ${event.status === "failed" ? "failed" : ""}`;
    line.append(node("strong", "", `${event.agent} · ${event.action} · ${event.target}`));
    line.append(node("span", "", event.detail));
    if (event.payload && Object.keys(event.payload).length) {
      const evidence = document.createElement("pre");
      evidence.textContent = JSON.stringify(event.payload, null, 2);
      line.append(evidence);
    }
    trace.append(line);
  }
  panel.append(trace);
}

async function loadOrchestratorHistory() {
  const { runs } = await request("/api/agent/runs");
  const container = $("#orchestrator-history");
  container.replaceChildren();
  if (!runs.length) {
    container.append(node("p", "empty-note", "No orchestrations yet."));
    return;
  }
  for (const run of runs) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "history-item";
    button.dataset.orchestratorRunId = run.id;
    const copy = document.createElement("span");
    copy.append(node("strong", "", run.request));
    copy.append(node("small", "", new Date(run.startedAt).toLocaleString()));
    button.append(copy);
    button.append(node("span", `history-status ${run.status}`, run.status));
    container.append(button);
  }
}

function showReview(workflow) {
  const result = workflow.result;
  const panel = $("#review-result");
  panel.replaceChildren();
  const summary = document.createElement("div");
  summary.className = "review-summary";
  summary.append(node("strong", "", `${result.recommendations.length} items to review`));
  summary.append(node("small", "", `${result.spending.transactionCount} posted expenses · ${result.spending.month}`));
  panel.append(summary);

  for (const item of result.recommendations) {
    const finding = document.createElement("div");
    finding.className = "finding";
    finding.append(node("span", `priority ${item.priority}`, ""));
    const detail = document.createElement("span");
    detail.append(node("strong", "", item.title));
    detail.append(node("small", "", item.detail));
    finding.append(detail);
    panel.append(finding);
  }

  const events = document.createElement("details");
  events.className = "event-trace";
  const traceLabel = node("summary", "", `View ${workflow.events.length} agent steps`);
  events.append(traceLabel);
  for (const event of workflow.events) {
    const line = document.createElement("div");
    line.className = "event";
    line.append(node("strong", "", event.agent.replaceAll("_", " ")));
    line.append(node("span", "", event.message));
    events.append(line);
  }
  panel.append(events);
}

$("#transaction-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = Object.fromEntries(new FormData(form));
  try {
    await request("/api/transactions", { method: "POST", body: JSON.stringify(data) });
    form.reset();
    form.elements.date.value = new Date().toISOString().slice(0, 10);
    await Promise.all([loadOverview(), loadTransactions(), loadBudgets(), loadBudgetAlerts()]);
    notify("Transaction saved.");
  } catch (error) {
    notify(error.message, true);
  }
});

$("#budget-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = Object.fromEntries(new FormData(form));
  for (const field of ["warnPercent", "alertPercent"]) {
    if (data[field] === "") delete data[field];
    else data[field] = Number(data[field]);
  }
  try {
    await request("/api/budgets", { method: "POST", body: JSON.stringify(data) });
    form.reset();
    await Promise.all([loadOverview(), loadBudgets(), loadBudgetAlerts()]);
    notify("Monthly budget saved.");
  } catch (error) {
    notify(error.message, true);
  }
});

$("#run-review").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  button.textContent = "Agents are reviewing…";
  try {
    const workflow = await request("/api/workflows", { method: "POST", body: "{}" });
    showReview(workflow);
    await Promise.all([loadOverview(), loadBudgets(), loadBudgetAlerts(), loadWorkflowHistory()]);
    notify("Finance review completed.");
  } catch (error) {
    notify(error.message, true);
  } finally {
    button.disabled = false;
    button.innerHTML = 'Run finance review <span>✳</span>';
  }
});

$("#search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => loadTransactions().catch((error) => notify(error.message, true)), 250);
});
$("#category-filter").addEventListener("change", () => loadTransactions().catch((error) => notify(error.message, true)));
$("#status-filter").addEventListener("change", () => loadTransactions().catch((error) => notify(error.message, true)));
$("#date-from").addEventListener("change", () => loadTransactions().catch((error) => notify(error.message, true)));
$("#date-to").addEventListener("change", () => loadTransactions().catch((error) => notify(error.message, true)));
$("#transactions").addEventListener("click", async (event) => {
  const postButton = event.target.closest("[data-post-transaction]");
  const deleteButton = event.target.closest("[data-delete-transaction]");
  const button = postButton || deleteButton;
  if (!button) return;
  if (postButton && !window.confirm("Mark this transaction as posted? This only updates the ledger; no payment is sent.")) return;
  if (deleteButton && !window.confirm("Delete this transaction? This removes it and its audit trail from the ledger.")) return;
  button.disabled = true;
  try {
    if (postButton) {
      const id = encodeURIComponent(postButton.dataset.postTransaction);
      await request(`/api/transactions/${id}/post`, { method: "POST", body: "{}" });
      notify("Transaction marked as posted and recorded in its audit trail.");
    } else {
      const id = encodeURIComponent(deleteButton.dataset.deleteTransaction);
      await request(`/api/transactions/${id}`, { method: "DELETE" });
      notify("Transaction deleted from the ledger.");
    }
    await refresh();
  } catch (error) {
    button.disabled = false;
    notify(error.message, true);
  }
});
$("#workflow-history").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-workflow-id]");
  if (!button) return;
  try {
    showReview(await request(`/api/workflows/${encodeURIComponent(button.dataset.workflowId)}`));
  } catch (error) {
    notify(error.message, true);
  }
});
$("#orchestrator-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $("#orchestrator-submit");
  button.disabled = true;
  button.textContent = "Agents are working…";
  try {
    const run = await request("/api/agent/runs", {
      method: "POST",
      body: JSON.stringify({ request: $("#orchestrator-request").value }),
    });
    showOrchestration(run);
    await loadOrchestratorHistory();
    notify("Orchestration completed.");
  } catch (error) {
    notify(error.message, true);
    await loadOrchestratorHistory().catch((historyError) => {
      notify(`Could not refresh orchestration history: ${historyError.message}`, true);
    });
  } finally {
    button.textContent = "Run orchestration ✳";
    button.disabled = $("#orchestrator-status").textContent.includes("NOT CONFIGURED");
  }
});
$("#orchestrator-history").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-orchestrator-run-id]");
  if (!button) return;
  try {
    const id = encodeURIComponent(button.dataset.orchestratorRunId);
    showOrchestration(await request(`/api/agent/runs/${id}`));
  } catch (error) {
    notify(error.message, true);
  }
});
$("#csv-file").addEventListener("change", async (event) => {
  const [file] = event.target.files;
  if (!file) return;
  try {
    const csv = await file.text();
    const response = await request("/api/transactions/import", {
      method: "POST",
      headers: { "Content-Type": "text/csv" },
      body: csv,
    });
    await refresh();
    notify(response.duplicateImport
      ? "This transaction file has already been imported."
      : `${response.imported} transaction${response.imported === 1 ? "" : "s"} imported.`);
  } catch (error) {
    notify(error.message, true);
  } finally {
    event.target.value = "";
  }
});
$("#refresh").addEventListener("click", () => refresh().then(() => notify("Finance data refreshed.")).catch((error) => notify(error.message, true)));

async function refresh() {
  await Promise.all([
    loadOverview(),
    loadTransactions(),
    loadBudgets(),
    loadBudgetAlerts(),
    loadWorkflowHistory(),
    loadOrchestratorStatus(),
    loadOrchestratorHistory(),
  ]);
}

$("#transaction-form").elements.date.value = new Date().toISOString().slice(0, 10);
refresh().catch((error) => notify(error.message, true));

$("#export-csv").addEventListener("click", async (event) => {
  const token = sessionStorage.getItem("financeApiToken");
  if (!token) return;
  event.preventDefault();
  try {
    const response = await fetch(event.currentTarget.href, {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!response.ok) throw new Error(`Export failed (${response.status}).`);
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = "finance-transactions.csv";
    link.click();
    URL.revokeObjectURL(url);
  } catch (error) {
    notify(error.message, true);
  }
});
