import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage } from './browser.mjs';

const LONG = 'x'.repeat(400);

const open = (run, opts = {}) => async () => {
  const page = await openPage({ variant: 'full', ...opts });
  try {
    await run(page);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
};

const trigger = (page, where, style, tip) => page.eval(`(() => {
  const b = document.createElement('button');
  b.dataset.tip = ${JSON.stringify(tip)};
  b.textContent = 'T';
  b.style.cssText = ${JSON.stringify(style)};
  ${where}.appendChild(b);
  b.id = 'probe';
  return true;
})()`);

const shown = (page) => page.eval(`(() => {
  const t = document.getElementById('probe');
  showTip(t);
  const el = document.getElementById('tip');
  const r = el.getBoundingClientRect();
  const q = t.getBoundingClientRect();
  const cs = getComputedStyle(el);
  return { r: r.toJSON(), q: q.toJSON(), ws: cs.whiteSpace, ow: cs.overflowWrap, w: innerWidth, h: innerHeight };
})()`);

test('a tip of 400 characters with no space wraps within 360px and the viewport', open(async (page) => {
  await trigger(page, 'document.body', 'position:fixed;left:700px;top:300px', LONG);
  const t = await shown(page);

  assert.equal(t.ws, 'pre-wrap');
  assert.equal(t.ow, 'anywhere');
  assert.ok(t.r.width <= Math.min(360, t.w - 16), `width ${t.r.width}`);
  assert.ok(t.r.left >= 0 && t.r.top >= 0 && t.r.right <= t.w && t.r.bottom <= t.h, 'the tip lies inside the viewport');
}));

test('a tip on a narrow viewport keeps 8px on each side', open(async (page) => {
  await page.resize(300, 700);
  await trigger(page, 'document.body', 'position:fixed;left:200px;top:300px', LONG);
  const t = await shown(page);

  assert.ok(t.r.width <= 284, `width ${t.r.width}`);
  assert.ok(t.r.left >= 8 && t.r.right <= t.w - 8, 'the tip keeps its margin');
}));

test('a tip on a top-bar trigger is centred under it', open(async (page) => {
  await trigger(page, "document.getElementById('top')", 'position:fixed;left:600px;top:10px', 'Decisions');
  const t = await shown(page);

  assert.ok(Math.abs(t.r.left + t.r.width / 2 - (t.q.left + t.q.width / 2)) <= 1);
  assert.ok(t.r.top >= t.q.bottom);
}));

test('a top-bar tip at the viewport edge is clamped 8px inside it', open(async (page) => {
  await trigger(page, "document.getElementById('top')", 'position:fixed;left:0;top:10px', 'a tip wider than its trigger');
  const t = await shown(page);

  assert.equal(t.r.left, 8);
}));

test('a tip whose trigger sits 20px above the viewport bottom is drawn above it', open(async (page) => {
  await trigger(page, 'document.body', 'position:fixed;left:700px;bottom:20px', 'one\ntwo\nthree');
  const t = await shown(page);

  assert.ok(t.r.bottom <= t.q.top, `tip bottom ${t.r.bottom} against trigger top ${t.q.top}`);
  assert.ok(t.r.bottom <= t.h);
}));

test('a disabled button reads the faint colour on white and keeps full opacity', open(async (page) => {
  const css = await page.eval(`(() => {
    const b = document.createElement('button');
    b.className = 'btn';
    b.disabled = true;
    document.body.appendChild(b);
    const s = getComputedStyle(b);
    const probe = document.createElement('i');
    probe.style.color = getComputedStyle(document.documentElement).getPropertyValue('--faint');
    document.body.appendChild(probe);
    return { color: s.color, faint: getComputedStyle(probe).color, bg: s.backgroundColor, cursor: s.cursor, opacity: s.opacity, token: getComputedStyle(document.documentElement).getPropertyValue('--faint').trim() };
  })()`);

  assert.equal(css.token, '#9BA1A8');
  assert.equal(css.color, css.faint);
  assert.equal(css.bg, 'rgb(255, 255, 255)');
  assert.equal(css.cursor, 'not-allowed');
  assert.equal(css.opacity, '1');
}));

test('a disabled primary button reads as disabled with a readable label', open(async (page) => {
  const css = await page.eval(`(() => {
    const b = document.createElement('button');
    b.className = 'btn primary';
    b.disabled = true;
    document.body.appendChild(b);
    const s = getComputedStyle(b);
    return { bg: s.backgroundColor, color: s.color, border: s.borderTopColor };
  })()`);

  assert.equal(css.bg, 'rgb(238, 240, 242)');
  assert.equal(css.color, 'rgb(155, 161, 168)');
  assert.notEqual(css.border, css.color);
}));
