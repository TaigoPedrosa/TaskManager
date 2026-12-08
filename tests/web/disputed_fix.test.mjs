import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

// The full fixture with `fix_disputed` set on `id`'s body as the server sends it.
async function openDisputed(id, disputed) {
  const d = structuredClone(seeded('full'));
  d.bodies[id].node.fix_disputed = disputed;
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(d).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  return openPage({ html: page, path: `/#/now?item=${id}` });
}

const facts = (page) => page.eval(`JSON.stringify([...document.querySelectorAll('#pbody .facts .k')].map((k) => [k.textContent, k.nextElementSibling.textContent]))`).then(JSON.parse);

for (const id of ['S1-P1-landed', 'S1-P1']) {
  test(`the item panel of ${id} shows a disputed fix awaiting its re-review, and nothing once a verdict cleared it`, async () => {
    for (const disputed of [true, false]) {
      const page = await openDisputed(id, disputed);
      try {
        const shown = (await facts(page)).filter(([k]) => k === 'Dispute');
        assert.deepEqual(shown, disputed ? [['Dispute', 'awaiting re-review']] : []);
        assert.deepEqual(page.errors, []);
      } finally {
        await page.close();
      }
    }
  });
}
