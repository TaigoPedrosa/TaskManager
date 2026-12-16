import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

async function open(data, route) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  return openPage({ html: page, path: route });
}

const toasts = (page) => page.eval(`[...document.querySelectorAll('#toast-root .toast')].map((e) => e.textContent)`);

// A hand-written decision: the seed holds no open one with the options this test names.
function withDecision() {
  const data = structuredClone(seeded('full'));
  data.estate.decisions = [{
    id: 'decision-pick', slug: 'pick', question: 'Which one?', state: 'open', raised: data.estate.meta.now, context: '',
    options: [['x', 'Alpha', 'First', false], ['y', 'Beta', 'Second', true]], custom: true, chosen: null, text: '',
    rationale: '', by: '', at: null, withdrawn_reason: '', attachments: [], holds: [], subject: null, spec: null, previous: null,
  }];
  return data;
}

test('a confirming toast draws one status toast with the check, the v4 look, and a second replaces it', async () => {
  const page = await open(seeded('full'), '/#/now');
  try {
    await page.eval(`toast('Set x', { ok: true }); toast('Set y', { ok: true })`);
    assert.deepEqual(await toasts(page), ['Set y']);
    const m = await page.eval(`(() => {
      const el = document.querySelector('#toast-root .toast');
      const s = getComputedStyle(el);
      const r = el.getBoundingClientRect();
      return { role: el.getAttribute('role'), live: el.getAttribute('aria-live'), icon: el.querySelector('svg.i') !== null,
        bg: s.backgroundColor, color: s.color, size: s.fontSize, radius: s.borderRadius, pad: s.padding, max: s.maxWidth,
        centre: Math.abs((r.left + r.right) / 2 - innerWidth / 2), bottom: innerHeight - r.bottom };
    })()`);
    assert.deepEqual({ ...m, centre: m.centre < 1, bottom: m.bottom > 0 && m.bottom < 80 }, {
      role: 'status', live: 'polite', icon: true, bg: 'rgb(27, 31, 35)', color: 'rgb(255, 255, 255)', size: '13px', radius: '8px',
      pad: '10px 14px', max: `${Math.min(480, 1440 - 32)}px`, centre: true, bottom: true,
    });
    assert.equal(await page.eval(`getComputedStyle(document.querySelector('.toast')).animationDuration`), '0.15s');
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('a refusal toast and a not-ok toast draw the same toast without the check', async () => {
  const page = await open(seeded('full'), '/#/now');
  try {
    await page.eval(`toast('No', { ok: false })`);
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('.toast')].map((e) => [e.textContent, e.querySelector('svg') === null, e.getAttribute('role')])`), [['No', true, 'status']]);
    await page.eval(`refusalToast('Refused')`);
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('.toast')].map((e) => [e.textContent, e.querySelector('svg') === null, getComputedStyle(e).backgroundColor])`), [['Refused', true, 'rgb(27, 31, 35)']]);
    await page.eval(`refusalToast({ a: 1 })`);
    assert.deepEqual(await toasts(page), ['{"a":1}']);
  } finally {
    await page.close();
  }
});

test('a toast is removed 4 s after it shows', async () => {
  const page = await open(seeded('full'), '/#/now');
  try {
    await page.eval(`globalThis.timers = []; const real = window.setTimeout; window.setTimeout = (fn, ms, ...a) => { timers.push([fn, ms]); return real(() => {}, 0); };`);
    await page.eval(`toast('Set x', { ok: true })`);
    assert.equal(await page.eval('timers.length'), 1);
    assert.equal(await page.eval('timers[0][1]'), 4000);
    assert.deepEqual(await toasts(page), ['Set x']);
    await page.eval('timers[0][0]()');
    assert.deepEqual(await toasts(page), []);
  } finally {
    await page.close();
  }
});

test('answering with an option confirms with its label, a custom answer with Other', async () => {
  const page = await open(withDecision(), '/#/decisions?item=decision-pick');
  try {
    await page.eval(`store.answer = () => Promise.resolve(true)`);
    await page.click('#pbody [data-dc="answer"]');
    await waitFor(() => page.eval(`document.querySelector('.toast')`), 'the confirmation');
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('.toast')].map((e) => [e.textContent, e.querySelector('svg') !== null])`), [['Answered with Beta', true]]);
  } finally {
    await page.close();
  }
  const other = await open(withDecision(), '/#/decisions?item=decision-pick');
  try {
    await other.eval(`store.answer = () => Promise.resolve(true)`);
    await other.click('#pbody [data-o="__other"]');
    await other.eval(`(() => { const e = document.querySelector('#pbody [data-dc-field="text"]'); e.value = 'Mine'; e.dispatchEvent(new Event('input', { bubbles: true })); })()`);
    await other.click('#pbody [data-dc="answer"]');
    await waitFor(() => other.eval(`document.querySelector('.toast')`), 'the confirmation');
    assert.deepEqual(await toasts(other), ['Answered with Other']);
  } finally {
    await other.close();
  }
});

test('a refused answer shows the refusal and no Answered with', async () => {
  const page = await open(withDecision(), '/#/decisions?item=decision-pick');
  try {
    await page.eval(`window.fetch = async () => new Response(JSON.stringify({ detail: 'decision is not open' }), { status: 409 });`);
    await page.click('#pbody [data-dc="answer"]');
    await waitFor(() => page.eval(`document.querySelector('.toast')`), 'the refusal');
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('.toast')].map((e) => [e.textContent, e.querySelector('svg') === null])`), [['decision is not open', true]]);
  } finally {
    await page.close();
  }
});
