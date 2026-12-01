import { spawn } from 'node:child_process';
import { accessSync, constants, existsSync, readFileSync, rmSync, mkdtempSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { servedPage } from './dom.mjs';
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

function pageWithData(variant) {
  const data = JSON.stringify(seeded(variant)).replaceAll('<', '\\u003c');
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

export async function openPage({ variant, html, path: route = '/#/now', width = 1440, height = 900 }) {
  const binary = chromeBinary();
  const body = html ?? pageWithData(variant);
  const server = await serve(body);
  const dir = mkdtempSync(path.join(os.tmpdir(), 'tm-chrome-'));
  const child = spawn(binary, ['--headless=new', '--remote-debugging-port=0', `--user-data-dir=${dir}`,
    '--no-first-run', '--no-sandbox', '--disable-gpu', 'about:blank'], {
    stdio: 'ignore',
    detached: true,
    // Chrome blocks up to 25 s on a session bus that is absent or unreachable before it opens a page.
    env: { ...process.env, DBUS_SESSION_BUS_ADDRESS: 'disabled:' },
  });
  const exited = new Promise((resolve) => child.once('exit', resolve));
  let ws;
  const close = async () => {
    // Chrome's renderer and zygote children keep writing into the profile until the whole group is gone.
    try { process.kill(-child.pid, 'SIGKILL'); } catch {}
    await Promise.race([exited, new Promise((r) => setTimeout(r, 5000).unref())]);
    server.close();
    rmSync(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  };
  try {
    const port = await waitFor(() => {
      if (child.exitCode !== null) throw new Error(`Chrome ${binary} exited with ${child.exitCode}`);
      const file = path.join(dir, 'DevToolsActivePort');
      return existsSync(file) ? readFileSync(file, 'utf8').split('\n')[0] : null;
    }, 'DevToolsActivePort');
    const target = await waitFor(async () => {
      const list = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
      return list.find((t) => t.type === 'page');
    }, 'a page target');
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
      pid: child.pid,
      port: server.address().port,
      userDataDir: dir,
      eval: evaluate,
      async click(selector) {
        const rect = await evaluate(`(() => { const e = document.querySelector(${JSON.stringify(selector)}); if (!e) return null; e.scrollIntoView({block: 'center', inline: 'center'}); const r = e.getBoundingClientRect(); return {x: r.x + r.width / 2, y: r.y + r.height / 2}; })()`);
        if (!rect) throw new Error(`no element matches ${selector}`);
        const at = { x: rect.x, y: rect.y, button: 'left' };
        await send('Input.dispatchMouseEvent', { type: 'mousePressed', ...at, clickCount: 1 });
        await send('Input.dispatchMouseEvent', { type: 'mouseReleased', ...at });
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
