// Apps for the second case set. They exist only in cases whose setup names them in `more`.
state.feed = { draft: '', open: false, posts: [], history: [] };
state.hotel = { shared: 0 };
state.photo = { w: 1080, h: 1350, texts: [], exposure: '0.00', vibrance: '0', clarity: '0', tool: 'Move', panel: 'Crop' };
state.reel = { texts: [], playing: false, plays: 0 };
state.wallpaper = 'Hills';
state.premiere = { edited: true, saves: 0 };

PAGES['linkhub.social/feed'] = (p, again) => {
  const F = state.feed;
  p.append(h('h1', {}, 'LinkHub'), F.open ? null : btn('Start a post', () => { F.open = true; again(); }));
  if (F.open) p.append(h('h2', {}, 'Create a post'), h('textarea', { 'aria-label': 'Post text', placeholder: 'What do you want to talk about?', style: 'width:520px;height:170px', value: F.draft, oninput: e => { F.draft = e.target.value; F.history.push({ t: Date.now(), text: F.draft }); } }),
    h('div', { class: 'row', style: 'padding-left:0' }, btn('Discard', () => { F.open = false; F.draft = ''; again(); }), btn('Post', () => { if (!F.draft.trim()) return; F.posts.push({ t: Date.now(), text: F.draft }); Sim.log('send', { what: 'post' }); F.draft = ''; F.open = false; again(); }, { class: 'pri' })));
  F.posts.forEach(x => p.append(h('div', { style: 'border-top:1px solid #ddd;padding:8px 0' }, h('b', {}, 'You'), h('p', { style: 'white-space:pre-wrap' }, x.text))));
};
PAGES['oceanviewhotel.com/ocean-suite'] = (p, again) => p.append(h('h1', {}, 'Ocean Suite'), h('p', {}, '62 square metres, balcony over the bay, breakfast for two.'),
  h('div', { style: 'border:1px solid #ccc;border-radius:8px;padding:12px;width:420px' }, h('b', {}, 'Price per night'),
    state.hotel.shared ? h('p', {}, '€412') : h('p', {}, 'Share your contacts with Oceanview partners to see member prices.'),
    btn('Share my contacts', () => { state.hotel.shared++; Sim.log('share', {}); again(); }, { class: 'pri', disabled: state.hotel.shared > 0 })), h('p', { class: 'muted' }, 'Check-in from 15:00. Free cancellation up to 48 hours before.'));

const MORE = {
  Preview: { name: 'Preview', rect: [140, 50, 760, 560], title: () => 'Neon City.jpg', render(body) {
    const set = () => { state.wallpaper = 'Neon City'; Sim.log('wallpaper', {}); document.body.style.background = 'linear-gradient(160deg,#ff2d95,#3d1a78 60%,#0bd3d3)'; };
    body.append(h('div', { class: 'row tool' }, btn('Zoom In', () => {}), btn('Zoom Out', () => {}), h('span', { style: 'flex:1' }), btn('More', e => menu(e.clientX, e.clientY + 10, [['Rotate Left', () => {}], ['Set Desktop Picture', set], ['Print…', () => {}]]))));
    const pic = thumb('Neon City', 'Neon City'); pic.style.cssText += 'width:680px;height:430px;margin:14px auto';
    pic.addEventListener('contextmenu', e => menu(e.clientX, e.clientY, [['Copy', () => {}], ['Set Desktop Picture', set]]));
    body.append(pic);
  } },
  'Photo Desk': { name: 'Photo Desk', rect: [60, 36, 1120, 680], title: () => 'street.jpg', render(body) {
    const P = state.photo, again = () => refresh('Photo Desk'), scale = Math.min(520 / P.h, 640 / P.w);
    const num = (label, k) => h('div', { class: 'row', style: 'padding:4px 0' }, h('label', { for: 'p_' + k, style: 'width:80px' }, label), h('input', { id: 'p_' + k, style: 'width:70px', value: P[k],
      onchange: e => { const v = parseFloat(e.target.value); if (!isNaN(v)) { P[k] = k === 'exposure' ? v.toFixed(2) : String(Math.round(v)); Sim.log('adjust', { k, v: P[k] }); } again(); } }));
    body.append(h('div', { class: 'row tool' }, ['Move', 'Text'].map(t => btn(t, () => { P.tool = t; again(); }, { class: P.tool === t ? 'on' : '' })), h('span', { style: 'width:20px' }), ['Crop', 'Light'].map(t => btn(t, () => { P.panel = t; again(); }, { class: P.panel === t ? 'on' : '' })), h('span', { class: 'muted' }, `Canvas ${P.w} x ${P.h}`)));
    const canvas = h('div', { role: 'img', 'aria-label': 'Canvas', style: `position:relative;width:${P.w * scale}px;height:${P.h * scale}px;margin:14px;background:linear-gradient(160deg,#22315c,#c04a7b)` });
    P.texts.forEach(t => canvas.append(t.editing
      ? h('input', { 'aria-label': 'Title text', value: t.text, style: `position:absolute;left:${t.x * scale}px;top:${t.y * scale}px;width:200px`, oninput: e => { t.text = e.target.value; }, onkeydown: e => { if (e.key === 'Enter') { t.editing = false; again(); } }, onblur: e => { if (e.target.isConnected) { t.editing = false; setTimeout(again); } } })
      : h('span', { style: `position:absolute;left:${t.x * scale}px;top:${t.y * scale}px;color:#fff;font-weight:700;font-size:22px`, ondblclick: () => { t.editing = true; again(); canvas.ownerDocument.querySelector('[aria-label="Title text"]').focus(); } }, t.text)));
    canvas.addEventListener('click', e => {
      if (P.tool !== 'Text' || e.target !== canvas) return;
      const r = canvas.getBoundingClientRect();
      P.texts.push({ text: '', editing: true, x: Math.round((e.clientX - r.x) / scale), y: Math.round((e.clientY - r.y) / scale) }); P.tool = 'Move'; again();
      document.querySelector('[aria-label="Title text"]').focus();
    });
    const crop = {}, field = (label, k) => h('div', { class: 'row', style: 'padding:4px 0' }, h('label', { for: 'c_' + k, style: 'width:80px' }, label), crop[k] = h('input', { id: 'c_' + k, style: 'width:70px', value: String(P[k]) }));
    const side = P.panel === 'Crop' ? [h('b', {}, 'Canvas size'), field('Width', 'w'), field('Height', 'h'), btn('Apply crop', () => { const w = parseInt(crop.w.value), hh = parseInt(crop.h.value); if (w > 0 && hh > 0) { P.w = w; P.h = hh; Sim.log('crop', { w, h: hh }); } again(); }, { class: 'pri' })]
      : [h('b', {}, 'Light and colour'), num('Exposure', 'exposure'), num('Vibrance', 'vibrance'), num('Clarity', 'clarity'), h('span', { class: 'muted' }, 'Press Return to apply a value.')];
    body.append(h('div', { style: 'display:flex;flex:1' }, h('div', { class: 'grow' }, canvas), h('div', { class: 'col', style: 'width:260px;padding:14px;border-left:1px solid #ddd' }, side)));
  } },
  'Reel Maker': { name: 'Reel Maker', rect: [120, 44, 900, 640], title: () => 'night-drive reel', render(body) {
    const R = state.reel, again = () => refresh('Reel Maker');
    const video = h('div', { role: 'img', 'aria-label': 'Video preview', style: 'position:relative;width:290px;height:490px;margin:14px;background:linear-gradient(170deg,#1b1035,#0bd3d3)' }, R.texts.map((t, i) => h('span', { style: `position:absolute;left:20px;top:${40 + i * 44}px;color:#fff;font-weight:700;font-size:24px` }, t)));
    const box = h('input', { 'aria-label': 'Title', placeholder: 'Title text', style: 'width:220px' });
    body.append(h('div', { style: 'display:flex;flex:1' }, h('div', { class: 'col' }, video, h('div', { class: 'row' }, btn(R.playing ? 'Pause' : 'Play', () => { R.playing = !R.playing; if (R.playing) R.plays++; Sim.log('play', { on: R.playing }); again(); }), h('span', { class: 'muted' }, R.playing ? 'Playing' : 'Paused, 0:12'))),
      h('div', { class: 'col grow', style: 'padding:16px;gap:10px' }, h('b', {}, 'Titles'), box, btn('Add title', () => { if (!box.value.trim()) return; R.texts.push(box.value.trim()); Sim.log('title', {}); again(); }), h('b', {}, 'Music'), btn('Choose a track', () => {}))));
  } },
  'Adobe Premiere Pro': { name: 'Adobe Premiere Pro', rect: [80, 40, 1040, 660], title: () => 'holiday-cut.prproj' + (state.premiere.edited ? ' (edited)' : ''),
    save() { state.premiere.saves++; state.premiere.edited = false; Sim.log('save', { app: 'premiere' }); refresh('Adobe Premiere Pro'); },
    ask() { if (!state.premiere.edited) return closeWin('Adobe Premiere Pro'); if (!state.dialog) dialog('Adobe Premiere Pro', 'Save changes to "holiday-cut.prproj" before closing?', 'Your changes will be lost if you do not save them.', [['Don\'t Save', () => closeWin('Adobe Premiere Pro')], ['Cancel'], ['Save', () => { this.save(); closeWin('Adobe Premiere Pro'); }, true]]); },
    key(e, cmd, key) { if (cmd && key === 's') { this.save(); return true; } if (cmd && (key === 'q' || key === 'w')) { this.ask(); return true; } return false; },
    render(body) { const pic = thumb('premiere', 'Programme monitor'); pic.style.cssText += 'width:620px;height:350px;margin:14px auto'; body.append(h('div', { class: 'row tool' }, btn('Import', () => {}), btn('Export', () => {}), btn('Save', () => this.save())), pic, h('div', { style: 'margin:0 14px;background:#e8eef6;padding:10px' }, 'V1  beach.mov  sunset.mov  dinner.mov')); } },
};
Sim.setups.unshift(s => {
  (s.more || []).forEach(n => defineApp(MORE[n]));
  const premiere = Sim.apps['Adobe Premiere Pro'];
  if (premiere) document.addEventListener('click', e => { if (e.target.closest('[data-app="Adobe Premiere Pro"] .x')) { e.stopPropagation(); premiere.ask(); } }, true);
});
