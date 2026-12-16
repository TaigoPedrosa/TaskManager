import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './dom.mjs';

const NODE = 'S1-P1-a';
const EVENT = 'ev-1';
const BRANCH = 'tm/S1-P1-a';
const RAW = '{"cmd":"task start"}';

function estate() {
  return {
    meta: { estate: 'e', now: '2026-01-01T00:00:00+00:00', wave: 1, total: 1, slots: 10, specs: [], hash: 'h' },
    nodes: {
      [NODE]: {
        id: NODE, kind: 'task', title: 'A', status: 'READY', sched: [], deps: [], dependents: [], children: [],
        target: 'S1', branch: BRANCH, files: [['src/a.py', true, [['', 'exclusive']]]],
      },
    },
    runs: [],
    decisions: [],
  };
}

// The panel open on `item` at `tab`, its click handler loaded and its toasts collected.
function open(item, tab) {
  const page = loadPage({ url: `/now?item=${item}${tab ? `&tab=${tab}` : ''}` });
  page.run('globalThis.toasts = []; refusalToast = (detail) => toasts.push(detail);');
  page.run(`PN.events[${JSON.stringify(EVENT)}] = { id: ${JSON.stringify(EVENT)}, t: '2026-01-01T00:00:00+00:00', actor: 'a', cmd: 'c', title: 'T', state: 'done', body: [], raw: ${JSON.stringify(RAW)} };`);
  page.run(`store.estate = ${JSON.stringify(estate())}`);
  page.run('draw()');
  return page;
}

const BUTTONS = [
  ['branch', NODE, 'files', '[aria-label="Copy branch"]', BRANCH],
  ['raw payload', EVENT, 'raw', '.rawbar [data-act="copy"]', RAW],
  ['node id', NODE, undefined, '[aria-label="Copy id"]', NODE],
];

const toasts = (page) => JSON.parse(page.run('JSON.stringify(toasts)'));
const areas = (page) => page.$$('textarea');

for (const [name, item, tab, sel, value] of BUTTONS) {
  test(`in a secure context the ${name} button passes its value to clipboard.writeText and toasts Copied`, async () => {
    const page = open(item, tab);
    const written = [];
    page.window.isSecureContext = true;
    page.window.navigator.clipboard = { writeText: async (v) => { written.push(v); } };
    page.$(`#panel ${sel}`).click();
    await page.settle();
    assert.deepEqual(written, [value]);
    assert.deepEqual(toasts(page), ['Copied']);
  });

  test(`outside a secure context the ${name} button copies through a selected textarea and toasts Copied`, async () => {
    const page = open(item, tab);
    const button = page.$(`#panel ${sel}`);
    const seen = [];
    page.window.isSecureContext = false;
    delete page.window.navigator.clipboard;
    page.document.execCommand = (cmd) => {
      const [area] = areas(page);
      seen.push([cmd, area.value, area.selected]);
      return true;
    };
    button.click();
    await page.settle();
    assert.deepEqual(seen, [['copy', value, true]]);
    assert.equal(areas(page).length, 0);
    assert.equal(page.document.activeElement, button);
    assert.deepEqual(toasts(page), ['Copied']);
  });
}

test('with no clipboard and execCommand returning false the toast reads Copy failed and no textarea remains', async () => {
  const page = open(NODE);
  delete page.window.navigator.clipboard;
  page.document.execCommand = () => false;
  page.$('#panel [aria-label="Copy id"]').click();
  await page.settle();
  assert.deepEqual(toasts(page), ['Copy failed']);
  assert.equal(areas(page).length, 0);
});

test('with no clipboard and execCommand throwing the toast reads Copy failed and no textarea remains', async () => {
  const page = open(NODE);
  delete page.window.navigator.clipboard;
  page.document.execCommand = () => { throw new Error('denied'); };
  page.$('#panel [aria-label="Copy id"]').click();
  await page.settle();
  assert.deepEqual(toasts(page), ['Copy failed']);
  assert.equal(areas(page).length, 0);
});

test('when writeText rejects the textarea copy runs and the toast reads Copied', async () => {
  const page = open(NODE);
  page.window.navigator.clipboard = { writeText: async () => { throw new Error('denied'); } };
  page.document.execCommand = () => true;
  page.$('#panel [aria-label="Copy id"]').click();
  await page.settle();
  assert.deepEqual(toasts(page), ['Copied']);
  assert.equal(areas(page).length, 0);
});
