import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './dom.mjs';

const NODE = 'S1-P1-a';

// One file holding three keys, one a heading whose text holds '/', and one file held whole.
const FILES = [
  ['docs/guide.md', false, [['#Install/Upgrade', 'exclusive'], ['#Usage', 'shared']]],
  ['src/conf.py', true, [['', 'shared'], ['::Config.retries', 'exclusive']]],
];

function open() {
  const page = loadPage({ url: `/now?item=${NODE}&tab=files` });
  const estate = {
    meta: { estate: 'e', now: '2026-01-01T00:00:00+00:00', wave: 1, total: 1, slots: 10, specs: [], hash: 'h' },
    nodes: {
      [NODE]: {
        id: NODE, kind: 'task', title: 'A', status: 'READY', sched: [], deps: [], dependents: [], children: [],
        target: 'S1', branch: `tm/${NODE}`, files: FILES,
      },
    },
    runs: [],
    decisions: [],
  };
  page.run(`store.estate = ${JSON.stringify(estate)}`);
  page.run('draw()');
  return page;
}

const texts = (page, sel) => page.$$(sel).map((e) => e.textContent.trim());
const tips = (page, sel) => page.$$(sel).map((e) => e.dataset.tip);

test('a heading holding / stays one scope under its file, and the file splits on its path alone', () => {
  const page = open();
  assert.deepEqual(texts(page, '#pbody .frow.dir .mono'), ['docs/', 'src/']);
  assert.deepEqual(texts(page, '#pbody .frow.file .mono'), ['guide.md', 'conf.py']);
  assert.deepEqual(texts(page, '#pbody .frow.scope .mono'), ['#Install/Upgrade', '#Usage', '::Config.retries']);
});

test('each scope carries its mode mark, and a whole-file key marks its file row', () => {
  const page = open();
  assert.deepEqual(tips(page, '#pbody .frow.scope .mode'), ['exclusive', 'shared', 'exclusive']);
  assert.deepEqual(tips(page, '#pbody .frow.file .mode'), ['shared']);
});

test('the Files tab counts files, not keys', () => {
  const page = open();
  const tab = page.$$('.tabs button').find((b) => b.dataset.k === 'files');
  assert.equal(tab.textContent.trim(), 'Files2');
});
