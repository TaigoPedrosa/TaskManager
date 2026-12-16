// Each entry resolves its function when the route draws, never at load.
const VIEWS = {
  now: (root) => renderNow(root),
  decisions: (root) => renderDecisions(root),
  specs: (root) => renderSpecs(root),
  map: (root) => renderMap(root),
  stats: (root) => renderStats(root),
  timeline: (root) => renderTimeline(root),
};

// An export has no server to answer a path, so its route lives in the hash.
const ROUTE_IN_HASH = Boolean(window.STATIC_DATA);

let route = readRoute();

function readRoute() {
  const raw = ROUTE_IN_HASH ? location.hash.replace(/^#/, '') : location.pathname + location.search;
  const [path, query = ''] = raw.split('?');
  const view = path.split('/').find(Boolean);
  const params = new URLSearchParams(query);
  return {
    view: Object.hasOwn(VIEWS, view) ? view : 'now',
    item: params.get('item') || undefined,
    tab: params.get('tab') || undefined,
    settings: params.get('settings') || undefined,
  };
}

function routeHref({ view, item, tab, settings }) {
  const params = new URLSearchParams();
  if (item) params.set('item', item);
  if (tab) params.set('tab', tab);
  if (settings) params.set('settings', settings);
  const query = params.size ? `?${params}` : '';
  return ROUTE_IN_HASH ? `#/${view}${query}` : `/${view}${query}`;
}

const NAV = [['now', 'layers', 'Now'], ['decisions', null, 'Decisions'], ['specs', 'file-text', 'Specs'], ['map', 'network', 'Map'], ['stats', 'chart-no-axes-column', 'Stats'], ['timeline', 'text-align-start', 'Timeline']];
const SEGMENTS = 20;

const clock = (t) => [new Date(t).getHours(), new Date(t).getMinutes(), new Date(t).getSeconds()].map(pad2).join(':');

function topBarHtml() {
  const E = store.estate;
  const open = E.decisions.filter((d) => d.state === 'open').length;
  const { wave, total, slots } = E.meta;
  const filled = Math.floor((wave / total) * SEGMENTS);
  const glyph = (icon) => (icon ? I(icon) : open ? `<span class="ic st-waiting">${I(open < 10 ? `circle-number-${open}` : 'dots-circle-horizontal')}</span>` : I('circle-help'));
  const count = (icon, name) => (icon || !open ? '' : ` aria-label="${name}, ${open} open"${open > 9 ? ` data-tip="${open} open"` : ''}`);
  const nav = NAV.map(([view, icon, name]) =>
    `<button class="${route.view === view ? 'on' : ''}" data-view="${view}"${route.view === view ? ' aria-current="page"' : ''}${count(icon, name)}>${glyph(icon)}${name}</button>`).join('');
  // The stream is a live socket; an export has none to lose.
  const offline = window.STATIC_DATA || store.online ? ''
    : `<span class="ic offline" role="img" aria-label="Offline" tabindex="0" data-tip="${esc(store.lastUpdate ? `last update ${clock(store.lastUpdate)}` : 'no update yet')}">${I('wifi-off')}</span>`;
  const segs = Array.from({ length: SEGMENTS }, (_, i) => `<i${i < filled ? ' class="f"' : ''}></i>`).join('');
  return `<div id="estate" class="trunc" data-tip="${esc(E.meta.estate)}">${esc(E.meta.estate)}</div>
    <nav id="nav">${nav}</nav>
    <div class="ruler">${offline}${slots == null ? '' : `<span class="mono sec">slots ${esc(slots)}</span>`}<span class="mono sec">wave ${wave} / ${total}</span><span class="segs">${segs}</span></div>${settingsAvailable() ? cogHtml() : ''}`;
}

const cogHtml = () => `<button id="cog" aria-label="Settings" aria-haspopup="dialog" aria-expanded="${Boolean(route.settings)}">${I('settings')}</button>`;

// A redraw replaces every node, so the focused field is found again by its place in its region.
function focusState() {
  const el = document.activeElement;
  const host = el?.closest?.('#top, #main, #panel');
  if (!host) return null;
  const path = [];
  for (let n = el; n !== host; n = n.parentNode) path.unshift([...n.parentNode.children].indexOf(n));
  const typed = ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName);
  return { host: host.id, path, tag: el.tagName, typed, value: el.value, checked: el.checked, start: el.selectionStart, end: el.selectionEnd };
}

function restoreFocus(saved) {
  if (!saved) return;
  let el = document.getElementById(saved.host);
  for (const i of saved.path) el = el?.children[i];
  if (!el || el.tagName !== saved.tag) return;
  if (saved.typed) {
    el.value = saved.value;
    el.checked = saved.checked;
  }
  el.focus();
  if (saved.typed && saved.start != null) {
    el.setSelectionRange(saved.start, saved.end);
  }
}

const FAV=dot=>"data:image/svg+xml,"+encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect width="24" height="24" rx="5" fill="#fff"/><g transform="translate(2.6 2.6) scale(.78)" fill="none" stroke="#1E5BD6" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></g>${dot?`<circle cx="18.2" cy="5.8" r="5.8" fill="#C4291C" stroke="#fff" stroke-width="1.4"/>`:""}</svg>`);

// The icon is written only when the dot changes. A set that grew while the tab was hidden keeps
// the dot until the tab is shown, even after it shrinks.
let favLast = null;
let waitLast = null;
let unseen = false;
function favDot() {
  const n = waitingItems().length;
  if (document.hidden && waitLast != null && n > waitLast) unseen = true;
  waitLast = n;
  const dot = n > 0 || unseen;
  if (dot === favLast) return;
  favLast = dot;
  document.getElementById('fav').href = FAV(dot);
}

document.addEventListener('visibilitychange', () => {
  if (!document.hidden && unseen) {
    unseen = false;
    favDot();
  }
});

function draw() {
  if (!store.estate) return;
  const saved = focusState();
  const root = document.getElementById('main');
  document.title = store.estate.meta.estate;
  favDot();
  document.getElementById('top').innerHTML = topBarHtml();
  root.innerHTML = '';
  VIEWS[route.view](root);
  renderPanel();
  restoreFocus(saved);
  syncSettings(route.settings);
}

// A patch keeps the current item and tab only while the view stays the same; `null` clears one.
function go(patch = {}) {
  const view = patch.view ?? route.view;
  const keep = view === route.view;
  const pick = (key) => (key in patch ? patch[key] : keep ? route[key] : undefined) || undefined;
  route = { view, item: pick('item'), tab: pick('tab'), settings: pick('settings') };
  const href = routeHref(route);
  if (href !== routeHref(readRoute())) history.pushState(null, '', href);
  draw();
}

document.addEventListener('click', (event) => {
  const link = event.target.closest('[data-view]');
  if (!link || event.defaultPrevented || event.metaKey || event.ctrlKey || event.shiftKey) return;
  event.preventDefault();
  go({ view: link.getAttribute('data-view') });
});

window.addEventListener('popstate', () => {
  route = readRoute();
  draw();
});

const TOP_CSS = `
#estate{font-weight:600;font-size:14px;max-width:220px;flex:none}
#nav{display:flex;gap:2px;min-width:0;overflow-x:auto}
#nav button{display:flex;align-items:center;gap:6px;height:32px;padding:0 10px;border-radius:6px;color:var(--sec);font-weight:500;flex:none}
#nav button:hover{background:var(--alt);color:var(--text)}
#nav button.on{color:var(--text);background:var(--rule)}
.ruler{margin-left:auto;display:flex;align-items:center;gap:10px;white-space:nowrap}
.ruler .offline{color:var(--red)}
.segs{display:flex;gap:2px}
.segs i{display:block;width:6px;height:12px;border-radius:1px;background:var(--rule)}
.segs i.f{background:var(--blue)}
@media (max-width:1100px){.ruler .segs{display:none}}
@media (max-width:700px){#top{gap:8px;padding:0 8px}#estate{max-width:80px}#nav button{padding:0 6px}}
`;
if (document.head) {
  const style = document.createElement('style');
  style.textContent = TOP_CSS;
  document.head.appendChild(style);
}

store.on(draw);
history.replaceState(null, '', routeHref(route));
draw();
