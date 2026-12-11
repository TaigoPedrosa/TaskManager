import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { chromeBinary, openPage, waitFor } from './browser.mjs';
import { seeded } from './seeded.mjs';

const alive = (pid) => { try { process.kill(pid, 0); return true; } catch { return false; } };

async function gone(pid) {
  const end = Date.now() + 5000;
  while (alive(pid)) {
    assert.ok(Date.now() < end, `chrome pid ${pid} is still running`);
    await new Promise((r) => setTimeout(r, 25));
  }
}

async function withPage(opts, fn) {
  const page = await openPage(opts);
  try { return await fn(page); } finally { await page.close(); }
}

// A guard deleted from openPage would resolve with a live Chrome: close it so the failure is an assertion, not a leak.
async function refuses(opts, expected) {
  const settled = await openPage(opts).then((page) => page, (e) => e);
  if (!(settled instanceof Error)) {
    await settled.close();
    assert.fail('openPage resolved');
  }
  assert.throws(() => { throw settled; }, expected);
}

async function withEnv(vars, fn) {
  const prev = {};
  for (const k of Object.keys(vars)) prev[k] = process.env[k];
  const set = (v) => { for (const [k, x] of Object.entries(v)) { if (x === undefined) delete process.env[k]; else process.env[k] = x; } };
  set(vars);
  try { return await fn(); } finally { set(prev); }
}

function scratch() {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'tm-browser-test-'));
  return { dir, done: () => rmSync(dir, { recursive: true, force: true }) };
}

// Resolved without chromeBinary, so deleting one of its branches fails a test and not this module's load.
const REAL = process.env.TM_CHROME || ['google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser']
  .map((n) => spawnSync('sh', ['-c', `command -v ${n}`], { encoding: 'utf8' }).stdout.trim()).find(Boolean);

// A script that records its argv then runs the real Chrome in its place, so the pid is Chrome's.
function recorder(file, record) {
  writeFileSync(file, `#!/bin/sh\nprintf '%s\\n' "$DBUS_SESSION_BUS_ADDRESS" "$(readlink /proc/$$/fd/1)" "$@" > '${record}'\nexec '${REAL}' "$@"\n`);
  chmodSync(file, 0o755);
}

async function launchedBy(env, records) {
  await withEnv(env, () => withPage({ html: '<p>x</p>', own: true }, async () => {}));
  return records.map((r) => existsSync(r));
}

test('a flex box measures 100 and 200 px children', () => withPage({
  html: '<div id=b style="display:flex;width:300px"><div id=a style="flex:1"></div><div id=c style="flex:2"></div></div>',
}, async (page) => {
  assert.deepEqual(await page.eval('[a, c].map((e) => e.getBoundingClientRect().width)'), [100, 200]);
}));

test('the full variant serves STATIC_DATA as the first script and the vendor scripts', async () => {
  const bodies = seeded('full').bodies;
  bodies[Object.keys(bodies)[0]] = 'a </script><script>window.pwned = 1</script> b';
  await withPage({ variant: 'full' }, async (page) => {
    assert.equal(await page.eval('window.STATIC_DATA.estate.meta.estate'), seeded('full').estate.meta.estate);
    assert.equal(await page.eval('document.scripts[0].textContent.startsWith("window.STATIC_DATA = ")'), true);
    assert.equal(await page.eval('typeof window.marked'), 'object');
    assert.equal(await page.eval('typeof window.DOMPurify'), 'function');
    assert.deepEqual(await page.eval('Object.values(window.STATIC_DATA.bodies)[0]'), Object.values(bodies)[0]);
    assert.equal(await page.eval('window.pwned'), undefined);
  });
});

test('the server answers html, vendor scripts as javascript, and 404 for a missing vendor file', () => withPage({ html: '<p>page</p>' }, async (page) => {
  const head = (url) => page.eval(`fetch(${JSON.stringify(url)}).then((r) => [r.status, r.headers.get('content-type')])`);
  assert.deepEqual(await head('/anything'), [200, 'text/html; charset=utf-8']);
  assert.deepEqual(await head('/vendor/nothing.js'), [404, null]);
  const [status, type] = await head('/vendor/marked.min.js');
  assert.equal(status, 200);
  assert.equal(type, 'text/javascript');
}));

test('the viewport ignores a mobile viewport meta', () => withPage({ html: '<meta name=viewport content="width=300"><p>x</p>', width: 1000 }, async (page) => {
  assert.equal(await page.eval('innerWidth'), 1000);
}));

test('the viewport is width by height and the route is opened', async () => {
  await withPage({ html: '<p>x</p>', width: 1234, height: 567, path: '/#/specs' }, async (page) => {
    assert.deepEqual(await page.eval('[innerWidth, innerHeight, devicePixelRatio, location.hash]'), [1234, 567, 1, '#/specs']);
  });
  await withPage({ html: '<p>x</p>' }, async (page) => {
    assert.deepEqual(await page.eval('[innerWidth, innerHeight, location.hash]'), [1440, 900, '#/now']);
  });
});

test('click is a real pointer click at the element centre, scrolled into view', () => withPage({
  html: '<body style="margin:0;height:5000px"><button id=b style="position:absolute;left:40px;top:3000px;width:50px;height:30px">x</button><script>window.n=0;window.at=null;b.addEventListener("click",(e)=>{n++;at=[e.clientX,e.clientY,e.button]})</script>',
}, async (page) => {
  await page.click('#b');
  assert.equal(await page.eval('n'), 1);
  const [x, y, button] = await page.eval('at');
  assert.deepEqual([x, button], [65, 0]);
  assert.equal(y, await page.eval('Math.round(b.getBoundingClientRect().y + 15)'));
  await assert.rejects(page.click('#missing'), /no element matches #missing/);
}));

test('key sends keyDown and keyUp with each known key code', () => withPage({
  html: '<input id=i><script>window.d=[];window.u=[];addEventListener("keydown",e=>d.push([e.key,e.keyCode]),true);addEventListener("keyup",e=>u.push(e.key),true)</script>',
}, async (page) => {
  const keys = { Enter: 13, Tab: 9, Escape: 27, ArrowDown: 40, ArrowUp: 38, ArrowLeft: 37, ArrowRight: 39, Backspace: 8, ' ': 32, a: 65 };
  for (const name of Object.keys(keys)) { await page.eval('i.focus()'); await page.key(name); }
  assert.deepEqual(await page.eval('d'), Object.entries(keys));
  assert.deepEqual(await page.eval('u'), Object.keys(keys));
}));

test('key types text and Enter activates the focused button', () => withPage({
  html: '<input id=i><button id=b>x</button><script>window.n=0;b.addEventListener("click",()=>n++)</script>',
}, async (page) => {
  await page.eval('i.focus()');
  await page.key('a');
  await page.key(' ');
  await page.key('B');
  await page.key('Backspace');
  assert.equal(await page.eval('i.value'), 'a ');
  await page.eval('b.focus()');
  await page.key('Enter');
  assert.equal(await page.eval('n'), 1);
  await page.key('Tab');
  assert.equal(await page.eval('document.activeElement === b'), false);
  await assert.rejects(page.key('Home'), /unknown key Home/);
}));

test('resize changes the viewport', () => withPage({ html: '<p>x</p>' }, async (page) => {
  await page.resize(1101, 800);
  assert.equal(await page.eval('matchMedia("(max-width: 1100px)").matches'), false);
  await page.resize(1100, 800);
  assert.equal(await page.eval('matchMedia("(max-width: 1100px)").matches'), true);
  assert.equal(await page.eval('innerHeight'), 800);
  await assert.rejects(page.resize(-1, 800));
}));

test('errors hold an uncaught exception, a thrown string and console.error calls but not console.log', () => withPage({
  html: '<script>setTimeout(() => { throw new Error("boom") }); setTimeout(() => { throw "plain" })</script>',
}, async (page) => {
  await page.eval('new Promise((r) => setTimeout(r, 100))');
  await page.eval('console.error("bad thing")');
  await page.eval('console.error(new Error("wrapped"))');
  await page.eval('console.log("fine")');
  await page.eval('0');
  assert.equal(page.errors.length, 4, page.errors.join());
  assert.ok(page.errors[0].includes('boom'));
  assert.equal(page.errors[1], 'Uncaught');
  assert.equal(page.errors[2], 'bad thing');
  assert.ok(page.errors[3].includes('wrapped'));
}));

test('eval rejects with the thrown error, or Uncaught for a thrown string', () => withPage({ html: '<p>x</p>' }, async (page) => {
  await assert.rejects(page.eval('(() => { throw new Error("nope") })()'), /nope/);
  await assert.rejects(page.eval('(() => { throw "plain" })()'), /^Error: Uncaught$/);
  assert.equal(await page.eval('Promise.resolve(7)'), 7);
}));

test('a TM_CHROME that does not exist is named in the rejection', () => withEnv({ TM_CHROME: '/nonexistent/chrome-xyz' }, () =>
  refuses({ html: '<p>x</p>' }, { message: 'TM_CHROME /nonexistent/chrome-xyz is not an executable file' })));

test('with PATH unset or without an executable candidate openPage rejects with no Chrome binary found', async () => {
  const s = scratch();
  try {
    writeFileSync(path.join(s.dir, 'google-chrome'), '#!/bin/sh\n');
    chmodSync(path.join(s.dir, 'google-chrome'), 0o644);
    const none = { message: 'no Chrome binary found' };
    await withEnv({ TM_CHROME: undefined, PATH: undefined }, () => refuses({ html: '<p>x</p>' }, none));
    await withEnv({ TM_CHROME: undefined, PATH: '' }, () => refuses({ html: '<p>x</p>' }, none));
    await withEnv({ TM_CHROME: undefined, PATH: `/nonexistent-dir:${s.dir}` }, () => refuses({ html: '<p>x</p>' }, none));
  } finally { s.done(); }
});

for (const name of ['google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser']) {
  test(`${name} on PATH is launched`, async () => {
    const s = scratch();
    try {
      recorder(path.join(s.dir, name), path.join(s.dir, 'used'));
      const [used] = await launchedBy({ TM_CHROME: undefined, PATH: `${s.dir}:${process.env.PATH}` }, [path.join(s.dir, 'used')]);
      assert.equal(used, true);
    } finally { s.done(); }
  });
}

test('the candidates are tried in order within a directory, and directories in PATH order', async () => {
  const s = scratch();
  try {
    const a = path.join(s.dir, 'a');
    const b = path.join(s.dir, 'b');
    mkdirSync(a);
    mkdirSync(b);
    recorder(path.join(a, 'chromium'), path.join(s.dir, 'a-chromium'));
    recorder(path.join(a, 'google-chrome-stable'), path.join(s.dir, 'a-stable'));
    recorder(path.join(b, 'google-chrome'), path.join(s.dir, 'b-chrome'));
    const used = await launchedBy({ TM_CHROME: undefined, PATH: `${a}:${b}:${process.env.PATH}` },
      ['a-chromium', 'a-stable', 'b-chrome'].map((n) => path.join(s.dir, n)));
    assert.deepEqual(used, [false, true, false]);
  } finally { s.done(); }
});

test('TM_CHROME wins over PATH and is launched with the headless flags and the user data dir', async () => {
  const s = scratch();
  try {
    recorder(path.join(s.dir, 'mine'), path.join(s.dir, 'mine-args'));
    mkdirSync(path.join(s.dir, 'bin'));
    recorder(path.join(s.dir, 'bin', 'google-chrome'), path.join(s.dir, 'path-args'));
    let dir;
    await withEnv({ TM_CHROME: path.join(s.dir, 'mine'), PATH: `${path.join(s.dir, 'bin')}:${process.env.PATH}` },
      () => withPage({ html: '<p>x</p>', own: true }, async (page) => { dir = page.userDataDir; }));
    assert.equal(existsSync(path.join(s.dir, 'path-args')), false);
    assert.deepEqual(readFileSync(path.join(s.dir, 'mine-args'), 'utf8').trimEnd().split('\n'), [
      'disabled:', '/dev/null', '--headless=new', '--remote-debugging-port=0', `--user-data-dir=${dir}`,
      '--no-first-run', '--no-sandbox', '--disable-gpu', 'about:blank',
    ]);
  } finally { s.done(); }
});

function fakeChrome(s, body) {
  const file = path.join(s.dir, 'fake-chrome.mjs');
  writeFileSync(file, `#!/usr/bin/env node\n${body}\n`);
  chmodSync(file, 0o755);
  return file;
}

test('a Chrome that exits before DevToolsActivePort is reported with its exit code and leaves nothing behind', async () => {
  const s = scratch();
  try {
    const file = path.join(s.dir, 'dies');
    writeFileSync(file, '#!/bin/sh\nexit 3\n');
    chmodSync(file, 0o755);
    const tmp = path.join(s.dir, 'tmp');
    mkdirSync(tmp);
    await withEnv({ TM_CHROME: file, TMPDIR: tmp }, () => refuses({ html: '<p>x</p>', own: true }, { message: `Chrome ${file} exited with 3` }));
    assert.deepEqual(readdirSync(tmp), []);
  } finally { s.done(); }
});

test('a failed DevTools connection rejects, kills Chrome, closes the server and removes the user data dir', async () => {
  const s = scratch();
  const pidFile = path.join(s.dir, 'pid');
  const tmp = path.join(s.dir, 'tmp');
  mkdirSync(tmp);
  try {
    const file = fakeChrome(s, `
import http from 'node:http'; import fs from 'node:fs';
fs.writeFileSync(${JSON.stringify(pidFile)}, String(process.pid));
const dir = process.argv.find((a) => a.startsWith('--user-data-dir=')).slice('--user-data-dir='.length);
const srv = http.createServer((q, r) => r.end(JSON.stringify([{ type: 'page', webSocketDebuggerUrl: 'ws://127.0.0.1:1/x' }])));
srv.listen(0, '127.0.0.1', () => fs.writeFileSync(dir + '/DevToolsActivePort', srv.address().port + '\\n/devtools/browser/x'));`);
    await withEnv({ TM_CHROME: file, TMPDIR: tmp }, () => refuses({ html: '<p>x</p>', own: true }, /DevTools socket failed/));
    const pid = Number(readFileSync(pidFile, 'utf8'));
    try { await gone(pid); } finally { try { process.kill(pid, 'SIGKILL'); } catch {} }
    assert.deepEqual(readdirSync(tmp), []);
  } finally { s.done(); }
});

test('waitFor returns the first truthy value after sleeping between polls, and names what it timed out on', async () => {
  let n = 0;
  const t0 = Date.now();
  assert.equal(await waitFor(() => (++n >= 3 ? 'v' : 0), 'x', 5000), 'v');
  assert.equal(n, 3);
  assert.ok(Date.now() - t0 >= 40, `polled without sleeping: ${Date.now() - t0} ms`);
  // The predicate ends a loop that has outlived its bound, so a deleted bound fails the message assertion and never hangs.
  const start = Date.now();
  await assert.rejects(waitFor(() => {
    if (Date.now() - start > 400) throw new Error('polled past its 100 ms bound');
    return 0;
  }, 'the thing', 100), { message: 'timed out waiting for the thing' });
});

test('close ends the process, stops the server and removes the user data dir', async () => {
  const page = await openPage({ html: '<p>x</p>', own: true });
  const { pid, userDataDir, port } = page;
  try {
    assert.ok(alive(pid) && existsSync(userDataDir));
    await page.close();
    await gone(pid);
    assert.equal(existsSync(userDataDir), false);
    await assert.rejects(fetch(`http://127.0.0.1:${port}/`));
  } finally { try { process.kill(pid, 'SIGKILL'); } catch {} }
});

test('a page shares the process Chrome, and close ends its page and its server but not Chrome', async () => {
  const first = await openPage({ html: '<p>x</p>' });
  const second = await openPage({ html: '<p>y</p>' });
  const { pid, port } = first;
  const pages = async () => (await (await fetch(`http://127.0.0.1:${first.debugPort}/json/list`)).json()).filter((t) => t.type === 'page');
  try {
    assert.equal(second.pid, pid);
    const before = (await pages()).length;
    await first.close();
    assert.equal((await pages()).length, before - 1);
    assert.ok(alive(pid));
    assert.equal(await second.eval('document.body.textContent'), 'y');
    await assert.rejects(fetch(`http://127.0.0.1:${port}/`));
  } finally { await second.close(); }
});

for (const signal of ['SIGKILL', 'SIGTERM']) {
  for (const own of [false, true]) {
    test(`a test process ended by ${signal} takes its ${own ? 'own' : 'shared'} Chrome with it`, async () => {
      const script = `import { openPage } from ${JSON.stringify(new URL('./browser.mjs', import.meta.url).href)};
        const page = await openPage({ html: '<p>x</p>', own: ${own} });
        console.log(page.pid + ' ' + page.userDataDir);
        setInterval(() => {}, 1000);`;
      const child = spawn(process.execPath, ['--input-type=module', '-e', script], { stdio: ['ignore', 'pipe', 'inherit'] });
      try {
        const line = await new Promise((resolve, reject) => {
          let out = '';
          child.stdout.on('data', (d) => { out += d; if (out.includes('\n')) resolve(out.trim()); });
          child.once('exit', () => reject(new Error('child exited before opening a page')));
        });
        const [pid, dir] = [Number(line.split(' ')[0]), line.slice(line.indexOf(' ') + 1)];
        assert.ok(alive(pid));
        child.kill(signal);
        await gone(pid);
        await waitFor(() => !existsSync(dir), 'the profile directory to be removed', 5000);
      } finally { child.kill('SIGKILL'); }
    });
  }
}

test('a browser run leaves nothing in TMPDIR', async () => {
  const tmp = mkdtempSync(path.join(os.tmpdir(), 't-'));
  try {
    const script = `import { openPage } from ${JSON.stringify(new URL('./browser.mjs', import.meta.url).href)};
      const shared = await openPage({ html: '<p>x</p>' });
      const own = await openPage({ html: '<p>y</p>', own: true });
      await own.close();
      await shared.close();
      process.exit(0);`;
    const run = spawnSync(process.execPath, ['--input-type=module', '-e', script], { env: { ...process.env, TMPDIR: tmp }, encoding: 'utf8', timeout: 60000 });
    assert.equal(run.status, 0, run.stderr);
    await waitFor(() => readdirSync(tmp).length === 0, `${tmp} to be empty`, 5000).catch(() => {});
    assert.deepEqual(readdirSync(tmp), []);
  } finally { rmSync(tmp, { recursive: true, force: true }); }
});
