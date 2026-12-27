// Dependency-free behavior checks. Browser/layout verification is in TESTING.md.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const source = fs.readFileSync(
  path.join(__dirname, "../dashboard/ringside.js"),
  "utf8",
);

function environment(payload, native = false) {
  class Element {
    constructor() {
      this.innerHTML = "";
      this.textContent = "";
      this.dataset = {};
      this.value = "";
      this.scrollHeight = 0;
      this.scrollTop = 0;
      this.clientHeight = 0;
      this.events = {};
      this.attrs = {};
      this.classList = { toggle() {} };
    }
    contains() {
      return false;
    }
    querySelectorAll() {
      return [];
    }
    querySelector() {
      return this.children?.[0] || null;
    }
    addEventListener(name, fn) {
      this.events[name] = fn;
    }
    setAttribute(k, v) {
      this.attrs[k] = v;
    }
    removeAttribute(k) {
      delete this.attrs[k];
    }
    replaceChildren(...children) {
      this.children = children;
    }
    focus() {}
    showModal() {
      this.open = true;
    }
    click() {
      this.onclick?.();
    }
  }
  const elements = new Map(),
    docEvents = {},
    timers = [],
    calls = [];
  const el = (id) => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const views = ["runs", "outputs", "models"].map((name) => {
    const e = new Element();
    e.dataset.view = name;
    return e;
  });
  const document = {
    getElementById: el,
    querySelector: (selector) => el(selector),
    querySelectorAll: () => views,
    addEventListener: (name, fn) => {
      docEvents[name] = fn;
    },
    createElement: () => new Element(),
  };
  let applyNative;
  const window = native
    ? {
        ringsideNative: {
          serverURL: Promise.resolve("http://127.0.0.1:9876"),
          readLibrary: async () => JSON.stringify(payload["/api/library"]),
          readArtifact: async () => "native preview",
          artifactURL: () => "http://asset.localhost/preview",
          readLog: async () => "native log",
          resize: async (w, h) => calls.push([w, h]),
          hide() {},
          onRuns: (fn) => {
            applyNative = fn;
          },
        },
      }
    : { location: { href: "http://127.0.0.1:9876/" } };
  vm.runInNewContext(
    source,
    {
      document,
      window,
      URL,
      localStorage: { getItem: () => null, setItem() {} },
      setInterval: (fn, ms) => timers.push({ fn, ms }),
      fetch: async (url) => {
        calls.push(url);
        const resource = String(url).replace(/^http:\/\/127\.0\.0\.1:9876/, "");
        const value = payload[resource];
        if (value instanceof Error) throw value;
        return {
          ok: value !== undefined,
          status: value === undefined ? 404 : 200,
          json: async () => value,
          text: async () => String(value),
        };
      },
      console,
      Date,
      Map,
      Set,
    },
    { timeout: 1000 },
  );
  return {
    el,
    timers,
    calls,
    click: (dataset) =>
      docEvents.click({ target: { closest: () => ({ dataset }) } }),
    input: (id, value) => el(id).events.input({ target: { value } }),
    change: (id, value) => el(id).events.change({ target: { value } }),
    nativeRuns: (value = payload["/api/runs"]) => applyNative(value),
  };
}
const tick = () => new Promise((resolve) => setImmediate(resolve));
async function settle() {
  for (let i = 0; i < 5; i++) await tick();
}
const now = new Date().toISOString();
const run = {
  run_id: "release",
  run_name: "Release",
  state: "live",
  started_at: now,
  tasks: [
    {
      key: "redirect",
      status: "retrying",
      verdict: "FAIL",
      attempts: 2,
      max_attempts: 3,
      check_returncode: 1,
      check_output_tail: "<script>bad()</script> expected /dashboard",
      model: "Model A",
      engine: "codex",
    },
    {
      key: "auth",
      status: "pass",
      verdict: "PASS",
      attempts: 1,
      check_returncode: 0,
    },
  ],
};
const models = {
  generated_at: now,
  rollup: [
    {
      model_display: "Model A · high",
      show_reasoning_effort: true,
      reasoning_effort: "high",
      harness: "Codex",
      tasks: 42,
      attempts: 49,
      first_try_pass_rate: 0.91,
      pass_rate: 0.95,
      latest_note: "Fresh note <b>escaped</b>",
      last_seen: "2026-10-05T02:00:00+00:00",
    },
    {
      model_display: "Unscored",
      harness: "Claude Code",
      tasks: 0,
      attempts: 0,
      first_try_pass_rate: 0,
      pass_rate: 0,
      total_tokens: 1234567,
      total_input: 276,
      total_cache_write: 196277,
      total_output: 5000,
      total_cache_read: 1000000,
    },
    {
      model_display: "Model B",
      harness: "OpenCode",
      tasks: 2,
      attempts: 2,
      first_try_pass_rate: 1,
    },
  ],
  groups: [
    {
      task_type: "research",
      model_display: "Model A",
      harness: "Codex",
      tasks: 3,
      attempts: 5,
      first_try_pass_rate: 0.33,
    },
  ],
};
const data = {
  "/api/runs": {
    runs: [
      run,
      {
        run_id: "dead",
        run_name: "Stopped run",
        state: "died",
        started_at: now,
        tasks: [{ key: "zombie", status: "running" }],
      },
    ],
  },
  "/api/library": {
    artifacts: {
      Release: {
        current_run_id: "release",
        live_path: "/tmp/artifacts/live/Release.html",
        state: "live",
        versions: [
          {
            path: "/tmp/artifacts/versions/release-v1.html",
            run_id: "v1",
            finished_at: now,
            outcome: "pass",
          },
        ],
      },
    },
  },
  "/api/models": models,
  "/artifacts/live/Release.html": "live version",
  "/artifacts/versions/release-v1.html": "saved version",
  "/logs/release/redirect": "\x1b[31mraw <worker> log\x1b[0m",
};
(async () => {
  const env = environment(data);
  await settle();
  assert.match(env.el("task-inspector").innerHTML, /Retrying · attempt 2 of 3/);
  assert.match(
    env.el("task-inspector").innerHTML,
    /&lt;script&gt;bad\(\)&lt;\/script&gt;/,
  );
  assert.doesNotMatch(env.el("task-inspector").innerHTML, /<script>/);
  env.input("search", "auth");
  assert.doesNotMatch(env.el("task-table").innerHTML, /data-task="redirect"/);
  assert.match(env.el("task-table").innerHTML, /data-task="auth"/);
  env.input("search", "");
  env.click({ action: "logs" });
  await settle();
  assert.equal(env.el("worker-log").textContent, "raw <worker> log");
  env.click({ view: "models" });
  await settle();
  assert.match(env.el("model-rows").innerHTML, /91%/);
  assert.equal((env.el("model-rows").innerHTML.match(/high/g) || []).length, 1);
  assert.match(env.el("model-rows").innerHTML, /Low sample/);
  assert.match(
    env.el("model-signal-rows").innerHTML,
    /Fresh note &lt;b&gt;escaped&lt;\/b&gt;/,
  );
  // An engine with nothing scored shows no rate, and its token totals.
  const unscored = env
    .el("model-signal-rows")
    .innerHTML.split("<tr>")
    .find((row) => row.includes("Unscored"));
  assert.doesNotMatch(unscored, /%/);
  for (const value of [1234567, 196553, 5000, 1000000])
    assert.ok(unscored.includes(`<td>${value.toLocaleString()}</td>`), value);
  assert.doesNotMatch(env.el("model-rows").innerHTML, />0%</);
  // "Last used" is a date: hours since a model ran is unreadable after a week.
  const signals = env.el("model-signal-rows").innerHTML;
  assert.match(signals, /<td>October 5, 2026<\/td>/);
  assert.match(unscored, /<td>unknown<\/td>/);
  assert.doesNotMatch(signals, / ago</);
  env.change("task-type", "research");
  assert.match(env.el("model-rows").innerHTML, /33%/);
  assert.doesNotMatch(env.el("model-rows").innerHTML, /Model B/);
  env.click({ run: "dead" });
  assert.match(env.el("task-table").innerHTML, /Stopped/);
  assert.doesNotMatch(env.el("task-table").innerHTML, />Working</);
  env.click({ output: "Release" });
  env.change("artifact-version", "/tmp/artifacts/versions/release-v1.html");
  await settle();
  assert.match(env.el("frame-wrap").children[0].srcdoc, /saved version/);
  assert.match(
    env.el("frame-wrap").children[0].srcdoc,
    /base href="http:\/\/127\.0\.0\.1:9876\/artifacts\/versions\/release-v1.html" target="_blank"/,
  );
  env.timers.find((t) => t.ms === 2000).fn();
  await settle();
  assert.equal(
    env.el("artifact-version").value,
    "/tmp/artifacts/versions/release-v1.html",
  );
  assert.match(env.el("frame-wrap").children[0].srcdoc, /saved version/);
  // library.json never says "finished"; if a run state leaks in, it is not a pass.
  for (const [value, cls] of [
    ["finished", /^badge $/],
    ["pass", /^badge pass$/],
    ["died", /^badge fail$/],
  ]) {
    data["/api/library"].artifacts.Release.state = value;
    env.timers.find((t) => t.ms === 2000).fn();
    await settle();
    assert.match(env.el("artifact-status").className, cls);
  }
  data["/api/library"].artifacts.Release.state = "live";
  data["/api/runs"] = new Error("disconnected");
  env.timers.find((t) => t.ms === 1000).fn();
  await settle();
  assert.match(env.el("runs-error").textContent, /disconnected/);
  assert.match(env.el("task-table").innerHTML, /zombie/);
  const history = {
    ...run,
    run_id: "older",
    run_name: "Completed history",
    state: "finished",
    tasks: [{ key: "old task", status: "pass" }],
  };
  data["/api/runs"] = { runs: [run, history] };
  const native = environment(data, true);
  native.nativeRuns();
  await settle();
  assert.equal(native.el("compact-panel").hidden, false);
  assert.ok(native.calls.includes("http://127.0.0.1:9876/api/lanes"));
  assert.match(native.el("compact-runs").innerHTML, /Release/);
  native.nativeRuns([]);
  assert.match(native.el("compact-runs").innerHTML, /Release/);
  assert.match(native.el("recent-runs").innerHTML, /Completed history/);
  native.nativeRuns([
    { ...run, run_id: "native-only", run_name: "Offline native run" },
  ]);
  assert.doesNotMatch(
    native.el("compact-runs").innerHTML,
    /Offline native run/,
  );
  data["/api/runs"] = new Error("HUD offline");
  native.timers.find((t) => t.ms === 1000).fn();
  await settle();
  assert.match(native.el("compact-runs").innerHTML, /Offline native run/);
  data["/api/runs"] = { runs: [run, history] };
  native.timers.find((t) => t.ms === 1000).fn();
  await settle();
  native.nativeRuns([]);
  assert.match(native.el("compact-runs").innerHTML, /Release/);
  assert.match(native.el("recent-runs").innerHTML, /Completed history/);
  native.el("expand-button").onclick();
  await settle();
  assert.equal(native.el("compact-panel").hidden, true);
  assert.ok(native.calls.some((c) => Array.isArray(c) && c[0] === 1440));
  const empty = environment({
    "/api/runs": { runs: [] },
    "/api/library": { artifacts: {} },
    "/api/models": { rollup: [], groups: [] },
  });
  await settle();
  assert.match(empty.el("run-picker").innerHTML, /No runs yet/);
  assert.equal(empty.el("open-folder").disabled, true);
  // Open Engine runs share one name, so the ticket in the check tells them apart.
  const check =
    'python "C:\\x\\bin\\oe-check-result.py" --repo "dudarenok-maker/Castwright" --issue 6512 --engine "claude" --since 2026-12-27T20:44:12.770Z';
  const heartbeat = (run_id, command, engine = "shell") => ({
    run_id,
    run_name: "open-engine-claude",
    state: "live",
    started_at: now,
    tasks: [
      {
        key: "oe-heartbeat-claude",
        status: "running",
        engine,
        check: command,
      },
    ],
  });
  const tickets = environment({
    "/api/runs": {
      runs: [
        heartbeat("oe1", check),
        heartbeat("oe2", check.replace(" --issue 6512", "")),
        heartbeat(
          "oe3",
          'oe-check-result.py --repo "a/b<img>" --issue 7',
          "<i>x</i>",
        ),
        // Another run whose task has a check of its own: nothing changes for it.
        { ...run, tasks: [{ ...run.tasks[0], check: "npm test" }] },
      ],
    },
    "/api/library": { artifacts: {} },
  });
  await settle();
  for (const id of ["run-picker", "running-now", "compact-runs"]) {
    assert.match(tickets.el(id).innerHTML, /#6512 - claude/);
    assert.match(tickets.el(id).innerHTML, /no ticket - claude/);
    assert.match(tickets.el(id).innerHTML, />Release</);
    // Cards and sidebar entries are buttons, so they carry text only.
    assert.doesNotMatch(tickets.el(id).innerHTML, /href=|<i>/);
  }
  const link =
    /href="https:\/\/github\.com\/dudarenok-maker\/Castwright\/issues\/6512" target="_blank" rel="noopener"/;
  const linked = ["run-name", "task-table", "task-inspector"];
  tickets.click({ run: "oe1" });
  for (const id of linked) assert.match(tickets.el(id).innerHTML, link);
  tickets.click({ action: "logs" });
  assert.match(tickets.el("log-meta").innerHTML, link);
  // A repo that is not owner/name gets no link, and run text stays escaped.
  tickets.click({ run: "oe3" });
  tickets.click({ action: "logs" });
  for (const id of [...linked, "log-meta"]) {
    assert.match(tickets.el(id).innerHTML, /#7 - &lt;i&gt;x&lt;\/i&gt;/);
    assert.doesNotMatch(tickets.el(id).innerHTML, /href=|<img>|<i>/);
  }
  tickets.click({ run: "release" });
  assert.equal(tickets.el("run-name").innerHTML, "Release");
  for (const id of ["task-table", "task-inspector"])
    assert.doesNotMatch(
      tickets.el(id).innerHTML,
      /href=|no ticket|class="meta"><\/(div|p)>/,
    );
  // Only a real check run (the script followed by --repo) names the ticket.
  const mentions = environment({
    "/api/runs": {
      runs: [
        heartbeat("compile", "python -m py_compile bin/oe-check-result.py"),
        heartbeat("quoted", "'bin/oe-check-result.py' --repo a/b --issue 9"),
      ],
    },
    "/api/library": { artifacts: {} },
  });
  await settle();
  assert.match(mentions.el("run-picker").innerHTML, />open-engine-claude</);
  assert.match(mentions.el("run-picker").innerHTML, />#9 - shell</);
  assert.doesNotMatch(mentions.el("run-picker").innerHTML, /no ticket/);
  // A search finds what the card reads.
  tickets.input("search", "no ticket");
  assert.match(tickets.el("run-picker").innerHTML, /no ticket - claude/);
  assert.doesNotMatch(tickets.el("run-picker").innerHTML, /Release|#6512/);
  tickets.input("search", "#6512");
  assert.match(tickets.el("run-picker").innerHTML, /#6512/);
  assert.doesNotMatch(tickets.el("run-picker").innerHTML, /Release|no ticket/);
  assert.match(tickets.el("task-table").innerHTML, /data-task="oe-heartbeat/);
  console.log(
    "PASS: ticket numbers, retry evidence, escaping, task search, raw logs, model filtering, dead workers, saved versions, reconnect, native compact/expand, empty states",
  );
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
