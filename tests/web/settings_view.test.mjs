import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openPage, waitFor } from './browser.mjs';
import { exportedFull, recorded } from './estates.mjs';
import { seeded } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;

// The served estate with a settings document, which an export never holds.
const withConfig = (config) => ({ ...seeded('full'), config });
const body = () => structuredClone(recorded('config_body.py'));

// `fetch` answers a config read with the document the test holds and a write with the status the
// test chooses, recording each write; a write that is accepted moves the stored value the next read
// returns, as the server would.
const FETCH = `(() => {
  window.__calls = [];
  window.__status = 200;
  window.__detail = null;
  window.fetch = async (url, init = {}) => {
    const method = init.method ?? 'GET';
    if (method === 'GET') {
      const doc = window.__config;
      return doc.error === undefined
        ? { ok: true, status: 200, json: async () => structuredClone(doc) }
        : { ok: false, status: 400, json: async () => ({ detail: doc.error }) };
    }
    window.__calls.push({ url, method, body: init.body });
    const status = window.__status;
    if (status < 400) {
      const key = decodeURIComponent(url.split('/').pop());
      const stored = window.__config.stored;
      if (method === 'DELETE') delete stored[key];
      else stored[key] = Number.isNaN(Number(JSON.parse(init.body).value)) ? JSON.parse(init.body).value : Number(JSON.parse(init.body).value);
    }
    return { ok: status < 400, status, json: async () => (window.__detail ? { detail: window.__detail } : {}) };
  };
})()`;

// A static page draws no cog, so the page loads as one, then stops being one and takes the route.
async function opened(data, route = '/#/now?settings=dispatch', options = {}) {
  const page = await openPage({ data, path: '/#/specs', ...options });
  await page.eval(`window.__config = ${JSON.stringify(data.config)}; delete window.STATIC_DATA`);
  await page.eval(FETCH);
  await page.eval(`location.hash = ${JSON.stringify(route.replace('/#', ''))}`);
  if (route.includes('settings=')) await waitFor(() => page.eval(`!!${q('#modal [role=dialog]')}`), 'the settings modal');
  return page;
}

async function withPage(data, route, fn) {
  const page = await opened(data, route);
  try {
    await fn(page);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
}

const field = (key) => `#modal [data-key="${key}"]`;
const value = (page, key) => page.eval(`${q(field(key))}.value`);
const calls = (page) => page.eval('window.__calls');
const toastText = (page) => page.eval(`${q('#toast-root .toast')}?.textContent.trim() ?? null`);
const type = (page, key, text) => page.eval(`(() => { const e = ${q(field(key))}; e.focus(); e.value = ${JSON.stringify(text)}; e.dispatchEvent(new Event('input', { bubbles: true })); })()`);
const active = (page) => page.eval(`(() => { const a = document.activeElement; return { id: a.id, fk: a.dataset.fk ?? null, inModal: !!a.closest('#modal') }; })()`);

test('the cog at the end of the top bar opens the modal on Dispatch with focus inside it', async () => {
  const config = body();
  await withPage(withConfig(config), '/#/now', async (page) => {
    assert.equal(await page.eval(`${q('#modal.on')} === null`), true);
    assert.equal(await page.eval(`${q('#top').concat('.lastElementChild')}.id`), 'cog');
    assert.equal(await page.eval(`${q('#cog')}.getAttribute('aria-label')`), 'Settings');
    await page.click('#cog');
    await waitFor(() => page.eval(`!!${q('#modal [role=dialog]')}`), 'the modal');
    assert.equal(await page.eval(`${q('#modal [role=dialog]')}.getAttribute('aria-modal')`), 'true');
    assert.equal((await active(page)).inModal, true);
    assert.equal(await page.eval(`${q('.mhead span')}.textContent`), 'Dispatch');
    assert.equal(await value(page, 'dispatch.slots'), '12');
    assert.equal(await value(page, 'dispatch.max_light'), '');
    assert.equal(await page.eval('location.hash'), '#/now?settings=dispatch');
  });
});

test('the Repos section shows a gate command as text, a budget in a field and an unstored codegraph unpressed', async () => {
  await withPage(withConfig(body()), '/#/now?settings=repos', async (page) => {
    assert.equal(await page.eval(`${q('.mhead span')}.textContent`), 'Repos');
    assert.equal(await page.eval(`${q('[data-row="repos.core.gates.main.command"] .ro-val')}.textContent`), 'true');
    assert.equal(await page.eval(`${qa('[data-row="repos.core.gates.main.command"] input').concat('.length')}`), 0);
    assert.equal(await value(page, 'repos.core.gates.main.budget'), '200');
    assert.equal(await page.eval(`${qa('[data-row="repos.core.codegraph"] [aria-pressed=true]').concat('.length')}`), 0);
    assert.equal(await page.eval(`${qa('[data-row="repos.core.codegraph"] [aria-pressed=false]').concat('.length')}`), 2);
  });
});

test('Enter on an edited field sends a PUT, toasts the key and reads the document again', async () => {
  await withPage(withConfig(body()), undefined, async (page) => {
    await type(page, 'dispatch.slots', '14');
    await page.key('Enter');
    await waitFor(() => toastText(page), 'the toast');
    assert.equal(await toastText(page), 'Set dispatch.slots');
    assert.deepEqual(await calls(page), [{ url: '/api/config/dispatch.slots', method: 'PUT', body: '{"value":"14"}' }]);
    await waitFor(async () => (await value(page, 'dispatch.slots')) === '14', 'the document read again');
  });
});

test('an emptied field sends a DELETE on blur and an unchanged field sends nothing', async () => {
  await withPage(withConfig(body()), undefined, async (page) => {
    await page.eval(`${q(field('dispatch.wave_size'))}.focus()`);
    await page.eval('document.activeElement.blur()');
    await type(page, 'dispatch.slots', '12');
    await page.eval('document.activeElement.blur()');
    assert.deepEqual(await calls(page), []);

    await type(page, 'dispatch.slots', '');
    await page.eval('document.activeElement.blur()');
    await waitFor(async () => (await calls(page)).length === 1, 'the delete');
    assert.deepEqual((await calls(page))[0], { url: '/api/config/dispatch.slots', method: 'DELETE', body: '{}' });
    assert.equal(await toastText(page), 'Unset dispatch.slots');
  });
});

test('the clear button of a stored field sends a DELETE and the read empties the field', async () => {
  await withPage(withConfig(body()), '/#/now?settings=checks', async (page) => {
    await page.click('[aria-label="Unset verify_jobs"]');
    await waitFor(async () => (await calls(page)).length === 1, 'the delete');
    assert.deepEqual((await calls(page))[0], { url: '/api/config/verify_jobs', method: 'DELETE', body: '{}' });
    await waitFor(async () => (await value(page, 'verify_jobs')) === '', 'the field emptied by the read');
  });
});

test('a refused write marks the field with the answer and keeps the text, and a 500 reads HTTP 500', async () => {
  await withPage(withConfig(body()), undefined, async (page) => {
    await page.eval('window.__status = 400; window.__detail = "dispatch.slots: must be at least 1"');
    await type(page, 'dispatch.slots', '0');
    await page.key('Enter');
    await waitFor(() => page.eval(`!!${q('[data-row="dispatch.slots"] .err')}`), 'the refusal');
    assert.equal(await page.eval(`${q('[data-row="dispatch.slots"] .err')}.textContent`), 'dispatch.slots: must be at least 1');
    assert.equal(await page.eval(`${q(field('dispatch.slots'))}.getAttribute('aria-invalid')`), 'true');
    assert.equal(await value(page, 'dispatch.slots'), '0');
    assert.equal(await toastText(page), null);

    await page.eval('window.__status = 500; window.__detail = null');
    await type(page, 'dispatch.slots', '9');
    await page.key('Enter');
    await waitFor(async () => (await page.eval(`${q('[data-row="dispatch.slots"] .err')}?.textContent`)) === 'HTTP 500', 'HTTP 500');
    assert.equal(await value(page, 'dispatch.slots'), '9');
  });
});

test('escape in an edited field reverts the draft and closes nothing', async () => {
  await withPage(withConfig(body()), undefined, async (page) => {
    await type(page, 'dispatch.slots', '99');
    await page.key('Escape');
    assert.equal(await value(page, 'dispatch.slots'), '12');
    assert.equal(await page.eval(`!!${q('#modal [role=dialog]')}`), true);
    assert.deepEqual(await calls(page), []);
  });
});

test('Tab stays inside the modal and an Escape with nothing edited closes it', async () => {
  await withPage(withConfig(body()), undefined, async (page) => {
    for (let i = 0; i < 30; i += 1) {
      await page.key('Tab');
      const now = await active(page);
      assert.equal(now.inModal, true, `Tab ${i} left the modal for ${JSON.stringify(now)}`);
    }
    await page.eval(`${qa('#modal button, #modal input').concat('.filter((e) => e.getClientRects().length).at(-1)')}.focus()`);
    await page.eval(`document.activeElement.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }))`);
    assert.equal((await active(page)).fk, 'sec:dispatch');
    await page.eval(`document.activeElement.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true }))`);
    assert.equal((await active(page)).inModal, true);
    assert.notEqual((await active(page)).fk, 'sec:dispatch');

    await page.key('Escape');
    await waitFor(async () => !(await page.eval(`!!${q('#modal [role=dialog]')}`)), 'the modal closed');
    assert.equal((await active(page)).id, 'cog');
    assert.equal(await page.eval('location.hash'), '#/now');
  });
});

test('escape over the settings modal closes only the modal and keeps the open item', async () => {
  const data = withConfig(body());
  const item = Object.keys(data.bodies)[0];
  await withPage(data, `/#/now?item=${item}&settings=dispatch`, async (page) => {
    await type(page, 'dispatch.slots', '99');
    await page.key('Escape');
    assert.equal(await page.eval('location.hash.includes("item=")'), true);
    assert.equal(await value(page, 'dispatch.slots'), '12');
    await page.key('Escape');
    await waitFor(async () => !(await page.eval(`!!${q('#modal [role=dialog]')}`)), 'the modal closed');
    assert.equal(await page.eval(`location.hash.includes('item=${item}')`), true);
  });
});

test('a key an environment variable names shows the variable and no value, read-only', async () => {
  const config = body();
  config.env = { worktree_dir: 'TM_WORKTREES' };
  config.editable.push('worktree_dir');
  await withPage(withConfig(config), '/#/now?settings=estate', async (page) => {
    assert.equal(await page.eval(`${q('[data-row="worktree_dir"] .chip.env')}.textContent.trim()`), 'TM_WORKTREES');
    assert.equal(await page.eval(`${qa('[data-row="worktree_dir"] input').concat('.length')}`), 0);
    assert.equal(await page.eval(`${q('#modal')}.textContent.includes('/secret')`), false);
  });
});

test('a document that failed to read draws an empty, disabled body and a toast with the error', async () => {
  const error = 'config.yaml: line 7: mapping values are not allowed here';
  await withPage(withConfig({ error }), '/#/now?settings=dispatch', async (page) => {
    assert.equal(await page.eval(`${q('#modal .mcont [role=alert]')}.textContent.trim()`), error);
    assert.equal(await page.eval(`${qa('#modal .mcont input, #modal .mcont [data-bool]').concat('.length')}`), 0);
    assert.equal(await toastText(page), error);
  });
});

test('an exported page draws no cog and opens no modal', async () => {
  const html = exportedFull();
  const page = await openPage({ html, path: '/#/now?settings=dispatch' });
  try {
    await waitFor(() => page.eval(`!!${q('#nav')}`), 'the top bar');
    assert.equal(await page.eval(`${q('#cog')}`), null);
    assert.equal(await page.eval(`${q('#modal')}.children.length`), 0);
    assert.deepEqual(page.errors, []);
  } finally {
    await page.close();
  }
});
