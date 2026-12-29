// mini-mlop web UI. No framework, no build step: this file is what the browser runs.
import { initAgent, agentSettings } from "./agent.js";
import { LineChart, HeatChart, drawHistogram, fmt, fmtStep, fmtDuration, fmtUnit } from "./chart.js";
import * as loading from "./loading.js";

const root = document.getElementById("view");
let view = root;  // each navigation renders into its own mount, attached when ready
const crumbs = document.getElementById("crumbs");
const SERIES = ["--s1", "--s2", "--s3", "--s4", "--s5", "--s6", "--s7", "--s8"];
const MAX_COMPARE = SERIES.length;
const POLL_MS = 5000;

// -- tiny DOM helper: strings always become text nodes, never markup --------
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "onclick" || k === "onsubmit") el.addEventListener(k.slice(2), busyWhileRunning(v));
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k === "style") el.style.cssText = v;
    else if (k in el && typeof v !== "string") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid == null || kid === false) continue;
    el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

// A click or submit handler that returns a promise is an action that talks to
// the server: its button is disabled and the title shows the loading sweep
// until it settles.
function busyWhileRunning(fn) {
  return (e) => {
    const result = fn(e);
    if (!result || typeof result.then !== "function") return result;
    const button = e.type === "submit" ? e.submitter : e.currentTarget;
    const isButton = button instanceof HTMLButtonElement;
    if (isButton) { button.disabled = true; button.setAttribute("aria-busy", "true"); }
    loading.begin();
    return result.finally(() => {
      loading.end();
      if (isButton) { button.disabled = false; button.removeAttribute("aria-busy"); }
    });
  };
}

// replaceChildren, minus the footgun of null turning into the text "null"
function put(el, ...kids) {
  el.replaceChildren(...kids.flat(Infinity).filter((k) => k != null && k !== false));
}

// Live views redraw every few seconds, and the reader is in the middle of
// using them: scrolled into a table, hovering a cell, holding a slider. So
// polls never rebuild what is already on screen. Instead, a view is a set of
// parts that are made once and then updated in place.
//
// reconcile keeps `parent`'s children in step with `items`, one part per key.
// `make(item)` returns {el, update?(item), destroy?()}; update also runs right
// after make, so each part has a single drawing path. Parts whose key stays
// are updated, not replaced; new keys are made, gone keys destroyed, and an
// element is only moved when it is out of order.
function reconcile(parent, items, key, make) {
  const before = parent._parts || new Map();
  const after = new Map();
  for (const item of items) {
    const k = key(item);
    if (after.has(k)) continue;
    const part = before.get(k) || make(item);
    if (part.update) part.update(item);
    after.set(k, part);
  }
  for (const [k, part] of before) {
    if (after.has(k)) continue;
    part.el.remove();
    if (part.destroy) part.destroy();
  }
  let at = parent.firstChild;
  for (const part of after.values()) {
    if (part.el === at) at = at.nextSibling;
    else parent.insertBefore(part.el, at);
  }
  parent._parts = after;
}

// Writes only when the text changed, so an unchanged poll leaves text
// selections and the DOM alone.
function setText(el, text) {
  if (el.textContent !== text) el.textContent = text;
}

function icon(d) {
  const NS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(NS, "svg");
  const path = document.createElementNS(NS, "path");
  for (const [k, v] of Object.entries({ viewBox: "0 0 16 16", width: "14", height: "14", "aria-hidden": "true" })) svg.setAttribute(k, v);
  for (const [k, v] of Object.entries({ d, fill: "none", stroke: "currentColor", "stroke-width": "1.5",
    "stroke-linecap": "round", "stroke-linejoin": "round" })) path.setAttribute(k, v);
  svg.append(path);
  return svg;
}

// -- API ---------------------------------------------------------------------
class Unauthorized extends Error {}

// Answers the server sent inside the page, by the address they answer (see
// bootstrap in app.py): the first view finds its data already here. Each is
// used once, and what the view did not ask for is dropped before it is stale.
const boot = (() => {
  try { return JSON.parse(document.getElementById("boot").textContent) || {}; } catch { return {}; }
})();
setTimeout(() => { for (const k of Object.keys(boot)) delete boot[k]; }, 15000);

async function api(path, opts = {}) {
  if (!opts.method && Object.hasOwn(boot, path)) {
    const data = boot[path];
    delete boot[path];
    return data;
  }
  if (opts.method) kept.clear();  // something changed; do not trust old answers
  const res = await fetch(path, {
    method: opts.method || "GET",
    headers: opts.body ? { "Content-Type": "application/json" } : undefined,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
    credentials: "same-origin",
  });
  if (res.status === 401 && !opts.login) throw new Unauthorized();
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `request failed (${res.status})`);
  return data;
}

// -- what the browser already holds -------------------------------------------
// Going back to a page should not wait on the network. Three things are kept
// for the life of the tab:
//  - kept: the last answer to a view's own request (a run, a project's
//    runs). A view draws from it at once, then updates from a fresh one.
//  - kept, for finished runs: answers that can no longer change (a table's
//    steps, a log), reused as they are.
//  - seriesHeld: chart data, by run, axis and resolution. Drawn at once; fetched
//    again only if the run is live or has moved on since.
// "Moved on" is judged by a stamp of the run's status and last heartbeat: a
// finished run that is resumed gets a new one, and its old answers lapse.
const kept = new Map();
const seriesHeld = new Map();
const KEEP = 150, KEEP_SERIES = 3000;

function keep(map, key, value, max) {
  map.delete(key);
  map.set(key, value);
  if (map.size > max) map.delete(map.keys().next().value);  // oldest first
  return value;
}

const fresh = async (path) => keep(kept, path, await api(path), KEEP);

// null while the run is live: nothing about it is settled yet.
const stampOf = (run) => (run.status === "RUNNING" ? null : `${run.status}:${run.heartbeat_at}:${run.finished_at}`);

// An answer about `run` that cannot change once the run has finished.
async function settled(path, run) {
  const stamp = stampOf(run), key = `${path}#${stamp}`;
  if (stamp && kept.has(key)) return kept.get(key);
  const data = await api(path);
  return stamp ? keep(kept, key, data, KEEP) : data;
}

// Drop everything cached in memory for one run (after a rewind or resync).
function dropRunCache(runId) {
  const prefix = `${runId}|`;
  for (const k of seriesHeld.keys()) if (k.startsWith(prefix)) seriesHeld.delete(k);
  const apiPrefix = `/api/runs/${runId}`;
  const matches = (k) =>
    k === apiPrefix || k.startsWith(`${apiPrefix}/`) || k.startsWith(`${apiPrefix}?`) || k.startsWith(`${apiPrefix}#`);
  for (const k of kept.keys()) if (matches(k)) kept.delete(k);
  for (const k of Object.keys(boot)) if (matches(k)) delete boot[k];
}

// One run's chart series at one axis and resolution. held() is what is here
// now (and whether it is still current); read() asks the server, batched.
function seriesReader(runId, axis, points) {
  const key = (name) => `${runId}|${axis}|${points}|${name}`;
  const many = batched((names) =>
    api(`/api/runs/${runId}/metrics?${q([...names.map((n) => ["name", n]), ["points", points], ["x", axis]])}`));
  return {
    // current: the run is finished and has not moved on since this was read.
    // recent: read moments ago (it came with the page, say); a view that is
    // about to sync with its live stream need not ask again.
    held(name, run) {
      const entry = seriesHeld.get(key(name));
      return entry && {
        s: entry.s,
        current: !entry.reread && entry.stamp != null && entry.stamp === stampOf(run),
        recent: !entry.reread && Date.now() - entry.at < 5000,
      };
    },
    // Appending stopped being a faithful picture of this series: read it again.
    stale: (name) => !!(seriesHeld.get(key(name)) || {}).reread,
    async read(name, run) {
      const stamp = stampOf(run);
      const s = (await many(name)) || { x: [], y: [] };
      keep(seriesHeld, key(name), { s, stamp, at: Date.now(), added: 0 }, KEEP_SERIES);
      return s;
    },
    // Points pushed by the server as they were logged: rows of
    // [step, time, value]. Returns the series, or null if it is not held (it
    // will be read whole when its card is first seen). `reread` is set when
    // appending is no longer a faithful picture: points arrived out of order,
    // or so many were added to a downsampled series that it should be
    // bucketed afresh.
    append(name, rows) {
      const entry = seriesHeld.get(key(name));
      if (!entry) return null;
      const s = entry.s, col = axis === "time" ? 1 : 0;
      for (const row of rows) {
        const x = row[col], v = row[2], n = s.x.length;
        if (n && x < s.x[n - 1]) { entry.reread = true; continue; }
        if (n && x === s.x[n - 1]) {
          if (s.min) entry.reread = true; else s.y[n - 1] = v;  // a step logged again replaces itself
          continue;
        }
        s.x.push(x);
        s.y.push(v);
        if (s.min) { s.min.push(v); s.max.push(v); }
        s.count = (s.count || 0) + 1;
        entry.added++;
      }
      if (entry.added > points) entry.reread = true;
      entry.stamp = null;
      entry.at = Date.now();
      return { s, reread: !!entry.reread };
    },
  };
}

for (const seed of boot["#series"] || []) {
  for (const [name, s] of Object.entries(seed.data)) {
    seriesHeld.set(`${seed.run}|${seed.axis}|${seed.points}|${name}`,
      { s, stamp: stampOf(seed.of), at: Date.now(), added: 0 });
  }
}
delete boot["#series"];

// Who is signed in: {auth, key, access: "read" | "write" | "admin", project}.
// The request itself is cached, so every caller shares one fetch.
let session = null;
const who = () => (session ??= api("/api/me").catch((e) => { session = null; throw e; }));

const q = (params) =>
  params.map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`).join("&");

// -- lifecycle: each view registers cleanup and polling ----------------------
let cleanups = [];
let generation = 0;

function onLeave(fn) {
  cleanups.push(fn);
}

// `now` runs fn right away as well: for a view drawn from a kept answer,
// which should catch up without waiting out the first interval.
function poll(fn, { ms = POLL_MS, now = false } = {}) {
  const id = setInterval(() => {
    if (!document.hidden) fn().catch(handleError);
  }, ms);
  onLeave(() => clearInterval(id));
  if (now) fn().catch(handleError);
}

// -- live updates --------------------------------------------------------------
// A view of something that can change opens one long-lived request and the
// server writes to it as runs log (see live.py): `event` gets each message.
// `sync` brings the whole view up to date by asking, and runs
//  - when the stream opens, to cover what happened before it did,
//  - when the tab is looked at again (the stream is closed while hidden),
//  - every RESYNC_MS as a backstop, and
//  - every POLL_MS for as long as the stream is down, which is how the page
//    worked before there was one: a proxy that will not carry the stream
//    costs promptness, nothing else.
// `tick` runs every POLL_MS without asking anything (clocks on the page).
const RESYNC_MS = 30000;

function watch(query, { event, sync, tick, onResync }) {
  let source = null, synced = 0;
  const resync = () => { synced = Date.now(); sync().catch(handleError); };
  const open = () => {
    if (source || document.hidden) return;
    source = new EventSource(`/api/events?${query}`);
    source.onopen = resync;
    source.onmessage = (m) => {
      const ev = JSON.parse(m.data);
      if (ev.type === "resync") {
        if (onResync) { synced = Date.now(); onResync(ev); }
        else resync();
      } else event(ev);
    };
  };
  const close = () => { if (source) source.close(); source = null; };
  const seen = () => (document.hidden ? close() : open());
  document.addEventListener("visibilitychange", seen);
  const id = setInterval(() => {
    if (document.hidden) return;
    const up = source && source.readyState === EventSource.OPEN;
    if (!up || Date.now() - synced >= RESYNC_MS) resync();
    else if (tick) tick();
  }, POLL_MS);
  onLeave(() => { close(); clearInterval(id); document.removeEventListener("visibilitychange", seen); });
  open();
}

// Runs `fn` now, or once more after the run in flight: a burst of notices
// becomes at most one request in the air and one queued.
function coalesced(fn) {
  let busy = false, again = false;
  const go = async () => {
    if (busy) { again = true; return; }
    busy = true;
    try { await fn(); } finally {
      busy = false;
      if (again) { again = false; go().catch(handleError); }
    }
  };
  return () => go().catch(handleError);
}

function handleError(e) {
  if (e instanceof Unauthorized) return showLogin();
  console.error(e);
}

function setCrumbs(...parts) {
  put(crumbs);
  for (const [text, href] of parts) {
    crumbs.append(h("span", { class: "sep" }, "/"), href ? h("a", { href }, text) : h("span", {}, text));
  }
  document.title = parts.length ? `${parts[parts.length - 1][0]} · mini-mlop` : "mini-mlop";
}

// -- formatting --------------------------------------------------------------
function ago(ms) {
  const s = Math.max(0, (Date.now() - ms) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  if (s < 86400 * 30) return `${Math.floor(s / 86400)}d ago`;
  return new Date(ms).toLocaleDateString();
}

function runDuration(run) {
  const end = run.finished_at || (run.status === "RUNNING" ? Date.now() : run.heartbeat_at);
  return fmtDuration(Math.max(0, end - run.created_at));
}

function bytes(n) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) (n /= 1024), i++;
  return `${n < 10 && i ? n.toFixed(1) : Math.round(n)} ${units[i]}`;
}

const STATUS_TEXT = {
  RUNNING: "Running", COMPLETED: "Completed", FAILED: "Failed",
  TERMINATED: "Interrupted", CANCELLED: "Stopped",
};

function statusBadge(run) {
  const label = document.createTextNode("");
  const el = h("span", {}, h("i"), label);
  const update = (run) => {
    const cls = `status ${run.status}`;
    if (el.className !== cls) el.className = cls;
    const text = run.stalled ? "Stalled" : STATUS_TEXT[run.status] || run.status;
    if (label.data !== text) label.data = text;
  };
  update(run);
  return { el, update };
}

function groupOf(name) {
  const i = name.indexOf("/");
  return i > 0 ? name.slice(0, i) : "";
}

function byGroup(names) {
  const groups = new Map();
  for (const n of names) {
    const g = groupOf(n);
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push(n);
  }
  return [...groups.entries()].sort((a, b) => a[0].localeCompare(b[0]));
}

// System metrics arrive as raw byte counts and percentages; say so.
function unitOf(name) {
  if (groupOf(name) !== "sys") return null;
  if (/\.(percentage|pct)(\.|$)/.test(name)) return "percent";
  if (/\/(memory|mem|disk|network|net)\.|\.(memory|mem)\.used$/.test(name)) return "bytes";
  return null;
}

// Hardware comes in numbered sets: twenty cores, four GPUs of one model. A
// series named with a numbered part ("sys/cpu.percentage.7") belongs with its
// siblings on one card, named without the number.
function familyOf(name) {
  const parts = name.split(".");
  for (let i = parts.length - 1; i > 0; i--) {
    if (/^\d+$/.test(parts[i])) {
      return { family: [...parts.slice(0, i), ...parts.slice(i + 1)].join("."), member: +parts[i] };
    }
  }
  return null;
}

// Folds each numbered set among `series` into one entry with `members`, in
// the place of its first member. A lone numbered series stays as it is.
function inFamilies(series) {
  const taken = new Set(series.map((s) => s.name)), sets = new Map();
  for (const s of series) {
    const f = familyOf(s.name);
    if (!f || taken.has(f.family)) continue;
    if (!sets.has(f.family)) sets.set(f.family, []);
    sets.get(f.family).push({ name: s.name, n: f.member });
  }
  const out = [], done = new Set();
  for (const s of series) {
    const f = familyOf(s.name), members = f && sets.get(f.family);
    if (!members || members.length < 2) { out.push(s); continue; }
    if (done.has(f.family)) continue;
    done.add(f.family);
    members.sort((a, b) => a.n - b.n);
    out.push({ kind: s.kind, name: f.family, members, key: `${f.family}#${members.map((m) => m.n)}` });
  }
  return out;
}

// Up to this many of a set are drawn as lines of their own, each in a colour;
// beyond it nobody can tell twenty colours apart, so the card shows the
// average over hairlines of every member.
const TELL_APART = 4;

// What a set's members did together, point by point: their average, and the
// highest and lowest of them with which member that was.
function together(list, members) {
  const base = list.reduce((a, b) => (b.x.length > a.x.length ? b : a));
  const n = base.x.length;
  const avg = new Array(n), hi = new Array(n), lo = new Array(n), hiAt = new Array(n), loAt = new Array(n);
  const at = (s, x) => {  // index of the point of s nearest x
    let a = 0, b = s.x.length - 1;
    while (b - a > 1) { const m = (a + b) >> 1; if (s.x[m] < x) a = m; else b = m; }
    return Math.abs(s.x[a] - x) <= Math.abs(s.x[b] - x) ? a : b;
  };
  for (let i = 0; i < n; i++) {
    let sum = 0, count = 0;
    hi[i] = -Infinity; lo[i] = Infinity;
    list.forEach((s, j) => {
      if (!s.x.length) return;
      const v = s.y[s.x.length === n ? i : at(s, base.x[i])];
      sum += v; count++;
      if (v > hi[i]) { hi[i] = v; hiAt[i] = members[j].n; }
      if (v < lo[i]) { lo[i] = v; loAt[i] = members[j].n; }
    });
    avg[i] = sum / count;
  }
  return { x: base.x, avg, hi, lo, hiAt, loAt };
}

function emptyState(title, ...more) {
  return h("div", { class: "card empty" }, h("div", {}, title), ...more);
}

// Shows the loading sweep in the top bar until `promise` settles. For loads
// the reader is waiting on (a card's first data, a step they picked), not for
// background refreshes, which would keep it sweeping forever on a live run.
function track(promise) {
  loading.begin();
  return Promise.resolve(promise).finally(loading.end);
}

// Requests made in the same turn of the event loop go out as one call:
// `fetchMany(keys)` gets every key asked for (in chunks of `max`) and
// returns an object by key. Cards that come into view together, and every
// visible card on a poll, then cost one round trip instead of one each,
// which is what matters behind a tunnel where a round trip is most of the
// cost.
function batched(fetchMany, max = 40) {
  let queue = null;
  const flush = (waiting) => {
    const keys = [...waiting.keys()];
    for (let i = 0; i < keys.length; i += max) {
      const chunk = keys.slice(i, i + max);
      fetchMany(chunk).then(
        (out) => chunk.forEach((k) => waiting.get(k).forEach((p) => p.resolve(out[k]))),
        (e) => chunk.forEach((k) => waiting.get(k).forEach((p) => p.reject(e))));
    }
  };
  return (key) => new Promise((resolve, reject) => {
    if (!queue) {
      const waiting = (queue = new Map());
      setTimeout(() => { queue = null; flush(waiting); });
    }
    if (!queue.has(key)) queue.set(key, []);
    queue.get(key).push({ resolve, reject });
  });
}

// Run work only for cards that are on screen: a run with hundreds of series
// should cost what the visible dozen cost. A card's first load is tracked.
function lazily(el, load) {
  let visible = false, loaded = false;
  const io = new IntersectionObserver(
    (entries) => {
      visible = entries[entries.length - 1].isIntersecting;
      if (!visible) return;
      const p = load();
      if (!loaded) track(p);
      loaded = true;
      p.catch(handleError);
    },
    { rootMargin: "300px" },
  );
  io.observe(el);
  onLeave(() => io.disconnect());
  const refresh = () => (visible ? load() : Promise.resolve());
  refresh.stop = () => io.disconnect();
  return refresh;
}

// Keeps one card supplied with the series it draws. `draw(list)` gets them in
// the order of `names` (an empty series for one with no points) whenever
// there is something new: the first time the card is on screen, on refresh(),
// and on redraw() after the live stream appended points to what is held.
function feed(reader, names, el, run, draw) {
  const none = { x: [], y: [] };
  let drawn = false, pending = false;
  // Names asked for in one turn go out as one request.
  const read = () => Promise.all(names.map((n) => reader.read(n, run()))).then(draw);
  const refresh = lazily(el, async () => {
    if (drawn) return read();
    // First time on screen: draw what is already here, and only wait on
    // the server when there is nothing. A live run catches up behind it.
    const held = names.map((n) => reader.held(n, run()));
    drawn = true;
    if (!held.every(Boolean)) return read();
    draw(held.map((e) => e.s));
    if (!held.every((e) => e.current || e.recent)) read().catch(handleError);
  });
  // Drawn again from what is held, once however many names an event touched.
  const redraw = () => {
    if (!drawn || pending) return;
    pending = true;
    queueMicrotask(() => {
      pending = false;
      if (names.some((n) => reader.stale(n))) return refresh().catch(handleError);
      draw(names.map((n) => (reader.held(n, run()) || { s: none }).s));
    });
  };
  return { names, refresh, redraw, stop: refresh.stop };
}

// -- chart controls shared by run and compare views --------------------------
const prefs = { smooth: 0, log: false };

function chartToolbar(charts) {
  const apply = () => charts.forEach((c) => c.setOptions({ smooth: prefs.smooth, logY: prefs.log }));
  return h("div", { class: "toolbar" },
    h("label", {}, "Smoothing",
      h("input", { type: "range", min: "0", max: "0.99", step: "0.01", value: String(prefs.smooth),
        oninput: (e) => { prefs.smooth = +e.target.value; apply(); } })),
    h("label", {},
      h("input", { type: "checkbox", checked: prefs.log,
        onchange: (e) => { prefs.log = e.target.checked; apply(); } }),
      "Log scale"),
  );
}

// Which cards span the full width of their grid, by series name. Kept in this
// browser only; a name that is wide in one run is wide in every run.
const wide = (() => {
  const KEY = "mini-mlop.wide";
  let names;
  try { names = new Set(JSON.parse(localStorage.getItem(KEY) || "[]")); } catch { names = new Set(); }
  return {
    has: (name) => names.has(name),
    toggle(name) {
      if (!names.delete(name)) names.add(name);
      try { localStorage.setItem(KEY, JSON.stringify([...names])); } catch { /* private mode: this page only */ }
      return names.has(name);
    },
  };
})();

const EXPAND = "M9.5 2.5h4v4M13.5 2.5 9 7M6.5 13.5h-4v-4M2.5 13.5 7 9";
const SHRINK = "M13 7H9V3M9 7l4.5-4.5M3 9h4v4M7 9l-4.5 4.5";

// A card in a chart grid: title, an optional readout, and a button that lets
// the card take the whole row (and grow taller) for a closer look.
function gridCard(name, cls, readout, ...body) {
  const el = h("div", { class: cls });
  const button = h("button", { type: "button", class: "icon", onclick: () => paint(wide.toggle(name)) });
  const paint = (on) => {
    el.classList.toggle("wide", on);
    button.setAttribute("aria-pressed", String(on));
    button.setAttribute("aria-label", `${on ? "Shrink" : "Expand"} ${name}`);
    button.title = on ? "Back to grid size" : "Full width";
    put(button, icon(on ? SHRINK : EXPAND));
  };
  paint(wide.has(name));
  el.append(h("header", { class: "cardhead" }, h("span", { class: "title", title: name }, name),
    h("span", { class: "grow" }), readout, button), ...body);
  return el;
}

function chartCard(title) {
  const canvas = h("canvas", { tabindex: "0", role: "img", "aria-label": `Line chart of ${title}` });
  const latest = h("span", { class: "latest num" });
  const note = h("div", { class: "note" });
  const el = gridCard(title, "card chart", latest, canvas, note);
  const chart = new LineChart(canvas, { smooth: prefs.smooth, logY: prefs.log });
  onLeave(() => chart.destroy());
  return { el, chart, latest, note };
}

// -- views -------------------------------------------------------------------
async function showLogin(message) {
  session = null;
  generation++;
  cleanups.splice(0).forEach((fn) => fn());
  setCrumbs();
  view = h("div");
  put(root, view);
  root.removeAttribute("aria-busy");
  const key = h("input", { type: "password", placeholder: "mini_mlop_…", autocomplete: "current-password",
    "aria-label": "API key", required: true });
  const err = h("div", { class: "error" }, message || "");
  const form = h("form", {
    onsubmit: async (e) => {
      e.preventDefault();
      try {
        await api("/api/login", { method: "POST", body: { key: key.value.trim() }, login: true });
        route();
      } catch (ex) {
        err.textContent = ex.message;
      }
    },
  }, key, h("button", { class: "primary", type: "submit" }, "Sign in"), err);
  put(view, h("div", { class: "card pad login" },
    h("h1", {}, "Sign in"),
    h("p", { class: "muted" }, "Paste an API key. The server printed one the first time it started; " +
      "more can be made with ", h("code", {}, "mini-mlop-server keys create NAME"), "."),
    form));
  key.focus();
}

async function viewProjects() {
  setCrumbs();
  const had = kept.get("/api/projects");
  const { projects } = had || await fresh("/api/projects");
  if (!projects.length) {
    const me = await who();
    put(view, 
      h("div", { class: "head" }, h("h1", {}, "Projects")),
      emptyState("No runs yet. Log your first one:",
        h("pre", {}, `pip install git+https://github.com/yych42/mini-mlop.git\nexport MINI_MLOP_URL=${me.url}\n\n` +
          `import mini_mlop as mlop\nrun = mlop.init(project="hello")\nrun.log({"loss": 0.5})\nrun.finish()`)));
    poll(async () => { if ((await fresh("/api/projects")).projects.length) route(); });
    return;
  }
  const body = h("tbody");
  const fill = (list) => reconcile(body, list, (p) => p.name, (p) => {
    const runs = h("td", { class: "num" });
    const running = h("span", { class: "status RUNNING" }, h("i"), "");
    const last = h("td", { class: "muted" });
    return {
      el: h("tr", {}, h("td", {}, h("a", { href: `/projects/${encodeURIComponent(p.name)}` }, p.name)),
        runs, h("td", {}, running), last),
      update(p) {
        setText(runs, String(p.runs));
        running.hidden = !p.running;
        running.lastChild.data = `${p.running} running`;
        setText(last, ago(p.last_activity));
      },
    };
  });
  fill(projects);
  put(view, 
    h("div", { class: "head" }, h("h1", {}, "Projects")),
    h("div", { class: "card tablewrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Project"), h("th", {}, "Runs"), h("th", {}, ""), h("th", {}, "Last activity"))),
      body)));
  poll(async () => fill((await fresh("/api/projects")).projects), { now: !!had });
}

async function viewProject(project) {
  setCrumbs([project]);
  const base = `/api/projects/${encodeURIComponent(project)}`;
  const had = kept.get(`${base}/runs`);
  let [{ runs, total }, me] = await Promise.all([had || fresh(`${base}/runs`), who()]);
  // Colour belongs to a run for as long as it stays selected, so ticking
  // another run never repaints the ones already on the charts.
  const slots = new Map();
  const take = (id) => {
    for (let i = 0; i < MAX_COMPARE; i++) {
      if (![...slots.values()].includes(i)) return slots.set(id, i), true;
    }
    return false;
  };
  runs.slice(0, 5).forEach((r) => take(r.id));

  const configCols = (() => {
    const seen = new Map();
    for (const r of runs) {
      for (const [k, v] of Object.entries(r.config || {})) {
        if (v !== null && typeof v === "object") continue;
        if (!seen.has(k)) seen.set(k, new Set());
        seen.get(k).add(JSON.stringify(v));
      }
    }
    // Columns that differ between runs are the ones worth the space.
    return [...seen.entries()].sort((a, b) => b[1].size - a[1].size).slice(0, 5).map(([k]) => k);
  })();

  const hint = h("span", { class: "sub" });
  const count = h("span", { class: "sub" });
  const more = h("p", { class: "muted" });
  const paintCounts = () => {
    setText(count, `${total} run${total === 1 ? "" : "s"}`);
    more.hidden = total <= runs.length;
    setText(more, `Showing the ${runs.length} most recent runs.`);
  };

  // -- the runs table: one row per run, updated in place --------------------
  const tbody = h("tbody");
  const toggle = (id, box) => {
    if (box.checked) {
      if (!take(id)) {
        box.checked = false;
        hint.textContent = `Up to ${MAX_COMPARE} runs can be compared at once.`;
        return;
      }
    } else slots.delete(id);
    hint.textContent = "";
    paintRows();
    track(paintCharts(true)).catch(handleError);
  };
  const makeRow = (r) => {
    const box = h("input", { type: "checkbox", "aria-label": `Compare ${r.name}`, onchange: () => toggle(r.id, box) });
    const swatch = h("span", { class: "swatch" });
    const link = h("a", { href: `/runs/${r.id}` });
    const badge = statusBadge(r);
    const started = h("td", { class: "muted" });
    const duration = h("td", { class: "num" });
    const config = configCols.map(() => h("td", { class: "clip num" }));
    return {
      el: h("tr", {}, h("td", {}, box), h("td", {}, swatch, link), h("td", {}, badge.el), started, duration, config),
      update(r) {
        const slot = slots.get(r.id);
        box.checked = slot != null;
        swatch.style.background = slot != null ? `var(${SERIES[slot]})` : "";
        swatch.style.visibility = slot != null ? "" : "hidden";
        setText(link, r.name);
        badge.update(r);
        setText(started, ago(r.created_at));
        setText(duration, runDuration(r));
        configCols.forEach((k, i) => {
          const v = (r.config || {})[k];
          setText(config[i], v === undefined ? "" : typeof v === "number" ? fmt(v) : String(v));
        });
      },
    };
  };
  const paintRows = () => reconcile(tbody, runs, (r) => r.id, makeRow);

  // -- compare charts: one card per metric any selected run has logged ------
  const charts = [];
  const toolbar = chartToolbar(charts);
  const sections = h("div");
  const empty = h("div");
  const chartsEl = h("div", {}, toolbar, sections, empty);
  const cards = new Set();
  const byName = new Map();
  let chosen = [];
  // One batched reader per run: all of a run's charts arrive in one request.
  const readers = new Map();
  const reader = (runId) => readers.get(runId) || readers.set(runId, seriesReader(runId, "step", 400)).get(runId);
  const makeCard = (name) => {
    const card = chartCard(name);
    charts.push(card.chart);
    let latest = 0;  // a reply that arrives after a newer request was sent is dropped
    const with_ = () => chosen.filter((r) => r.metrics.includes(name));
    const draw = (having, results) => card.chart.setData(having.map((r, i) => ({
      label: r.name, color: SERIES[slots.get(r.id)], ...results[i],
    })));
    // From what is held, without asking: after points were pushed for a run.
    const redraw = () => {
      const having = with_(), held = having.map((r) => reader(r.id).held(name, r));
      if (held.every(Boolean)) draw(having, held.map((e) => e.s));
    };
    const refresh = lazily(card.el, async () => {
      const mine = ++latest;
      const having = with_();
      // Finished runs whose series are already here need no request at all,
      // nor do series that came with the page a moment ago.
      const held = having.map((r) => reader(r.id).held(name, r));
      if (held.every((e) => e && (e.current || e.recent))) return draw(having, held.map((e) => e.s));
      const results = await Promise.all(having.map((r) => reader(r.id).read(name, r)));
      if (mine === latest) draw(having, results);
    });
    const part = { el: card.el, refresh, redraw, destroy() {
      refresh.stop(); card.chart.destroy(); charts.splice(charts.indexOf(card.chart), 1);
      cards.delete(part); byName.delete(name);
    } };
    cards.add(part);
    byName.set(name, part);
    return part;
  };
  const makeSection = ([group]) => {
    const grid = h("div", { class: "grid" });
    return { el: h("div", {}, h("h2", {}, group || "Metrics"), grid),
      update: ([, names]) => reconcile(grid, names, (n) => n, makeCard) };
  };
  function paintCharts(reload) {
    chosen = runs.filter((r) => slots.has(r.id));
    const names = [...new Set(chosen.flatMap((r) => r.metrics))].filter((n) => groupOf(n) !== "sys").sort();
    const groups = chosen.length ? byGroup(names) : [];
    toolbar.hidden = !groups.length;
    if (groups.length) put(empty);
    else put(empty, emptyState(chosen.length ? "The selected runs have not logged any metrics yet." : "Tick runs above to compare their metrics."));
    reconcile(sections, groups, ([g]) => g, makeSection);
    return reload ? Promise.all([...cards].map((c) => c.refresh())) : null;
  }

  paintCounts();
  paintRows();
  paintCharts(false);
  put(view,
    h("div", { class: "head" }, h("h1", {}, project), count, hint, h("span", { class: "grow" }),
      me.access !== "admin" ? null : h("button", { class: "danger", onclick: async () => {
        if (!confirm(`Delete project "${project}" and all ${total} of its runs? This cannot be undone.`)) return;
        await api(base, { method: "DELETE" });
        navigate("/");
      } }, "Delete project")),
    h("div", { class: "card tablewrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, ""), h("th", {}, "Run"), h("th", {}, "Status"), h("th", {}, "Started"),
        h("th", {}, "Duration"), configCols.map((k) => h("th", {}, k)))),
      tbody)),
    more,
    chartsEl);

  // The list of runs, again: a run was added or removed, or one changed status
  // or gained a metric.
  let wantCards = false, wantForce = false;
  const refresh = coalesced(async () => {
    const cards = wantCards, force = wantForce;
    wantCards = false; wantForce = false;
    // Judged before the fetch too, so a run that just finished gets its last points.
    const was = chosen.some((r) => r.status === "RUNNING");
    const prev = new Map(runs.map((r) => [r.id, [stampOf(r), r.resume_count || 0]]));
    ({ runs, total } = await fresh(`${base}/runs`));
    let mustReload = force;
    for (const r of runs) {
      const before = prev.get(r.id);
      if (!before) continue;
      const [prevStamp, prevResumes] = before;
      if ((r.resume_count || 0) !== prevResumes || (prevStamp != null && stampOf(r) !== prevStamp)) {
        dropRunCache(r.id);
        if (slots.has(r.id)) mustReload = true;
      }
    }
    paintCounts();
    paintRows();
    await paintCharts(mustReload || (cards && (was || chosen.some((r) => r.status === "RUNNING"))));
  });
  const trigger = ({ cards = false, force = false } = {}) => {
    if (cards) wantCards = true;
    if (force) wantForce = true;
    return refresh();
  };
  watch(q([["project", project]]), {
    sync: () => trigger({ cards: true }),
    onResync: () => { runs.forEach((r) => dropRunCache(r.id)); trigger({ cards: true, force: true }); },
    tick: paintRows,
    event(ev) {
      if (ev.type === "run") return trigger();
      if (ev.type === "rewind") {
        dropRunCache(ev.run);
        return trigger({ cards: true, force: true });
      }
      if (ev.type !== "metrics") return;
      const r = chosen.find((r) => r.id === ev.run);
      if (!r) return;
      if (r.status !== "RUNNING") trigger();  // a run thought over is logging again
      for (const [name, rows] of Object.entries(ev.points)) {
        const got = reader(r.id).append(name, rows), part = byName.get(name);
        if (!got || !part) continue;
        if (got.reread) part.refresh().catch(handleError); else part.redraw();
      }
    },
  });
  if (had) trigger();
}

const MEDIA = ["IMAGE", "AUDIO", "VIDEO", "TEXT", "ARTIFACT", "FILE"];
const DATA = ["HISTOGRAM", "TABLE"];

async function viewRun(id, requested) {
  const had = kept.get(`/api/runs/${id}`);
  let [run, me] = await Promise.all([had || fresh(`/api/runs/${id}`), who()]);
  setCrumbs([run.project, `/projects/${encodeURIComponent(run.project)}`], [run.name]);

  const kinds = (list) => run.series.filter((s) => list.includes(s.kind));
  const metricNames = () => run.series.filter((s) => s.kind === "METRIC").map((s) => s.name);
  const TABS = [
    ["charts", "Charts", () => true],
    ["system", "System", () => metricNames().some((n) => groupOf(n) === "sys")],
    ["media", "Media", () => kinds(MEDIA).length],
    ["logs", "Logs", () => run.log_lines],
    ["model", "Model", () => run.has_graph],
    ["overview", "Overview", () => true],
  ];
  const available = () => TABS.filter(([, , show]) => show());
  const tab = available().some(([k]) => k === requested) ? requested : "charts";

  const badge = statusBadge(run);
  const since = h("span", { class: "sub" });
  const stop = h("button", { onclick: async () => {
    if (!confirm("Stop this run? The training script is interrupted the next time it checks in.")) return;
    await api(`/api/runs/${id}/stop`, { method: "POST" });
    route();
  } }, "Stop run");
  const writable = me.access !== "read";
  const paintHead = () => {
    badge.update(run);
    setText(since, `· started ${ago(run.created_at)} · ${runDuration(run)}`);
    stop.hidden = !writable || run.status !== "RUNNING";
  };
  // Tabs appear as the run starts logging the things they show.
  const tabbar = h("div", { class: "tabs", role: "tablist" });
  const paintTabs = () => reconcile(tabbar, available(), ([k]) => k, ([k, label]) => ({
    el: h("button", { role: "tab", "aria-selected": String(k === tab), onclick: () => navigate(`/runs/${id}/${k}`) }, label),
  }));
  paintHead();
  paintTabs();

  const body = h("div");
  put(view,
    h("div", { class: "head" }, h("h1", {}, run.name), badge.el, " ", since, h("span", { class: "grow" }), stop,
      !writable ? null : h("button", { class: "danger", onclick: async () => {
        if (!confirm(`Delete run "${run.name}" and everything it logged? This cannot be undone.`)) return;
        await api(`/api/runs/${id}`, { method: "DELETE" });
        navigate(`/projects/${encodeURIComponent(run.project)}`);
      } }, "Delete")),
    tabbar, body);

  // Each tab is a component: built once, then update(run, live) on every poll.
  // Updates add what is new and redraw in place; nothing is torn down, so
  // scroll positions, hover and steps picked by hand stay where they were.
  let content = { update: async () => {} };
  if (tab === "charts") content = runCharts(run, body, (n) => groupOf(n) !== "sys", "step");
  else if (tab === "system") content = runSystem(run, body);
  else if (tab === "media") content = runMedia(run, body);
  else if (tab === "logs") {
    const more = coalesced(await runLogs(run, body));
    content = { update: (r, live) => (live ? more() : null), event: (ev) => ev.type === "logs" && more() };
  } else if (tab === "model") await runModel(run, body);
  else content = runOverview(run, body);

  // The run itself, again: its status, and any series, tab or alert it gained.
  let wantCards = false, wantForce = false;
  const refresh = coalesced(async () => {
    const cards = wantCards, force = wantForce;
    wantCards = false; wantForce = false;
    const was = run.status === "RUNNING";  // so a run that just ended still gets its last points
    const prevStamp = stampOf(run);
    const prevResumes = (run.resumes || []).length;
    run = await fresh(`/api/runs/${id}`);
    let mustReload = force;
    if ((run.resumes || []).length !== prevResumes) {
      dropRunCache(id);
      if (content.reset) content.reset();
      mustReload = true;
    } else if (stampOf(run) !== prevStamp) {
      if (prevStamp != null) {
        dropRunCache(id);
        if (content.reset) content.reset();
      }
      mustReload = true;
    }
    paintHead();
    paintTabs();
    await content.update(run, mustReload || (cards && (was || run.status === "RUNNING")));
  });
  const trigger = ({ cards = false, force = false } = {}) => {
    if (cards) wantCards = true;
    if (force) wantForce = true;
    return refresh();
  };
  const resetAndReload = () => {
    dropRunCache(id);
    if (content.reset) content.reset();
    return trigger({ cards: true, force: true });
  };
  watch(q([["run", id]]), {
    sync: () => trigger({ cards: true }),
    onResync: resetAndReload,
    tick: paintHead,
    event(ev) {
      if (ev.type === "run") return trigger();
      if (ev.type === "rewind") return resetAndReload();
      // Points for a run this page believes over: it is back; say so.
      if (run.status !== "RUNNING") trigger();
      if (content.event) content.event(ev);
    },
  });
  if (had) trigger();
}

// The Charts tab, and whatever the System tab does not lay out itself: a card
// per series, grouped by name prefix. A series that shows up mid-run gets a
// card added; existing cards are kept.
function runCharts(run, body, want, axis, { reader = seriesReader(run.id, axis, 600), title = null, bare = false } = {}) {
  const charts = [];
  const toolbar = chartToolbar(charts);
  const sections = h("div");
  const empty = h("div");
  put(body, toolbar, sections, empty);
  const cards = new Set();
  const byName = new Map();
  let now = run;  // the run as of the latest poll

  const makeCard = (series) => {
    let part;
    if (series.kind === "METRIC") {
      const name = series.name;
      // One series, or a numbered set of them on one card.
      const members = series.members || [{ name }];
      const card = chartCard(name);
      card.chart.setOptions({ axis, origin: run.created_at, unit: unitOf(name) });
      charts.push(card.chart);
      const bucketed = (s) => (s.min ? `${s.count.toLocaleString()} points, averaged into ${s.x.length} buckets` : "");
      const drawOne = (s) => {
        card.chart.setData([{ label: name, color: SERIES[0], ...s }]);
        setText(card.latest, s.y.length ? card.chart.value(s.y[s.y.length - 1]) : "");
        setText(card.note, s.min ? `${bucketed(s)}; band shows min–max` : "");
      };
      const drawFew = (list) => {
        card.chart.setData(list.map((s, i) => ({ label: `#${members[i].n}`, color: SERIES[i], x: s.x, y: s.y })));
        setText(card.latest, "");
        if (!card.note.firstChild || card.note.firstChild.nodeType !== 1) {
          put(card.note, h("div", { class: "legend" }, ...members.map((m, i) =>
            h("span", {}, h("span", { class: "swatch", style: `background: var(${SERIES[i]})` }), `#${m.n}`))));
        }
      };
      const drawMany = (list) => {
        const all = together(list, members);
        const last = all.x.length - 1, value = (v) => card.chart.value(v);
        card.chart.setData([
          ...list.map((s) => ({ quiet: true, x: s.x, y: s.y })),
          { label: "average", color: SERIES[0], x: all.x, y: all.avg },
          { hidden: true, label: (i) => `highest (#${all.hiAt[i]})`, x: all.x, y: all.hi },
          { hidden: true, label: (i) => `lowest (#${all.loAt[i]})`, x: all.x, y: all.lo },
        ]);
        setText(card.latest, last < 0 ? "" : `avg ${value(all.avg[last])} · max ${value(all.hi[last])}`);
        const note = bucketed(list[0]);
        setText(card.note, `#${members[0].n}–#${members[members.length - 1].n}: `
          + `a thin line each, their average in bold${note ? `; ${note}` : ""}`);
      };
      const draw = (list) => {
        if (!series.members) return drawOne(list[0]);
        if (!list.some((s) => s.x.length)) return card.chart.setData([]);
        return members.length <= TELL_APART ? drawFew(list) : drawMany(list);
      };
      const supply = feed(reader, members.map((m) => m.name), card.el, () => now, draw);
      part = { el: card.el, refresh: supply.refresh, redraw: supply.redraw, names: supply.names,
        destroy() { supply.stop(); card.chart.destroy(); charts.splice(charts.indexOf(card.chart), 1); } };
    } else {
      const card = dataCard(() => now, series);
      const refresh = lazily(card.el, card.load);
      part = { el: card.el, refresh, reset: card.reset, destroy() { refresh.stop(); card.destroy(); } };
    }
    cards.add(part);
    const names = part.names || [series.name];
    names.forEach((n) => byName.set(n, part));
    const destroy = part.destroy;
    part.destroy = () => {
      destroy();
      cards.delete(part);
      names.forEach((n) => byName.get(n) === part && byName.delete(n));
    };
    return part;
  };
  const makeSection = ([group]) => {
    const grid = h("div", { class: "grid" });
    return { el: h("div", {}, h("h2", {}, title || group || "Metrics"), grid),
      update: ([, list]) => reconcile(grid, list, (s) => s.key || s.name, makeCard) };
  };
  // What the live stream says about this run's series.
  const event = (ev) => {
    if (ev.type === "metrics") {
      for (const [name, rows] of Object.entries(ev.points)) {
        const got = reader.append(name, rows), part = byName.get(name);
        if (!got || !part) continue;
        if (got.reread) part.refresh().catch(handleError); else part.redraw();
      }
    } else if (ev.type === "data") {
      for (const name of ev.names) {
        const part = byName.get(name);
        if (part) part.refresh().catch(handleError);
      }
    }
  };

  const paint = (run) => {
    now = run;
    let metrics = run.series.filter((s) => s.kind === "METRIC" && want(s.name));
    if (axis === "time") metrics = inFamilies(metrics);  // the System tab
    const data = axis === "step" ? run.series.filter((s) => DATA.includes(s.kind)) : [];
    const all = [...metrics, ...data];
    const byName = new Map(all.map((s) => [s.name, s]));
    const groups = byGroup(all.map((s) => s.name)).map(([g, names]) => [g, names.map((n) => byName.get(n))]);
    toolbar.hidden = !metrics.length;
    if (all.length || bare) put(empty);
    else put(empty, emptyState(run.status === "RUNNING" ? "Waiting for the first metrics…" : "This run did not log any metrics."));
    reconcile(sections, groups, ([g]) => g, makeSection);
  };
  paint(run);
  return {
    event,
    reset() {
      for (const c of cards) if (c.reset) c.reset();
    },
    update(run, live) {
      paint(run);
      return live ? Promise.all([...cards].map((c) => c.refresh())) : null;
    },
  };
}

// -- the System tab --------------------------------------------------------
// What the logger records about the machine, by name. Anything under sys/
// that is not listed here keeps its plain card, in a section of its own.
function systemLayout(run) {
  const names = run.series.filter((s) => s.kind === "METRIC" && groupOf(s.name) === "sys").map((s) => s.name);
  const has = (n) => (names.includes(n) ? n : null);
  const cores = names.map((n) => /^sys\/cpu\.(?:percentage|pct)\.(\d+)$/.exec(n)).filter(Boolean)
    .map((m) => ({ name: m[0], n: +m[1] })).sort((a, b) => a.n - b.n);
  const gpus = new Map();
  for (const n of names) {
    const m = /^sys\/gpu\.nvda\.(.+?)\.(memory\.percentage|memory\.used|percentage|power|temp)$/.exec(n);
    if (!m) continue;
    if (!gpus.has(m[1])) gpus.set(m[1], { key: m[1], series: {} });
    gpus.get(m[1]).series[m[2]] = n;
  }
  // The machine details name each device and say how much memory it has.
  const devices = (((run.system || {}).gpu || {}).nvidia || {}).devices || [];
  const slug = (d) => String(d.name).toLowerCase().replace(/ /g, "_");
  for (const gpu of gpus.values()) {
    const numbered = /^(.*)\.(\d+)$/.exec(gpu.key);
    const d = devices.find((d) => slug(d) === gpu.key) || (numbered && devices[+numbered[2]]) || null;
    gpu.label = d ? d.name + (numbered ? ` #${numbered[2]}` : "") : gpu.key;
    gpu.total = d && d.memory ? d.memory.total : null;
  }
  const layout = {
    gpus: [...gpus.values()].sort((a, b) => a.key.localeCompare(b.key)),
    cores,
    memory: { used: has("sys/memory.used"), active: has("sys/memory.active") },
    network: { received: has("sys/network.bytes.received"), sent: has("sys/network.bytes.sent") },
    disk: { used: has("sys/disk.used"), free: has("sys/disk.free") },
  };
  // Memory and disk are drawn from what is in use; without it, their other
  // series stay plain cards.
  if (!layout.memory.used) layout.memory.active = null;
  if (!layout.disk.used) layout.disk.free = null;
  layout.claimed = new Set([...cores.map((c) => c.name), ...Object.values(layout.memory),
    ...Object.values(layout.network), ...Object.values(layout.disk),
    ...layout.gpus.flatMap((g) => Object.values(g.series))].filter(Boolean));
  return layout;
}

// Point by point across a set of series sampled together: the median, the
// 10th and 90th percentile, and the highest with which member that was.
function across(list, members) {
  const base = list.reduce((a, b) => (b.x.length > a.x.length ? b : a));
  const n = base.x.length, out = { x: base.x, rows: list.map(() => new Array(n)) };
  for (const k of ["med", "p10", "p90", "hi", "hiAt"]) out[k] = new Array(n);
  const at = (s, x) => {  // index of the point of s nearest x
    let a = 0, b = s.x.length - 1;
    while (b - a > 1) { const m = (a + b) >> 1; if (s.x[m] < x) a = m; else b = m; }
    return Math.abs(s.x[a] - x) <= Math.abs(s.x[b] - x) ? a : b;
  };
  const q = (sorted, p) => {
    const i = (sorted.length - 1) * p, lo = Math.floor(i);
    return sorted[lo] + (sorted[Math.ceil(i)] - sorted[lo]) * (i - lo);
  };
  for (let i = 0; i < n; i++) {
    const vals = [];
    out.hi[i] = -Infinity;
    list.forEach((s, j) => {
      if (!s.x.length) return void (out.rows[j][i] = null);
      const v = s.y[s.x.length === n ? i : at(s, base.x[i])];
      out.rows[j][i] = v;
      vals.push(v);
      if (v > out.hi[i]) { out.hi[i] = v; out.hiAt[i] = members[j].n; }
    });
    vals.sort((a, b) => a - b);
    out.med[i] = q(vals, 0.5); out.p10[i] = q(vals, 0.1); out.p90[i] = q(vals, 0.9);
  }
  return out;
}

// A running total (bytes sent since boot) as a rate per second.
function perSecond(s) {
  const x = [], y = [];
  for (let i = 1; i < s.x.length; i++) {
    const dt = (s.x[i] - s.x[i - 1]) / 1000;
    if (dt <= 0) continue;
    x.push(s.x[i]);
    y.push(Math.max(0, s.y[i] - s.y[i - 1]) / dt);  // a counter that restarted is not a negative rate
  }
  return { x, y };
}

const last = (a) => a[a.length - 1];
const swatch = (color, text, box) =>
  h("span", {}, h("span", { class: box ? "swatch box" : "swatch", style: `background: var(${color})` }), text);
const SUMMARY = "M1.5 11 5 6.5l3 2.5 3-5 3.5 3", ROWS = "M2 4h12M2 8h12M2 12h12";

function runSystem(run, body) {
  const reader = seriesReader(run.id, "time", 600);
  const mount = h("div", { class: "devices" }), rest = h("div");
  put(body, mount, rest);
  let now = run, layout = null, parts = [], built = null;
  const others = runCharts(run, rest, (n) => groupOf(n) === "sys" && !(layout && layout.claimed.has(n)), "time",
    { reader, title: "Other", bare: true });
  const origin = run.created_at;

  const plot = (options, about) => {
    const canvas = h("canvas", { tabindex: "0", role: "img", "aria-label": about });
    const chart = new LineChart(canvas, { axis: "time", origin, zero: true, ...options });
    onLeave(() => chart.destroy());
    return { canvas, chart };
  };
  const card = (title, head, ...kids) => h("div", { class: "card chart" },
    h("header", { class: "cardhead" }, h("span", { class: "title", title }, title), h("span", { class: "grow" }), head), ...kids);
  // Puts a card on the tab and keeps it supplied with its series.
  const add = (el, names, draw, charts) => {
    const supply = feed(reader, names, el, () => now, draw);
    parts.push({ ...supply, destroy() { supply.stop(); charts.forEach((c) => c.destroy()); } });
    return el;
  };
  // A dashed line across the chart at what is installed.
  const ceiling = (s, total) => ({ quiet: true, dashed: true, x: [s.x[0], last(s.x)], y: [total, total] });

  const gpuCards = (gpu) => {
    const of = gpu.series, out = [h("h2", {}, "GPU", h("span", { class: "sub" }, gpu.label))];
    const util = [of.percentage, of["memory.percentage"]].filter(Boolean);
    if (util.length) {
      const p = plot({ unit: "percent", yMin: 0, yMax: 100 }, "GPU utilisation over time");
      const latest = h("span", { class: "latest num" });
      const names = { [of.percentage]: "GPU", [of["memory.percentage"]]: "memory controller" };
      out.push(add(card("Utilisation", latest, p.canvas,
        util.length > 1 ? h("div", { class: "legend" }, ...util.map((n, i) => swatch(SERIES[i], names[n]))) : null),
      util, (list) => {
        p.chart.setData(list.map((s, i) => ({ label: names[util[i]], color: SERIES[i], x: s.x, y: s.y })));
        setText(latest, list[0].y.length ? fmtUnit("percent", last(list[0].y)) : "");
      }, [p.chart]));
    }
    if (of["memory.used"]) {
      const p = plot({ unit: "bytes" }, "GPU memory in use over time"), latest = h("span", { class: "latest num" });
      // A device with unified memory has no pool of its own: what is logged
      // is what the processes on it hold.
      out.push(add(card(gpu.total ? "Memory" : "Memory held by processes", latest, p.canvas,
        gpu.total ? h("div", { class: "legend" }, swatch("--s1", "used"), swatch("--text-3", `installed, ${bytes(gpu.total)}`)) : null),
      [of["memory.used"]], ([s]) => {
        const series = [{ label: "used", color: SERIES[0], x: s.x, y: s.y }];
        if (gpu.total && s.x.length) series.push(ceiling(s, gpu.total));
        p.chart.setData(series);
        setText(latest, !s.y.length ? "" : gpu.total ? `${bytes(last(s.y))} of ${bytes(gpu.total)}` : fmtUnit("bytes", last(s.y)));
      }, [p.chart]));
    }
    // Watts and degrees share a slot but never an axis. Power is logged in milliwatts.
    const small = [[of.power, "Power", "watts", 1 / 1000], [of.temp, "Temperature", "celsius", 1]].filter(([n]) => n);
    if (small.length) {
      const two = small.length > 1, head = two ? null : h("span", { class: "latest num" });
      const rows = small.map(([, title, unit]) => {
        const p = plot({ unit, ticks: two ? 2 : 4 }, `GPU ${title.toLowerCase()} over time`), latest = h("b", {});
        return { ...p, latest, el: h("div", {}, two ? h("div", { class: "k" }, h("span", {}, title), latest) : null, p.canvas) };
      });
      out.push(add(card(two ? "Power and temperature" : small[0][1], head,
        two ? h("div", { class: "pair" }, ...rows.map((r) => r.el)) : rows[0].el),
      small.map(([n]) => n), (list) => list.forEach((s, i) => {
        const [, title, unit, scale] = small[i], y = s.y.map((v) => v * scale);
        rows[i].chart.setData([{ label: title.toLowerCase(), color: SERIES[0], x: s.x, y }]);
        setText(head || rows[i].latest, y.length ? fmtUnit(unit, last(y)) : "");
      }), rows.map((r) => r.chart)));
    }
    return out;
  };

  // Two views of the same cores: how the load is spread, or every core.
  const cpuCard = () => {
    const members = layout.cores;
    const p = plot({ unit: "percent", yMin: 0, yMax: 100 }, "CPU utilisation across cores over time");
    const each = h("canvas", { role: "img", "aria-label": "Utilisation of each core over time" });
    let data = null;
    const heat = new HeatChart(each, { origin, unit: "percent",
      readout: (i) => (data ? [[null, fmtUnit("percent", data.med[i]), "median core"]] : []) });
    onLeave(() => heat.destroy());
    const legend = h("div", { class: "legend" });
    const KEY = "mini-mlop.cores";
    let cores = false;
    try { cores = localStorage.getItem(KEY) === "1"; } catch { /* private mode: this page only */ }
    const paint = () => {
      control.dataset.on = cores ? "1" : "0";
      buttons.forEach((b, i) => b.setAttribute("aria-pressed", String(!!i === cores)));
      p.canvas.hidden = cores;
      each.hidden = !cores;
      put(legend, ...(cores
        ? [h("span", {}, "0%", h("span", { class: "ramp" }), "100%"), h("span", {}, "a row per core")]
        : [swatch("--s1", "median core"), swatch("--h1", "middle 80%", true), swatch("--text-3", "busiest core")]));
      (cores ? heat : p.chart).schedule();
    };
    const show = (on) => {
      cores = on;
      try { localStorage.setItem(KEY, on ? "1" : "0"); } catch { /* as above */ }
      paint();
    };
    const buttons = [["Summary", SUMMARY], ["Each core", ROWS]].map(([text, d], i) =>
      h("button", { type: "button", onclick: () => show(!!i) }, icon(d), text));
    const control = h("div", { class: "switch", role: "group", "aria-label": "CPU view" }, ...buttons);
    const draw = (list) => {
      if (!list.some((s) => s.x.length)) { data = null; p.chart.setData([]); return heat.setData([], []); }
      const all = (data = across(list, members)), value = (v) => fmtUnit("percent", v);
      p.chart.setData([
        { label: "median core", color: SERIES[0], x: all.x, y: all.med, min: all.p10, max: all.p90, bandAlpha: 0.22 },
        { hidden: true, label: "middle 80%", x: all.x, y: all.p90, value: (i) => `${value(all.p10[i])} to ${value(all.p90[i])}` },
        { label: (i) => `busiest (#${all.hiAt[i]})`, color: "--text-3", width: 1.25, x: all.x, y: all.hi },
      ]);
      heat.setData(all.x, members.map((m, j) => ({ label: `#${m.n}`, y: all.rows[j] })));
    };
    const el = h("div", { class: "card chart" },
      h("header", { class: "cardhead" }, h("span", { class: "title" }, "CPU"), control), p.canvas, each, legend);
    paint();
    return add(el, members.map((m) => m.name), draw, [p.chart, heat]);
  };

  const memoryCard = () => {
    const names = [layout.memory.used, layout.memory.active].filter(Boolean);
    const labels = { [layout.memory.used]: "used", [layout.memory.active]: "active" };
    const total = ((now.system || {}).memory || {}).virt || null;
    const p = plot({ unit: "bytes" }, "Memory in use over time"), latest = h("span", { class: "latest num" });
    return add(card("Memory", latest, p.canvas, h("div", { class: "legend" },
      ...names.map((n, i) => swatch(SERIES[i], labels[n])), total ? swatch("--text-3", `installed, ${bytes(total)}`) : null)),
    names, (list) => {
      const series = list.map((s, i) => ({ label: labels[names[i]], color: SERIES[i], x: s.x, y: s.y }));
      const s = list[0];
      if (total && s.x.length) series.push(ceiling(s, total));
      p.chart.setData(series);
      setText(latest, !s.y.length ? "" : total ? `${bytes(last(s.y))} of ${bytes(total)}` : bytes(last(s.y)));
    }, [p.chart]);
  };

  const networkCard = () => {
    const names = [layout.network.received, layout.network.sent].filter(Boolean);
    const labels = { [layout.network.received]: "received", [layout.network.sent]: "sent" };
    const arrows = { [layout.network.received]: "↓", [layout.network.sent]: "↑" };
    const p = plot({ unit: "rate" }, "Network traffic per second over time"), latest = h("span", { class: "latest num" });
    return add(card("Network", latest, p.canvas, h("div", { class: "legend" },
      ...names.map((n, i) => swatch(SERIES[i], labels[n])), h("span", {}, "per second"))),
    names, (list) => {
      const rates = list.map(perSecond);
      p.chart.setData(rates.map((s, i) => ({ label: labels[names[i]], color: SERIES[i], x: s.x, y: s.y })));
      setText(latest, rates.map((s, i) => (s.y.length ? `${arrows[names[i]]} ${fmtUnit("rate", last(s.y))}` : null)).filter(Boolean).join(" · "));
    }, [p.chart]);
  };

  // Disk space barely moves, so a line from zero to capacity says nothing.
  // What matters is whether it is about to run out and how fast it has been
  // filling since the run began (by this run or anything else writing to the
  // volume): where the space stands on the left, the growth on the right.
  const diskCard = () => {
    const names = [layout.disk.used, layout.disk.free].filter(Boolean);
    const total = ((now.system || {}).volume || {}).total || null;
    const p = plot({ unit: "bytes", ticks: 2 }, "Disk space written since this run started, over time");
    const big = h("div", { class: "big" }), meter = h("div", { class: "meter", role: "img" });
    const legend = h("div", { class: "legend" }), pace = h("div", { class: "pace" }), wrote = h("b", {});
    const stand = h("div", { class: "stand" }, big, meter, legend, pace);
    const grid = h("div", { class: "disk" }, stand,
      h("div", {}, h("div", { class: "k" }, h("span", {}, "Written since this run started"), wrote), p.canvas));
    const el = h("div", { class: "card chart span" },
      h("header", { class: "cardhead" }, h("span", { class: "title" }, "Disk"),
        h("span", { class: "sub" }, "the volume this run writes to")), grid);
    return add(el, names, (list) => {
      const used = list[0], freeNow = list[1] && list[1].y.length ? last(list[1].y) : null;
      if (!used.y.length) return p.chart.setData([]);
      const before = used.y[0], added = last(used.y) - before;
      const free = freeNow != null ? freeNow : total ? total - last(used.y) : null;
      const grown = used.y.map((v) => v - before);
      p.chart.setData([{ label: "written since the start", color: SERIES[0], x: used.x, y: grown,
        min: grown.map((v) => Math.min(0, v)), max: grown.map((v) => Math.max(0, v)), bandAlpha: 0.2 }]);
      setText(wrote, `${added < 0 ? "−" : "+"}${bytes(Math.abs(added))}`);
      // Runs logged before the logger sent free space have only the chart.
      stand.hidden = free == null;
      grid.classList.toggle("alone", free == null);
      if (free == null) return;
      const ours = Math.max(0, added);
      put(big, `${bytes(free)} free `, h("small", {}, `of ${bytes(total || before + ours + free)}`));
      put(meter, h("i", { class: "before", style: `flex: ${before}` }),
        ours ? h("i", { class: "ours", style: `flex: ${ours}` }) : null, h("i", { class: "free", style: `flex: ${free}` }));
      meter.setAttribute("aria-label", `${bytes(before)} used before this run, ${bytes(ours)} added since it started, ${bytes(free)} free`);
      put(legend, swatch("--before", `before this run, ${bytes(before)}`, true),
        swatch("--s1", `since this run started, +${bytes(ours)}`, true), swatch("--grid", `free, ${bytes(free)}`, true));
      // When the volume fills at the pace so far; said only while it matters.
      const elapsed = last(used.x) - used.x[0];
      const left = added > 0 && elapsed > 0 ? (free / added) * elapsed : Infinity;
      const telling = now.status === "RUNNING" && left < 30 * 86400e3;
      const about = left < 3600e3 ? `${Math.max(1, Math.round(left / 60e3))} min`
        : left < 48 * 3600e3 ? `${Math.round(left / 3600e3)} h` : `${Math.round(left / 86400e3)} days`;
      setText(pace, telling ? `Full in about ${about} at this pace.` : "");
      pace.classList.toggle("soon", telling && left < 2 * 3600e3);
    }, [p.chart]);
  };

  const build = () => {
    parts.forEach((p) => p.destroy());
    parts = [];
    const kids = layout.gpus.flatMap(gpuCards);
    const machine = [];
    if (layout.cores.length) machine.push(cpuCard());
    if (layout.memory.used) machine.push(memoryCard());
    if (layout.network.received || layout.network.sent) machine.push(networkCard());
    if (machine.length) {
      const sys = now.system || {}, facts = [];
      if (layout.cores.length) facts.push(`${layout.cores.length} cores`);
      if ((sys.memory || {}).virt) facts.push(`${bytes(sys.memory.virt)} memory`);
      kids.push(h("h2", {}, "Machine", h("span", { class: "sub" }, facts.join(", "))), ...machine);
    }
    if (layout.disk.used) kids.push(diskCard());
    if (!kids.length && !now.series.some((s) => s.kind === "METRIC" && groupOf(s.name) === "sys")) {
      kids.push(h("div", { class: "span" }, emptyState(now.status === "RUNNING"
        ? "Waiting for the first system metrics…" : "This run did not log any system metrics.")));
    }
    put(mount, ...kids);
  };
  const paint = (run) => {
    now = run;
    layout = systemLayout(run);
    const key = [...layout.claimed].sort().join("|") || `none:${run.status}`;
    if (key !== built) { built = key; build(); }
  };
  paint(run);
  others.update(run, false);  // it was laid out before this knew which series are its own
  return {
    event(ev) {
      others.event(ev);  // appends the new points to what is held, for every series
      if (ev.type !== "metrics") return;
      for (const part of parts) if (part.names.some((n) => n in ev.points)) part.redraw();
    },
    reset() {
      others.reset();
    },
    update(run, live) {
      paint(run);
      const rest = others.update(run, live);
      return live ? Promise.all([rest, ...parts.map((p) => p.refresh())]) : rest;
    },
  };
}

// A stepped series (histograms, tables, media): one frame per logged step,
// with a slider to move through them. It follows the newest step until the
// slider is moved, then holds that step. A frame is drawn only when the step
// on screen changes, never because a poll brought the same data back.
function stepped(render) {
  let items = [];
  let follow = true;
  let shown;
  const id = (item) => item.id ?? `${item.step}:${item.time}`;
  const range = h("input", { type: "range", min: "0", max: "0", value: "0", "aria-label": "Step" });
  const label = h("span", { class: "num" });
  const el = h("div", { class: "slider" }, range, label);
  const show = () => {
    const item = items[+range.value];
    el.hidden = items.length < 2;
    if (!item) { shown = undefined; setText(label, ""); return; }
    setText(label, `step ${fmtStep(item.step)}`);
    if (id(item) === shown) return;
    shown = id(item);
    render(item);
  };
  range.addEventListener("input", () => { follow = +range.value === items.length - 1; show(); });
  return {
    el,
    reset() {
      shown = undefined;
      follow = true;
    },
    set(next) {
      const held = items[+range.value];
      items = next;
      range.max = String(Math.max(0, items.length - 1));
      if (follow || !held) range.value = range.max;
      else {
        // Long series are thinned on read, so the held step can drop out of
        // the window; stay on the closest one that is still there.
        let at = items.findIndex((it) => id(it) === id(held));
        if (at < 0 && items.length) at = items.reduce((best, it, i) =>
          Math.abs(it.step - held.step) < Math.abs(items[best].step - held.step) ? i : best, 0);
        range.value = String(Math.max(0, at));
      }
      show();
    },
  };
}

function dataCard(current, series) {
  const run = current();
  const note = h("div", { class: "note" });
  let frame, redraw = () => {}, ro;
  if (series.kind === "HISTOGRAM") {
    frame = h("canvas", { role: "img", "aria-label": `Histogram of ${series.name}` });
    let last = null;
    redraw = (d) => { last = d; drawHistogram(frame, d); };
    ro = new ResizeObserver(() => last && drawHistogram(frame, last));
    ro.observe(frame);
  } else {
    const table = dataTable();
    frame = table.el;
    redraw = table.update;
  }
  // Bodies can be large (a table with long text is easily 100 KB a step), so
  // a load asks only for the ones it lacks, newest first within a budget;
  // a step picked on the slider that is not here yet is fetched on its own.
  const bodies = new Map();
  let newest = 0, wanted = null, settle = 0, req = 0;
  const steps = stepped((entry) => {
    wanted = entry.id;
    clearTimeout(settle);
    if (bodies.has(entry.id)) {
      frame.removeAttribute("aria-busy");
      return redraw(bodies.get(entry.id) || {});
    }
    // Dragging the slider passes over every step on the way. Only one it
    // rests on is worth a request; the ones in between are skipped.
    frame.setAttribute("aria-busy", "true");
    const mine = req;
    settle = setTimeout(() => {
      track(settled(`/api/runs/${run.id}/data?${q([["name", series.name], ["entry", entry.id]])}`, current()))
        .then((r) => {
          if (mine !== req) return;
          bodies.set(entry.id, r.entry.data);
          if (wanted === entry.id) redraw(r.entry.data || {});
        })
        .catch(handleError)
        .finally(() => { if (mine === req && wanted === entry.id) frame.removeAttribute("aria-busy"); });
    }, SETTLE_MS);
  });
  const el = gridCard(series.name, "card chart",
    h("span", { class: "latest" }, series.kind === "HISTOGRAM" ? "histogram" : "table"), frame, steps.el, note);
  const reset = () => {
    req++;
    clearTimeout(settle);
    bodies.clear();
    newest = 0;
    wanted = null;
    frame.removeAttribute("aria-busy");
    steps.reset();
  };
  const load = async () => {
    const mine = ++req;
    const r = await settled(`/api/runs/${run.id}/data?${q([["name", series.name], ["limit", 64],
      ["budget", 262144], ["after", newest]])}`, current());
    if (mine !== req) return;
    const ids = new Set(r.entries.map((e) => e.id));
    for (const id of bodies.keys()) if (!ids.has(id)) bodies.delete(id);
    for (const e of r.entries) {
      if ("data" in e) bodies.set(e.id, e.data);
      newest = Math.max(newest, e.id);
    }
    steps.set(r.entries);
    if (!r.entries.length) redraw({});
    setText(note, r.total > r.entries.length ? `showing ${r.entries.length} of ${r.total} logged steps` : "");
  };
  return { el, load, reset, destroy: () => { req++; clearTimeout(settle); if (ro) ro.disconnect(); } };
}

// A logged mlop.Table. Numbers are right-aligned in tabular figures, text is
// left-aligned and cut to one line; hovering a cut cell shows all of it (see
// peek). The scroll box persists across steps, so moving the slider keeps the
// rows and columns you were looking at in view.
const TABLE_ROWS = 500;
const SETTLE_MS = 150;  // how long the step slider must rest before its step is fetched

function dataTable() {
  const scroller = h("div", { class: "datatable", tabindex: "0", role: "region", "aria-label": "Table" });
  const note = h("div", { class: "note" });
  const el = h("div", {}, scroller, note);
  const update = (d) => {
    const all = Array.isArray(d.table) ? d.table : [];
    const rows = all.slice(0, TABLE_ROWS).map((r) => (Array.isArray(r) ? r : [r]));
    const cols = Array.isArray(d.col) ? d.col : null;
    const names = Array.isArray(d.row) ? d.row : null;
    const width = Math.max(cols ? cols.length : 0, 0, ...rows.map((r) => r.length));
    const numeric = Array.from({ length: width }, (_, j) =>
      rows.some((r) => typeof r[j] === "number") && rows.every((r) => r[j] == null || typeof r[j] === "number"));
    const span = Array.from({ length: width }, (_, j) => j);
    const table = h("table", {},
      cols ? h("thead", {}, h("tr", {},
        names ? h("th", { class: "corner" }) : null,
        span.map((j) => h("th", { class: numeric[j] ? "n clip" : "clip", scope: "col" }, cols[j] ? String(cols[j].name) : "")),
        h("th", { class: "fill" }))) : null,
      h("tbody", {}, rows.map((r, i) => h("tr", {},
        names ? h("th", { class: "clip", scope: "row" }, names[i] ? String(names[i].name) : "") : null,
        span.map((j) => tableCell(r[j], numeric[j])),
        h("td", { class: "fill" })))));
    const { scrollTop, scrollLeft } = scroller;
    put(scroller, table);
    scroller.scrollTop = scrollTop;
    scroller.scrollLeft = scrollLeft;
    setText(note, all.length > TABLE_ROWS ? `showing the first ${TABLE_ROWS} of ${all.length.toLocaleString()} rows` : "");
  };
  return { el, update };
}

function tableCell(v, numeric) {
  const align = numeric ? "n" : "";
  if (v == null) return h("td", { class: `${align} muted` }, "–");
  if (typeof v === "number") {
    const text = Number.isInteger(v) ? String(v) : fmt(v);
    return h("td", { class: align || "num", "data-full": text === String(v) ? null : String(v) }, text);
  }
  const text = typeof v === "object" ? JSON.stringify(v) : String(v);
  // Cells long enough to be cut get a tab stop, so the full text is reachable by keyboard too.
  return h("td", { class: "clip", tabindex: text.length > 40 ? "0" : null }, text);
}

function runMedia(run, body) {
  let now = run;  // the run as of the latest poll
  const cards = new Set();
  const grid = h("div", { class: "grid" });
  const makeCard = (series) => {
    const frame = h("div", { class: "frame" });
    const caption = h("div", { class: "note" });
    let shown = null, req = 0;
    const steps = stepped(async (f) => {
      shown = f.id;
      const url = `/api/files/${f.id}`;
      setText(caption, `${f.name} · ${bytes(f.size)}`);
      if (series.kind === "IMAGE") put(frame, h("img", { src: url, alt: `${series.name} at step ${f.step}`, loading: "lazy" }));
      else if (series.kind === "AUDIO") put(frame, h("audio", { src: url, controls: true, preload: "metadata" }));
      else if (series.kind === "VIDEO") put(frame, h("video", { src: url, controls: true, preload: "metadata" }));
      else if (series.kind === "TEXT" && f.size < 262144) {
        const pre = h("pre", {}, "…");
        put(frame, pre);
        const res = await fetch(url, { credentials: "same-origin" });
        if (shown === f.id) pre.textContent = await res.text();
      } else put(frame, h("a", { href: url, download: f.name }, `Download ${f.name}`));
    });
    const el = gridCard(series.name, "card media", null, frame, steps.el, caption);
    const refresh = lazily(el, async () => {
      const mine = ++req;
      const r = await settled(`/api/runs/${run.id}/files?${q([["name", series.name]])}`, now);
      if (mine !== req) return;
      steps.set(r.files);
      if (!r.files.length) {
        shown = null;
        put(frame);
        setText(caption, "upload in progress…");
      }
    });
    const part = { el, refresh, reset() { req++; shown = null; steps.reset(); }, destroy() { req++; refresh.stop(); cards.delete(part); } };
    cards.add(part);
    return part;
  };
  const paint = (run) => {
    now = run;
    reconcile(grid, run.series.filter((s) => MEDIA.includes(s.kind)), (s) => s.name, makeCard);
  };
  put(body, grid);
  paint(run);
  return {
    event(ev) {
      if (ev.type === "files") cards.forEach((c) => c.refresh().catch(handleError));
    },
    reset() {
      cards.forEach((c) => c.reset());
    },
    update(run, live) {
      paint(run);
      return live ? Promise.all([...cards].map((c) => c.refresh())) : null;
    },
  };
}

async function runLogs(run, body) {
  const box = h("div", { class: "logs", tabindex: "0", "aria-label": "Console output" });
  let last = 0;
  const add = (lines) => {
    const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    for (const l of lines) {
      last = l.id;
      box.append(h("div", { class: l.level },
        h("time", {}, new Date(l.time).toLocaleTimeString([], { hour12: false })), l.message));
    }
    while (box.childElementCount > 5000) box.firstElementChild.remove();
    if (stick) box.scrollTop = box.scrollHeight;
  };
  const first = (await settled(`/api/runs/${run.id}/logs?limit=1000`, run)).lines;
  put(body, 
    run.log_lines > first.length ? h("p", { class: "muted" }, `Showing the last ${first.length} of ${run.log_lines.toLocaleString()} lines.`) : null,
    box);
  add(first);
  box.scrollTop = box.scrollHeight;
  return async () => add((await api(`/api/runs/${run.id}/logs?${q([["after", last], ["limit", 2000]])}`)).lines);
}

async function runModel(run, body) {
  const { graph } = await settled(`/api/runs/${run.id}/graph`, run);
  const nodes = Object.entries((graph && graph.nodes) || {});
  put(body, h("div", { class: "card pad tree" }, nodes.map(([name, n]) => {
    const params = Object.values(n.params || {}).reduce((sum, shape) =>
      sum + (Array.isArray(shape) ? shape.reduce((a, b) => a * b, 1) : 0), 0);
    return h("div", { style: `padding-left:${Math.max(0, (n.depth || 0)) * 18}px` },
      name === "." ? "(model)" : name.split(".").pop(),
      h("span", { class: "t" }, [n.type, params ? `${params.toLocaleString()} params` : null].filter(Boolean).join(" · ")));
  })));
}

function kv(obj) {
  return h("dl", { class: "kv" }, Object.entries(obj).filter(([, v]) => v != null && v !== "").map(([k, v]) => [
    h("dt", {}, k), h("dd", { class: typeof v === "object" ? "mono" : "" }, typeof v === "object" ? JSON.stringify(v) : String(v))]));
}

function runOverview(run, body) {
  let rendered = "";
  const formatDiff = (diff) => {
    if (!diff || typeof diff !== "object") return "";
    return Object.entries(diff)
      .map(([k, v]) => (v && typeof v === "object" && "to" in v ? `${k}: ${JSON.stringify(v.from)} → ${JSON.stringify(v.to)}` : `${k}: ${JSON.stringify(v)}`))
      .join(", ");
  };
  const render = (run) => {
    const key = JSON.stringify({
      status: run.status, stalled: run.stalled, finished_at: run.finished_at,
      series: run.series.length, log_lines: run.log_lines, alerts: run.alerts,
      config: run.config, system: run.system, status_meta: run.status_meta,
      resumes: run.resumes, client_id: run.client_id,
    });
    if (key === rendered) return;
    rendered = key;
    const sys = run.system || {};
    const git = sys.git || {};
    const gpus = ((sys.gpu || {}).nvidia || {}).devices || [];
    const trace = run.status_meta && (run.status_meta.trace || run.status_meta.message);
    const resumes = Array.isArray(run.resumes) ? run.resumes : [];
    put(body,
      run.alerts.length ? h("div", {}, h("h2", { style: "margin-top:0" }, "Alerts"), h("div", { class: "card tablewrap" }, h("table", {}, h("tbody", {},
        run.alerts.map((a) => h("tr", {}, h("td", { class: "muted" }, new Date(a.time).toLocaleString()),
          h("td", {}, h("b", {}, a.level)), h("td", {}, a.title), h("td", {}, a.body))))))) : null,
      resumes.length ? h("div", {}, h("h2", { style: run.alerts.length ? "" : "margin-top:0" }, "Resumes"), h("div", { class: "card tablewrap" }, h("table", {},
        h("thead", {}, h("tr", {}, h("th", {}, "Time"), h("th", {}, "Previous status"), h("th", {}, "Rewind step"), h("th", {}, "Host"), h("th", {}, "Config changes"))),
        h("tbody", {}, resumes.map((r) => h("tr", {},
          h("td", { class: "muted" }, new Date(r.time).toLocaleString()),
          h("td", {}, r.previous_status || ""),
          h("td", { class: "num" }, r.rewind_step != null ? fmtStep(r.rewind_step) : "–"),
          h("td", { class: "muted" }, r.host || ""),
          h("td", { class: "mono clip" }, formatDiff(r.config_diff)))))))) : null,
      trace ? h("div", {}, h("h2", {}, "Exit"), h("div", { class: "card pad" }, h("pre", {}, trace))) : null,
      h("div", { class: "cols", style: "margin-top:14px" },
        h("div", { class: "card pad" }, h("h2", { style: "margin-top:0" }, "Run"), kv({
          id: run.id, "client id": run.client_id, project: run.project,
          status: run.stalled ? "FAILED (no heartbeat; resumes if the client returns)" : run.status,
          started: new Date(run.created_at).toLocaleString(),
          finished: run.finished_at ? new Date(run.finished_at).toLocaleString() : null,
          duration: runDuration(run), series: run.series.length, "log lines": run.log_lines,
          resumes: resumes.length || null,
        })),
        h("div", { class: "card pad" }, h("h2", { style: "margin-top:0" }, "Config"),
          run.config && Object.keys(run.config).length ? kv(run.config) : h("span", { class: "muted" }, "No config was passed to mlop.init().")),
        h("div", { class: "card pad" }, h("h2", { style: "margin-top:0" }, "Machine"), kv({
          host: (sys.platform || {}).node, os: [(sys.platform || {}).system, (sys.platform || {}).release].filter(Boolean).join(" "),
          arch: (sys.platform || {}).machine,
          cpu: sys.cpu ? `${sys.cpu.physical || "?"} cores / ${sys.cpu.virtual || "?"} threads` : null,
          memory: sys.memory ? bytes(sys.memory.virt) : null,
          gpu: gpus.length ? gpus.map((g) => g.name).join(", ") : null,
          command: ((sys.process || {}).cmdline || []).join(" "),
        })),
        git.commit ? h("div", { class: "card pad" }, h("h2", { style: "margin-top:0" }, "Git"), kv({
          branch: git.branch, commit: git.commit, dirty: git.dirty ? "yes, uncommitted changes" : "no", remote: git.url,
        })) : null),
      git.diff && git.diff.head ? h("div", {}, h("h2", {}, "Uncommitted changes"), h("div", { class: "logs" }, h("pre", {}, git.diff.head))) : null,
      sys.requirements ? h("details", { style: "margin-top:20px" }, h("summary", { class: "muted" }, `${sys.requirements.length} Python packages`),
        h("div", { class: "logs", style: "margin-top:8px" }, h("pre", {}, sys.requirements.slice().sort().join("\n")))) : null);
  };
  render(run);
  return { update: (next) => render(next) };
}

let revealed = null;  // the secret of a key just created or rotated

async function viewSettings() {
  setCrumbs(["Settings"]);
  session = null;
  const me = await who();
  const head = [
    h("div", { class: "head" }, h("h1", {}, "Settings"), h("span", { class: "grow" }),
      me.auth ? h("button", { onclick: async () => { await api("/api/logout", { method: "POST" }); showLogin(); } }, "Sign out") : null),
    h("h2", { style: "margin-top:0" }, "Connect a training script"),
    h("div", { class: "card pad" }, h("pre", {},
      `pip install git+https://github.com/yych42/mini-mlop.git\nexport MINI_MLOP_URL=${me.url}\n${me.auth ? "mini-mlop login   # paste an API key once per machine\n" : ""}`)),
  ];
  if (me.access !== "admin") {
    // Keys, the assistant's provider and storage are for admin keys.
    put(view, head, h("h2", {}, "This key"),
      h("div", { class: "card pad" }, kv({ name: me.key, access: me.access, project: me.project || "all projects" }),
        h("p", { class: "muted" }, "Server settings and API keys are managed with an admin key.")));
    return;
  }
  const [keys, stats, projects] = await Promise.all([api("/api/keys"), api("/api/stats"), api("/api/projects")]);
  const assistant = await agentSettings(me);
  // A key just created or rotated: shown once, above the list, then forgotten.
  const fresh = h("div"), failed = h("div");
  if (revealed) {
    const k = revealed;
    revealed = null;
    put(fresh, h("div", { class: "card pad", style: "margin-bottom:12px" },
      h("b", {}, `Key "${k.name}" ${k.rotated ? "rotated" : "created"}`),
      ` (${k.access}, ${k.project || "all projects"}). Copy it now; it is not shown again.`,
      k.rotated ? " The old secret no longer works: update every script and machine that used it." : null,
      k.current ? " This browser is now signed in with the new secret." : null,
      h("div", { class: "keybox" }, k.key)));
  }
  const name = h("input", { type: "text", placeholder: "Key name, e.g. laptop", "aria-label": "Key name", maxlength: "64" });
  const access = h("select", { "aria-label": "Access" },
    h("option", { value: "admin" }, "Admin: everything"),
    h("option", { value: "write" }, "Write: log, stop and delete runs"),
    h("option", { value: "read" }, "Read: view and query only"));
  const scope = h("input", { type: "text", placeholder: "All projects", "aria-label": "Project", list: "key-projects", maxlength: "200" });
  const syncAccess = () => {
    const bound = !!scope.value.trim();
    access.options[0].disabled = bound;  // admin keys are never tied to a project
    if (bound && access.value === "admin") access.value = "write";
  };
  scope.addEventListener("input", syncAccess);
  put(view, 
    head,
    h("h2", {}, "API keys"),
    me.auth ? null : h("p", { class: "error" }, "Authentication is disabled (--no-auth): anyone who can reach this server can read and write. Keys are not checked."),
    fresh,
    h("div", { class: "card tablewrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Name"), h("th", {}, "Key"), h("th", {}, "Access"), h("th", {}, "Project"), h("th", {}, "Created"), h("th", {}, "Last used"), h("th", {}))),
      h("tbody", {}, keys.keys.map((k) => h("tr", {},
        h("td", {}, k.name, k.id === keys.current ? h("span", { class: "muted" }, "  (this session)") : null),
        h("td", { class: "mono" }, k.hint),
        h("td", {}, k.access),
        h("td", { class: k.project ? "" : "muted" }, k.project || "all"),
        h("td", { class: "muted" }, new Date(k.created_at).toLocaleDateString()),
        h("td", { class: "muted" }, k.last_used_at ? ago(k.last_used_at) : "never"),
        h("td", { class: "actions" },
          h("button", { onclick: async () => {
            const own = k.id === keys.current ? " This browser will switch to the new secret." : "";
            if (!confirm(`Rotate key "${k.name}"? It gets a new secret and the old one stops working at once; ` +
              `scripts and machines using it must be given the new one.${own}`)) return;
            revealed = { ...(await api(`/api/keys/${k.id}/rotate`, { method: "POST" })), rotated: true };
            route();
          } }, "Rotate"),
          k.id === keys.current ? null : h("button", { class: "danger", onclick: async () => {
            if (!confirm(`Revoke key "${k.name}"? Scripts using it will stop being able to log.`)) return;
            await api(`/api/keys/${k.id}`, { method: "DELETE" });
            route();
          } }, "Revoke"))))))),
    h("form", { class: "row", style: "margin-top:12px", onsubmit: async (e) => {
      e.preventDefault();
      try {
        revealed = await api("/api/keys", { method: "POST", body: { name: name.value.trim() || "unnamed", access: access.value, project: scope.value.trim() } });
        route();
      } catch (ex) {
        put(failed, h("p", { class: "error" }, ex.message));
      }
    } }, name, scope, h("datalist", { id: "key-projects" }, projects.projects.map((p) => h("option", { value: p.name }))),
      access, h("button", { class: "primary", type: "submit" }, "Create key")),
    h("p", { class: "muted" }, "Name a project to limit a key to it: the key can then log to, read and ask about that project only. " +
      "Give teammates and training jobs their own keys, and agents a read key. " +
      "Rotate a key to replace its secret, for example the first key, whose secret was printed in the server log."),
    failed,
    assistant,
    h("h2", {}, "Storage"),
    h("div", { class: "card pad" }, kv({
      projects: stats.projects, runs: stats.runs, database: bytes(stats.db_bytes),
      "uploaded files": bytes(stats.file_bytes), version: me.version,
    })));
}

// -- SQL console: the same open-ended interface agents use ---------------------
let lastSql = "";

async function viewQuery() {
  setCrumbs(["Query"]);
  const schema = await api("/api/query/schema");
  const input = h("textarea", { class: "sql mono", rows: 7, spellcheck: "false", "aria-label": "SQL query",
    placeholder: "SELECT id, project, name, status FROM runs ORDER BY id DESC" });
  input.value = lastSql || schema.examples[0].sql;
  const status = h("span", { class: "muted" });
  const out = h("div");
  const runButton = h("button", { class: "primary", type: "submit" }, "Run");

  async function run() {
    lastSql = input.value;
    runButton.disabled = true;
    status.textContent = "Running…";
    try {
      const r = await api("/api/query", { method: "POST", body: { sql: input.value, limit: 1000 } });
      status.textContent = `${r.row_count} row${r.row_count === 1 ? "" : "s"}` +
        (r.truncated ? " (truncated; add LIMIT or aggregate)" : "") + ` · ${r.elapsed_ms} ms`;
      put(out, r.rows.length
        ? h("div", { class: "card tablewrap results" }, h("table", {},
            h("thead", {}, h("tr", {}, r.columns.map((c) => h("th", {}, c)))),
            h("tbody", {}, r.rows.map((row) => h("tr", {}, row.map((v) =>
              h("td", { class: typeof v === "number" ? "num mono" : "mono" }, v === null ? h("span", { class: "muted" }, "null") : String(v))))))))
        : h("p", { class: "muted" }, "No rows."));
    } catch (e) {
      if (e instanceof Unauthorized) return showLogin();
      status.textContent = "";
      put(out, h("div", { class: "error" }, e.message));
    } finally {
      runButton.disabled = false;
    }
  }

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); run(); }
  });
  put(view,
    h("div", { class: "head" }, h("h1", {}, "Query")),
    h("p", { class: "muted" }, "Read-only SQL over everything this server stores. Agents and scripts use the same interface at ",
      h("code", {}, "POST /api/query"), "; ", h("code", {}, "GET /api/query/schema"), " describes it."),
    h("div", { class: "querygrid" },
      h("div", {},
        h("form", { onsubmit: (e) => { e.preventDefault(); run(); } },
          input,
          h("div", { class: "queryrow" }, runButton, h("span", { class: "muted" }, "Ctrl/⌘ + Enter"), h("span", { class: "grow" }), status)),
        out),
      h("aside", {},
        h("h2", {}, "Tables"),
        schema.tables.map((t) => h("details", {},
          h("summary", {}, h("code", {}, t.name), " ", h("span", { class: "muted" }, t.description)),
          h("ul", { class: "cols" }, t.columns.map(([name, type, note]) =>
            h("li", {}, h("code", {}, name), " ", h("span", { class: "muted" }, type.toLowerCase() + (note ? ` · ${note}` : ""))))))),
        h("h2", {}, "Examples"),
        h("ul", { class: "examples" }, schema.examples.map((ex) =>
          h("li", {}, h("button", { type: "button", onclick: () => { input.value = ex.sql; input.focus(); } }, ex.question)))),
        h("h2", {}, "Notes"),
        h("ul", { class: "cols" }, schema.notes.map((n) => h("li", { class: "muted" }, n))))));
}

// -- peek: the whole of a cut-off cell ----------------------------------------
// Any element with class "clip" that is cut off, or that carries data-full
// (e.g. a number shown rounded), opens a popover with its full text on hover
// or keyboard focus. The popover stays while the pointer is over it, so long
// text can be scrolled, selected and copied. Wired once, by delegation, so
// cells drawn later need nothing of their own.
const peek = (() => {
  const box = document.getElementById("peek");
  let owner = null, showing = 0, hiding = 0;
  const wants = (el) => el && (el.dataset.full != null || el.scrollWidth > el.clientWidth + 1);
  const cancel = () => { clearTimeout(showing); clearTimeout(hiding); };
  function show(el) {
    cancel();
    owner = el;
    box.textContent = el.dataset.full ?? el.textContent;
    box.hidden = false;
    box.scrollTop = 0;
    const r = el.getBoundingClientRect();
    const w = box.offsetWidth, ht = box.offsetHeight;
    const below = r.bottom + 4, above = r.top - ht - 4;
    box.style.left = `${Math.max(8, Math.min(r.left, innerWidth - w - 8))}px`;
    box.style.top = `${below + ht <= innerHeight - 8 || above < 8 ? Math.max(8, Math.min(below, innerHeight - ht - 8)) : above}px`;
  }
  function hide() {
    cancel();
    owner = null;
    box.hidden = true;
  }
  const later = () => { clearTimeout(hiding); hiding = setTimeout(hide, 180); };
  document.addEventListener("pointerover", (e) => {
    if (box.contains(e.target)) return clearTimeout(hiding);
    const el = e.target.closest && e.target.closest(".clip, [data-full]");
    if (el && el === owner) return clearTimeout(hiding);
    clearTimeout(showing);
    if (wants(el)) showing = setTimeout(() => show(el), owner ? 0 : 280);
    else if (owner) later();
  });
  document.addEventListener("pointerleave", () => owner && later());
  document.addEventListener("focusin", (e) => {
    const el = e.target.closest && e.target.closest(".clip, [data-full]");
    if (wants(el)) show(el);
    else if (owner && !box.contains(e.target)) hide();
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && owner) hide(); });
  // The popover is pinned to where the cell was; once the page moves, it is wrong.
  document.addEventListener("scroll", (e) => { if (owner && !box.contains(e.target)) hide(); }, true);
  return { hide };
})();

// -- router ------------------------------------------------------------------
async function route() {
  const mine = ++generation;
  cleanups.splice(0).forEach((fn) => fn());
  document.getElementById("tooltip").hidden = true;
  peek.hide();
  window.dispatchEvent(new Event("routechange"));
  const parts = location.pathname.split("/").filter(Boolean).map(decodeURIComponent);
  const mount = (view = h("div"));
  // The current page stays (faded) until the next one has drawn something,
  // and the title sweeps until the next one has finished loading.
  root.setAttribute("aria-busy", "true");
  loading.begin();
  const attach = new MutationObserver(() => {
    attach.disconnect();
    if (mine === generation) { put(root, mount); root.removeAttribute("aria-busy"); }
  });
  attach.observe(mount, { childList: true });
  try {
    if (parts[0] === "projects" && parts[1]) await viewProject(parts[1]);
    else if (parts[0] === "runs" && /^\d+$/.test(parts[1] || "")) await viewRun(+parts[1], parts[2]);
    else if (parts[0] === "settings") await viewSettings();
    else if (parts[0] === "query") await viewQuery();
    else await viewProjects();
  } catch (e) {
    attach.disconnect();
    if (mine !== generation) return;
    if (e instanceof Unauthorized) return showLogin();
    setCrumbs();
    put(root, mount);
    put(view, emptyState(e.message, h("p", {}, h("a", { href: "/" }, "Back to projects"))));
  } finally {
    // Hand over to the cards: they start their first loads when they are
    // seen on screen, a frame or two after the view is attached. Ending a
    // little later keeps the sweep going from page to data without a break.
    requestAnimationFrame(() => requestAnimationFrame(() => loading.end()));
    if (mine === generation) root.removeAttribute("aria-busy");
  }
}

initAgent({ h, put, api, who, Unauthorized, onUnauthorized: () => showLogin() });
// Pages have real addresses (/runs/8), so the server knows which one is being
// asked for and can send its data along. Moving between them stays in the
// page: links and navigate() change the address without a reload.
function navigate(path, { replace = false } = {}) {
  if (path === location.pathname + location.search) return route();
  history[replace ? "replaceState" : "pushState"](null, "", path);
  window.scrollTo(0, 0);
  return route();
}

document.addEventListener("click", (e) => {
  if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  const a = e.target.closest && e.target.closest("a[href]");
  if (!a || a.target || a.hasAttribute("download") || a.origin !== location.origin) return;
  if (a.getAttribute("href").startsWith("#") || a.pathname.startsWith("/api/")) return;
  e.preventDefault();
  navigate(a.pathname + a.search);
});
window.addEventListener("popstate", route);
// Addresses used to live after a "#"; old links and bookmarks still work.
if (location.hash.startsWith("#/")) history.replaceState(null, "", location.hash.slice(1));
route();
