// Dependency-free behavior checks. Browser/layout verification is in TESTING.md.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const source = fs.readFileSync(
  path.join(__dirname, "../dashboard/ringside.js"),
  "utf8",
);

function environment(payload, native = false, globals = {}) {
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
      const classes = new Set();
      this.classList = {
        add: (...names) => names.forEach((n) => classes.add(n)),
        remove: (...names) => names.forEach((n) => classes.delete(n)),
        contains: (n) => classes.has(n),
        toggle() {},
      };
      this.parts = {};
    }
    contains() {
      return false;
    }
    querySelectorAll() {
      return [];
    }
    // A frame exists only once one was put there; other parts are markup.
    querySelector(selector) {
      if (selector === "iframe") return this.children?.[0] || null;
      return (this.parts[selector] ||= new Element());
    }
    addEventListener(name, fn) {
      this.events[name] = fn;
    }
    setAttribute(k, v) {
      this.attrs[k] = v;
    }
    // What the sandbox allowed at the moment the frame was given its page.
    set srcdoc(html) {
      this.page = html;
      this.sandboxAtSrcdoc = this.attrs.sandbox;
    }
    get srcdoc() {
      return this.page;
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
    close() {
      this.open = false;
    }
    click() {
      this.onclick?.();
    }
  }
  const elements = new Map(),
    docEvents = {},
    timers = [],
    calls = [],
    timeouts = [];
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
      // Stands in for the browser's: expire() below is the clock running out.
      AbortSignal: {
        timeout: (ms) => {
          const aborted = new Promise((_, reject) =>
            timeouts.push({
              ms,
              fire: () => reject(new Error("signal timed out")),
            }),
          );
          aborted.catch(() => {});
          return { aborted };
        },
      },
      fetch: async (url, options) => {
        calls.push(url);
        const resource = String(url).replace(/^http:\/\/127\.0\.0\.1:9876/, "");
        const value = payload[resource];
        if (value instanceof Error) throw value;
        if (typeof value?.then === "function" && options?.signal)
          await Promise.race([value, options.signal.aborted]);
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
      ...globals,
    },
    { timeout: 1000 },
  );
  return {
    el,
    timers,
    calls,
    window,
    timeouts,
    expire: () => timeouts.forEach((t) => t.fire()),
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
// The activity trail under View logs, and the current step in the side panel.
async function activityTrail() {
  const step = (seq, id, kind, summary, extra = {}) => ({
    id,
    seq,
    time: `2026-12-28T21:${20 + seq}:09.000Z`,
    kind,
    summary,
    status: "ok",
    duration_s: null,
    agent: null,
    latest: null,
    ...extra,
  });
  const reply = (cursor, steps, extra = {}) => ({
    available: true,
    session: "s",
    other_sessions: 0,
    cursor,
    reset: false,
    steps,
    ...extra,
  });
  const url = "/api/activity/r1/k%201";
  const live = {
    run_id: "r1",
    run_name: "Trail",
    state: "live",
    started_at: now,
    tasks: [{ key: "k 1", status: "running", activity: "brief excerpt" }],
  };
  const served = (features = ["activity"]) => ({
    "/api/runs": { features, runs: [live] },
    "/api/library": { artifacts: {} },
    "/logs/r1/k%201": "raw log",
    [url]: reply(
      "c1",
      [
        step(4, "t1", "ran", "Commit the change", { status: "running" }),
        step(1, "t0", "ran", "Typecheck", { duration_s: 601.4 }),
        step(2, "bad", "ran", "Lint", { status: "failed", duration_s: 2 }),
        step(3, 'x"><img src=x>', "said", "<img src=x onerror=alert(1)>"),
      ],
      { reset: true },
    ),
  });
  const data = served();
  const env = environment(data);
  const trail = () => env.el("activity").innerHTML;
  const rows = () => [...trail().matchAll(/<div class="step-row[^"]*">/g)];
  const poll = async () => {
    env.timers.find((t) => t.ms === 3000).fn();
    await settle();
  };
  await settle();
  // The side panel of a live run shows the current step, not the brief excerpt.
  assert.match(env.el("task-inspector").innerHTML, /Ran Commit the change/);
  assert.doesNotMatch(env.el("task-inspector").innerHTML, /brief excerpt/);
  env.click({ action: "logs" });
  await settle();
  assert.equal(env.el("activity").hidden, false);
  assert.equal(env.el("raw-log").open, false);
  assert.equal(env.el("activity-note").hidden, true);
  assert.match(trail(), /Typecheck/);
  assert.match(trail(), /10m 01s/);
  assert.match(trail(), /class="[^"]*step-failed/);
  assert.match(trail(), /running\.\.\./);
  assert.match(trail(), /&quot;&lt;img src=x onerror=alert\(1\)&gt;&quot;/);
  assert.match(trail(), /data-step="x&quot;&gt;&lt;img src=x&gt;"/);
  assert.doesNotMatch(trail(), /<img src=x/);
  // Local time, oldest first.
  const local = new Date("2026-12-28T21:21:09.000Z");
  const pad = (n) => String(n).padStart(2, "0");
  assert.ok(
    trail().includes(
      `${pad(local.getHours())}:${pad(local.getMinutes())}:${pad(local.getSeconds())}`,
    ),
  );
  assert.ok(trail().indexOf("Typecheck") < trail().indexOf("Commit the change"));

  // A selected step opens its detail.
  data[`${url}?detail=t0`] = {
    input: '{"command": "npm run typecheck"}',
    output: "<img src=x> clean",
  };
  env.click({ step: "t0", in: "" });
  await settle();
  assert.match(trail(), /npm run typecheck/);
  assert.match(trail(), /&lt;img src=x&gt; clean/);
  assert.doesNotMatch(trail(), /<img src=x/);

  // The next poll asks for changes only, merges them and keeps the detail open.
  data[`${url}?since=c1`] = reply("c2", [
    step(4, "t1", "ran", "Commit the change", { duration_s: 5 }),
  ]);
  await poll();
  assert.equal(rows().length, 4);
  assert.doesNotMatch(trail(), /running\.\.\./);
  assert.match(trail(), /&lt;img src=x&gt; clean/);

  // A failed poll keeps the steps, and the next one still runs.
  data[`${url}?since=c2`] = new Error("offline");
  await poll();
  assert.equal(rows().length, 4);
  // Reading further up stays put; at the bottom the trail follows.
  const box = env.el("activity");
  Object.assign(box, { scrollHeight: 500, clientHeight: 100, scrollTop: 0 });
  data[`${url}?since=c2`] = reply("c3", [step(5, "t5", "read", "a.py")]);
  await poll();
  assert.equal(rows().length, 5);
  assert.equal(box.scrollTop, 0);
  box.scrollTop = 390;
  data[`${url}?since=c3`] = reply("c4", [step(6, "t6", "edited", "b.py")]);
  await poll();
  assert.equal(box.scrollTop, 500);
  // A detail box keeps its own scroll position through a re-render.
  const detailBox = { dataset: { scroll: "out:/t0" }, scrollTop: 42 };
  box.querySelectorAll = (selector) =>
    selector === "[data-scroll]" ? [detailBox] : [];
  data[`${url}?since=c4`] = reply("c5", [step(7, "t7", "read", "c.py")]);
  const before = trail();
  Object.defineProperty(box, "innerHTML", {
    configurable: true,
    get() {
      return this.html ?? before;
    },
    set(value) {
      this.html = value;
      detailBox.scrollTop = 0;
    },
  });
  await poll();
  assert.equal(detailBox.scrollTop, 42);
  // Opening the raw log lands at its end.
  env.el("worker-log").scrollHeight = 900;
  env.el("raw-log").open = true;
  env.el("raw-log").events.toggle();
  assert.equal(env.el("worker-log").scrollTop, 900);

  // Subagent steps are grouped under the step that started them.
  // A reset (a newer session, say) replaces the steps.
  data[`${url}?since=c5`] = reply(
    "c6",
    [
      step(8, "ag", "other", "Review the diff", {
        status: "running",
        agent: "aa",
        latest: "Read diff.patch",
      }),
      step(9, "after", "said", "Waiting for the review"),
    ],
    { reset: true },
  );
  await poll();
  assert.equal(rows().length, 2);
  assert.match(trail(), /Review the diff[\s\S]*Read diff\.patch/);
  data[`${url}?agent=aa`] = reply(
    "a1",
    [step(1, "s1", "read", "diff.patch", { status: "running" })],
    { reset: true },
  );
  data[`${url}?detail=ag`] = { input: "review prompt", output: "" };
  env.click({ step: "ag", in: "" });
  await settle();
  assert.match(trail(), /step-group[\s\S]*data-step="s1" data-in="aa"/);
  assert.match(trail(), /review prompt/);
  data[`${url}?since=c6`] = reply("c6", []);
  data[`${url}?since=a1&agent=aa`] = reply("a2", [
    step(2, "s2", "ran", "Run the tests"),
  ]);
  await poll();
  assert.match(trail(), /step-group[\s\S]*diff\.patch[\s\S]*Run the tests/);
  data[`${url}?detail=s1&agent=aa`] = { input: "sub input", output: "" };
  env.click({ step: "s1", in: "aa" });
  await settle();
  assert.match(trail(), /sub input/);
  // The side panel adds what a running subagent is doing.
  env.el("back-to-run").onclick();
  data[url] = reply(
    "d1",
    [
      step(8, "ag", "other", "Review the diff", {
        status: "running",
        agent: "aa",
        latest: "Read diff.patch",
      }),
      step(9, "after", "said", "Waiting for the review"),
    ],
    { reset: true },
  );
  await settle();
  env.click({ view: "models" });
  env.click({ view: "runs" });
  env.timers.find((t) => t.ms === 1000).fn();
  await settle();
  const panel = env.el("task-inspector").innerHTML;
  assert.match(panel, /Waiting for the review/);
  assert.match(panel, /Agent Review the diff: Read diff\.patch/);

  // An answer that arrives after the operator left is dropped.
  let answer;
  data[url] = new Promise((resolve) => (answer = resolve));
  env.click({ action: "logs" });
  env.el("back-to-run").onclick();
  data[url] = reply("e1", [step(1, "new", "ran", "Fresh view")], {
    reset: true,
  });
  env.click({ action: "logs" });
  await settle();
  answer({
    ...reply("e0", [step(2, "old", "ran", "Stale answer")]),
    available: false,
  });
  await settle();
  assert.match(trail(), /Fresh view/);
  assert.doesNotMatch(trail(), /Stale answer/);
  assert.equal(env.el("raw-log").open, false);

  // A run that is no longer live has no running steps, subagents included.
  env.el("back-to-run").onclick();
  data[url] = reply(
    "f1",
    [
      step(1, "t1", "ran", "Commit the change", { status: "running" }),
      step(2, "ag", "other", "Review the diff", {
        status: "running",
        agent: "aa",
        latest: "Read diff.patch",
      }),
    ],
    { reset: true, other_sessions: 1 },
  );
  data[`${url}?agent=aa`] = reply(
    "a1",
    [step(1, "s1", "read", "diff.patch", { status: "running" })],
    { reset: true },
  );
  env.click({ action: "logs" });
  await settle();
  env.click({ step: "ag", in: "" });
  await settle();
  assert.equal(
    env.el("activity-note").textContent,
    "Showing the newest of 2 sessions",
  );
  assert.equal(env.el("activity-note").hidden, false);
  data["/api/runs"] = {
    features: ["activity"],
    runs: [{ ...live, state: "died" }],
  };
  env.timers.find((t) => t.ms === 1000).fn();
  await settle();
  assert.equal((trail().match(/>stopped</g) || []).length, 3);
  assert.doesNotMatch(trail(), /running\.\.\.|step-latest/);

  // No transcript: say so and open the raw log, once.
  const bare = served();
  bare[url] = {
    available: false,
    session: "",
    other_sessions: 0,
    cursor: "",
    reset: true,
    steps: [],
  };
  const none = environment(bare);
  await settle();
  assert.match(none.el("task-inspector").innerHTML, /brief excerpt/);
  none.click({ action: "logs" });
  await settle();
  assert.equal(
    none.el("activity-note").textContent,
    "No activity trail for this run",
  );
  assert.equal(none.el("activity").hidden, true);
  assert.equal(none.el("raw-log").open, true);
  none.el("raw-log").open = false;
  none.timers.find((t) => t.ms === 3000).fn();
  await settle();
  assert.equal(none.el("raw-log").open, false);

  // A task that is over, in a run still live, has nothing running.
  const over = served();
  over["/api/runs"] = {
    features: ["activity"],
    runs: [{ ...live, tasks: [{ key: "k 1", status: "fail" }] }],
  };
  over[url] = reply(
    "g1",
    [
      step(1, "t1", "ran", "Commit the change", { status: "running" }),
      step(2, "ag", "other", "Review the diff", {
        status: "running",
        agent: "aa",
        latest: "Read diff.patch",
      }),
    ],
    { reset: true },
  );
  const failed = environment(over);
  await settle();
  failed.click({ action: "logs" });
  await settle();
  const overTrail = failed.el("activity").innerHTML;
  assert.equal((overTrail.match(/>stopped</g) || []).length, 2);
  assert.doesNotMatch(overTrail, /running\.\.\.|step-latest/);
  // A step that started a subagent says so.
  assert.match(overTrail, /<span>Agent<\/span>[^>]*>Review the diff/);

  // A request that keeps failing is reported, and the raw log opens once.
  const broken = served();
  delete broken[url];
  const bad = environment(broken);
  const at = (id) => bad.el(id);
  const again = async () => {
    bad.timers.find((t) => t.ms === 3000).fn();
    await settle();
  };
  await settle();
  bad.click({ action: "logs" });
  await settle();
  assert.equal(at("activity-note").textContent, "Activity unavailable: HTTP 404");
  assert.equal(at("activity-note").hidden, false);
  assert.equal(at("activity").hidden, true);
  assert.equal(at("raw-log").open, true);
  at("raw-log").open = false;
  await again();
  assert.equal(at("raw-log").open, false);
  broken[url] = reply(
    "h1",
    [
      step(1, "ag", "other", "Review the diff", {
        status: "running",
        agent: "aa",
      }),
    ],
    { reset: true },
  );
  await again();
  assert.equal(at("activity-note").hidden, true);
  assert.equal(at("activity").hidden, false);
  assert.match(at("activity").innerHTML, /Review the diff/);
  // After a good load the rows stay, marked as old.
  await again();
  assert.equal(
    at("activity-note").textContent,
    "Activity unavailable: HTTP 404. Showing the last received steps",
  );
  assert.match(at("activity").innerHTML, /Review the diff/);
  broken[`${url}?since=h1`] = reply("h1", []);
  await again();
  assert.equal(at("activity-note").hidden, true);
  // A subagent's group reports its own failure instead of loading for ever.
  bad.click({ step: "ag", in: "" });
  await settle();
  assert.match(
    at("activity").innerHTML,
    /class="step-group"><p class="meta">Activity unavailable: HTTP 404<\/p>/,
  );
  broken[`${url}?agent=aa`] = reply(
    "a1",
    [step(1, "s1", "read", "diff.patch")],
    { reset: true },
  );
  await again();
  assert.match(at("activity").innerHTML, /diff\.patch/);
  assert.doesNotMatch(at("activity").innerHTML, /Activity unavailable/);
  await again();
  assert.match(
    at("activity").innerHTML,
    /Activity unavailable: HTTP 404\. Showing the last received steps<\/p>[\s\S]*diff\.patch/,
  );

  // A selection in the trail holds the re-render until it is gone.
  const held = served();
  const sel = environment(held);
  const selection = {
    isCollapsed: false,
    anchorNode: "inside",
    focusNode: "inside",
    removeAllRanges() {
      this.isCollapsed = true;
    },
  };
  await settle();
  sel.click({ action: "logs" });
  await settle();
  sel.window.getSelection = () => selection;
  sel.el("activity").contains = (node) => node === "inside";
  held[`${url}?since=c1`] = reply("c1", [step(5, "t5", "read", "later.py")]);
  sel.timers.find((t) => t.ms === 3000).fn();
  await settle();
  assert.doesNotMatch(sel.el("activity").innerHTML, /later\.py/);
  selection.isCollapsed = true;
  sel.timers.find((t) => t.ms === 1000).fn();
  await settle();
  assert.match(sel.el("activity").innerHTML, /later\.py/);
  // Picking a step drops the selection, so the click still shows.
  selection.isCollapsed = false;
  sel.click({ step: "t0", in: "" });
  assert.match(sel.el("activity").innerHTML, /step-detail/);
  // A selection elsewhere holds nothing.
  Object.assign(selection, {
    isCollapsed: false,
    anchorNode: "out",
    focusNode: "out",
  });
  held[`${url}?since=c1`] = reply("c1", [step(6, "t6", "read", "last.py")]);
  sel.timers.find((t) => t.ms === 3000).fn();
  await settle();
  assert.match(sel.el("activity").innerHTML, /last\.py/);

  // A hung request times out, is reported and does not stop the polling.
  const hung = served();
  hung[url] = new Promise(() => {});
  const slow = environment(hung);
  await settle();
  slow.click({ action: "logs" });
  await settle();
  assert.ok(slow.timeouts.length && slow.timeouts.every((t) => t.ms === 10000));
  slow.expire();
  await settle();
  assert.equal(
    slow.el("activity-note").textContent,
    "Activity unavailable: signal timed out",
  );
  hung[url] = reply("i1", [step(1, "t0", "ran", "Recovered")], { reset: true });
  slow.timers.find((t) => t.ms === 3000).fn();
  await settle();
  assert.match(slow.el("activity").innerHTML, /Recovered/);

  // Only a live task is followed from the runs page.
  const done = served();
  done["/api/runs"] = {
    features: ["activity"],
    runs: [{ ...live, state: "finished" }],
  };
  const idle = environment(done);
  await settle();
  idle.timers.find((t) => t.ms === 3000).fn();
  await settle();
  assert.ok(!idle.calls.some((c) => String(c).includes("/api/activity")));

  // A failed request on the runs page shows no old step as the current one.
  const stale = served();
  const side = environment(stale);
  const sidePanel = () => side.el("task-inspector").innerHTML;
  const sidePoll = async () => {
    side.timers.find((t) => t.ms === 3000).fn();
    await settle();
  };
  await settle();
  assert.match(sidePanel(), /Ran Commit the change/);
  stale[`${url}?since=c1`] = new Error("offline");
  await sidePoll();
  assert.match(sidePanel(), /brief excerpt/);
  assert.doesNotMatch(sidePanel(), /Commit the change/);
  stale[`${url}?since=c1`] = reply("c2", []);
  await sidePoll();
  assert.match(sidePanel(), /Ran Commit the change/);
  assert.doesNotMatch(sidePanel(), /brief excerpt/);

  // A failure that arrives after the operator left changes nothing.
  const gone = served();
  let refuse;
  gone[url] = new Promise((_, reject) => (refuse = reject));
  const left = environment(gone);
  await settle();
  left.click({ action: "logs" });
  left.el("back-to-run").onclick();
  gone[url] = reply("j1", [step(1, "t0", "ran", "Fresh view")], {
    reset: true,
  });
  left.click({ action: "logs" });
  await settle();
  refuse(new Error("offline"));
  await settle();
  assert.match(left.el("activity").innerHTML, /Fresh view/);
  assert.equal(left.el("raw-log").open, false);
  assert.equal(left.el("activity-note").textContent, "");

  // An older server, or the native window: raw log only, no activity calls.
  for (const [payload, native] of [
    [served([]), false],
    [served(), true],
  ]) {
    const off = environment(payload, native);
    if (native) off.nativeRuns();
    await settle();
    off.click({ action: "logs" });
    await settle();
    off.timers.find((t) => t.ms === 3000).fn();
    await settle();
    assert.equal(off.el("activity").hidden, true);
    assert.equal(off.el("activity-note").hidden, true);
    assert.equal(off.el("raw-log").open, true);
    assert.ok(!off.calls.some((c) => String(c).includes("/api/activity")));
  }
}
// One live task "k 1" with its log open, showing the given steps.
async function openTrail(
  steps,
  { status = "running", task = {}, extra = {} } = {},
) {
  const url = "/api/activity/r1/k%201";
  const payload = {
    "/api/runs": {
      features: ["activity"],
      runs: [
        {
          run_id: "r1",
          run_name: "Trail",
          state: "live",
          started_at: now,
          tasks: [{ key: "k 1", status, activity: "brief excerpt", ...task }],
        },
      ],
    },
    "/api/library": { artifacts: {} },
    "/logs/r1/k%201": "raw log",
    [url]: {
      available: true,
      cursor: "c1",
      reset: true,
      steps: steps.map((s, i) => ({
        seq: i + 1,
        time: now,
        kind: "ran",
        status: "ok",
        duration_s: null,
        agent: null,
        latest: null,
        ...s,
      })),
    },
    ...extra,
  };
  const env = environment(payload);
  await settle();
  env.click({ action: "logs" });
  await settle();
  const states = () =>
    [...env.el("activity").innerHTML.matchAll(/step-state">([^<]*)</g)].map(
      (m) => m[1],
    );
  const poll = async () => {
    env.timers.find((t) => t.ms === 3000).fn();
    await settle();
  };
  return { env, payload, url, states, poll };
}
// A command sent to the background is neither finished nor failed until told.
async function backgroundSteps() {
  const steps = [
    { id: "a", summary: "Watch", status: "background" },
    { id: "b", summary: "Server", status: "stopped", duration_s: 40 },
    { id: "c", summary: "Gone", status: "stopped" },
  ];
  const live = await openTrail(steps);
  assert.deepEqual(live.states(), [
    "in background",
    "stopped · 40s",
    "stopped",
  ]);
  const over = await openTrail(steps, { status: "fail" });
  assert.equal(over.states()[0], "in background, result not seen");
  // A subagent that has ended may leave a command running behind it.
  const nested = await openTrail(
    [{ id: "ag", summary: "Review", agent: "aa" }],
    {
      extra: {
        "/api/activity/r1/k%201?agent=aa": {
          available: true,
          cursor: "a1",
          reset: true,
          steps: [
            {
              id: "s1",
              seq: 1,
              kind: "ran",
              summary: "Watch",
              status: "background",
            },
          ],
        },
      },
    },
  );
  nested.env.click({ step: "ag", in: "" });
  await settle();
  assert.ok(nested.states().includes("in background"), nested.states());
}
// JavaScript counts these as whitespace and HTML does not: after one of them the
// parser is already in the body, where it ignores a CSP meta.
const NOT_HTML_SPACE = ["\u00a0", "\u000b", "\u2028", "\u3000", "\ufeff"];
const HTML_SPACE_LEAD = "\t\n\f\r <!DOCTYPE html>";
// Only a running worker, or a running subagent, has a running step.
async function stoppedSteps() {
  const unfinished = { id: "t", summary: "Test", status: "running" };
  assert.deepEqual((await openTrail([unfinished])).states(), ["running..."]);
  const checking = await openTrail([unfinished], { status: "verifying" });
  assert.deepEqual(checking.states(), ["stopped"]);
  const sub = {
    "/api/activity/r1/k%201?agent=aa": {
      available: true,
      cursor: "a1",
      reset: true,
      steps: [{ id: "s1", seq: 1, kind: "ran", ...unfinished }],
    },
  };
  for (const [status, expected] of [
    ["running", "running..."],
    ["failed", "stopped"],
    ["ok", "stopped"],
  ]) {
    const nested = await openTrail(
      [{ id: "ag", summary: "Review", status, agent: "aa" }],
      { extra: sub },
    );
    nested.env.click({ step: "ag", in: "" });
    await settle();
    assert.equal(nested.states()[1], expected, status);
  }
}
// During a retry the last attempt's steps are still the only ones there are.
async function retriedSteps() {
  const began = Date.parse(now);
  const at = (seconds) => new Date(began + seconds * 1000).toISOString();
  const old = { status: "running", time: at(-60) };
  const retrying = {
    status: "retrying",
    task: { attempt_started_at: now },
  };
  const trail = await openTrail(
    [
      { id: "a", summary: "Old test", ...old },
      { id: "ag", summary: "Old review", agent: "aa", latest: "x", ...old },
      { id: "b", summary: "Old watch", ...old, status: "background" },
      // Clock rounding does not stop the new attempt's first step.
      { id: "c", summary: "New test", status: "running", time: at(-1) },
      { id: "d", summary: "New build", status: "running", time: at(5) },
    ],
    retrying,
  );
  assert.deepEqual(trail.states(), [
    "stopped",
    "stopped",
    "in background, result not seen",
    "running...",
    "running...",
  ]);
  assert.doesNotMatch(trail.env.el("activity").innerHTML, /step-latest/);
  trail.env.el("back-to-run").onclick();
  await settle();
  assert.doesNotMatch(
    trail.env.el("task-inspector").innerHTML,
    /Old review: x/,
  );
}
// A step's detail shows the newest answer, and a failed refresh is retried.
async function detailRequests() {
  const open = async () => {
    const trail = await openTrail([
      { id: "t", summary: "Make", status: "running" },
    ]);
    const detail = `${trail.url}?detail=t`;
    const answers = [];
    const slow = () =>
      (trail.payload[detail] = new Promise((resolve, reject) =>
        answers.push({ resolve, reject }),
      ));
    // The step changes, so its open detail is asked for again.
    let cursor = 1;
    const change = async (status = "running") => {
      trail.payload[`${trail.url}?since=c${cursor}`] = {
        available: true,
        cursor: `c${++cursor}`,
        reset: false,
        steps: [
          { id: "t", seq: 1, kind: "ran", summary: "Make", status, time: now },
        ],
      };
      await trail.poll();
    };
    const shows = () => trail.env.el("activity").innerHTML;
    return { ...trail, detail, answers, slow, change, shows };
  };
  const out = (output) => ({ input: "make", output });

  // The older of two requests answers last.
  const late = await open();
  late.slow();
  late.env.click({ step: "t", in: "" });
  late.payload[late.detail] = out("error: no rule");
  await late.change();
  assert.match(late.shows(), /error: no rule/);
  late.answers[0].resolve(out(""));
  await settle();
  assert.match(late.shows(), /error: no rule/);

  // Answers in order are each shown, even with a newer request still out.
  const slow = await open();
  slow.slow();
  slow.env.click({ step: "t", in: "" });
  slow.slow();
  await slow.change();
  slow.answers[0].resolve(out("first"));
  await settle();
  assert.match(slow.shows(), /first/);

  // The refresh after a step ends fails: the next poll asks again.
  for (const before of [out(""), null]) {
    const failed = await open();
    failed.payload[failed.detail] = before ?? new Error("offline");
    failed.env.click({ step: "t", in: "" });
    await settle();
    failed.payload[failed.detail] = new Error("offline");
    await failed.change("failed");
    failed.payload[failed.detail] = out("boom");
    await failed.poll();
    assert.match(failed.shows(), /boom/, String(before));
    // Once it has arrived it is not asked for again.
    const asked = () =>
      failed.env.calls.filter((c) => String(c).includes("detail=t")).length;
    const count = asked();
    await failed.poll();
    assert.equal(asked(), count);
  }
}
async function searchesAndChecks() {
  const trail = await openTrail([
    { id: "g", kind: "searched", summary: "def main" },
  ]);
  assert.match(trail.env.el("activity").innerHTML, /<span>Searched<\/span>/);
  trail.env.el("back-to-run").onclick();
  await settle();
  assert.match(
    trail.env.el("task-inspector").innerHTML,
    /Searched def main<\/p>/,
  );
  // Only a failed check is marked, so only its output is red.
  for (const [fields, failed] of [
    [{ check_returncode: 1 }, true],
    [{ check_timed_out: true }, true],
    [{ check_returncode: 0 }, false],
    [{}, false],
  ]) {
    const env = environment({
      "/api/runs": {
        runs: [
          {
            run_id: "c",
            run_name: "Checks",
            state: "live",
            tasks: [{ key: "k", status: "running", ...fields }],
          },
        ],
      },
      "/api/library": { artifacts: {} },
    });
    await settle();
    env.click({ action: "logs" });
    await settle();
    assert.equal(
      /class="check-output check-failed"/.test(env.el("log-check").innerHTML),
      failed,
      JSON.stringify(fields),
    );
  }
}
// No layout engine here, so these rules are checked as written.
function stylesheet() {
  const css = fs.readFileSync(
    path.join(__dirname, "../dashboard/ringside.css"),
    "utf8",
  );
  const rules = (selector) =>
    [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
      .filter(([, names]) => names.trim() === selector)
      .map(([, , body]) => body.trim().replace(/\s+/g, " "));
  assert.doesNotMatch(rules("#log-check .check-output")[0], /color/);
  assert.deepEqual(rules("#log-check .check-output.check-failed"), [
    "color: var(--red);",
  ]);
  // The ticket link lines up with the task name, at both table paddings.
  assert.deepEqual(rules(".task-table td:first-child .meta"), [
    "padding: 0 18px 14px;",
    "padding: 0 12px 14px;",
  ]);
  assert.match(rules(".task-select")[0], /padding: 16px 18px;/);
  // "Searched" is eight characters of the trail's monospace.
  assert.match(rules(".step-row .step")[0], /62px 8ch minmax/);
  // A long outcome wraps in a capped column, and on phones takes its own line
  // under the summary.
  assert.match(rules(".step-row .step")[0], /fit-content\(16ch\);/);
  const narrow = css.slice(css.indexOf("@media (max-width: 700px)"));
  assert.match(
    narrow,
    /\.step-row \.step \{\s*grid-template-columns: 62px 8ch minmax\(0, 1fr\);\s*\}/,
  );
  assert.match(narrow, /\.step-row \.step-state \{\s*grid-column: 3;\s*\}/);
}
// The Open Engine health window: the doctor's errors and its engine ratings.
async function healthPanel() {
  const engine = (name, extra) => ({
    engine: name,
    rate: 40,
    ok: 2,
    recent: 5,
    span_hrs: 6,
    advice: `advice for ${name}`,
    ...extra,
  });
  const rows = (env) =>
    env
      .el("health-engines-table")
      .querySelector("tbody")
      .innerHTML.split("</tr>")
      .filter(Boolean);
  const findings = (env) =>
    env.el("health-table").querySelector("tbody").innerHTML;
  const badge = (env) => env.el("health-badge");
  const open = async (health) => {
    const env = environment({ ...data, "/api/oe-health": health });
    await settle();
    env.el("health-check-btn").events.click();
    await settle();
    return env;
  };

  const rated = await open({
    tickets: [
      {
        number: 7,
        severity: "high",
        kind: "stuck",
        evidence: "seen",
        fix: "do",
      },
    ],
    errors: [{ kind: "config", issue: null, reason: "lane table <b>x</b>" }],
    partial: true,
    engines: [
      engine("fine", { flagged: false, flag_kind: null }),
      engine("passer", { flagged: true, flag_kind: "handoff" }),
      engine("broken", { flagged: true, flag_kind: "failing" }),
      engine("older", { flagged: true }),
    ],
  });
  const html = findings(rated);
  assert.match(html, /lane table &lt;b&gt;x&lt;\/b&gt;/);
  assert.doesNotMatch(html, /<b>/);
  assert.ok(html.indexOf("lane table") < html.indexOf("#7"), "errors first");
  const [broken, older, passer, fine] = rows(rated);
  assert.match(broken, /health-row-flagged.*broken.*advice for broken/);
  assert.match(older, /health-row-flagged.*older/);
  assert.match(passer, /health-row-handoff.*passer.*handed off its last 3 runs/);
  assert.doesNotMatch(passer, /health-row-flagged|advice for passer/);
  assert.match(fine, /class="".*fine/);
  // One ticket and two failing engines; the hand-off is not counted.
  assert.equal(badge(rated).textContent, "3+");

  // Errors and nothing else: unknown, even from a doctor that says no `partial`.
  const failed = await open({
    tickets: [],
    engines: [],
    errors: [{ kind: "ticket", issue: 12, reason: "lookup failed" }],
  });
  assert.equal(badge(failed).textContent, "?");
  assert.ok(badge(failed).classList.contains("is-unknown"));
  assert.match(findings(failed), /#12: lookup failed/);
  assert.doesNotMatch(findings(failed), />no open findings</);

  const handoffOnly = await open({
    tickets: [],
    errors: [],
    engines: [engine("passer", { flagged: true, flag_kind: "handoff" })],
  });
  assert.ok(!badge(handoffOnly).classList.contains("is-visible"));
  assert.match(findings(handoffOnly), />no open findings</);

  // Everything the doctor sends is text, numbers included.
  const marked = (name) => `<i>${name}</i>`;
  const fields = (...names) =>
    Object.fromEntries(names.map((name) => [name, marked(name)]));
  const hostile = await open({
    tickets: [fields("number", "severity", "kind", "evidence", "fix")],
    errors: [fields("issue", "reason")],
    engines: [fields("engine", "rate", "ok", "recent", "span_hrs", "advice")],
  });
  const shown =
    findings(hostile) +
    hostile.el("health-engines-table").querySelector("tbody").innerHTML;
  assert.doesNotMatch(shown, /<i>/);
  for (const name of [
    "number severity kind evidence fix issue reason",
    "engine rate ok recent span_hrs advice",
  ]
    .join(" ")
    .split(" "))
    assert.ok(shown.includes(`&lt;i&gt;${name}&lt;/i&gt;`), name);

  // The browser notification follows the badge: hand-offs raise none.
  const notes = [];
  class Notification {
    static permission = "granted";
    constructor(title, options) {
      notes.push(options.body);
    }
  }
  const health = { tickets: [], errors: [], engines: [] };
  const payload = { ...data, "/api/oe-health": health };
  const env = environment(payload, false, { Notification });
  await settle();
  const poll = async (engines) => {
    health.engines = engines;
    env.timers.find((t) => t.ms === 300000).fn();
    await settle();
  };
  await poll([engine("passer", { flagged: true, flag_kind: "handoff" })]);
  assert.deepEqual(notes, []);
  await poll([
    engine("passer", { flagged: true, flag_kind: "handoff" }),
    engine("broken", { flagged: true, flag_kind: "failing" }),
  ]);
  assert.deepEqual(notes, ["0 stuck ticket(s), 1 failing engine(s)"]);
}
// The lane strip: a lane that only handed off its last runs is amber.
async function laneStrip() {
  const lane = (engine, extra) => ({
    engine,
    state: "failing",
    ok: 9,
    recent: 11,
    span_hours: 24,
    ...extra,
  });
  const env = environment({
    ...data,
    "/api/lanes": {
      lanes: [
        lane("passer", { flag_kind: "handoff" }),
        lane("broken", { flag_kind: "failing" }),
        lane("older"),
        lane("unflagged", { flag_kind: null }),
        lane("odd", { flag_kind: '"><b>x</b>' }),
        lane("busy", { state: "running", flag_kind: "handoff" }),
      ],
    },
  });
  await settle();
  const html = env.el("lanes-panel").innerHTML;
  const [passer, broken, older, unflagged, odd, busy] = html
    .split('<span class="lane-chip ')
    .slice(1);
  assert.match(passer, /^state-handoff" title="state: handoff - 9\/11 /);
  assert.match(passer, />handed off its last 3 runs</);
  for (const red of [broken, older, unflagged, odd])
    assert.match(red, /^state-failing".*>failing 9\/11</);
  assert.match(busy, /^state-running"/);
  assert.doesNotMatch(html, /<b>/);
  const css = fs.readFileSync(
    path.join(__dirname, "../dashboard/ringside.css"),
    "utf8",
  );
  assert.match(
    css,
    /\.state-handoff \.lane-detail\s*\{\s*color: var\(--amber\);/,
  );
}
// The per-run dashboard's artifact frame: its own functions, a recording frame.
function dashboardArtifactFrame() {
  const page = fs.readFileSync(
    path.join(__dirname, "../dashboard/dashboard.html"),
    "utf8",
  );
  const code = page.slice(
    page.indexOf("function stripMetaRefresh"),
    page.indexOf("async function artifactServerResponds"),
  );
  const attrs = {};
  // The sandbox in force each time the frame was given something to load.
  const loads = [];
  const load = (kind, value) =>
    loads.push({ kind, value, sandbox: attrs.sandbox });
  const frame = {
    setAttribute(name, value) {
      attrs[name] = value;
      if (name === "src") load("src", value);
    },
    removeAttribute(name) {
      delete attrs[name];
    },
    set srcdoc(value) {
      load("srcdoc", value);
    },
    addEventListener() {},
  };
  const context = {
    IS_TAURI: false,
    INLINE_FRAME_ATTR: "srcdoc",
    lastArtifactPath: null,
    displayedArtifactHtml: null,
    displayedArtifactSrc: null,
    artifactFrameWrap: { querySelector: () => frame },
    Date,
  };
  vm.runInNewContext(code, context);
  const sandbox =
    "allow-same-origin allow-popups allow-popups-to-escape-sandbox allow-downloads";
  const rule = `<meta http-equiv="Content-Security-Policy" content="script-src 'none'">`;
  context.showArtifactHtml("a", "<!doctype html><script>bad()</script>");
  context.showArtifactFrameHref("a", "/artifacts/live/a.html");
  context.showArtifactHtml("a", "<script>bad()</script>");
  assert.deepEqual(loads, [
    {
      kind: "srcdoc",
      value: `<!doctype html>${rule}<script>bad()</script>`,
      sandbox,
    },
    // The live page keeps its scripts and meta refresh; its header isolates it.
    { kind: "src", value: "/artifacts/live/a.html", sandbox: undefined },
    { kind: "srcdoc", value: `${rule}<script>bad()</script>`, sandbox },
  ]);
  context.showArtifactHtml("a", `${HTML_SPACE_LEAD}<p>x</p>`);
  assert.equal(loads.at(-1).value, `${HTML_SPACE_LEAD}${rule}<p>x</p>`);
  for (const space of NOT_HTML_SPACE) {
    const page = `${space}<!doctype html><p>x</p>`;
    context.showArtifactHtml("a", page);
    assert.equal(loads.at(-1).value, `${rule}${page}`, escape(space));
  }
}

(async () => {
  dashboardArtifactFrame();
  stylesheet();
  await healthPanel();
  await laneStrip();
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
  // Set before srcdoc, or the page loads without it. No scripts in the preview.
  const sandbox =
    "allow-same-origin allow-popups allow-popups-to-escape-sandbox allow-downloads";
  assert.equal(env.el("frame-wrap").children[0].sandboxAtSrcdoc, sandbox);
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
  // A live preview that changes is sandboxed again.
  env.change("artifact-version", "live");
  await settle();
  const first = env.el("frame-wrap").children[0];
  data["/artifacts/live/Release.html"] = "next version";
  env.timers.find((t) => t.ms === 2000).fn();
  await settle();
  const next = env.el("frame-wrap").children[0];
  assert.notEqual(next, first);
  assert.match(next.srcdoc, /next version/);
  assert.equal(next.sandboxAtSrcdoc, sandbox);
  // No script may run even in a new tab a link opens, so the rule comes first.
  const rule = `<meta http-equiv="Content-Security-Policy" content="script-src 'none'">`;
  assert.ok(next.srcdoc.startsWith(`${rule}<base `), next.srcdoc);
  env.timers.find((t) => t.ms === 2000).fn();
  await settle();
  assert.equal(env.el("frame-wrap").children[0], next);
  // A doctype stays ahead of the rule; nothing else of the worker's does.
  for (const [page, before] of [
    ["<!-- a --> <!DOCTYPE html>", "<!-- a --> <!DOCTYPE html>"],
    ["<!-- <head> -->", ""],
    ["<!--><script>bad()</script>--><!doctype html>", ""],
    ["<script>bad()</script><head></head>", ""],
    [HTML_SPACE_LEAD, HTML_SPACE_LEAD],
    ...NOT_HTML_SPACE.map((space) => [`${space}<!doctype html>`, ""]),
  ]) {
    data["/artifacts/live/Release.html"] = page;
    env.timers.find((t) => t.ms === 2000).fn();
    await settle();
    const { srcdoc } = env.el("frame-wrap").children[0];
    assert.ok(srcdoc.startsWith(`${before}${rule}<base `), srcdoc);
    assert.ok(srcdoc.endsWith(page.slice(before.length)), srcdoc);
  }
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
  await activityTrail();
  await backgroundSteps();
  await stoppedSteps();
  await retriedSteps();
  await detailRequests();
  await searchesAndChecks();
  console.log(
    "PASS: activity trail, ticket numbers, retry evidence, escaping, task search, raw logs, model filtering, dead workers, saved versions, reconnect, native compact/expand, empty states",
  );
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
