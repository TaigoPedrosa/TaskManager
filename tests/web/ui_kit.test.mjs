import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { loadPage, key } from './dom.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const STATIC = path.join(here, '../../src/taskmanager/web/static');

function kit(width = 1440) {
  const page = loadPage({ url: '/now' });
  page.window.innerWidth = width;
  const mount = (html) => {
    const host = page.document.createElement('div');
    host.innerHTML = html;
    page.document.body.appendChild(host);
    return host;
  };
  const button = (rect) => {
    const b = page.document.createElement('button');
    b.rect = rect;
    page.document.body.appendChild(b);
    return b;
  };
  const eventOn = (el, type, init) => el.dispatchEvent(new page.window.Event(type, init));
  return { page, mount, button, eventOn, run: (code) => page.run(code) };
}

test('esc escapes each of & < > " and the apostrophe', () => {
  const { run } = kit();
  assert.equal(run(`esc('&<>"\\'')`), '&amp;&lt;&gt;&quot;&#39;');
  assert.equal(run('esc(null)'), '');
  assert.equal(run('esc(0)'), '0');
});

function chrome() {
  const found = [process.env.TM_CHROME, 'google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser'].filter(Boolean);
  for (const bin of found) {
    try {
      execFileSync(bin, ['--version'], { stdio: 'ignore' });
      return bin;
    } catch { /* try the next one */ }
  }
  throw new Error('no Chrome binary found');
}

// Runs the vendored marked and DOMPurify with kit.js's md in a real document, which sanitising needs.
function inChrome(sources) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ui-kit-'));
  try {
    const read = (...p) => fs.readFileSync(path.join(STATIC, ...p), 'utf8');
    const page = `<!DOCTYPE html><html><head><script>${read('vendor', 'marked.min.js')}</script>
<script>${read('vendor', 'purify.min.js')}</script><script>${read('js', 'kit.js')}</script></head><body><div id="out"></div>
<script>
  const sources = ${JSON.stringify(sources).replace(/</g, '\\u003c')};
  const out = document.getElementById('out');
  out.innerHTML = sources.map(md).join('');
  setTimeout(() => {
    const result = { html: out.innerHTML, scripts: out.querySelectorAll('script').length, handlers: [...out.querySelectorAll('*')].filter((e) => [...e.attributes].some((a) => /^on/i.test(a.name))).length, pwned: window.pwned ?? null };
    document.body.setAttribute('data-result', JSON.stringify(result));
  }, 300);
</script></body></html>`;
    const file = path.join(dir, 'md.html');
    fs.writeFileSync(file, page);
    // A Chrome that hangs is killed rather than left holding memory for the rest of the run.
    const dump = execFileSync(chrome(), ['--headless=new', '--no-sandbox', '--disable-gpu', `--user-data-dir=${path.join(dir, 'profile')}`,
      '--virtual-time-budget=3000', '--dump-dom', `file://${file}`], { encoding: 'utf8', maxBuffer: 1 << 26, timeout: 30000, killSignal: 'SIGKILL' });
    const m = dump.match(/data-result="([^"]*)"/);
    assert.ok(m, 'the page reported no result');
    return JSON.parse(m[1].replace(/&quot;/g, '"').replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>'));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test('md renders markdown and drops a script element and an onerror attribute from section text', () => {
  const result = inChrome([
    '**bold** and `code`',
    'before <script>window.pwned = 1</script> after',
    '<img src="x" onerror="window.pwned = 2">',
    '[go](javascript:window.pwned=3)',
  ]);
  assert.match(result.html, /<strong>bold<\/strong>/);
  assert.match(result.html, /<code>code<\/code>/);
  assert.equal(result.scripts, 0);
  assert.equal(result.handlers, 0);
  assert.equal(result.pwned, null);
  assert.doesNotMatch(result.html, /javascript:/);
});

test('md serves a relative image through /api/file and leaves absolute and /assets sources alone', () => {
  const result = inChrome(['![a](evidence/a.png)', '![b](https://h.test/b.png)', '![c](/assets/c.png)', '![d](data:image/png;base64,AAAA)']);
  const srcs = [...result.html.matchAll(/src="([^"]*)"/g)].map((m) => m[1]);
  assert.deepEqual(srcs, ['/api/file?path=evidence%2Fa.png', 'https://h.test/b.png', '/assets/c.png', 'data:image/png;base64,AAAA']);
});

test('an attachment list draws an image as a thumbnail from /assets and any other file as its name', () => {
  const { run } = kit();
  const list = [
    { asset: 'a b.png', name: 'shot.png', caption: 'A shot', mime: 'image/png', source: { state: 'fresh' } },
    { asset: 'f.txt', name: 'f.txt', mime: 'text/plain', source: { state: 'stale' } },
  ];
  const html = run(`attachmentRows(${JSON.stringify(list)})`);
  assert.deepEqual([...html.matchAll(/<img src="([^"]*)" alt="([^"]*)"/g)].map((m) => [m[1], m[2]]), [['/assets/a%20b.png', 'A shot']]);
  assert.match(html, /shot\.png/);
  assert.match(html, /f\.txt/);
});

test('an export draws an attachment thumbnail from its embedded data URI and none without one', () => {
  const page = loadPage({ url: '/now', beforeScripts: (w) => { w.STATIC_DATA = { estate: { meta: { now: '2026-01-01T00:00:00+00:00', specs: [] }, nodes: {}, runs: [], decisions: [] }, bodies: {}, events: { events: [] } }; } });
  const html = page.run(`attachmentRows([{ asset: 'a.png', name: 'a', mime: 'image/png', data_uri: 'data:image/png;base64,AAAA' }, { asset: 'b.png', name: 'b', mime: 'image/png' }])`);
  assert.deepEqual([...html.matchAll(/<img src="([^"]*)"/g)].map((m) => m[1]), ['data:image/png;base64,AAAA']);
});

test('md shows text escaped when no sanitiser works in the document, never raw markup', () => {
  const { run } = kit();
  const html = run(`md('<script>x</script><img src=x onerror=y>')`);
  assert.doesNotMatch(html, /<script|<img/);
  assert.match(html, /&lt;script&gt;x&lt;\/script&gt;/);
});

test('icons and state icons draw from the icon map, and a state icon is named', () => {
  const { run } = kit();
  const zap = run(`window.ICONS['zap']`);
  assert.ok(zap);
  assert.ok(run(`I('zap')`).includes(zap));
  assert.match(run(`I('zap', 's12')`), /class="i s12"/);
  assert.equal(run(`I('no-such-icon')`).includes('<path'), false);
  assert.equal(run(`SI('review')`).includes(run(`window.ICONS['eye']`)), true);
  assert.match(run(`SI('review')`), /role="img" aria-label="Review"/);
  assert.match(run(`SI('queued-merge')`), /aria-label="Queued"/);
  assert.match(run(`SI('waiting')`), /aria-label="Waiting on you"/);
  assert.doesNotMatch(run(`SI('review', 's14', '')`), /aria-label|role=/);
});

test('the run chip shows the tier icon and harness, a pinned route as the model, and nothing without an agent', () => {
  const { run } = kit();
  const icons = ['zap', 'sparkles', 'brain'].map((n) => run(`window.ICONS['${n}']`));
  assert.equal(new Set(icons).size, 3);
  for (const [tier, icon] of [['light', icons[0]], ['standard', icons[1]], ['strong', icons[2]]]) {
    const chip = run(`runChip(${JSON.stringify({ harness: 'claude', tier, route: tier, model: 'claude-x' })})`);
    assert.ok(chip.includes(icon), tier);
    assert.match(chip, /class="run h-claude"/);
    assert.match(chip, />claude<\/span>$/);
    assert.match(chip, /tabindex="0"/);
    assert.match(chip, new RegExp(`data-tip="claude-x\\n${tier} tier"`));
    for (const other of icons.filter((i) => i !== icon)) assert.ok(!chip.includes(other), tier);
  }
  const pinned = run(`runChip({ harness: 'claude', tier: null, route: 'claude-opus-9', model: null })`);
  assert.match(pinned, /data-tip="claude-opus-9"/);
  assert.ok(!pinned.includes(icons[0]) && !pinned.includes(icons[1]) && !pinned.includes(icons[2]));
  assert.match(run(`runChip({ harness: 'claude', tier: null, route: 'pinned-id', model: 'other' })`), /data-tip="pinned-id"/);
  assert.match(run(`runChip({ harness: 'claude', tier: 'light', route: 'light', model: null })`), /data-tip="model not recorded\nlight tier"/);
  assert.equal(run(`runChip({ harness: null, agent: null, tier: 'light', route: 'light' })`), '');
  assert.equal(run('runChip(null)'), '');
});

test('the run chip shows the model on hover and on keyboard focus, and hides it when they leave', () => {
  const { page, mount, eventOn, run } = kit();
  mount(run(`runChip({ harness: 'claude', tier: 'strong', route: 'strong', model: 'claude-opus-x' })`));
  const chip = page.$('.run');
  eventOn(chip, 'mouseover');
  const tip = page.$('#tip');
  assert.equal(tip.textContent, 'claude-opus-x\nstrong tier');
  assert.equal(tip.style.display, 'block');
  assert.equal(chip.getAttribute('aria-describedby'), 'tip');
  eventOn(page.document.body, 'mouseover');
  assert.equal(tip.style.display, 'none');
  eventOn(chip, 'focusin');
  assert.equal(tip.style.display, 'block');
  eventOn(chip, 'focusout');
  assert.equal(tip.style.display, 'none');
});

test('the tooltip opens on Enter and Space, stays on mouse-out, and closes on Escape and an outside click', () => {
  const { page, mount, eventOn, run } = kit();
  mount(run(`runChip({ harness: 'claude', tier: 'strong', route: 'strong', model: 'm' })`) + '<p id="away">x</p>');
  const chip = page.$('.run');
  chip.focus();
  for (const k of ['Enter', ' ']) {
    key(chip, k);
    assert.equal(page.$('#tip').style.display, 'block', k);
    eventOn(page.$('#away'), 'mouseover');
    assert.equal(page.$('#tip').style.display, 'block', `${k} pinned`);
    key(page.document.body, 'Escape');
    assert.equal(page.$('#tip').style.display, 'none', `${k} escape`);
    assert.equal(page.document.activeElement, chip);
  }
  chip.click();
  assert.equal(page.$('#tip').style.display, 'block');
  page.$('#away').click();
  assert.equal(page.$('#tip').style.display, 'none');
});

test('the tooltip stays inside a 375 px viewport', () => {
  const { page, mount, eventOn, run } = kit(375);
  page.document.measure = (el) => (el.id === 'tip' ? { width: 200, height: 40 } : null);
  mount(run(`runChip({ harness: 'claude', tier: 'strong', route: 'strong', model: 'm' })`));
  const chip = page.$('.run');
  chip.rect = { left: 300, top: 100, width: 60, height: 20 };
  eventOn(chip, 'mouseover');
  const tip = page.$('#tip');
  const left = parseFloat(tip.style.left);
  assert.ok(left >= 8 && left + 200 <= 375 - 8, `left ${left}`);
  assert.equal(parseFloat(tip.style.top), 126);
});

test('stateChip draws each state label verbatim and the Ready tone class on ready only', () => {
  const { page, mount, run } = kit();
  const labels = {
    implement: 'Implement', review: 'Review', fix: 'Fix', merge: 'Merge', 'wait-merge': 'Queued', 'queued-implement': 'Queued',
    'queued-review': 'Queued', 'queued-fix': 'Queued', 'queued-merge': 'Queued', waiting: 'Waiting on you', held: 'Held',
    failed: 'Failed', done: 'Done', ready: 'Ready', blocked: 'Blocked',
  };
  for (const [state, label] of Object.entries(labels)) {
    const host = mount(run(`stateChip('${state}')`));
    const chip = host.querySelector('.chip');
    assert.equal(chip.querySelector('.trunc').textContent, label, state);
    assert.equal(chip.classList.contains('rdy'), state === 'ready', state);
    assert.ok(chip.querySelector('svg.i'), state);
    assert.equal(chip.querySelector('[aria-label]'), null, `${state}: the text names it, not the icon`);
    host.remove();
  }
  const tokens = fs.readFileSync(path.join(STATIC, 'tokens.css'), 'utf8');
  for (const v of ['--ready-fg', '--ready-bg', '--ready-bd']) assert.match(tokens, new RegExp(`${v}:#`));
  assert.match(page.$('#kit-css').textContent, /\.chip\.rdy\{[^}]*var\(--ready-bg\)[^}]*var\(--ready-bd\)[^}]*var\(--ready-fg\)/);
});

test('the state tables name and draw Done, Abandoned, Superseded and Deferred, and every state icon is in the icon map', () => {
  const { page, mount, run } = kit();
  const icons = JSON.parse(fs.readFileSync(path.join(STATIC, 'icons.json'), 'utf8'));
  const ends = { done: ['Done', 'circle-check', '--done'], abandoned: ['Abandoned', 'circle-x', '--grey'], superseded: ['Superseded', 'arrow-right', '--grey'], deferred: ['Deferred', 'pause', '--grey'] };
  const css = page.$('#kit-css').textContent;
  for (const [state, [label, icon, colour]] of Object.entries(ends)) {
    const host = mount(run(`stateChip('${state}')`));
    const chip = host.querySelector('.chip');
    assert.equal(chip.querySelector('.trunc').textContent, label, state);
    assert.ok(chip.querySelector('svg.i').innerHTML === mount(run(`I('${icon}')`)).querySelector('svg.i').innerHTML, `${state} draws ${icon}`);
    assert.match(css, new RegExp(`\\.st-${state}[^{]*\\{color:var\\(${colour}\\)\\}`), state);
    host.remove();
  }
  for (const icon of Object.values(JSON.parse(run('JSON.stringify(STATE_ICON)')))) assert.ok(icon in icons, icon);
});

test('the wave label is the wave icon and the number', () => {
  const { page, mount, run } = kit();
  const host = mount(run('waveLabel(3)'));
  assert.equal(host.querySelector('.wv svg.i').outerHTML, mount(run(`I('waves')`)).querySelector('svg.i').outerHTML);
  assert.equal(host.querySelector('.wv').textContent.trim(), '3');
  assert.equal(mount(run('waveLabel([2, 3])')).querySelector('.wv').textContent.trim(), '2, 3');
  assert.equal(mount(run('waveLabel([2, 3, 4, 7])')).querySelector('.wv').textContent.trim(), '2–7');
  assert.equal(run('waveLabel([])'), '');
  assert.ok(page.$('.wv'));
});

function chipRow(ctx, count, rowWidth, chipWidth) {
  const { page, mount, run } = ctx;
  const host = mount(`<div class="chips">${Array.from({ length: count }, (_, i) => `<button class="chip" data-id="t${i}"><span>t${i}</span></button>`).join('')}</div>`);
  const row = host.querySelector('.chips');
  page.document.measure = (el) => {
    if (el === row) return { left: 0, top: 0, width: rowWidth, height: 24 };
    return { left: 0, top: 0, width: el.classList.contains('more') ? 40 : chipWidth, height: 24 };
  };
  run(`fitChips(document.querySelector('.chips'))`);
  return row;
}

test('a chip row shows the chips that fit and a +N chip that opens the full list', () => {
  const ctx = kit();
  const row = chipRow(ctx, 10, 400, 94);
  const shown = row.querySelectorAll('.chip:not(.more)').length;
  assert.equal(shown, 3);
  const more = row.querySelector('.chip.more');
  assert.equal(more.textContent, '+7');
  assert.equal(row.children.at(-1), more);
  more.rect = { left: 300, top: 10, width: 40, height: 24 };
  more.click();
  assert.deepEqual(ctx.page.$$('.pop .chip').map((c) => c.dataset.id), Array.from({ length: 10 }, (_, i) => `t${i}`));
  more.click();
  assert.equal(ctx.page.$('.pop'), null);
});

test('a chip row that fits has no +N chip, and a second fit restores the full row first', () => {
  const ctx = kit();
  const row = chipRow(ctx, 4, 400, 90);
  assert.equal(row.querySelector('.more'), null);
  assert.equal(row.children.length, 4);
  ctx.page.document.measure = (el) => ({ left: 0, top: 0, width: el === row ? 260 : el.classList.contains('more') ? 40 : 90, height: 24 });
  ctx.run(`fitChips(document.querySelector('.chips'))`);
  assert.equal(row.querySelector('.more').textContent, '+2');
  ctx.page.document.measure = (el) => ({ left: 0, top: 0, width: el === row ? 400 : 90, height: 24 });
  ctx.run(`fitChips(document.querySelector('.chips'))`);
  assert.equal(row.querySelector('.more'), null);
  assert.equal(row.children.length, 4);
});

function opens(ctx, trigger, open) {
  const popped = open();
  assert.ok(popped, 'opened');
  assert.equal(trigger.getAttribute('aria-expanded'), 'true');
  assert.ok(popped.contains(ctx.page.document.activeElement), 'focus moves into it');
  return popped;
}

const FILTER = `openFilter(globalThis.trigger, {
  groups: [['Spec', [['sp:S1', 'S1'], ['sp:S2', 'S2']]], ['State', [['st:ready', 'Ready', 'ready'], ['st:failed', 'Failed', 'failed']]], ['Harness', [['h:claude', 'claude']]]],
  on: { 'sp:S2': true }, onToggle: (k, v) => globalThis.calls.push(['toggle', k, v]), onClear: () => globalThis.calls.push(['clear']) })`;

function filterCtx(width = 1440) {
  const ctx = kit(width);
  ctx.page.run('globalThis.calls = []');
  const trigger = ctx.button({ left: 20, top: 10, width: 32, height: 32 });
  ctx.page.window.trigger = trigger;
  const calls = () => JSON.parse(ctx.run('JSON.stringify(calls)'));
  return { ...ctx, trigger, calls };
}

test('the filter card opens on click, lists each group with its checked options, and reports toggles and clear', () => {
  const ctx = filterCtx();
  const pop = opens(ctx, ctx.trigger, () => ctx.run(FILTER));
  assert.deepEqual(pop.querySelectorAll('h4').map((h) => h.textContent), ['Spec', 'State', 'Harness']);
  const boxes = pop.querySelectorAll('input[type="checkbox"]');
  assert.deepEqual(boxes.map((b) => [b.getAttribute('data-fk'), b.checked]), [['sp:S1', false], ['sp:S2', true], ['st:ready', false], ['st:failed', false], ['h:claude', false]]);
  boxes[0].checked = true;
  boxes[0].dispatchEvent(new ctx.page.window.Event('change'));
  boxes[1].checked = false;
  boxes[1].dispatchEvent(new ctx.page.window.Event('change'));
  assert.deepEqual(ctx.calls(), [['toggle', 'sp:S1', true], ['toggle', 'sp:S2', false]]);
  pop.querySelector('[data-clear]').click();
  assert.deepEqual(ctx.calls().at(-1), ['clear']);
  assert.equal(ctx.page.$('.pop'), null);
  assert.equal(ctx.page.document.activeElement, ctx.trigger);
});

test('the filter card closes on Done, Escape and an outside click, and each returns focus as it should', () => {
  const ctx = filterCtx();
  ctx.mount('<p id="away">x</p>');
  opens(ctx, ctx.trigger, () => ctx.run(FILTER));
  ctx.page.$('[data-done]').click();
  assert.equal(ctx.page.$('.pop'), null);
  assert.equal(ctx.page.document.activeElement, ctx.trigger);

  opens(ctx, ctx.trigger, () => ctx.run(FILTER));
  key(ctx.page.document.body, 'Escape');
  assert.equal(ctx.page.$('.pop'), null);
  assert.equal(ctx.trigger.getAttribute('aria-expanded'), 'false');
  assert.equal(ctx.page.document.activeElement, ctx.trigger);

  opens(ctx, ctx.trigger, () => ctx.run(FILTER));
  ctx.page.$('#away').focus();
  ctx.page.$('#away').click();
  assert.equal(ctx.page.$('.pop'), null);
  assert.equal(ctx.page.document.activeElement, ctx.page.$('#away'), 'an outside click keeps the focus it moved');

  opens(ctx, ctx.trigger, () => ctx.run(FILTER));
  ctx.page.$('.pop input').focus();
  ctx.page.$('#away').click();
  assert.equal(ctx.page.document.activeElement, ctx.trigger, 'focus left inside goes back to the trigger');

  opens(ctx, ctx.trigger, () => ctx.run(FILTER));
  assert.equal(ctx.run(FILTER), null, 'the trigger closes what it holds open');
  assert.equal(ctx.page.$('.pop'), null);
});

test('a click inside the filter card does not close it', () => {
  const ctx = filterCtx();
  const pop = opens(ctx, ctx.trigger, () => ctx.run(FILTER));
  pop.querySelector('h4').click();
  assert.equal(ctx.page.$('.pop'), pop);
});

test('only one popover is open: a second trigger replaces the first', () => {
  const ctx = filterCtx();
  const other = ctx.button({ left: 100, top: 10, width: 32, height: 32 });
  opens(ctx, ctx.trigger, () => ctx.run(FILTER));
  ctx.page.window.trigger = other;
  ctx.run(FILTER);
  assert.equal(ctx.page.$$('.pop').length, 1);
  assert.equal(ctx.trigger.getAttribute('aria-expanded'), 'false');
  assert.equal(other.getAttribute('aria-expanded'), 'true');
});

test('the filter card and the window picker stay inside a 375 px viewport, below or above the trigger', () => {
  const ctx = filterCtx(375);
  ctx.trigger.rect = { left: 330, top: 60, width: 32, height: 32 };
  const pop = ctx.run(FILTER);
  const width = parseFloat(pop.style.width);
  const left = parseFloat(pop.style.left);
  assert.ok(width <= 375 - 16, `width ${width}`);
  assert.ok(left >= 8 && left + width <= 375 - 8, `left ${left} width ${width}`);
  assert.equal(parseFloat(pop.style.top), 98);
  key(ctx.page.document.body, 'Escape');

  ctx.page.document.measure = (el) => (el.classList.contains('pop') ? { width: 300, height: 300 } : null);
  ctx.page.window.innerHeight = 500;
  ctx.trigger.rect = { left: 4, top: 400, width: 32, height: 32 };
  const up = ctx.run(FILTER);
  assert.equal(parseFloat(up.style.top), 400 - 6 - 300);
  assert.equal(parseFloat(up.style.left), 8);
  key(ctx.page.document.body, 'Escape');

  ctx.page.window.trigger = ctx.button({ left: 330, top: 10, width: 32, height: 32 });
  const win = ctx.run(`openWindowPicker(globalThis.trigger, { current: '1d', text: 'past 3 hours', now: 1700000000000, onPreset() {}, onApply() {} })`);
  assert.ok(parseFloat(win.style.left) + parseFloat(win.style.width) <= 375 - 8);
  assert.ok(parseFloat(win.style.width) <= 359);
});

const NOW = Date.parse('2026-03-10T12:00');

function pickerCtx(text = 'Mar 4 - Mar 5') {
  const ctx = kit();
  ctx.page.run('globalThis.calls = []');
  const trigger = ctx.button({ left: 20, top: 10, width: 120, height: 32 });
  ctx.page.window.trigger = trigger;
  const pop = ctx.run(`openWindowPicker(globalThis.trigger, { current: '7d', text: ${JSON.stringify(text)}, now: ${NOW},
    onPreset: (k) => calls.push(['preset', k]), onApply: (w) => calls.push(['apply', w]) })`);
  const set = (el, value) => {
    el.value = value;
    el.dispatchEvent(new ctx.page.window.Event('input', { bubbles: true }));
  };
  return { ...ctx, trigger, pop, set, calls: () => JSON.parse(ctx.run('JSON.stringify(calls)')) };
}

test('the window picker lists the presets, marks the current one, and a preset reports its key and closes', () => {
  const ctx = pickerCtx();
  const presets = ctx.pop.querySelectorAll('.preset');
  assert.deepEqual(presets.map((p) => p.textContent.trim()), ['Past hour', 'Past 4 hours', 'Past day', 'Past 7 days', 'Past 30 days']);
  assert.deepEqual(presets.map((p) => p.classList.contains('on')), [false, false, false, true, false]);
  presets[1].click();
  assert.deepEqual(ctx.calls(), [['preset', '4h']]);
  assert.equal(ctx.page.$('.pop'), null);
  assert.equal(ctx.page.document.activeElement, ctx.trigger);
});

test('the window picker seeds the Range field with the current window and Apply reports the parsed window', () => {
  const ctx = pickerCtx();
  const [range, apply] = ['[data-range]', '[data-apply]'].map((x) => ctx.pop.querySelector(x));
  assert.equal(range.value, 'Mar 4 - Mar 5');
  assert.equal(apply.disabled, false);
  apply.click();
  const [[kind, win]] = ctx.calls();
  assert.equal(kind, 'apply');
  assert.deepEqual(win, { text: 'Mar 4 - Mar 5', from: win.from, to: win.to, live: false });
  assert.equal(win.to - win.from, 2 * 86400000);
  assert.equal(ctx.page.$('.pop'), null);
});

test('Apply is disabled for a string no window reads from, and a string equal to a preset reports the preset', () => {
  const ctx = pickerCtx();
  ctx.set(ctx.pop.querySelector('[data-range]'), 'sometime');
  const [range, apply] = ['[data-range]', '[data-apply]'].map((x) => ctx.pop.querySelector(x));
  assert.equal(apply.disabled, true);
  assert.equal(range.getAttribute('aria-invalid'), 'true');
  apply.click();
  assert.deepEqual(ctx.calls(), []);
  ctx.set(ctx.pop.querySelector('[data-range]'), 'past 4 hours');
  const again = ctx.pop.querySelector('[data-apply]');
  assert.equal(again.disabled, false);
  again.click();
  assert.deepEqual(ctx.calls(), [['preset', '4h']]);
});

test('the window picker closes on Escape and an outside click without applying', () => {
  const ctx = pickerCtx();
  key(ctx.page.document.body, 'Escape');
  assert.equal(ctx.page.$('.pop'), null);
  assert.equal(ctx.page.document.activeElement, ctx.trigger);
  ctx.run(`openWindowPicker(globalThis.trigger, { current: '1d', text: '1d', now: 1700000000000, onPreset() {}, onApply() {} })`);
  ctx.page.document.body.click();
  assert.equal(ctx.page.$('.pop'), null);
  assert.deepEqual(ctx.calls(), []);
});

test('a refusal toast shows the server detail as text and is announced as a status', () => {
  const { page, run } = kit();
  const toast = run(`refusalToast('decision <b>d1</b> is not open')`);
  assert.equal(toast.getAttribute('role'), 'status');
  assert.equal(toast.textContent, 'decision <b>d1</b> is not open');
  assert.equal(page.$$('#toast-root [role="status"]').length, 1);
  run(`refusalToast([{ msg: 'field required' }])`);
  assert.equal(page.$$('#toast-root [role="status"]').length, 1);
  assert.equal(page.$('#toast-root [role="status"]').textContent, '[{"msg":"field required"}]');
});

test('dom.mjs sizes elements and fires scroll when scrollTop moves', () => {
  const { page } = kit();
  const el = page.document.createElement('div');
  assert.deepEqual(el.getBoundingClientRect(), { left: 0, top: 0, width: 0, height: 0, right: 0, bottom: 0, x: 0, y: 0 });
  el.rect = { left: 10, top: 20, width: 30, height: 40 };
  assert.deepEqual(el.getBoundingClientRect(), { left: 10, top: 20, width: 30, height: 40, right: 40, bottom: 60, x: 10, y: 20 });
  el.style.width = '55px';
  el.rect = null;
  assert.equal(el.getBoundingClientRect().width, 55);
  el.scrollHeight = 500;
  el.clientHeight = 200;
  let fired = 0;
  el.addEventListener('scroll', () => { fired += 1; });
  el.scrollTop = 120;
  assert.equal(el.scrollTop, 120);
  assert.equal(fired, 1);
  el.scrollTop = 120;
  assert.equal(fired, 1, 'no move, no event');
  el.scrollTop = 9999;
  assert.equal(el.scrollTop, 300);
  assert.equal(fired, 2);
  assert.equal(el.clientHeight, 200);
});

test('history.back still fires popstate', () => {
  const page = loadPage({ url: '/now' });
  let fired = 0;
  page.window.addEventListener('popstate', () => { fired += 1; });
  page.window.history.pushState(null, '', '/specs');
  page.window.history.back();
  assert.equal(fired, 1);
});

test('md shows text escaped when the sanitiser reports it is unsupported in this document', () => {
  const { run } = kit();
  const html = run(`globalThis.marked = { parse: () => '<b id="raw">x</b>' }; globalThis.DOMPurify = { isSupported: false, sanitize: (s) => s }; md('<b id="raw">x</b>')`);
  assert.doesNotMatch(html, /<b id/);
  assert.match(html, /&lt;b id=/);
});

test('the +N list is as wide as the viewport allows at 375 px', () => {
  const ctx = kit(375);
  const row = chipRow(ctx, 10, 400, 94);
  const more = row.querySelector('.chip.more');
  more.rect = { left: 300, top: 10, width: 40, height: 24 };
  more.click();
  const pop = ctx.page.$('.pop');
  assert.equal(parseFloat(pop.style.width), 375 - 16);
  assert.equal(parseFloat(pop.style.left), 375 - (375 - 16) - 8);
});

test('a chip in the +N list that is a button closes the list when pressed', () => {
  const ctx = kit();
  const row = chipRow(ctx, 10, 400, 94);
  const more = row.querySelector('.chip.more');
  more.click();
  ctx.page.$('.pop .chip').click();
  assert.equal(ctx.page.$('.pop'), null);
});

test('a pinned tooltip stays on its trigger while the pointer crosses another, and an empty tip shows nothing', () => {
  const { page, mount, eventOn } = kit();
  mount('<button id="a" data-tip="alpha">a</button><button id="b" data-tip="beta">b</button><button id="c" data-tip="">c</button>');
  page.$('#a').click();
  eventOn(page.$('#b'), 'mouseover');
  assert.equal(page.$('#tip').textContent, 'alpha');
  eventOn(page.$('#c'), 'focusin');
  assert.equal(page.$('#tip').style.display, 'none');
});

test('Escape on a pinned tooltip returns focus to its trigger from wherever it moved', () => {
  const { page, mount } = kit();
  mount('<button id="a" data-tip="alpha" tabindex="0">a</button><button id="other">o</button>');
  const a = page.$('#a');
  a.focus();
  key(a, 'Enter');
  page.$('#other').focus();
  key(page.document.body, 'Escape');
  assert.equal(page.document.activeElement, a);
});
