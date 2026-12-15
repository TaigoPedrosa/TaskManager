import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const ID = 'S1-P1-fixing';

function findingsOf(data) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  return openPage({ html: page, path: `/#/now?item=${ID}&tab=findings` });
}

const TEXT = 'own verifications red:\nFAIL `a` **b** <b>x</b>\nlast line';

async function drawn(source) {
  const data = structuredClone(seeded('full'));
  const [finding] = data.bodies[ID].findings;
  data.bodies[ID].findings = [{ ...finding, source, breaks: TEXT }];
  const page = await findingsOf(data);
  try {
    const row = await page.eval(`(() => {
      const el = [...document.querySelectorAll('#pbody .crow')][0].querySelector(':scope > div > div:first-child');
      return JSON.stringify({ text: el.textContent, marks: el.querySelectorAll('code,strong,b').length, white: getComputedStyle(el).whiteSpace });
    })()`);
    assert.deepEqual(page.errors, []);
    return JSON.parse(row);
  } finally {
    await page.close();
  }
}

for (const source of ['landing', 'merge']) {
  test(`a ${source} finding is escaped plain text with its line breaks kept`, async () => {
    assert.deepEqual(await drawn(source), { text: TEXT, marks: 0, white: 'pre-wrap' });
  });
}

test('a review finding keeps its inline markup', async () => {
  const row = await drawn('review');
  assert.equal(row.marks, 2);
  assert.notEqual(row.white, 'pre-wrap');
});
