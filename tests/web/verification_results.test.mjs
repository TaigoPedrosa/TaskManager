import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

// The seed adds one file_exists row to this task and runs it with `tm verify run`.
const ID = 'S1-P1-ready';
const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const texts = (page, sel) => page.eval(`[...document.querySelectorAll(${JSON.stringify(sel)})].map((e) => e.textContent.trim())`);
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const pad = (n) => String(n).padStart(2, '0');
const shown = (iso) => { const d = new Date(iso); return `${MON[d.getMonth()]} ${d.getDate()} ${pad(d.getHours())}:${pad(d.getMinutes())}`; };

function checksOf(data) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  return openPage({ html: page, path: `/#/now?item=${ID}&tab=checks` });
}

test("the CLI's run reaches the body as the row's last result, and the estate row no longer carries a ledger verdict", () => {
  const { estate, bodies } = seeded('full');
  const [row] = bodies[ID].verifications;

  assert.equal(row.target_path, 'shared.txt');
  assert.equal(row.last.passed, true);
  assert.equal(row.last.timed_out, false);
  assert.equal(row.last.on_own_branch, false);
  assert.equal(row.last.ran_by, 'cli');
  assert.match(row.last.commit_sha, /^[0-9a-f]{40}$/);
  assert.equal(estate.nodes[ID].verify_failing, 0);
  assert.equal('verify' in estate.nodes[ID], false);
});

test('the panel draws the last run of each row: its state, the commit it read and when', async () => {
  const data = structuredClone(seeded('full'));
  const [row] = data.bodies[ID].verifications;
  const page = await openPage({ variant: 'full', path: `/#/now?item=${ID}&tab=checks` });
  try {
    assert.equal(await page.eval(`${q('#pbody .sect .crow .ic')}.className.includes('st-done')`), true);
    assert.ok((await texts(page, '#pbody .sect .crow .mono')).includes(row.last.commit_sha.slice(0, 7)));
    assert.ok((await page.eval(`${q('#pbody .sect h3')}.textContent`)).includes(shown(row.last.ran_at)));
    assert.equal(await page.eval(`${q('#pbody .sect h3 .ic')}.className.includes('st-done')`), true);
  } finally {
    await page.close();
  }
});

test("the panel shows a row's seconds beside its commit, and nothing for a row that holds none", async () => {
  const base = seeded('full');
  const [row] = base.bodies[ID].verifications;
  const cases = [[4.25, '4.3 s'], [null, null]];
  for (const [seconds, shownText] of cases) {
    const data = structuredClone(base);
    data.bodies[ID].verifications = [{ ...row, last: { ...row.last, seconds } }];
    const page = await checksOf(data);
    try {
      const drawn = await texts(page, '#pbody .sect .crow .mono');
      assert.deepEqual(drawn.filter((t) => /\d s$/.test(t)), shownText ? [shownText] : []);
    } finally {
      await page.close();
    }
  }
});

test('one failed row marks the header failed; a row never run leaves it pending', async () => {
  const base = seeded('full');
  const [row] = base.bodies[ID].verifications;
  const never = { ...row, id: row.id + 1, target_path: 'never.txt', last: null };
  const cases = [
    [[{ ...row, last: { ...row.last, passed: false } }, never], 'st-failed', ['st-failed', 'st-pending']],
    [[row, never], 'st-pending', ['st-done', 'st-pending']],
  ];
  for (const [rows, header, icons] of cases) {
    const data = structuredClone(base);
    data.bodies[ID].verifications = rows;
    const page = await checksOf(data);
    try {
      assert.equal(await page.eval(`${q('#pbody .sect h3 .ic')}.className.includes(${JSON.stringify(header)})`), true, header);
      const drawn = await page.eval(`[...${q('#pbody .sect')}.querySelectorAll('.crow > .ic')].map((e) => e.className)`);
      assert.equal(drawn.length, icons.length);
      icons.forEach((cls, i) => assert.ok(drawn[i].includes(cls), cls));
    } finally {
      await page.close();
    }
  }
});

test('no run at all draws no header verdict and no commit', async () => {
  const data = structuredClone(seeded('full'));
  data.bodies[ID].verifications = data.bodies[ID].verifications.map((v) => ({ ...v, last: null }));
  const page = await checksOf(data);
  try {
    assert.equal(await page.eval(`${q('#pbody .sect h3 .ic')} === null`), true);
    assert.equal(await page.eval(`${q('#pbody .sect .crow .ic')}.className.includes('st-pending')`), true);
    assert.deepEqual(await page.eval(`[...${q('#pbody .sect')}.querySelectorAll('.crow .mono')].map((e) => e.textContent)`), ['shared.txt']);
  } finally {
    await page.close();
  }
});
