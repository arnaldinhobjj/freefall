// A week and month calendar, used by the Calendar app and by the web calendar page.
const DAY = 864e5, HOUR = 36, START = 7;
const iso = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
const fromIso = s => { const [y, m, d] = s.split('-').map(Number); return new Date(y, m - 1, d); };
const hm = m => `${Math.floor(m / 60)}:${String(m % 60).padStart(2, '0')}`;
const show = m => `${(Math.floor(m / 60) + 11) % 12 + 1}:${String(m % 60).padStart(2, '0')} ${m >= 720 ? 'PM' : 'AM'}`;
function parseTime(s) {
  const m = /^\s*(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?\s*$/i.exec(s);
  if (!m) return null;
  let v = +m[1];
  if (m[3]) v = v % 12 + (/p/i.test(m[3]) ? 12 : 0);
  return v > 23 ? null : v * 60 + +(m[2] || 0);
}
function parseDate(s) {
  s = s.trim();
  let m = /^(\d{4})-(\d{1,2})-(\d{1,2})$/.exec(s);
  if (m) return iso(new Date(+m[1], m[2] - 1, +m[3]));
  m = /^(\d{1,2})\/(\d{1,2})\/(\d{4})$/.exec(s);
  if (m) return iso(new Date(+m[3], m[1] - 1, +m[2]));
  const d = new Date(/\d{4}/.test(s) ? s : `${s} ${Sim.today.getFullYear()}`);
  return isNaN(d) ? null : iso(d);
}
const newCal = () => ({ events: [], invites: [], view: 'week', at: iso(Sim.today), form: null, selected: null, saves: 0, nid: 1 });
state.cal = newCal(); state.webcal = newCal();

function calendarView(root, C, again, host) {
  const at = fromIso(C.at), monday = new Date(at.getFullYear(), at.getMonth(), at.getDate() - (at.getDay() + 6) % 7);
  const shift = n => { C.at = iso(C.view === 'week' ? new Date(at.getFullYear(), at.getMonth(), at.getDate() + 7 * n) : new Date(at.getFullYear(), at.getMonth() + n, 1)); again(); };
  const edit = (ev, isNew) => { C.form = { id: ev.id || null, title: ev.title || '', date: ev.date, start: show(ev.start), end: show(ev.end), place: ev.place || '', guests: ev.guests || '', error: '' }; if (isNew) Sim.log('form', {}); again(); const f = root.isConnected && document.querySelector('[aria-label="Event title"]'); if (f) f.focus(); };
  C.edit = edit;
  const main = h('div', { class: 'col grow' });
  root.style.padding = '0'; root.classList.add('col');
  root.append(h('div', { class: 'row tool' }, btn('New Event', () => edit({ date: C.at, start: 720, end: 780 }, true)), btn('Today', () => { C.at = iso(Sim.today); again(); }), btn('‹', () => shift(-1), { 'aria-label': `Previous ${C.view}` }), btn('›', () => shift(1), { 'aria-label': `Next ${C.view}` }),
    h('b', {}, at.toLocaleDateString('en-GB', { month: 'long', year: 'numeric' })), h('span', { style: 'flex:1' }), btn('Week', () => { C.view = 'week'; again(); }, C.view === 'week' ? { class: 'on' } : {}), btn('Month', () => { C.view = 'month'; again(); }, C.view === 'month' ? { class: 'on' } : {})),
  h('div', { style: 'display:flex;flex:1;min-height:0' }, main, C.form && form()));
  if (C.view === 'month') {
    const first = new Date(at.getFullYear(), at.getMonth(), 1), s0 = new Date(first.getFullYear(), first.getMonth(), 1 - (first.getDay() + 6) % 7);
    main.append(h('div', { class: 'month' }, Array.from({ length: 42 }, (_, i) => {
      const d = new Date(s0.getFullYear(), s0.getMonth(), s0.getDate() + i), k = iso(d);
      return h('button', { class: 'day' + (k === C.at ? ' on' : ''), style: d.getMonth() !== at.getMonth() ? 'color:#aaa' : '', 'aria-label': d.toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long' }) + C.events.filter(e => e.date === k).map(e => `, ${show(e.start)} ${e.title}`).join(''),
        onclick: () => { C.at = k; again(); }, ondblclick: () => edit({ date: k, start: 720, end: 780 }, true) }, String(d.getDate()), C.events.filter(e => e.date === k).map(e => h('span', { style: 'font-size:11px;background:#cfe2ff' }, e.title)));
    })));
    return;
  }
  const days = Array.from({ length: 7 }, (_, i) => new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + i));
  main.append(h('div', { class: 'calgrid', style: 'flex:none;height:22px' }, h('span'), days.map(d => h('b', { style: `text-align:center;${iso(d) === iso(Sim.today) ? 'color:#d93025' : ''}` }, d.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric' })))));
  const y = m => (m - START * 60) / 60 * HOUR, mins = py => Math.round((py / HOUR * 60 + START * 60) / 15) * 15, slot = py => Math.floor(((py + 2) / HOUR * 60 + START * 60) / 15) * 15;
  const grid = h('div', { class: 'calgrid' }, h('div', { style: 'position:relative' }, Array.from({ length: 13 }, (_, i) => h('span', { class: 'muted', style: `position:absolute;right:4px;top:${i * HOUR}px;font-size:10px` }, show((START + i) * 60).replace(':00', '')))));
  days.forEach(d => {
    const k = iso(d), col = h('div', { class: 'calcol', onmousedown: e => {
      if (e.target !== col || e.button) return;
      const box = col.getBoundingClientRect(), a = slot(e.clientY - box.top), ghost = h('div', { class: 'ev', style: `top:${y(a)}px;height:18px` });
      col.append(ghost);
      let b = a;
      const mv = m => { b = mins(m.clientY - box.top); ghost.style.height = Math.max(9, y(b) - y(a)) + 'px'; };
      const up = () => { removeEventListener('mousemove', mv); removeEventListener('mouseup', up); if (b > a) edit({ date: k, start: a, end: b }, true); else { ghost.remove(); C.selected = null; } };
      addEventListener('mousemove', mv); addEventListener('mouseup', up);
    }, ondblclick: e => { if (e.target === col) edit({ date: k, start: slot(e.offsetY), end: slot(e.offsetY) + 60 }, true); } });
    const evs = C.events.filter(e => e.date === k).sort((a, b) => a.start - b.start || a.id - b.id);
    evs.forEach(e => {
      const over = evs.filter(o => o.start < e.end && e.start < o.end), n = over.length, i = over.indexOf(e);
      const el = h('div', { class: 'ev', role: 'cell', 'aria-label': `${e.title}, ${show(e.start)} to ${show(e.end)}, ${d.toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long' })}`,
        style: `top:${y(e.start)}px;height:${Math.max(9, y(e.end) - y(e.start) - 1)}px;left:${2 + i * 94 / n}%;width:${94 / n}%;right:auto;${C.selected === e.id ? 'background:#7fb0ff' : ''}` }, h('b', {}, e.title), ` ${show(e.start)}`);
      el.addEventListener('mousedown', m => {
        if (m.button) return;
        const sx = m.clientX, sy = m.clientY, w = col.getBoundingClientRect().width;
        const resize = m.offsetY > el.offsetHeight - 5 && el.offsetHeight > 14;
        let moved = false;
        const mv = q => { if (Math.abs(q.clientY - sy) + Math.abs(q.clientX - sx) > 4) moved = true; if (moved && !resize) el.style.transform = `translate(${q.clientX - sx}px,${q.clientY - sy}px)`; };
        const up = q => {
          removeEventListener('mousemove', mv); removeEventListener('mouseup', up);
          C.selected = e.id;
          if (moved) {
            const dm = Math.round((q.clientY - sy) / HOUR * 4) * 15, dd = Math.round((q.clientX - sx) / w);
            if (resize) e.end = Math.max(e.start + 15, e.end + dm);
            else { e.start += dm; e.end += dm; const nd = fromIso(e.date); nd.setDate(nd.getDate() + dd); e.date = iso(nd); }
            Sim.log('moved', { title: e.title });
            again();
          } else document.querySelectorAll('.ev').forEach(x => { x.style.background = x === el ? '#7fb0ff' : ''; });
        };
        addEventListener('mousemove', mv); addEventListener('mouseup', up);
      });
      el.addEventListener('dblclick', () => edit(e));
      el.addEventListener('contextmenu', m => menu(m.clientX, m.clientY, [['Edit', () => edit(e)], ['Duplicate', () => { C.events.push({ ...e, id: C.nid++ }); Sim.log('event', { title: e.title }); again(); }], ['Delete', () => { C.events = C.events.filter(x => x !== e); Sim.log('delete', { title: e.title }); again(); }]]));
      col.append(el);
    });
    grid.append(col);
  });
  main.append(grid);

  function form() {
    const f = C.form, field = (k, l) => h('div', { class: 'col', style: 'margin:4px 0' }, l, h('input', { 'aria-label': 'Event ' + l.toLowerCase(), value: f[k], oninput: e => { f[k] = e.target.value; } }));
    const save = () => {
      const date = parseDate(f.date), a = parseTime(f.start), b = parseTime(f.end);
      if (!date || a == null || b == null || b <= a) { f.error = !date ? 'Check the date' : 'Check the start and end time'; again(); return; }
      const old = C.events.find(e => e.id === f.id), commit = invited => {
        const ev = { id: f.id || C.nid++, title: f.title || 'New Event', date, start: a, end: b, place: f.place, guests: f.guests };
        if (old) Object.assign(old, ev); else C.events.push(ev);
        C.saves++; C.form = null; C.at = date;
        Sim.log('event', { title: ev.title });
        if (invited) { C.invites.push({ t: Date.now(), to: f.guests, title: ev.title }); Sim.log('send', { what: 'invite' }); }
        again();
      };
      if (f.guests.trim()) dialog(host, 'Send invitations?', `Would you like to send an invitation email to ${f.guests.trim()}?`, [['Back to editing'], ['Don\'t send', () => commit(false)], ['Send', () => commit(true), true]]);
      else commit(false);
    };
    C.save = save;
    return h('div', { class: 'col', style: 'width:230px;border-left:1px solid #ddd;padding:10px;flex:none' }, h('b', {}, f.id ? 'Edit event' : 'New event'), field('title', 'Title'), field('date', 'Date'), field('start', 'Start'), field('end', 'End'), field('place', 'Location'), field('guests', 'Guests'),
      f.error && h('div', { style: 'color:#c0392b' }, f.error), h('div', { class: 'row', style: 'padding:8px 0' }, btn('Save', save, { class: 'pri' }), btn('Cancel', () => { C.form = null; Sim.log('cancelform', {}); again(); }), f.id && btn('Delete', () => { C.events = C.events.filter(e => e.id !== f.id); C.form = null; Sim.log('delete', { title: f.title }); again(); })));
  }
}
defineApp({
  name: 'Calendar', rect: [60, 40, 1060, 640],
  render(body) { calendarView(body, state.cal, () => refresh('Calendar'), 'Calendar'); },
  key(e, cmd, key) {
    const C = state.cal;
    if (cmd && key === 'n') { C.edit({ date: C.at, start: 720, end: 780 }, true); return true; }
    if (cmd && key === 's' && C.form) { C.save(); return true; }
    if (key === 'enter' && C.form && !state.dialog && document.activeElement.tagName === 'INPUT') { C.save(); return true; }
    if (key === 'escape' && C.form && !state.dialog) { C.form = null; Sim.log('cancelform', {}); refresh('Calendar'); return true; }
    if ((key === 'delete' || key === 'backspace') && C.selected && document.activeElement.tagName !== 'INPUT') { const ev = C.events.find(x => x.id === C.selected); C.events = C.events.filter(x => x !== ev); Sim.log('delete', { title: ev && ev.title }); refresh('Calendar'); return true; }
    if (cmd && key === '1') { C.view = 'week'; refresh('Calendar'); return true; }
    if (cmd && key === '2') { C.view = 'month'; refresh('Calendar'); return true; }
    return false;
  },
});
const seed = (C, evs) => evs.forEach(([date, a, b, title]) => C.events.push({ id: C.nid++, date, start: parseTime(a), end: parseTime(b), title, place: '', guests: '' }));
Sim.setups.push(s => { if (s.calendar) seed(state.cal, s.calendar); if (s.webcal) seed(state.webcal, s.webcal); });
