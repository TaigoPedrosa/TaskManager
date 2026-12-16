import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

// The full fixture with `resync` set on `id`'s body as the server sends it.
async function openResynced(id, resync) {
  const d = structuredClone(seeded('full'));
  d.bodies[id].node.resync = resync;
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(d).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  return openPage({ html: page, path: `/#/now?item=${id}` });
}

const facts = (page) => page.eval(`JSON.stringify([...document.querySelectorAll('#pbody .facts .k')].map((k) => [k.textContent, k.nextElementSibling.textContent]))`).then(JSON.parse);

const A = 'a'.repeat(40);
const B = 'b'.repeat(40);

for (const [resync, shown] of [
  [{ core: [A] }, [['Resolved sync', 'aaaaaaa awaiting re-review']]],
  [{ core: [A], web: [B] }, [['Resolved sync', 'core aaaaaaa · web bbbbbbb awaiting re-review']]],
  [{}, []],
]) {
  test(`the container panel shows the resolved syncs ${JSON.stringify(Object.keys(resync))} awaiting their review, and nothing once none is owed`, async () => {
    const page = await openResynced('S1-P1', resync);
    try {
      assert.deepEqual((await facts(page)).filter(([k]) => k === 'Resolved sync'), shown);
      assert.deepEqual(page.errors, []);
    } finally {
      await page.close();
    }
  });
}
