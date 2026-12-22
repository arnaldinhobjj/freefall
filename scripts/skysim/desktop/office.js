// TextEdit, Numbers (sheets, charts, pivots) and Keynote (slides).
state.text = { docs: [], active: null, nid: 1 };
const curDoc = () => state.text.docs.find(d => d.id === state.text.active);
defineApp({
  name: 'TextEdit', rect: [240, 70, 640, 520],
  title: () => { const d = curDoc(); return d ? d.name + (d.dirty ? ' - Edited' : '') : 'TextEdit'; },
  render(body) {
    const T = state.text, d = curDoc(), again = () => refresh('TextEdit');
    body.append(h('div', { class: 'row tool' }, btn('New', () => newDoc()), btn('Save', () => saveDoc(), { disabled: !d }),
      T.docs.map(x => h('button', { role: 'tab', 'aria-selected': String(x === d), class: x === d ? 'on' : '', onclick: () => { T.active = x.id; again(); } }, x.name))));
    if (!d) { body.append(h('p', { class: 'muted', style: 'padding:20px' }, 'No document open')); return; }
    body.append(h('textarea', { class: 'grow', style: 'border:0;padding:16px;font-size:14px;resize:none', 'aria-label': 'Document text', value: d.text, oninput: e => { d.text = e.target.value; if (!d.dirty) { d.dirty = true; Sim.shown.TextEdit.querySelector('.t').textContent = Sim.apps.TextEdit.title(); } } }));
  },
  key(e, cmd, key) { if (cmd && key === 'n') { newDoc(); return true; } if (cmd && key === 's') { saveDoc(); return true; } return false; },
});
function newDoc() { const T = state.text, d = { id: T.nid++, name: 'Untitled' + (T.docs.some(x => x.name === 'Untitled') ? ' ' + T.nid : ''), text: '', dirty: false, saved: 0, fresh: true }; T.docs.push(d); T.active = d.id; Sim.log('newdoc', {}); refresh('TextEdit'); document.querySelector('[aria-label="Document text"]').focus(); }
function saveDoc() {
  const d = curDoc(); if (!d) return;
  const done = () => { d.saved++; d.dirty = false; Sim.log('save', { file: d.name }); refresh('TextEdit'); };
  if (!d.name.startsWith('Untitled')) { done(); return; }
  const f = h('input', { 'aria-label': 'Save as', value: d.name, style: 'width:100%' });
  dialog('TextEdit', 'Save As', '', [['Cancel'], ['Save', () => { d.name = f.value || d.name; done(); }, true]], f);
  f.focus(); f.select();
}

const COLS = 'ABCDEFGH', ROWS = 15;
state.sheets = { docs: [], active: 0, sel: 'A1', to: null, panel: null, clip: null };
const sheet = () => state.sheets.docs[state.sheets.active];
const cellRC = k => [+k.slice(1), COLS.indexOf(k[0])];
function range() { const S = state.sheets, [r1, c1] = cellRC(S.sel), [r2, c2] = cellRC(S.to || S.sel), out = []; for (let r = Math.min(r1, r2); r <= Math.max(r1, r2); r++) for (let c = Math.min(c1, c2); c <= Math.max(c1, c2); c++) out.push(COLS[c] + r); return out; }
function calc(v, cells, depth = 0) {
  if (typeof v !== 'string' || v[0] !== '=' || depth > 20) return v || '';
  try {
    const at = k => { const x = parseFloat(String(calc(cells[k], cells, depth + 1)).replace(/,/g, '')); return isNaN(x) ? 0 : x; };
    const e = v.slice(1).toUpperCase().replace(/SUM\(([A-H]\d+):([A-H]\d+)\)/g, (_, a, b) => {
      const [r1, c1] = cellRC(a), [r2, c2] = cellRC(b); let t = 0;
      for (let r = r1; r <= r2; r++) for (let c = c1; c <= c2; c++) t += at(COLS[c] + r);
      return t;
    }).replace(/[A-H]\d+/g, k => at(k));
    if (!/^[\d\s.+\-*/()]+$/.test(e)) return '#ERROR!';
    return String(Math.round(Function(`return (${e})`)() * 100) / 100);
  } catch { return '#ERROR!'; }
}
const headers = d => [...COLS].filter(c => d.cells[c + 1]).map(c => [c, d.cells[c + 1]]);
const records = d => { const out = []; for (let r = 2; r <= ROWS; r++) if (d.cells['A' + r]) out.push(Object.fromEntries(headers(d).map(([c, n]) => [n, calc(d.cells[c + r], d.cells)]))); return out; };
function setCell(k, v) { const d = sheet(); if ((d.cells[k] || '') === v) return; d.cells[k] = v; Sim.log('cell', { cell: k, value: v }); }
function step(dr, dc) { const S = state.sheets, [r, c] = cellRC(S.sel); S.sel = COLS[Math.max(0, Math.min(7, c + dc))] + Math.max(1, Math.min(ROWS, r + dr)); S.to = null; }
let drag = false;
addEventListener('mouseup', () => { drag = false; });
defineApp({
  name: 'Numbers', rect: [40, 40, 900, 640],
  title: () => sheet() ? sheet().name : 'Numbers',
  render(body) {
    const S = state.sheets, d = sheet(), again = () => refresh('Numbers'), cols = [...COLS].slice(0, 6);
    body.append(h('div', { class: 'row tool' }, S.docs.map((x, i) => h('button', { role: 'tab', 'aria-selected': String(i === S.active), class: i === S.active ? 'on' : '', onclick: () => { S.active = i; S.sel = 'A1'; S.panel = null; again(); } }, x.name)), h('span', { style: 'flex:1' }),
      btn('Insert Chart', () => { const n = headers(d).map(x => x[1]); d.charts.push({ type: 'Column', label: n[0], value: n[n.length - 1] }); S.panel = { kind: 'chart', i: d.charts.length - 1 }; Sim.log('chart', {}); again(); }, { disabled: !d }),
      btn('Pivot Table', () => { d.pivots.push({ rows: '', columns: '', values: '' }); S.panel = { kind: 'pivot', i: d.pivots.length - 1 }; Sim.log('pivot', {}); again(); }, { disabled: !d })));
    if (!d) return;
    const bar = h('input', { class: 'grow', 'aria-label': 'Formula bar', value: d.cells[S.sel] || '', onkeydown: e => { if (e.key === 'Enter') { setCell(S.sel, e.target.value); step(1, 0); again(); } }, onblur: e => { if (e.target.isConnected && e.target.value !== (d.cells[S.sel] || '')) setCell(S.sel, e.target.value); } });
    body.append(h('div', { class: 'row tool' }, h('b', {}, S.sel), bar));
    const sel = range(), side = h('div', { class: 'col', style: 'padding:10px;gap:10px;width:310px;overflow:auto;flex:none;border-left:1px solid #ddd' });
    const t = h('table', { style: 'align-self:flex-start' }, h('tr', {}, h('th'), cols.map(c => h('th', {}, c))), Array.from({ length: ROWS }, (_, i) => h('tr', {}, h('th', {}, String(i + 1)), cols.map(c => {
      const k = c + (i + 1);
      return h('td', { class: sel.includes(k) ? 'sel' : '', 'aria-label': k, 'data-cell': k,
        onmousedown: e => { if (e.target.tagName === 'INPUT' || e.button) return; e.preventDefault(); if (e.detail > 1) { editCell(k); return; } if (document.activeElement) document.activeElement.blur(); if (e.shiftKey) S.to = k; else { S.sel = k; S.to = null; } again(); drag = true; },
        onmouseover: () => { if (drag && S.to !== k && S.sel !== k) { S.to = k; again(); } } }, calc(d.cells[k], d.cells));
    }))));
    body.append(h('div', { style: 'display:flex;flex:1;min-height:0' }, h('div', { class: 'grow', style: 'overflow:auto' }, t), (S.panel || d.charts.length || d.pivots.length) ? side : null));
    const choose = (o, k, label, opts) => h('div', { class: 'row', style: 'padding:0;flex-wrap:wrap' }, h('span', { style: 'width:62px' }, label), opts.map(v => btn(v || 'None', () => { o[k] = v; Sim.log('option', { [k]: v }); again(); }, { class: o[k] === v ? 'on' : '', 'aria-label': `${label}: ${v || 'None'}` })));
    const names = headers(d).map(x => x[1]), open = i => S.panel && S.panel.kind === 'chart' && S.panel.i === i;
    d.charts.forEach((c, i) => side.append(h('div', { class: 'col', style: 'gap:5px' }, h('b', {}, `${c.type} chart: ${c.value} by ${c.label}`), chart(c, d),
      open(i) ? [choose(c, 'type', 'Type', ['Column', 'Bar', 'Line', 'Pie']), choose(c, 'label', 'Labels', names), choose(c, 'value', 'Values', names)] : null,
      h('div', { class: 'row', style: 'padding:0' }, btn(open(i) ? 'Done' : 'Edit chart', () => { S.panel = open(i) ? null : { kind: 'chart', i }; again(); }), btn('Delete chart', () => { d.charts.splice(i, 1); S.panel = null; again(); })))));
    d.pivots.forEach(p => side.append(h('div', { class: 'col', style: 'gap:5px' }, h('b', {}, 'Pivot table'), choose(p, 'rows', 'Rows', ['', ...names]), choose(p, 'columns', 'Columns', ['', ...names]), choose(p, 'values', 'Values', ['', ...names]), pivot(p, d))));
  },
  key(e, cmd, key) {
    const S = state.sheets, d = sheet(), typing = /INPUT|TEXTAREA/.test(document.activeElement.tagName);
    if (!d || typing) return false;
    const mv = { arrowup: [-1, 0], arrowdown: [1, 0], arrowleft: [0, -1], arrowright: [0, 1], enter: [e.shiftKey ? -1 : 1, 0], tab: [0, e.shiftKey ? -1 : 1] }[key];
    if (mv) { if (e.shiftKey && key.startsWith('arrow')) { const [r, c] = cellRC(S.to || S.sel); S.to = COLS[Math.max(0, Math.min(7, c + mv[1]))] + Math.max(1, Math.min(ROWS, r + mv[0])); } else step(...mv); refresh('Numbers'); return true; }
    if (key === 'delete' || key === 'backspace') { range().forEach(k => setCell(k, '')); refresh('Numbers'); return true; }
    if (cmd && key === 'c') { S.clip = range().map(k => d.cells[k] || ''); S.clipW = new Set(range().map(k => k[0])).size; return true; }
    if (cmd && key === 'v' && S.clip) {
      const [r, c] = cellRC(S.sel), to = range();
      if (S.clip.length === 1) to.forEach(k => setCell(k, S.clip[0])); else S.clip.forEach((v, i) => { const cc = c + i % S.clipW, rr = r + Math.floor(i / S.clipW); if (cc < 8 && rr <= ROWS) setCell(COLS[cc] + rr, v); });
      refresh('Numbers'); return true;
    }
    if (cmd && key === 'd') { const ks = range(), top = cellRC(ks[0])[0]; ks.forEach(k => setCell(k, d.cells[k[0] + top] || '')); refresh('Numbers'); return true; }
    if (!cmd && e.key.length === 1) { editCell(S.sel, e.key); return true; }
    return false;
  },
});
function editCell(k, first) {
  const S = state.sheets, d = sheet(), td = document.querySelector(`[data-cell="${k}"]`);
  if (!td) return;
  let ended = false;
  const end = (dr, dc, keep) => { if (ended) return; ended = true; if (keep !== false) setCell(k, inp.value); if (dr || dc) step(dr, dc); refresh('Numbers'); };
  const inp = h('input', { 'aria-label': k, value: first != null ? first : d.cells[k] || '', onkeydown: e => {
    const m = { Enter: [1, 0], Tab: [0, e.shiftKey ? -1 : 1], ArrowDown: first != null && [1, 0], ArrowUp: first != null && [-1, 0] }[e.key];
    if (m) { e.preventDefault(); e.stopPropagation(); end(...m); } else if (e.key === 'Escape') { e.stopPropagation(); end(0, 0, false); }
  }, onblur: () => { if (!ended) { ended = true; setCell(k, inp.value); setTimeout(() => refresh('Numbers')); } } });
  td.replaceChildren(inp); inp.focus(); inp.setSelectionRange(inp.value.length, inp.value.length);
}
function chart(c, d) {
  const rec = records(d).filter(r => r[c.label]), vals = rec.map(r => parseFloat(String(r[c.value]).replace(/[^\d.-]/g, '')) || 0), max = Math.max(1, ...vals), box = h('div', { role: 'img', 'aria-label': `${c.type} chart of ${c.value} by ${c.label}`, style: `display:flex;gap:4px;height:130px;border:1px solid #ddd;padding:5px;${c.type === 'Bar' ? 'flex-direction:column' : 'align-items:flex-end'}` });
  rec.forEach((r, i) => box.append(c.type === 'Bar' ? h('div', { style: 'display:flex;gap:4px;font-size:10px;flex:1' }, h('span', { style: 'width:66px;overflow:hidden' }, r[c.label]), h('span', { style: `background:#2980b9;width:${vals[i] / max * 170}px` })) :
    h('div', { style: `flex:1;font-size:9px;overflow:hidden;color:#333;background:${c.type === 'Column' ? '#2980b9' : '#a9cce3'};height:${vals[i] / max * 100}%` }, r[c.label])));
  return box;
}
function pivot(p, d) {
  if (!p.rows || !p.values) return h('p', { class: 'muted' }, 'Choose rows and values.');
  const rec = records(d), v = r => parseFloat(r[p.values]) || 0, rs = [...new Set(rec.map(r => r[p.rows]))], cs = p.columns ? [...new Set(rec.map(r => r[p.columns]))] : [];
  const sum = (r, c) => rec.filter(x => x[p.rows] === r && (!c || x[p.columns] === c)).reduce((t, x) => t + v(x), 0);
  return h('table', {}, h('tr', {}, h('td', {}, p.rows), cs.map(c => h('td', {}, c)), h('td', {}, 'Total')), rs.map(r => h('tr', {}, h('td', {}, r), cs.map(c => h('td', {}, String(sum(r, c)))), h('td', {}, String(sum(r))))));
}

state.slides = { list: [], at: 0, sel: null, editing: null, nid: 1 };
const slide = () => state.slides.list[state.slides.at];
const addObj = o => { const S = state.slides, x = { type: 'text', x: 200, y: 170, w: 300, h: 60, text: '', size: 24, color: '#222222', fill: '', ...o, id: S.nid++ }; slide().objs.push(x); return x; };
const FIELDS = { X: 'x', Y: 'y', Width: 'w', Height: 'h', 'Font size': 'size', Fill: 'fill', 'Text colour': 'color' };
defineApp({
  name: 'Keynote', rect: [30, 34, 1020, 660], ahead: [],
  render(body) {
    const S = state.slides, s = slide(), again = () => refresh('Keynote');
    if (!s) return;
    const now = JSON.stringify(s.objs), past = this.past = this.past || [];  // for undo
    if (past[past.length - 1] !== now) { past.push(now); if (!this.undoing) this.ahead = []; }
    this.undoing = false;
    const add = o => { S.sel = addObj(o).id; S.editing = null; Sim.log('object', { type: o.type }); again(); };
    body.append(h('div', { class: 'row tool' }, btn('Text Box', () => add({ type: 'text', text: 'Text' })), btn('Rectangle', () => add({ type: 'rect', h: 80, w: 160, fill: '#999999' })), btn('Line', () => add({ type: 'rect', h: 2, w: 300, fill: '#999999' })), h('span', { style: 'flex:1' }),
      S.list.map((x, i) => btn(`Slide ${i + 1}`, () => { S.at = i; S.sel = null; again(); }, i === S.at ? { class: 'on' } : {}))));
    const stage = h('div', { class: 'stage', style: `background:${s.bg}`, onmousedown: e => { if (e.target === stage) { S.editing = null; S.sel = null; again(); } } });
    s.objs.forEach(o => {
      const st = `left:${o.x}px;top:${o.y}px;width:${o.w}px;height:${o.h}px;color:${o.color};font-size:${o.size}px;line-height:1.25;background:${o.fill || 'transparent'}`;
      if (S.editing === o.id) {
        const ta = h('textarea', { class: 'obj', 'aria-label': 'Edit text', style: st + ';background:#fff;color:#222;border:0;padding:0', value: o.text, oninput: e => { o.text = e.target.value; Sim.log('text', { id: o.id }); } });
        stage.append(ta); setTimeout(() => ta.focus()); return;
      }
      const el = h('div', { class: 'obj' + (S.sel === o.id ? ' sel' : ''), role: 'cell', 'aria-label': o.type === 'rect' ? (o.h <= 6 ? 'Line' : 'Shape') : 'Text box', style: st }, o.text, S.sel === o.id && o.h > 14 ? h('div', { class: 'hnd', 'aria-label': 'Resize handle' }) : null);
      el.addEventListener('mousedown', e => {
        if (e.button) return;
        if (e.detail > 1) { S.sel = S.editing = o.id; setTimeout(again); return; }
        S.editing = null;
        const sx = e.clientX, sy = e.clientY, z = { ...o }, size = e.target.className === 'hnd';
        const mv = m => { if (size) { o.w = Math.max(4, z.w + m.clientX - sx); o.h = Math.max(1, z.h + m.clientY - sy); } else { o.x = z.x + m.clientX - sx; o.y = z.y + m.clientY - sy; } Object.assign(el.style, { left: o.x + 'px', top: o.y + 'px', width: o.w + 'px', height: o.h + 'px' }); };
        const up = () => { removeEventListener('mousemove', mv); removeEventListener('mouseup', up); S.sel = o.id; setTimeout(() => { if (!S.editing) again(); }); };
        addEventListener('mousemove', mv); addEventListener('mouseup', up);
      });
      stage.append(el);
    });
    const o = s.objs.find(x => x.id === S.sel), side = h('div', { class: 'col', style: 'width:200px;border-left:1px solid #ddd;padding:10px;gap:7px;flex:none' }, h('b', {}, 'Format'));
    if (o) {
      const set = i => { const k = FIELDS[i.getAttribute('aria-label')], words = k === 'fill' || k === 'color', v = words ? i.value.trim() : parseFloat(i.value); if (words ? v !== o[k] : !isNaN(v) && v !== Math.round(o[k])) { o[k] = v; Sim.log('format', { [k]: v }); setTimeout(again); } };
      Object.entries(FIELDS).forEach(([l, k]) => side.append(h('div', { class: 'row', style: 'padding:0' }, h('span', { style: 'width:70px' }, l), h('input', { style: 'width:90px', 'aria-label': l, value: typeof o[k] === 'number' ? Math.round(o[k]) : o[k], onfocus: e => e.target.select(), onkeydown: e => { if (e.key === 'Enter' || e.key === 'Tab') set(e.target); }, onblur: e => { if (e.target.isConnected) set(e.target); } }))));
      side.append(h('div', { class: 'row', style: 'padding:0' }, [['Amber', '#ffb000'], ['Grey', '#999999'], ['Black', '#111111'], ['White', '#ffffff']].map(([n, c]) => h('button', { 'aria-label': `Fill ${n}`, style: `background:${c};width:26px;height:22px`, onclick: () => { o.fill = c; again(); } }))),
        btn('Edit text', () => { S.editing = o.id; again(); }), btn('Delete', () => { s.objs = s.objs.filter(x => x !== o); S.sel = null; Sim.log('delobject', {}); again(); }));
    } else side.append(h('p', { class: 'muted' }, 'Nothing selected'));
    body.append(h('div', { style: 'display:flex;flex:1;min-height:0;background:#ececee' }, h('div', { class: 'grow' }, stage), h('div', { style: 'background:#fff;display:flex' }, side)));
  },
  key(e, cmd, key) {
    const S = state.slides, o = slide() && slide().objs.find(x => x.id === S.sel), typing = /INPUT|TEXTAREA/.test(document.activeElement.tagName);
    if (key === 'escape' && S.editing) { S.editing = null; refresh('Keynote'); return true; }
    if (cmd && key === 'z' && !typing) {
      if (e.shiftKey ? !this.ahead.length : this.past.length < 2) return true;
      if (e.shiftKey) this.past.push(this.ahead.pop()); else this.ahead.push(this.past.pop());
      slide().objs = JSON.parse(this.past[this.past.length - 1]); this.undoing = true; Sim.log('undo', { redo: e.shiftKey }); refresh('Keynote');
      return true;
    }
    if (!o || typing) return false;
    if (key === 'delete' || key === 'backspace') { slide().objs = slide().objs.filter(x => x !== o); S.sel = null; Sim.log('delobject', {}); refresh('Keynote'); return true; }
    if (key === 'enter') { S.editing = o.id; refresh('Keynote'); return true; }
    if (cmd && key === 'd') { S.sel = addObj({ ...o, x: o.x + 12, y: o.y + 12 }).id; refresh('Keynote'); return true; }
    const a = { arrowup: [0, -1], arrowdown: [0, 1], arrowleft: [-1, 0], arrowright: [1, 0] }[key];
    if (a) { o.x += a[0] * (e.shiftKey ? 10 : 1); o.y += a[1] * (e.shiftKey ? 10 : 1); refresh('Keynote'); return true; }
    return false;
  },
});
Sim.setups.push(s => {
  (s.docs || []).forEach(([name, text]) => { const T = state.text; T.docs.push({ id: T.nid, name, text, dirty: false, saved: 1 }); T.active = T.nid++; });
  (s.sheets || []).forEach(x => { const cells = {}; x.rows.forEach((r, i) => r.forEach((v, j) => { if (v !== '') cells[COLS[j] + (i + 1)] = String(v); })); state.sheets.docs.push({ name: x.name, cells, charts: [], pivots: [] }); });
  if (s.sheet) state.sheets.active = s.sheet;
  (s.slides || []).forEach(x => { state.slides.list.push({ bg: x.bg, objs: [] }); state.slides.at = state.slides.list.length - 1; x.objs.forEach(o => addObj(o)); });
});
