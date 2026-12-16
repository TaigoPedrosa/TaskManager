import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

// settings.js draws into `#modal`, which this context does not have, so only its state moves.
function load() {
  const reads = [];
  const answers = [];
  const store = {
    estate: { meta: { config: 'h1' } },
    on() {},
    config: async () => {
      reads.push(1);
      return { doc: answers.shift() };
    },
  };
  const document = { head: null, addEventListener() {}, getElementById: () => null };
  const ctx = vm.createContext({ store, document, window: {}, esc: String, I: () => '', toast() {}, refusalToast() {}, go() {} });
  vm.runInContext(fs.readFileSync(new URL('../../src/taskmanager/web/static/js/settings.js', import.meta.url), 'utf8'), ctx);
  const run = (code) => vm.runInContext(code, ctx);
  return { store, reads, answers, run, ctx };
}

const doc = (hash, stored) => ({ stored, env: {}, editable: ['dispatch.slots', 'verify_jobs', 'dispatch.max_light'], repos: [], harnesses: [], hash });
const settle = () => new Promise((resolve) => setImmediate(resolve));

test('the frame handler reads the document again only when meta.config moves', async () => {
  const { store, reads, answers, run } = load();
  answers.push(doc('h1', { 'dispatch.slots': 12 }));
  run('SETTINGS.open = true');
  await run('settingsRead()');
  assert.equal(reads.length, 1);

  run('settingsFrame()');
  await settle();
  assert.equal(reads.length, 1, 'the same hash reads nothing');

  store.estate.meta.config = undefined;
  run('settingsFrame()');
  await settle();
  assert.equal(reads.length, 1, 'a page that carries no meta.config reads nothing');

  store.estate.meta.config = 'h2';
  answers.push(doc('h2', { 'dispatch.slots': 20 }));
  run('settingsFrame()');
  await settle();
  assert.equal(reads.length, 2, 'a moved hash reads once');
  assert.equal(run('settingsText("dispatch.slots")'), '20');

  run('settingsFrame()');
  await settle();
  assert.equal(reads.length, 2, 'the hash read is the one seen');

  run('SETTINGS.open = false');
  store.estate.meta.config = 'h3';
  run('settingsFrame()');
  await settle();
  assert.equal(reads.length, 2, 'a closed modal reads nothing');
});

test('a failed read is tried again when the file moves and not on every frame', async () => {
  const { store, reads, answers, run, ctx } = load();
  ctx.store.config = async () => {
    reads.push(1);
    return { error: 'config.yaml: line 7' };
  };
  run('SETTINGS.open = true');
  await run('settingsRead()');
  run('settingsFrame()');
  await settle();
  assert.equal(reads.length, 1);
  store.estate.meta.config = 'h2';
  run('settingsFrame()');
  await settle();
  assert.equal(reads.length, 2);
  assert.equal(answers.length, 0);
});

test('a read leaves a field being edited, a refused one included, as typed and refreshes the rest', async () => {
  const { reads, answers, run } = load();
  answers.push(doc('h1', { 'dispatch.slots': 12, verify_jobs: 3 }));
  run('SETTINGS.open = true');
  await run('settingsRead()');
  run('settingsTyped("dispatch.slots", "14")');
  run('settingsTyped("verify_jobs", "x")');
  run('SETTINGS.errors.verify_jobs = "verify_jobs: not an integer"');
  run('settingsTyped("dispatch.max_light", "")');

  answers.push(doc('h2', { 'dispatch.slots': 20, verify_jobs: 5, 'dispatch.max_light': 6 }));
  await run('settingsRead()');
  assert.equal(reads.length, 2);
  assert.equal(run('settingsShown("dispatch.slots")'), '14', 'a typed field keeps its text');
  assert.equal(run('settingsShown("verify_jobs")'), 'x', 'a refused field keeps its text');
  assert.equal(run('SETTINGS.errors.verify_jobs'), 'verify_jobs: not an integer');
  assert.equal(run('settingsShown("dispatch.max_light")'), '6', 'a field whose text is the stored one follows the read');
  assert.equal(run('settingsShown("dispatch.wave_size")'), '');
});
