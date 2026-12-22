// The simulated desktop: windows, dock, dialogs, menus. Everything a check needs is on window.state.
window.state = { log: [], apps: {} };
// append() takes lists and gaps, as h() does
const append0 = Element.prototype.append;
Element.prototype.append = function (...kids) { append0.apply(this, kids.flat(9).filter(k => k != null && k !== false)); };
const Sim = {
  today: new Date(2026, 11, 22), apps: {}, order: [], shown: {}, focusApp: 'Finder', tables: {},
  log(kind, data) { state.log.push({ t: Date.now(), kind, ...data }); },
};
const COLORS = ['#c0392b', '#2980b9', '#27ae60', '#8e44ad', '#d35400', '#16a085', '#7f8c8d', '#b7950b', '#34495e', '#a04070'];

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'style') el.style.cssText = v;
    else if (k === 'value') el.value = v;
    else if (k === 'checked') el.checked = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat(9)) if (c != null && c !== false) el.append(c.nodeType ? c : document.createTextNode(c));
  return el;
}
const btn = (label, fn, attrs) => h('button', { onclick: fn, ...attrs }, label);

// An app: { name, icon, rect:[x,y,w,h], render(body), title(), key(e) -> true when handled }
function defineApp(app) { Sim.apps[app.name] = app; state.apps[app.name] = { open: false }; }

function findApp(name) {
  const n = name.trim().toLowerCase().replace(/\.app$/, '');
  return Object.values(Sim.apps).find(a => a.name.toLowerCase() === n);
}

function refresh(name) {
  const app = Sim.apps[name], win = Sim.shown[name];
  if (!win) return;
  const body = win.querySelector('.body'), top = body.scrollTop;
  const inner = body.querySelector('.page'), innerTop = inner ? inner.scrollTop : 0;
  body.replaceChildren();
  app.render(body);
  body.scrollTop = top;
  if (body.querySelector('.page') && !app.resetScroll) body.querySelector('.page').scrollTop = innerTop;
  app.resetScroll = false;
  win.querySelector('.t').textContent = app.title ? app.title() : app.name;
}

function front(name) {
  Sim.focusApp = name;
  Sim.order = Sim.order.filter(n => n !== name);
  if (Sim.shown[name]) Sim.order.push(name);
  Sim.order.forEach((n, i) => {
    Sim.shown[n].style.zIndex = 10 + i;
    Sim.shown[n].classList.toggle('back', n !== name);
  });
  document.getElementById('frontname').textContent = name;
  state.front = name;
  state.windows = Sim.order.slice();
}

function openApp(name) {
  const app = findApp(name);
  if (!app) return false;
  closeMenu();
  if (!Sim.shown[app.name]) {
    const [x, y, w, hh] = app.rect;
    const win = h('div', { class: 'win', 'data-app': app.name, style: `left:${x}px;top:${y}px;width:${w}px;height:${hh}px` },
      h('div', { class: 'bar' }, h('button', { class: 'x', 'aria-label': 'Close window', onclick: e => { e.stopPropagation(); closeWin(app.name); } }),
        h('span', { class: 't' }, app.name)),
      h('div', { class: 'body' }));
    win.addEventListener('mousedown', () => { if (Sim.focusApp !== app.name) front(app.name); }, true);
    const bar = win.querySelector('.bar');
    bar.addEventListener('mousedown', e => {
      if (e.target.tagName === 'BUTTON') return;
      const ox = e.clientX - win.offsetLeft, oy = e.clientY - win.offsetTop;
      const mv = m => { win.style.left = m.clientX - ox + 'px'; win.style.top = Math.max(24, m.clientY - oy) + 'px'; };
      const up = () => { removeEventListener('mousemove', mv); removeEventListener('mouseup', up); };
      addEventListener('mousemove', mv); addEventListener('mouseup', up);
    });
    document.getElementById('wins').append(win);
    Sim.shown[app.name] = win;
    state.apps[app.name].open = true;
    if (app.onopen) app.onopen();
    refresh(app.name);
  }
  if (document.activeElement && !Sim.shown[app.name].contains(document.activeElement)) document.activeElement.blur();
  front(app.name);
  Sim.log('open', { app: app.name });
  return true;
}

function closeWin(name) {
  const w = Sim.shown[name];
  if (!w) return;
  w.remove();
  delete Sim.shown[name];
  state.apps[name].open = false;
  Sim.order = Sim.order.filter(n => n !== name);
  front(Sim.order[Sim.order.length - 1] || 'Finder');
  Sim.log('close', { app: name });
}

// A dialog inside an app's window. buttons: [[label, fn, primary]]
function dialog(name, title, text, buttons, extra) {
  const body = Sim.shown[name].querySelector('.body');
  const box = h('div', { class: 'sheet', role: 'dialog' }, h('div', { class: 'dialog' }, h('h2', {}, title), text && h('p', {}, text), extra,
    h('div', { class: 'row', style: 'justify-content:flex-end;padding:8px 0 0' },
      buttons.map(([l, fn, pri]) => btn(l, () => { box.remove(); state.dialog = null; if (fn) fn(); }, pri ? { class: 'pri' } : {})))));
  body.append(box);
  state.dialog = title;
  Sim.log('dialog', { title });
  return box;
}
function closeMenu() { document.querySelectorAll('.menu').forEach(m => m.remove()); }
function menu(x, y, items) {
  closeMenu();
  const m = h('div', { class: 'menu', role: 'menu', style: `left:${Math.min(x, 1070)}px;top:${Math.min(y, 760 - items.length * 28)}px` },
    items.map(([l, fn]) => h('button', { role: 'menuitem', onclick: e => { e.stopPropagation(); closeMenu(); fn(); } }, l)));
  document.body.append(m);
}
document.addEventListener('mousedown', e => { if (!e.target.closest('.menu')) closeMenu(); }, true);
document.addEventListener('contextmenu', e => e.preventDefault());

document.addEventListener('keydown', e => {
  const cmd = e.metaKey || e.ctrlKey, key = e.key.toLowerCase();
  if (key === 'escape') closeMenu();
  const app = Sim.apps[Sim.focusApp];
  if (Sim.shown[Sim.focusApp] && app.key && app.key(e, cmd, key)) { e.preventDefault(); return; }
  if (cmd && (key === 'w' || key === 'q')) { closeWin(Sim.focusApp); e.preventDefault(); }
  else if (cmd && 'tnlsdr'.includes(key)) e.preventDefault();
});

// What a client reads: the front window's controls and text, as an accessibility tree would name them.
const ROLES = { BUTTON: 'AXButton', A: 'AXLink', TEXTAREA: 'AXTextArea', IMG: 'AXImage', TD: 'AXCell' };
const ARIA = { tab: 'AXRadioButton', menuitem: 'AXMenuItem', cell: 'AXCell', img: 'AXImage', textbox: 'AXTextArea', checkbox: 'AXCheckBox', group: 'AXGroup' };
Sim.info = el => {
  const r = el.getBoundingClientRect();
  let role = ARIA[el.getAttribute('role')] || ROLES[el.tagName], out = {};
  if (el.tagName === 'INPUT') role = el.type === 'checkbox' ? 'AXCheckBox' : el.type === 'search' ? 'AXSearchField' : 'AXTextField';
  const text = [...el.childNodes].filter(n => n.nodeType === 3).map(n => n.data).join(' ').trim();
  if (!role) { if (!text) return null; role = 'AXStaticText'; }
  const label = el.getAttribute('aria-label') || (el.labels && el.labels[0] && el.labels[0].innerText.trim());
  if (label) out.label = label;
  if (el.placeholder) out.placeholder = el.placeholder;
  if (role === 'AXTextField' || role === 'AXSearchField' || role === 'AXTextArea') out.value = el.value || '';
  else if (role === 'AXCheckBox') out.value = el.checked ? '1' : '0';
  else if (role === 'AXStaticText') out.value = text;
  else if (role === 'AXCell') out.value = el.innerText.trim();
  else if (!label) out.title = el.innerText.trim();
  if (el.getAttribute('aria-selected')) out.value = el.getAttribute('aria-selected') === 'true' ? '1' : '0';
  return { role, ...out, enabled: !el.disabled, x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) };
};
Sim.read = () => {
  const roots = [Sim.shown[Sim.focusApp], ...document.querySelectorAll('.menu')].filter(Boolean), items = [];
  for (const root of roots) for (const el of root.querySelectorAll('*')) {
    if (el.type === 'password' || el.parentElement.closest('button,a,[role=tab],[role=cell],td')) continue;
    const i = Sim.info(el);
    if (!i || i.w < 2 || i.h < 2) continue;
    const top = document.elementFromPoint(i.x + i.w / 2, i.y + i.h / 2);
    if (!top || !(el.contains(top) || top.contains(el))) continue;  // covered or scrolled away
    items.push([el, i]);
  }
  const group = i => i.role === 'AXStaticText' || i.role === 'AXImage' || i.role === 'AXGroup' ? 2 : i.enabled ? 0 : 1;
  items.sort(([, a], [, b]) => group(a) - group(b) || (a.y >> 3) - (b.y >> 3) || a.x - b.x);
  return items;
};
Sim.table = () => {
  const items = Sim.read(), cut = items.slice(0, 150);
  return { elements: cut.map(([, i], n) => { const o = { n: n + 1, ...i }; if (o.enabled) delete o.enabled; return o; }), truncated: items.length > 150 };
};
// Find a listed element again; null when its role, name or frame changed since.
Sim.again = want => {
  const same = (a, b) => a.role === b.role && ['title', 'label', 'placeholder'].every(k => (a[k] || '') === (b[k] || '')) &&
    ['x', 'y', 'w', 'h'].every(k => Math.abs(a[k] - b[k]) <= 1);
  const hit = Sim.read().find(([, i]) => same(i, want));
  if (!hit) return null;
  Sim.hit = hit[0];
  return hit[1];
};

Sim.start = setup => {
  for (const f of Sim.setups || []) f(setup);
  const dock = document.getElementById('dock');
  Object.values(Sim.apps).filter(a => !(setup.hide || []).includes(a.name)).forEach((a, i) => dock.append(
    h('button', { class: 'dockitem', 'data-dock': a.name, 'aria-label': a.name, onclick: () => openApp(a.name) },
      h('i', { style: `background:${COLORS[i % COLORS.length]}` }, a.name[0]), a.name)));
  document.getElementById('clock').textContent = Sim.today.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' }) + '  09:41';
  for (const n of setup.open || []) openApp(n);
  for (const [n, r] of Object.entries(setup.rects || {})) {
    const s = Sim.shown[n].style; [s.left, s.top, s.width, s.height] = r.map(v => v + 'px');
  }
  front(setup.front !== undefined ? setup.front : Sim.focusApp);
  if (setup.focus) document.querySelector(setup.focus).focus();
  state.log.length = 0;
};
Sim.setups = [];
