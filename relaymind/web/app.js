"use strict";
// Goals, tasks and reviews were partly written by AI models. All text goes in as text, never as HTML.

const POLL_MS = 2000;
/** This address belongs to the computer itself. Any other one was opened from a phone. */
const AT_HOME = ["127.0.0.1", "localhost"].includes(location.hostname);
let key = location.hash.slice(1);
const $ = id => document.getElementById(id);
const shown = {};  // What each part of the page was last built from, so that it changes only with its data.
let page = "projects", selected = null, busy = false, folder = null, state = null, instance = null;

function el(tag, options = {}, ...children) {
  const { dataset, ...rest } = options;
  const node = Object.assign(document.createElement(tag), rest);
  Object.assign(node.dataset, dataset);
  node.append(...children.flat(Infinity).filter(child => child !== null && child !== undefined && child !== false));
  return node;
}

/** Ask the server. A body, even an empty one, makes it a change. */
async function api(path, body) {
  let response;
  try {
    response = await fetch("/api/" + path, { method: body ? "POST" : "GET", body: body && JSON.stringify(body),
      headers: { Authorization: "Bearer " + key } });
  } catch {
    throw new Error(AT_HOME ? "Octopus Relay is not running any more. Start it again."
      : "Your computer does not answer. Look whether it is awake, Octopus Relay is open and Tailscale is on, here and there.");
  }
  const data = await response.json();
  if (!response.ok) throw Object.assign(new Error(data.error), { status: response.status });
  return data;
}

/** Replace the contents of a part if its data changed. Open details, focus and scrolling stay as they were. */
function build(part, data, make) {
  const { now, ...rest } = data, text = JSON.stringify([folder, rest]);
  if (shown[part] === text) return;
  shown[part] = text;
  const target = $(part), open = new Set([...target.querySelectorAll("details[open]")].map(d => d.dataset.key));
  const focus = target.contains(document.activeElement) ? document.activeElement.dataset.key : null;
  const scroll = target.querySelector(".log")?.scrollTop;
  target.replaceChildren(...make(data).flat(Infinity).filter(Boolean));
  for (const details of target.querySelectorAll("details")) details.open = open.has(details.dataset.key);
  if (focus) [...target.querySelectorAll("[data-key]")].find(node => node.dataset.key === focus)?.focus();
  if (scroll) target.querySelector(".log")?.scrollTo(0, scroll);
}

const count = (n, noun) => `${n} ${noun}${n === 1 ? "" : "s"}`;
/** A route is named provider/account/model. The account says little and is shown with the AI services only. */
const service = route => {
  const [provider, account, ...model] = route.split("/");
  if (provider === "manual") return account === "you" ? "you" : `${model.join("/")} (your own chat)`;
  return `${model.join("/")} (${provider})`;
};
const list = items => items.length < 2 ? items.join("") : `${items.slice(0, -1).join(", ")} and ${items.at(-1)}`;

const named = (ids, numbers) => `task${ids.length === 1 ? "" : "s"} ${list(ids.map(id => numbers.get(id)))}`;

function when(seconds) {
  const date = new Date(seconds * 1000), today = date.toDateString() === new Date().toDateString();
  return date.toLocaleString([], today ? { timeStyle: "short" } : { dateStyle: "medium", timeStyle: "short" });
}

// Reasons are codes in the database, such as "quota_exhausted". Those without a sentence here are shown as words.
const REASONS = {
  disabled: "no API key was found", only_reviews: "it only reviews", free_route_unverified: "the review of its free plan is missing or has expired",
  privacy_unverified: "the review of its privacy terms is missing or has expired", cooldown: "it is taking a break",
  answering_another_task: "it is answering another task",
  attempted_this_run: "it already failed in this run", quota_exhausted: "its quota is used up",
  classification_not_approved: "it is not approved for data this private", context_too_large: "the task is too large for it",
  private_data_terms_unverified: "its terms for private data are not reviewed",
  wrote_the_change: "it wrote the change itself", not_asked_again: "it is not asked again", request_exceeds_quota: "one request would exceed its quota",
  access_denied: "it refused the API key", billing_required: "it asked for payment",
  route_safety_violation: "it failed a safety check",
  model_label_mismatch: "the displayed model did not match the reviewed one", model_label_missing: "the reviewed model label was missing",
  model_label_not_unique: "more than one model label was shown", free_indicator_missing: "the free-plan indicator was missing",
  paid_indicator: "a paid-plan indicator was shown", origin_changed: "the page went to another origin",
  dialog: "a browser dialog appeared", popup: "a popup window opened", extra_window: "an extra browser window was open",
  stale_answer: "an old answer was already on the page", stale_completion: "the page was not a fresh conversation",
  multiple_answers: "more than one answer appeared", composer_missing: "the chat input was missing",
  quota_indicator: "a quota wall was shown", blocked_indicator: "a sign-in or block was shown",
  answer_timeout: "the answer took too long", answer_too_large: "the answer was too large",
  profile_busy: "the browser profile was already in use", browser_missing: "the browser was not found",
  browser_unknown: "the browser choice was not known", browser_start_failed: "the browser did not start",
  rate_limit_reset_unknown: "it refused a request and did not say until when",
  no_eligible_route: "no AI service can take it now", check_passed: "the check passed", review_approved: "the reviewer approved",
  review_rejected: "the reviewer found a problem", failed: "the check failed", interrupted: "the run was interrupted",
  answer_not_json: "the answer was cut off or not in the required format",
  rate_limited: "it reached its limit", transient_failure: "it did not answer",
};
Object.assign(REASONS, { plan_proposed: "it proposed a plan", tried_again: "you gave it new tries", auto_retry: "Relay tried again with a hint from the last failure", given_back: "you gave it back to the AI services", goal_listed: "it wrote down what you asked for", result_tried: "it was tried out",
  goal_not_met: "the result still lacks something you asked for", goal_check_wrong_fields: "the answer was not in the required format",
  find_not_found: "it wanted to replace text that is not in the file", timeout: "the check took too long", conflict: "it clashed with accepted work" });
const reason = code => REASONS[code] ?? String(code).replaceAll("_", " ");

const IDLE = ["QUEUED", "RETRY_WAIT", "BLOCKED", "NEEDS_REVIEW"];
const ACTIVE = ["LEASED", "RUNNING", "VALIDATING", "PREPARED"];
const isActive = project => project.running
  || project.working && project.tasks.some(task => ACTIVE.includes(task.state));

/** Return [tone, short label, sentence] for a task. */
function taskState(task, project, numbers) {
  const who = task.worker ? service(task.worker) : "";
  if (ACTIVE.includes(task.state) && !project.working)
    return ["warn", "Interrupted", "Interrupted. The next run continues it."];
  switch (task.state) {
    case "COMMITTED": return ["good", "Done", "Done"];
    case "LEASED": case "RUNNING":
      if (task.kind === "plan") return ["busy", "Planning", `${who} is planning`];
      if (task.kind === "goal") return ["busy", "Comparing", task.acceptance ? `${who} is comparing` : `${who} is reading it`];
      return task.change_checked ? ["busy", "In review", `${who} is reviewing`] : ["busy", "Working", `${who} is working`];
    case "VALIDATING": return ["busy", "Checking", "Checking the answer"];
    case "PREPARED": return ["busy", "Saving", "Saving the result"];
    case "RETRY_WAIT": return ["", "Waiting", task.retry_at ? `Waiting for quota until ${when(task.retry_at)}` : "Waiting for quota"];
    case "BLOCKED": return ["warn", "Blocked", "No AI service can take it"];
    case "NEEDS_REVIEW": return ["warn", "Needs you", "Needs you"];
    case "MANUAL": return ["warn", "With you", "Waiting for your answer"];
    case "QUEUED": {
      if (project.replanning && task.kind === "work") return ["", "Waiting", "Waiting for the new plan"];
      const open = task.needs.filter(id => project.tasks.some(other => other.id === id && other.state !== "COMMITTED"));
      if (open.length) return ["", "Waiting", `Waiting for ${named(open, numbers)}`];
      return task.change_checked ? ["", "Checked", task.review_waiting ? "Waiting for a review" : "Passed its check"] : ["", "Ready", "Ready to start"];
    }
    default: return ["", reason(task.state), reason(task.state)];
  }
}

/** Draw the tasks in columns, each to the right of everything it needs. */
function graph(tasks, project, numbers) {
  const W = 148, H = 44, GAP_X = 52, GAP_Y = 14, NS = "http://www.w3.org/2000/svg";
  const byId = new Map(tasks.map(task => [task.id, task])), column = new Map(), above = new Map();
  for (const task of tasks) {  // They come in order, so all that it needs is already placed.
    column.set(task.id, Math.max(-1, ...task.needs.map(id => column.get(id))) + 1);
    above.set(task.id, new Set(task.needs.flatMap(id => [id, ...above.get(id)])));
  }
  const rows = [], place = new Map();
  for (const task of tasks) {
    const x = column.get(task.id);
    rows[x] = (rows[x] ?? 0) + 1;
    place.set(task.id, [1 + x * (W + GAP_X), 1 + (rows[x] - 1) * (H + GAP_Y)]);
  }
  const make = (tag, attributes, parent, text) => {
    const node = document.createElementNS(NS, tag);
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
    if (text) node.textContent = text;
    parent.append(node);
    return node;
  };
  const width = rows.length * (W + GAP_X) - GAP_X + 2, height = Math.max(...rows) * (H + GAP_Y) - GAP_Y + 2;
  const svg = document.createElementNS(NS, "svg");
  for (const [name, value] of Object.entries({ width, height, role: "img", "aria-label":
    "Order of the tasks. " + tasks.map(task => `Task ${numbers.get(task.id)}` + (task.needs.length
      ? ` needs ${list(task.needs.map(id => numbers.get(id)))}` : " can start right away")).join(". ") }))
    svg.setAttribute(name, value);
  for (const task of tasks) for (const id of task.needs) {
    // Leave out a line that follows from the others.
    if (task.needs.some(other => other !== id && above.get(other).has(id))) continue;
    const [x1, y1] = place.get(id), [x2, y2] = place.get(task.id), a = y1 + H / 2, b = y2 + H / 2, bend = GAP_X / 2;
    make("path", { d: `M${x1 + W} ${a}C${x1 + W + bend} ${a} ${x2 - bend} ${b} ${x2} ${b}` }, svg);
  }
  for (const [id, [x, y]] of place) {
    const [tone, label] = taskState(byId.get(id), project, numbers), group = make("g", { class: tone }, svg);
    make("rect", { x, y, width: W, height: H, rx: 8 }, group);
    make("text", { x: x + 12, y: y + H / 2 + 5 }, group, `${numbers.get(id)}  ${label}`);
  }
  return el("div", { className: "graph", tabIndex: 0, dataset: { key: "graph" } }, svg);
}

/** One short line naming what was wrong with an answer that was turned down. */
const rejectionProblem = item => {
  if (item.review?.verdict === "reject") {
    const problems = (item.review.problems ?? []).map(problem => `${problem.path}: ${problem.problem}`).join("; ").slice(0, 240);
    return `the reviewer said: ${item.review.summary.slice(0, 300)}${problems ? ` (${problems})` : ""}`;
  }
  if (item.status === "INVALID_CHANGE") return `the answer could not be applied: ${reason(item.result)}`;
  if (item.status === "CHECK_FAILED") {
    if (item.result === "timeout") return "the check timed out";
    if (item.result === "memory") return "the check used too much memory";
    return "the check failed";
  }
  return reason(item.result ?? item.status);
};

/** The last useful lines of the check output, kept short for the summary. */
const rejectionOutput = item => {
  const lines = String(item.output ?? "").split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  const useful = lines.filter(line => /error|assert|fail|exception|traceback|not found|missing|invalid|unexpected|timed out|memory/i.test(line));
  return (useful.length ? useful : lines).slice(-2).join(" — ").slice(-260);
};

const rejectionText = item => {
  if (item.explanation) return item.explanation;
  const output = rejectionOutput(item);
  return `${rejectionProblem(item)}${output ? ` — ${output}` : ""}`;
};

const taskFailure = (task, numbers) => {
  const latest = task.rejected?.at(-1);
  return latest ? `Task ${numbers.get(task.id) ?? task.id} (${service(latest.provider)}): ${rejectionText(latest)}` : "";
};

function taskRow(task, project, numbers, work) {
  const replanning = work && project.replanning, newer = task.kind === "plan" && project.replanning;
  const [tone, , sentence] = taskState(task, project, numbers), more = [];
  if (task.state === "COMMITTED") {
    const { author, reviewer } = task.evidence ?? {};
    more.push(el("small", {}, `${author ? `Written by ${service(author)}` : "Accepted"}`
      + `${reviewer ? `, approved by ${service(reviewer)}` : ""}. Commit `, el("code", {}, task.revision.slice(0, 10))));
  }
  const idle = IDLE.includes(task.state), action = (name, onclick, text) =>
    el("button", { type: "button", className: "action plain", dataset: { key: `${name}-${task.id}` }, onclick }, text);
  const waits = task.needs.some(id => project.tasks.some(other => other.id === id && other.state !== "COMMITTED"));
  const buttons = [
    task.kind === "goal" && project.goal_check && task.state === "NEEDS_REVIEW" && [
      action("missing", () => replan(project, missing(project.goal_check).map(item => `- ${item.requirement}`).join("\n")), "Let an AI plan what is missing"),
      action("fine", event => act(event.currentTarget, inFolder(`projects/${project.id}/keep`)), "It is fine like this")],
    task.kind === "goal" && task.acceptance && !project.goal_check && idle && action("fine", event => act(event.currentTarget, inFolder(`projects/${project.id}/keep`)), "Finish without this"),
    task.state === "NEEDS_REVIEW" && action("retry", () => retry(task, project), task.kind === "goal" ? "Compare again" : "Try again"),
    task.review_waiting && idle && !replanning && action("approve", () => approve(task).catch(fail), "Review it yourself"),
    project.coding && task.kind === "work" && !replanning && (task.state === "MANUAL" || idle && !task.change_checked && !waits)
      && action("chat", () => useChat(task, project).catch(fail), task.state === "MANUAL" ? "Paste the answer" : "Use your own AI chat"),
    task.state === "MANUAL" && action("giveback", event => act(event.currentTarget, inFolder(`tasks/${task.id}/giveback`)), "Give it back"),
    project.coding && work && idle && !replanning && action("edit", () => editTask(project, work, numbers, task), "Change"),
    project.coding && work?.length > 1 && idle && !replanning && action("remove", () => removeTask(task), "Remove"),
    newer && idle && action("keep", event => act(event.currentTarget, inFolder(`projects/${project.id}/keep`)), "Keep the old plan"),
  ].filter(Boolean);
  if (buttons.length) more.push(el("div", { className: "buttons" }, buttons));
  if (task.rejected?.length) {
    const latest = task.rejected.at(-1);
    more.push(el("p", { className: "note" }, `Last answer was turned down: ${rejectionText(latest)}`));
    more.push(el("details", { dataset: { key: `rejected-${task.id}` } },
      el("summary", {}, `${count(task.rejected.length, "answer")} turned down`),
      el("ul", {}, task.rejected.map(item => el("li", {}, [
        el("span", {}, `${service(item.provider)}: ${item.explanation ?? rejectionProblem(item)}`),
        item.output && el("pre", {}, item.output),
      ].filter(Boolean))))));
  }
  return el("li", { className: "task" }, el("span", { className: "quiet" }, String(numbers.get(task.id) ?? "")),
    el("p", {}, task.kind === "goal" ? task.acceptance ? "Compare the whole result with your request" : "Write down what you asked for" : task.kind !== "plan" ? task.objective : newer ? `Make a new plan for the rest: ${task.acceptance}` : "Split the goal into tasks"),
    el("span", { className: `state ${tone}` }, sentence), more.length > 0 && el("div", { className: "more" }, more));
}

const EVENTS = {
  PLAN_REQUESTED: () => "Asked for a plan", PAUSED: () => "Paused", RESUMED: () => "Resumed",
  PLAN_ACCEPTED: p => `Plan accepted with ${count(p.tasks, "task")}${p.replaced ? `, which replace ${p.replaced}` : ""}`,
  TASK_ADDED: () => "you added it", TASK_CHANGED: () => "you changed it", TASK_REMOVED: () => "you removed it", PLAN_KEPT: () => "You kept the old plan",
  GOAL_CHECKED: p => p.missing ? `Compared with your request: ${p.missing} of ${count(p.asked, "point")} missing` : "Compared with your request: nothing is missing",
  RESULT_TRIED: p => p.runs ? `Started the result ${count(p.runs + p.games, "time")} to see what happens` : "There was nothing to start",
  GOAL_SETTLED: () => "You took the result as it is",
  FILES_WITHHELD: p => `${count(p.count, "file")} kept on this computer, because of possible secrets`,
  ROUTE_SKIPPED: p => `${service(p.route)} was skipped: ${reason(p.reason)}`,
  TAKEN_OVER: p => `${service(p.provider)} took over after two wrong answers`,
  REBASED: () => "moved on top of newly accepted work", CONFLICT: () => "clashed with accepted work and is done again",
  LEASED: () => null, VALIDATING: () => null, PREPARED: () => null, ACCEPTED: () => null,
  RUNNING: p => `sent to ${p.provider === "mock" ? "the offline worker" : service(p.provider)}`,
  MANUAL: p => p.provider ? `${service(p.provider)}: ${reason(p.reason)}` : "you took it to your own chat",
  COMMITTED: () => "done", NEEDS_REVIEW: p => `stopped and needs you: ${reason(p.reason)}`,
  RETRY_WAIT: p => `waits until ${when(p.retry_at)}`, BLOCKED: p => `blocked: ${reason(p.reason)}`,
  QUEUED: p => p.provider ? `${service(p.provider)}: ${reason(p.reason)}${p.detail ? ` (${reason(p.detail)})` : ""}` : p.reason && reason(p.reason),
};

const missing = check => check.requirements.filter(item => !item.met);

/** What the person asked for, point by point, and whether the result does it. */
function goalCheck(check, outdated) {
  const lacks = missing(check).length;
  return el("section", {}, el("h2", {}, "Compared with your request"),
    el("p", {}, `${lacks ? `${lacks} of ${count(check.requirements.length, "point")} ${lacks === 1 ? "is" : "are"} missing. ` : ""}${check.summary}`),
    outdated && el("p", { className: "quiet" }, "This was before the open tasks. It is compared again after them."),
    el("ul", { className: "rows" }, [...missing(check), ...check.requirements.filter(item => item.met)].map(item =>
      el("li", { className: "task" }, el("span", { ariaHidden: "true", className: "quiet" }, item.met ? "✓" : "✗"), el("p", {}, item.requirement),
        el("span", { className: `state ${item.met ? "good" : "warn"}` }, item.met ? "Done" : "Missing"),
        el("div", { className: "more" }, el("small", {}, item.evidence))))),
    el("small", {}, `Judged by ${service(check.route)}, ${check.tried?.runs.length ? "which saw the code and what happened when it was started" : "which read the code. The result was not started"}.`),
    tryStory(check.tried));
}

const USERS = { good: "A user who knows what they do", thoughtless: "A user who does not think", mistaken: "A user who types wrong things" };

/** What happened when Relay started the result. */
function tryStory(tried) {
  if (!tried?.runs.length) return null;
  const { games } = tried;
  return el("details", { dataset: { key: "tried" } }, el("summary", {}, "How it was tried out"),
    games?.unclear && el("p", {}, `Relay played it ${games.played} times, but could not tell who won: "${games.unclear}" came up more than once in one game.`),
    games && !games.unclear && el("p", {}, `Relay played it ${games.played} times with random entries: ${games.won} won, ${games.lost} lost, ${games.broke} broke. `
      + `A player who does not think won ${games.thoughtless_won} of ${games.thoughtless}.`
      + (games.careful ? ` A player who reads what is shown and reacts to it won ${games.careful_won} of ${games.careful}.` : "")),
    tried.runs.map((run, index) => [el("h3", {}, index === 1 ? "The same once more" : USERS[run.user]),
      el("p", { className: "quiet" }, `${run.command}${run.input && index !== 1 ? `, entered: ${run.input.trimEnd().split("\n").map(line => line || "nothing").join(", ")}` : ""}`),
      el("pre", {}, run.output || "It showed nothing.")]));
}

function eventRow(event, names) {
  const text = EVENTS[event.type] ? EVENTS[event.type](event.payload) : reason(event.type.toLowerCase());
  if (!text) return null;
  const { task } = event.payload, name = task && (names.get(task) ?? "Planning");
  const time = new Date(event.created.replace(" ", "T") + "Z");
  return el("li", {}, el("time", { dateTime: time.toISOString(), title: time.toLocaleString() },
    time.toLocaleTimeString([], { timeStyle: "medium" })), el("span", {}, name ? `${name}: ${text}` : text));
}

/** Who planned the tasks and why like this, with the plans that others proposed. The newest plan comes first. */
function planStory({ plans = [] }) {
  const made = plans.filter(plan => plan.supervisor || plan.proposals.length);
  if (!made.length) return null;
  return el("details", { dataset: { key: "plan" } }, el("summary", {}, "How this plan came about"), made.map(({ version, supervisor, proposal, wish, proposals }) => {
    const several = proposals.length > 1, authors = list(proposals.map(item => service(item.route)));
    return [made.length > 1 && el("h3", {}, version ? `Plan ${version}` : "The next plan"),
      wish && el("p", {}, wish.startsWith("The finished result") ? wish : [el("b", {}, "You asked for: "), wish]),
      several && el("p", {}, `${authors} each proposed a plan, without seeing the others.`),
      supervisor ? el("p", {}, el("b", {}, several ? `${service(supervisor)} decided: ` : `Planned by ${service(supervisor)}: `), proposal.rationale)
        : el("p", {}, "The plan is not decided yet."),
      proposal?.risks.length > 0 && [el("p", {}, el("b", {}, "Open risks it named")), el("ul", {}, proposal.risks.map(risk => el("li", {}, risk)))],
      several && proposals.map(({ route, proposal }) => [el("p", {}, el("b", {}, `Proposed by ${service(route)}`)),
        el("ol", {}, proposal.tasks.map(task => el("li", {}, task.objective)))])];
  }));
}

/** The tasks with each one after all that it needs, and otherwise in the order they were made. */
function inOrder(tasks) {
  const left = [...tasks], done = new Set(), result = [];
  while (left.length) {
    const next = left.findIndex(task => task.needs.every(id => done.has(id) || !left.some(other => other.id === id)));
    const [task] = left.splice(Math.max(0, next), 1);
    done.add(task.id);
    result.push(task);
  }
  return result;
}

const short = (text, length = 80) => text.length > length ? text.slice(0, length - 1) + "…" : text;
const choice = (tasks, numbers) => tasks.map(task => [task.id, `${numbers.get(task.id)}. ${short(task.objective)}`]);

/** Add a task, or change one that is not done. */
function editTask(project, work, numbers, task) {
  const open = work.filter(other => IDLE.includes(other.state)), others = work.filter(other => other !== task);
  ask({ title: task ? "Change this task" : "Add a task", button: task ? "Save" : "Add",
    text: task && (task.change_checked || task.rejected?.length) ? "With a new text, the work so far on this task is dropped and it starts again." : undefined,
    fields: [
      { name: "objective", label: "What should be done?", type: "textarea", required: true, value: task?.objective,
        help: "It goes to the AI services, so leave out anything secret." },
      { name: "acceptance", label: "When is it done?", type: "textarea", value: task?.acceptance },
      { name: "needs", label: "It starts after these tasks", type: "choices", options: choice(others, numbers), value: task ? task.needs : work.map(other => other.id) },
      ...(task ? [] : [{ name: "before", label: "These tasks then wait for it", type: "choices", options: choice(open, numbers), value: [],
        help: "These, and tasks that need them, no longer count in the list above." }]),
    ], send: values => {
      const later = new Set(values.before);  // They come after the new task, so it cannot wait for them.
      if (later.size) for (const other of work) if (other.needs.some(id => later.has(id))) later.add(other.id);
      return api(inFolder(task ? `tasks/${task.id}/edit` : `projects/${project.id}/add`), { ...values, needs: values.needs.filter(id => !later.has(id)) });
    } });
}

const removeTask = task => ask({ title: "Remove this task?", text: task.objective, button: "Remove", fields: [],
  send: () => api(inFolder(`tasks/${task.id}/remove`), {}) });

const replan = (project, wish) => ask({ title: "Let an AI make a new plan?", button: "Make a new plan",
  text: "It replaces all tasks that are not done, and drops the work on them so far. Accepted work stays. Until the new plan is there, no other task starts.",
  fields: [{ name: "wish", label: "What should be different?", type: "textarea", required: true, value: wish,
    help: "It goes to the AI services, so leave out anything secret." }],
  send: values => api(inFolder(`projects/${project.id}/replan`), values) });

function projectPage(project) {
  const work = inOrder(project.tasks.filter(task => task.kind === "work")), planning = project.tasks.find(task => task.kind === "plan" && task.state !== "ACCEPTED");
  project.replanning = Boolean(planning && work.length);
  const numbers = new Map(work.map((task, index) => [task.id, index + 1]));
  const names = new Map([...numbers].map(([id, number]) => [id, `Task ${number}`]));
  for (const { id, objective } of project.removed ?? []) names.set(id, `Earlier task “${short(objective, 40)}”`);
  for (const { id, kind, acceptance } of project.tasks) if (kind === "goal") names.set(id, acceptance ? "Last check" : "Your request");
  const done = work.filter(task => task.state === "COMMITTED").length, complete = !planning && work.length > 0 && done === work.length, finished = complete && !project.goal_open;
  const judging = project.tasks.find(task => task.kind === "goal" && task.state !== "ACCEPTED");
  const active = isActive(project), stuck = project.tasks.filter(task => task.state === "NEEDS_REVIEW");
  const inFlight = active && project.tasks.some(task => ACTIVE.includes(task.state));
  const mine = project.tasks.filter(task => task.state === "MANUAL");
  const held = new Set([...stuck, ...mine].map(task => task.id));  // These, and all that need them, cannot go on.
  for (const task of work) if (planning && held.has(planning.id) && task.state !== "COMMITTED" || task.needs.some(id => held.has(id))) held.add(task.id);
  const over = !active && (!project.goal_open || stuck.length > 0) && project.tasks.every(task => held.has(task.id) || ["COMMITTED", "ACCEPTED"].includes(task.state));
  let status = "Not running";
  if (finished) status = "Finished";
  else if (over) status = mine.length ? "Waiting for your answer" : "Stopped";
  else if (project.paused) status = inFlight ? "Pausing. The request that is on its way may still finish" : "Paused";
  else if (active) status = "Running";
  const [label, action] = project.paused ? ["Resume", "run"] : active ? ["Pause", "pause"] : ["Run", "run"];
  const waiting = active && !inFlight && !project.paused && project.tasks.find(task => task.state === "RETRY_WAIT");
  if (waiting?.retry_at) status = `Waiting for quota until ${when(waiting.retry_at)}`;
  return [
    el("div", { className: "top" },
      el("div", {}, el("h1", { className: project.goal.length > 120 ? "long" : "" }, project.goal), el("p", { className: "quiet" },
        `${status}. ${work.length ? `${done} of ${count(work.length, "task")} done.` : "No tasks yet."} Its data is classed as ${level(project.privacy)}.`),
        el("progress", { max: Math.max(1, work.length), value: done, ariaLabel: "Tasks done" })),
      !over && el("button", { type: "button", className: "action" + (label === "Pause" ? " plain" : ""),
        dataset: { key: "action" }, onclick: event => act(event.currentTarget, inFolder(`projects/${project.id}/${action}`)) }, label)),
    project.error && el("p", { className: "note bad", role: "alert" }, `The run stopped. ${project.error}`),
    stuck.length > 0 && el("p", { className: "note" }, project.replanning ? stuck.includes(planning)
      ? `No usable new plan came back after several tries. ${taskFailure(planning, numbers)} Try again, or keep the old plan.`
      : "A new plan is on its way for the tasks that are not done."
      : stuck.some(task => task.kind === "plan") ? `No usable plan came back after several tries. ${stuck.filter(task => task.kind === "plan").map(task => taskFailure(task, numbers)).filter(Boolean).join("; ")} Try again, or create a new project with a clearer goal or your own steps.`
      : stuck.includes(judging) ? project.goal_check ? "All tasks are done, but the result still lacks something you asked for. Read below what it is, then decide."
        : `All tasks are done, but no usable comparison came back. ${taskFailure(judging, numbers)} Try again, or finish without this.`
      : `Stopped after several wrong answers. ${stuck.map(task => taskFailure(task, numbers) || `Task ${numbers.get(task.id) ?? task.id}`).join("; ")}. The accepted work is kept. ${project.coding ? "Use your own AI chat, or try again with a hint." : "Try again."}`),
    work.length > 1 && el("section", {}, el("h2", {}, "Order of the tasks"), graph(work, project, numbers)),
    el("section", {}, el("h2", {}, "Tasks"), el("ol", { className: "rows" },
      judging && !judging.acceptance && taskRow(judging, project, numbers), planning && taskRow(planning, project, numbers),
      work.map(task => taskRow(task, project, numbers, work)), judging?.acceptance && taskRow(judging, project, numbers)),
      project.coding && work.length > 0 && !planning && el("div", { className: "buttons" },
        el("button", { type: "button", className: "action plain", dataset: { key: "add" }, onclick: () => editTask(project, work, numbers) }, "Add a task"),
        el("button", { type: "button", className: "action plain", dataset: { key: "replan" }, onclick: () => replan(project) }, complete ? "Plan more work with an AI" : "Let an AI plan the rest again"))),
    project.goal_check ? goalCheck(project.goal_check, !complete) : project.expected && el("section", {}, el("h2", {}, "How your request was understood"),
      el("ul", { className: "points" }, project.expected.map(item => el("li", {}, item))),
      el("small", {}, "The finished result is compared with this. Is something wrong or missing? Say so with “Let an AI plan the rest again”.")),
    planStory(project),
    done > 0 && el("section", {}, el("h2", {}, "Accepted work"),
      el("p", {}, project.merged ? "It is in your files." : "Your own files are unchanged. Read the result before you take it over."),
      el("div", { className: "buttons" },
        el("button", { type: "button", className: "action plain", dataset: { key: "read" }, onclick: () => showChanges(project).catch(fail) }, "Read the changes"),
        !project.merged && el("button", { type: "button", className: "action plain", dataset: { key: "merge" }, onclick: () => ask({
          title: "Put the result into your files?", fields: [], button: "Put into my files",
          text: `${finished ? "" : complete ? "The result was not found to do all that you asked for yet. " : "Not all tasks are done yet. "}This merges the accepted work into the current branch of the folder. Passing tests do not prove that it is right, so read it first.`,
          send: async () => {
            const result = await api(inFolder(`projects/${project.id}/merge`), {});
            if (result.backups?.length) alert(`Your local changes were saved as: ${result.backups.join(", ")}. The result was put into your files.`);
          } }) }, "Put into my files")),
      el("small", {}, "With Git: ", el("code", {}, `git merge ${project.ref}`),
        " (unlike the button, this replaces ignored files of the same name without asking)")),
    el("section", {}, el("h2", {}, "What happened"), el("ol", { className: "rows log", tabIndex: 0, dataset: { key: "log" } },
      project.events.map(event => eventRow(event, names)))),
  ];
}

function projectButtons({ projects }) {
  if (!projects.length) return [];
  return projects.map(project => {
    const button = el("button", { type: "button", dataset: { key: `project-${project.id}` },
      onclick: () => { selected = project.id; update(); } }, el("b", {}, project.goal),
      el("small", {}, project.stuck ? "Needs you" : project.tasks && project.done === project.tasks ? "Finished"
        : `${project.tasks ? `${project.done} of ${project.tasks} done` : "No tasks yet"}${project.paused ? ", paused" : project.running ? ", running" : ""}`));
    if (project.id === selected) button.setAttribute("aria-current", "true");
    return button;
  });
}

/** The free services by the most that their terms allow them to see: id, name, where to get a key, and what to know first. */
const TIERS = [
  { level: "private", name: "Private", about: "They promise not to sell your data and not to train on it. They can work on public projects too.", services: [
    ["groq", "Groq", "https://console.groq.com/keys"], ["openrouter", "OpenRouter", "https://openrouter.ai/settings/keys"],
    ["requesty", "Requesty", "https://app.requesty.ai/sign-up"], ["vaaya", "Vaaya", "https://vaaya.ai/free-llm-api/key", "needs a GitHub account that is 90 days old"],
    ["munito", "Munito", "https://console.munito.ai/keys", "in Europe, needs a phone number"],
    ["dlnew", "dl.new", "https://dl.new/keys", "free plan, GitHub sign-in"],
    ["orcarouter", "OrcaRouter", "https://www.orcarouter.ai/console", "50 requests a day"],
    ["axforge", "AxForge", "https://console.axforge.ai/keys", "3M tokens every 30 days; card check, nothing charged"],
    ["aionlabs", "Aion Labs", "https://www.aionlabs.ai/app/api-keys/", "20,000 tokens a day; card check, nothing charged"],
    ["local", "A model on this computer", "", "nothing leaves it"]] },
  { level: "public", name: "Public, never sold", about: "They promise not to sell your data, but may train on it.", services: [
    ["gemini", "Google Gemini", "https://aistudio.google.com/api-keys"],
    ["opentyphoon", "OpenTyphoon", "https://playground.opentyphoon.ai/api-key", "200 requests a minute; free requests improve the model"]] },
  { level: "open", name: "Public, may be sold", about: "They do not promise that they never sell what they get.", services: [
    ["zai", "Z.ai", "https://z.ai/manage-apikey/apikey-list"], ["kilo", "Kilo", "https://app.kilo.ai/profile"], ["zro", "Zro", "https://zro.moonmath.ai"],
    ["runcrate", "Runcrate", "https://www.runcrate.ai/dashboard/api-keys", "needs a GitHub account that is 30 days old"],
    ["flopmesh", "FLOPMesh", "https://flopmesh.com/v1", "testnet; prompts leave public traces"],
    ["derouter", "deRouter", "https://derouter.app", "no key; 10 messages a day, default model only"],
    ["cloudflare", "Cloudflare Workers AI", "https://dash.cloudflare.com/profile/api-tokens", "open only until inference privacy terms are verified; use the account ID as the account; 10,000 neurons a day"],
    ["gonkabroker", "Gonka Broker", "https://app.gonkabroker.com/signup", "1M+ tokens a month; needs a phone number"]] },
];

function quotaRow(name, quota) {
  const base = name.split("@")[0], hours = quota.window_seconds / 3600;
  const span = hours >= 24 && hours % 24 === 0 ? (hours === 24 ? "day" : `${hours / 24} days`)
    : hours >= 1 && hours % 1 === 0 ? (hours === 1 ? "hour" : `${hours} hours`)
    : quota.window_seconds === 60 ? "minute" : `${quota.window_seconds} seconds`;
  const left = Math.max(0, quota.limit - quota.used);
  const label = base === "requests" ? "Requests left" : base === "neurons" ? "Neurons left" : "Tokens left";
  return [el("dt", {}, name.includes("@") ? `${label} (${span})` : label),
    el("dd", {}, `${left.toLocaleString()} of ${quota.limit.toLocaleString()} per ${span}`
      + (quota.used && quota.frees_at ? `. More from ${when(quota.frees_at)}` : ""),
      el("progress", { max: quota.limit, value: left, ariaLabel: `${name} left` }))];
}

/** The name of a privacy level in a sentence. */
const level = name => name === "open" ? "public, also for services that may sell it" : name;
/** What a service may see. Whoever may see public data may see open data too, so that goes without saying. */
const seen = accepts => accepts.includes("public") ? `${list(accepts.filter(name => name !== "open"))} data`
  : accepts.length ? "only projects open to services that may sell data" : "nothing at the moment";

function providerCard(route) {
  let tone = "good", label = "Ready";
  if (route.refusal) [tone, label] = ["warn", `Not used, because ${reason(route.refusal)}`];
  else if (route.disabled_reason) [tone, label] = ["bad", `Stopped, because ${reason(route.disabled_reason)}`];
  else if (route.cooldown_until) [tone, label] = ["warn", `Taking a break until ${when(route.cooldown_until)}`];
  else if (route.answering) [tone, label] = ["busy", "Answering a request"];
  const privacy = route.privacy;
  const off = route.entry?.enabled === false;
  if (off) [tone, label] = ["", "Turned off"];
  const server = route.server;
  if (tone !== "busy" && server?.state === "stopped") [tone, label] = server.failed ? ["warn", "It did not start. Look at its window, then try again"]
    : server.can_start ? ["", "Starts when a project needs it"] : ["warn", "Its model server is not running"];
  if (server?.state === "starting") [tone, label] = ["busy", "Loading the model. This can take a minute"];
  const change = (path, body) => event => act(event.currentTarget, path, body);
  return el("section", { className: "provider" },
    el("div", {}, el("h3", {}, route.model), el("small", {}, `${route.provider}, account ${route.account}`)),
    el("p", { className: `state ${tone}` }, label),
    el("dl", {},
      Object.entries(route.quotas).map(([name, quota]) => quotaRow(name, quota)),
      el("dt", {}, "May see"), el("dd", {}, seen(route.accepts)),
      privacy && [el("dt", {}, "Its terms"), el("dd", {}, [privacy.no_sale ? "does not sell data" : "may sell data",
        privacy.no_training ? "does not train on it" : "training not ruled out",
        privacy.retention_days === null ? "storage time not reviewed"
          : privacy.retention_days === 0 ? "stores nothing" : `stores it for ${count(privacy.retention_days, "day")}`].join(", ")),
        el("dt", {}, "Reviewed"), el("dd", {}, privacy.reference)],
      route.review_ends && [el("dt", {}, "Review ends"), el("dd", {}, when(route.review_ends))],
      route.only_reviews && [el("dt", {}, "Its work"), el("dd", {}, "only reviews")],
      el("dt", {}, "Priority"), el("dd", {}, String(route.priority))),
    el("div", { className: "buttons" },
      server?.state === "stopped" && server.can_start && el("button", { type: "button", className: "action plain", dataset: { key: `start-${route.key}` },
        title: "Opens a window of its own. Close that window to stop the model.", onclick: change("services/start") }, "Start the model"),
      route.disabled_reason && el("button", { type: "button", className: "action plain", dataset: { key: `unpark-${route.key}` },
        onclick: change(inFolder("providers/unpark"), { service: route.key }) }, "Use it again"),
      route.entry && [
        el("button", { type: "button", className: "link", dataset: { key: `edit-${route.key}` },
          onclick: () => route.provider.startsWith("browser-") ? editBrowserService(route.entry, route.key) : editService(route.entry, route.key) }, "Change"),
        el("button", { type: "button", className: "link", dataset: { key: `switch-${route.key}` },
          onclick: change("services", { entry: { ...route.entry, enabled: off }, replaces: route.key }) }, off ? "Turn on" : "Turn off"),
        el("button", { type: "button", className: "link", dataset: { key: `remove-${route.key}` }, onclick: () => ask({
          title: `Remove ${route.model}?`, text: "Your projects keep what it already did. Its API key stays saved on this computer.",
          fields: [], button: "Remove", send: () => api("services/remove", { service: route.key }) }) }, "Remove")]));
}

const addButton = () => state.editable && el("p", { className: "wide" }, el("button", { type: "button", className: "action",
  dataset: { key: "add-service" }, onclick: () => editService() }, "Add an AI service"), " ",
  el("button", { type: "button", className: "action plain", onclick: () => editBrowserService() }, "Add a browser worker"));
/** Offer the model of AI-Companion-Z until it is one of the services. */
const coderOffer = providers => {
  const { can_start, name, ...model } = state.coder ?? {};
  if (!name || providers.some(route => route.entry?.provider === "local" && route.model === model.model)) return null;
  return el("section", { className: "wide" }, el("h2", {}, "Use the AI of your coder"),
    el("p", {}, `AI-Companion-Z is on this computer. Its model ${name} can work on your projects here too, without quotas, and your files stay on this computer.`),
    el("div", { className: "buttons" }, el("button", { type: "button", className: "action", dataset: { key: "add-coder" },
      // It writes first, because it has no quota. The others review.
      onclick: () => editService({ provider: "local", priority: 20, ...model }) }, `Add ${name}`)));
};
/** The services under the most private kind of data that each one is approved for. */
const byTier = providers => {
  const approved = route => route.entry?.privacy.approved_classification ?? route.accepts.at(-1) ?? (route.privacy?.no_sale ? "public" : "open");
  const tier = route => ["open", "public"].includes(approved(route)) ? approved(route) : "private";
  return TIERS.map(({ level, name }) => [name, providers.filter(route => tier(route) === level)]).filter(([, routes]) => routes.length)
    .map(([name, routes]) => [el("h2", { className: "wide" }, name), routes.map(providerCard)]);
};
/** What providers document about identifying accounts, and how collaborators can keep them apart. */
function accountChecksSection(checks) {
  if (!checks?.providers?.length) return null;
  const { stats, advice, providers } = checks;
  const methodTable = el("table", {},
    el("thead", {}, el("tr", {}, ["Method", "Providers", "Which providers"].map(text => el("th", { scope: "col" }, text)))),
    el("tbody", {}, stats.methods.map(method => el("tr", {},
      el("th", { scope: "row" }, method.label),
      el("td", { dataset: { name: "Providers" } }, String(method.count)),
      el("td", { dataset: { name: "Which providers" } }, method.providers.join(", "))))));
  return el("section", { className: "wide compare account-checks" },
    el("h2", {}, "Account checks"),
    el("p", { className: "quiet" }, `${stats.total} providers listed: ${stats.current} current and ${stats.proposed} proposed. `
      + "What their reviewed docs say about identifying or linking accounts. Providers may also use undisclosed fraud, device or behavioral signals."),
    el("div", { className: "method-stats" }, stats.methods.map(method => el("div", { className: "stat" },
      el("strong", {}, String(method.count)), el("span", {}, method.label)))),
    methodTable,
    el("h3", {}, "Shared machine and building rules"),
    el("ul", { className: "points" }, advice.map(text => el("li", {}, text))),
    el("details", { dataset: { key: "account-checks" } }, el("summary", {}, "Show each provider's checks"),
      providers.map(provider => el("details", { dataset: { key: `check-${provider.id}` } },
        el("summary", {}, `${provider.name} (${provider.id}) - ${provider.status}, ${provider.tier}`),
        el("p", {}, el("b", {}, "Account: "), provider.account),
        el("ul", { className: "points" }, provider.checks.map(check => el("li", {}, check))),
        el("p", {}, el("b", {}, "Shared machines: "), provider.shared_machine),
        el("p", { className: "quiet" }, `Sources: ${provider.sources.join(", ")} (reviewed ${provider.reviewed})`)))));
}

const providerPage = ({ providers, comparison, record, outcomes, account_checks }) => providers.length ? [coderOffer(providers), addButton(),
  el("p", { className: "wide quiet" }, "Quotas are the limits in your configuration, minus what this repository used. "
    + "Use elsewhere is not counted."), byTier(providers), comparePage(providers, comparison, record),
  historyPage(providers, outcomes), suggestionsPage(outcomes, providers), accountChecksSection(account_checks),
] : [el("p", { className: "wide" }, "No AI services yet. A project needs at least two different models: one writes and another reviews."), coderOffer(providers), addButton(), accountChecksSection(account_checks)];

const RESULTS = { right_verdict: "judged correctly", missed_fault: "missed the fault", false_alarm: "saw a fault where there is none",
  passed: "solved", failed: "wrong result", timeout: "took too long", memory: "used too much memory" };

/** A cell for each score, such as "5 of 6". Until all are done, it says how many were asked. */
const score = ({ solved, done, all }) => !all ? "Not its work" : done ? `${solved} of ${done}${done < all ? " so far" : ""}` : "None yet";

function comparePage(providers, comparison, record) {
  const routes = comparison?.routes ?? [], all = routes.flatMap(route => route.exercises);
  const done = all.filter(item => item.solved !== null).length, finished = done === all.length;
  const running = comparison?.running && !comparison.paused && !finished;
  const button = (text, onclick, key, plain) => el("button", { type: "button", className: `action${plain ? " plain" : ""}`, dataset: { key }, onclick }, text);
  const begin = () => ask({ title: "Compare the AI models?", button: "Compare them", fields: [],
    text: "Each AI service that is ready gets the same 12 small exercises: 6 to write code and 6 to review a change. One that only reviews gets just those 6. Each exercise takes a request of its free quota, "
      + "often several minutes, and other projects in this folder may have to wait. The exercises are public and contain nothing of yours.",
    send: () => api(inFolder("comparison"), {}) });
  const again = path => event => act(event.currentTarget, inFolder(`projects/${comparison.id}/${path}`));
  const next = all.filter(item => item.state === "RETRY_WAIT" && item.retry_at).map(item => item.retry_at);
  const status = !comparison ? null : finished ? `Compared ${when(comparison.started)}.`
    : `${done} of ${all.length} exercises done. ${running ? next.length && !all.some(item => ACTIVE.includes(item.state))
      ? `Waiting for quota until ${when(Math.min(...next))}.` : "Running." : comparison.paused ? "Paused." : all.some(item => item.state === "BLOCKED")
        ? "Stopped, because no AI service can take the rest now." : "Not running."}`;
  const others = Object.keys(record).filter(key => !routes.some(item => item.route === key));
  const work = key => record[key] ? `${record[key].passed} of ${count(record[key].changes, "change")} passed, ${record[key].accepted} accepted` : "Nothing yet";
  const cell = (name, value) => el("td", { dataset: { name } }, value);
  const table = el("table", {}, el("thead", {}, el("tr", {}, ["Model", "Writes code", "Reviews", "Time per answer", "Tokens per answer", "In your projects"]
    .map(text => el("th", { scope: "col" }, text)))),
    el("tbody", {}, routes.map(item => el("tr", {}, el("th", { scope: "row" }, service(item.route)),
      cell("Writes code", score(item.code)), cell("Reviews", score(item.review)),
      cell("Time per answer", item.seconds === null ? "Unknown" : `${item.seconds < 10 ? item.seconds.toFixed(1) : Math.round(item.seconds)} s`),
      cell("Tokens per answer", item.tokens === null ? "Unknown" : Math.round(item.tokens).toLocaleString()),
      cell("In your projects", work(item.route)))),
    others.map(key => el("tr", {}, el("th", { scope: "row" }, service(key)), ["Writes code", "Reviews", "Time per answer", "Tokens per answer"]
      .map(name => cell(name, "Not compared")), cell("In your projects", work(key))))));
  return el("section", { className: "wide compare" }, el("h2", {}, "How well do they do?"),
    el("p", { className: "quiet" }, "Every model gets the same exercises, and the answers are checked on this computer. "
      + "There are only a few, so a difference of one or two says little."),
    status && el("p", { role: "status" }, status),
    comparison && (comparison.revision ? el("p", { className: "quiet" }, `Version of the exercises: ${comparison.revision}. Only results with the same version can be compared.`)
      : el("p", { className: "note" }, "An older version of Octopus Relay made this comparison, and did not keep its exercises. Its results may come from different versions of them. Compare again for a fair result.")),
    comparison?.error && el("p", { className: "note bad", role: "alert" }, `The comparison stopped. ${comparison.error}`),
    routes.length + others.length > 0 && table,
    routes.length > 0 && el("details", { dataset: { key: "exercises" } }, el("summary", {}, "Show each exercise"),
      routes.map(item => [el("h3", {}, service(item.route)), el("ul", {}, item.exercises.map(({ title, solved, result }) =>
        el("li", { className: solved === null ? "quiet" : solved ? "good" : "bad" }, `${title}: ${solved === null ? "no answer yet" : RESULTS[result] ?? reason(result)}`)))])),
    routes.filter(item => item.exercises.filter(({ result }) => /^answer_(not|wrong)/.test(result)).length > 1).map(item =>
      el("p", { className: "note" }, `Several answers of ${service(item.route)} were not in the required format. That is often a matter of settings: `
        + 'choose Change at the service, then under More settings the other "Form of its answers", and compare again.')),
    finished && comparison && el("p", { className: "quiet" }, "You can act on this with the priority of a service. The highest writes first, "
      + "so give the best reviewer a lower one."),
    el("div", { className: "buttons" }, running ? button("Pause", again("pause"), "compare-pause", true)
      : [comparison && !finished && button("Continue", again("run"), "compare-run"),
        button(comparison ? "Compare again" : "Compare the models", begin, "compare", comparison && !finished)]));
}

const SKILL_NAMES = {
  code: "Writes code", review: "Reviews changes", plan: "Plans tasks", list: "Reads the goal",
  try: "Plans how to try it", goal: "Checks the result", work: "Writes text",
};
const FAILURE_NAMES = {
  invalid_change: "unusable answer", check_failed: "failed the check", review_rejected: "rejected by review",
  timeout: "check timed out", memory: "check used too much memory", invalid_review: "unreadable review",
  invalid_proposal: "unreadable plan", invalid_decision: "unreadable decision", invalid_check: "unreadable answer",
  rate_limited: "rate limited", transient_failure: "did not answer", request_rejected: "request rejected",
  access_denied: "access denied", billing_required: "billing required", route_safety_violation: "route safety",
  interrupted: "interrupted",
};
const failureName = key => FAILURE_NAMES[key] ?? key.replaceAll("_", " ");
const failureList = counts => Object.entries(counts ?? {}).map(([key, number]) => `${number}× ${failureName(key)}`).join(", ");

/** What the kept attempt history says about each AI, with sample sizes and a confidence interval. */
function historyPage(providers, outcomes) {
  const routes = outcomes?.routes ?? {}, min = outcomes?.min_samples ?? 20, rows = [];
  for (const [route, skills] of Object.entries(routes)) {
    for (const skill of Object.keys(SKILL_NAMES).filter(name => skills[name])) {
      const stat = skills[skill];
      const result = !stat.decided ? "No judged answers yet"
        : stat.enough ? `${Math.round(stat.success_rate * 100)}% (${Math.round(stat.low * 100)}–${Math.round(stat.high * 100)}% likely)`
        : `${stat.successes} of ${stat.decided} worked; ${min - stat.decided} more needed`;
      const wrong = failureList(stat.failures_by_reason), silent = failureList(stat.not_answered_by_reason);
      const log = [wrong && `Wrong: ${wrong}`, silent && `No answer: ${silent}`].filter(Boolean).join("; ") || "None";
      rows.push(el("tr", {},
        el("th", { scope: "row" }, service(route)),
        el("td", { dataset: { name: "What" } }, SKILL_NAMES[skill]),
        el("td", { dataset: { name: "Result" } }, result),
        el("td", { dataset: { name: "Failure log" } }, log)));
    }
  }
  return el("section", { className: "wide compare" }, el("h2", {}, "What each AI has done across your folders"),
    el("p", { className: "quiet" }, "Every attempt in your folders is kept, including failures, and counts together over "
      + `time. A success rate is shown after ${min} judged answers; the range is a ${outcomes?.confidence ?? 95}% `
      + "confidence interval. Rate limits and other failures to answer are kept separately and do not count as wrong answers."),
    rows.length ? el("table", {},
      el("thead", {}, el("tr", {}, ["Model", "What", "Result", "Failure log"].map(text => el("th", { scope: "col" }, text)))),
      el("tbody", {}, rows)) : el("p", { className: "quiet" }, "No AI task has been tried in your folders yet."));
}

const evidenceText = stat => {
  const parts = [`${stat.successes} of ${stat.decided} worked (${Math.round(stat.success_rate * 100)}%, `
    + `95% range ${Math.round(stat.low * 100)}–${Math.round(stat.high * 100)}%)`];
  const wrong = failureList(stat.failures_by_reason), silent = failureList(stat.not_answered_by_reason);
  if (wrong) parts.push(`wrong answers: ${wrong}`);
  if (silent) parts.push(`failures to answer: ${silent}`);
  return parts.join("; ");
};

/** Priority changes supported by mature, non-overlapping track records. They are never applied by themselves. */
function suggestionsPage(outcomes, providers) {
  const changes = outcomes?.suggestions ?? [], byKey = new Map(providers.map(route => [route.key, route]));
  return el("section", { className: "wide compare" }, el("h2", {}, "Suggested priority changes"),
    el("p", { className: "quiet" }, "Based on the pooled track record. A change is suggested only when both AIs have "
      + `${outcomes?.min_samples ?? 20} judged answers for that task, their ${outcomes?.confidence ?? 95}% ranges do `
      + "not overlap, and another task does not clearly favor the other AI. Nothing is changed by itself."),
    changes.length ? el("ul", { className: "rows" }, changes.map(item => {
      const entry = byKey.get(item.route)?.entry;
      return el("li", {},
        el("p", {}, "Set ", el("b", {}, service(item.route)), ` priority from ${item.from} to ${item.to}`
          + `, ahead of ${service(item.against)} at ${item.against_priority}.`),
        entry && el("div", { className: "buttons" }, el("button", {
          type: "button", className: "action", dataset: { key: `apply-priority-${item.route}` },
          onclick: event => act(event.currentTarget, inFolder("providers/priority"),
            { service: item.route, from: item.from, to: item.to }) }, "Use this priority")),
        el("ul", { className: "points" }, item.evidence.flatMap(ev => [
          el("li", {}, `${SKILL_NAMES[ev.skill]} — ${service(item.route)}: ${evidenceText(ev.better)}`),
          el("li", {}, `${SKILL_NAMES[ev.skill]} — ${service(item.against)}: ${evidenceText(ev.worse)}`),
        ])));
    })) : el("p", { className: "quiet" }, "No statistically clear priority change yet."));
}

async function act(button, path, body = {}) {
  button.disabled = true;
  try {
    await api(path, body);
    fail();
    await update();
  } catch (error) {
    fail(error);
  } finally {
    button.disabled = false;
  }
}

function fail(error) {
  $("problem").textContent = error?.message ?? "";
  $("problem").hidden = !error;
}

/** Show a form in a dialog. send(values) does the work: if it fails, the form stays open with the reason. */
function ask({ title, text, fields, button, send }) {
  const dialog = $("dialog"), controls = new Map(), problem = el("p", { className: "note bad", role: "alert", hidden: true });
  const values = () => Object.fromEntries([...controls].map(([name, { input }]) =>
    [name, input.choices ? input.choices.filter(box => box.checked).map(box => Number(box.value)) : input.type === "checkbox" ? input.checked : input.type === "number" ? input.valueAsNumber : input.value]));
  const refresh = () => {
    const now = values();
    for (const { field, row, input } of controls.values()) {
      row.hidden = field.show ? !field.show(now) : false;
      input.disabled = row.hidden;  // What is hidden is not asked for either.
    }
  };
  const row = field => {
    const { name, label, type = "text", value, help, options, ...rest } = field;
    const attributes = Object.fromEntries(["required", "placeholder", "min", "max", "autocomplete"].filter(a => a in rest).map(a => [a, rest[a]]));
    const input = type === "select"
      ? el("select", { name }, options.map(function option([id, text]) {
        return Array.isArray(text) ? el("optgroup", { label: id }, text.map(option)) : el("option", { value: id, selected: id === value }, text);
      }))
      : el(type === "textarea" ? "textarea" : "input", { name, ...(type === "textarea" ? {} : { type }), ...attributes,
        ...(type === "checkbox" ? { checked: value === true } : { value: value ?? "" }) });
    if (type === "choices") {
      const boxes = options.map(([id, text]) => [el("input", { type: "checkbox", value: id, checked: value.includes(id) }), text]);
      const group = el("fieldset", { className: "field choices" }, el("legend", {}, label),
        boxes.length ? boxes.map(([box, text]) => el("label", { className: "field check" }, box, el("span", {}, text))) : el("small", {}, "There are none."),
        help && el("small", {}, help));
      controls.set(name, { field, row: group, input: Object.assign(group, { choices: boxes.map(([box]) => box) }) });
      return group;
    }
    if (field.suggestions) input.setAttribute("list", `list-${name}`);
    // The label around it would add the options and the help to its name.
    input.setAttribute("aria-label", label);
    if (help) input.setAttribute("aria-describedby", `help-${name}`);
    const parts = [el("span", {}, label), input, help && el("small", { id: `help-${name}` }, help),
      field.suggestions && el("datalist", { id: `list-${name}` }, field.suggestions.map(value => el("option", { value })))];
    if (type === "checkbox") parts.splice(0, 2, input, parts[0]);
    const node = el("label", { className: type === "checkbox" ? "field check" : "field" }, parts);
    controls.set(name, { field, row: node, input });
    return node;
  };
  const advanced = fields.filter(field => field.advanced);
  const submit = el("button", { className: "action" }, button);
  const form = el("form", { oninput: refresh, onsubmit: async event => {
    event.preventDefault();
    submit.disabled = true;
    problem.hidden = true;
    try {
      await send(values());
      dialog.close();
      fail();
      await update();
    } catch (error) {
      problem.textContent = error.message;
      problem.hidden = false;
      problem.scrollIntoView({ block: "nearest" });
    } finally {
      submit.disabled = false;
    }
  } }, el("h2", { id: "dialog-title" }, title), text && (typeof text === "string" ? el("p", {}, text) : text),
  fields.filter(field => !field.advanced).map(row),
  advanced.length > 0 && el("details", { className: "more-settings" }, el("summary", {}, "More settings"), el("div", {}, advanced.map(row))),
  problem, el("div", { className: "buttons" }, submit,
    el("button", { type: "button", className: "link", onclick: () => dialog.close() }, "Cancel")));
  // A mistake inside closed settings would otherwise stop the form without a word.
  form.addEventListener("invalid", event => { const box = event.target.closest("details"); if (box) box.open = true; }, true);
  dialog.replaceChildren(form);
  refresh();
  if (!dialog.open) dialog.showModal();
}

/** A change as Git writes it, with its added and removed lines in color. */
function changeText({ changes, cut }) {
  const tone = line => /^(diff|index|---|\+\+\+|@@|new file)/.test(line) ? "quiet" : line[0] === "+" ? "good" : line[0] === "-" ? "bad" : "";
  return [cut && el("p", { className: "note" }, "This is only the beginning. Read the rest with Git."),
    el("pre", { tabIndex: 0 }, changes.split("\n").map(line => el("span", { className: tone(line) }, line + "\n")))];
}

async function showChanges(project) {
  const change = await api(inFolder(`projects/${project.id}/changes`)), dialog = $("dialog");
  dialog.replaceChildren(el("div", { className: "changes" }, el("h2", { id: "dialog-title" }, "Accepted changes"), changeText(change),
    el("button", { type: "button", className: "action", onclick: () => dialog.close() }, "Close")));
  dialog.showModal();
}

async function approve(task) {
  const change = await api(inFolder(`tasks/${task.id}/change`));
  ask({ title: "Approve this change?", button: "Approve", fields: [],
    text: el("div", { className: "changes" }, el("p", {}, task.objective), el("p", { className: "quiet" },
      "It passed the check. Your approval replaces the review by a second AI model."), changeText(change)),
    send: () => api(inFolder(`tasks/${task.id}/approve`), { revision: change.revision }) });
}

/** A button that copies text and says so. */
function copyButton(label, text) {
  return el("button", { type: "button", className: "action plain", onclick: async event => {
    const button = event.currentTarget;
    try { await navigator.clipboard.writeText(text()); button.textContent = "Copied"; }
    catch { button.textContent = "Copying is not allowed. Select the text instead"; }
    setTimeout(() => { button.textContent = label; }, 2500);
  } }, label);
}

let lastModel = "";
async function useChat(task, project) {
  const { prompt } = await api(inFolder(`tasks/${task.id}/handover`), {});
  update().catch(fail);
  let problem = "";
  const again = copyButton("Copy the problem for the AI", () =>
    `Your change was checked and does not work yet:\n\n${problem.slice(0, 4000)}\n\nAnswer again with the complete JSON object, based on the original files.`);
  again.hidden = true;
  ask({ title: "Use your own AI chat", button: "Check the answer",
    text: el("div", { className: "field" }, el("p", {}, "1. Copy the prompt into any AI chat. "
      + `It contains the goal and files of this project, which you called ${level(project.privacy)}, so use one that you trust with them.`),
      el("textarea", { readOnly: true, textContent: prompt, ariaLabel: "Prompt" }), el("div", { className: "buttons" }, copyButton("Copy the prompt", () => prompt)),
      el("p", {}, "2. Paste its whole answer below. You can close this and come back later."), again),
    fields: [
      { name: "answer", label: "Answer of the AI", type: "textarea", required: true },
      { name: "model", label: "Which AI model answered?", value: lastModel, required: true, placeholder: "Claude Opus 5",
        help: "The review goes to a different model than this one." },
    ], send: async values => {
      lastModel = values.model;
      const result = await api(inFolder(`tasks/${task.id}/answer`), values);
      if (result.problem === undefined) return;
      problem = result.problem;
      again.hidden = false;
      throw new Error(`The answer does not work yet. ${problem.slice(0, 1800)}`);
    } });
}

const link = (address, text) => el("a", { href: address, target: "_blank", rel: "noopener noreferrer" }, text);

function retry(task, project) {
  const suggested = task.rejected?.at(-1)?.hint ?? "";
  ask({ title: "Try this task again", text: task.kind === "goal" ? "Compare the whole result with your request" : task.kind === "plan" ? "Split the goal into tasks" : task.objective, button: "Try again",
    fields: project.coding ? [{ name: "hint", label: "Hint for the AI", type: "textarea", value: suggested,
      help: suggested ? "Relay wrote this hint from the last failure. Change it or clear it if you want."
        : "Say what went wrong or how to do it. It goes to the AI services, so leave out anything secret." }] : [],
    send: values => api(inFolder(`tasks/${task.id}/retry`), values) });
}

function newProject() {
  ask({ title: "New project", button: "Create", fields: [
    { name: "goal", label: "What should be done?", type: "textarea", required: true,
      placeholder: "Add discount codes to the shop, with tests" },
    { name: "privacy", label: "How private are this goal and the files in the folder?", type: "select", value: "private",
      options: [["open", "Public: anyone may see them, and AI services may even sell them"], ["public", "Public: anyone may see them, but only AI services that promise not to sell them"], ["private", "Private: only for me"], ["confidential", "Confidential: would do harm if seen"]],
      help: "The AI services get the goal and matching files. Only services approved for this level are used." },
    { name: "check", label: "Which command tests the code?", value: "python3 -m unittest", required: true,
      help: "A change is accepted only if this command passes. It runs cut off from your files and the internet." },
    { name: "stuck", label: "If an AI gets a task wrong twice", type: "select", value: "switch",
      options: [["switch", "A different AI model takes over"], ["ask", "Stop, so that I can use my own AI chat"]],
      help: "Your own AI chat stays available for every open task, whatever you choose." },
    { name: "review", label: "A second AI model must approve each change", type: "checkbox", value: true, advanced: true },
    { name: "consensus", label: "Ask several AI models for a plan, and let one decide", type: "checkbox", value: false, advanced: true,
      help: "For big goals. It takes 3 or 4 requests instead of 1 to split the goal into tasks, and at least two different models." },
    { name: "steps", label: "Your own tasks, one per line", type: "textarea", advanced: true,
      help: "Leave this empty to let an AI split the goal into tasks." },
    { name: "allowed", label: "Only these files or folders may change, one per line", type: "textarea", advanced: true,
      help: "Leave this empty to allow all." },
    { name: "edit_tests", label: "Existing tests may be changed too", type: "checkbox", value: false, advanced: true,
      help: "An AI could then make a wrong change pass by weakening a test." },
  ], send: async values => { selected = (await api(inFolder("projects"), values)).project; } });
}

// Under Groq's enforced format this model left out required fields in 5 of 6 code exercises. See the README.
const LOOSE_FORMAT = /gpt-oss-120b/;
// These name JSON answers for their free models, and do not say that they enforce the exact form for them.
const LOOSE_SERVICES = ["requesty", "vaaya", "zai", "kilo", "zro", "dlnew", "cloudflare", "orcarouter", "opentyphoon",
  "runcrate", "flopmesh", "derouter", "aionlabs", "gonkabroker"];
// These do not promise that they never sell data, so they get only projects that the person opened to such services.
const MAY_SELL = TIERS.find(tier => tier.level === "open").services.map(([id]) => id);
const DAY = 86400, WEEK = 7 * DAY, MONTH = 30 * DAY, REVIEW_DAYS = 90;
/** How much a request may use if the person chose nothing. The model on Requesty thinks at length, and its limits count only requests. Its answers end at 8,192 tokens. */
const ROOM = { requests: 20, tokens: 150000, context: 20000, prompt: 6000, completion: 10000 };
const ROOMS = { requesty: { tokens: 5000000, context: 40000, prompt: 14000, completion: 8192 },
  // Thinking counts as part of the answer here too. Reports name 5 free requests a minute.
  gemini: { requests: 5, tokens: 5000000, context: 40000, prompt: 14000, completion: 60000 },
  // Here as well. It may be 128,000 tokens long.
  zai: { tokens: 5000000, context: 40000, prompt: 14000, completion: 16000 },
  // It promises free accounts 2.5 requests a minute and a million tokens a day.
  munito: { requests: 2, tokens: 900000, context: 40000, prompt: 14000, completion: 8000 },
  // These two publish no numbers for their free use.
  kilo: { requests: 5, tokens: 5000000, context: 40000, prompt: 14000, completion: 16000 },
  zro: { requests: 5, tokens: 5000000, context: 40000, prompt: 14000, completion: 16000 },
  // Free plan: 10M DeepSeek V4.1 Flash tokens a week, counted with its cache discount. Stay below the real-token allowance.
  dlnew: { requests: 10, tokens: 9000000, context: 40000, prompt: 14000, completion: 16000 },
  // 10,000 neurons a day. The token amount that buys differs by model.
  cloudflare: { requests: 5, tokens: 100000, context: 20000, prompt: 6000, completion: 8000 },
  // 50 free requests a day, with a smaller undocumented prompt cap on an account that never topped up.
  orcarouter: { requests: 45, tokens: 1000000, context: 12000, prompt: 3000, completion: 8000 },
  // 200 requests a minute and 5 a second on the free tier.
  opentyphoon: { requests: 180, tokens: 5000000, context: 40000, prompt: 14000, completion: 16000 },
  // Free weekly allowance on five open models; its amount is shown in the dashboard, not published.
  runcrate: { requests: 20, tokens: 1000000, context: 40000, prompt: 14000, completion: 16000 },
  // 30 requests a minute on free testnet GPUs whose answers can be slow.
  flopmesh: { requests: 25, tokens: 5000000, context: 30000, prompt: 10000, completion: 16000 },
  // 10 anonymous messages a day and 6 a minute, at most 1,024 tokens per answer.
  derouter: { requests: 10, tokens: 50000, context: 12000, prompt: 6000, completion: 1024 },
  // 3M free tokens every 30 days across ten chat models, 120 calls a minute and one call at a time.
  axforge: { requests: 120, tokens: 2900000, context: 40000, prompt: 14000, completion: 16000 },
  // 20,000 tokens a day and a minute, and 15 requests a minute, shared by all six models.
  aionlabs: { requests: 15, tokens: 20000, context: 20000, prompt: 6000, completion: 8000 },
  // At least 1M free tokens a month shared by three chat models; its free per-key rate limit is not published.
  gonkabroker: { requests: 5, tokens: 1000000, context: 40000, prompt: 14000, completion: 16000 } };
// The free allowance window of each service, where it is not one minute for requests and one day for tokens.
// deRouter's daily 10-message window is enforced here; its 6-a-minute limit is left to one request at a time and the provider's 429.
const SPANS = { dlnew: { tokens: WEEK }, orcarouter: { requests: DAY }, runcrate: { tokens: WEEK }, derouter: { requests: DAY },
  axforge: { tokens: MONTH }, gonkabroker: { tokens: 31 * DAY }, aionlabs: { tokens: DAY } };
/** Groq's free plan lets Qwen write 1,000 tokens a minute, so an answer may not be longer. That is enough for a review. */
const ONLY_REVIEWS = v => v.provider === "groq" && /^qwen\//.test(v.model.trim());
const REVIEWER = { ...ROOM, completion: 1000 };
// deRouter serves anonymous free messages without an API key; a key would allow paid credit use.
const needsKey = v => v.provider !== "local" && v.provider !== "derouter";
const today = () => new Date().toISOString().slice(0, 10);

/** Import a reviewed, site-specific UI recipe; no live website is presumed eligible. */
function editBrowserService(entry, replaces) {
  const old = entry ?? {
    provider: "browser-example", account: "main", model: "Exact model name", enabled: false,
    priority: 0, pricing: { reference: "", valid_until: 1, provider_enforced_free_only: false },
    privacy: { reference: "", valid_until: 1, approved_classification: "public", no_sale: false },
    context_bytes: 16000, token_limits: { prompt: 16000, completion: 16000 },
    quotas: { requests: { limit: 1, window_seconds: 3600 } },
    browser: { url: "https://example.com/new-chat", model_label: "Exact label on the page",
      selectors: Object.fromEntries(["composer", "send", "answer", "complete", "busy", "quota", "blocked", "paid", "free", "model"].map(key => [key, ""])),
      timeout_seconds: 900 }
  };
  ask({ title: replaces ? "Change browser worker" : "Add a browser worker", button: "Save",
    text: "A reviewed UI recipe is needed for each website. See Browser workers in the README. The default settings cannot send requests until a valid, reviewed recipe is supplied.",
    fields: [
      { name: "browser", label: "Browser", type: "select", value: old.browser.browser ?? "auto",
        options: [["auto", "Automatic (Brave, Edge, Chrome)"], ["brave", "Brave"], ["edge", "Microsoft Edge"], ["chrome", "Chrome"],
          ["chromium", "Chromium (Playwright)"], ["firefox", "Firefox (Playwright)"], ["webkit", "WebKit (Playwright)"], ["custom", "Other Chromium browser"]] },
      { name: "gpu", label: "Use hardware acceleration", type: "checkbox", value: old.browser.hardware_acceleration ?? false },
      { name: "recipe", label: "Reviewed website configuration (JSON)", type: "textarea", required: true, value: JSON.stringify(old, null, 2),
        help: "Do not include passwords, login cookies or API keys. The service must permit automation, stay free and have reliable response-completion indicators." },
    ], send: values => {
      const recipe = JSON.parse(values.recipe);
      if (typeof recipe.provider !== "string" || !recipe.provider.startsWith("browser-") || !recipe.browser)
        throw new Error("Enter a browser worker configuration");
      recipe.browser = { ...recipe.browser, browser: values.browser, hardware_acceleration: values.gpu };
      return api("services", { entry: recipe, replaces });
    }
  });
}

/** Change the service named replaces, or add one. An entry without replaces only fills in the form. */
function editService(entry, replaces) {
  const old = entry ?? {}, { privacy = {}, token_limits = {}, quotas = {} } = old, isNew = !replaces;
  const cloud = v => v.provider !== "local", isOpen = v => cloud(v) && (MAY_SELL.includes(v.provider) || v.data === "open");
  const personal = v => cloud(v) && !isOpen(v) && v.data !== "public";
  ask({ title: isNew ? "Add an AI service" : `Change ${old.model}`, button: isNew ? "Add" : "Save", text: isNew && entry
    ? "The rest is filled in from the settings of your coder. Confirm the box below, then choose Add." : isNew
    ? el("div", { className: "field" }, el("p", {}, "Groq is a good start: add openai/gpt-oss-120b and openai/gpt-oss-20b. To review them, add qwen/qwen3.8-27b with the same key. "
      + "It is of another maker. These services are free without a card. Get a key from:"),
      TIERS.map(({ name, about, services }) => el("p", {}, el("b", {}, `${name}. `), `${about} `,
        services.map(([, title, address, note], at) => [at ? ", " : "", address ? link(address, title) : title, note && ` (${note})`]), "."))) : undefined,
  fields: [
    { name: "provider", label: "Service", type: "select", value: old.provider ?? "groq",
      options: TIERS.map(({ name, services }) => [name, services.map(([id, title]) => [id, title])]) },
    { name: "model", label: "Model", value: old.model, required: true, suggestions: ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b",
      "google/gemma-4-31b-it", "deepseek/deepseek-v4.1-flash:free", "gemini-helium", "gemini-4-hydrogen", "gemini-3.5-flash-lite", "deepseek-ai/deepseek-v4.1-flash-1214",
      "glm-4.7-flash", "prime-intellect/intellect-4:free", "deepseek-v4.1-flash", "deepseek/deepseek-v4.1-flash-1214",
      "@cf/meta/llama-3.3-70b-instruct-fp8-fast", "@cf/google/gemma-4-26b-a4b-it", "@cf/openai/gpt-oss-120b",
      "deepseek/deepseek-v4.1-flash-1214-free", "z-ai/glm-5.3-flash-free", "typhoon-v2.5-30b-a3b-instruct", "typhoon-v2.1-12b-instruct",
      "deepseek-ai/DeepSeek-V4.1-Flash", "zai-org/GLM-5.3-Flash", "zai-org/GLM-5.3", "Qwen/Qwen3.8-Flash", "qwen/qwen3-14b",
      "coder3101/gemma-4-31B-it-heretic-TEE", "qwen3.8-27b", "aion-labs/aion-3.5", "aion-labs/aion-3.5-mini",
      "MiniMaxAI/MiniMax-M2.7"],
      help: "The exact name that the service uses. On OpenRouter, Vaaya and Kilo it has to end in :free. OrcaRouter free models end in -free. Accepted are only google/gemma-4-31b-it on Requesty, "
        + "deepseek-ai/deepseek-v4.1-flash-1214 on Munito, deepseek-v4.1-flash on Zro, glm-4.7-flash and glm-4.5-flash on Z.ai, dl.new's deepseek/deepseek-v4.1-flash-1214, "
        + "Cloudflare's free text models, OpenTyphoon's two text models, Runcrate's five free models, FLOPMesh's Qwen models, deRouter's default model, "
        + "AxForge's ten chat models, Aion Labs' six models, and Gonka Broker's three chat models." },
    { name: "endpoint", label: "OpenRouter provider", value: old.endpoint, required: true, show: v => v.provider === "openrouter",
      help: "The provider behind the model whose terms you checked, such as name/fp8." },
    { name: "port", label: "Port of the model server", type: "number", min: 1, max: 65535, value: old.port ?? 8080, required: true,
      show: v => v.provider === "local" },
    { name: "key", label: "API key", type: "password", autocomplete: "off", show: needsKey,
      help: "Saved only on this computer, in a file that only you can open. Leave this empty to use the saved key. deRouter needs no key here." },
    { name: "free", label: "I checked today that this account is on the free plan and cannot be charged", type: "checkbox",
      required: isNew, show: cloud, help: "Buy no credit there, and on Vaaya leave \"Keep going on credit\" off."
        + (isNew ? "" : ` Tick this and the next box to extend the review by ${REVIEW_DAYS} days.`) },
    { name: "terms", label: "I read the service's terms today: it does not sell my data and allows use by programs", type: "checkbox",
      required: isNew, show: v => cloud(v) && !isOpen(v), help: "Requesty keeps requests for up to 30 days unless you switch off logging for the key. Google Gemini trains on free requests outside Europe, and people may read them." },
    { name: "open_terms", label: "I read the service's terms today: it allows use by programs, and I accept that it may sell what it gets", type: "checkbox",
      required: isNew, show: isOpen, help: "It is used only for projects that you made public also for services that may sell data." },
    { name: "stays", label: "This model runs on this computer, and its server does not pass requests on", type: "checkbox",
      required: isNew, show: v => !cloud(v) },
    { name: "data", label: "What may it see?", type: "select", value: privacy.approved_classification ?? "public",
      show: v => cloud(v) && !MAY_SELL.includes(v.provider),
      options: [["open", "Only public projects that may be sold"], ["public", "Only public projects"], ["private", "Public and private projects"], ["confidential", "Everything, also confidential projects"]] },
    { name: "no_training", label: "Its terms say that it does not train on my data", type: "checkbox", value: privacy.no_training, required: true, show: personal },
    { name: "retention_days", label: "For how many days does it keep my data?", type: "number", min: 0, value: privacy.retention_days, required: true, show: personal },
    { name: "region", label: "In which country or region?", value: privacy.region, required: true, show: personal },
    { name: "subprocessors", label: "Which other companies handle it?", value: privacy.subprocessors, required: true, show: personal },
    { name: "deletion", label: "How is it deleted?", value: privacy.deletion, required: true, show: personal },
    { name: "priority", label: "Priority", type: "number", value: old.priority ?? 10, required: true, advanced: true,
      help: "Higher numbers are used first. Give the stronger model a lower one, so that it usually reviews. One that only reviews can have a high one, to review first. The model on Requesty is weak at long code, so give it 5." },
    { name: "work", label: "What may it do?", type: "select", value: isNew ? "" : old.only_reviews ? "reviews" : "all", advanced: true,
      options: [...(isNew ? [["", "Choose for me"]] : []), ["all", "Everything"], ["reviews", "Only review the changes of other models"]],
      help: "For a model that judges well, but may only give short answers." },
    { name: "account", label: "Name of the account", value: old.account ?? "main", required: true, advanced: true,
      help: "Any short name without spaces. Use the same one for every model of a service. On Cloudflare, use the account ID." },
    { name: "requests", label: "Requests per window", type: "number", min: 1, value: quotas.requests?.limit, advanced: true,
      show: v => cloud(v) && (state.provider_metadata?.[v.provider]?.quota_units ?? ["requests", "tokens"]).includes("requests") },
    { name: "tokens", label: "Tokens per window", type: "number", min: 1, value: quotas.tokens?.limit, advanced: true,
      show: v => cloud(v) && (state.provider_metadata?.[v.provider]?.quota_units ?? ["requests", "tokens"]).includes("tokens"),
      help: "Stay below the limits that your account shows. Leave these numbers empty to use the service's default window, such as a week for dl.new and Runcrate, or 30 days for AxForge and Gonka Broker." },
    { name: "format", label: "Form of its answers", type: "select", value: isNew ? "" : old.plan_format ?? "json_object", advanced: true,
      options: [...(isNew ? [["", "Choose for me"]] : []), ["json_schema", "Enforced by the service"], ["json_object", "Only asked for"]],
      help: "If many answers are not in the required format, try the other one." },
    { name: "context", label: "Most text per request, in bytes", type: "number", min: 1000, value: old.context_bytes, advanced: true },
    { name: "prompt", label: "Most tokens for that text", type: "number", min: 1, value: token_limits.prompt, advanced: true },
    { name: "completion", label: "Most tokens per answer", type: "number", min: 1, value: token_limits.completion, advanced: true },
  ], send: v => {
    const renewed = v.provider === "local" ? v.stays : v.free && (isOpen(v) ? v.open_terms : v.terms), until = Math.floor(Date.now() / 1000) + REVIEW_DAYS * DAY;
    if (!isNew && !renewed && v.provider !== old.provider) throw new Error("Confirm the terms of the new service");
    const review = (part, text) => renewed ? { reference: text, valid_until: until }
      : { reference: old[part].reference, valid_until: old[part].valid_until };
    const onlyReviews = v.work ? v.work === "reviews" : ONLY_REVIEWS(v);
    const room = name => v[name] || { ...(ONLY_REVIEWS(v) ? REVIEWER : ROOM), ...ROOMS[v.provider] }[name];  // An empty number is NaN.
    const meta = state.provider_metadata?.[v.provider] ?? {};
    const window = (name, seconds) => quotas[name]?.window_seconds ?? meta.quota_windows?.[name] ?? SPANS[v.provider]?.[name] ?? seconds;
    const quotasFor = () => {
      const result = {}, units = meta.quota_units ?? ["requests", "tokens"];
      if (units.includes("requests")) result.requests = { limit: room("requests"), window_seconds: window("requests", 60) };
      if (units.includes("tokens")) result.tokens = { limit: room("tokens"), window_seconds: window("tokens", DAY) };
      for (const extra of meta.extra_quotas ?? []) {
        const previous = old.quotas?.[extra.name];
        result[extra.name] = { limit: previous?.limit ?? extra.limit, window_seconds: previous?.window_seconds ?? extra.window_seconds };
      }
      return result;
    };
    return api("services", { replaces, key: v.key || undefined, entry: {
      provider: v.provider, account: v.account, model: v.model.trim(), priority: v.priority,
      ...(v.provider === "openrouter" ? { endpoint: v.endpoint.trim() } : {}), ...(v.provider === "local" ? { port: v.port } : {}),
      ...(onlyReviews ? { only_reviews: true } : {}),
      enabled: old.enabled ?? true, plan_format: v.format || (LOOSE_FORMAT.test(v.model) || LOOSE_SERVICES.includes(v.provider) ? "json_object" : "json_schema"),
      context_bytes: room("context"), token_limits: { prompt: room("prompt"), completion: room("completion") },
      // Nobody limits a model on this computer. The router wants a number of requests all the same.
      quotas: !cloud(v) ? (old.provider === "local" && old.quotas) || { requests: { limit: 1000, window_seconds: 60 } } : quotasFor(),
      pricing: { ...review("pricing", cloud(v) ? `Free plan confirmed by the owner on ${today()}` : "Runs on this computer"), provider_enforced_free_only: true },
      privacy: { no_sale: !isOpen(v),
        ...review("privacy", cloud(v) ? `Terms read by the owner on ${today()}` : "Runs on this computer"),
        ...(!cloud(v) ? { approved_classification: "confidential", no_training: true, retention_days: 0,
          subprocessors: "none", region: "this computer", deletion: "nothing is stored elsewhere" }
        : isOpen(v) ? { approved_classification: "open" } : v.data === "public" ? { approved_classification: "public" }
        : { approved_classification: v.data, no_training: v.no_training, retention_days: v.retention_days,
          subprocessors: v.subprocessors, region: v.region, deletion: v.deletion }) },
    } });
  } });
}

/** Work in this folder from now on. */
async function useFolder(path, create = false) {
  folder = (await api("folders", { path, create })).folder;
  selected = null;
  $("dialog").close();
  await loadState();
  open("projects");
}

/** Let the person choose in the folder window of their system. Where there is none, show the list. */
async function pickFolder() {
  if (!state.folder_window) return chooseFolder();
  const dialog = $("dialog"), problem = el("p", { className: "note bad", role: "alert", hidden: true });
  const text = el("p", {}, "Choose your project in the Windows window that opens now. If you do not see it, move this window aside.");
  const again = el("button", { type: "button", className: "action", hidden: true, onclick: () => pickFolder() }, "Open the window again");
  const here = el("form", {}, el("h2", { id: "dialog-title" }, "Choose a project folder"), text, problem,
    el("div", { className: "buttons" }, again,
      el("button", { type: "button", className: "link", onclick: () => chooseFolder().catch(fail) }, "Use a list instead"),
      el("button", { type: "button", className: "link", onclick: () => dialog.close() }, "Cancel")));
  dialog.replaceChildren(here);
  if (!dialog.open) dialog.showModal();
  const waiting = () => dialog.open && here.isConnected;
  try {
    const { path } = await api("folders/choose", {});
    if (!waiting()) return;  // The person went on without the window.
    if (path === null) return dialog.close();
    await useFolder(path);
  } catch (error) {
    if (!waiting()) return;
    text.hidden = true;
    problem.textContent = error.message;
    problem.hidden = again.hidden = false;
  }
}

/** Let the person walk through the folders of this computer. */
async function chooseFolder(path = "") {
  const dialog = $("dialog"), problem = el("p", { className: "note bad", role: "alert", hidden: true });
  const attempt = work => async () => {
    try { await work(); } catch (error) { problem.textContent = error.message; problem.hidden = false; }
  };
  const use = (path, create = false) => attempt(() => useFolder(path, create));
  const go = path => attempt(() => chooseFolder(path));
  const here = await api("browse?path=" + encodeURIComponent(path)), name = el("input", { placeholder: "my-project", required: true });
  dialog.replaceChildren(el("form", { onsubmit: event => { event.preventDefault(); use(`${here.path}/${name.value.trim()}`, true)(); } },
    el("h2", { id: "dialog-title" }, "Choose a project folder"),
    el("div", { className: "buttons" }, here.places.map(place => el("button", { type: "button", className: "link", onclick: go(place.path) }, place.name))),
    el("p", {}, el("code", {}, here.shown)),
    here.project && el("button", { type: "button", className: "action", onclick: use(here.path) }, "Use this folder"),
    el("ul", { className: "picker" },
      here.parent && el("li", {}, el("button", { type: "button", onclick: go(here.parent) }, "Up one level")),
      here.folders.map(item => el("li", {}, el("button", { type: "button", onclick: item.project ? use(item.path) : go(item.path) },
        el("span", {}, item.name), item.project && el("span", { className: "good" }, "Project"))))),
    el("label", { className: "field" }, el("span", {}, "Or start with a new, empty folder here"), name),
    problem, el("div", { className: "buttons" }, el("button", { className: "action plain" }, "Create the folder"),
      el("button", { type: "button", className: "link", onclick: () => dialog.close() }, "Cancel"))));
  if (!dialog.open) dialog.showModal();
}

const inFolder = path => `folders/${folder}/${path}`;

/** Fetch and show the current page. Clicks during a request ask for one more round. */
let round = null;
function update() {
  busy = true;
  return round ??= (async () => {
    while (busy) {
      busy = false;
      if (folder === null) continue;
      const at = folder;
      if (page === "projects") {
        const all = await api(inFolder("projects"));
        if (!all.projects.some(project => project.id === selected)) selected = all.projects[0]?.id ?? null;
        const id = selected, project = id === null ? null : await api(inFolder(`projects/${id}`));
        if (at !== folder) continue;
        build("project-list", { ...all, selected }, projectButtons);
        if (project && id === selected) build("project", project, projectPage);
        if (!project) build("project", {}, emptyPage);
      } else {
        const services = await api(inFolder("providers"));
        if (at === folder) build("providers", services, providerPage);
      }
    }
  })().finally(() => { round = null; });
}

const emptyPage = () => [el("h1", {}, "No projects in this folder yet"),
  el("p", {}, state.editable ? "First add your AI services, then say what should be done." : "Create one with the plan command."),
  state.editable && el("div", { className: "buttons" },
    el("button", { type: "button", className: "action plain", onclick: () => open("providers") }, "AI services"),
    el("button", { type: "button", className: "action", onclick: newProject }, "New project"))];

async function loadState() {
  state = await api("state");
  instance = state.instance;
  if (folder === null && state.folders.length) {
    const last = state.folders.findIndex(item => item.path === localStorage.getItem("folder"));
    folder = last < 0 ? state.folders.length - 1 : last;
  }
  if (folder !== null) localStorage.setItem("folder", state.folders[folder].path);
  $("folder").replaceChildren(...state.folders.map((item, index) =>
    el("option", { value: index, selected: index === folder, title: item.path }, item.name)));
  $("folder-choice").hidden = !state.folders.length;
  $("add-folder").hidden = !state.editable || !state.folders.length;
  $("new-project").hidden = !state.editable;
  $("show-phone").hidden = !state.editable || !!state.away;
  $("welcome").hidden = folder !== null;
  if (!state.sandbox) {
    $("sandbox").textContent = state.system === "linux"
      ? "AI models cannot change code here until you install bubblewrap. On Ubuntu or Debian, run: sudo apt install bubblewrap"
      : "AI models cannot change code on this system yet, because the protection around their code needs Linux. On Windows, WSL provides that.";
    $("sandbox").hidden = false;
  }
}

function open(name) {
  page = name;
  for (const other of ["projects", "providers"]) {
    $(other).hidden = other !== name || folder === null;
    $(`show-${other}`).toggleAttribute("aria-current", other === name);
    if (other === name) $(`show-${other}`).setAttribute("aria-current", "page");
  }
  fail();
  update().catch(fail);
}

let quiet = true;  // An error from a click stays until the next successful click, not until the next poll.
async function poll() {
  if (!document.hidden) {
    try {
      if (instance !== null && !busy) {
        try {
          const found = await api("instance");
          if (found.instance !== instance) { location.reload(); return; }
        } catch (error) {
          if (error.status !== 404) throw error;  // An older server without this address.
        }
      }
      await update();
      if (!quiet) fail();
      quiet = true;
    } catch (error) {
      if (!AT_HOME && error.status === 401) return approveDevice();  // It was removed on the computer.
      quiet = false;
      fail(error);
    }
  }
  setTimeout(poll, POLL_MS);
}

/** A dialog that shows whether a phone may connect, the way in, and the devices that were approved. */
async function phoneDialog(change, body = {}) {
  const dialog = $("dialog"), problem = el("p", { className: "note bad", role: "alert", hidden: true });
  const attempt = work => async event => {
    const button = event.currentTarget;
    button.disabled = true;
    try { await work(); } catch (error) { problem.textContent = error.message; problem.hidden = button.disabled = false; }
  };
  const go = (path, body) => attempt(() => phoneDialog(path, body));
  const phone = change ? await api("phone/" + change, body) : await api("phone");
  const code = el("div", { className: "field", role: "status" });
  const showCode = attempt(async () => {
    const found = await api("phone/code", {});
    code.replaceChildren(el("span", {}, "Code for your phone"), el("strong", { className: "code" }, found.code.replace(/(....)/, "$1 ")),
      el("small", {}, `It works once, within ${found.minutes} minutes.`));
  });
  const steps = phone.on ? [
    el("ol", { className: "points" }, el("li", {}, "Turn on Tailscale on your phone, signed in to the same account as here."),
      el("li", {}, "Open this address in its browser: ", el("strong", {}, el("code", {}, phone.addresses[0]))),
      el("li", {}, "Type the code there.")),
    el("details", {}, el("summary", {}, "The address does not open"),
      el("p", {}, "Try the long one: ", el("code", {}, phone.addresses[1]), ". Your browser may call it not secure, but Tailscale encrypts everything on the way."),
      el("p", {}, "This computer has to be awake, with Octopus Relay open.")),
    code, el("div", { className: "buttons" }, el("button", { type: "button", className: "action", onclick: event => showCode(event).finally(() => { if (code.childNodes.length) event.target.disabled = false; }) }, "Show a code"),
      el("button", { type: "button", className: "link", onclick: go("off") }, "Turn it off")),
  ] : [
    el("p", {}, "Run your projects from your phone while this computer stays on. The way there is Tailscale, a free app that connects only your own devices. Nothing is opened to the internet."),
    phone.installed ? el("div", { className: "buttons" }, el("button", { type: "button", className: "action", onclick: go("on") }, "Turn it on")) : [
      el("ol", { className: "points" }, el("li", {}, link("https://tailscale.com/download", "Install Tailscale"), " on this computer and on your phone."),
        el("li", {}, "Sign in to the same account on both.")),
      el("div", { className: "buttons" }, el("button", { type: "button", className: "action", onclick: go() }, "I have done that"))],
  ];
  const devices = phone.devices.length ? el("div", { className: "field" }, el("span", {}, "Approved devices"), el("ul", { className: "rows" },
    phone.devices.map(device => el("li", { className: "device" }, el("span", {}, device.name, " ", el("small", {}, `since ${when(device.added)}`)),
      el("button", { type: "button", className: "link", ariaLabel: `Remove ${device.name}`, onclick: go("remove", { device: device.id }) }, "Remove"))))) : null;
  dialog.replaceChildren(el("form", {}, ...[el("h2", { id: "dialog-title" }, "Use Octopus Relay on your phone"), ...steps.flat(), devices, problem,
    el("div", { className: "buttons" }, el("button", { type: "button", className: "link", onclick: () => dialog.close() }, "Close"))].filter(Boolean)));
  if (!dialog.open) dialog.showModal();
}

/** On a phone that is not approved yet: ask for the code. */
function approveDevice() {
  const problem = el("p", { className: "note bad", role: "alert", hidden: true });
  const code = el("input", { name: "code", inputMode: "numeric", autocomplete: "one-time-code", required: true, placeholder: "1234 5678" });
  const name = el("input", { name: "name", value: /iPad|Tablet/.test(navigator.userAgent) ? "My tablet" : "My phone", required: true, maxLength: 40 });
  const button = el("button", { className: "action" }, "Connect");
  $("welcome").replaceChildren(el("h1", {}, "Connect this device"),
    el("p", {}, "On your computer, open Octopus Relay, choose Phone and then Show a code."),
    el("form", { className: "entry", onsubmit: async event => {
      event.preventDefault();
      button.disabled = true;
      try {
        localStorage.setItem("device", (await api("approve", { code: code.value, name: name.value })).key);
        location.reload();
      } catch (error) {
        problem.textContent = error.message;
        problem.hidden = button.disabled = false;
      }
    } }, el("label", { className: "field" }, el("span", {}, "Code"), code),
    el("label", { className: "field" }, el("span", {}, "Name of this device"), name), problem, button));
  $("welcome").hidden = false;
  for (const id of ["projects", "providers", "problem"]) $(id).hidden = true;
  document.querySelector("header nav").hidden = $("folder-choice").hidden = $("add-folder").hidden = true;
}

async function start() {
  if (!AT_HOME) key = localStorage.getItem("device") ?? "";
  if (key.startsWith("once=")) {
    key = (await api("enter", { code: key.slice(5) })).key;
    history.replaceState(null, "", "#" + key);
  }
  $("show-projects").onclick = () => open("projects");
  $("show-providers").onclick = () => open("providers");
  $("new-project").onclick = newProject;
  $("add-folder").onclick = $("first-folder").onclick = () => pickFolder().catch(fail);
  $("folder").onchange = event => { folder = Number(event.target.value); selected = null; loadState().then(() => open(page)).catch(fail); };
  $("show-phone").onclick = () => phoneDialog().catch(fail);
  try {
    await loadState();
  } catch (error) {
    if (AT_HOME || error.status !== 401) throw error;
    return approveDevice();
  }
  open("projects");
  poll();
}

start().catch(fail);
