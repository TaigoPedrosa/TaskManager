import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage } from './browser.mjs';
import { loadPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;

async function withPage(opts, fn) {
  const page = await openPage(opts);
  try {
    await fn(page);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
}

const states = (page) => page.eval(`JSON.stringify(Object.fromEntries(['S1-P1-owed', 'S1-P1-investigating', 'S1-P1-failing'].map((id) => [id, taskState(store.estate.nodes[id])])))`).then(JSON.parse);

test('taskState reads a FAILED node with an investigation planned or running as work in flight', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    assert.deepEqual(await states(page), { 'S1-P1-owed': 'queued-investigate', 'S1-P1-investigating': 'investigate', 'S1-P1-failing': 'failed' });
    assert.equal(await page.eval(`MDL_RUNNING.includes('investigate')`), true);
    const live = await page.eval(`(() => { const n = { ...store.estate.nodes['S1-P1-owed'], sched: [[5, 'investigate', 'running']] }; return taskState(n); })()`);
    assert.equal(live, 'investigate');
  });
});

test('the Now board lists the owed and the running investigation, and holds only the failure the owner has', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    const ids = (col) => page.eval(`[...document.querySelectorAll('.col[data-col="${col}"] .card')].map((c) => c.dataset.id)`);
    const fix = await ids('fix');
    assert.ok(fix.includes('S1-P1-owed') && fix.includes('S1-P1-investigating'), fix.join());
    const waiting = await ids('waiting');
    assert.ok(waiting.includes('S1-P1-failing'));
    assert.ok(!waiting.includes('S1-P1-owed') && !waiting.includes('S1-P1-investigating'));
  });
});

test('the Now board lists a plan and a spec owing or running an investigation', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    const board = await page.eval(`(() => {
      const E = structuredClone(store.estate);
      E.nodes['S1-P1'].status = 'FAILED';
      E.nodes['S1-P1'].sched = [[5, 'investigate', 'planned']];
      E.nodes.S1.status = 'INVESTIGATING';
      E.nodes.S1.sched = [[5, 'investigate', 'running']];
      E.runs.push({ id: 'h99', node: 'S1', step: 'investigate', start: '2026-12-02T00:00:00+00:00', end: null, outcome: 'running' });
      const b = nwBoard(E);
      return JSON.stringify({ fix: b.fix.map((x) => [x.t.id, x.st]), waiting: b.waiting.filter((x) => x.t).map((x) => x.t.id) });
    })()`).then(JSON.parse);
    assert.deepEqual(board.fix.filter(([id]) => id === 'S1' || id === 'S1-P1').sort(), [['S1', 'investigate'], ['S1-P1', 'queued-investigate']]);
    assert.ok(!board.waiting.includes('S1') && !board.waiting.includes('S1-P1'));
  });
});

test('a container owing or running an investigation reads as it on the Map', async () => {
  await withPage({ variant: 'full' }, async (page) => {
    const out = await page.eval(`(() => {
      const E = structuredClone(store.estate);
      E.nodes['S1-P1'].status = 'FAILED';
      E.nodes['S1-P1'].sched = [[5, 'investigate', 'planned']];
      return nodeState(E.nodes['S1-P1'], E);
    })()`);
    assert.equal(out, 'queued-investigate');
  });
});

test('the item panel shows investigations and resume_at for a node that has them, and nothing for one that has not', async () => {
  const { estate } = seeded('full');
  assert.equal(estate.nodes['S1-P1-owed'].resume_at, 'READY');
  await withPage({ variant: 'full', path: '/#/now?item=S1-P1-owed' }, async (page) => {
    const facts = await page.eval(`${q('.facts')}.textContent`);
    assert.match(facts, /Investigations\s*0/);
    assert.match(facts, /Resumes at\s*READY/);
  });
  await withPage({ variant: 'full', path: '/#/now?item=S1-P1-ready' }, async (page) => {
    assert.equal(await page.eval(`[...document.querySelectorAll('.facts .k')].some((k) => k.textContent === 'Investigations')`), false);
  });
});

test('the investigate step draws a chip with a label and a colour from tokens.css', async () => {
  await withPage({ variant: 'full', path: '/#/now?item=S1-P1-investigating' }, async (page) => {
    const chip = await page.eval(`(() => { const h = document.createElement('div'); h.innerHTML = stateChip('investigate'); document.body.append(h); return JSON.stringify({ text: h.textContent.trim(), color: getComputedStyle(h.querySelector('.ic')).color, held: (() => { const p = document.createElement('i'); p.style.color = 'var(--held)'; document.body.append(p); return getComputedStyle(p).color; })() }); })()`).then(JSON.parse);
    assert.equal(chip.text, 'Investigate');
    assert.equal(chip.color, chip.held);
  });
});

function notified(nodes) {
  const notes = [];
  const sockets = [];
  const page = loadPage({
    url: '/now',
    fetch: async () => undefined,
    beforeScripts(w) {
      w.Notification = class {
        static permission = 'granted';
        constructor(title) {
          notes.push(title);
        }
      };
      const Socket = w.WebSocket;
      w.WebSocket = class extends Socket {
        constructor(url) {
          super(url);
          sockets.push(this);
        }
      };
      w.setTimeout = () => 0;
    },
  });
  page.run('renderNow = () => {};');
  const [socket] = sockets;
  socket.open();
  const ids = new Set(nodes.map((n) => n.id));
  const held = Object.fromEntries(Object.entries(seeded('full').estate.nodes).map(([id, n]) => [id, ids.has(id) ? { ...n, status: 'READY', sched: [] } : n]));
  const estate = { meta: { estate: 'e', now: '2026-01-01T00:00:00+00:00', hash: 'h0', specs: [] }, nodes: held, runs: [], decisions: [] };
  socket.message({ type: 'snapshot', re: 1, hash: 'h0', estate, windows: {}, bodies: {} });
  page.run('store.setNotify(true)');
  socket.message({ type: 'update', re: null, hash: 'h9', items: nodes.map((node) => ({ op: 'node', node })) });
  return notes;
}

test('the store raises the failed notification only for a FAILED task with no investigation owed or running', () => {
  const { nodes } = seeded('full').estate;
  const notes = notified(['S1-P1-owed', 'S1-P1-investigating', 'S1-P1-failing'].map((id) => nodes[id]));
  assert.deepEqual(notes, ['S1-P1-failing failed']);
});
