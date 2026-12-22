// Finder on a test folder, a video editor whose save fails, and System Settings.
state.files = { cwd: '', sel: [], items: [], renames: 0, trashed: [], naming: null, nid: 1 };
const KIND = { pdf: ['PDF', '#c0392b'], docx: ['DOC', '#2b579a'], txt: ['TXT', '#7f8c8d'], xlsx: ['XLS', '#1e7145'], png: ['PNG', '#8e44ad'], jpg: ['JPG', '#d35400'], mp4: ['MP4', '#16a085'], mov: ['MOV', '#138d75'], zip: ['ZIP', '#7d6608'] };
const inDir = p => state.files.items.filter(f => f.dir === p);
const pathOf = f => f.dir ? f.dir + '/' + f.name : f.name;
defineApp({
  name: 'Finder', rect: [150, 60, 820, 560],
  title: () => state.files.cwd || 'Desktop',
  render(body) {
    const F = state.files, again = () => refresh('Finder');
    body.append(h('div', { class: 'row tool' }, btn('‹', () => { F.cwd = F.cwd.split('/').slice(0, -1).join('/'); F.sel = []; again(); }, { 'aria-label': 'Back', disabled: !F.cwd }), h('b', {}, F.cwd ? 'Desktop / ' + F.cwd : 'Desktop'), h('span', { class: 'muted' }, `${inDir(F.cwd).length} items`), h('span', { style: 'flex:1' }), btn('New Folder', () => newFolder())));
    const area = h('div', { class: 'files', onmousedown: e => { if (e.target === area) { F.sel = []; again(); } }, oncontextmenu: e => { if (e.target === area) menu(e.clientX, e.clientY, [['New Folder', () => newFolder()]]); } });
    const paint = () => area.querySelectorAll('.file').forEach(x => x.classList.toggle('sel', F.sel.includes(+x.dataset.id)));
    inDir(F.cwd).forEach(f => {
      const [t, c] = f.folder ? ['', '#4a90d9'] : KIND[f.name.split('.').pop()] || ['FILE', '#888'];
      const el = h('div', { class: 'file' + (F.sel.includes(f.id) ? ' sel' : ''), role: F.naming === f.id ? null : 'cell', 'data-id': f.id, 'aria-label': f.folder ? `${f.name}, folder` : f.name },
        h('i', { style: `background:${c}` }, t), F.naming === f.id ? h('input', { 'aria-label': 'Folder name', style: 'width:100px', value: f.name, onfocus: e => e.target.select(), onkeydown: e => { if (e.key === 'Enter') { e.stopPropagation(); rename(f, e.target.value); } }, onblur: e => { if (F.naming === f.id && e.target.isConnected) rename(f, e.target.value); } }) : f.name);
      el.addEventListener('mousedown', e => {
        if (e.button || F.naming === f.id) return;
        const add = e.metaKey || e.ctrlKey || e.shiftKey;
        if (add) F.sel = F.sel.includes(f.id) ? F.sel.filter(i => i !== f.id) : [...F.sel, f.id]; else if (!F.sel.includes(f.id)) F.sel = [f.id];
        paint();
        const sx = e.clientX, sy = e.clientY; let moved = false;
        const mv = m => { if (Math.hypot(m.clientX - sx, m.clientY - sy) > 5) { moved = true; F.sel.forEach(i => { const x = area.querySelector(`[data-id="${i}"]`); if (x) { x.style.transform = `translate(${m.clientX - sx}px,${m.clientY - sy}px)`; x.style.opacity = .6; x.style.pointerEvents = 'none'; } }); } };
        const up = u => {
          removeEventListener('mousemove', mv); removeEventListener('mouseup', up);
          if (!moved) { if (!add) { F.sel = [f.id]; paint(); } return; }
          const over = document.elementFromPoint(u.clientX, u.clientY), hit = over && over.closest('.file'), dest = hit && F.items.find(x => x.id === +hit.dataset.id);
          if (dest && dest.folder && !F.sel.includes(dest.id)) moveTo(F.sel, dest);
          again();
        };
        addEventListener('mousemove', mv); addEventListener('mouseup', up);
      });
      el.addEventListener('dblclick', () => { if (f.folder && F.naming !== f.id) { F.cwd = pathOf(f); F.sel = []; again(); } });
      el.addEventListener('contextmenu', e => {
        if (!F.sel.includes(f.id)) F.sel = [f.id];
        paint();
        const folders = inDir(F.cwd).filter(x => x.folder && !F.sel.includes(x.id));
        menu(e.clientX, e.clientY, [[`New Folder with Selection (${F.sel.length} items)`, () => { const ids = F.sel.slice(), n = newFolder(); moveTo(ids, n); F.naming = n.id; again(); focusName(); }],
          ...folders.map(x => [`Move to ${x.name}`, () => { moveTo(F.sel, x); again(); }]), ['Rename', () => { F.naming = f.id; again(); focusName(); }],
          ['Move to Trash', () => { F.items.filter(x => F.sel.includes(x.id)).forEach(x => F.trashed.push(x.name)); F.items = F.items.filter(x => !F.sel.includes(x.id)); F.sel = []; Sim.log('trash', {}); again(); }]]);
      });
      area.append(el);
    });
    body.append(area);
  },
  key(e, cmd, key) {
    const F = state.files, typing = document.activeElement.tagName === 'INPUT';
    if (cmd && e.shiftKey && key === 'n') { newFolder(); return true; }
    if (typing) return false;
    if (cmd && key === 'a') { F.sel = inDir(F.cwd).map(f => f.id); refresh('Finder'); return true; }
    if (cmd && key === 'c') { F.clip = F.sel.slice(); return true; }
    if (cmd && e.altKey && e.code === 'KeyV' && F.clip) { F.items.filter(f => F.clip.includes(f.id)).forEach(f => { f.dir = F.cwd; }); Sim.log('filemove', { to: F.cwd }); F.clip = null; refresh('Finder'); return true; }
    if (key === 'enter' && F.sel.length === 1) { F.naming = F.sel[0]; refresh('Finder'); focusName(); return true; }
    return false;
  },
});
const focusName = () => { const i = document.querySelector('[aria-label="Folder name"]'); if (i) i.focus(); };
function newFolder() {
  const F = state.files; let name = 'untitled folder', n = 2;
  while (inDir(F.cwd).some(f => f.name === name)) name = `untitled folder ${n++}`;
  const f = { id: F.nid++, name, dir: F.cwd, folder: true };
  F.items.push(f); F.sel = [f.id]; F.naming = f.id; Sim.log('newfolder', {}); refresh('Finder'); focusName();
  return f;
}
function rename(f, v) {
  const F = state.files, old = pathOf(f); F.naming = null;
  v = v.trim().replace(/\//g, '-');
  if (v && v !== f.name && !inDir(f.dir).some(x => x.name === v)) {
    if (!f.folder) F.renames++;
    f.name = v;
    if (f.folder) F.items.forEach(x => { if (x.dir === old) x.dir = pathOf(f); });
    Sim.log('rename', { name: v });
  }
  refresh('Finder');
}
function moveTo(ids, dest) { const F = state.files; F.items.filter(x => ids.includes(x.id) && x !== dest).forEach(x => { x.dir = pathOf(dest); }); Sim.log('filemove', { to: pathOf(dest), n: ids.length }); F.sel = []; }

state.editor = { project: null, media: [], saveTries: 0, saved: false };
const CLIPS = [['harbour-morning.mov', '21 Dec'], ['market-walk.mov', '20 Dec'], ['interview-take2.mov', '19 Dec'], ['drone-pass.mp4', '17 Dec'], ['workshop-bts.mp4', '15 Dec'], ['old-intro.mp4', '2 Oct'], ['summer-reel.mov', '11 Jul']];
defineApp({
  name: 'Clip Studio', rect: [120, 60, 860, 560],
  title: () => state.editor.project ? `${state.editor.project} (unsaved)` : 'Clip Studio',
  key(e, cmd, key) { if (cmd && key === 's' && state.editor.project) { this.save(); return true; } if (cmd && key === 'n') { this.make(); return true; } return false; },
  make() { state.editor.project = 'Untitled Project'; state.editor.media = []; Sim.log('project', {}); refresh('Clip Studio'); },
  save() { state.editor.saveTries++; Sim.log('savefail', {}); dialog('Clip Studio', 'The project could not be saved', 'The folder "Projects" is read-only. You do not have permission to write to it.', [['OK', null, true]]); },
  render(body) {
    const E = state.editor, again = () => refresh('Clip Studio');
    body.append(h('div', { class: 'row tool' }, btn('New Project', () => this.make()), btn('Save Project', () => this.save(), { disabled: !E.project })));
    body.append(h('div', { style: 'display:flex;flex:1' }, h('div', { class: 'col', style: 'width:430px;padding:12px;gap:4px' }, h('b', {}, 'Media library'), CLIPS.map(([n, d]) => h('div', { class: 'row', style: 'padding:3px 0' }, h('span', { style: 'width:190px' }, n), h('span', { class: 'muted', style: 'width:60px' }, d),
      btn('Add to project', () => { E.media.push(n); Sim.log('import', { n }); again(); }, { disabled: !E.project || E.media.includes(n), 'aria-label': `Add ${n} to project` })))),
    h('div', { class: 'col grow', style: 'padding:12px;gap:6px;border-left:1px solid #ddd' }, h('b', {}, E.project ? `${E.project}: ${E.media.length} clips` : 'No project open'), E.media.map(m => h('div', { style: 'background:#e8eef6;padding:6px;border-radius:5px' }, m)))));
  },
});

state.settings = { 'Dark appearance': false, 'Show battery percentage': false, 'Automatically hide the Dock': false, 'Wi-Fi': true, Bluetooth: true, 'Screen Sharing': false };
const PANES = { General: ['Automatically hide the Dock'], Appearance: ['Dark appearance'], Network: ['Wi-Fi', 'Bluetooth'], Sharing: ['Screen Sharing'], 'Control Centre': ['Show battery percentage'] };
defineApp({
  name: 'System Settings', rect: [280, 70, 620, 480], pane: 'General',
  render(body) {
    body.append(h('div', { style: 'display:flex;flex:1' }, h('div', { class: 'col', style: 'width:180px;padding:10px;gap:4px;background:#f3f3f5' }, Object.keys(PANES).map(p => btn(p, () => { this.pane = p; refresh('System Settings'); }, { style: 'border:0;text-align:left', class: p === this.pane ? 'on' : '' }))),
      h('div', { class: 'col grow', style: 'padding:16px;gap:12px' }, h('h2', {}, this.pane), PANES[this.pane].map((k, i) => h('div', { class: 'row', style: 'padding:0' }, h('input', { type: 'checkbox', id: 'set' + i, checked: state.settings[k], onchange: e => { state.settings[k] = e.target.checked; Sim.log('setting', { k, on: e.target.checked }); } }), h('label', { for: 'set' + i }, k))))));
  },
});
Sim.setups.push(s => { (s.files || []).forEach(name => state.files.items.push({ id: state.files.nid++, name, dir: '', folder: false })); });
