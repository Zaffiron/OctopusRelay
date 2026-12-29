"use strict";
// Goals, tasks and reviews were partly written by AI models. All text goes in as text, never as HTML.

const POLL_MS = 2000;
const key = location.hash.slice(1);
const $ = id => document.getElementById(id);
const shown = {};  // What each part of the page was last built from, so that it changes only with its data.
let page = "projects", selected = null, busy = false;

function el(tag, options = {}, ...children) {
  const { dataset, ...rest } = options;
  const node = Object.assign(document.createElement(tag), rest);
  Object.assign(node.dataset, dataset);
  node.append(...children.flat(Infinity).filter(child => child !== null && child !== undefined && child !== false));
  return node;
}

async function api(path, method = "GET") {
  let response;
  try {
    response = await fetch("/api/" + path, { method, headers: { Authorization: "Bearer " + key } });
  } catch {
    throw new Error("The dashboard is not running any more. Start it again and open the new address.");
  }
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

/** Replace the contents of a part if its data changed. Open details, focus and scrolling stay as they were. */
function build(part, data, make) {
  const { now, ...rest } = data, text = JSON.stringify(rest);
  if (shown[part] === text) return;
  shown[part] = text;
  const target = $(part), open = new Set([...target.querySelectorAll("details[open]")].map(d => d.dataset.key));
  const focus = target.contains(document.activeElement) ? document.activeElement.dataset.key : null;
  const scroll = target.querySelector(".log")?.scrollTop;
  target.replaceChildren(...make(data).flat().filter(Boolean));
  for (const details of target.querySelectorAll("details")) details.open = open.has(details.dataset.key);
  if (focus) [...target.querySelectorAll("[data-key]")].find(node => node.dataset.key === focus)?.focus();
  if (scroll) target.querySelector(".log")?.scrollTo(0, scroll);
}

const count = (n, noun) => `${n} ${noun}${n === 1 ? "" : "s"}`;
/** A route is named provider/account/model. The account says little and is shown with the AI services only. */
const service = route => { const [provider, , ...model] = route.split("/"); return `${model.join("/")} (${provider})`; };
const list = items => items.length < 2 ? items.join("") : `${items.slice(0, -1).join(", ")} and ${items.at(-1)}`;

const named = (ids, numbers) => `task${ids.length === 1 ? "" : "s"} ${list(ids.map(id => numbers.get(id)))}`;

function when(seconds) {
  const date = new Date(seconds * 1000), today = date.toDateString() === new Date().toDateString();
  return date.toLocaleString([], today ? { timeStyle: "short" } : { dateStyle: "medium", timeStyle: "short" });
}

// Reasons are codes in the database, such as "quota_exhausted". Those without a sentence here are shown as words.
const REASONS = {
  disabled: "no API key was found", free_route_unverified: "the review of its free plan is missing or has expired",
  privacy_unverified: "the review of its privacy terms is missing or has expired", cooldown: "it is taking a break",
  answering_another_task: "it is answering another task",
  attempted_this_run: "it already failed in this run", quota_exhausted: "its quota is used up",
  classification_not_approved: "it is not approved for data this private", context_too_large: "the task is too large for it",
  private_data_terms_unverified: "its terms for private data are not reviewed",
  wrote_the_change: "it wrote the change itself", request_exceeds_quota: "one request would exceed its quota",
  access_denied: "it refused the API key", billing_required: "it asked for payment",
  route_safety_violation: "its answer did not match the reviewed free model",
  rate_limit_reset_unknown: "it refused a request and did not say until when",
  no_eligible_route: "no AI service can take it now", check_passed: "the check passed", review_approved: "the reviewer approved",
  review_rejected: "the reviewer found a problem", failed: "the check failed", interrupted: "the run was interrupted",
  answer_not_json: "the answer was cut off or not in the required format",
  rate_limited: "it reached its limit", transient_failure: "it did not answer",
};
const reason = code => REASONS[code] ?? String(code).replaceAll("_", " ");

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
      return task.change_checked ? ["busy", "In review", `${who} is reviewing`] : ["busy", "Working", `${who} is working`];
    case "VALIDATING": return ["busy", "Checking", "Checking the answer"];
    case "PREPARED": return ["busy", "Saving", "Saving the result"];
    case "RETRY_WAIT": return ["", "Waiting", task.retry_at ? `Waiting for quota until ${when(task.retry_at)}` : "Waiting for quota"];
    case "BLOCKED": return ["warn", "Blocked", "No AI service can take it"];
    case "NEEDS_REVIEW": return ["warn", "Needs you", "Needs you"];
    case "QUEUED": {
      const open = task.needs.filter(id => project.tasks.some(other => other.id === id && other.state !== "COMMITTED"));
      if (open.length) return ["", "Waiting", `Waiting for ${named(open, numbers)}`];
      return task.change_checked ? ["", "Checked", "Passed its check"] : ["", "Ready", "Ready to start"];
    }
    default: return ["", reason(task.state), reason(task.state)];
  }
}

/** Draw the tasks in columns, each to the right of everything it needs. */
function graph(tasks, project, numbers) {
  const W = 148, H = 44, GAP_X = 52, GAP_Y = 14, NS = "http://www.w3.org/2000/svg";
  const byId = new Map(tasks.map(task => [task.id, task])), column = new Map(), above = new Map();
  for (const task of tasks) {  // A task only needs earlier ones, so those are already placed.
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

function taskRow(task, project, numbers) {
  const [tone, , sentence] = taskState(task, project, numbers), more = [];
  if (task.state === "COMMITTED") {
    const { author, reviewer } = task.evidence ?? {};
    more.push(el("small", {}, `${author ? `Written by ${service(author)}` : "Accepted"}`
      + `${reviewer ? `, approved by ${service(reviewer)}` : ""}. Commit `, el("code", {}, task.revision.slice(0, 10))));
  }
  if (task.rejected?.length) more.push(el("details", { dataset: { key: `rejected-${task.id}` } },
    el("summary", {}, `${count(task.rejected.length, "answer")} turned down`),
    el("ul", {}, task.rejected.map(item => el("li", {}, `${service(item.provider)}: `
      + (item.review?.verdict === "reject" ? `the reviewer said: ${item.review.summary}` : reason(item.result)))))));
  return el("li", { className: "task" }, el("span", { className: "quiet" }, String(numbers.get(task.id) ?? "")),
    el("p", {}, task.kind === "plan" ? "Split the goal into tasks" : task.objective),
    el("span", { className: `state ${tone}` }, sentence), more.length > 0 && el("div", { className: "more" }, more));
}

const EVENTS = {
  PLAN_REQUESTED: () => "Asked for a plan", PAUSED: () => "Paused", RESUMED: () => "Resumed",
  PLAN_ACCEPTED: p => `Plan accepted with ${count(p.tasks, "task")}`,
  FILES_WITHHELD: p => `${count(p.count, "file")} kept on this computer, because of possible secrets`,
  ROUTE_SKIPPED: p => `${service(p.route)} was skipped: ${reason(p.reason)}`,
  REBASED: () => "moved on top of newly accepted work", CONFLICT: () => "clashed with accepted work and is done again",
  LEASED: () => null, VALIDATING: () => null, PREPARED: () => null, ACCEPTED: () => null,
  RUNNING: p => `sent to ${p.provider === "mock" ? "the offline worker" : service(p.provider)}`,
  COMMITTED: () => "done", NEEDS_REVIEW: p => `stopped and needs you: ${reason(p.reason)}`,
  RETRY_WAIT: p => `waits until ${when(p.retry_at)}`, BLOCKED: p => `blocked: ${reason(p.reason)}`,
  QUEUED: p => p.provider ? `${service(p.provider)}: ${reason(p.reason)}` : p.reason && reason(p.reason),
};

function eventRow(event, numbers) {
  const text = EVENTS[event.type] ? EVENTS[event.type](event.payload) : reason(event.type.toLowerCase());
  if (!text) return null;
  const { task } = event.payload, name = task && (numbers.has(task) ? `Task ${numbers.get(task)}` : "Planning");
  const time = new Date(event.created.replace(" ", "T") + "Z");
  return el("li", {}, el("time", { dateTime: time.toISOString(), title: time.toLocaleString() },
    time.toLocaleTimeString([], { timeStyle: "medium" })), el("span", {}, name ? `${name}: ${text}` : text));
}

function projectPage(project) {
  const work = project.tasks.filter(task => task.kind === "work"), planning = project.tasks.find(task => task.kind === "plan");
  const numbers = new Map(work.map((task, index) => [task.id, index + 1]));
  const done = work.filter(task => task.state === "COMMITTED").length, finished = work.length > 0 && done === work.length;
  const active = isActive(project), stuck = project.tasks.filter(task => task.state === "NEEDS_REVIEW");
  const inFlight = active && project.tasks.some(task => ACTIVE.includes(task.state));
  const held = new Set(stuck.map(task => task.id));  // These, and all that need them, cannot go on.
  for (const task of work) if (task.needs.some(id => held.has(id))) held.add(task.id);
  const over = !active && project.tasks.every(task => held.has(task.id) || ["COMMITTED", "ACCEPTED"].includes(task.state));
  let state = "Not running";
  if (finished) state = "Finished";
  else if (over) state = "Stopped";
  else if (project.paused) state = inFlight ? "Pausing. The request that is on its way may still finish" : "Paused";
  else if (active) state = "Running";
  const [label, action] = project.paused ? ["Resume", "run"] : active ? ["Pause", "pause"] : ["Run", "run"];
  const waiting = active && !inFlight && !project.paused && project.tasks.find(task => task.state === "RETRY_WAIT");
  if (waiting?.retry_at) state = `Waiting for quota until ${when(waiting.retry_at)}`;
  return [
    el("div", { className: "top" },
      el("div", {}, el("h1", { className: project.goal.length > 120 ? "long" : "" }, project.goal), el("p", { className: "quiet" },
        `${state}. ${work.length ? `${done} of ${count(work.length, "task")} done.` : "No tasks yet."} Its data is classed as ${project.privacy}.`),
        el("progress", { max: Math.max(1, work.length), value: done, ariaLabel: "Tasks done" })),
      !over && el("button", { type: "button", className: "action" + (label === "Pause" ? " plain" : ""),
        dataset: { key: "action" }, onclick: event => act(event.currentTarget, `projects/${project.id}/${action}`) }, label)),
    project.error && el("p", { className: "note bad", role: "alert" }, `The run stopped. ${project.error}`),
    stuck.length > 0 && el("p", { className: "note" }, stuck.some(task => task.kind === "plan")
      ? "No usable plan came back after several tries. Create the project again with a clearer goal or your own steps."
      : `Stopped after several wrong answers: ${named(stuck.map(task => task.id), numbers)}. Read below what was turned down. The accepted work is kept, and a new project can do the rest.`),
    work.length > 1 && el("section", {}, el("h2", {}, "Order of the tasks"), graph(work, project, numbers)),
    el("section", {}, el("h2", {}, "Tasks"), el("ol", { className: "rows" },
      planning && planning.state !== "ACCEPTED" && taskRow(planning, project, numbers),
      work.map(task => taskRow(task, project, numbers)))),
    done > 0 && el("section", {}, el("h2", {}, "Accepted work"),
      el("p", {}, "Your own branch is unchanged. Read the result before you merge it:"),
      el("p", {}, el("code", {}, `git log -p HEAD..${project.ref}`)), el("p", {}, el("code", {}, `git merge ${project.ref}`))),
    el("section", {}, el("h2", {}, "What happened"), el("ol", { className: "rows log", tabIndex: 0, dataset: { key: "log" } },
      project.events.map(event => eventRow(event, numbers)))),
  ];
}

function projectButtons({ projects }) {
  if (!projects.length) return [el("p", { className: "quiet" }, "No projects yet. Create one with the plan command.")];
  return projects.map(project => {
    const button = el("button", { type: "button", dataset: { key: `project-${project.id}` },
      onclick: () => { selected = project.id; update(); } }, el("b", {}, project.goal),
      el("small", {}, project.stuck ? "Needs you" : project.tasks && project.done === project.tasks ? "Finished"
        : `${project.tasks ? `${project.done} of ${project.tasks} done` : "No tasks yet"}${project.paused ? ", paused" : project.running ? ", running" : ""}`));
    if (project.id === selected) button.setAttribute("aria-current", "true");
    return button;
  });
}

function quotaRow(name, quota) {
  const hours = quota.window_seconds / 3600;
  const span = hours >= 24 && hours % 24 === 0 ? (hours === 24 ? "day" : `${hours / 24} days`)
    : hours >= 1 && hours % 1 === 0 ? (hours === 1 ? "hour" : `${hours} hours`)
    : quota.window_seconds === 60 ? "minute" : `${quota.window_seconds} seconds`;
  const left = Math.max(0, quota.limit - quota.used);
  return [el("dt", {}, name === "requests" ? "Requests left" : "Tokens left"),
    el("dd", {}, `${left.toLocaleString()} of ${quota.limit.toLocaleString()} per ${span}`
      + (quota.used && quota.frees_at ? `. More from ${when(quota.frees_at)}` : ""),
      el("progress", { max: quota.limit, value: left, ariaLabel: `${name} left` }))];
}

function providerCard(route) {
  let tone = "good", state = "Ready";
  if (route.refusal) [tone, state] = ["warn", `Not used, because ${reason(route.refusal)}`];
  else if (route.disabled_reason) [tone, state] = ["bad", `Stopped, because ${reason(route.disabled_reason)}`];
  else if (route.cooldown_until) [tone, state] = ["warn", `Taking a break until ${when(route.cooldown_until)}`];
  else if (route.answering) [tone, state] = ["busy", "Answering a request"];
  const privacy = route.privacy;
  return el("section", { className: "provider" },
    el("div", {}, el("h2", {}, route.model), el("small", {}, `${route.provider}, account ${route.account}`)),
    el("p", { className: `state ${tone}` }, state),
    el("dl", {},
      Object.entries(route.quotas).map(([name, quota]) => quotaRow(name, quota)),
      el("dt", {}, "May see"), el("dd", {}, route.accepts.length ? `${list(route.accepts)} data` : "nothing at the moment"),
      privacy && [el("dt", {}, "Its terms"), el("dd", {}, [privacy.no_sale ? "does not sell data" : "may sell data",
        privacy.no_training ? "does not train on it" : "training not ruled out",
        privacy.retention_days === null ? "storage time not reviewed"
          : privacy.retention_days === 0 ? "stores nothing" : `stores it for ${count(privacy.retention_days, "day")}`].join(", ")),
        el("dt", {}, "Reviewed"), el("dd", {}, privacy.reference)],
      route.review_ends && [el("dt", {}, "Review ends"), el("dd", {}, when(route.review_ends))],
      el("dt", {}, "Priority"), el("dd", {}, String(route.priority))));
}

const providerPage = ({ providers }) => providers.length ? [
  el("p", { className: "wide quiet" }, "Quotas are the limits in your configuration, minus what this repository used. "
    + "Use elsewhere is not counted."), ...providers.map(providerCard),
] : [el("p", { className: "wide" }, "No AI services are configured. Start the dashboard with --provider-config and your file.")];

async function act(button, path) {
  button.disabled = true;
  try {
    await api(path, "POST");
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

/** Fetch and show the current page. Clicks during a request ask for one more round. */
let round = null;
function update() {
  busy = true;
  return round ??= (async () => {
    while (busy) {
      busy = false;
      if (page === "projects") {
        const all = await api("projects");
        if (!all.projects.some(project => project.id === selected)) selected = all.projects[0]?.id ?? null;
        const id = selected, project = id === null ? null : await api(`projects/${id}`);
        $("repository").textContent = all.repository;
        build("project-list", { ...all, selected }, projectButtons);
        if (project && id === selected) build("project", project, projectPage);
      } else {
        build("providers", await api("providers"), providerPage);
      }
    }
  })().finally(() => { round = null; });
}

function open(name) {
  page = name;
  for (const other of ["projects", "providers"]) {
    $(other).hidden = other !== name;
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
      await update();
      if (!quiet) fail();
      quiet = true;
    } catch (error) {
      quiet = false;
      fail(error);
    }
  }
  setTimeout(poll, POLL_MS);
}

$("show-projects").onclick = () => open("projects");
$("show-providers").onclick = () => open("providers");
poll();
