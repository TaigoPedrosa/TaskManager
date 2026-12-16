import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage } from './browser.mjs';
import { loadPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;
const waiting = (page) => page.eval(`${qa('.col[data-col="waiting"] .card')}.map((c) => c.dataset.id)`);
const route = (page) => page.eval('JSON.stringify(route)').then(JSON.parse);

const FAILED = 'S1-P1-failing';
const PAIR = 'decision-D1';

async function withPage(data, fn) {
  const page = await openPage({ data });
  try {
    await fn(page);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
}

const full = () => structuredClone(seeded('full'));

// The seeded decision raised about the failure names the task as subject.
const withOtherSubject = () => {
  const data = full();
  data.estate.decisions.find((d) => d.id === PAIR).subject = 'S1-P1-held';
  return data;
};

test('Waiting on you holds one card for the failed task and none for its open decision, with a needs Answer button', async () => {
  const data = full();
  assert.deepEqual(data.estate.decisions.find((d) => d.id === PAIR).holds, [FAILED]);
  await withPage(data, async (page) => {
    const ids = await waiting(page);
    assert.ok(ids.includes(FAILED));
    assert.ok(!ids.includes(PAIR));
    assert.equal(await page.eval(`${qa(`.card[data-id="${FAILED}"] .btn.sm.needs`)}.map((b) => b.textContent.trim())`).then(String), 'Answer');
    assert.equal(await page.eval(`${qa(`.card[data-id="${FAILED}"] .btn`)}.length`), 1);
  });
});

test('clicking Answer sets route.item to the decision and the panel shows it', async () => {
  await withPage(full(), async (page) => {
    await page.click(`.card[data-id="${FAILED}"] .btn.needs`);
    assert.equal((await route(page)).item, PAIR);
    assert.equal(await page.eval(`getComputedStyle(${q('#panel')}).display`), 'flex');
    const question = full().estate.decisions.find((d) => d.id === PAIR).question;
    assert.ok((await page.eval(`${q('#panel')}.textContent`)).includes(question));
  });
});

test('Enter on a focused Answer button sets route.item to the decision', async () => {
  await withPage(full(), async (page) => {
    await page.eval(`${q(`.card[data-id="${FAILED}"] .btn.needs`)}.focus()`);
    await page.key('Enter');
    assert.equal((await route(page)).item, PAIR);
  });
});

test('waitingItems holds the folded pair once and the favicon dot shows while the decision is open', () => {
  const page = loadPage({ url: '/now' });
  page.socket.open();
  const data = full();
  data.estate.nodes['S1-P1-held'] = { ...data.estate.nodes['S1-P1-held'], status: 'READY', sched: [] };
  data.estate.runs = data.estate.runs.filter((r) => r.node !== 'S1-P1-held');
  data.estate.decisions.find((d) => d.id === 'decision-keep').state = 'answered';
  page.socket.message({ type: 'snapshot', re: 1, hash: 'h0', estate: data.estate, windows: {}, bodies: {} });
  const mine = JSON.parse(page.run(`JSON.stringify(waitingItems().filter((x) => x.dec?.id === '${PAIR}' || x.t?.id === '${FAILED}').map((x) => x.dec?.id ?? x.t.id))`));
  assert.deepEqual(mine, [FAILED]);
  assert.equal(page.run('waitingItems().length'), 1);
  const href = decodeURIComponent(page.$('#fav').getAttribute('href'));
  assert.ok(href.includes('<circle'), 'the dot is drawn');
});

test('an open decision that holds the failed task under another subject keeps its own card and the task has no Answer button', async () => {
  await withPage(withOtherSubject(), async (page) => {
    const ids = await waiting(page);
    assert.ok(ids.includes(FAILED) && ids.includes(PAIR));
    assert.equal(await page.eval(`${qa(`.card[data-id="${FAILED}"] .btn`)}.length`), 0);
  });
});

test('once the decision is answered the failed task card has no Answer button', async () => {
  const data = full();
  data.estate.decisions.find((d) => d.id === PAIR).state = 'answered';
  await withPage(data, async (page) => {
    assert.ok((await waiting(page)).includes(FAILED));
    assert.equal(await page.eval(`${qa(`.card[data-id="${FAILED}"] .btn`)}.length`), 0);
  });
});
