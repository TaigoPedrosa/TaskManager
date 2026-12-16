import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const texts = (page, sel) => page.eval(`[...document.querySelectorAll(${JSON.stringify(sel)})].map((e) => e.textContent.trim())`);
const route = (page) => page.eval('JSON.stringify(route)').then(JSON.parse);
const pad = (n) => String(n).padStart(2, '0');
const local = (y, m, d, h = 9, min = 0) => new Date(y, m, d, h, min).toISOString();
const hhmm = (iso) => `${pad(new Date(iso).getHours())}:${pad(new Date(iso).getMinutes())}`;
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const monthDayTime = (iso) => `${MON[new Date(iso).getMonth()]} ${new Date(iso).getDate()} ${hhmm(iso)}`;

async function openData(data, { item, width = 1440 } = {}) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  return openPage({ html: page, path: `/#/decisions${item ? `?item=${item}` : ''}`, width });
}

const set = (page, sel, value) =>
  page.eval(`(() => { const e = document.querySelector(${JSON.stringify(sel)}); e.focus(); e.value = ${JSON.stringify(value)}; e.dispatchEvent(new Event('input', { bubbles: true })); })()`);

const NOW = local(2026, 10, 30, 12);
const T = {
  today: local(2026, 10, 30, 9),
  todayLate: local(2026, 10, 30, 10, 30),
  yesterday: local(2026, 10, 29, 15, 45),
  earlier: local(2026, 10, 24, 8, 5),
  lastYear: local(2025, 11, 31, 18, 20),
};

// The full fixture with its decisions replaced by ones whose dates, specs and holds are known.
function ledger() {
  const data = structuredClone(seeded('full'));
  const tasks = Object.keys(data.estate.nodes).filter((id) => data.estate.nodes[id].kind === 'task');
  assert.ok(tasks.length >= 6);
  data.estate.meta.now = NOW;
  const base = {
    context: '', options: [['x', 'Alpha', 'First', false], ['y', 'Beta', 'Second', true]], custom: true, chosen: null, text: '',
    rationale: '', by: '', at: null, withdrawn_reason: '', attachments: [], holds: [], subject: null, spec: null, previous: null,
  };
  const dec = (slug, over) => ({ ...base, id: `decision-${slug}`, slug, question: `Question ${slug}?`, state: 'open', raised: T.today, ...over });
  data.estate.decisions = [
    dec('open-a', { holds: tasks.slice(0, 6), spec: 'S1', subject: tasks[0], context: 'Open **context**.' }),
    dec('open-b', {}),
    dec('ans-a', { state: 'answered', chosen: 'x', at: T.todayLate, by: 'owner', rationale: 'Because.', spec: 'S1', holds: [tasks[1]], subject: tasks[1], context: 'Answered context.' }),
    dec('ans-b', { state: 'answered', chosen: null, text: 'A custom reply', at: T.todayLate, by: 'owner' }),
    dec('ans-c', { state: 'answered', chosen: 'y', at: T.yesterday, by: 'owner', spec: 'S1' }),
    dec('ans-d', { state: 'answered', chosen: 'y', at: T.earlier, by: 'owner' }),
    dec('wd-a', { state: 'withdrawn', withdrawn_reason: 'Not needed.', at: T.lastYear, by: 'owner', attachments: [{ asset: 'a.txt', name: 'figures.txt', caption: 'Figures', source: { state: 'fresh' } }] }),
  ];
  return data;
}

const ids = (page, sel = '.drow') => page.eval(`[...document.querySelectorAll(${JSON.stringify(sel)})].map((r) => r.dataset.id.replace('decision-', ''))`);
const section = (label) => `[...document.querySelectorAll('.ledger')].find((s) => s.querySelector('h2 .lbl').textContent === ${JSON.stringify(label)})`;

test('the full fixture holds one decision under each heading, in the order Open, Answered, Withdrawn', async () => {
  const page = await openData(seeded('full'));
  try {
    assert.deepEqual(await texts(page, '.ledger > h2 .lbl'), ['Open', 'Answered', 'Withdrawn']);
    const d = seeded('full').estate.decisions;
    for (const state of ['open', 'answered', 'withdrawn']) assert.ok(d.some((x) => x.state === state), state);
    assert.deepEqual(await texts(page, '.ledger > h2 .n'), ['open', 'answered', 'withdrawn'].map((state) => String(d.filter((x) => x.state === state).length)));
    const answered = d.find((x) => x.state === 'answered');
    const withdrawn = d.find((x) => x.state === 'withdrawn');
    const open = d.find((x) => x.state === 'open' && x.holds.length);
    assert.equal(await page.eval(`${section('Answered')}.querySelector('.ans').textContent`), answered.options.find((o) => o[0] === answered.chosen)[1]);
    assert.equal(await page.eval(`${section('Withdrawn')}.querySelector('.ans').textContent`), withdrawn.withdrawn_reason);
    assert.equal(await page.eval(`${section('Answered')}.querySelector('.dtime').textContent`), hhmm(answered.at));
    assert.equal(await page.eval(`${q(`.drow[data-id="${open.id}"]`)}.querySelectorAll('.holds .chip').length`), Math.min(open.holds.length, 4) + (open.holds.length > 4 ? 1 : 0));
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('an empty estate shows No decisions, and no heading', async () => {
  const page = await openData(seeded('empty'));
  try {
    assert.equal(await text(page, '.dempty'), 'No decisions');
    assert.equal(await page.eval('document.querySelectorAll(".ledger").length'), 0);
  } finally {
    await page.close();
  }
});

test('a heading collapses and expands its decisions by click and by Enter', async () => {
  const page = await openData(ledger());
  try {
    const open = () => page.eval(`${section('Answered')}.querySelector('h2').getAttribute('aria-expanded')`);
    const rows = () => page.eval(`${section('Answered')}.querySelectorAll('.drow').length`);
    assert.equal(await open(), 'true');
    assert.equal(await rows(), 4);
    await page.click('.ledger:nth-of-type(2) > h2');
    assert.equal(await open(), 'false');
    assert.equal(await rows(), 0);
    assert.deepEqual(await texts(page, '.ledger > h2 .n'), ['2', '4', '1'], 'the count stays when collapsed');
    await page.eval(`${section('Answered')}.querySelector('h2').focus()`);
    await page.key('Enter');
    assert.equal(await open(), 'true');
    assert.equal(await rows(), 4);
    assert.equal(await page.eval(`document.activeElement === ${section('Answered')}.querySelector('h2')`), true, 'focus stays on the heading');
    await page.key('Enter');
    assert.equal(await open(), 'false');
  } finally {
    await page.close();
  }
});

test('each day is a card headed Today, Yesterday or the weekday and date, with its count', async () => {
  const page = await openData(ledger());
  try {
    const days = (label) => page.eval(`[...${section(label)}.querySelectorAll('.day')].map((d) => [d.querySelector('.lbl').textContent, d.querySelector('.cnt').textContent])`);
    assert.deepEqual(await days('Open'), [['Today', '2']]);
    assert.deepEqual(await days('Answered'), [['Today', '2'], ['Yesterday', '1'], ['Tue Nov 24', '1']]);
    assert.deepEqual(await days('Withdrawn'), [['Wed Dec 31, 2025', '1']]);
    assert.deepEqual((await ids(page, '.ledger:nth-of-type(2) .drow')).sort(), ['ans-a', 'ans-b', 'ans-c', 'ans-d']);
    const card = await page.eval(`getComputedStyle(${q('.dcard')}).borderTopWidth`);
    assert.equal(card, '1px');
    await page.click('.ledger:nth-of-type(2) .dcard:nth-of-type(2) .day');
    assert.equal(await page.eval(`${section('Answered')}.querySelectorAll('.dcard')[1].querySelectorAll('.drow').length`), 0);
    assert.equal(await page.eval(`${section('Answered')}.querySelectorAll('.dcard')[0].querySelectorAll('.drow').length`), 2);
    await page.eval(`${section('Answered')}.querySelectorAll('.day')[1].focus()`);
    await page.key('Enter');
    assert.equal(await page.eval(`${section('Answered')}.querySelectorAll('.dcard')[1].querySelectorAll('.drow').length`), 1);
  } finally {
    await page.close();
  }
});

test('a row shows the question, then the answer, the reason or up to four held tasks and +N, its spec and its time', async () => {
  const data = ledger();
  const page = await openData(data);
  try {
    const row = (slug) => `document.querySelector('.drow[data-id="decision-${slug}"]')`;
    assert.equal(await page.eval(`${row('open-a')}.querySelector('.q2').textContent`), 'Question open-a?');
    assert.deepEqual(await page.eval(`[...${row('open-a')}.querySelectorAll('.holds .chip')].map((c) => c.textContent.trim())`), [...data.estate.decisions[0].holds.slice(0, 4), '+2']);
    assert.equal(await page.eval(`${row('open-a')}.querySelector('.dtime').textContent`), '3h 00m');
    assert.equal(await page.eval(`${row('open-a')}.querySelector(':scope > .chip').textContent.trim()`), 'S1');
    assert.equal(await page.eval(`${row('open-b')}.querySelector(':scope > .chip')`), null, 'no spec, no chip');
    assert.equal(await page.eval(`${row('open-b')}.querySelectorAll('.holds .chip').length`), 0);
    assert.equal(await page.eval(`${row('ans-a')}.querySelector('.ans').textContent`), 'Alpha');
    assert.equal(await page.eval(`${row('ans-a')}.querySelector('.l2 svg') !== null`), true, 'an arrow leads the answer');
    assert.equal(await page.eval(`${row('ans-b')}.querySelector('.ans').textContent`), 'A custom reply');
    assert.equal(await page.eval(`${row('wd-a')}.querySelector('.ans').textContent`), 'Not needed.');
    assert.equal(await page.eval(`${row('ans-a')}.querySelector('.dtime').textContent`), hhmm(T.todayLate));
    assert.equal(await page.eval(`${row('wd-a')}.querySelector('.dtime').textContent`), hhmm(T.lastYear));
    assert.equal(await page.eval(`document.getElementById('main').textContent.includes('·')`), false);
    assert.deepEqual(await page.eval(`['open-a', 'ans-a', 'wd-a'].map((s) => document.querySelector('.drow[data-id="decision-' + s + '"] > .ic').getAttribute('aria-label'))`), ['Open', 'Answered', 'Withdrawn']);
  } finally {
    await page.close();
  }
});

test('a long question takes at most two lines in its row, and a long context shows in full in the panel', async () => {
  const data = structuredClone(seeded('overflow'));
  const long = data.estate.decisions.find((d) => d.context.length > 2000);
  long.question = Array.from({ length: 60 }, (_, i) => `word${i}`).join(' ');
  const page = await openData(data, { width: 768 });
  try {
    const line = await page.eval(`parseFloat(getComputedStyle(${q('.q2')}).lineHeight)`);
    const height = await page.eval(`${q(`.drow[data-id="${long.id}"] .q2`)}.getBoundingClientRect().height`);
    assert.ok(height > line, `${height} spans more than one line of ${line}`);
    assert.ok(height <= line * 2 + 0.5, `${height} is at most two lines of ${line}`);
    await page.click(`.drow[data-id="${long.id}"]`);
    const shown = await page.eval(`${q('#pbody .sect .mdx')}.textContent`);
    for (let i = 0; i < 8; i++) assert.ok(shown.includes(`Paragraph ${i}:`), `paragraph ${i}`);
    assert.ok(shown.length >= 2000 * 0.9);
    assert.equal(await page.eval(`(() => { const e = ${q('#pbody .sect .mdx')}; return e.scrollHeight <= e.clientHeight + 1 && getComputedStyle(e).overflow; })()`), 'visible');
  } finally {
    await page.close();
  }
});

test('a row opens its decision by click and by Enter and shows selected; the ledger has no inline expansion', async () => {
  const page = await openData(ledger());
  try {
    const sel = (html) => html.replace(' sel', '');
    const before = await page.eval(`${q('#main')}.innerHTML`);
    await page.click('.drow[data-id="decision-open-b"]');
    assert.deepEqual(await route(page), { view: 'decisions', item: 'decision-open-b' });
    assert.equal(await page.eval(`${q('.drow[data-id="decision-open-b"]')}.classList.contains('sel')`), true);
    assert.equal(await page.eval(`document.querySelectorAll('.drow.sel').length`), 1);
    assert.equal(await page.eval(`${q('#main')}.innerHTML`).then(sel), before);
    await page.eval(`${q('.drow[data-id="decision-ans-a"]')}.focus()`);
    await page.key('Enter');
    assert.equal((await route(page)).item, 'decision-ans-a');
    assert.deepEqual(await page.eval(`[...document.querySelectorAll('.drow.sel')].map((r) => r.dataset.id)`), ['decision-ans-a']);
    assert.equal(await text(page, '#pbody .dtitle'), 'Question ans-a?');
  } finally {
    await page.close();
  }
});

const text = (page, sel) => page.eval(`${q(sel)}.textContent.trim()`);

test('a spec chip opens the spec, and a held-task chip opens the task, never the decision', async () => {
  const data = ledger();
  const page = await openData(data);
  try {
    await page.click('.drow[data-id="decision-open-a"] > .chip');
    assert.deepEqual(await route(page), { view: 'decisions', item: 'S1' });
    await page.eval(`go({ item: null })`);
    await page.click('.drow[data-id="decision-open-a"] .holds .chip');
    assert.equal((await route(page)).item, data.estate.decisions[0].holds[0]);
  } finally {
    await page.close();
  }
});

test('the filter bar filters by spec and by No spec, an unmatched filter shows the empty state, and Clear filters restores', async () => {
  const page = await openData(ledger());
  try {
    const all = await ids(page);
    assert.equal(all.length, 7);
    await page.click('[data-dc="filter"]');
    assert.deepEqual(await texts(page, '.pop .fopt'), ['No spec', 'S1']);
    await page.click('.pop [data-fk="sp:S1"]');
    assert.deepEqual((await ids(page)).sort(), ['ans-a', 'ans-c', 'open-a']);
    assert.deepEqual(await texts(page, '.dtool .chip.filt'), ['SpecS1']);
    await page.click('.pop [data-fk="sp:S1"]');
    await page.click('.pop [data-fk="sp:"]');
    assert.deepEqual((await ids(page)).sort(), ['ans-b', 'ans-d', 'open-b', 'wd-a']);
    assert.deepEqual(await texts(page, '.dtool .chip.filt'), ['SpecNo spec']);
    await page.click('.pop [data-fk="sp:"]');
    assert.equal((await ids(page)).length, 7);
    await page.eval(`DC.filter = { 'sp:ghost': true }; draw()`);
    assert.deepEqual(await ids(page), []);
    assert.deepEqual(await texts(page, '.dempty span, .dempty button'), ['Nothing matches these filters', 'Clear filters']);
    await page.click('.dempty button');
    assert.deepEqual((await ids(page)).sort(), all.sort());
    assert.equal(await page.eval(`document.querySelectorAll('.dtool .chip.filt').length`), 0);
  } finally {
    await page.close();
  }
});

const factLabels = (page) => texts(page, '.dfacts .k');
const sectionTitles = (page) => texts(page, '#pbody .sect h3');

test('the panel lists the facts in order, the context and options, and the controls of each state', async () => {
  const data = ledger();
  const page = await openData(data, { item: 'decision-open-a' });
  try {
    const [oa, , aa, , , , wa] = data.estate.decisions;
    assert.equal(await text(page, '#pbody .dtitle'), 'Question open-a?');
    assert.deepEqual(await factLabels(page), ['Spec', 'Holds', 'Raised by', 'Raised']);
    assert.equal((await texts(page, '.dfacts .v'))[3], monthDayTime(oa.raised));
    assert.deepEqual(await sectionTitles(page), ['Context', 'Options']);
    assert.deepEqual(await texts(page, '#pbody .opt .lab'), ['Alpha', 'Beta', 'Other']);
    assert.deepEqual(await texts(page, '#pbody .opt .desc'), ['First', 'Second']);
    assert.deepEqual(await texts(page, '#pbody .recd'), ['Recommended']);
    assert.deepEqual(await texts(page, '#pbody .dacts .btn'), ['Answer', 'Withdraw']);
    assert.deepEqual(await texts(page, '#pbody label'), ['Rationale']);
    assert.equal(await page.eval(`${q('#pbody .mdx strong')}.textContent`), 'context');

    await page.eval(`go({ item: 'decision-ans-a' })`);
    assert.deepEqual(await factLabels(page), ['Spec', 'Held', 'Raised by', 'Raised', 'Answered', 'By']);
    const values = await texts(page, '.dfacts .v');
    assert.equal(values[4], monthDayTime(aa.at), 'Answered holds the time alone');
    assert.equal(values[5], 'owner');
    assert.deepEqual(await sectionTitles(page), ['Context', 'Options', 'Rationale']);
    assert.deepEqual(await texts(page, '#pbody .dacts .btn'), ['Reopen']);
    assert.deepEqual(await texts(page, '#pbody .opt.chosen .lab'), ['Alpha']);

    await page.eval(`go({ item: 'decision-ans-b' })`);
    assert.deepEqual(await factLabels(page), ['Raised', 'Answered', 'By']);
    assert.deepEqual(await texts(page, '#pbody .opt.chosen .lab, #pbody .opt.chosen .desc'), ['Other', 'A custom reply']);

    await page.eval(`go({ item: 'decision-wd-a' })`);
    assert.deepEqual(await factLabels(page), ['Raised', 'Withdrawn', 'By']);
    assert.equal((await texts(page, '.dfacts .v'))[1], monthDayTime(wa.at));
    assert.deepEqual(await sectionTitles(page), ['Options', 'Reason', 'Attachments1']);
    assert.equal(await page.eval(`[...document.querySelectorAll('#pbody .sect')].find((e) => e.querySelector('h3').textContent === 'Reason').querySelector('.mdx').textContent.trim()`), 'Not needed.');
    assert.deepEqual(await texts(page, '#pbody .dacts .btn'), ['Reopen']);
    assert.equal(await page.eval(`document.getElementById('panel').textContent.includes('·')`), false);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});

test('the answered decision of an option with a recorded answer shows that answer above the rationale', async () => {
  const data = ledger();
  data.estate.decisions.find((d) => d.slug === 'ans-a').text = 'Said aloud.';
  const page = await openData(data, { item: 'decision-ans-a' });
  try {
    assert.deepEqual(await sectionTitles(page), ['Context', 'Options', 'Answer', 'Rationale']);
  } finally {
    await page.close();
  }
});

const stub = (page, names) =>
  page.eval(`globalThis.calls = []; ${names.map((n) => `store.${n} = (...a) => { calls.push(['${n}', ...a]); return Promise.resolve(true); };`).join('')}`);

test('Answer posts the recommended option until another is chosen, with the rationale', async () => {
  const page = await openData(ledger(), { item: 'decision-open-a' });
  try {
    await stub(page, ['answer']);
    assert.equal(await page.eval(`${q('#pbody .opt.on .lab')}.textContent`), 'Beta', 'the recommended option starts selected');
    await page.click('#pbody [data-o="x"]');
    await set(page, '#pbody [data-dc-field="rat"]', 'Why');
    await page.click('#pbody [data-dc="answer"]');
    assert.deepEqual(await page.eval('calls'), [['answer', 'decision-open-a', { option: 'x', text: '', rationale: 'Why' }]]);
  } finally {
    await page.close();
  }
});

test('a custom answer posts its text, and Answer stays disabled until the text is non-empty', async () => {
  const page = await openData(ledger(), { item: 'decision-open-a' });
  try {
    await stub(page, ['answer']);
    await page.click('#pbody [data-o="__other"]');
    assert.equal(await page.eval(`${q('#pbody [data-dc="answer"]')}.disabled`), true);
    assert.equal(await page.eval(`document.activeElement.dataset.dcField`), 'text', 'the text field takes focus');
    await set(page, '#pbody [data-dc-field="text"]', '   ');
    assert.equal(await page.eval(`${q('#pbody [data-dc="answer"]')}.disabled`), true, 'blanks do not count');
    await set(page, '#pbody [data-dc-field="text"]', 'My own');
    assert.equal(await page.eval(`${q('#pbody [data-dc="answer"]')}.disabled`), false);
    await page.click('#pbody [data-dc="answer"]');
    assert.deepEqual(await page.eval('calls'), [['answer', 'decision-open-a', { option: null, text: 'My own', rationale: '' }]]);
    await page.eval(`go({ item: 'decision-open-b' })`);
    await page.click('#pbody [data-o="__other"]');
    assert.equal(await page.eval(`${q('#pbody [data-dc-field="text"]')}.value`), '', 'the draft belongs to its decision');
  } finally {
    await page.close();
  }
});

test('an option is chosen by Space, and a decision with no custom answer offers no Other', async () => {
  const data = ledger();
  data.estate.decisions.find((d) => d.slug === 'open-b').custom = false;
  const page = await openData(data, { item: 'decision-open-b' });
  try {
    assert.deepEqual(await texts(page, '#pbody .opt .lab'), ['Alpha', 'Beta']);
    await page.eval(`${q('#pbody [data-o="x"]')}.focus()`);
    await page.key(' ');
    assert.equal(await page.eval(`${q('#pbody .opt.on .lab')}.textContent`), 'Alpha');
    assert.equal(await page.eval(`document.activeElement.dataset.o`), 'x');
  } finally {
    await page.close();
  }
});

test('Withdraw collects a reason and calls store.withdraw, and Cancel goes back to Answer', async () => {
  const page = await openData(ledger(), { item: 'decision-open-a' });
  try {
    await stub(page, ['withdraw']);
    await page.click('#pbody [data-dc="wd"]');
    assert.deepEqual(await texts(page, '#pbody label'), ['Reason']);
    assert.equal(await page.eval(`document.activeElement.dataset.dcField`), 'why');
    await page.click('#pbody [data-dc="wdx"]');
    assert.deepEqual(await texts(page, '#pbody .dacts .btn'), ['Answer', 'Withdraw']);
    await page.click('#pbody [data-dc="wd"]');
    await set(page, '#pbody [data-dc-field="why"]', 'Discarded');
    await page.click('#pbody [data-dc="wdx"]');
    await page.click('#pbody [data-dc="wd"]');
    assert.equal(await page.eval(`${q('#pbody [data-dc-field="why"]')}.value`), '', 'Cancel drops the reason');
    await set(page, '#pbody [data-dc-field="why"]', 'Gone');
    await page.click('#pbody [data-dc="wdgo"]');
    assert.deepEqual(await page.eval('calls'), [['withdraw', 'decision-open-a', 'Gone']]);
  } finally {
    await page.close();
  }
});

test('Reopen calls store.reopen, and the reopened decision names the answer it had', async () => {
  const data = ledger();
  const page = await openData(data, { item: 'decision-ans-a' });
  try {
    await stub(page, ['reopen']);
    await page.click('#pbody [data-dc="reopen"]');
    assert.deepEqual(await page.eval('calls'), [['reopen', 'decision-ans-a']]);
    assert.equal(await page.eval(`${q('#pbody .dtitle svg')}.parentNode.getAttribute('aria-label')`), 'Answered', 'nothing changes until the ops arrive');
    await page.eval(`Object.assign(store.estate.decisions.find((d) => d.id === 'decision-ans-a'), { state: 'open', chosen: null, at: null, by: '', rationale: '', previous: { chosen: 'x', text: '', rationale: '', by: 'owner', at: store.estate.meta.now } }); renderPanel(); draw();`);
    assert.deepEqual(await factLabels(page), ['Spec', 'Holds', 'Raised by', 'Raised', 'Previous']);
    assert.equal((await texts(page, '.dfacts .v')).at(-1), 'Alpha');
  } finally {
    await page.close();
  }
});

test('after an answer the decision changes when the ops arrive: the title takes focus and its Answered row is highlighted', async () => {
  const page = await openData(ledger(), { item: 'decision-open-b' });
  try {
    await stub(page, ['answer']);
    await page.eval(`globalThis.fades = []; const real = window.setTimeout; window.setTimeout = (fn, ms, ...rest) => { if (ms === DC_HL_MS) { fades.push(fn); return { unref() {} }; } return real(fn, ms, ...rest); };`);
    await page.click('#pbody [data-o="y"]');
    await page.click('#pbody [data-dc="answer"]');
    await page.eval('Promise.resolve()');
    assert.equal(await text(page, '.ledger:nth-of-type(1) h2 .n'), '2', 'the decision is still open');
    assert.equal(await page.eval(`document.querySelectorAll('.drow.hl').length`), 0);
    await page.eval(`Object.assign(store.estate.decisions.find((d) => d.id === 'decision-open-b'), { state: 'answered', chosen: 'y', at: store.estate.meta.now, by: 'owner' }); renderPanel(); draw();`);
    await waitFor(() => page.eval(`document.activeElement && document.activeElement.classList.contains('dtitle')`), 'the title to take focus');
    assert.equal(await page.eval(`${section('Answered')}.querySelector('.drow.hl').dataset.id`), 'decision-open-b');
    assert.equal(await page.eval(`getComputedStyle(${q('.drow.hl')}).backgroundColor`), 'rgb(255, 248, 219)');
    assert.equal(await text(page, '#pbody .dtitle'), 'Question open-b?');
    assert.equal(await page.eval('fades.length'), 1, 'one fade is scheduled');
    assert.equal(await page.eval('DC_HL_MS'), 1800);
    await page.eval('fades[0]()');
    assert.equal(await page.eval(`document.querySelectorAll('.drow.hl').length`), 0, 'the highlight fades');
    await page.eval('draw()');
    assert.equal(await page.eval(`document.querySelectorAll('.drow.hl').length`), 0, 'a later redraw does not bring it back');
  } finally {
    await page.close();
  }
});

test('a refused answer shows the toast and leaves the form as typed', async () => {
  const page = await openData(ledger(), { item: 'decision-open-a' });
  try {
    await page.eval(`globalThis.sent = []; window.fetch = async (url, init) => { sent.push([url, init.method, init.body]); return new Response(JSON.stringify({ detail: "decision 'decision-open-a' is not open; reopen it first" }), { status: 409 }); };`);
    await page.click('#pbody [data-o="__other"]');
    await set(page, '#pbody [data-dc-field="text"]', 'My own');
    await set(page, '#pbody [data-dc-field="rat"]', 'Because');
    await page.click('#pbody [data-dc="answer"]');
    await waitFor(() => page.eval(`document.querySelector('.toast')`), 'the refusal toast');
    assert.deepEqual(await page.eval('sent'), [['/api/decisions/decision-open-a/answer', 'POST', JSON.stringify({ option: null, text: 'My own', rationale: 'Because' })]]);
    assert.equal(await text(page, '.toast'), "decision 'decision-open-a' is not open; reopen it first");
    assert.equal(await page.eval(`${q('#pbody [data-dc-field="text"]')}.value`), 'My own');
    assert.equal(await page.eval(`${q('#pbody [data-dc-field="rat"]')}.value`), 'Because');
    assert.equal(await page.eval(`${q('#pbody [data-o="__other"]')}.getAttribute('aria-checked')`), 'true');
    assert.equal(await page.eval(`${q('#pbody [data-dc="answer"]')}.disabled`), false);
    assert.equal(await page.eval(`store.estate.decisions.find((d) => d.id === 'decision-open-a').state`), 'open');
    assert.equal(await page.eval(`DC.after`), null);
  } finally {
    await page.close();
  }
});

test('a live update keeps the typed text, the selection, the caret and the focus of the answer form', async () => {
  const page = await openData(ledger(), { item: 'decision-open-a' });
  try {
    await set(page, '#pbody [data-dc-field="rat"]', 'Because');
    await page.click('#pbody [data-o="__other"]');
    await set(page, '#pbody [data-dc-field="text"]', 'My own words');
    await page.eval(`${q('#pbody [data-dc-field="text"]')}.setSelectionRange(3, 7)`);
    const update = () => page.eval(`store.estate.decisions.find((d) => d.id === 'decision-open-a').question += '!'; renderPanel(); draw();`);
    await update();
    await page.eval('Promise.resolve()');
    assert.equal(await text(page, '#pbody .dtitle'), 'Question open-a?!');
    assert.equal(await page.eval(`${q('#pbody [data-dc-field="text"]')}.value`), 'My own words');
    assert.equal(await page.eval(`${q('#pbody [data-dc-field="rat"]')}.value`), 'Because');
    assert.equal(await page.eval(`${q('#pbody [data-o="__other"]')}.getAttribute('aria-checked')`), 'true');
    assert.deepEqual(await page.eval(`(() => { const a = document.activeElement; return [a.dataset.dcField, a.selectionStart, a.selectionEnd]; })()`), ['text', 3, 7]);

    await page.eval(`${q('#pbody [data-o="x"]')}.focus()`);
    await page.key(' ');
    await update();
    await page.eval('Promise.resolve()');
    assert.equal(await page.eval(`document.activeElement.dataset.o`), 'x');
    assert.equal(await page.eval(`${q('#pbody .opt.on .lab')}.textContent`), 'Alpha');
  } finally {
    await page.close();
  }
});

test('the ledger fits at 768 and 375 px, with a row at most one screen wide', async () => {
  for (const width of [768, 375]) {
    const page = await openData(ledger(), { width });
    try {
      assert.ok(await page.eval(`document.getElementById('main').scrollWidth <= document.getElementById('main').clientWidth`), `${width} has no sideways scroll`);
      const rows = await page.eval(`[...document.querySelectorAll('.drow')].map((r) => r.scrollWidth <= r.clientWidth)`);
      assert.deepEqual(rows, rows.map(() => true));
    } finally {
      await page.close();
    }
  }
});

test('a withdrawn decision with no reason shows a dash for it', async () => {
  const data = ledger();
  data.estate.decisions.find((d) => d.slug === 'wd-a').withdrawn_reason = '';
  const page = await openData(data, { item: 'decision-wd-a' });
  try {
    assert.equal(await page.eval(`[...document.querySelectorAll('#pbody .sect')].find((e) => e.querySelector('h3').textContent === 'Reason').textContent`), 'Reason—');
  } finally {
    await page.close();
  }
});

test('a reloaded decision that holds a previous answer shows it as the last fact, whatever its state', async () => {
  const data = ledger();
  data.estate.decisions.find((d) => d.id === 'decision-ans-a').previous = { chosen: 'y', text: '', rationale: '', by: 'owner', at: NOW };
  const page = await openData(data, { item: 'decision-ans-a' });
  try {
    assert.equal((await factLabels(page)).at(-1), 'Previous');
    assert.equal((await texts(page, '.dfacts .v')).at(-1), 'Beta');
  } finally {
    await page.close();
  }
});
