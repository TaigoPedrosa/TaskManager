import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { openPage, waitFor } from './browser.mjs';
import { servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const q = (sel) => `document.querySelector(${JSON.stringify(sel)})`;
const qa = (sel) => `[...document.querySelectorAll(${JSON.stringify(sel)})]`;

async function openData(data, { width = 1440, height = 900 } = {}) {
  const html = servedPage();
  const at = html.indexOf('<script');
  const page = `${html.slice(0, at)}<script>window.STATIC_DATA = ${JSON.stringify(data).replaceAll('<', '\\u003c')};</script>${html.slice(at)}`;
  const opened = await openPage({ html: page, path: '/#/stats', width, height });
  await waitFor(() => opened.eval(`!!${q('.statspage')}`), 'the stats page');
  return opened;
}

const luminance = (hex) => {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255).map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const contrastOnWhite = (hex) => 1.05 / (luminance(hex) + 0.05);

test('figures groups the window by harness then tier, with a tierless run under other and no byHarn or byTier', async () => {
  const page = await openData(seeded('full'));
  try {
    const out = await page.eval(`(() => {
      const [from, to] = stRange(store.estate);
      const F = figures({ from, to }, {}, store.estate);
      const rs = F.rs;
      const want = {};
      rs.forEach((x) => { if (!x.r.harness) return; const g = (want[x.r.harness] = want[x.r.harness] || {}); const k = x.r.tier || 'other'; g[k] = (g[k] || 0) + (x.e - x.s); });
      const got = {};
      Object.entries(F.byHarnTier).forEach(([h, g]) => { got[h] = {}; Object.entries(g).forEach(([k, x]) => { got[h][k] = x.t; }); });
      const shape = Object.values(F.byHarnTier).flatMap((g) => Object.values(g)).every((x) => typeof x.t === 'number' && typeof x.n === 'number' && Array.isArray(x.models));
      return { want, got, shape, hasOld: 'byHarn' in F || 'byTier' in F };
    })()`);
    assert.deepEqual(out.got, out.want);
    assert.ok(Object.keys(out.got).length > 0);
    assert.equal(out.shape, true);
    assert.equal(out.hasOld, false);
  } finally {
    await page.close();
  }
});

test('the stats page draws one By harness and tier chart in the wide column with a group per harness and a bar per tier', async () => {
  const page = await openData(seeded('full'));
  try {
    const out = await page.eval(`(() => {
      const [from, to] = stRange(store.estate);
      const F = figures({ from, to }, {}, store.estate);
      const chart = ${q('.cols2 > div:first-child #harness')};
      const heads = ${qa('.statspage .chart h3')}.map((h) => h.firstChild.textContent);
      return {
        heads,
        inWide: !!chart,
        groups: [...chart.querySelectorAll('.hgroup')].map((g) => ({
          harness: g.querySelector('.run').className.match(/h-(\\S+)/)[1],
          chip: g.querySelector('.run').textContent,
          bars: [...g.querySelectorAll('.hb.tier')].map((b) => ({
            lead: b.firstElementChild.className,
            hasIcon: !!b.querySelector('.ic svg'),
            label: b.firstElementChild.textContent.trim(),
            fill: b.querySelector('.stack i').style.background,
            width: parseFloat(b.querySelector('.stack i').style.width),
            value: b.querySelector('.v').textContent,
            tip: b.getAttribute('data-tip'),
          })),
        })),
        used: Object.fromEntries(Object.entries(F.byHarnTier).map(([h, g]) => [h, Object.keys(g)])),
        models: F.byHarnTier,
      };
    })()`);
    assert.equal(out.inWide, true);
    assert.equal(out.heads.filter((h) => h === 'By harness and tier').length, 1);
    assert.ok(!out.heads.includes('By harness') && !out.heads.includes('By tier'));
    assert.deepEqual(out.groups.map((g) => g.harness).sort(), Object.keys(out.used).sort());
    const order = ['light', 'standard', 'strong', 'other'];
    out.groups.forEach((g) => {
      assert.equal(g.chip, g.harness);
      const tiers = out.used[g.harness].slice().sort((a, b) => order.indexOf(a) - order.indexOf(b));
      assert.equal(g.bars.length, tiers.length);
      g.bars.forEach((b, i) => {
        if (tiers[i] === 'other') {
          assert.equal(b.label, 'Other');
          assert.equal(b.hasIcon, false);
          assert.match(b.fill, /var\(--grey\)|rgb/);
        } else {
          assert.equal(b.hasIcon, true);
          assert.ok(b.lead.includes(`tier-${tiers[i]}`));
          assert.match(b.fill, new RegExp(`--t-${tiers[i]}|rgb`));
        }
        assert.ok(b.tip.startsWith(`${g.harness}\n`));
        assert.match(b.tip, /\d+ steps/);
      });
    });
    const widths = out.groups.flatMap((g) => g.bars.map((b) => b.width));
    assert.equal(Math.max(...widths), 100);
  } finally {
    await page.close();
  }
});

test('tokens.css holds three distinct tier colours with 3:1 contrast against white', () => {
  const css = readFileSync(new URL('../../src/taskmanager/web/static/tokens.css', import.meta.url), 'utf8');
  const colours = ['light', 'standard', 'strong'].map((t) => css.match(new RegExp(`--t-${t}:(#[0-9A-Fa-f]{6})`))?.[1]);
  colours.forEach((c) => assert.ok(c, 'tier colour present'));
  assert.equal(new Set(colours.map((c) => c.toLowerCase())).size, 3);
  colours.forEach((c) => assert.ok(contrastOnWhite(c) >= 3, `${c} contrast ${contrastOnWhite(c)}`));
});
