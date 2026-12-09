import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { loadPage } from './dom.mjs';
import { landingEstate } from './landing_estate.mjs';

const fixture = JSON.parse(fs.readFileSync(new URL('./fixtures/landing.json', import.meta.url), 'utf8'));
const H = 3600000;

// A static export of `data` with every view drawn from the landings, read at meta.now.
function open(data) {
  const page = loadPage({ url: '/stats', beforeScripts: (w) => { w.STATIC_DATA = { estate: data.estate, bodies: {}, events: { events: [] } }; } });
  const now = Date.parse(data.estate.meta.now);
  return { page, now };
}

const msOf = (iso) => Date.parse(iso);

test('a merge run\'s agent time excludes its node\'s landing phases', () => {
  const data = landingEstate();
  const { page, now } = open(data);
  const node = 'S1-P1-landed';
  const run = data.estate.runs.find((r) => r.node === node && r.step === 'merge');
  const landing = data.estate.landings.find((l) => l.node === node);
  const phaseMs = landing.phases.reduce((n, p) => n + (msOf(p.ended_at) - msOf(p.started_at)), 0);
  const span = msOf(run.end) - msOf(run.start);
  assert.ok(phaseMs > 0 && phaseMs < span);
  const out = page.run(`(() => { const F = figures({ from: ${now - 40 * H}, to: ${now} }, { sp: ['S1'], pl: ['S1-P1'] }); return F.rs.filter((x) => x.r.node === ${JSON.stringify(node)} && x.r.step === 'merge').map((x) => [x.s, x.e]); })()`);
  const kept = out.reduce((n, [s, e]) => n + (e - s), 0);
  assert.equal(kept, span - phaseMs);
  const phases = landing.phases.map((p) => [msOf(p.started_at), msOf(p.ended_at)]);
  out.forEach(([s, e]) => phases.forEach(([ps, pe]) => assert.ok(e <= ps || s >= pe, 'an agent piece overlaps a phase')));
});

test('tlTiles buckets exclude a node\'s landing phases', () => {
  const data = landingEstate();
  const { page } = open(data);
  const node = 'S1-P1-landed';
  const run = data.estate.runs.find((r) => r.node === node && r.step === 'merge');
  const landing = data.estate.landings.find((l) => l.node === node);
  const win = { from: msOf(run.start), to: msOf(run.end) };
  const heights = page.run(`(() => {
    const F = figures(${JSON.stringify(win)}, { pl: ['S1-P1'], k: ['merge'] });
    return [...tlTiles(F).matchAll(/<i style="flex:1;height:([\\d.]+)%/g)].map((m) => Number(m[1]));
  })()`);
  const buckets = heights.length;
  const bw = (win.to - win.from) / buckets;
  const phases = landing.phases.map((p) => [msOf(p.started_at), msOf(p.ended_at)]);
  const busy = (i) => {
    const lo = win.from + bw * i;
    const hi = lo + bw;
    const inPhase = phases.reduce((n, [s, e]) => n + Math.max(0, Math.min(hi, e) - Math.max(lo, s)), 0);
    return (hi - lo - inPhase) / bw;
  };
  const want = Array.from({ length: buckets }, (_, i) => busy(i));
  const top = Math.max(1, ...want);
  assert.ok(want.some((v) => v === 0), 'a bucket lies wholly inside the landing');
  want.forEach((v, i) => assert.ok(Math.abs(heights[i] - (v / top) * 100) < 0.01, `bucket ${i}: ${heights[i]} against ${(v / top) * 100}`));
});

test('lands counts a spec landing, and lead holds a spec entry whose first segment is tasks', () => {
  const { page, now } = open(landingEstate());
  const out = JSON.parse(page.run(`JSON.stringify((() => { const F = figures({ from: ${now - 40 * H}, to: ${now} }); return { lands: F.lands.map((r) => [r.node, store.estate.nodes[r.node].kind]), lead: F.lead.map((x) => ({ id: x.id, kind: x.kind, v: x.v, first: x.segs[0][0], segs: x.segs })), med: ['task', 'plan', 'spec'].map((k) => F.medOf(k)) }; })())`));
  assert.ok(out.lands.some(([, kind]) => kind === 'spec'), 'a spec landing is counted');
  assert.ok(out.lands.some(([, kind]) => kind === 'plan'), 'a plan landing is counted');
  const spec = out.lead.find((x) => x.kind === 'spec');
  assert.ok(spec, 'lead holds a spec entry');
  assert.equal(spec.first, 'tasks');
  assert.ok(spec.segs.every(([, ms]) => ms >= 0));
  assert.ok(out.lead.find((x) => x.kind === 'task'));
  assert.equal(out.med[2], spec.v);
});

test('landEnded\'s denominator excludes a parked landing that landParked counts', () => {
  const data = landingEstate();
  const { page, now } = open(data);
  const out = JSON.parse(page.run(`JSON.stringify((() => { const F = figures({ from: ${now - 40 * H}, to: ${now} }); return { ended: F.landEnded.map((l) => l.id), parked: F.landParked.map((l) => l.id), slow: F.slowLand.map((l) => l.id) }; })())`));
  const parked = data.estate.landings.filter((l) => l.state === 'needs_agent' && l.ended_at === null).map((l) => l.id);
  assert.deepEqual(out.parked, parked);
  assert.ok(parked.length > 0);
  parked.forEach((id) => assert.ok(!out.ended.includes(id), 'parked landing is in the denominator'));
  assert.deepEqual(out.ended.length, data.estate.landings.filter((l) => l.ended_at !== null).length);
  parked.forEach((id) => assert.ok(out.slow.includes(id)));
});

test('slowRows leaves out a row that never started, whichever window is read', () => {
  const data = landingEstate();
  const landing = data.estate.landings.find((l) => l.rows.length > 0);
  const unstarted = { ...landing.rows[0], row_key: 'cached-pass', label: 'cached pass', started_at: null };
  landing.rows.push(unstarted);
  const { page, now } = open(data);
  const labels = JSON.parse(page.run(`JSON.stringify(figures({ from: ${now - 400 * H}, to: ${now} }).slowRows.map((g) => g.label))`));
  assert.ok(labels.length > 0);
  assert.ok(!labels.includes('cached pass'));
});

test('mdlLanding gives the fixture job\'s active, parked, gate and lock as Job\'s methods do', () => {
  const { page } = open(landingEstate());
  const now = Date.parse(fixture.now);
  for (const source of [fixture.job, fixture.landing]) {
    const l = JSON.parse(page.run(`JSON.stringify((() => { const l = mdlLanding(${JSON.stringify(source)}, ${now}); return { active: l.active, parked: l.parked, gate: l.gate, lock: l.lock }; })())`));
    assert.deepEqual(l, { active: fixture.expect.active * 1000, parked: fixture.expect.parked * 1000, gate: fixture.expect.gate * 1000, lock: fixture.expect.lock * 1000 });
  }
});
