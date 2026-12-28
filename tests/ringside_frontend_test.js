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
    posts = [],
    reads = [],
    delays = [],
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
      // Held until wait() says the time has passed.
      setTimeout: (fn, ms) => delays.push({ fn, ms }),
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
        if (String(url).endsWith("/api/oe/state"))
          reads.push(options?.headers?.["X-Ringside-Fresh"] ?? "");
        let resource = String(url).replace(/^http:\/\/127\.0\.0\.1:9876/, "");
        if (options?.method === "POST") {
          posts.push({
            url: resource,
            type: options.headers["Content-Type"],
            body: JSON.parse(options.body),
          });
          resource = `POST ${resource}`;
        }
        const value = payload[resource];
        if (value instanceof Error) throw value;
        if (typeof value?.then === "function" && options?.signal)
          await Promise.race([value, options.signal.aborted]);
        return {
          ok: value !== undefined,
          status: value === undefined ? 404 : 200,
          // A body that stops arriving part way fails to parse.
          json: async () => {
            if (value?.cutOff) throw new SyntaxError("Unexpected end of JSON");
            return value;
          },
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
    document,
    timers,
    calls,
    posts,
    reads,
    window,
    timeouts,
    expire: () => timeouts.forEach((t) => t.fire()),
    click: (dataset) =>
      docEvents.click({ target: { closest: () => ({ dataset }) } }),
    // A picker drawn as HTML: the page hears it on the document, like a click.
    pick: (dataset, value) => docEvents.change({ target: { dataset, value } }),
    // True when the page stopped the browser acting on the key.
    key: (target, key, mods) => {
      let prevented = false;
      const preventDefault = () => (prevented = true);
      docEvents.keydown({ target, key, preventDefault, ...mods });
      return prevented;
    },
    wait: async (ms) => {
      const due = delays.filter((d) => d.ms === ms);
      assert.ok(due.length, `nothing waits ${ms} ms`);
      due.forEach((d) => delays.splice(delays.indexOf(d), 1)[0].fn());
      await settle();
    },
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

// Pausing, resuming and limits for the queue and lanes.
const ago = (minutes) => new Date(Date.now() - minutes * 60000).toISOString();
const later = new Date(Date.now() + 2 * 3600000).toISOString();
const held = () => {
  let release;
  const promise = new Promise((resolve) => (release = resolve));
  return { promise, release };
};
function controlsFixture(change = () => {}) {
  const tick = { running: true, pid: 7, started: ago(10) };
  const applied = {
    v: 1,
    pid: 7,
    tick_started_utc: tick.started,
    total: 6,
    lanes: {
      claude: 4,
      "claude-opus": 2,
      "cline-glm": 4,
      "cline-qwen-cloud": 4,
      "cline-qwen-local": 1,
    },
    paused: ["cline-glm"],
    written_utc: ago(9),
    pauses_unreadable: false,
    limits_unreadable: false,
    hold: null,
  };
  const pause = { reason: "account expired", by: "mike", at: ago(60) };
  const row = (engine, extra) => ({
    engine,
    state: "idle",
    active: null,
    tickets: [],
    max: 4,
    operator_pause: null,
    park_kind: null,
    paused_until: null,
    ...extra,
  });
  const lanes = {
    generated_utc: ago(1),
    lanes: [
      row("claude", {
        state: "running",
        active: "running",
        tickets: [6500, 6510],
      }),
      row("claude-opus", { max: 2 }),
      row("cline-glm", { state: "paused", operator_pause: pause }),
      row("cline-qwen-cloud", {
        state: "paused",
        park_kind: "credit",
        paused_until: later,
      }),
      row("cline-qwen-local", { max: 1 }),
    ],
    queue_paused: null,
    total_max: 6,
    running_total: 4,
    auto_cloud_available: true,
    controls_error: [],
    controls_applied: applied,
    tick,
  };
  const lane = (name, extra) => ({
    lane: name,
    tier: "cloud",
    max: 4,
    default: 4,
    fixed: false,
    pause: null,
    park: null,
    ...extra,
  });
  const state = {
    queue: { paused: false, reason: "", by: "", at: null, corrupt: false },
    total: { max: 6, default: 6 },
    lanes: [
      lane("claude"),
      lane("claude-opus", { max: 2, default: 2 }),
      lane("cline-glm", { pause }),
      lane("cline-qwen-cloud", {
        park: { kind: "credit", until: later, reason: "credit" },
      }),
      lane("cline-qwen-local", {
        tier: "local",
        max: 1,
        default: 1,
        fixed: true,
      }),
    ],
    auto_cloud_available: true,
    errors: [],
    applied,
    tick,
  };
  const check =
    'python oe-check-result.py --repo "dudarenok-maker/Castwright" --issue 6500';
  const payload = {
    "/api/runs": {
      runs: [
        {
          run_id: "oe",
          run_name: "open-engine-claude",
          state: "live",
          tasks: [{ key: "a", status: "running", check }],
        },
      ],
      features: ["oe_queue", "oe_lanes"],
    },
    "/api/library": { artifacts: {} },
    "/api/lanes": lanes,
    "/api/oe/state": { v: 1, ok: true, changed: false, message: "", state },
    "POST /api/oe/action": {
      v: 1,
      ok: true,
      changed: true,
      message: "done",
      state,
    },
  };
  change({ payload, lanes, state, tick, applied });
  // Open Engine's state answer and its snapshot describe the same box.
  lanes.lanes.forEach((row, i) => {
    Object.assign(state.lanes[i], {
      pause: row.operator_pause,
      max: row.max,
    });
    if (row.park_kind)
      state.lanes[i].park = {
        kind: row.park_kind,
        until: row.paused_until,
        reason: row.park_reason,
      };
  });
  const queue = lanes.queue_paused;
  state.queue = {
    paused: Boolean(queue),
    reason: queue?.reason || "",
    at: queue?.paused_at || null,
    corrupt: Boolean(queue?.corrupt),
  };
  state.total.max = lanes.total_max;
  state.errors = lanes.controls_error;
  state.auto_cloud_available = lanes.auto_cloud_available;
  return { payload, lanes, state, tick, applied };
}
async function controlsPage(change, globals) {
  const fixture = controlsFixture(change);
  const env = environment(fixture.payload, false, globals);
  await settle();
  const html = () => env.el("lanes-panel").innerHTML;
  const lane = (name) => {
    const found = html()
      .split('<li class="oe-lane ')
      .find((part) => part.includes(`>${name}</span>`));
    assert.ok(found, `no row for ${name}`);
    return found.split("</li>")[0];
  };
  const poll = async () => {
    env.timers.find((t) => t.ms === 5000).fn();
    await settle();
  };
  const dialog = env.el("oe-dialog");
  // What the browser does when a dialog button submits it, or Escape closes it.
  const answer = async (value, reason = "") => {
    assert.equal(dialog.open, true, "no dialog is open");
    env.el("oe-reason").value = reason;
    if (value !== undefined) dialog.returnValue = value;
    dialog.open = false;
    dialog.events.close();
    await settle();
  };
  const click = async (dataset) => {
    env.click(dataset);
    await settle();
  };
  const pick = async (dataset, value) => {
    env.pick(dataset, value);
    await settle();
  };
  const sent = () => env.posts.map((post) => post.body);
  const stateReads = () =>
    env.calls.filter((c) => c === "/api/oe/state").length;
  return {
    ...fixture,
    env,
    html,
    lane,
    poll,
    dialog,
    answer,
    click,
    pick,
    sent,
    stateReads,
  };
}
const controlTags = (html) => html.match(/<(button|select)\b[^>]*>/g) || [];
// Posts come from another realm: compare them as plain data.
const same = (actual, expected) =>
  assert.deepEqual(JSON.parse(JSON.stringify(actual)), expected);

async function controlRows() {
  const page = await controlsPage();
  const { html, lane } = page;
  assert.match(html(), /Queue: <strong>running<\/strong>/);
  assert.match(html(), />Pause queue</);
  assert.match(html(), /Running 4 of max/);
  assert.equal((html().match(/<li class="oe-lane /g) || []).length, 5);
  assert.match(
    lane("claude"),
    /running <a[^>]*issues\/6500"[^>]*>#6500<\/a> #6510/,
  );
  assert.match(lane("claude"), />Pause<\/button>/);
  assert.match(lane("claude"), /<select[^>]*data-oe-max="claude"/);
  assert.match(lane("claude"), /<option value="4" selected>4</);
  assert.match(lane("claude-opus"), />idle</);
  assert.match(lane("claude-opus"), />Reset to 2</);
  assert.match(lane("cline-glm"), />paused by you: account expired</);
  assert.match(lane("cline-glm"), />Resume<\/button>/);
  assert.match(lane("cline-qwen-cloud"), /out of credit until /);
  assert.doesNotMatch(lane("cline-qwen-cloud"), /Resume/);
  assert.doesNotMatch(lane("cline-qwen-local"), /<select/);
  assert.match(lane("cline-qwen-local"), /max 1/);
  assert.match(lane("cline-qwen-local"), />Pause<\/button>/);
  assert.doesNotMatch(html(), /next check|older code|\bpark/i);
  assert.doesNotMatch(html(), /auto-\* tickets|its own tab/);
  // The one state read tells which lanes are fixed; polls start no processes.
  await page.poll();
  await page.poll();
  assert.equal(page.stateReads(), 1);
  same(page.sent(), []);

  const busy = await controlsPage(({ lanes }) => {
    Object.assign(lanes.lanes[0], {
      state: "paused",
      operator_pause: { reason: "", by: "mike", at: ago(1) },
    });
    Object.assign(lanes.lanes[1], { flag_kind: "handoff", state: "failing" });
    lanes.auto_cloud_available = false;
  });
  assert.match(busy.lane("claude"), /paused - finishing <a[^>]*>#6500<\/a> #6510/);
  assert.match(busy.lane("claude"), />paused by you</);
  assert.match(busy.lane("claude-opus"), /^state-handoff"/);
  assert.match(busy.lane("claude-opus"), />handed off its last 3 runs</);
  assert.match(
    busy.html(),
    />auto-\* tickets wait: no cloud lane is free to take them</,
  );
}

async function controlActions() {
  const page = await controlsPage();
  const { click, pick, answer, sent, env } = page;
  await click({ oe: "queue" });
  await answer("cancel", "ignored");
  await click({ oe: "queue" });
  await answer("");
  same(sent(), []);
  await click({ oe: "queue" });
  await answer("ok", "x");
  await click({ oe: "queue" });
  await answer("ok", "");
  await click({ oe: "pause", lane: "claude" });
  await answer("ok", "why");
  await pick({ oeMax: "claude" }, "3");
  await pick({ oeMax: "claude" }, "reset");
  await pick({ oeMax: "" }, "8");
  await pick({ oeMax: "" }, "reset");
  same(sent(), [
    { action: "queue.pause", args: { reason: "x" } },
    { action: "queue.pause", args: { reason: "" } },
    { action: "lane.pause", args: { lane: "claude", reason: "why" } },
    { action: "limits.set", args: { lane: "claude", max: 3 } },
    { action: "limits.set", args: { lane: "claude", max: null } },
    { action: "limits.set", args: { total: 8 } },
    { action: "limits.set", args: { total: null } },
  ]);
  for (const post of env.posts) {
    assert.equal(post.url, "/api/oe/action");
    assert.equal(post.type, "application/json");
  }
  // Resume with a reason asks first and shows it.
  env.posts.length = 0;
  await click({ oe: "resume", lane: "cline-glm" });
  same(sent(), []);
  assert.match(env.el("oe-dialog-message").textContent, /account expired/);
  await answer("cancel");
  same(sent(), []);
  await click({ oe: "resume", lane: "cline-glm" });
  await answer("ok");
  same(sent(), [{ action: "lane.resume", args: { lane: "cline-glm" } }]);
  // Without one it does not ask.
  const quiet = await controlsPage(({ lanes }) => {
    lanes.lanes[2].operator_pause.reason = "";
    lanes.queue_paused = { paused_at: ago(5), reason: "" };
  });
  assert.match(quiet.html(), /Queue: <strong>paused<\/strong>/);
  assert.match(quiet.html(), />Resume queue</);
  await quiet.click({ oe: "resume", lane: "cline-glm" });
  await quiet.click({ oe: "queue" });
  assert.equal(Boolean(quiet.dialog.open), false);
  same(quiet.sent(), [
    { action: "lane.resume", args: { lane: "cline-glm" } },
    { action: "queue.resume", args: {} },
  ]);
}

// What the page shows is what the server confirmed.
async function controlFeedback() {
  const reply = held();
  const page = await controlsPage(({ payload }) => {
    payload["POST /api/oe/action"] = reply.promise;
  });
  const { html, lane, pick, click, poll, env } = page;
  let focused = 0;
  env.el("lanes-panel").querySelectorAll = (selector) =>
    selector === "[data-focus]"
      ? [{ dataset: { focus: "oe:max:claude" }, focus: () => focused++ }]
      : [];
  await pick({ oeMax: "claude" }, "3");
  const allOff = () => {
    const tags = controlTags(html());
    assert.ok(tags.length > 8);
    for (const tag of tags) assert.match(tag, / disabled/);
    assert.match(lane("claude"), /<option value="4" selected>4</);
  };
  allOff();
  page.lanes.running_total = 5;
  await poll();
  assert.match(html(), /Running 5 of max/);
  allOff();
  await click({ oe: "queue" });
  await pick({ oeMax: "claude" }, "2");
  assert.equal(env.posts.length, 1);
  assert.equal(Boolean(page.dialog.open), false);
  reply.release({
    v: 1,
    ok: false,
    error: { code: "busy", message: "the <img src=x> file is busy" },
  });
  await settle();
  assert.match(
    lane("claude"),
    /class="oe-note error"[^>]*>the &lt;img src=x&gt; file is busy</,
  );
  assert.doesNotMatch(lane("claude-opus"), /oe-note/);
  assert.match(lane("claude"), /<option value="4" selected>4</);
  for (const tag of controlTags(html())) assert.doesNotMatch(tag, / disabled/);
  assert.equal(focused, 1);

  // A success draws the answer's state until a newer snapshot arrives.
  const done = await controlsPage(({ payload, state }) => {
    const after = structuredClone(state);
    after.lanes[0].max = 3;
    after.lanes[0].pause = { reason: "tea", by: "ringside", at: ago(0) };
    payload["POST /api/oe/action"] = {
      v: 1,
      ok: true,
      changed: true,
      message: "claude paused",
      state: after,
    };
  });
  const reads = () => done.env.calls.filter((c) => c === "/api/lanes").length;
  const before = reads();
  await done.pick({ oeMax: "claude" }, "3");
  assert.equal(reads(), before + 1, "no re-fetch after a success");
  assert.match(done.lane("claude"), /<option value="3" selected>3</);
  assert.match(done.lane("claude"), /paused - finishing/);
  assert.match(done.lane("claude"), />paused by you: tea</);
  assert.match(done.lane("claude"), />claude paused</);
  assert.match(done.lane("claude"), />applies at the next check \(now max 4\)</);
  // A snapshot written since then wins, so a change made elsewhere shows.
  done.lanes.generated_utc = new Date(Date.now() + 1000).toISOString();
  await done.poll();
  assert.match(done.lane("claude"), /<option value="4" selected>4</);
  assert.doesNotMatch(done.lane("claude"), /paused - finishing/);

  // An unknown result, a dropped connection or a cut-off body: say the result
  // is unknown, read the state again, and do not send the action again.
  for (const lost of [
    { v: 1, ok: false, error: { code: "unknown_result", message: "no idea" } },
    new Error("connection reset"),
    { cutOff: true },
  ]) {
    const unsure = await controlsPage(({ payload }) => {
      payload["POST /api/oe/action"] = lost;
    });
    unsure.state.lanes[0].max = 7;
    await unsure.pick({ oeMax: "claude" }, "7");
    await unsure.poll();
    assert.equal(unsure.sent().length, 1);
    assert.equal(unsure.stateReads(), 2);
    assert.match(unsure.lane("claude"), /<option value="7" selected>7</);
    const note = unsure.lane("claude").match(/class="oe-note error"[^>]*>([^<]*)/);
    assert.match(note[1], /no idea|result is unknown/);
    assert.doesNotMatch(note[1], /fail/i);
  }
}

// Answers can arrive in another order than they were asked for.
async function lateAnswers() {
  // A poll answered late does not undo what a newer one showed.
  const late = await controlsPage();
  const reply = held();
  const old = structuredClone(late.lanes);
  late.payload["/api/lanes"] = reply.promise;
  await late.poll();
  late.payload["/api/lanes"] = { ...late.lanes, running_total: 2 };
  await late.poll();
  reply.release(old);
  await settle();
  assert.match(late.html(), /Running 2 of max/);

  // Nor does a state read asked before an action finished: a Resume is not
  // followed by an older "paused".
  for (const outcome of ["ok", "lost"]) {
    const first = held();
    const page = await controlsPage(({ payload }) => {
      payload["/api/oe/state"] = first.promise;
    });
    const before = structuredClone(page.state);
    const after = structuredClone(page.state);
    after.lanes[2].pause = null;
    const read = { v: 1, ok: true, state: after };
    page.payload["/api/oe/state"] = read;
    page.payload["POST /api/oe/action"] =
      outcome === "ok" ? read : new Error("connection reset");
    await page.click({ oe: "resume", lane: "cline-glm" });
    await page.answer("ok");
    assert.match(page.lane("cline-glm"), />Pause<\/button>/);
    first.release({ v: 1, ok: true, state: before });
    await settle();
    await page.poll();
    assert.match(page.lane("cline-glm"), />Pause<\/button>/, outcome);
    assert.doesNotMatch(page.lane("cline-glm"), /paused by you/);
  }

  // A poll asked before the action finished cannot bring the pause back either.
  const slow = await controlsPage();
  const poll = held();
  const stale = structuredClone(slow.lanes);
  stale.generated_utc = new Date(Date.now() + 1000).toISOString();
  slow.payload["/api/lanes"] = poll.promise;
  await slow.poll();
  const after = structuredClone(slow.state);
  after.lanes[2].pause = null;
  slow.payload["POST /api/oe/action"] = { v: 1, ok: true, state: after };
  slow.payload["/api/lanes"] = new Error("down");
  await slow.click({ oe: "resume", lane: "cline-glm" });
  await slow.answer("ok");
  poll.release(stale);
  await settle();
  assert.match(slow.lane("cline-glm"), />Pause<\/button>/);

  // The one state read is newer than the snapshot it arrives after.
  const newer = await controlsPage(({ payload, state }) => {
    const now = structuredClone(state);
    now.lanes[0].pause = { reason: "just now", by: "mike", at: ago(0) };
    payload["/api/oe/state"] = { v: 1, ok: true, state: now };
  });
  assert.match(newer.lane("claude"), />paused by you: just now</);

  // An answer counts from the start of its read, not from when it was asked for
  // or arrived: [seconds to answer, its age, snapshot's age, does it win].
  for (const [took, age, snapshotAge, wins] of [
    [0, 6, 3, false],
    [0, 6, 9, true],
    [20, 6, 9, true],
    [20, 20, 9, false],
  ]) {
    let skew = 0;
    class Clock extends Date {
      static now() {
        return Date.now() + skew;
      }
    }
    const reply = held();
    const page = await controlsPage(
      ({ payload, lanes }) => {
        payload["/api/oe/state"] = reply.promise;
        lanes.generated_utc = new Date(
          Date.now() + (took - snapshotAge) * 1000,
        ).toISOString();
      },
      { Date: Clock },
    );
    const now = structuredClone(page.state);
    now.queue = { paused: true, reason: "tea", at: ago(1) };
    skew = took * 1000;
    reply.release({ v: 1, ok: true, state: now, age_s: age });
    await settle();
    assert.match(
      page.html(),
      wins ? /Queue: <strong>paused</ : /Queue: <strong>running</,
      `took ${took}, age ${age}, snapshot ${snapshotAge}`,
    );
  }

  // A poll does not redraw under an open picker.
  const open = await controlsPage();
  const picker = { dataset: {}, matches: (s) => s === ":open" };
  open.env.el("lanes-panel").contains = (node) => node === picker;
  open.env.document.activeElement = picker;
  const shown = open.html();
  open.lanes.running_total = 1;
  await open.poll();
  assert.equal(open.html(), shown);
  open.env.document.activeElement = null;
  await open.poll();
  assert.match(open.html(), /Running 1 of max/);
}

async function appliedNotes() {
  const noteFor = async (change) => {
    const page = await controlsPage(change);
    return page.lane("claude").match(/<p class="oe-note">([^<]*)</)?.[1] || "";
  };
  const asked = (more) => (fixture) => {
    fixture.lanes.lanes[0].max = 3;
    more?.(fixture);
  };
  assert.equal(await noteFor(), "");
  assert.equal(await noteFor(asked()), "3 from the next check (now 4)");
  for (const change of [
    ({ lanes }) => (lanes.controls_applied = null),
    ({ tick }) => (tick.running = false),
    // Too young to say it runs older code.
    ({ tick }) => Object.assign(tick, { pid: 8, started: ago(1) }),
  ])
    assert.equal(await noteFor(asked(change)), "applies at the next check");
  for (const change of [
    ({ tick }) => (tick.pid = 8),
    // The same process id, but not the same process.
    ({ tick }) => (tick.started = ago(9)),
  ])
    assert.equal(
      await noteFor(asked(change)),
      "the running check is on older code",
    );
  // Start times agree to the second.
  assert.equal(
    await noteFor(
      asked(({ applied, tick }) => {
        applied.tick_started_utc = new Date(
          Date.parse(tick.started) + 900,
        ).toISOString();
      }),
    ),
    "3 from the next check (now 4)",
  );
  // A pause the scheduler has not read yet says so too.
  const pausing = await noteFor(({ lanes }) => {
    lanes.lanes[0].operator_pause = { reason: "r", by: "mike", at: ago(0) };
  });
  assert.equal(pausing, "applies at the next check");
  const total = await controlsPage(({ lanes }) => (lanes.total_max = 3));
  assert.match(total.html(), />3 from the next check \(now 6\)</);
  // A limit and a pause waiting on one lane read as one line.
  const both = await controlsPage(
    asked(({ lanes }) => {
      lanes.lanes[0].operator_pause = { reason: "r", by: "mike", at: ago(0) };
    }),
  );
  same(both.lane("claude").match(/<p class="oe-note">[^<]*/g), [
    '<p class="oe-note">applies at the next check (now max 4)',
  ]);
}

async function controlAvailability() {
  const features = (list) => (fixture) => {
    fixture.payload["/api/runs"].features = list;
  };
  const none = await controlsPage(features([]));
  same(controlTags(none.html()), []);
  assert.match(none.html(), /class="lane-chip /);
  assert.equal(none.stateReads(), 0);
  await none.click({ oe: "queue" });
  await none.pick({ oeMax: "claude" }, "3");
  assert.equal(Boolean(none.dialog.open), false);
  same(none.sent(), []);

  const queueOnly = await controlsPage(features(["oe_queue"]));
  assert.equal(controlTags(queueOnly.html()).length, 1);
  assert.match(queueOnly.html(), />Pause queue</);
  assert.equal(
    (queueOnly.html().match(/<li class="oe-lane /g) || []).length,
    5,
  );
  await queueOnly.click({ oe: "pause", lane: "claude" });
  await queueOnly.pick({ oeMax: "claude" }, "3");
  assert.equal(Boolean(queueOnly.dialog.open), false);
  same(queueOnly.sent(), []);

  const fixture = controlsFixture();
  const native = environment(fixture.payload, true);
  native.nativeRuns();
  await settle();
  same(controlTags(native.el("lanes-panel").innerHTML), []);
  native.click({ oe: "queue" });
  await settle();
  same(native.posts, []);

  // No snapshot: the state is asked for once, so Resume stays in reach.
  for (const missing of [{ generated_utc: null, lanes: [] }, {}]) {
    const bare = await controlsPage(({ payload }) => {
      payload["/api/lanes"] = missing;
    });
    await bare.poll();
    assert.equal(bare.stateReads(), 1);
    assert.match(bare.lane("cline-glm"), />Resume<\/button>/);
    assert.match(bare.html(), /Queue: <strong>running<\/strong>/);
    assert.match(bare.html(), /No status snapshot/);
    assert.doesNotMatch(bare.html(), />idle</);
    await bare.click({ oe: "resume", lane: "cline-glm" });
    await bare.answer("ok");
    assert.equal(bare.sent()[0].action, "lane.resume");
  }
  // Nothing answers: Resume queue is still there.
  const dark = await controlsPage(({ payload }) => {
    payload["/api/lanes"] = {};
    payload["/api/oe/state"] = {
      v: 1,
      ok: false,
      error: { code: "internal", message: "broken <b>" },
    };
  });
  assert.match(dark.html(), /Queue: <strong>unknown<\/strong>/);
  assert.match(dark.html(), />Resume queue</);
  assert.match(dark.html(), />Pause queue</);
  assert.match(dark.html(), /broken &lt;b&gt;/);

  const stale = await controlsPage(({ lanes }) => {
    lanes.generated_utc = ago(30);
  });
  assert.match(stale.html(), /stale - last updated 30m ago/);
  assert.ok(controlTags(stale.html()).length > 8);
  for (const tag of controlTags(stale.html()))
    assert.doesNotMatch(tag, / disabled/);
}

// A framing page could trick a click, so a framed page offers no control.
async function framedPage() {
  const windows = [
    { top: {}, self: {}, location: {} },
    {
      self: {},
      location: {},
      get top() {
        throw new Error("blocked");
      },
    },
  ];
  for (const window of windows) {
    const page = await controlsPage(() => {}, { window });
    same(controlTags(page.html()), []);
    assert.match(
      page.html(),
      /Open Ringside in its own tab to use the controls/,
    );
    assert.match(page.lane("claude"), /running /);
    assert.match(page.lane("cline-glm"), /paused by you: account expired/);
    for (const click of [
      { oe: "queue" },
      { oe: "pause", lane: "claude" },
      { oe: "resume", lane: "cline-glm" },
      { oe: "reset", file: "limits" },
    ])
      await page.click(click);
    await page.pick({ oeMax: "claude" }, "3");
    await page.pick({ oeMax: "" }, "3");
    assert.equal(Boolean(page.dialog.open), false);
    same(page.sent(), []);
  }
  const own = {};
  const top = await controlsPage(() => {}, {
    window: { top: own, self: own, location: {} },
  });
  assert.ok(controlTags(top.html()).length);
  assert.doesNotMatch(top.html(), /its own tab/);
}

async function controlErrors() {
  const errors = [
    {
      file: "lane-pauses.json",
      message: "lane-pauses.json is unreadable <img src=x>",
      command: "oe controls reset pauses",
    },
    {
      file: "lane-limits.json",
      message: "lane-limits.json is unreadable",
      command: "oe controls reset limits",
    },
  ];
  const page = await controlsPage(({ lanes }) => {
    lanes.controls_error = errors;
  });
  assert.match(page.html(), /lane-pauses\.json is unreadable &lt;img src=x&gt;/);
  assert.match(page.html(), /oe controls reset pauses/);
  await page.click({ oe: "reset", file: "limits" });
  same(page.sent(), [{ action: "controls.reset", args: { file: "limits" } }]);
  page.env.posts.length = 0;
  page.payload["POST /api/oe/action"] = {
    v: 1,
    ok: false,
    error: {
      code: "needs_confirm",
      message: "These lanes will become available.",
      lanes: ["claude", "cline-glm"],
    },
  };
  await page.click({ oe: "reset", file: "pauses" });
  assert.match(
    page.env.el("oe-dialog-message").textContent,
    /become available\.[\s\S]*claude, cline-glm/,
  );
  await page.answer("cancel");
  same(page.sent(), [{ action: "controls.reset", args: { file: "pauses" } }]);
  page.env.posts.length = 0;
  await page.click({ oe: "reset", file: "pauses" });
  await page.answer("ok");
  same(page.sent(), [
    { action: "controls.reset", args: { file: "pauses" } },
    { action: "controls.reset", args: { file: "pauses", confirm: true } },
  ]);

  // Every reason from the server is escaped.
  const bad = "<img src=x>";
  const hostile = await controlsPage(({ lanes }) => {
    lanes.queue_paused = { paused_at: ago(1), reason: bad };
    lanes.lanes[2].operator_pause.reason = bad;
    Object.assign(lanes.lanes[3], { park_reason: bad, paused_via: bad });
    lanes.lanes[4].engine = bad;
  });
  assert.doesNotMatch(hostile.html(), /<img/);
  assert.match(hostile.html(), /paused by you: &lt;img src=x&gt;/);
  assert.match(hostile.html(), />out of credit[^<]*: &lt;img src=x&gt;/);
}

// Stepping a closed picker would save at every key press on Windows.
async function pickerKeys() {
  const { env } = await controlsPage();
  const closed = () => false;
  const picker = { dataset: { oeMax: "claude" }, matches: closed };
  for (const key of [
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "Home",
    "End",
    "PageUp",
    "PageDown",
    "4",
    "r",
  ])
    assert.equal(env.key(picker, key), true, `${key} steps a closed picker`);
  for (const key of ["Tab", "Enter", " ", "Escape", "F5"])
    assert.equal(env.key(picker, key), false, `${key} was swallowed`);
  assert.equal(env.key(picker, "ArrowDown", { altKey: true }), false);
  assert.equal(env.key(picker, "r", { ctrlKey: true }), false);
  assert.equal(env.key(picker, "ArrowLeft", { metaKey: true }), false);
  const opened = { ...picker, matches: (s) => s === ":open" };
  assert.equal(env.key(opened, "ArrowDown"), false);
  assert.equal(env.key({ dataset: {} }, "ArrowDown"), false);
  // A browser without :open sends the page no keys from an open list.
  const older = {
    ...picker,
    matches: () => {
      throw new Error("unknown selector");
    },
  };
  assert.equal(env.key(older, "ArrowDown"), true);
}

async function lostSnapshot() {
  let skew = 0;
  class Clock extends Date {
    static now() {
      return Date.now() + skew;
    }
  }
  const page = await controlsPage(() => {}, { Date: Clock });
  const minutePoll = async () => {
    skew += 60000;
    await page.poll();
  };
  const answer = (queue) => {
    const state = structuredClone(page.state);
    state.queue = queue;
    return { v: 1, ok: true, state };
  };
  const word = () => page.html().match(/Queue: <strong>([^<]*)</)[1];
  page.payload["/api/lanes"] = { generated_utc: null, lanes: [] };
  page.payload["/api/oe/state"] = answer({ paused: true, reason: "cli" });
  await minutePoll();
  assert.equal(word(), "paused");
  page.payload["/api/oe/state"] = answer({ paused: false });
  // Each read starts a process: one that worked is good for a minute.
  const count = page.stateReads();
  await page.poll();
  await page.poll();
  assert.equal(page.stateReads(), count);
  await minutePoll();
  assert.equal(word(), "running");
  // A failed read is not repeated at every poll, and is owned up to.
  page.payload["/api/oe/state"] = {
    v: 1,
    ok: false,
    error: { code: "internal", message: "went <away>" },
  };
  await minutePoll();
  const reads = page.stateReads();
  await page.poll();
  await page.poll();
  assert.equal(page.stateReads(), reads);
  assert.match(page.html(), /not answered since: went &lt;away&gt;/);
}

async function automaticParks() {
  const parked = async (extra, pause = null) => {
    const page = await controlsPage(({ lanes }) => {
      Object.assign(lanes.lanes[3], {
        park_reason: "WHY",
        paused_until: later,
        operator_pause: pause,
        ...extra,
      });
    });
    return page.lane("cline-qwen-cloud");
  };
  for (const [kind, words] of [
    ["credit", "out of credit"],
    ["overload", "overloaded"],
    ["auth", "signed out"],
    ["retired", "model retired"],
    ["fastfail", "failing to start"],
    ["manual", "unavailable"],
    ["constructor", "unavailable"],
  ])
    assert.match(
      await parked({ park_kind: kind }),
      new RegExp(`>${words} until [A-Z][a-z]{2} \\d+, \\d\\d:\\d\\d: WHY<`),
      kind,
    );
  const forever = "2099-01-01T00:00:00Z";
  assert.match(
    await parked({ park_kind: "credit", paused_until: forever }),
    />out of credit: WHY</,
  );
  const pause = { reason: "mine", by: "mike", at: ago(1) };
  const both = await parked({ park_kind: "credit" }, pause);
  assert.match(both, />paused by you: mine</);
  assert.match(both, />out of credit until [^<]*: WHY</);
  assert.match(
    await parked({ park_kind: "manual" }, pause),
    />unavailable until [^<]*: WHY</,
  );
  // The pause itself also reads as held by hand until 2099: say it once.
  for (const park_reason of [null, "mine"]) {
    const own = await parked(
      { park_kind: "manual", paused_until: forever, park_reason },
      pause,
    );
    assert.doesNotMatch(own, /unavailable/);
  }
}

async function schedulerState() {
  const holding = await controlsPage(({ applied }) => {
    applied.hold = "cannot read <lanes>";
  });
  assert.match(holding.html(), /Queue: <strong>holding new work<\/strong>/);
  assert.match(
    holding.html(),
    /Open Engine is holding new work: cannot read &lt;lanes&gt;/,
  );
  const paused = await controlsPage(({ applied, lanes }) => {
    applied.hold = "why";
    lanes.queue_paused = { paused_at: ago(1), reason: "r" };
  });
  assert.match(paused.html(), /Queue: <strong>paused<\/strong>/);
  assert.match(paused.html(), /holding new work: why/);

  // A live check that did not write the file is not using what it says.
  const notes = (page, name) =>
    page.lane(name).match(/<p class="oe-note">[^<]*/g) || [];
  for (const [started, expected] of [
    [ago(10), "the running check is on older code"],
    [ago(1), "applies at the next check"],
  ]) {
    const other = await controlsPage(({ tick }) =>
      Object.assign(tick, { pid: 999, started }),
    );
    for (const name of ["claude", "cline-glm"])
      same(notes(other, name), [`<p class="oe-note">${expected}`]);
  }

  const stuck = await controlsPage(({ lanes }) => {
    Object.assign(lanes.lanes[0], {
      state: "stuck",
      active: "stuck",
      active_minutes: 90,
      operator_pause: { reason: "", by: "m", at: ago(1) },
    });
  });
  assert.match(stuck.lane("claude"), /^state-stuck"/);
  assert.match(
    stuck.lane("claude"),
    />paused - stuck <a[^>]*>#6500<\/a> #6510 for 90m</,
  );

  const odd = await controlsPage(({ applied }) => (applied.paused = {}));
  assert.equal((odd.html().match(/<li class="oe-lane /g) || []).length, 5);
}

// Open Engine can drop a lane and still list it, with no limit.
async function droppedLanes() {
  const pause = { reason: "", by: "mike", at: ago(1) };
  const page = await controlsPage(({ lanes, state }) => {
    for (const [name, extra] of [
      ["gone-idle", {}],
      ["gone-parked", { state: "paused", park_kind: "retired" }],
      ["gone-busy", { state: "running", active: "running" }],
      ["gone-paused", { state: "paused", operator_pause: pause }],
    ]) {
      lanes.lanes.push({
        engine: name,
        state: "idle",
        active: null,
        tickets: [],
        max: null,
        operator_pause: null,
        park_kind: null,
        ...extra,
      });
      state.lanes.push({ lane: name, max: null, pause: null, park: null });
    }
  });
  assert.doesNotMatch(page.html(), /gone-idle|gone-parked/);
  same(controlTags(page.lane("gone-busy")), []);
  assert.match(page.lane("gone-busy"), /running /);
  assert.equal(controlTags(page.lane("gone-paused")).length, 1);
  assert.match(page.lane("gone-paused"), />Resume<\/button>/);
}

async function resumeQuestions() {
  const message = (page) => page.env.el("oe-dialog-message").textContent;
  const withQueue = (queue) =>
    controlsPage(({ lanes }) => (lanes.queue_paused = queue));
  const read = (page, change) => {
    const state = structuredClone(page.state);
    change(state);
    page.payload["/api/oe/state"] = { v: 1, ok: true, state };
  };
  const queueAt = ago(5);
  // Counts how often the Cancel button is given the focus.
  const cancelFocus = (page) => {
    const count = { n: 0 };
    page.env.el("oe-dialog-cancel").focus = () => count.n++;
    return count;
  };

  // A queue with a reason is asked about, and Cancel or Escape send nothing.
  const tea = await withQueue({ paused_at: queueAt, reason: "tea" });
  await tea.click({ oe: "queue", want: "resume" });
  assert.match(message(tea), /It was paused: tea/);
  assert.equal(tea.env.el("oe-reason-row").hidden, true);
  await tea.answer("cancel");
  same(tea.sent(), []);
  await tea.click({ oe: "queue", want: "resume" });
  await tea.answer("ok");
  same(tea.sent(), [{ action: "queue.resume", args: {} }]);
  // The read after OK is a fresh one; the first may be a cached one.
  same(tea.env.reads, ["", "1"]);

  // A corrupt flag, or nothing read at all: ask, and say so.
  const corrupt = await withQueue({ corrupt: true });
  await corrupt.click({ oe: "queue", want: "resume" });
  assert.match(message(corrupt), /could not be read/);
  same(corrupt.sent(), []);
  await corrupt.answer("ok");
  same(corrupt.sent(), [{ action: "queue.resume", args: {} }]);
  for (const answer of [
    { v: 1, ok: false, error: { code: "internal", message: "broken <b>" } },
    held().promise,
  ]) {
    const dark = await controlsPage(({ payload }) => {
      payload["/api/lanes"] = {};
      payload["/api/oe/state"] = answer;
    });
    await dark.click({ oe: "queue", want: "resume" });
    assert.match(message(dark), /could not be read/);
    await dark.answer("ok");
    dark.env.expire();
    await settle();
    // The question already said so: Open Engine decides, not a second refusal.
    assert.equal(Boolean(dark.dialog.open), false, "asked again");
    same(dark.sent(), [{ action: "queue.resume", args: {} }]);
  }

  // A reason was shown and now it cannot be read: ask once more, saying so.
  const failure = { v: 1, ok: false, error: { code: "internal", message: "x" } };
  for (const change of [
    (page) => read(page, (s) => (s.queue = { paused: true, corrupt: true })),
    (page) => read(page, (s) => delete s.queue),
    (page) => (page.payload["/api/oe/state"] = failure),
  ]) {
    for (const reason of ["tea", ""]) {
      const page = await withQueue({ paused_at: queueAt, reason });
      change(page);
      await page.click({ oe: "queue", want: "resume" });
      if (reason) await page.answer("ok");
      same(page.sent(), []);
      assert.equal(page.dialog.open, true);
      assert.match(message(page), /could not be read/);
      assert.doesNotMatch(page.html(), /not paused/);
      await page.answer("ok");
      same(page.sent(), [{ action: "queue.resume", args: {} }]);
    }
  }

  // Open Engine cannot tell whether the lane is paused: it gets the resume and
  // its own answer is shown.
  for (const reason of ["tea", ""])
    for (const change of [
      (s) => (s.lanes = []),
      (s) => {
        s.lanes[2].pause = null;
        s.errors = [{ file: "lane-pauses.json", message: "nothing new starts" }];
      },
    ]) {
      const page = await controlsPage(
        ({ lanes }) => (lanes.lanes[2].operator_pause.reason = reason),
      );
      read(page, change);
      page.payload["POST /api/oe/action"] = {
        v: 1,
        ok: false,
        error: { code: "damaged_file", message: "Open Engine says why" },
      };
      await page.click({ oe: "resume", lane: "cline-glm" });
      if (reason) await page.answer("ok");
      assert.equal(Boolean(page.dialog.open), false, "asked again");
      same(page.sent(), [{ action: "lane.resume", args: { lane: "cline-glm" } }]);
      assert.match(page.lane("cline-glm"), />Open Engine says why</);
    }
  // A read that failed is no such answer: the lane is asked about once more.
  const failed = await controlsPage();
  failed.payload["/api/oe/state"] = failure;
  await failed.click({ oe: "resume", lane: "cline-glm" });
  await failed.answer("ok");
  same(failed.sent(), []);
  assert.match(message(failed), /could not be read/);
  await failed.answer("ok");
  same(failed.sent(), [{ action: "lane.resume", args: { lane: "cline-glm" } }]);
  // Damaged limits say nothing about a pause.
  const lifted = await controlsPage();
  read(lifted, (s) => {
    s.lanes[2].pause = null;
    s.errors = [{ file: "lane-limits.json", message: "m" }];
  });
  await lifted.click({ oe: "resume", lane: "cline-glm" });
  await lifted.answer("ok");
  same(lifted.sent(), []);

  // A pause shown without a reason is read again before it is lifted.
  const silent = () => withQueue({ paused_at: queueAt, reason: "" });
  const later = await silent();
  read(later, (s) => (s.queue.at = ago(1)));
  await later.click({ oe: "queue", want: "resume" });
  same(later.env.reads, ["", "1"]);
  assert.equal(Boolean(later.dialog.open), false);
  same(later.sent(), [{ action: "queue.resume", args: {} }]);
  const reasoned = await silent();
  read(reasoned, (s) => Object.assign(s.queue, { at: ago(1), reason: "disk" }));
  const late = cancelFocus(reasoned);
  await reasoned.click({ oe: "queue", want: "resume" });
  // It opens some time after the click: typing must not answer it.
  assert.equal(late.n, 1);
  same(reasoned.sent(), []);
  assert.match(message(reasoned), /It was paused: disk/);
  await reasoned.answer("ok");
  same(reasoned.sent(), [{ action: "queue.resume", args: {} }]);

  // Another pause than the one shown is asked about again.
  const other = await withQueue({ paused_at: queueAt, reason: "tea" });
  read(other, (s) => Object.assign(s.queue, { at: ago(1), reason: "disk" }));
  const second = cancelFocus(other);
  await other.click({ oe: "queue", want: "resume" });
  assert.equal(second.n, 0);
  await other.answer("ok");
  assert.equal(second.n, 1);
  same(other.sent(), []);
  assert.match(message(other), /It was paused: disk/);
  await other.answer("ok");
  same(other.sent(), [{ action: "queue.resume", args: {} }]);

  // So is one whose reason can be read by now.
  const legible = await withQueue({ corrupt: true });
  read(legible, (s) => (s.queue = { paused: true, at: ago(1), reason: "disk" }));
  await legible.click({ oe: "queue", want: "resume" });
  await legible.answer("ok");
  same(legible.sent(), []);
  assert.match(message(legible), /It was paused: disk/);

  // The time tells pauses apart: the two texts can differ over a path. Without
  // a time on one side the text has to do.
  for (const [shownAt, readAt, reason, asks] of [
    [queueAt, queueAt, "see run.log", 1],
    [null, queueAt, "see run.log", 2],
    [queueAt, null, "see run.log", 2],
    [null, queueAt, "see x/run.log", 1],
  ]) {
    const page = await withQueue({ paused_at: shownAt, reason: "see x/run.log" });
    read(page, (s) => Object.assign(s.queue, { at: readAt, reason }));
    await page.click({ oe: "queue", want: "resume" });
    await page.answer("ok");
    assert.equal(page.sent().length, asks === 1 ? 1 : 0, `${shownAt} ${readAt}`);
    assert.equal(Boolean(page.dialog.open), asks === 2);
  }

  // So is the same reason given at another time, on a lane.
  const again = await controlsPage();
  const at = ago(1);
  read(again, (s) => (s.lanes[2].pause.at = at));
  await again.click({ oe: "resume", lane: "cline-glm" });
  await again.answer("ok");
  same(again.sent(), []);
  assert.match(message(again), /account expired/);
  await again.answer();
  same(again.sent(), []);

  // Already gone: say so and send nothing.
  const gone = await controlsPage();
  read(gone, (s) => (s.lanes[2].pause = null));
  let focused = 0;
  gone.env.el("lanes-panel").querySelectorAll = () => [
    { dataset: { focus: "oe:pause:cline-glm" }, focus: () => focused++ },
  ];
  await gone.click({ oe: "resume", lane: "cline-glm" });
  await gone.answer("ok");
  assert.equal(focused, 1);
  same(gone.sent(), []);
  assert.equal(Boolean(gone.dialog.open), false, "asked again");
  assert.match(gone.lane("cline-glm"), />It is not paused, so nothing was sent\.</);
  assert.match(gone.lane("cline-glm"), />Pause<\/button>/);

  // While the read is out the row says so and nothing can be pressed.
  const slow = await controlsPage();
  const reply = held();
  slow.payload["/api/oe/state"] = reply.promise;
  await slow.click({ oe: "resume", lane: "cline-glm" });
  await slow.answer("ok");
  assert.match(slow.lane("cline-glm"), /class="oe-note done"[^>]*>Reading the pause again/);
  for (const tag of controlTags(slow.html())) assert.match(tag, / disabled/);
  reply.release({ v: 1, ok: true, state: structuredClone(slow.state) });
  await settle();
  same(slow.sent(), [{ action: "lane.resume", args: { lane: "cline-glm" } }]);
}

async function damagedFiles() {
  const entry = (file, extra) => ({
    file: `lane-${file}.json`,
    message: "m",
    command: `oe controls reset ${file}`,
    ...extra,
  });
  const word = (page) => page.html().match(/Queue: <strong>([^<]*)</)[1];
  const unread = await controlsPage(
    ({ applied }) => (applied.pauses_unreadable = true),
  );
  assert.equal(word(unread), "holding new work");
  assert.match(
    unread.html(),
    />Open Engine is holding new work: the paused lanes file could not be read at the last check</,
  );
  assert.match(unread.lane("claude-opus"), /^state-paused"/);
  assert.match(unread.lane("claude-opus"), />holding new work</);
  assert.match(unread.lane("claude"), />running /);

  // The state answer says so before any check has written it down.
  const reported = await controlsPage(({ payload, state }) => {
    const now = structuredClone(state);
    now.errors = [entry("pauses")];
    payload["/api/oe/state"] = { v: 1, ok: true, state: now };
  });
  assert.equal(word(reported), "holding new work");
  assert.match(reported.html(), /: the paused lanes file cannot be read</);
  assert.match(reported.lane("claude-opus"), />holding new work</);

  // Damaged limits do not stop work.
  const limits = await controlsPage(({ applied, lanes }) => {
    applied.limits_unreadable = true;
    lanes.controls_error = [entry("limits")];
  });
  assert.equal(word(limits), "running");
  assert.match(limits.lane("claude-opus"), />idle</);

  // No command: nothing to reset. Only a file said to read fine is no hold.
  for (const [message, expected] of [
    ["a hold over lane-pauses.json, which reads fine now", "running"],
    ["lane-pauses.json cannot be read: a part is missing", "holding new work"],
  ]) {
    const page = await controlsPage(
      ({ lanes }) =>
        (lanes.controls_error = [entry("pauses", { command: "", message })]),
    );
    assert.equal(word(page), expected);
    assert.doesNotMatch(page.html(), /data-oe="reset"/);
  }
  const older = await controlsPage(
    ({ lanes }) =>
      (lanes.controls_error = [entry("pauses", { command: undefined })]),
  );
  assert.match(older.html(), /data-oe="reset"/);
}

async function actionEdges() {
  const reply = held();
  const page = await controlsPage(({ payload }) => {
    payload["POST /api/oe/action"] = reply.promise;
  });
  await page.pick({ oeMax: "claude" }, "3");
  assert.equal(page.env.timeouts.at(-1).ms, 30000);
  page.env.expire();
  await settle();
  assert.match(page.lane("claude"), />The connection dropped/);

  page.payload["POST /api/oe/action"] = {
    v: 1,
    ok: true,
    message: "<img src=x>",
    state: page.state,
  };
  await page.pick({ oeMax: "claude" }, "3");
  assert.doesNotMatch(page.html(), /<img/);
  assert.match(page.lane("claude"), />&lt;img src=x&gt;</);

  await page.click({ oe: "pause", lane: "claude" });
  assert.equal(page.env.el("oe-reason-row").hidden, false);
  await page.answer("ok");
  // Escape after an OK is not another OK.
  await page.click({ oe: "pause", lane: "claude" });
  const count = page.sent().length;
  await page.answer();
  assert.equal(page.sent().length, count);
}

// The banner names the command only where there is no button for it.
async function queueBanner() {
  const banner = (html) =>
    html.match(/class="queue-paused-banner[^>]*>([^<]*)</)[1];
  for (const [queue, ends] of [
    [{ paused_at: ago(1), reason: "tea" }, / · tea$/],
    [{ corrupt: true }, /flag unreadable$/],
  ]) {
    const paused = (fixture) => (fixture.lanes.queue_paused = queue);
    const own = await controlsPage(paused);
    assert.match(banner(own.html()), ends);
    const framed = await controlsPage(paused, {
      window: { top: {}, self: {}, location: {} },
    });
    assert.match(banner(framed.html()), /oe resume/);
  }
}

async function lostAnswers() {
  const enabled = (page) => {
    const tags = controlTags(page.lane("claude"));
    return tags.map((tag) => `${tag.split(" ")[0]}${/ disabled/.test(tag)}`);
  };
  // A state read that never answers does not hold the controls.
  const reply = held();
  const hung = await controlsPage();
  hung.payload["POST /api/oe/action"] = new Error("reset");
  hung.payload["/api/oe/state"] = reply.promise;
  await hung.pick({ oeMax: "claude" }, "3");
  same(enabled(hung), ["<selecttrue", "<buttontrue"]);
  hung.env.expire();
  await settle();
  same(enabled(hung), ["<selecttrue", "<buttonfalse"]);

  // A busy re-read gets one quick retry, and the pickers stay, disabled.
  const busyAnswer = {
    v: 1,
    ok: false,
    error: { code: "busy", message: "busy" },
  };
  for (const second of ["ok", "busy"]) {
    const page = await controlsPage();
    const after = structuredClone(page.state);
    after.lanes[0].max = 7;
    page.payload["POST /api/oe/action"] = {
      v: 1,
      ok: false,
      error: { code: "unknown_result", message: "no idea" },
    };
    page.payload["/api/oe/state"] = busyAnswer;
    await page.pick({ oeMax: "claude" }, "7");
    assert.equal(page.stateReads(), 2);
    same(enabled(page), ["<selecttrue", "<buttontrue"]);
    if (second === "ok")
      page.payload["/api/oe/state"] = { v: 1, ok: true, state: after };
    await page.env.wait(2000);
    assert.equal(page.stateReads(), 3);
    await page.poll();
    assert.equal(page.stateReads(), 3);
    same(enabled(page), [
      second === "ok" ? "<selectfalse" : "<selecttrue",
      "<buttonfalse",
    ]);
    if (second === "ok")
      assert.match(page.lane("claude"), /<option value="7" selected>7</);
  }

  const internal = await controlsPage(({ payload }) => {
    payload["POST /api/oe/action"] = {
      v: 1,
      ok: false,
      error: { code: "internal", message: "no readable answer" },
    };
  });
  await internal.pick({ oeMax: "claude" }, "3");
  assert.equal(internal.stateReads(), 2);
  assert.match(
    internal.lane("claude"),
    />no readable answer - the result is unknown</,
  );
}

async function resetsAndNotes() {
  const broken = {
    file: "lane-pauses.json",
    message: "unreadable",
    command: "oe controls reset pauses",
  };
  const page = await controlsPage(
    ({ lanes }) => (lanes.controls_error = [broken]),
  );
  let focused = 0;
  page.env.el("oe-dialog-cancel").focus = () => focused++;
  const fixed = structuredClone(page.state);
  fixed.errors = [];
  page.payload["POST /api/oe/action"] = {
    v: 1,
    ok: false,
    error: { code: "needs_confirm", message: "m", lanes: "claude" },
  };
  await page.click({ oe: "reset", file: "pauses" });
  assert.match(page.env.el("oe-dialog-message").textContent, /Lanes: claude$/);
  assert.equal(focused, 1, "Cancel is not focused");
  page.payload["POST /api/oe/action"] = {
    v: 1,
    ok: true,
    message: "pauses reset",
    state: fixed,
  };
  await page.answer("ok");
  assert.doesNotMatch(page.html(), /oe-error/);
  assert.match(page.html(), /class="oe-note done"[^>]*>pauses reset</);
  // Other dialogs keep their usual focus.
  await page.click({ oe: "pause", lane: "claude" });
  assert.equal(focused, 1);
  await page.answer("cancel");

  // An error goes away when the same control next succeeds.
  page.payload["POST /api/oe/action"] = {
    v: 1,
    ok: false,
    error: { code: "busy", message: "try later" },
  };
  await page.pick({ oeMax: "claude" }, "3");
  assert.match(page.lane("claude"), />try later</);
  page.payload["POST /api/oe/action"] = { v: 1, ok: true, state: fixed };
  await page.pick({ oeMax: "claude" }, "3");
  assert.doesNotMatch(page.html(), /try later/);
}

(async () => {
  dashboardArtifactFrame();
  stylesheet();
  await healthPanel();
  await laneStrip();
  await controlRows();
  await controlActions();
  await controlFeedback();
  await lateAnswers();
  await appliedNotes();
  await controlAvailability();
  await framedPage();
  await controlErrors();
  await pickerKeys();
  await lostSnapshot();
  await droppedLanes();
  await queueBanner();
  await resumeQuestions();
  await damagedFiles();
  await actionEdges();
  await automaticParks();
  await schedulerState();
  await lostAnswers();
  await resetsAndNotes();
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
    "PASS: lane controls, activity trail, ticket numbers, retry evidence, escaping, task search, raw logs, model filtering, dead workers, saved versions, reconnect, native compact/expand, empty states",
  );
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
