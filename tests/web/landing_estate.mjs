import fs from 'node:fs';
import { seeded } from './seeded.mjs';

const fixture = JSON.parse(fs.readFileSync(new URL('./fixtures/landing.json', import.meta.url), 'utf8'));
const H = 3600000;
const MIN = 60000;

const iso = (t) => new Date(t).toISOString();

// The seeded full estate with its runs and landings replaced by a hand-built set drawn from the
// landing fixture: every landing's phases are the fixture's, moved to start at `at`.
//   default: succeeded, own_defect, expired and parked landings, and a plan and a spec that landed
//   parked: only the parked landing
//   empty: no landing
export function landingEstate(variant = 'default') {
  const data = structuredClone(seeded('full'));
  const now = Date.parse(data.estate.meta.now);
  const base = data.estate.runs.find((r) => r.step === 'implement');
  const shift = (t) => iso(t);
  const merge = (node, round, start, end, outcome) => ({ ...base, id: `m-${node}-${round}`, node, step: 'merge', round, outcome, start: shift(start), end: end === null ? null : shift(end), start_ev: `ms-${node}-${round}`, end_ev: `me-${node}-${round}` });
  const work = (node, step, start, end, outcome) => ({ ...base, id: `w-${node}-${step}`, node, step, round: 1, outcome, start: shift(start), end: shift(end), start_ev: `ws-${node}-${step}`, end_ev: `we-${node}-${step}` });
  const landing = (id, node, at, state, extra = {}) => {
    const moved = (t) => iso(Date.parse(t) - Date.parse(fixture.landing.started_at) + at);
    const l = structuredClone(fixture.landing);
    l.phases.forEach((p) => {
      p.started_at = moved(p.started_at);
      p.ended_at = moved(p.ended_at);
      p.parts.forEach((q) => { q.started_at = moved(q.started_at); });
    });
    return { ...l, id, node, state, started_at: moved(l.started_at), ended_at: moved(l.ended_at), rows: l.rows.map((w) => ({ ...w, node, started_at: moved(w.started_at) })), ...extra };
  };
  const done = (l) => ({ ...l, rows: l.rows.map((w) => ({ ...w, passed: false })), phases: l.phases.map((p, i) => (i === l.phases.length - 1 ? { ...p, outcome: 'own_defect' } : p)) });
  const parkedAt = (id, node, at) => {
    const l = landing(id, node, at, 'needs_agent');
    return { ...l, ended_at: null, phases: l.phases.slice(0, 2).map((p, i) => (i === 1 ? { ...p, outcome: 'needs_agent' } : p)), rows: [] };
  };
  const expired = (id, node, at) => {
    const l = landing(id, node, at, 'expired');
    return { ...l, phases: l.phases.slice(0, 2), ended_at: l.phases[1].ended_at, rows: [] };
  };
  const a = (h) => now - h * H;
  const runs = [
    work('S1-P1-landed', 'implement', a(30), a(29), 'complete'),
    work('S1-P1-landed', 'review', a(28.5), a(28), 'approve'),
    merge('S1-P1-landed', 1, a(27) - MIN, a(27) + 11 * MIN, 'landed'),
    work('S2-P-t', 'implement', a(22), a(21), 'complete'),
    merge('S2-P-t', 1, a(20) - MIN, a(20) + 11 * MIN, 'own_defect'),
    merge('S2-P-t', 2, a(19) - MIN, a(19) + 11 * MIN, 'landed'),
    merge('S2-P', 1, a(17) - MIN, a(17) + 11 * MIN, 'landed'),
    merge('S2', 1, a(10) - MIN, a(10) + 11 * MIN, 'landed'),
    work('S1-P3-t', 'implement', a(8), a(7), 'complete'),
    merge('S1-P3-t', 1, a(6) - MIN, a(6) + 11 * MIN, 'landed'),
    work('S1-P1-queued', 'implement', a(14), a(13), 'complete'),
    merge('S1-P1-queued', 1, a(12) - MIN, a(12) + 5 * MIN, 'release'),
    merge('S1-P1-merging', 1, now - 20 * MIN, null, 'running'),
  ];
  const landings = {
    default: [
      landing('land-aaaaaaaaaaaa', 'S1-P1-landed', a(27), 'succeeded'),
      done(landing('land-bbbbbbbbbbbb', 'S2-P-t', a(20), 'own_defect')),
      landing('land-cccccccccccc', 'S2-P-t', a(19), 'succeeded'),
      landing('land-dddddddddddd', 'S2-P', a(17), 'succeeded'),
      landing('land-eeeeeeeeeeee', 'S2', a(10), 'succeeded'),
      landing('land-ffffffffffff', 'S1-P3-t', a(6), 'succeeded'),
      expired('land-111111111111', 'S1-P1-queued', a(12)),
      parkedAt('land-222222222222', 'S1-P1-merging', now - 20 * MIN),
    ],
    parked: [parkedAt('land-222222222222', 'S1-P1-merging', now - 20 * MIN)],
    empty: [],
  }[variant];
  data.estate.runs = runs.sort((x, y) => Date.parse(x.start) - Date.parse(y.start) || (x.id < y.id ? -1 : 1));
  data.estate.landings = landings.sort((x, y) => Date.parse(x.started_at) - Date.parse(y.started_at) || (x.id < y.id ? -1 : 1));
  return data;
}
