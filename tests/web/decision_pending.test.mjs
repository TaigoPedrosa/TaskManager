import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const ID = 'decision-keep';

async function open() {
  const html = servedPage();
  const at = html.indexOf('<script');
  const data = JSON.stringify(seeded('full')).replaceAll('<', '\\u003c');
  const page = await openPage({ html: `${html.slice(0, at)}<script>window.STATIC_DATA = ${data};</script>${html.slice(at)}`, path: `/#/decisions?item=${ID}` });
  await page.eval(`globalThis.sent = []; globalThis.gate = []; window.fetch = (url, init) => new Promise((resolve) => { sent.push([url, init.method]); gate.push(resolve); });`);
  return page;
}

const settle = (page, status = 200, body = {}) => page.eval(`gate.shift()(new Response(JSON.stringify(${JSON.stringify(body)}), { status: ${status} }))`);
const land = (page, patch) => page.eval(`Object.assign(store.estate.decisions.find((d) => d.id === '${ID}'), ${JSON.stringify(patch)}); draw();`);
const mark = (page, where) => page.eval(`${q(`${where} .pend`)}?.getAttribute('aria-label') ?? null`);

test('while the answer is in flight the clicked button is busy, the rest is disabled and a second click sends nothing', async () => {
  const page = await open();
  try {
    await page.click('#pbody [data-dc="answer"]');
    await waitFor(() => page.eval('sent.length === 1'), 'the POST');
    assert.equal(await page.eval(`${q('#pbody [data-dc="answer"]')}.getAttribute('aria-busy')`), 'true');
    assert.equal(await page.eval(`${q('#pbody [data-dc="answer"]')}.disabled`), true);
    assert.equal(await page.eval(`${q('#pbody [data-dc="answer"]')}.querySelector('svg.dcspin') !== null`), true);
    assert.equal(await page.eval(`${q('#pbody [data-dc="wd"]')}.disabled`), true);
    assert.equal(await page.eval(`${q('#pbody [data-dc-field="rat"]')}.disabled`), true);
    await page.eval(`${q('#pbody [data-dc="answer"]')}.click(); ${q('#pbody [data-dc="wd"]')}.click()`);
    assert.equal(await page.eval('sent.length'), 1);
    assert.equal(await page.eval(`DC.form['${ID}']?.wd ?? false`), false, 'the other controls do nothing');
    await settle(page);
  } finally {
    await page.close();
  }
});

test('after the POST succeeds the row and the panel show the pending mark until the update changes the decision', async () => {
  const page = await open();
  try {
    await page.click('#pbody [data-dc="answer"]');
    await waitFor(() => page.eval('sent.length === 1'), 'the POST');
    assert.equal(await mark(page, `.drow[data-id="${ID}"]`), null, 'not before the POST succeeds');
    await page.eval('new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))');
    await settle(page);
    await waitFor(() => mark(page, `.drow[data-id="${ID}"]`), 'the row mark');
    assert.equal(await mark(page, `.drow[data-id="${ID}"]`), 'answering');
    assert.equal(await mark(page, '#pbody .dtitle'), 'answering');
    assert.equal(await page.eval(`${q('#pbody [data-dc="answer"]')}.getAttribute('aria-busy')`), null);
    assert.equal(await page.eval(`document.activeElement === ${q('#pbody [data-dc="answer"]')}`), true, 'focus stays until the update lands');
    await page.eval(`${q('#pbody [data-dc="answer"]')}.click()`);
    assert.equal(await page.eval('sent.length'), 1, 'no second write while the update is awaited');
    await land(page, { state: 'answered', chosen: 'keep', at: new Date().toISOString(), by: 'owner' });
    await waitFor(() => page.eval(`document.activeElement?.classList.contains('dtitle')`), 'focus to move');
    assert.equal(await mark(page, `.drow[data-id="${ID}"]`), null);
    assert.equal(await mark(page, '#pbody .dtitle'), null);
  } finally {
    await page.close();
  }
});

test('a refused write restores every control, keeps what was typed and shows the toast', async () => {
  const page = await open();
  try {
    await page.eval(`(() => { const e = document.querySelector('#pbody [data-dc-field="rat"]'); e.value = 'Typed'; e.dispatchEvent(new Event('input', { bubbles: true })); })()`);
    await page.click('#pbody [data-dc="answer"]');
    await waitFor(() => page.eval('sent.length === 1'), 'the POST');
    await settle(page, 409, { detail: 'not open' });
    await waitFor(() => page.eval(`document.querySelector('.toast')`), 'the toast');
    assert.equal(await page.eval(`${q('#pbody [data-dc="answer"]')}.disabled`), false);
    assert.equal(await page.eval(`${q('#pbody [data-dc="answer"]')}.hasAttribute('aria-busy')`), false);
    assert.equal(await page.eval(`${q('#pbody [data-dc="answer"]')}.querySelector('.dcspin')`), null);
    assert.equal(await page.eval(`${q('#pbody [data-dc="wd"]')}.disabled`), false);
    assert.equal(await page.eval(`${q('#pbody [data-dc-field="rat"]')}.disabled`), false);
    assert.equal(await page.eval(`${q('#pbody [data-dc-field="rat"]')}.value`), 'Typed');
    assert.equal(await mark(page, `.drow[data-id="${ID}"]`), null);
    assert.equal(await page.eval(`document.activeElement === ${q('#pbody [data-dc="answer"]')}`), true, 'focus is back on the clicked button');
  } finally {
    await page.close();
  }
});

test('withdraw and reopen show their write in flight and name their pending state', async () => {
  const page = await open();
  try {
    await page.click('#pbody [data-dc="wd"]');
    await page.click('#pbody [data-dc="wdgo"]');
    await waitFor(() => page.eval('sent.length === 1'), 'the withdraw POST');
    assert.equal(await page.eval(`${q('#pbody [data-dc="wdgo"]')}.getAttribute('aria-busy')`), 'true');
    assert.equal(await page.eval(`${q('#pbody [data-dc="wdx"]')}.disabled`), true);
    await settle(page);
    await waitFor(() => mark(page, '#pbody .dtitle'), 'the mark');
    assert.equal(await mark(page, '#pbody .dtitle'), 'withdrawing');
    await land(page, { state: 'withdrawn', withdrawn_reason: '', at: new Date().toISOString(), by: 'owner' });
    await waitFor(() => page.eval(`${q('#pbody [data-dc="reopen"]')} !== null`), 'Reopen');
    await page.click('#pbody [data-dc="reopen"]');
    await waitFor(() => page.eval('sent.length === 2'), 'the reopen POST');
    assert.equal(await page.eval(`${q('#pbody [data-dc="reopen"]')}.getAttribute('aria-busy')`), 'true');
    await settle(page);
    await waitFor(() => mark(page, '#pbody .dtitle'), 'the mark');
    assert.equal(await mark(page, '#pbody .dtitle'), 'reopening');
    assert.equal(await mark(page, `.drow[data-id="${ID}"]`), 'reopening');
  } finally {
    await page.close();
  }
});
