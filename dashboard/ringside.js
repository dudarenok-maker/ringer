/* Shared browser/native Ringside. All labels and previews come from local API data. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (value) =>
    String(value ?? "").replace(
      /[&<>"']/g,
      (c) =>
        ({
          "&": "&amp;",
          "<": "&lt;",
          ">": "&gt;",
          '"': "&quot;",
          "'": "&#39;",
        })[c],
    );
  const num = (value) => (Number.isFinite(Number(value)) ? Number(value) : 0);
  // Open Engine marks a lane or engine that only handed off its last runs, which
  // is worth seeing but is not failing. Anything else it flags is.
  const isHandoff = (row) => row.flag_kind === "handoff";
  const HANDOFF_TEXT = "handed off its last 3 runs";
  const storage = (key, value) => {
    try {
      if (value === undefined) return localStorage.getItem(key);
      localStorage.setItem(key, value);
    } catch (_) {}
    return null;
  };
  const bridge = window.ringsideNative;
  const newActivity = (key, url) => ({
    key,
    url,
    html: null,
    views: new Map(),
    open: new Map(),
    details: new Map(),
    // Per step: requests sent, the newest answered, and those to ask again.
    asked: new Map(),
    answered: new Map(),
    retry: new Set(),
  });
  const state = {
    features: [],
    activity: newActivity("", ""),
    runs: [],
    artifacts: [],
    models: null,
    runId: storage("ringside-run") || "",
    taskKey: "",
    artifactName: storage("ringside-output") || "",
    version: "live",
    view: "runs",
    compact: Boolean(bridge),
    search: "",
    outputSearch: "",
    taskType: "",
    runError: "",
    libraryError: "",
    modelError: "",
    updated: 0,
    logKey: "",
    logBusy: false,
    logGeneration: 0,
    frameKey: "",
    frameContent: "",
    frameGeneration: 0,
    refresh: storage("ringside-auto-refresh") !== "false",
    pending: new Set(),
    hudRunsAvailable: false,
    nativeRuns: null,
  };
  const duration = (seconds) => {
    const s = Math.max(0, Math.floor(num(seconds)));
    return s >= 3600
      ? `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`
      : s >= 60
        ? `${Math.floor(s / 60)}m ${s % 60}s`
        : `${s}s`;
  };
  const age = (date) => {
    const t = typeof date === "number" ? date : Date.parse(date);
    return Number.isFinite(t)
      ? `${duration((Date.now() - t) / 1000)} ago`
      : "time not reported";
  };
  // The logged calendar day, not a duration: a model can go unused for months.
  const calendarDate = (value) => {
    const text = String(value || "").trim();
    if (!text) return "unknown";
    const day = text.match(/^(\d{4})-(\d{2})-(\d{2})/);
    const date = day ? new Date(day[1], day[2] - 1, day[3]) : new Date(text);
    return Number.isFinite(date.getTime())
      ? date.toLocaleDateString("en-US", {
          month: "long",
          day: "numeric",
          year: "numeric",
        })
      : text;
  };
  const keyOf = (task, i = 0) =>
    String(task.key || task.task_key || `task-${i + 1}`);
  // Open Engine launches one run per ticket under one shared run name; only the
  // task's check command says which ticket it is.
  function ticketOf(task) {
    const check = String(task?.check || "");
    // Only a real check run: a task may just mention the script.
    if (!/oe-check-result\.py["']?\s+--repo(?=[\s=]|$)/.test(check)) return null;
    const arg = (pattern) => check.match(pattern)?.[1] || null;
    return {
      repo: arg(/--repo\s+"?([\w.-]+\/[\w.-]+)"?(?=\s|$)/),
      issue: arg(/--issue\s+"?([1-9]\d*)"?(?=\s|$)/),
      engine:
        arg(/--engine\s+"?([^\s"]+)/) ||
        String(task.engine || "Unknown harness"),
    };
  }
  const ticketText = (ticket) =>
    `${ticket.issue ? `#${ticket.issue}` : "no ticket"} - ${ticket.engine}`;
  const ticketTask = (run) => run?.tasks.find((t) => ticketOf(t));
  function runLabel(run) {
    const ticket = ticketOf(ticketTask(run));
    return ticket ? ticketText(ticket) : run.run_name;
  }
  function ticketLink(task) {
    const ticket = ticketOf(task);
    if (!ticket) return "";
    const text = esc(ticketText(ticket));
    return ticket.repo && ticket.issue
      ? ticketAnchor(
          ticket.repo,
          ticket.issue,
          text,
          `ticket:${ticket.issue}`,
        )
      : text;
  }
  // The text is HTML already.
  const ticketAnchor = (repo, issue, text, focus) =>
    `<a data-focus="${focus}" href="https://github.com/${esc(repo)}/issues/${issue}" target="_blank" rel="noopener">${text}</a>`;
  // A wrapped ticket link, or nothing at all for other tasks.
  const ticketLine = (task, tag) => {
    const link = ticketLink(task);
    return link && `<${tag} class="meta">${link}</${tag}>`;
  };
  const runHeading = (run) => ticketLink(ticketTask(run)) || esc(run.run_name);
  const taskText = (task, i) => {
    const ticket = ticketOf(task);
    return `${keyOf(task, i)} ${task.model || ""} ${task.spec_short || ""} ${ticket ? ticketText(ticket) : ""}`;
  };
  function kind(task, run) {
    const s = String(task.status || task.state || "").toLowerCase();
    if (s === "retrying" || s === "redoing")
      return run?.state === "died" ? "fail" : "retry";
    if (["running", "working", "verifying"].includes(s))
      return run?.state === "died" ? "fail" : "working";
    if (["pass", "passed"].includes(s) || task.verdict === "PASS")
      return "pass";
    if (
      ["fail", "failed", "error", "timeout", "died"].includes(s) ||
      ["FAIL", "ERROR", "TIMEOUT"].includes(task.verdict)
    )
      return "fail";
    return "waiting";
  }
  const label = (task, run) =>
    run?.state === "died" &&
    ["running", "working", "verifying", "retrying", "redoing"].includes(
      task.status,
    )
      ? "Stopped"
      : {
          pass: "Passed",
          retry: "Retrying",
          working: task.status === "verifying" ? "Checking" : "Working",
          fail: "Failed",
          waiting: "Waiting",
        }[kind(task, run)];
  const attention = (run) =>
    Math.max(
      run.state === "died" ? 1 : 0,
      run.tasks.filter((t) => ["fail", "retry"].includes(kind(t, run))).length,
    );
  const passed = (run) =>
    run.tasks.filter((t) => kind(t, run) === "pass").length;
  const progress = (a, b) =>
    `<div class="progress-track" role="progressbar" aria-label="Passed checks" aria-valuemin="0" aria-valuemax="${Math.max(1, b)}" aria-valuenow="${a}"><span class="progress-fill" style="width:${Math.max(0, Math.min(100, b ? (a / b) * 100 : 0))}%"></span></div>`;
  const badge = (text, cls = "") =>
    `<span class="badge ${cls}">${esc(text)}</span>`;
  const dot = (cls) =>
    `<img class="dot" src="/assets/ringside-${cls === "retry" ? "attention" : cls === "working" ? "live" : "mark"}.svg" alt="">`;
  const runStatus = (run) =>
    run.state === "died"
      ? "Stopped"
      : run.state === "live"
        ? "In progress"
        : attention(run)
          ? "Needs attention"
          : "Completed";
  function replace(el, html) {
    if (el.innerHTML === html) return;
    const focused = el.contains(document.activeElement)
      ? document.activeElement?.dataset.focus
      : null;
    const openDetails = [...el.querySelectorAll("details[open]")].map(
      (d) => d.dataset.detail,
    );
    el.innerHTML = html;
    for (const d of el.querySelectorAll("details"))
      if (openDetails.includes(d.dataset.detail)) d.open = true;
    if (focused)
      [...el.querySelectorAll("[data-focus]")]
        .find((n) => n.dataset.focus === focused)
        ?.focus({ preventScroll: true });
  }
  function normalizeRuns(payload) {
    return (Array.isArray(payload) ? payload : payload?.runs || [])
      .filter((r) => r && typeof r === "object")
      .map((r, i) => ({
        ...r,
        run_id: String(r.run_id || r.id || `run-${i}`),
        run_name: String(r.run_name || "Unnamed run"),
        state: r.state || (r.finished ? "finished" : "live"),
        tasks: Array.isArray(r.tasks) ? r.tasks : [],
      }))
      .sort(
        (a, b) =>
          (a.state === "live" ? 0 : 1) - (b.state === "live" ? 0 : 1) ||
          (num(b.mtime) * 1000 || Date.parse(b.started_at) || 0) -
            (num(a.mtime) * 1000 || Date.parse(a.started_at) || 0),
      );
  }
  const matches = (run, search) =>
    !search ||
    `${run.run_name} ${run.identity || ""} ${run.tasks.map((t) => taskText(t)).join(" ")}`
      .toLowerCase()
      .includes(search);
  const visibleRuns = () => state.runs.filter((r) => matches(r, state.search));
  const selectedRun = () =>
    visibleRuns().find((r) => r.run_id === state.runId) || visibleRuns()[0];
  const visibleTasks = (run) =>
    !state.search || run.run_name.toLowerCase().includes(state.search)
      ? run.tasks
      : run.tasks.filter((t, i) =>
          taskText(t, i).toLowerCase().includes(state.search),
        );
  const selectedTask = (run) =>
    run &&
    (visibleTasks(run).find(
      (t, i) => keyOf(t, run.tasks.indexOf(t)) === state.taskKey,
    ) ||
      visibleTasks(run).find((t) => ["retry", "fail"].includes(kind(t, run))) ||
      visibleTasks(run)[0]);
  const runStats = (run) =>
    `${passed(run)} / ${run.tasks.length} passed${run.state === "died" ? " · stopped" : ` · ${run.tasks.filter((t) => ["working", "retry"].includes(kind(t, run))).length} working`}`;
  function runButton(run, compact = false) {
    const cls = attention(run)
      ? "retry"
      : run.state === "live"
        ? "working"
        : "pass";
    return `<button class="${compact ? "compact-run" : "run-choice"}" data-run="${esc(run.run_id)}" data-focus="run:${esc(run.run_id)}" aria-pressed="${selectedRun()?.run_id === run.run_id}">${dot(cls)}${esc(runLabel(run))}<span class="meta">${esc(runStats(run))}</span>${compact ? "" : progress(passed(run), run.tasks.length)}</button>`;
  }
  function renderConnection() {
    const connected = !state.runError && state.updated;
    const text = connected
      ? "Connected · local machine"
      : state.runError
        ? "Reconnecting · showing last results"
        : "Connecting to local machine…";
    replace(
      $("connection"),
      `${connected ? '<img class="connection-mark" src="/assets/ringside-mark.svg" alt="">' : ""}${esc(text)}`,
    );
    $("compact-connection").textContent = state.refresh
      ? `${state.updated ? `Last update ${age(state.updated)} · ` : ""}${text.toLowerCase()}`
      : "Auto-refresh paused · showing last results";
    $("runs-error").hidden = !state.runError;
    $("runs-error").textContent = state.runError
      ? `Runs unavailable: ${state.runError}. Showing the last received results.`
      : "";
  }
  function renderRuns() {
    retarget();
    renderConnection();
    const live = state.runs.filter((r) => r.state === "live");
    const needs = state.runs.reduce((sum, r) => sum + attention(r), 0);
    replace(
      $("run-summary"),
      badge(`${live.length} running`, "working") +
        badge(`${needs} ${needs === 1 ? "needs" : "need"} attention`, "retry") +
        badge(
          `${state.runs.filter((r) => r.state === "finished" && !attention(r)).length} completed`,
          "pass",
        ),
    );
    for (const [id, runs] of [
      ["running-now", live],
      ["recent-runs", state.runs.filter((r) => r.state !== "live")],
    ]) {
      replace(
        $(id),
        runs
          .map(
            (r) =>
              `<button data-run="${esc(r.run_id)}" data-focus="${id}:${esc(r.run_id)}" aria-pressed="${selectedRun()?.run_id === r.run_id}">${dot(attention(r) ? "retry" : r.state === "live" ? "working" : "pass")}${esc(runLabel(r))}</button>`,
          )
          .join("") || '<p class="meta empty-note">None yet</p>',
      );
    }
    replace(
      $("run-picker"),
      visibleRuns()
        .map((r) => runButton(r))
        .join("") ||
        `<p class="empty">${state.search ? "No runs match your search." : "No runs yet. Start a Ringer run to see its progress here."}</p>`,
    );
    const run = selectedRun();
    replace($("run-name"), run ? runHeading(run) : "");
    $("run-meta").textContent = run
      ? `${run.tasks.length} tasks · ${run.identity || "identity not reported"} · ${runStatus(run)} · started ${age(run.started_at)}`
      : "";
    $("updated").textContent = state.updated
      ? `Updated ${age(state.updated)}`
      : "";
    if (!run) {
      replace(
        $("task-table"),
        '<p class="empty">Select a run to inspect its tasks.</p>',
      );
      replace($("task-inspector"), '<p class="meta">No task selected.</p>');
    } else {
      const chosen = selectedTask(run);
      replace(
        $("task-table"),
        `<table class="task-table"><thead><tr><th>Task</th><th>Model / harness</th><th>Status</th><th>Time</th></tr></thead><tbody>${visibleTasks(
          run,
        )
          .map((t) => {
            const i = run.tasks.indexOf(t);
            return `<tr class="${chosen === t ? "selected" : ""}"><td><button class="task-select" data-task="${esc(keyOf(t, i))}" data-focus="task:${esc(keyOf(t, i))}" aria-pressed="${chosen === t}">${esc(keyOf(t, i))}</button>${ticketLine(t, "div")}</td><td class="meta">${esc(t.model || "Model not reported")} · ${esc(t.engine || "Unknown harness")}</td><td>${badge(label(t, run), kind(t, run))}</td><td class="meta">${kind(t, run) === "waiting" ? "—" : esc(duration(t.elapsed_s))}</td></tr>`;
          })
          .join(
            "",
          )}</tbody></table>${!visibleTasks(run).length ? '<p class="empty">No tasks match this search.</p>' : ""}`,
      );
      renderInspector(run, chosen);
    }
    $("compact-title").textContent =
      `${live.length} ${live.length === 1 ? "run" : "runs"} in progress`;
    $("compact-attention").textContent = needs
      ? `${needs} ${needs === 1 ? "task needs" : "tasks need"} attention`
      : "No tasks need attention";
    const compactRuns = [
      ...live,
      ...state.runs.filter((r) => r.state !== "live" && attention(r)),
    ];
    replace(
      $("compact-runs"),
      (compactRuns.length ? compactRuns : state.runs.slice(0, 3))
        .map((r) => runButton(r, true))
        .join("") || '<p class="empty">Waiting for your next run.</p>',
    );
    if (state.view === "logs") {
      renderLogCheck();
      renderTrail();
    }
  }
  function checkHTML(task) {
    const failed =
      (task.check_returncode !== null &&
        task.check_returncode !== undefined &&
        num(task.check_returncode) !== 0) ||
      task.check_timed_out;
    const reported =
      (task.check_returncode !== null && task.check_returncode !== undefined) ||
      task.check_timed_out;
    return `<p class="check-label ${failed ? "retry" : "meta"}">${failed ? "Last check failed" : reported ? "Last check passed" : "Check has not reported yet"}</p><pre class="check-output${failed ? " check-failed" : ""}">${esc(task.check_output_tail || task.setup_error || (reported ? `Exit code: ${task.check_returncode}${task.check_timed_out ? " · timed out" : ""}` : "No check output yet."))}</pre>`;
  }
  function renderInspector(run, task) {
    if (!task) {
      replace(
        $("task-inspector"),
        '<p class="empty">No tasks have reported yet.</p>',
      );
      return;
    }
    const k = kind(task, run),
      attempts = num(task.attempts);
    const result = state.artifacts.find(
      (a) => a.current_run_id === run.run_id || a.name === run.run_name,
    );
    replace(
      $("task-inspector"),
      `<p class="section-label">Selected task</p><h3>${esc(keyOf(task, run.tasks.indexOf(task)))}</h3>${ticketLine(task, "p")}${badge(`${label(task, run)}${attempts ? ` · attempt ${attempts}${task.max_attempts ? ` of ${task.max_attempts}` : ""}` : ""}`, k)}${checkHTML(task)}${k === "retry" ? '<p class="retry">This task is retrying. Its failed check stays visible.</p>' : ""}<p class="meta">${esc(task.engine || "Unknown harness")} · ${esc(task.model || "Model not reported")} · ${esc(duration(task.elapsed_s))}</p>${currentSteps(run, task) || (task.activity && ["working", "retry"].includes(k) ? `<p class="meta">${esc(task.activity)}</p>` : "")}<div class="inspector-actions"><button data-action="logs" data-focus="logs">View logs</button><button data-action="result" data-focus="result" ${result ? "" : "disabled"}>Open result</button></div><details data-detail="${esc(run.run_id)}:${esc(keyOf(task))}"><summary>Task brief &amp; check</summary><p>${esc(task.spec || task.spec_short || "No brief reported.")}</p><pre class="check-output">${esc(task.check || "No check reported.")}</pre>${task.verified ? `<p class="meta">${esc(task.verified)}</p>` : ""}</details>`,
    );
  }
  function showView(view) {
    if (!["runs", "outputs", "models", "logs"].includes(view)) view = "runs";
    state.view = view;
    for (const [name, id] of [
      ["runs", "runs-panel"],
      ["outputs", "artifacts-panel"],
      ["models", "models-panel"],
      ["logs", "logs-panel"],
    ])
      $(id).hidden = name !== view;
    document.querySelectorAll("[data-view]").forEach((b) => {
      if (b.dataset.view === view) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    });
    $("breadcrumb").textContent =
      `Workspace / ${{ runs: "Live runs", outputs: "Outputs", models: "Models", logs: "Worker log" }[view]}`;
    if (view === "models") fetchModels();
    if (view !== "logs") {
      state.logKey = "";
      state.logGeneration++;
    }
    retarget();
  }
  function chooseRun(id) {
    state.runId = id;
    state.taskKey = "";
    state.search = "";
    $("search").value = "";
    storage("ringside-run", id);
    setCompact(false);
    showView("runs");
    renderRuns();
  }
  async function setCompact(value) {
    state.compact = value;
    document.querySelector(".shell").classList.toggle("compact", value);
    $("compact-panel").hidden = !value;
    if (bridge)
      try {
        await bridge.resize(value ? 400 : 1440, value ? 598 : 960);
      } catch (_) {}
  }
  function normalizeLibrary(payload) {
    const entries =
      payload?.artifacts &&
      typeof payload.artifacts === "object" &&
      !Array.isArray(payload.artifacts)
        ? payload.artifacts
        : {};
    return Object.entries(entries)
      .filter(([, v]) => v && typeof v === "object")
      .map(([name, a]) => ({
        ...a,
        name,
        versions: (Array.isArray(a.versions) ? a.versions : [])
          .map((v, i) => ({ ...v, key: String(v.path || v.run_id || i) }))
          .sort(
            (a, b) =>
              (Date.parse(b.finished_at) || 0) -
              (Date.parse(a.finished_at) || 0),
          ),
      }))
      .sort(
        (a, b) =>
          (a.state === "live" ? 0 : 1) - (b.state === "live" ? 0 : 1) ||
          a.name.localeCompare(b.name),
      );
  }
  const artifact = () =>
    state.artifacts.find((a) => a.name === state.artifactName);
  const sanitize = (name) =>
    String(name)
      .replace(/[^A-Za-z0-9._-]+/g, "-")
      .replace(/^[.-]+|[.-]+$/g, "") || "artifact";
  function artifactHref(a, version) {
    const path = String(version?.path || a.live_path || "").replace(/\\/g, "/");
    const index = path.lastIndexOf("/artifacts/");
    const relative =
      index >= 0 ? path.slice(index + 11) : path.replace(/^\/?artifacts\//, "");
    const pieces = relative.split("/").filter(Boolean);
    if (pieces.includes("..") || pieces.includes(".") || path.includes("\0"))
      return "";
    if (version)
      return pieces.length
        ? "/artifacts/" + pieces.map(encodeURIComponent).join("/")
        : "";
    return `/artifacts/live/${encodeURIComponent(sanitize(a.name))}.html`;
  }
  function renderOutputs() {
    if (!artifact()) {
      state.artifactName = state.artifacts[0]?.name || "";
      state.version = "live";
    }
    const a = artifact();
    if (
      state.version !== "live" &&
      !a?.versions.some((v) => v.key === state.version)
    )
      state.version = "live";
    const items = state.artifacts.filter((a) =>
      a.name.toLowerCase().includes(state.outputSearch),
    );
    replace(
      $("output-items"),
      items
        .map(
          (a) =>
            `<button class="output-item" data-output="${esc(a.name)}" data-focus="output:${esc(a.name)}" aria-pressed="${a.name === state.artifactName}">${esc(a.name)}<span class="meta">${esc(a.identity || "Local output")} · ${esc(a.state || "unknown")} · ${esc(age(a.updated_at))}</span></button>`,
        )
        .join("") || '<p class="empty">No outputs match.</p>',
    );
    $("output-count").textContent =
      `Showing ${items.length} of ${state.artifacts.length} outputs`;
    $("artifact-name").textContent = a?.name || "No output selected";
    $("artifact-status").textContent = a
      ? a.state === "live"
        ? "Live"
        : a.state || "Unknown"
      : "";
    $("artifact-status").className =
      `badge ${a?.state === "live" ? "working" : a?.state === "pass" ? "pass" : a?.state === "fail" || a?.state === "died" ? "fail" : ""}`;
    $("artifact-status").hidden = !a;
    $("artifact-version").disabled = !a;
    replace(
      $("artifact-version"),
      a
        ? `<option value="live">Version: ${a.state === "live" ? "now" : "latest"}</option>${a.versions.map((v) => `<option value="${esc(v.key)}">${esc(v.finished_at ? new Date(v.finished_at).toLocaleString() : v.run_id || "Saved version")} · ${esc(v.outcome || "unknown")}</option>`).join("")}`
        : "",
    );
    $("artifact-version").value = state.version;
    $("open-folder").disabled = !a;
    $("preview-note").textContent = a
      ? state.version === "live" && a.state === "live"
        ? "Live preview · automatic refresh"
        : "Saved output · fixed version"
      : "";
    $("library-error").hidden = !state.libraryError;
    $("library-error").textContent = state.libraryError
      ? `Outputs unavailable: ${state.libraryError}. Showing the last received outputs.`
      : "";
    loadPreview();
  }
  async function loadPreview() {
    const a = artifact();
    if (!a) {
      state.frameGeneration++;
      state.frameKey = "";
      state.frameContent = "";
      replace(
        $("frame-wrap"),
        '<p class="empty">No outputs yet. Results will appear here when a run publishes an artifact.</p>',
      );
      return;
    }
    const v =
      state.version === "live"
        ? null
        : a.versions.find((v) => v.key === state.version);
    const href = artifactHref(a, v),
      key = `${a.name}|${state.version}|${href}`;
    if (key === state.frameKey && (v || a.state !== "live")) return;
    const generation = ++state.frameGeneration;
    try {
      const raw = bridge
        ? await bridge.readArtifact(v?.path || a.live_path)
        : await request(href, "text");
      if (generation !== state.frameGeneration) return;
      // Preserve the existing local-artifact viewer: resolve deliverable links,
      // suppress standalone meta-refresh, and update live content in place.
      const baseHref = bridge
        ? bridge.artifactURL(v?.path || a.live_path)
        : new URL(href, window.location.href).href;
      const base = `<base href="${esc(baseHref)}" target="_blank">`;
      let html = raw.replace(
        /<meta[^>]+http-equiv=["']?refresh["']?[^>]*>/gi,
        "",
      );
      // The sandbox does not reach a tab that a link opens, so also forbid
      // script here, ahead of everything the worker wrote. Only a doctype (and
      // comments before it) may come first, or the page drops to quirks mode.
      // Whitespace here is HTML's: \s also matches characters that open the body.
      const lead =
        /^(?:[\t\n\f\r ]|<!--(?!-?>)(?:(?!--!?>)[^])*-->)*<!doctype[^>]*>/i.exec(
          html,
        )?.[0] || "";
      html = `${lead}<meta http-equiv="Content-Security-Policy" content="script-src 'none'">${base}${html.slice(lead.length)}`;
      if (key === state.frameKey && html === state.frameContent) return;
      const current = $("frame-wrap").querySelector("iframe");
      if (key === state.frameKey && current?.contentDocument?.documentElement) {
        try {
          morphPreview(
            current.contentDocument.documentElement,
            new DOMParser().parseFromString(html, "text/html").documentElement,
          );
          state.frameContent = html;
          return;
        } catch (_) {
          /* recover with a fresh frame */
        }
      }
      state.frameKey = key;
      state.frameContent = html;
      const iframe = document.createElement("iframe");
      iframe.title = `${a.name} output preview`;
      // Set before srcdoc. No scripts: a worker wrote this page. Same origin
      // lets the refresh above update it in place; popups let its links open.
      iframe.setAttribute(
        "sandbox",
        "allow-same-origin allow-popups allow-popups-to-escape-sandbox allow-downloads",
      );
      iframe.srcdoc = html;
      $("frame-wrap").replaceChildren(iframe);
    } catch (error) {
      if (generation !== state.frameGeneration) return;
      state.frameKey = "";
      replace(
        $("frame-wrap"),
        `<p class="empty">Could not load this output: ${esc(error.message)}. It will retry on the next refresh.</p>`,
      );
    }
  }
  // Retain the preview's DOM nodes so scroll position and disclosures survive polling.
  function morphPreview(have, want) {
    if (have.nodeType === 1) {
      for (const name of have.getAttributeNames())
        if (
          !(name === "open" && have.tagName === "DETAILS") &&
          !want.hasAttribute(name)
        )
          have.removeAttribute(name);
      for (const name of want.getAttributeNames())
        if (
          !(name === "open" && have.tagName === "DETAILS") &&
          have.getAttribute(name) !== want.getAttribute(name)
        )
          have.setAttribute(name, want.getAttribute(name));
    }
    const old = [...have.childNodes],
      keyed = new Map(
        old
          .filter((n) => n.nodeType === 1 && n.getAttribute("data-key"))
          .map((n) => [n.getAttribute("data-key"), n]),
      );
    let position = 0;
    const desired = [...want.childNodes].map((w) => {
      const key = w.nodeType === 1 ? w.getAttribute("data-key") : null;
      let h = key ? keyed.get(key) : null;
      if (!key)
        while (position < old.length) {
          const candidate = old[position++];
          if (candidate.nodeType === 1 && candidate.getAttribute("data-key"))
            continue;
          h = candidate;
          break;
        }
      if (
        !h ||
        h.nodeType !== w.nodeType ||
        (h.nodeType === 1 && h.tagName !== w.tagName)
      )
        return w;
      if (h.nodeType === 3 || h.nodeType === 8) {
        if (h.nodeValue !== w.nodeValue) h.nodeValue = w.nodeValue;
      } else if (h.nodeType === 1) morphPreview(h, w);
      return h;
    });
    desired.forEach((node, i) => {
      if (have.childNodes[i] !== node)
        have.insertBefore(node, have.childNodes[i] || null);
    });
    while (have.childNodes.length > desired.length) have.lastChild.remove();
  }
  function renderModels() {
    const rows = state.taskType
      ? (state.models?.groups || []).filter(
          (r) => r.task_type === state.taskType,
        )
      : state.models?.rollup || [];
    // Keep the API's evidence-based routing order and quarantine misrouted data.
    const sorted = state.taskType
      ? [...rows].sort(
          (a, b) =>
            num(Boolean(a.misrouted || a.unattributed)) -
              num(Boolean(b.misrouted || b.unattributed)) ||
            num(b.first_try_pass_rate) - num(a.first_try_pass_rate) ||
            num(b.tasks) - num(a.tasks),
        )
      : rows;
    $("models-status").textContent = state.modelError
      ? `Models unavailable: ${state.modelError}`
      : state.models
        ? `Updated ${age(state.models.generated_at)}`
        : "Loading models…";
    $("models-status").classList.toggle("error", Boolean(state.modelError));
    const types = [
      ...new Set((state.models?.groups || []).map((r) => r.task_type)),
    ].sort();
    replace(
      $("task-type"),
      '<option value="">All task types</option>' +
        types
          .map((t) => `<option value="${esc(t)}">Task type: ${esc(t)}</option>`)
          .join(""),
    );
    $("task-type").value = state.taskType;
    const modelName = (r) =>
      `${esc(r.model_display || r.model || "Unknown")}${num(r.tasks) < 5 ? '<span class="meta retry">Low sample</span>' : ""}${r.misrouted || r.unattributed ? '<span class="meta retry">Not ranked · quarantined data</span>' : r.unregistered ? '<span class="meta retry">Unregistered</span>' : ""}`;
    // Nothing scored is not a 0% pass rate, and no recorded usage is not 0 tokens.
    const rate = (value, r) =>
      num(r.tasks) ? `${Math.round(num(value) * 100)}%` : "—";
    const tokens = (...values) => {
      const known = values.filter((v) => v != null);
      return known.length
        ? known.reduce((sum, v) => sum + num(v), 0).toLocaleString()
        : "—";
    };
    const speed = (r) =>
      r.median_duration_ms == null
        ? "—"
        : esc(duration(r.median_duration_ms / 1000));
    replace(
      $("model-rows"),
      sorted
        .map(
          (r) =>
            `<tr class="${num(r.tasks) < 5 ? "low-sample" : ""}"><td>${modelName(r)}</td><td>${esc(r.harness || r.engine || "Unknown")}</td><td><span class="rate">${rate(r.first_try_pass_rate, r)}</span>${num(r.tasks) ? progress(num(r.first_try_pass_rate) * 100, 100) : ""}</td><td>${num(r.tasks)}</td><td>${num(r.attempts)}</td><td>${speed(r)}</td></tr>`,
        )
        .join("") ||
        `<tr><td colspan="6">${state.modelError ? "No model results are available." : "No executed checks recorded for this task type yet."}</td></tr>`,
    );
    replace(
      $("model-signal-rows"),
      sorted
        .map(
          (r) =>
            `<tr><td>${modelName(r)}</td><td>${esc(r.lab || "Unknown")}</td><td>${esc(r.harness || r.engine || "Unknown")}</td><td>${esc(r.access || "Unknown")}</td><td>${r.misrouted || r.unattributed ? "Not ranked" : esc(r.tier || "Unranked")}</td><td>${num(r.tasks)}</td><td>${rate(r.first_try_pass_rate, r)}</td><td>${rate(r.pass_rate, r)}</td><td>${tokens(r.median_tokens)}</td><td>${tokens(r.total_tokens)}</td><td>${tokens(r.total_input, r.total_cache_write)}</td><td>${tokens(r.total_output)}</td><td>${tokens(r.total_cache_read)}</td><td>${speed(r)}</td><td>${esc(calendarDate(r.last_seen))}</td><td class="judgment-notes">${esc(r.latest_note || (r.notes || []).join("\n"))}</td></tr>`,
        )
        .join(""),
    );
  }
  // Open Engine lanes, shown above every view and polled even when auto-refresh
  // is off. With controls on offer it is one row per lane with its limit and
  // Pause or Resume; otherwise one chip per lane. Controls only ever show what
  // the server has confirmed.
  function installLanesPanel() {
    const LANES_REFRESH_MS = 5000;
    // The producer refreshes roughly every 5 minutes even mid-run, so a snapshot
    // older than ~3x that means the writer stopped. Say so; never show it as live.
    const STALE_AFTER_MS = 15 * 60 * 1000;
    // A forgotten pause is what the banner exists to surface.
    const QUEUE_PAUSED_WARN_MINUTES = 1440;
    // A running check this old that has not said what it uses is on older code.
    const OLD_CODE_AFTER_MS = 3 * 60 * 1000;
    // Longer than the server's own limit on an action.
    const ACTION_TIMEOUT_MS = 30000;
    const STATE_RETRY_MS = 60000;
    const BUSY_RETRY_MS = 2000;
    const WAITING = "applies at the next check";
    const PARK_WORDS = {
      credit: "out of credit",
      overload: "overloaded",
      auth: "signed out",
      retired: "model retired",
      fastfail: "failing to start",
    };
    const DONE_NOTE_MS = 60000;
    const MONTHS = [
      "Jan",
      "Feb",
      "Mar",
      "Apr",
      "May",
      "Jun",
      "Jul",
      "Aug",
      "Sep",
      "Oct",
      "Nov",
      "Dec",
    ];
    const KNOWN_STATES = new Set([
      "running",
      "stuck",
      "paused",
      "failing",
      "idle",
    ]);
    const panel = $("lanes-panel");
    if (!panel) return;
    let snapshot = null; // the last /api/lanes answer
    let confirmed = null; // Open Engine's own answer: {state, at}
    let busy = false;
    let note = null; // what the last action said: {key, text, error, at}
    let drawn = null;
    let sent = 0; // /api/lanes requests
    let shown = 0; // the newest of them that still counts
    let actions = 0;
    let reading = false;
    let readError = "";
    let readFailedAt = 0;
    let unsure = false; // an action's result is unknown and not yet re-read

    const offered = (feature) => !bridge && state.features.includes(feature);
    // A framing page could trick a click, so a framed page gets no control.
    function framed() {
      try {
        return window.top !== window.self;
      } catch (_) {
        return true;
      }
    }
    const queueControls = () => offered("oe_queue") && !framed();
    const laneControls = () => queueControls() && offered("oe_lanes");

    function safeState(lane) {
      const state = String(lane?.state ?? "");
      if (state === "failing" && isHandoff(lane)) return "handoff";
      return KNOWN_STATES.has(state) ? state : "unknown";
    }
    // "Mon D, HH:MM" in the viewer's local time. The date is needed because a
    // lane can stay parked for days; a month name is unambiguous in any locale.
    function localStamp(d) {
      const hh = String(d.getHours()).padStart(2, "0");
      const mm = String(d.getMinutes()).padStart(2, "0");
      return `${MONTHS[d.getMonth()] ?? "?"} ${d.getDate()}, ${hh}:${mm}`;
    }
    function laneDetail(lane) {
      switch (safeState(lane)) {
        case "running":
          return `running ${num(lane.running_minutes)}m`;
        case "stuck":
          return `stuck, running ${num(lane.running_minutes)}m`;
        case "paused": {
          const until = Date.parse(
            typeof lane.paused_until === "string" ? lane.paused_until : "",
          );
          return Number.isFinite(until)
            ? `paused til ${localStamp(new Date(until))}`
            : "paused";
        }
        case "failing":
          return `failing ${num(lane.ok)}/${num(lane.recent)}`;
        case "handoff":
          return HANDOFF_TEXT;
        case "idle":
          return "idle";
        default:
          return "unknown";
      }
    }
    function laneTitle(lane) {
      const parts = [`state: ${safeState(lane)}`];
      if (lane.recent)
        parts.push(
          `${num(lane.ok)}/${num(lane.recent)} produced a result over ${num(lane.span_hours)}h`,
        );
      if (lane.credit_dead)
        parts.push(`${num(lane.credit_dead)} credit-dead launch(es) excluded`);
      if (typeof lane.paused_until === "string" && lane.paused_until)
        parts.push(`parked until ${lane.paused_until}`);
      return parts.join(" - ");
    }
    // One malformed row degrades to a single "unknown" chip. It must never throw
    // out of the render, which would freeze every other chip on its old value.
    function chipFor(lane) {
      const chip = (state, engine, detail, title = "") =>
        `<span class="lane-chip state-${esc(state)}" title="${esc(title)}"><span class="lane-engine">${esc(engine)}</span><span class="lane-detail">${esc(detail)}</span></span>`;
      if (!lane || typeof lane !== "object")
        return chip("unknown", "?", "unknown");
      const engine =
        typeof lane.engine === "string" && lane.engine ? lane.engine : "?";
      try {
        return chip(safeState(lane), engine, laneDetail(lane), laneTitle(lane));
      } catch (_) {
        return chip("unknown", engine, "unknown");
      }
    }
    function staleNote(payload) {
      const generated = Date.parse(payload?.generated_utc ?? "");
      const age = Date.now() - generated;
      return Number.isFinite(generated) && age >= STALE_AFTER_MS
        ? `stale - last updated ${Math.round(age / 60000)}m ago`
        : null;
    }
    // hasButton: Resume queue is on screen, so the command is not named.
    function queuePausedBanner(qp, hasButton = false) {
      if (!qp || typeof qp !== "object") return "";
      const pausedMs = Date.parse(
        typeof qp.paused_at === "string" ? qp.paused_at : "",
      );
      // The producer stamps age_minutes, so it freezes when the producer stops;
      // paused_at against the wall clock keeps ageing.
      let age = Number(qp.age_minutes);
      if (Number.isFinite(pausedMs)) {
        const wallAge = (Date.now() - pausedMs) / 60000;
        age = Number.isFinite(age) ? Math.max(age, wallAge) : wallAge;
      }
      const warn =
        qp.corrupt === true ||
        (Number.isFinite(age) && age >= QUEUE_PAUSED_WARN_MINUTES);
      let text = `Queue paused · flag unreadable${hasButton ? "" : " · oe resume clears it"}`;
      if (qp.corrupt !== true) {
        const since = Number.isFinite(pausedMs)
          ? localStamp(new Date(pausedMs))
          : "unknown time";
        const reason =
          typeof qp.reason === "string" && qp.reason.trim()
            ? qp.reason.trim()
            : "no reason given";
        text = `Queue paused · since ${since} · ${reason}${hasButton ? "" : " · oe resume to restart"}`;
      }
      return `<div class="queue-paused-banner${warn ? " queue-paused-warn" : ""}" role="status">${esc(text)}</div>`;
    }

    // Empty once the scheduler uses what was asked for.
    function appliedNote(asked, applied, tick, now) {
      if (!applied) return WAITING;
      const matches = applied.value === asked;
      if (!tick?.running) return matches ? "" : WAITING;
      const started = Date.parse(tick.started);
      const sameTick =
        applied.pid === tick.pid &&
        Math.abs(Date.parse(applied.tick_started_utc) - started) <= 1000;
      if (sameTick) {
        if (matches) return "";
        return typeof asked === "number" && typeof applied.value === "number"
          ? `${asked} from the next check (now ${applied.value})`
          : WAITING;
      }
      // Another process is running now: the file's values are not its values.
      return now - started > OLD_CODE_AFTER_MS
        ? "the running check is on older code"
        : WAITING;
    }

    const objects = (list) =>
      Array.isArray(list)
        ? list.filter((item) => item && typeof item === "object")
        : [];
    // One picture from the snapshot and from Open Engine's last answer, which
    // wins until a snapshot written after it arrives.
    function model() {
      const rows = objects(snapshot?.lanes);
      const generated = Date.parse(snapshot?.generated_utc ?? "");
      const overtaken =
        rows.length &&
        confirmed &&
        generated >= Math.floor(confirmed.at / 1000) * 1000;
      // A state read from before an unknown result does not override either.
      const answer =
        overtaken || (unsure && rows.length) ? null : confirmed?.state;
      const known = new Map(
        objects(confirmed?.state.lanes).map((l) => [l.lane, l]),
      );
      const names = rows.length
        ? rows.map((row) => [row.engine, row])
        : [...known.keys()].map((name) => [name, null]);
      const lanes = names.map(([name, row]) => {
        const info = known.get(name);
        const now = answer && info;
        const pause = now ? info.pause : row?.operator_pause;
        let park = null;
        if (now) park = info.park;
        else if (row?.park_kind || (row?.state === "paused" && !pause))
          park = {
            kind: row.park_kind,
            until: row.paused_until,
            reason: row.park_reason,
          };
        // A lane you paused also reads as held by hand until you lift it: say
        // that once, unless the hold has an end or a reason of its own.
        if (
          pause &&
          park?.kind === "manual" &&
          !endOf(park) &&
          (!park.reason || park.reason === pause.reason)
        )
          park = null;
        return {
          name: typeof name === "string" ? name : "",
          row,
          info,
          pause,
          park,
          max: now ? info.max : row?.max,
        };
      });
      let queue = snapshot?.queue_paused;
      if (queue === undefined && rows.length) queue = null;
      if (answer?.queue)
        queue = answer.queue.paused
          ? {
              paused_at: answer.queue.at,
              reason: answer.queue.reason,
              corrupt: answer.queue.corrupt,
            }
          : null;
      const applied =
        snapshot?.controls_applied !== undefined
          ? snapshot.controls_applied
          : confirmed?.state.applied;
      return {
        rows,
        lanes,
        queue,
        applied,
        tick: snapshot?.tick ?? confirmed?.state.tick,
        total: answer ? answer.total?.max : snapshot?.total_max,
        totalDefault: confirmed?.state.total?.default,
        running: snapshot?.running_total,
        autoCloud: answer
          ? answer.auto_cloud_available
          : snapshot?.auto_cloud_available,
        errors: objects(answer ? answer.errors : snapshot?.controls_error),
      };
    }

    const off = () => (busy ? " disabled" : "");
    function control(oe, focus, text, attrs = "") {
      return `<button type="button" data-focus="${esc(focus)}" data-oe="${oe}"${attrs}${off()}>${text}</button>`;
    }
    function picker(target, value, fallback, label) {
      const choices = Array.from({ length: 10 }, (_, i) => i + 1);
      if (!choices.includes(value)) choices.unshift(value);
      const options = choices
        .map(
          (n) =>
            `<option value="${num(n)}"${n === value ? " selected" : ""}>${num(n)}</option>`,
        )
        .join("");
      const reset = Number.isFinite(fallback) ? `Reset to ${fallback}` : "Reset";
      const held = busy || unsure ? " disabled" : "";
      return `<select data-focus="oe:max:${esc(target)}" data-oe-max="${esc(target)}" aria-label="${esc(label)}"${held}>${options}<option value="reset">${reset}</option></select>`;
    }
    const noteLine = (text) =>
      text ? `<p class="oe-note">${esc(text)}</p>` : "";
    function actionNote(key) {
      if (note?.key !== key || !note.text) return "";
      if (!note.error && Date.now() - note.at > DONE_NOTE_MS) return "";
      return note.error
        ? `<p class="oe-note error" role="alert">${esc(note.text)}</p>`
        : `<p class="oe-note done" role="status">${esc(note.text)}</p>`;
    }
    function ticketNumber(issue) {
      // The snapshot names tickets by number only; a run's check names the repo.
      const repo = state.runs
        .flatMap((run) => run.tasks.map(ticketOf))
        .find((t) => t?.repo && t.issue === String(issue))?.repo;
      return repo
        ? ticketAnchor(repo, issue, `#${issue}`, `lane-ticket:${issue}`)
        : `#${issue}`;
    }
    // When a park ends; null for none. 2099 is how "until someone lifts it" is
    // written.
    function endOf(park) {
      const until = new Date(park.until ?? NaN);
      return Number.isFinite(until.getTime()) && until.getFullYear() < 2099
        ? until
        : null;
    }
    function heldText(park, via) {
      const what = Object.hasOwn(PARK_WORDS, park.kind)
        ? PARK_WORDS[park.kind]
        : "unavailable";
      const end = endOf(park);
      return `${what}${end ? ` until ${localStamp(end)}` : ""}${via ? ` (shared with ${via})` : ""}${park.reason ? `: ${park.reason}` : ""}`;
    }
    const activity = (row) =>
      row?.active ??
      (row?.state === "running" || row?.state === "stuck" ? row.state : null);
    // Open Engine can still list a lane it no longer has, with no limit.
    const gone = (lane) =>
      lane.max === null && !lane.pause && !activity(lane.row);
    function laneRow(lane, m) {
      const { name, row, pause, park } = lane;
      const active = activity(row);
      const tickets = (Array.isArray(row?.tickets) ? row.tickets : [])
        .filter(Number.isInteger)
        .map(ticketNumber)
        .join(" ");
      const working =
        active === "stuck"
          ? `stuck ${tickets}${row.active_minutes ? ` for ${num(row.active_minutes)}m` : ""}`
          : `running ${tickets}`;
      let health = safeState(row);
      if (health === "paused" || health === "running" || health === "stuck")
        health = "idle";
      const lines = [];
      let held = false;
      if (pause) {
        if (active)
          lines.push(
            active === "stuck"
              ? `paused - ${working}`
              : `paused - finishing ${tickets}`,
          );
        const reason = pause.reason ? `: ${esc(pause.reason)}` : "";
        lines.push(`paused by you${reason}`);
      } else if (active) lines.push(working);
      if (park) lines.push(esc(heldText(park, row?.paused_via)));
      if (!lines.length && holdText(m) && (!row || health === "idle")) {
        held = true;
        lines.push("holding new work");
      }
      if (!lines.length)
        lines.push(
          !row
            ? "no activity information"
            : health === "failing"
              ? `failing ${num(row.ok)}/${num(row.recent)}`
              : health === "handoff"
                ? HANDOFF_TEXT
                : health,
        );
      const tone =
        active === "stuck"
          ? "stuck"
          : pause
            ? "paused"
            : active
            ? "running"
            : park || held
              ? "paused"
              : row
                ? health
                : "unknown";
      let limit = "";
      let button = "";
      let limitNote = "";
      let pauseNote = "";
      if (Number.isFinite(lane.max)) limit = `max ${lane.max}`;
      if (laneControls() && name) {
        if (lane.info && !lane.info.fixed && Number.isFinite(lane.max)) {
          limit = `<label>max ${picker(name, lane.max, lane.info.default, `Limit for ${name}`)}</label>`;
          limitNote = appliedNote(
            lane.max,
            m.applied && { ...m.applied, value: m.applied.lanes?.[name] },
            m.tick,
            Date.now(),
          );
        }
        const paused =
          Array.isArray(m.applied?.paused) && m.applied.paused.includes(name);
        if (pause || paused)
          pauseNote = appliedNote(
            Boolean(pause),
            m.applied && { ...m.applied, value: paused },
            m.tick,
            Date.now(),
          );
        // A lane with no limit is gone: only a pause of yours can be lifted.
        if (lane.max !== null || pause)
          button = control(
          pause ? "resume" : "pause",
          `oe:pause:${name}`,
          pause ? "Resume" : "Pause",
          ` data-lane="${esc(name)}" aria-label="${pause ? "Resume" : "Pause"} ${esc(name)}"`,
        );
      }
      // Both waiting reads as one line.
      if (pauseNote === WAITING && limitNote && limitNote !== WAITING) {
        limitNote = `${WAITING} (now max ${m.applied.lanes[name]})`;
        pauseNote = "";
      }
      const said = [...new Set([limitNote, pauseNote])].map(noteLine).join("");
      return `<li class="oe-lane state-${tone}"><span class="lane-engine">${esc(name || "?")}</span><div class="oe-doing">${lines.map((line) => `<p class="lane-detail">${line}</p>`).join("")}</div><span class="oe-limit">${limit}</span><span class="oe-action">${button}</span>${said}${actionNote(`oe:max:${name}`)}${actionNote(`oe:pause:${name}`)}</li>`;
    }
    // An entry can also be about a hold left over from a file that is fine again,
    // which only its text says.
    const pausesDamaged = (errors) =>
      objects(errors).some(
        (e) => fileOf(e) === "pauses" && !/reads fine/.test(e.message),
      );
    // Why the scheduler is holding new work back, or "". A damaged pauses file
    // stops every launch; damaged limits do not.
    const holdText = (m) =>
      String(m.applied?.hold || "") ||
      (pausesDamaged(m.errors)
        ? "the paused lanes file cannot be read"
        : m.applied?.pauses_unreadable === true
          ? "the paused lanes file could not be read at the last check"
          : "");
    function queueBar(m) {
      const word = m.queue
        ? "paused"
        : holdText(m)
          ? "holding new work"
          : m.queue === undefined
            ? "unknown"
            : "running";
      let buttons = "";
      if (queueControls())
        buttons = (
          m.queue === undefined
            ? ["pause", "resume"]
            : [m.queue ? "resume" : "pause"]
        )
          .map((want) =>
            control(
              "queue",
              "oe:queue",
              want === "pause" ? "Pause queue" : "Resume queue",
              ` data-want="${want}"`,
            ),
          )
          .join("");
      const count = Number.isFinite(m.running) ? `Running ${m.running}` : "";
      let total = count;
      let said = "";
      if (Number.isFinite(m.total)) {
        if (laneControls()) {
          total = `<label>${count ? `${count} of max` : "Max running"} ${picker("", m.total, m.totalDefault, "Limit for all lanes")}</label>`;
          said = noteLine(
            appliedNote(
              m.total,
              m.applied && { ...m.applied, value: m.applied.total },
              m.tick,
              Date.now(),
            ),
          );
        } else total = `${count ? `${count} of max` : "Max running"} ${m.total}`;
      }
      return `<div class="oe-queue"><span>Queue: <strong>${word}</strong></span>${buttons}<span class="oe-total">${total}</span>${said}${actionNote("oe:queue")}${actionNote("oe:max:")}</div>`;
    }
    const fileOf = (error) =>
      String(error.file ?? "").match(/pauses|limits/)?.[0];
    function errorLine(error) {
      const message = String(error.message ?? "");
      const command = String(error.command ?? "");
      const file = fileOf(error);
      // No command means nothing to reset; an older answer sends none at all.
      const reset =
        file && error.command !== "" && laneControls()
          ? control(
              "reset",
              `oe:reset:${file}`,
              file === "pauses" ? "Reset paused lanes" : "Reset limits",
              ` data-file="${file}"`,
            )
          : "";
      const how =
        command && !message.includes(command)
          ? ` <code>${esc(command)}</code>`
          : "";
      return `<div class="oe-error" role="alert"><span>${esc(message)}${how}</span>${reset}${file ? actionNote(`oe:reset:${file}`) : ""}</div>`;
    }
    function rowsHTML(m) {
      let missing = "";
      if (!m.rows.length)
        missing = confirmed
          ? `No status snapshot - showing what Open Engine answered at ${localStamp(new Date(confirmed.at))}`
          : readError
            ? `No status snapshot - Open Engine did not answer: ${readError}`
            : "No status snapshot - asking Open Engine";
      if (!m.rows.length && confirmed && readError)
        missing += `. It has not answered since: ${readError}`;
      const stale = staleNote(snapshot);
      const hold = holdText(m);
      // A reset that worked takes its error line with it; keep what it said.
      const resetNote =
        note?.key.startsWith("oe:reset:") &&
        !m.errors.some((e) => note.key === `oe:reset:${fileOf(e)}`)
          ? actionNote(note.key)
          : "";
      return (
        (framed()
          ? '<p class="oe-warn">Open Ringside in its own tab to use the controls</p>'
          : "") +
        queuePausedBanner(m.queue, queueControls()) +
        queueBar(m) +
        (hold
          ? `<p class="oe-warn">Open Engine is holding new work: ${esc(hold)}</p>`
          : "") +
        resetNote +
        m.errors.map(errorLine).join("") +
        (m.autoCloud === false
          ? '<p class="oe-warn">auto-* tickets wait: no cloud lane is free to take them</p>'
          : "") +
        (missing ? `<p class="oe-warn">${esc(missing)}</p>` : "") +
        `<ul class="oe-lanes">${m.lanes
          .filter((lane) => !gone(lane))
          .map((lane) => laneRow(lane, m))
          .join("")}</ul>` +
        (stale ? `<span class="lanes-stale-note">${esc(stale)}</span>` : "")
      );
    }
    function chipsHTML() {
      const lanes = Array.isArray(snapshot.lanes) ? snapshot.lanes : [];
      const banner = queuePausedBanner(snapshot.queue_paused);
      if (!lanes.length && !banner) return "";
      const stale = staleNote(snapshot);
      return (
        banner +
        lanes.map(chipFor).join("") +
        (stale ? `<span class="lanes-stale-note">${esc(stale)}</span>` : "")
      );
    }
    // Redrawing would close a picker the operator has open.
    function pickerOpen() {
      const focused = document.activeElement;
      try {
        return Boolean(
          focused && panel.contains(focused) && focused.matches(":open"),
        );
      } catch (_) {
        return false; // a browser without :open
      }
    }
    function render(force = false) {
      if (!snapshot) return;
      readStateIfNeeded();
      if (!force && pickerOpen()) return;
      const rows = offered("oe_queue");
      const html = rows ? rowsHTML(model()) : chipsHTML();
      panel.classList.toggle("lanes-rows", rows);
      panel.classList.toggle(
        "lanes-stale",
        Boolean(html && staleNote(snapshot)),
      );
      panel.hidden = !html;
      // Compared with what was last drawn: the browser rewrites innerHTML.
      if (html === drawn) return;
      drawn = html;
      // Only rows have anything that can hold the focus.
      if (rows) replace(panel, html);
      else panel.innerHTML = html;
    }

    async function fetchLanes() {
      const number = ++sent;
      try {
        const payload = await request("/api/lanes");
        if (number <= shown) return;
        shown = number;
        snapshot = payload && typeof payload === "object" ? payload : {};
        readStateIfNeeded(true);
        render();
      } catch (_) {
        // Keep the last-known lanes on a failed fetch.
      }
    }
    // Starts a process on the server, so it is asked only when the snapshot
    // cannot answer: which lanes have a picker, or what to show without one.
    // Returns the error of a read that failed. A fresh read skips the server's
    // cache.
    async function readState(fresh = false) {
      const before = actions;
      try {
        const answer = await request(
          "/api/oe/state",
          "json",
          ACTION_TIMEOUT_MS,
          fresh ? { "X-Ringside-Fresh": "1" } : null,
        );
        // An action started since: this answer may be from before it.
        if (before !== actions) return;
        if (!answer?.ok || !answer.state)
          throw Object.assign(
            new Error(answer?.error?.message || "no answer"),
            { code: answer?.error?.code },
          );
        // From when the read started: a snapshot from after that is newer.
        const at = Date.now() - (Number(answer.age_s) || 0) * 1000;
        confirmed = { state: answer.state, at };
        unsure = false;
        readError = "";
      } catch (error) {
        if (before !== actions) return;
        readError = error.message;
        readFailedAt = Date.now();
        return error;
      }
    }
    // polled: a new snapshot answer has just arrived.
    function readStateIfNeeded(polled = false) {
      if (busy || reading || !offered("oe_queue")) return;
      const rows = objects(snapshot.lanes).length;
      // With no snapshot the answer is all there is: ask again once a minute.
      const due =
        polled && !rows && Date.now() - confirmed?.at >= STATE_RETRY_MS;
      if (confirmed && !unsure && !due) return;
      if (rows && !laneControls()) return;
      if (Date.now() - readFailedAt < STATE_RETRY_MS) return;
      reading = true;
      readState().finally(() => {
        reading = false;
        render();
      });
    }

    // null when no answer came back, so whether it happened is unknown.
    async function post(action, args) {
      try {
        const response = await fetch("/api/oe/action", {
          method: "POST",
          cache: "no-store",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action, args }),
          signal: AbortSignal.timeout(ACTION_TIMEOUT_MS),
        });
        const answer = await response.json();
        return typeof answer?.ok === "boolean" ? answer : null;
      } catch (_) {
        return null;
      }
    }
    // Disabling and redrawing both drop focus; put it back on the same control.
    function refocus(key) {
      const focused = document.activeElement;
      if (focused && focused !== document.body) return;
      [...panel.querySelectorAll("[data-focus]")]
        .find((n) => n.dataset.focus === key)
        ?.focus({ preventScroll: true });
    }
    async function act(action, args, key) {
      if (busy || !queueControls()) return null;
      busy = true;
      note = null;
      actions++;
      render(true);
      const answer = await post(action, args);
      // Snapshots asked for before now may predate the change.
      shown = sent;
      const code = answer?.error?.code;
      if (answer?.ok && answer.state) {
        confirmed = { state: answer.state, at: Date.now() };
        unsure = false;
      } else if (!answer || code === "unknown_result" || code === "internal") {
        unsure = true;
        if ((await readState())?.code === "busy") {
          await new Promise((resolve) => setTimeout(resolve, BUSY_RETRY_MS));
          await readState();
        }
      }
      if (answer?.error?.code !== "needs_confirm")
        note = {
          key,
          error: !answer?.ok,
          at: Date.now(),
          text: !answer
            ? "The connection dropped, so the result is unknown."
            : answer.ok
              ? String(answer.message ?? "")
              : `${answer.error?.message || code || "refused"}${code === "internal" ? " - the result is unknown" : ""}`,
        };
      busy = false;
      render(true);
      refocus(key);
      await fetchLanes();
      return answer;
    }

    // One dialog for both questions. Null when cancelled, else the reason typed.
    function ask({ title, message, ok, reason = false, careful = false }) {
      const dialog = $("oe-dialog");
      if (dialog.open) return Promise.resolve(null);
      $("oe-dialog-title").textContent = title;
      $("oe-dialog-message").textContent = message;
      $("oe-dialog-ok").textContent = ok;
      $("oe-reason-row").hidden = !reason;
      $("oe-reason").value = "";
      dialog.returnValue = "";
      return new Promise((resolve) => {
        dialog.addEventListener(
          "close",
          () =>
            resolve(
              dialog.returnValue === "ok" ? $("oe-reason").value.trim() : null,
            ),
          { once: true },
        );
        dialog.showModal();
        // A key press must not confirm something that cannot be taken back, or
        // that was not on screen when it was made.
        if (careful) $("oe-dialog-cancel").focus();
      });
    }
    // Asks, and on Cancel puts the focus back.
    async function askAt(key, question) {
      const answer = await ask(question);
      if (answer === null) refocus(key);
      return answer;
    }
    async function toggleQueue(want) {
      const queue = model().queue;
      const key = "oe:queue";
      if (want ? want === "pause" : !queue) {
        const reason = await askAt(key, {
          title: "Pause the queue?",
          message:
            "Nothing new starts until you resume. Claimed tickets are finished.",
          ok: "Pause queue",
          reason: true,
        });
        if (reason !== null) await act("queue.pause", { reason }, key);
        return;
      }
      const seen = queue && {
        reason: queue.reason || "",
        since: queue.paused_at,
        corrupt: queue.corrupt === true,
      };
      await liftPause("", seen, key, "queue.resume", {});
    }
    // The pause in Open Engine's answer, on a lane or (no name) the queue: null
    // when there is none, undefined when the answer cannot tell.
    function pauseIn(answer, name) {
      if (name) {
        const lane = objects(answer.lanes).find((l) => l.lane === name);
        if (!lane || pausesDamaged(answer.errors)) return undefined;
        return lane.pause
          ? { reason: lane.pause.reason || "", since: lane.pause.at }
          : null;
      }
      const queue = answer.queue;
      if (!queue) return undefined;
      return queue.paused
        ? {
            reason: queue.reason || "",
            since: queue.at,
            corrupt: queue.corrupt === true,
          }
        : null;
    }
    const second = (time) => Math.floor(Date.parse(time) / 1000) || 0;
    // seen is the pause on screen, or undefined when it could not be read.
    async function liftPause(name, seen, key, action, args) {
      // A pause known to have no reason has nothing to ask about.
      let quiet = Boolean(seen) && !seen.reason && !seen.corrupt;
      for (let shownPause = seen; ; quiet = false) {
        const unread = !shownPause || shownPause.corrupt;
        if (!quiet) {
          const answer = await askAt(key, {
            title: name ? `Resume ${name}?` : "Resume the queue?",
            message: shownPause?.reason
              ? `It was paused: ${shownPause.reason}`
              : unread
                ? "The reason it was paused could not be read."
                : "It is now paused with no reason given.",
            ok: name ? "Resume" : "Resume queue",
            // After a read it opens seconds after the click.
            careful: shownPause !== seen,
          });
          if (answer === null) return;
        }
        // It may have changed since it was shown: read it again.
        busy = true;
        actions++;
        note = { key, at: Date.now(), text: "Reading the pause again…" };
        render(true);
        const failed = await readState(true);
        busy = false;
        const now = failed ? undefined : pauseIn(confirmed.state, name);
        // Each pause has its own time. Its text can differ between the snapshot
        // and the answer, which shortens paths.
        const sameReason = now?.reason === (shownPause?.reason ?? "");
        const times = [second(shownPause?.since), second(now?.since)];
        const samePause = times.every(Boolean)
          ? times[0] === times[1]
          : sameReason;
        // Unknown is sent once the question has said so, or it could never be
        // lifted here. For a lane Open Engine has the file and answers itself.
        const send =
          now === undefined
            ? unread || Boolean(name && !failed)
            : now &&
              (unread
                ? sameReason
                : !now.corrupt && (samePause || (quiet && sameReason)));
        note =
          now === null
            ? {
                key,
                at: Date.now(),
                text: "It is not paused, so nothing was sent.",
              }
            : null;
        render(true);
        if (send) break;
        refocus(key);
        if (now === null) return;
        shownPause = now;
      }
      await act(action, args, key);
    }
    async function toggleLane(name, resume) {
      const lane = model().lanes.find((l) => l.name === name);
      if (!lane) return;
      const key = `oe:pause:${name}`;
      if (!resume) {
        const reason = await askAt(key, {
          title: `Pause ${name}?`,
          message:
            "No new tickets start on it until you resume. Claimed tickets are finished.",
          ok: "Pause",
          reason: true,
        });
        if (reason !== null)
          await act("lane.pause", { lane: name, reason }, key);
        return;
      }
      const seen = lane.pause && {
        reason: lane.pause.reason || "",
        since: lane.pause.at,
      };
      await liftPause(name, seen, key, "lane.resume", { lane: name });
    }
    async function reset(file) {
      const key = `oe:reset:${file}`;
      const answer = await act("controls.reset", { file }, key);
      if (answer?.error?.code !== "needs_confirm") return;
      const listed = [answer.error.lanes ?? answer.lanes ?? []].flat();
      const yes = await askAt(key, {
        title: "Reset paused lanes?",
        message: `${answer.error.message ?? ""}\nLanes: ${listed.join(", ")}`,
        ok: "Reset",
        careful: true,
      });
      if (yes !== null)
        await act("controls.reset", { file, confirm: true }, key);
    }
    state.lanesPanel = {
      render: () => render(),
      click(data) {
        if (busy || !queueControls()) return;
        if (data.oe === "queue") toggleQueue(data.want);
        else if (!laneControls()) return;
        else if (data.oe === "reset") reset(data.file);
        else toggleLane(data.lane, data.oe === "resume");
      },
      pick({ oeMax: target }, value) {
        if (!laneControls()) return;
        const max = value === "reset" ? null : Number(value);
        act(
          "limits.set",
          target ? { lane: target, max } : { total: max },
          `oe:max:${target}`,
        );
      },
    };
    fetchLanes();
    setInterval(fetchLanes, LANES_REFRESH_MS);
  }
  // Open Engine health: a badge fed by a background poll, and a dialog with the
  // findings and engine table when the operator asks.
  function installHealthPanel() {
    const btn = $("health-check-btn");
    const badge = $("health-badge");
    const dialog = $("health-dialog");
    const closeBtn = $("health-dialog-close");
    const table = $("health-table");
    const tbody = table?.querySelector("tbody");
    const engHead = $("health-engines-head");
    const engTable = $("health-engines-table");
    const engBody = engTable?.querySelector("tbody");
    if (!btn || !badge || !dialog || !closeBtn || !tbody || !engBody) return;

    // A message replaces the findings, so an engine table left over from an
    // earlier check must not stay on screen underneath it.
    function showRow(message) {
      table.hidden = false;
      tbody.innerHTML = `<tr><td colspan="5" class="health-empty">${esc(message)}</td></tr>`;
      engHead.hidden = true;
      engTable.hidden = true;
    }
    // Hand-offs are not counted. An older doctor sends no flag_kind: everything it
    // flags is failing.
    const isFailing = (e) => e.flagged && !isHandoff(e);
    const errorsOf = (data) =>
      Array.isArray(data.errors) ? data.errors.filter((e) => e) : [];
    // What the doctor could not check, then the tickets it did find.
    function renderFindings(data) {
      const errors = errorsOf(data).map(
        (e) =>
          `<tr><td colspan="5" class="health-error">${e.issue ? `#${esc(e.issue)}: ` : ""}${esc(e.reason)}</td></tr>`,
      );
      const tickets = data.tickets.map(
        (t) =>
          `<tr class="${data.partial ? "health-row-partial" : ""}"><td>#${esc(t.number)}</td><td>${esc(t.severity)}</td><td>${esc(t.kind)}</td><td>${esc(t.evidence)}</td><td>${esc(t.fix)}</td></tr>`,
      );
      if (!tickets.length) {
        const none = errors.length
          ? "no open findings in what could be checked"
          : "no open findings";
        tickets.push(
          `<tr><td colspan="5" class="health-empty">${none}</td></tr>`,
        );
      }
      table.hidden = false;
      tbody.innerHTML = [...errors, ...tickets].join("");
    }
    function renderEngines(engines) {
      const known = Array.isArray(engines) ? engines.filter((e) => e) : [];
      // Failing engines first, then hand-offs: they are the finding.
      const ordered = [
        ...known.filter(isFailing),
        ...known.filter(isHandoff),
        ...known.filter((e) => !isFailing(e) && !isHandoff(e)),
      ];
      engBody.innerHTML = ordered
        .map((e) => {
          let rate =
            e.rate === null || e.rate === undefined
              ? "no scored runs"
              : `${e.rate}% (${e.ok}/${e.recent})`;
          // Excluded launches are why a low count is honest; keep them visible.
          if (e.credit_dead) rate += ` [${e.credit_dead} credit-dead excluded]`;
          const tone = isHandoff(e)
            ? "health-row-handoff"
            : isFailing(e)
              ? "health-row-flagged"
              : "";
          const note = isHandoff(e) ? HANDOFF_TEXT : e.advice;
          return `<tr class="${tone}"><td>${esc(e.engine)}</td><td>${esc(rate)}</td><td>${esc(e.span_hrs)}h</td><td>${esc(note)}</td></tr>`;
        })
        .join("");
      engHead.hidden = !ordered.length;
      engTable.hidden = !ordered.length;
    }
    // Three states: hidden means "checked, clean", a number means findings, and
    // "?" means never checked, failed, or an incomplete scan that found nothing.
    function setBadgeUnknown() {
      badge.textContent = "?";
      badge.classList.add("is-visible", "is-unknown");
    }
    function updateBadge(data) {
      const failing = Array.isArray(data.engines)
        ? data.engines.filter((e) => e && isFailing(e))
        : [];
      const count = data.tickets.length + failing.length;
      const partial = data.partial || errorsOf(data).length > 0;
      badge.classList.remove("is-unknown");
      if (count > 0) {
        badge.textContent = partial ? `${count}+` : String(count);
        badge.classList.add("is-visible");
      } else if (partial) setBadgeUnknown();
      else badge.classList.remove("is-visible");
      return failing;
    }

    closeBtn.addEventListener("click", () => dialog.close());
    // The dialog has no padding, so a click on the element itself is the backdrop.
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) dialog.close();
    });

    // The server runs one check at a time and holds its lock for up to 60s, so a
    // click can collide with a background poll. Wait it out, a little past that
    // budget, instead of reporting the collision as a failure.
    const LOCK_CONTENTION_MESSAGE = "a health check is already in progress";
    const LOCK_CONTENTION_MAX_WAIT_MS = 65000;
    const LOCK_CONTENTION_POLL_MS = 3000;
    const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

    btn.addEventListener("click", async () => {
      btn.disabled = true;
      showRow("checking...");
      dialog.showModal();
      // Ask from a real user gesture: Firefox requires one, and an unprompted
      // request teaches Chrome to block the origin.
      try {
        if (
          typeof Notification !== "undefined" &&
          Notification.permission === "default"
        )
          Notification.requestPermission().catch(() => {});
      } catch (_) {}
      // Every branch writes a row, so a failed re-check never leaves the previous
      // verdict on screen.
      try {
        let data = await request("/api/oe-health");
        let waited = 0;
        while (
          data?.error === LOCK_CONTENTION_MESSAGE &&
          waited < LOCK_CONTENTION_MAX_WAIT_MS
        ) {
          showRow(
            `a check is already running - waiting... (${Math.round(waited / 1000)}s)`,
          );
          await sleep(LOCK_CONTENTION_POLL_MS);
          waited += LOCK_CONTENTION_POLL_MS;
          data = await request("/api/oe-health");
        }
        if (data?.error) {
          showRow(data.error);
          setBadgeUnknown();
        } else if (Array.isArray(data?.tickets)) {
          updateBadge(data);
          renderFindings(data);
          renderEngines(data.engines);
        } else {
          showRow("unrecognized response from /api/oe-health");
          setBadgeUnknown();
        }
      } catch (error) {
        showRow(error.message);
        setBadgeUnknown();
      } finally {
        btn.disabled = false;
      }
    });

    // The silent poll touches only the badge, never the dialog.
    let notifySignature = null;
    async function backgroundPoll() {
      let data;
      try {
        data = await request("/api/oe-health");
      } catch (_) {}
      if (!data || data.error || !Array.isArray(data.tickets)) {
        setBadgeUnknown();
        return;
      }
      const failing = updateBadge(data);
      // Notify only when the findings change. `partial` stays out of the
      // signature: it flaps on its own and would re-notify for one finding.
      const signature = JSON.stringify({
        t: data.tickets.map((t) => t.number).sort(),
        e: failing.map((e) => e.engine).sort(),
      });
      if (
        notifySignature !== null &&
        signature !== notifySignature &&
        data.tickets.length + failing.length > 0 &&
        typeof Notification !== "undefined" &&
        Notification.permission === "granted"
      ) {
        try {
          new Notification("Open Engine needs a look", {
            body: `${data.tickets.length} stuck ticket(s), ${failing.length} failing engine(s)${data.partial ? " (partial - some findings may be missing)" : ""}`,
          });
        } catch (_) {}
      }
      notifySignature = signature;
    }
    // Start unknown: the first check can take up to a minute, and a hidden badge
    // would claim "all clear" until then.
    setBadgeUnknown();
    backgroundPoll();
    setInterval(backgroundPoll, 5 * 60 * 1000);
  }
  // The activity trail: what the agent is doing, read from its transcript.
  const VERBS = {
    said: "Said",
    ran: "Ran",
    read: "Read",
    searched: "Searched",
    edited: "Edited",
  };
  const pad2 = (value) => String(value).padStart(2, "0");
  const clockTime = (value) => {
    const d = new Date(value);
    return Number.isNaN(d.getTime())
      ? ""
      : [d.getHours(), d.getMinutes(), d.getSeconds()].map(pad2).join(":");
  };
  const stepDuration = (seconds) => {
    if (seconds === null || seconds === undefined) return "";
    const s = Math.max(0, Math.floor(num(seconds)));
    return s >= 3600
      ? `${Math.floor(s / 3600)}h ${pad2(Math.floor((s % 3600) / 60))}m`
      : s >= 60
        ? `${Math.floor(s / 60)}m ${pad2(s % 60)}s`
        : `${s}s`;
  };
  // A server names the features it has; the native window has no trail.
  const activityOn = () => !bridge && state.features.includes("activity");
  // Steps of the main transcript (agent "") or of one subagent, oldest first.
  const stepsOf = (act, agent) =>
    [...(act.views.get(agent)?.steps.values() || [])].sort(
      (a, b) => a.seq - b.seq,
    );
  // Only then can a step still be running; anything unfinished has stopped.
  const taskLive = (run, task) =>
    Boolean(task) &&
    run?.state === "live" &&
    ["working", "retry"].includes(kind(task, run)) &&
    // While its check runs, the worker has already returned.
    String(task.status || task.state || "").toLowerCase() !== "verifying";
  // A hung request must not leave its view busy for good.
  const ACTIVITY_TIMEOUT_MS = 10000;
  const unavailable = (view) =>
    `Activity unavailable: ${view.error}${view.available ? ". Showing the last received steps" : ""}`;
  // One task is followed at a time; a change of task or view starts afresh.
  function retarget() {
    const on = activityOn();
    let key = "",
      runId = state.runId,
      taskKey = state.taskKey;
    if (state.view === "logs") key = `logs|${state.logKey}|${on}`;
    else if (on && state.view === "runs" && !state.compact) {
      const r = selectedRun(),
        t = selectedTask(r);
      if (taskLive(r, t)) {
        runId = r.run_id;
        taskKey = keyOf(t, r.tasks.indexOf(t));
        key = `runs|${runId}/${taskKey}`;
      }
    }
    if (key === state.activity.key) return;
    state.activity = newActivity(
      key,
      key && on
        ? `/api/activity/${encodeURIComponent(runId)}/${encodeURIComponent(taskKey)}`
        : "",
    );
    if (state.view === "logs") {
      $("raw-log").open = !on;
      renderTrail();
    }
    pollActivity();
  }
  function pollActivity() {
    const act = state.activity;
    if (!act.url) return;
    const agents = new Set([""]);
    for (const { from, id } of act.open.values()) {
      const agent = act.views.get(from)?.steps.get(id)?.agent;
      if (agent) agents.add(agent);
    }
    for (const agent of agents) fetchSteps(act, agent);
    for (const key of act.retry) {
      const step = act.open.get(key);
      if (step) loadDetail(act, step.from, step.id);
    }
  }
  async function fetchSteps(act, agent) {
    if (!act.views.has(agent))
      act.views.set(agent, {
        cursor: "",
        steps: new Map(),
        available: null,
        others: 0,
        error: "",
        busy: false,
      });
    const view = act.views.get(agent);
    if (view.busy) return;
    view.busy = true;
    const query = [
      view.cursor && `since=${encodeURIComponent(view.cursor)}`,
      agent && `agent=${encodeURIComponent(agent)}`,
    ]
      .filter(Boolean)
      .join("&");
    let data;
    try {
      data = await request(
        query ? `${act.url}?${query}` : act.url,
        "json",
        ACTIVITY_TIMEOUT_MS,
      );
    } catch (error) {
      if (act !== state.activity) return;
      // With nothing ever loaded, the raw log is all there is to show.
      if (
        !agent &&
        state.view === "logs" &&
        !view.error &&
        view.available === null
      )
        $("raw-log").open = true;
      // Keep the steps shown; the next poll tries again.
      view.error = error.message;
      if (state.view === "logs") renderTrail();
      else renderRuns();
      return;
    } finally {
      view.busy = false;
    }
    if (act !== state.activity) return;
    view.error = "";
    const steps = Array.isArray(data.steps) ? data.steps : [];
    if (data.reset) view.steps.clear();
    for (const step of steps) view.steps.set(step.id, step);
    if (
      !agent &&
      state.view === "logs" &&
      data.available === false &&
      view.available !== false
    )
      $("raw-log").open = true;
    view.cursor = data.cursor;
    view.available = data.available;
    view.others = num(data.other_sessions);
    for (const step of steps)
      if (act.open.has(`${agent}/${step.id}`)) loadDetail(act, agent, step.id);
    if (state.view === "logs") renderTrail();
    else renderRuns();
  }
  async function loadDetail(act, from, id) {
    const key = `${from}/${id}`;
    const number = (act.asked.get(key) || 0) + 1;
    act.asked.set(key, number);
    let detail;
    try {
      detail = await request(
        `${act.url}?detail=${encodeURIComponent(id)}${from ? `&agent=${encodeURIComponent(from)}` : ""}`,
        "json",
        ACTIVITY_TIMEOUT_MS,
      );
    } catch (error) {
      detail = { error: error.message };
    }
    // An older answer arriving late must not replace a newer one.
    if (act !== state.activity || number < (act.answered.get(key) || 0)) return;
    act.answered.set(key, number);
    if (detail.error) {
      // Keep what is shown; the next poll asks again.
      act.retry.add(key);
      if (act.details.get(key) && !act.details.get(key).error) return;
    } else act.retry.delete(key);
    act.details.set(key, detail);
    renderTrail(false);
  }
  function toggleStep(from, id) {
    const act = state.activity,
      key = `${from}/${id}`;
    if (act.open.has(key)) act.open.delete(key);
    else {
      // Picking a step drops any selection, so the trail may re-render.
      window.getSelection?.()?.removeAllRanges();
      act.open.set(key, { from, id });
      loadDetail(act, from, id);
      const agent = act.views.get(from)?.steps.get(id)?.agent;
      if (agent) fetchSteps(act, agent);
    }
    renderTrail(false);
  }
  function detailHTML(act, key) {
    const detail = act.details.get(key);
    if (!detail) return '<p class="meta step-detail">Loading…</p>';
    if (detail.error)
      return `<p class="meta step-detail">Could not load this step: ${esc(detail.error)}</p>`;
    const box = (name, title, text) =>
      text
        ? `<p class="meta">${title}</p><pre class="check-output" tabindex="0" data-scroll="${name}:${esc(key)}" data-focus="${name}:${esc(key)}">${esc(text)}</pre>`
        : "";
    return `<div class="step-detail">${box("in", "Input", detail.input) + box("out", "Output", detail.output) || '<p class="meta">Nothing recorded yet.</p>'}</div>`;
  }
  // A retrying task's trail can still be the last attempt's: nothing in that runs.
  // Two seconds allow for clock rounding.
  const fromEarlierAttempt = (step, task) =>
    task?.status === "retrying" &&
    Date.parse(step.time) < Date.parse(task.attempt_started_at) - 2000;
  // What the end of a step's row says; alive is whether the task still runs.
  function stepOutcome(step, live, alive) {
    if (step.status === "running") return live ? "running..." : "stopped";
    if (step.status === "background")
      return alive ? "in background" : "in background, result not seen";
    const word = ["failed", "stopped"].includes(step.status) ? step.status : "";
    return [word, stepDuration(step.duration_s)].filter(Boolean).join(" · ");
  }
  function stepList(act, from, task, live, parents, alive = live) {
    return stepsOf(act, from)
      .map((step) => {
        const key = `${from}/${step.id}`,
          open = act.open.has(key),
          running = step.status === "running",
          failed = step.status === "failed",
          earlier = fromEarlierAttempt(step, task),
          going = running && live && !earlier;
        const outcome = stepOutcome(step, live && !earlier, alive && !earlier);
        const latest =
          going && step.latest
            ? `<span class="step-latest">${esc(step.latest)}</span>`
            : "";
        let body = "";
        if (open) {
          // A forked subagent's transcript can repeat the step that started it.
          if (step.agent && !parents.includes(step.agent)) {
            const view = act.views.get(step.agent);
            const failure = view?.error
              ? `<p class="meta">${esc(unavailable(view))}</p>`
              : "";
            const empty =
              failure ||
              `<p class="meta">${view?.available === false ? "No steps from this subagent" : view?.available ? "No steps yet" : "Loading…"}</p>`;
            const rows = stepList(
              act,
              step.agent,
              task,
              // An ended subagent's unfinished step has stopped with it.
              going,
              [...parents, step.agent],
              alive,
            );
            body += `<div class="step-group">${rows ? failure + rows : empty}</div>`;
          }
          body += detailHTML(act, key);
        }
        return `<div class="step-row${failed ? " step-failed" : ""}"><button class="step" data-step="${esc(step.id)}" data-in="${esc(from)}" data-focus="step:${esc(key)}" aria-expanded="${open}"><span class="step-time">${esc(clockTime(step.time))}</span><span>${step.agent ? "Agent" : VERBS[step.kind] || ""}</span><span class="step-summary">${esc(step.kind === "said" ? `"${step.summary}"` : step.summary)}${latest}</span><span class="step-state">${esc(outcome)}</span></button>${body}</div>`;
      })
      .join("");
  }
  // follow: keep to the newest step unless the operator has scrolled up.
  function renderTrail(follow = true) {
    const act = state.activity,
      main = act.views.get(""),
      el = $("activity"),
      note = $("activity-note"),
      missing = main?.available === false;
    el.hidden =
      !act.url || missing || Boolean(main?.error && main.available === null);
    const text = !act.url
      ? ""
      : main?.error
        ? unavailable(main)
        : missing
        ? "No activity trail for this run"
        : main?.others
          ? `Showing the newest of ${main.others + 1} sessions`
          : "";
    note.hidden = !text;
    note.textContent = text;
    if (el.hidden) return;
    const run = state.runs.find((r) => r.run_id === state.runId);
    const task = run?.tasks.find((t, i) => keyOf(t, i) === state.taskKey);
    const html =
      stepList(act, "", task, taskLive(run, task), []) ||
      `<p class="empty">${main?.available ? "No steps yet." : "Loading activity…"}</p>`;
    if (html === act.html) return;
    // Re-rendering would lose selected text; a later render catches up.
    const selection = window.getSelection?.();
    if (
      act.html !== null &&
      selection &&
      !selection.isCollapsed &&
      (el.contains(selection.anchorNode) || el.contains(selection.focusNode))
    )
      return;
    const top = el.scrollTop,
      atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 30;
    const boxes = new Map(
      [...el.querySelectorAll("[data-scroll]")].map((n) => [
        n.dataset.scroll,
        n.scrollTop,
      ]),
    );
    replace(el, html);
    act.html = html;
    for (const n of el.querySelectorAll("[data-scroll]"))
      n.scrollTop = boxes.get(n.dataset.scroll) || 0;
    el.scrollTop = follow && atBottom ? el.scrollHeight : top;
  }
  // The side panel's line for a live run, plus any subagent still at work.
  function currentSteps(run, task) {
    const key = `runs|${run.run_id}/${keyOf(task, run.tasks.indexOf(task))}`;
    if (state.activity.key !== key || state.activity.views.get("")?.error)
      return "";
    const steps = stepsOf(state.activity, "");
    const newest = steps[steps.length - 1];
    const atWork = (s) =>
      s.status === "running" && s.latest && !fromEarlierAttempt(s, task);
    return steps
      .filter((s) => s === newest || atWork(s))
      .map(
        (s) =>
          `<p class="meta current-step">${esc(atWork(s) ? `${s.agent ? "Agent " : ""}${s.summary}: ${s.latest}` : `${s.agent ? "Agent" : VERBS[s.kind] || ""} ${s.summary}`)}</p>`,
      )
      .join("");
  }
  async function request(path, type = "json", timeoutMs = 0, headers = null) {
    if (!path || !path.startsWith("/"))
      throw new Error("Invalid local resource");
    const base = bridge ? await bridge.serverURL : "";
    const response = await fetch(base + path, {
      cache: "no-store",
      ...(headers && { headers }),
      ...(timeoutMs && { signal: AbortSignal.timeout(timeoutMs) }),
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return type === "text" ? response.text() : response.json();
  }
  async function poll(name, operation) {
    if (state.pending.has(name)) return;
    state.pending.add(name);
    try {
      await operation();
    } finally {
      state.pending.delete(name);
    }
  }
  function applyRuns(payload) {
    state.runs = normalizeRuns(payload);
    state.runError = "";
    state.updated = Date.now();
    renderRuns();
    // The controls on offer and the tickets' repos both come with the runs.
    state.lanesPanel?.render();
  }
  async function fetchRuns() {
    return poll("runs", async () => {
      try {
        const payload = await request("/api/runs");
        state.hudRunsAvailable = true;
        state.features = Array.isArray(payload.features) ? payload.features : [];
        applyRuns(payload);
        const update = payload.update;
        const k = JSON.stringify(update);
        $("update-banner").hidden = !(
          num(update?.behind) > 0 &&
          update?.reason &&
          storage("ringside-dismissed-update") !== k
        );
        $("update-message").textContent = update
          ? `Ringer update available: ${num(update.behind)} commits behind · ${update.reason}`
          : "";
        $("dismiss-update").onclick = () => {
          storage("ringside-dismissed-update", k);
          $("update-banner").hidden = true;
        };
      } catch (error) {
        state.hudRunsAvailable = false;
        if (bridge && state.nativeRuns !== null) {
          applyRuns(state.nativeRuns);
        } else if (!bridge) {
          state.runError = error.message;
          renderRuns();
        }
      }
    });
  }
  async function fetchLibrary() {
    return poll("library", async () => {
      try {
        const payload = bridge
          ? JSON.parse(await bridge.readLibrary())
          : await request("/api/library");
        state.artifacts = normalizeLibrary(payload);
        state.libraryError = "";
      } catch (error) {
        state.libraryError = error.message;
      }
      renderOutputs();
      renderRuns();
    });
  }
  async function fetchModels() {
    return poll("models", async () => {
      try {
        const payload = await request("/api/models");
        if (payload.error) throw new Error(payload.error);
        state.models = payload;
        state.modelError = "";
      } catch (error) {
        state.modelError = error.message;
      }
      renderModels();
    });
  }
  function renderLogCheck() {
    const r = state.runs.find((r) => r.run_id === state.runId),
      t = r?.tasks.find((t, i) => keyOf(t, i) === state.taskKey);
    if (!t) return;
    $("logs-heading").textContent = keyOf(t, r.tasks.indexOf(t));
    replace(
      $("log-meta"),
      `${ticketLink(t) || esc(r.run_name)} / attempt ${num(t.attempts)} / ${esc(label(t, r))}`,
    );
    replace(
      $("log-check"),
      checkHTML(t) +
        (kind(t, r) === "retry"
          ? '<p class="retry">This task is retrying. Its failed check stays visible.</p>'
          : ""),
    );
  }
  async function fetchLog() {
    if (state.view !== "logs" || state.logBusy) return;
    const key = state.logKey,
      generation = state.logGeneration;
    const r = state.runs.find((r) => r.run_id === state.runId),
      t = r?.tasks.find((t, i) => keyOf(t, i) === state.taskKey);
    if (!t) return;
    state.logBusy = true;
    try {
      const raw = bridge
        ? await bridge.readLog(t.log_path || `${t.taskdir}/worker.log`)
        : await request(
            `/logs/${encodeURIComponent(r.run_id)}/${encodeURIComponent(state.taskKey)}`,
            "text",
          );
      if (key !== state.logKey || generation !== state.logGeneration) return;
      const el = $("worker-log"),
        atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 30;
      const text =
        raw.replace(/\u001b\[[0-9;?]*[ -/]*[@-~]/g, "") || "No log output yet.";
      if (el.textContent !== text) el.textContent = text;
      if (atBottom) el.scrollTop = el.scrollHeight;
      $("log-error").hidden = true;
    } catch (error) {
      if (key === state.logKey && generation === state.logGeneration) {
        $("log-error").hidden = false;
        $("log-error").textContent =
          `Could not read this worker log: ${error.message}`;
      }
    } finally {
      state.logBusy = false;
    }
  }
  document.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.oe) state.lanesPanel?.click(button.dataset);
    if (button.dataset.step !== undefined)
      toggleStep(button.dataset.in, button.dataset.step);
    if (button.dataset.view) showView(button.dataset.view);
    if (button.dataset.run) chooseRun(button.dataset.run);
    if (button.dataset.task) {
      state.taskKey = button.dataset.task;
      renderRuns();
    }
    if (button.dataset.output) {
      state.artifactName = button.dataset.output;
      state.version = "live";
      storage("ringside-output", state.artifactName);
      renderOutputs();
    }
    if (button.dataset.action === "logs") {
      const r = selectedRun(),
        t = selectedTask(r);
      if (!t) return;
      state.runId = r.run_id;
      state.taskKey = keyOf(t, r.tasks.indexOf(t));
      state.logKey = `${r.run_id}/${state.taskKey}`;
      state.logGeneration++;
      $("worker-log").textContent = "Loading log…";
      $("log-error").hidden = true;
      showView("logs");
      renderLogCheck();
      fetchLog();
      $("back-to-run").focus();
    }
    if (button.dataset.action === "result") {
      const r = selectedRun();
      const a = state.artifacts.find(
        (a) => a.current_run_id === r?.run_id || a.name === r?.run_name,
      );
      if (a) {
        state.artifactName = a.name;
        state.version = "live";
        showView("outputs");
        renderOutputs();
      }
    }
  });
  document.addEventListener("change", (event) => {
    const data = event.target.dataset;
    if (data?.oeMax !== undefined)
      state.lanesPanel?.pick(data, event.target.value);
  });
  // A closed log has no height to follow, so opening it goes to the end.
  $("raw-log").addEventListener("toggle", () => {
    if ($("raw-log").open)
      $("worker-log").scrollTop = $("worker-log").scrollHeight;
  });
  $("search").addEventListener("input", (e) => {
    state.search = e.target.value.trim().toLowerCase();
    renderRuns();
  });
  $("output-search").addEventListener("input", (e) => {
    state.outputSearch = e.target.value.trim().toLowerCase();
    renderOutputs();
  });
  $("task-type").addEventListener("change", (e) => {
    state.taskType = e.target.value;
    renderModels();
  });
  $("artifact-version").addEventListener("change", (e) => {
    state.version = e.target.value;
    renderOutputs();
  });
  $("refresh-models").onclick = fetchModels;
  $("compact-button").onclick = () => setCompact(true);
  $("expand-button").onclick = () => setCompact(false);
  $("open-live-runs").onclick = () => {
    setCompact(false);
    showView("runs");
  };
  $("back-to-run").onclick = () => {
    showView("runs");
    renderRuns();
    document.querySelector('.task-select[aria-pressed="true"]')?.focus();
  };
  $("settings-button").onclick = () => $("settings").showModal();
  $("auto-refresh").checked = state.refresh;
  $("auto-refresh").onchange = (e) => {
    state.refresh = e.target.checked;
    storage("ringside-auto-refresh", String(state.refresh));
    if (state.refresh) {
      fetchRuns();
      fetchLibrary();
      if (state.view === "models") fetchModels();
    }
    renderConnection();
  };
  $("open-folder").onclick = async () => {
    const a = artifact();
    if (!a) return;
    const v = a.versions.find((v) => v.key === state.version);
    try {
      const base = bridge ? await bridge.serverURL : "";
      const response = await fetch(
        `${base}/api/open-folder?artifact=${encodeURIComponent(a.name)}&run=${encodeURIComponent(v?.run_id || a.current_run_id || "")}`,
      );
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      $("library-error").hidden = true;
    } catch (error) {
      $("library-error").hidden = false;
      $("library-error").textContent =
        `Could not open the output folder: ${error.message}`;
    }
  };
  document.querySelector(".brand").onclick = (e) => {
    e.preventDefault();
    showView("runs");
  };
  // Keys that change a closed picker's value: on Windows each press would save.
  const STEP_KEYS = new Set([
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "Home",
    "End",
    "PageUp",
    "PageDown",
  ]);
  function stepsClosedPicker(e) {
    if (e.target?.dataset?.oeMax === undefined) return false;
    if (e.altKey || e.ctrlKey || e.metaKey) return false;
    // A single character is type-ahead; Space opens the list.
    if (!STEP_KEYS.has(e.key) && (e.key.length !== 1 || e.key === " "))
      return false;
    try {
      return !e.target.matches(":open");
    } catch (_) {
      return true; // a browser without :open sends no keys from an open list
    }
  }
  document.addEventListener("keydown", (e) => {
    if (stepsClosedPicker(e)) e.preventDefault();
    if (
      e.key !== "Escape" ||
      $("settings").open ||
      $("health-dialog").open ||
      $("oe-dialog").open
    )
      return;
    if (state.compact) setCompact(false);
    if (state.view === "logs") $("back-to-run").click();
  });
  if (bridge) {
    $("hud-hide").hidden = false;
    $("hud-hide").onclick = bridge.hide;
    bridge.onRuns((payload) => {
      state.nativeRuns = payload;
      // The HUD keeps longer history than the tray poller. Prefer its full
      // snapshot while reachable; use native events only as an offline fallback.
      if (!state.hudRunsAvailable && (state.refresh || !state.updated))
        applyRuns(payload);
    });
  }
  setCompact(state.compact);
  renderRuns();
  renderOutputs();
  renderModels();
  showView("runs");
  fetchRuns();
  fetchLibrary();
  installLanesPanel();
  installHealthPanel();
  setInterval(() => {
    $("clock").textContent = new Date().toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
    });
    if (state.refresh) {
      fetchRuns();
      if (state.view === "logs") fetchLog();
    }
    renderConnection();
  }, 1000);
  setInterval(() => {
    if (state.refresh) fetchLibrary();
  }, 2000);
  setInterval(() => {
    if (state.refresh) pollActivity();
  }, 3000);
  setInterval(() => {
    if (state.refresh && state.view === "models") fetchModels();
  }, 15000);
})();
