import { spawn } from 'node:child_process';
import { after } from 'node:test';
import { accessSync, constants, existsSync, mkdirSync, readFileSync, rmSync, mkdtempSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadPage, servedPage } from './dom.mjs';
import { seeded } from './seeded.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const VENDOR = path.join(here, '../../src/taskmanager/web/static/vendor');
const CANDIDATES = ['google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser'];

function executable(file) {
  try {
    accessSync(file, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

export function chromeBinary() {
  const set = process.env.TM_CHROME;
  if (set) {
    if (!executable(set)) throw new Error(`TM_CHROME ${set} is not an executable file`);
    return set;
  }
  for (const dir of (process.env.PATH ?? '').split(path.delimiter)) {
    for (const name of CANDIDATES) {
      const file = path.join(dir, name);
      if (executable(file)) return file;
    }
  }
  throw new Error('no Chrome binary found');
}

function pageWithData(document) {
  const data = JSON.stringify(document).replaceAll('<', '\\u003c');
  const html = servedPage();
  const at = html.indexOf('<script');
  return `${html.slice(0, at)}<script>window.STATIC_DATA = ${data};</script>${html.slice(at)}`;
}

function serve(body) {
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, 'http://x');
    if (url.pathname.startsWith('/vendor/')) {
      try {
        const bytes = await readFile(path.join(VENDOR, url.pathname.slice('/vendor/'.length)));
        res.writeHead(200, { 'content-type': 'text/javascript' });
        res.end(bytes);
      } catch {
        res.writeHead(404).end();
      }
      return;
    }
    res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
    res.end(body);
  });
  return new Promise((resolve) => server.listen(0, '127.0.0.1', () => resolve(server)));
}

export async function waitFor(fn, what, ms = 15000) {
  const end = Date.now() + ms;
  for (;;) {
    const v = await fn();
    if (v) return v;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await new Promise((r) => setTimeout(r, 25));
  }
}

const KEYS = { Enter: [13, '\r'], Tab: [9], Escape: [27], ArrowDown: [40], ArrowUp: [38], ArrowLeft: [37], ArrowRight: [39], Backspace: [8] };

const CHROME_FLAGS = (dir) => ['--headless=new', '--remote-debugging-port=0', `--user-data-dir=${dir}`,
  '--no-first-run', '--no-sandbox', '--disable-gpu', 'about:blank'];
// Chrome makes a com.google.Chrome.* directory in TMPDIR per launch and removes it only on a clean exit, so TMPDIR lives inside the profile directory that is removed however Chrome ends.
// The unix socket Chrome binds there is limited to 107 bytes of path, so the names stay short.
const chromeEnv = (dir) => {
  const tmp = path.join(dir, 't');
  mkdirSync(tmp);
  // Chrome blocks up to 25 s on a session bus that is absent or unreachable before it opens a page.
  return { ...process.env, DBUS_SESSION_BUS_ADDRESS: 'disabled:', TMPDIR: tmp };
};

// A SIGKILLed or SIGTERMed test process runs no exit handler and its signal never reaches Chrome's own process group,
// so a detached sentinel outlives it, ends the group, then removes the profile.
const SENTINEL = `
const [parent, group, dir] = process.argv.slice(1);
const up = (pid) => { try { process.kill(pid, 0); return true; } catch { return false; } };
while (up(Number(parent)) && up(-Number(group))) await new Promise((r) => setTimeout(r, 200));
try { process.kill(-Number(group), 'SIGKILL'); } catch {}
await new Promise((r) => setTimeout(r, 300));
(await import('node:fs')).rmSync(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
`;

function sentinel(chromePid, dir) {
  const guard = spawn(process.execPath, ['--input-type=module', '-e', SENTINEL, String(process.pid), String(chromePid), dir], { stdio: 'ignore', detached: true });
  guard.unref();
  return guard;
}

let shared = null;

// One Chrome per test process: a page costs a browser context, not a launch.
function sharedChrome(binary) {
  shared ??= (async () => {
    const dir = mkdtempSync(path.join(os.tmpdir(), 'tm-chrome-'));
    const child = spawn(binary, CHROME_FLAGS(dir), { stdio: 'ignore', detached: true, env: chromeEnv(dir) });
    const guard = sentinel(child.pid, dir);
    const stop = () => {
      try { process.kill(guard.pid, 'SIGKILL'); } catch {}
      try { process.kill(-child.pid, 'SIGKILL'); } catch {}
      rmSync(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
    };
    process.once('exit', stop);
    try {
      const port = await waitFor(() => {
        if (child.exitCode !== null) throw new Error(`Chrome ${binary} exited with ${child.exitCode}`);
        const file = path.join(dir, 'DevToolsActivePort');
        return existsSync(file) ? readFileSync(file, 'utf8').split('\n')[0] : null;
      }, 'DevToolsActivePort');
      const version = await (await fetch(`http://127.0.0.1:${port}/json/version`)).json();
      const ws = new WebSocket(version.webSocketDebuggerUrl);
      await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = () => reject(new Error('DevTools socket failed')); });
      const pending = new Map();
      let seq = 0;
      ws.onmessage = ({ data }) => {
        const msg = JSON.parse(data);
        const p = msg.id && pending.get(msg.id);
        if (!p) return;
        pending.delete(msg.id);
        if (msg.error) p.reject(new Error(msg.error.message)); else p.resolve(msg.result);
      };
      const send = (method, params = {}) => new Promise((resolve, reject) => {
        const id = ++seq;
        pending.set(id, { resolve, reject });
        ws.send(JSON.stringify({ id, method, params }));
      });
      return { port, pid: child.pid, dir, send, stop: () => { ws.close(); stop(); } };
    } catch (e) {
      stop();
      shared = null;
      throw e;
    }
  })();
  return shared;
}

after(async () => {
  if (!shared) return;
  const chrome = await shared;
  chrome.stop();
  shared = null;
});

async function pageBrowser(binary) {
  const chrome = await sharedChrome(binary);
  const { browserContextId } = await chrome.send('Target.createBrowserContext');
  const { targetId } = await chrome.send('Target.createTarget', { url: 'about:blank', browserContextId });
  return {
    chrome,
    port: chrome.port,
    targetId,
    release: async () => {
      await chrome.send('Target.closeTarget', { targetId }).catch(() => {});
      await chrome.send('Target.disposeBrowserContext', { browserContextId }).catch(() => {});
    },
  };
}

/** `own` launches a Chrome of its own for this page, which `close` ends; otherwise the page is a context of the process's shared Chrome. */
export async function openPage({ variant, data, html, path: route = '/#/now', width = 1440, height = 900, own = false }) {
  const binary = chromeBinary();
  const body = html ?? pageWithData(data ?? seeded(variant));
  const server = await serve(body);
  const dir = own ? mkdtempSync(path.join(os.tmpdir(), 'tm-chrome-')) : null;
  const child = own ? spawn(binary, CHROME_FLAGS(dir), { stdio: 'ignore', detached: true, env: chromeEnv(dir) }) : null;
  const guard = own ? sentinel(child.pid, dir) : null;
  const exited = own ? new Promise((resolve) => child.once('exit', resolve)) : null;
  let ws;
  let context = null;
  const close = async () => {
    try { ws?.close(); } catch {}
    if (own) {
      // Chrome's renderer and zygote children keep writing into the profile until the whole group is gone.
      try { process.kill(guard.pid, 'SIGKILL'); } catch {}
      try { process.kill(-child.pid, 'SIGKILL'); } catch {}
      await Promise.race([exited, new Promise((r) => setTimeout(r, 5000).unref())]);
      rmSync(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
    } else {
      await context?.release();
    }
    server.close();
  };
  try {
    let port;
    let target;
    if (own) {
      port = await waitFor(() => {
        if (child.exitCode !== null) throw new Error(`Chrome ${binary} exited with ${child.exitCode}`);
        const file = path.join(dir, 'DevToolsActivePort');
        return existsSync(file) ? readFileSync(file, 'utf8').split('\n')[0] : null;
      }, 'DevToolsActivePort');
      target = await waitFor(async () => {
        const list = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
        return list.find((t) => t.type === 'page');
      }, 'a page target');
    } else {
      context = await pageBrowser(binary);
      port = context.port;
      target = { webSocketDebuggerUrl: `ws://127.0.0.1:${port}/devtools/page/${context.targetId}` };
    }
    ws = new WebSocket(target.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = () => reject(new Error('DevTools socket failed')); });

    const errors = [];
    const pending = new Map();
    let seq = 0;
    ws.onmessage = ({ data }) => {
      const msg = JSON.parse(data);
      if (msg.id) {
        const p = pending.get(msg.id);
        pending.delete(msg.id);
        if (msg.error) p.reject(new Error(msg.error.message)); else p.resolve(msg.result);
      } else if (msg.method === 'Runtime.exceptionThrown') {
        const d = msg.params.exceptionDetails;
        errors.push(d.exception.description ?? d.text);
      } else if (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error') {
        errors.push(msg.params.args.map((a) => a.value ?? a.description).join(' '));
      }
    };
    const send = (method, params = {}) => new Promise((resolve, reject) => {
      const id = ++seq;
      pending.set(id, { resolve, reject });
      ws.send(JSON.stringify({ id, method, params }));
    });
    const metrics = (w, h) => send('Emulation.setDeviceMetricsOverride', { width: w, height: h, deviceScaleFactor: 1, mobile: false });

    await send('Runtime.enable');
    await metrics(width, height);
    await send('Page.navigate', { url: `http://127.0.0.1:${server.address().port}${route}` });
    await waitFor(async () => (await send('Runtime.evaluate', { expression: 'document.readyState', returnByValue: true })).result.value === 'complete', 'page load');

    const evaluate = async (expression) => {
      const r = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
      if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception.description ?? r.exceptionDetails.text);
      return r.result.value;
    };
    return {
      errors,
      pid: own ? child.pid : context.chrome.pid,
      port: server.address().port,
      debugPort: own ? port : context.port,
      userDataDir: own ? dir : context.chrome.dir,
      eval: evaluate,
      async click(selector) {
        const rect = await evaluate(`(() => { const e = document.querySelector(${JSON.stringify(selector)}); if (!e) return null; e.scrollIntoView({block: 'center', inline: 'center'}); const r = e.getBoundingClientRect(); return {x: r.x + r.width / 2, y: r.y + r.height / 2}; })()`);
        if (!rect) throw new Error(`no element matches ${selector}`);
        const at = { x: rect.x, y: rect.y, button: 'left' };
        await send('Input.dispatchMouseEvent', { type: 'mousePressed', ...at, clickCount: 1 });
        await send('Input.dispatchMouseEvent', { type: 'mouseReleased', ...at });
      },
      async hover(selector) {
        const rect = await evaluate(`(() => { const e = document.querySelector(${JSON.stringify(selector)}); if (!e) return null; e.scrollIntoView({block: 'center', inline: 'center'}); const r = e.getBoundingClientRect(); return {x: r.x + r.width / 2, y: r.y + r.height / 2}; })()`);
        if (!rect) throw new Error(`no element matches ${selector}`);
        await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: rect.x, y: rect.y });
      },
      async key(name) {
        const known = KEYS[name] ?? (name.length === 1 ? [name.toUpperCase().charCodeAt(0), name] : null);
        if (!known) throw new Error(`unknown key ${name}`);
        const [code, text] = known;
        const ev = { key: name, code: name, windowsVirtualKeyCode: code };
        await send('Input.dispatchKeyEvent', { type: 'keyDown', ...ev, text });
        await send('Input.dispatchKeyEvent', { type: 'keyUp', ...ev });
      },
      resize: (w, h) => metrics(w, h),
      close,
    };
  } catch (e) {
    await close();
    throw e;
  }
}

/** The page the DOM shim runs, behind the calls of a Chrome page that need no layout. */
export async function openShim({ variant, data, html, path: route = '/#/now', width = 1440, height = 900 }) {
  const errors = [];
  const page = loadPage({
    html: html ?? pageWithData(data ?? seeded(variant)),
    url: route,
    onConsoleError: (...args) => errors.push(args.map(String).join(' ')),
  });
  page.window.innerWidth = width;
  page.window.innerHeight = height;
  await page.settle();
  return {
    errors,
    eval: async (expression) => {
      const value = await page.run(expression);
      await page.settle();
      return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
    },
    async click(selector) {
      const el = page.$(selector);
      if (!el) throw new Error(`no element matches ${selector}`);
      el.focus();
      el.dispatchEvent(new page.window.Event('click'));
      await page.settle();
    },
    close: async () => {},
  };
}
