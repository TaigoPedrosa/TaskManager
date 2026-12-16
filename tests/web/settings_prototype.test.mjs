import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadPage } from './dom.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const html = readFileSync(path.join(here, '../../design/settings.dc.html'), 'utf8');

function prototype() {
  return loadPage({
    html,
    beforeScripts: (w) => {
      w.structuredClone = structuredClone;
      w.ResizeObserver = class { observe() {} };
      w.document.documentElement.style.setProperty = () => {};
    },
  });
}

function force(page, state) {
  page.$(`[data-pb="cfg"][data-v="${state}"]`).click();
}

test('the no file state draws every key empty', () => {
  const page = prototype();
  force(page, 'empty');
  for (const section of page.$$('.mnav button[data-sec]')) {
    section.click();
    const values = page.$$('.setrow .v');
    assert.ok(values.length > 0, `${section.dataset.sec} draws rows`);
    for (const v of values) {
      assert.equal(v.querySelectorAll('.ro-val').length, 0, `${section.dataset.sec} row shows a stored value`);
      for (const input of v.querySelectorAll('input')) assert.equal(input.value, '');
    }
  }
});

test('a failed config read draws its error in the modal body', () => {
  const page = prototype();
  force(page, 'failed');
  const alert = page.$('.mcont [role="alert"]');
  assert.ok(alert, 'the body holds an alert');
  assert.match(alert.textContent, /mapping values are not allowed here/);
  assert.equal(page.$$('.setrow').length, 0);
});
