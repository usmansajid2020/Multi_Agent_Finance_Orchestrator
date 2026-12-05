const $ = (selector) => document.querySelector(selector);
const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const displayDate = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric" });

let allTransactions = [];
let toastTimer;

async function request(path, options = {}) {
  const response = await fetch(path, {
    headers: options.body ? { "Content-Type": "application/json" } : {},
    ...options,
  });
  const data = await response.json();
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
  $("#balance").textContent = money.format(overview.balance);
  $("#expenses").textContent = money.format(overview.monthlyExpenses);
  $("#transaction-count").textContent = String(overview.transactionCount);
  $("#pending-count").textContent = `${overview.pendingCount} pending`;
  $("#budget-count").textContent = String(overview.budgetCount);
  $("#account-name").textContent = `${overview.accountName} · ${overview.currency}`;
  $("#month-label").textContent = `${overview.month} · posted expenses`;
  $("#budget-period").textContent = overview.month;
}

async function loadTransactions() {
  const result = await request("/api/transactions?limit=100");
  allTransactions = result.transactions;
  renderTransactions();
}

function renderTransactions() {
  const query = $("#search").value.trim().toLowerCase();
  const transactions = allTransactions.filter((item) => item.merchant.toLowerCase().includes(query));
  const body = $("#transactions");
  body.replaceChildren();

  if (!transactions.length) {
    const row = document.createElement("tr");
    const cell = node("td", "empty-cell", allTransactions.length ? "No matching transactions." : "No transactions yet. Add one above to get started.");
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
      row.append(status);
      const amount = transaction.kind === "expense" ? -transaction.amount : transaction.amount;
      row.append(node("td", "right amount", money.format(amount)));
      body.append(row);
    }
  }
  $("#table-caption").textContent = `${transactions.length} of ${allTransactions.length} transactions`;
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
    if (percentage >= 100) bar.classList.add("over");
    else if (percentage >= 80) bar.classList.add("watch");
    track.append(bar);
    row.append(heading, track);
    list.append(row);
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
    await Promise.all([loadOverview(), loadTransactions(), loadBudgets()]);
    notify("Transaction saved.");
  } catch (error) {
    notify(error.message, true);
  }
});

$("#budget-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = Object.fromEntries(new FormData(form));
  try {
    await request("/api/budgets", { method: "POST", body: JSON.stringify(data) });
    form.reset();
    await Promise.all([loadOverview(), loadBudgets()]);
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
    await Promise.all([loadOverview(), loadBudgets()]);
    notify("Finance review completed.");
  } catch (error) {
    notify(error.message, true);
  } finally {
    button.disabled = false;
    button.innerHTML = 'Run finance review <span>✳</span>';
  }
});

$("#search").addEventListener("input", renderTransactions);
$("#refresh").addEventListener("click", () => refresh().then(() => notify("Finance data refreshed.")).catch((error) => notify(error.message, true)));

async function refresh() {
  await Promise.all([loadOverview(), loadTransactions(), loadBudgets()]);
}

$("#transaction-form").elements.date.value = new Date().toISOString().slice(0, 10);
refresh().catch((error) => notify(error.message, true));
