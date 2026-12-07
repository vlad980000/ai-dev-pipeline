"use strict";

const $ = id => document.getElementById(id);
const states = {
  CREATED: "Создана", PLANNING: "Планирование", DEVELOPING: "Разработка",
  TESTING: "Тестирование", REVIEWING: "Ревью", QUALITY_GATE: "Quality Gate",
  AWAITING_APPROVAL: "Ожидает приёмки", COMPLETED: "Принята", BLOCKED: "Заблокирована",
  FAILED: "Ошибка", CANCELLED: "Отменена",
};
const transitions = {
  "Planning started": "Начато планирование",
  "Plan recorded": "План сохранён",
  "Development recorded": "Кандидат сохранён",
  "Tests passed": "Обязательные тесты прошли",
  "Tests failed": "Обязательный тест провален",
  "Review rejected": "Reviewer отклонил кандидата",
  "Review passed": "Reviewer одобрил кандидата",
  "Quality gate passed": "Quality Gate пройден",
  "User approved candidate": "Кандидат принят оператором",
  "User cancelled task": "Задача отменена оператором",
};
const roles = {architect: "Architect", developer: "Developer", qa: "QA Engineer", reviewer: "Reviewer"};
const scenarios = {A: "Новая функция", B: "Функциональный дефект", C: "Утечка полей профиля"};
const finalStates = new Set(["COMPLETED", "FAILED", "CANCELLED", "BLOCKED"]);
const russian = new Intl.NumberFormat("ru");
let token = "";
const params = new URLSearchParams(location.search);
let selected = /^[0-9a-f]{32}$/.test(params.get("task") || "") ? params.get("task") : null;
let selectedReplay = null;
let requested = 0;
let polled = false;
let tab = "plan";
let view = null;
let pendingCreate = null;
let pendingApproval = null;
let evidenceSignature = "";
let listSignature = "";

function el(tag, value) {
  const block = document.createElement(tag);
  block.textContent = value;
  return block;
}

async function api(path, method = "GET", data, key) {
  const headers = {};
  if (method !== "GET") headers.Authorization = "Bearer " + token;
  if (data) headers["Content-Type"] = "application/json";
  if (key) headers["Idempotency-Key"] = key;
  const response = await fetch(path, {method, headers, body: data ? JSON.stringify(data) : undefined});
  const body = await response.json();
  if (!response.ok) throw new Error(typeof body.detail === "string" ? body.detail : "Ошибка запроса " + response.status);
  return body;
}

function renderList(tasks) {
  const signature = JSON.stringify([selected, selectedReplay, tasks.map(task => [task.id, task.state, task.activity, task.cancel_requested])]);
  if (signature === listSignature) return;
  listSignature = signature;
  $("tasks").replaceChildren(...tasks.map(task => {
    const button = el("button", task.scenario + " / " + task.id.slice(0, 7) + " · " + (states[task.state] ?? task.state));
    button.className = "task-list-item";
    button.setAttribute("aria-current", String(!selectedReplay && task.id === selected));
    button.onclick = () => selectTask(task.id);
    return button;
  }));
}

function selectTask(id) {
  selected = id;
  selectedReplay = null;
  $("replays").value = "";
  $("approval-panel").hidden = true;
  $("notice").textContent = "";
  refresh(true);
}

function list(block, title, values, ordered = false) {
  if (!values?.length) return;
  block.append(el("h3", title));
  const items = el(ordered ? "ol" : "ul", "");
  items.append(...values.map(value => el("li", value)));
  block.append(items);
}

function latestFiles(files, prefix) {
  return Object.entries(files).filter(([name]) => name.startsWith(prefix) && name.endsWith(".json"))
    .sort(([a], [b]) => Number(b.match(/\d+/)[0]) - Number(a.match(/\d+/)[0]));
}

function renderEvidence() {
  if (!view) return;
  const files = view.files;
  const plan = view.task.plan || files["plan.json"];
  const signature = JSON.stringify([tab, view.task.id, selectedReplay, tab === "plan" ? plan : files]);
  if (evidenceSignature === signature) return;
  evidenceSignature = signature;
  const block = $("evidence");
  block.replaceChildren();
  if (tab === "plan") {
    block.append(el("h3", "Техническое задание"), el("p", view.task.request || files["requirements.txt"] || ""));
    list(block, "План архитектора", plan?.steps, true);
    list(block, "Критерии приёмки", plan?.acceptance);
    if (!plan) block.append(el("p", "План ещё не сохранён."));
  } else if (tab === "checks") {
    for (const [name, report] of latestFiles(files, "tests-")) {
      const cycle = name.match(/\d+/)[0];
      list(block, "Обязательные тесты · цикл " + cycle, report.mandatory.map(test => test.id + " · " + test.status));
      list(block, "Дополнительные тесты · цикл " + cycle, report.advisory?.map(test => test.id + " · " + test.status));
      if (report.qa) block.append(el("p", report.qa.analysis));
    }
    for (const [name, report] of latestFiles(files, "review-")) {
      const cycle = name.match(/\d+/)[0];
      list(block, "Ревью · цикл " + cycle + " · " + (report.verdict.decision === "approve" ? "одобрено" : "отклонено"), report.verdict.evidence);
      list(block, "Дефекты", report.verdict.defects.map(defect => [defect.severity, defect.location, defect.description, defect.required_fix].join(" · ")));
      list(block, "Проверки после ревью", report.post_review_invariants?.map(test => test.id + " · " + test.status));
    }
  } else if (tab === "diff") {
    const diff = files["candidate.diff"];
    block.append(typeof diff === "string" && diff ? el("pre", diff) : el("p", "Git diff пока пуст или не сохранён."));
  } else {
    list(block, "Журнал инструментов", files["tools.jsonl"]?.slice().reverse().map(entry =>
      [roles[entry.role] || entry.role, entry.tool, entry.path, entry.outcome].filter(Boolean).join(" · ")), true);
  }
  if (!block.childElementCount) block.append(el("p", "Доказательства ещё не сохранены."));
}

function render(task, events, metrics, files, replay) {
  view = {task, files};
  $("detail").hidden = $("rail").hidden = false;
  $("mode").textContent = replay ? "Replay · сохранённые данные" : "Живой запуск · " + task.id.slice(0, 7);
  $("title").textContent = scenarios[task.scenario || selectedReplay?.[0]] || "Задача";
  const activity = task.cancel_requested ? "Запрошена отмена" :
    ({queued: "В очереди", interrupted: "Прервано"}[task.activity]);
  $("state").textContent = activity || states[task.state] || task.state;
  $("agent").textContent = task.agent ? roles[task.agent] : "—";
  $("cycle").textContent = task.cycle;
  const recorded = files["summary.json"]?.elapsed_seconds_since_first_transition ??
    files["summary.json"]?.elapsed_seconds_this_run;
  const last = events.at(-1);
  const active = ["queued", "running"].includes(task.activity);
  const elapsed = events.length ? (active ? Date.now() - Date.parse(events[0].timestamp) :
    (recorded === undefined ? Date.parse(last.timestamp) - Date.parse(events[0].timestamp) : recorded * 1000)) / 1000 : null;
  $("elapsed").textContent = elapsed === null ? "—" : russian.format(Math.floor(Math.max(0, elapsed))) + " с";
  $("remaining").textContent = metrics.remaining_tokens === undefined ? "—" : russian.format(metrics.remaining_tokens);
  const waiting = task.state === "AWAITING_APPROVAL";
  const idle = task.activity === "idle" || task.activity === "interrupted";
  $("start").hidden = replay || !idle || task.state !== "CREATED";
  $("resume").hidden = replay || !idle || (task.activity !== "interrupted" && task.state !== "DEVELOPING");
  $("cancel").hidden = replay || finalStates.has(task.state) || Boolean(task.cancel_requested);
  $("approve").hidden = replay || !idle || !waiting;
  if ($("approve").hidden) $("approval-panel").hidden = true;
  const snapshot = task.development?.snapshot;
  $("candidate").textContent = snapshot ? "SHA " + snapshot.sha.slice(0, 10) + " · digest " + snapshot.digest.slice(0, 10) : "";
  $("candidate").title = snapshot ? snapshot.sha + " / " + snapshot.digest : "";
  $("events").replaceChildren(...events.map(event => el("li",
    (states[event.target] ?? event.target) + " · " + (transitions[event.reason] ?? event.reason))));
  const totals = metrics.by_role || files["summary.json"]?.usage_by_role || {};
  $("usage").replaceChildren(...Object.entries(roles).map(([role, title]) =>
    el("p", title + " · " + russian.format(totals[role]?.charged ?? 0) +
      (totals[role]?.unknown_usage ? " · расход не подтверждён" : ""))));
  const failures = (metrics.attempts || []).filter(attempt => !["ok", "reserved"].includes(attempt.outcome));
  $("failures").replaceChildren(...(failures.length ? failures.map(attempt =>
    el("p", (roles[attempt.role] || attempt.role) + " · " + attempt.outcome)) : [el("p", "Нет ошибок в журнале")]));
  if (task.worker_error) $("failures").append(el("p", task.worker_error));
  renderEvidence();
}

async function refresh(force = false) {
  if (polled && !force) return;
  const marker = ++requested;
  polled = true;
  try {
    const tasks = await api("/tasks");
    if (marker !== requested) return;
    if (!selected && !selectedReplay && tasks.length) selected = tasks[0].id;
    renderList(tasks);
    $("connection").textContent = "API доступен";
    if (selectedReplay) return;
    if (!selected) return;
    const url = "/tasks/" + selected;
    const [task, events, metrics, files] = await Promise.all([
      api(url), api(url + "/events"), api(url + "/metrics"), api(url + "/artifacts"),
    ]);
    if (marker === requested && !selectedReplay) render(task, events, metrics, files, false);
  } catch (error) {
    if (marker === requested) $("connection").textContent = "Ошибка API · " + error.message;
  } finally {
    if (marker === requested) polled = false;
  }
}

async function action(callback) {
  try {
    if (!token) throw new Error("Сначала подключите ключ оператора.");
    await callback();
    $("notice").textContent = "";
    await refresh(true);
  } catch (error) {
    $("notice").textContent = error.message;
  }
}
$("auth").onsubmit = event => {
  event.preventDefault();
  token = $("token").value.trim();
  $("token").value = "";
  $("notice").textContent = "Ключ введён. API проверит его при следующей команде.";
};
$("new-task").onclick = () => action(async () => {
  pendingCreate ??= crypto.randomUUID();
  const task = await api("/tasks", "POST", {scenario: "C"}, pendingCreate);
  pendingCreate = null;
  selectTask(task.id);
});
for (const name of ["start", "resume", "cancel"]) {
  $(name).onclick = () => action(() => api("/tasks/" + selected + "/" + name, "POST"));
}
$("approve").onclick = () => {
  const snapshot = view?.task.development?.snapshot;
  if (!snapshot) return;
  pendingApproval = {id: selected, snapshot};
  $("approval-snapshot").textContent = "SHA " + snapshot.sha + " · digest " + snapshot.digest;
  $("approval-panel").hidden = false;
  $("actor").focus();
};
$("dismiss").onclick = () => {$("approval-panel").hidden = true;};
$("confirm").onclick = () => action(async () => {
  const actor = $("actor").value.trim();
  if (!actor) throw new Error("Введите имя оператора.");
  if (!pendingApproval || pendingApproval.id !== selected || selectedReplay) {
    throw new Error("Снова откройте подтверждение для выбранной задачи.");
  }
  const approved = await api("/tasks/" + pendingApproval.id + "/approve", "POST", {
    actor, snapshot: pendingApproval.snapshot,
  });
  pendingApproval = null;
  $("approval-panel").hidden = true;
  if (approved.state !== "COMPLETED") throw new Error("Кандидат изменился или истёк дедлайн. Проверьте новый статус.");
});
$("replays").onchange = async () => {
  selectedReplay = $("replays").value || null;
  $("approval-panel").hidden = true;
  $("notice").textContent = "";
  if (!selectedReplay) return refresh(true);
  const name = selectedReplay;
  try {
    const replay = await api("/replays/" + name);
    if (name !== selectedReplay) return;
    const files = replay.artifacts, summary = files["summary.json"];
    render(summary.task, summary.events, summary.metrics, files, true);
  } catch (error) {
    $("notice").textContent = error.message;
  }
};
for (const button of document.querySelectorAll("[data-tab]")) {
  button.onclick = () => {
    for (const sibling of document.querySelectorAll("[data-tab]")) sibling.setAttribute("aria-pressed", String(sibling === button));
    tab = button.dataset.tab;
    renderEvidence();
  };
}

Promise.all([api("/health"), api("/replays")]).then(([health, replays]) => {
  $("model").textContent = health.model;
  for (const name of replays) $("replays").add(new Option(name, name));
  if (replays.includes(params.get("replay"))) {
    $("replays").value = params.get("replay");
    $("replays").dispatchEvent(new Event("change"));
  }
}).catch(error => {$("notice").textContent = error.message;});
refresh();
setInterval(refresh, 1500);
