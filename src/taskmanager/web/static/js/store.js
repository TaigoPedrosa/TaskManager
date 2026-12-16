// The estate document (`estate.py`) and its event windows, kept current over the `/ws` v2 frames
// `live.py` sends, or read once from `window.STATIC_DATA` in an export, which has no server.
const store = (() => {
  const WINDOWS = ['timeline', 'item'];
  const MAX_WATCH = 200;
  // `events.py` MAX_EVENTS: a window holds at most this many events, newest first.
  const MAX_EVENTS = 5000;
  const BACKOFF_FIRST_MS = 1000;
  const BACKOFF_MAX_MS = 30000;
  // A decision stored before the repo `/` was replaced keeps it in its id, so an id is a path of
  // segments; only a segment that climbs out of the route is refused.
  const segments = (id) => (typeof id === 'string' ? id.split('/') : []);
  const isPath = (id) => segments(id).every((p) => p && p !== '.' && p !== '..');
  const STATIC = window.STATIC_DATA;

  const listeners = [];
  const asked = {};
  let watched = [];
  let bodies = {};
  let socket = null;
  let attempts = 0;
  let frameId = 0;
  let anchor = 0;

  const cmp = (x, y) => (x < y ? -1 : x > y ? 1 : 0);
  // The orders `build_estate` sorts runs and decisions in.
  const byStart = (a, b) =>
    Date.parse(a.start) - Date.parse(b.start) || cmp(a.id[0], b.id[0]) || a.id.slice(1) - b.id.slice(1);
  const byStarted = (a, b) => Date.parse(a.started_at) - Date.parse(b.started_at) || cmp(a.id, b.id);
  const byRaised = (a, b) => Date.parse(b.raised) - Date.parse(a.raised) || cmp(b.id, a.id);

  function emit() {
    listeners.forEach((fn) => fn());
  }

  function raise(title, body) {
    if (s.notify) new Notification(title, { body });
  }

  function upsert(key, item, order) {
    const list = s.estate[key];
    const i = list.findIndex((x) => x.id === item.id);
    const prev = list[i];
    if (prev) {
      list[i] = item;
    } else {
      list.push(item);
      list.sort(order);
    }
    return prev;
  }

  function bodyOf(id) {
    bodies[id] ??= { sections: [] };
    return bodies[id];
  }

  const OPS = {
    node({ node }) {
      const prev = s.estate.nodes[node.id];
      s.estate.nodes[node.id] = node;
      if (node.status === 'FAILED' && prev?.status !== 'FAILED' && !node.sched?.some((x) => x[1] === 'investigate' && x[2] !== 'done')) raise(`${node.id} failed`, node.title);
    },
    run({ run }) {
      const prev = upsert('runs', run, byStart);
      if (run.outcome === 'held' && prev?.outcome !== 'held') raise(`${run.node} held`, run.step);
    },
    decision({ decision }) {
      const prev = upsert('decisions', decision, byRaised);
      if (decision.state === 'open' && prev?.state !== 'open') raise(decision.question, decision.id);
    },
    merge({ merge }) {
      upsert('merges', merge, byStarted);
    },
    meta({ meta }) {
      s.estate.meta = meta;
      anchor = Date.now();
    },
    drop({ kind, id }) {
      if (kind === 'node') delete s.estate.nodes[id];
      else s.estate[`${kind}s`] = s.estate[`${kind}s`].filter((x) => x.id !== id);
    },
    window({ name, events, total }) {
      s.windows[name] = { events, total };
    },
    event({ names, event }) {
      for (const name of names) {
        const w = s.windows[name];
        w.events.unshift(event);
        if (w.events.length > MAX_EVENTS) w.events.pop();
        w.total += 1;
      }
    },
    body({ id, part, value }) {
      bodyOf(id)[part] = value;
    },
    section({ id, key, section }) {
      const body = bodyOf(id);
      const rest = body.sections.filter((x) => x.key !== key);
      body.sections = section ? [...rest, { key, ...section }].sort((a, b) => a.ordinal - b.ordinal) : rest;
    },
  };

  function apply(frame) {
    // A frame of another build may carry ops this page has no handler for.
    if (frame.bundle !== window.BUNDLE) {
      if (!reloading) location.reload();
      reloading = true;
      return;
    }
    if (frame.type === 'snapshot') {
      s.estate = frame.estate;
      s.windows = frame.windows;
      bodies = frame.bodies;
      anchor = Date.now();
      refused = 0;
    } else if (frame.type === 'update') {
      try {
        frame.items.forEach((item) => {
          if (!OPS[item.op]) throw new Error(`no handler for op ${item.op}`);
          OPS[item.op](item);
        });
        // A `meta` op comes only when a field other than `now` and `hash` moved.
        s.estate.meta.hash = frame.hash;
      } catch (err) {
        // An op that threw midway leaves the estate part-applied; only a snapshot makes it whole.
        console.error(err);
        subscribe(true);
      }
    } else {
      // The socket stays open after an error answer; a subscribe that failed leaves the session
      // with nothing sent, so it asks again, backing off as a reconnect does while the server
      // keeps failing.
      if (frame.type === 'error') setTimeout(() => subscribe(true), Math.min(BACKOFF_MAX_MS, BACKOFF_FIRST_MS * 2 ** refused++));
      return;
    }
    s.lastUpdate = Date.now();
    emit();
  }

  let reloading = false;

  // Error answers since the last snapshot.
  let refused = 0;

  function subscribe(reset) {
    if (socket?.readyState !== 1) return;
    socket.send(JSON.stringify({ type: 'subscribe', id: ++frameId, reset, watch: watched, windows: asked }));
  }

  function connect() {
    socket = new WebSocket(`${location.protocol.replace('http', 'ws')}//${location.host}/ws`);
    socket.onopen = () => {
      attempts = 0;
      s.online = true;
      subscribe(true);
    };
    socket.onmessage = (message) => apply(JSON.parse(message.data));
    socket.onclose = () => {
      s.online = false;
      emit();
      setTimeout(connect, Math.min(BACKOFF_MAX_MS, BACKOFF_FIRST_MS * 2 ** attempts++));
    };
  }

  // `in_window` (`events.py`) over the export's events.
  function under(id, root) {
    for (let at = id; at; at = s.estate.nodes[at]?.parent) if (at === root) return true;
    return false;
  }

  // A node's spec is its root; `target` is the branch it lands on, not its spec.
  function specOf(id) {
    if (!(id in s.estate.nodes)) return s.estate.decisions.find((d) => d.id === id)?.spec;
    while (s.estate.nodes[id].parent) id = s.estate.nodes[id].parent;
    return id;
  }

  function inWindow(e, w) {
    const t = Date.parse(e.t);
    if (w.from && t < Date.parse(w.from)) return false;
    if (w.to && t > Date.parse(w.to)) return false;
    if (w.node && !(w.subtree ? under(e.node, w.node) : e.node === w.node)) return false;
    if (w.types?.length && !w.types.includes(e.type)) return false;
    return !w.specs?.length || w.specs.includes(specOf(e.node));
  }

  function staticWindow(w) {
    const events = STATIC.events.events.filter((e) => inWindow(e, w));
    return { events: events.slice(0, MAX_EVENTS), total: events.length };
  }

  // FastAPI's own 422 carries a list of errors; a proxy's error page carries no JSON at all.
  async function refusal(res) {
    const answer = await res.json().catch(() => ({}));
    const d = answer.detail;
    return typeof d === 'string' ? d : Array.isArray(d) ? d.map((e) => e.msg).join('; ') : `HTTP ${res.status}`;
  }

  async function write(method, base, id, tail, body) {
    let detail;
    try {
      if (!isPath(id)) throw new Error(`${id} is not a node id`);
      const res = await fetch(`${base}/${segments(id).map(encodeURIComponent).join('/')}${tail}`, {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (res.ok) return true;
      detail = await refusal(res);
    } catch (err) {
      detail = err.message;
    }
    refusalToast(detail);
    return false;
  }

  const s = {
    estate: null,
    windows: {},
    online: false,
    lastUpdate: null,
    // `meta.now` is frozen at the frame that set it; the page's own clock carries it on from there.
    now: () => Date.parse(s.estate.meta.now) + (STATIC ? 0 : Date.now() - anchor),
    notify: false,
    on(fn) {
      listeners.push(fn);
    },
    body: (id) => bodies[id],
    watch(ids) {
      if (ids.length > MAX_WATCH) throw new RangeError(`at most ${MAX_WATCH} watched ids`);
      watched = [...ids];
      if (STATIC) return;
      bodies = Object.fromEntries(Object.entries(bodies).filter(([id]) => watched.includes(id)));
      subscribe(false);
    },
    setWindow(name, window) {
      if (!WINDOWS.includes(name)) throw new RangeError(`no window named ${name}`);
      asked[name] = window;
      if (!STATIC) return subscribe(false);
      s.windows[name] = staticWindow(window);
      Promise.resolve().then(emit);
    },
    async event(id) {
      const pool = STATIC ? STATIC.events.events : Object.values(s.windows).flatMap((w) => w.events);
      const found = pool.find((e) => e.id === id);
      if (found || STATIC) return found ?? null;
      const res = await fetch(`/api/events?id=${encodeURIComponent(id)}`);
      return res.ok ? res.json() : null;
    },
    async setNotify(on) {
      if (on && window.Notification?.permission !== 'granted') {
        on = (await window.Notification?.requestPermission()) === 'granted';
      }
      s.notify = on;
      return on;
    },
    answer: (id, { option, text, rationale }) =>
      write('POST', '/api/decisions', id, '/answer', { option, text, rationale }),
    withdraw: (id, reason) => write('POST', '/api/decisions', id, '/withdraw', { reason }),
    reopen: (id) => write('POST', '/api/decisions', id, '/reopen', {}),
    // The settings document, read again each call.
    async config() {
      try {
        const res = await fetch('/api/config');
        return res.ok ? { doc: await res.json() } : { error: await refusal(res) };
      } catch (err) {
        return { error: err.message };
      }
    },
    // A key holds dots and no slash, so it is one path segment; a refusal is the caller's to draw.
    async setConfig(key, value) {
      try {
        const res = await fetch(`/api/config/${encodeURIComponent(key)}`, {
          method: value === null ? 'DELETE' : 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(value === null ? {} : { value }),
        });
        return res.ok ? { ok: true } : { ok: false, detail: await refusal(res) };
      } catch (err) {
        return { ok: false, detail: err.message };
      }
    },
    takeBack: (nodeId) => write('DELETE', '/api/nodes', nodeId, '/lease', {}),
  };

  if (STATIC) {
    s.estate = STATIC.estate;
    bodies = STATIC.bodies;
  } else {
    connect();
  }
  return s;
})();
