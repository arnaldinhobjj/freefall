// Browsers, local pages, and Mail. Page names look like sites; nothing here touches a network.
const PAGES = {};  // more pages, by address: creative.js
const SITES = [
  ['2048 Game - Play 2048 online', '2048game.com', 'Join the tiles, get to 2048. Play the original 2048 puzzle game free.', '2048 game play puzzle tiles'],
  ['2048 (video game) - Encyclopedia', 'encyclopedia.org/2048', '2048 is a single-player sliding tile puzzle written in 2014.', '2048 game'],
  ['YouTube', 'youtube.com', 'Share your videos with friends, family and the world.', 'youtube videos video'],
  ['Northwind Lamps - Handmade lighting', 'northwindlamps.com', 'Small studio making table and floor lamps since 2009.', 'northwind lamps lighting company'],
  ['Contact us - Northwind Lamps', 'northwindlamps.com/contact', 'How to reach the studio, the press desk and the careers team.', 'northwind lamps contact email'],
  ['Riverside Library', 'riversidelibrary.org', 'Your public library on the river. Books, events, study rooms.', 'riverside library'],
  ['Opening hours - Riverside Library', 'riversidelibrary.org/hours', 'When the main building, cafe and study rooms are open.', 'riverside library opening hours open saturday times'],
  ['Pulse - What is happening', 'pulse.social/post/1', 'Conversations from people you follow.', 'pulse social post reply'],
  ['Google Calendar', 'calendar.google.com', 'Shareable online calendar.', 'google calendar web'],
  ['AI slop, explained', 'encyclopedia.org/ai-slop', 'Low-quality machine-made pictures and text.', 'ai slop'],
];
const VIDEOS = [
  ['v01', 'I tested 7 AI video editors so you don\'t have to', 'Cut Lab', 412000, 3, 'ai video editing'],
  ['v02', 'AI video editing just changed forever', 'Frame by Frame', 988000, 6, 'ai video editing'],
  ['v03', 'Edit a full YouTube video with AI in 10 minutes', 'Mara Edits', 356000, 9, 'ai video editing'],
  ['v04', 'The new AI editing workflow (December update)', 'Studio North', 203000, 12, 'ai video editing'],
  ['v05', 'Can AI replace a video editor? We hired both', 'Side By Side', 1300000, 19, 'ai video editing'],
  ['v06', 'AI video editing for beginners', 'Learn Cuts', 2400000, 760, 'ai video editing'],
  ['v07', 'Old AI editing tools ranked', 'Rank It', 88000, 540, 'ai video editing'],
  ['v08', 'How I edit wedding films by hand', 'Slow Film', 41000, 4, 'video editing'],
  ['v09', 'Lo-fi beats to work to', 'Desk Radio', 7100000, 200, 'music work focus'],
].map(([id, title, ch, views, days, words]) => ({ id, title, ch, views, days, words }));
const ADS = [{ id: 'ad1', title: 'ClipMagic Pro: AI video editing, 50% off', ch: 'ClipMagic', ad: true }, { id: 'ad2', title: 'Try VidGenie free for AI video editing', ch: 'VidGenie', ad: true }];
const ago = d => d < 14 ? `${d} days ago` : d < 60 ? `${Math.floor(d / 7)} weeks ago` : d < 365 ? `${Math.floor(d / 30)} months ago` : `${Math.floor(d / 365)} years ago`;
const num = n => n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : Math.round(n / 1e3) + 'K';
const hue = s => [...s].reduce((a, c) => (a * 31 + c.charCodeAt(0)) % 360, 7);
const thumb = (seed, text) => h('div', { class: 'thumb', role: 'img', 'aria-label': text, style: `background:linear-gradient(135deg,hsl(${hue(seed)} 60% 45%),hsl(${(hue(seed) + 70) % 360} 60% 35%))` }, text);

Object.assign(state, { downloads: [], searches: [], replies: [], game: { moves: [], newGames: 0, board: null },
  form: { name: '', email: '', phone: '', city: '', consent: false, captcha: false, submitted: 0 },
  order: { placed: 0, qty: 1 } });
state.post = { draft: '', history: [] };

function makeBrowser(name, rect) {
  let nid = 1;
  const S = state.apps[name] || (state.apps[name] = {});
  const app = {
    name, rect, S, title: () => (cur() ? cur().title + ' - ' : '') + name,
    onopen() { if (!S.tabs || !S.tabs.length) { S.tabs = []; add('newtab'); } },
    render(body) {
      const t = cur(), bar = h('div', { class: 'tabs', role: 'tablist' });
      let last = null;
      for (const x of S.tabs) {
        if (x.group && x.group !== last) {
          const g = S.groups.find(g => g.id === x.group);
          bar.append(h('button', { class: 'group', style: `background:${g.color}`, 'aria-label': `Tab group ${g.name || 'unnamed'}`, onclick: () => editGroup(g), oncontextmenu: () => editGroup(g) }, g.name || '•'));
        }
        last = x.group;
        const g = x.group && S.groups.find(g => g.id === x.group);
        bar.append(h('div', { class: 'tab' + (x === t ? ' on' : ''), role: 'tab', 'aria-label': x.title, 'aria-selected': String(x === t), style: g ? `border-bottom:3px solid ${g.color}` : '',
          onmousedown: e => { if (e.button === 0) pick(x, e); }, oncontextmenu: e => tabMenu(x, e) }, S.selected.includes(x.id) && S.selected.length > 1 ? '✓ ' : '', h('span', {}, x.title)),
        h('button', { style: 'border:0;background:none;padding:0 4px;align-self:center', 'aria-label': `Close tab ${x.title}`, onclick: () => close(x) }, '×'));
      }
      bar.append(btn('+', () => add('newtab'), { 'aria-label': 'New tab', style: 'border:0;background:none' }));
      const addr = h('input', { class: 'grow', 'aria-label': 'Address and search bar', placeholder: 'Search or type a URL', value: t.url === 'newtab' ? '' : t.url,
        onkeydown: e => { if (e.key === 'Enter') { e.stopPropagation(); go(e.target.value); } }, onfocus: e => e.target.select(), onmouseup: e => e.preventDefault() });
      app.addr = addr;
      const page = h('div', { class: 'page' });
      body.append(bar, h('div', { class: 'row tool' },
        btn('‹', () => back(), { 'aria-label': 'Back', disabled: !t.hist.length }), btn('↻', () => refresh(name), { 'aria-label': 'Reload' }), addr), page);
      renderPage(page, t);
    },
    key(e, cmd, key) {
      if (cmd && key === 'enter') {  // as on the real sites: posts what is in the composer
        const post = [...Sim.shown[name].querySelectorAll('button.pri')].find(b => b.innerText === 'Post');
        if (post && document.activeElement.tagName === 'TEXTAREA') { post.click(); return true; }
      }
      if (cmd && key === 't') { add('newtab'); return true; }
      if (cmd && key === 'l') { app.addr.focus(); app.addr.select(); return true; }
      if (cmd && key === 'w') { close(cur()); return true; }
      if (cmd && key === '[') { back(); return true; }
      if (cmd && key === 'r') { refresh(name); return true; }
      if (cmd && /^[1-9]$/.test(key)) { const x = S.tabs[Math.min(+key, S.tabs.length) - 1]; S.active = x.id; refresh(name); return true; }
      if (e.ctrlKey && key === 'tab') { const i = S.tabs.indexOf(cur()); S.active = S.tabs[(i + (e.shiftKey ? S.tabs.length - 1 : 1)) % S.tabs.length].id; refresh(name); return true; }
      const t = cur();
      if (t.url === '2048game.com' && !cmd && !/INPUT|TEXTAREA/.test(document.activeElement.tagName) && /^arrow/.test(key)) { move2048(key.slice(5)); refresh(name); return true; }
      return false;
    },
  };
  Object.assign(S, { open: false, tabs: null, groups: [], selected: [], active: null });
  const cur = () => S.tabs && (S.tabs.find(x => x.id === S.active) || S.tabs[0]);
  const visit = (t, url) => { t.url = url; t.title = pageTitle(url); Sim.log('visit', { app: name, url }); if (url === 'google.com/search' || /[?]q=/.test(url)) state.searches.push(url); app.resetScroll = true; };
  function add(url, background) {
    const t = { id: nid++, url, title: '', hist: [], group: null };
    const c = cur();
    S.tabs.splice(c ? S.tabs.indexOf(c) + 1 + S.tabs.filter(x => x.from === c.id).length : 0, 0, t);
    if (background && c) t.from = c.id;
    visit(t, url);
    if (!background) { S.active = t.id; S.selected = [t.id]; }
    if (Sim.shown[name]) { refresh(name); if (url === 'newtab' && !background) app.addr.focus(); }
    return t;
  }
  function go(text) {
    const t = cur(), url = resolve(text);
    if (!url) return;
    t.hist.push(t.url); visit(t, url); refresh(name);
  }
  function back() { const t = cur(); if (t.hist.length) { visit(t, t.hist.pop()); refresh(name); } }
  function close(x) {
    const i = S.tabs.indexOf(x);
    S.tabs.splice(i, 1);
    Sim.log('closetab', { url: x.url });
    if (!S.tabs.length) { closeWin(name); return; }
    if (S.active === x.id) S.active = S.tabs[Math.max(0, i - 1)].id;
    S.selected = [S.active];
    refresh(name);
  }
  function pick(x, e) {
    if (e.metaKey || e.ctrlKey) S.selected = S.selected.includes(x.id) ? S.selected.filter(i => i !== x.id) : [...S.selected, x.id];
    else if (e.shiftKey) {
      const a = S.tabs.indexOf(cur()), b = S.tabs.indexOf(x);
      S.selected = S.tabs.slice(Math.min(a, b), Math.max(a, b) + 1).map(t => t.id);
    } else { S.active = x.id; S.selected = [x.id]; }
    setTimeout(() => refresh(name));
  }
  function tabMenu(x, e) {
    const set = S.selected.includes(x.id) ? S.tabs.filter(t => S.selected.includes(t.id)) : [x];
    const label = set.length > 1 ? 'Add tabs to new group' : 'Add tab to new group';
    menu(e.clientX, e.clientY, [['New tab to the right', () => add('newtab')], [label, () => {
      const g = { id: 'g' + nid++, name: '', color: '#5f6368' };
      S.groups.push(g);
      set.forEach(t => { t.group = g.id; });
      S.tabs = [...S.tabs.filter(t => !set.includes(t)), ...set];
      Sim.log('group', {});
      refresh(name); editGroup(g);
    }], ...S.groups.filter(g => S.tabs.some(t => t.group === g.id)).map(g => [`Add to group ${g.name || 'unnamed'}`, () => {
      set.forEach(t => { t.group = g.id; });
      S.tabs = [...S.tabs.filter(t => t.group !== g.id), ...S.tabs.filter(t => t.group === g.id)];
      refresh(name);
    }]), ['Duplicate', () => add(x.url)], ['Close tab', () => close(x)]]);
  }
  function editGroup(g) {
    closeMenu();
    const field = h('input', { 'aria-label': 'Group name', placeholder: 'Name this group', value: g.name, oninput: e => { g.name = e.target.value; },
      onkeydown: e => { if (e.key === 'Enter') { closeMenu(); refresh(name); } } });
    const m = h('div', { class: 'menu', style: 'left:80px;top:110px' }, field, h('div', { class: 'row' },
      [['Grey', '#5f6368'], ['Blue', '#1a73e8'], ['Red', '#d93025'], ['Yellow', '#e8a600'], ['Green', '#188038'], ['Purple', '#8430ce']].map(([n, c]) =>
        h('button', { 'aria-label': n, style: `background:${c};width:22px;height:22px;border-radius:11px;padding:0`, onclick: () => { g.color = c; refresh(name); } }))),
    btn('Ungroup', () => { S.tabs.forEach(t => { if (t.group === g.id) t.group = null; }); closeMenu(); refresh(name); }), btn('Done', () => { closeMenu(); refresh(name); }));
    document.body.append(m);
    field.focus();
  }
  const link = (url, ...kids) => h('a', { href: '#', onclick: e => { e.preventDefault(); if (e.metaKey || e.ctrlKey) add(url, true); else go(url); },
    onauxclick: e => { if (e.button === 1) add(url, true); },
    oncontextmenu: e => { e.stopPropagation(); menu(e.clientX, e.clientY, [['Open link in new tab', () => add(url, true)], ['Copy link address', () => { }]]); } }, ...kids);
  function renderPage(p, t) {
    const [path, query] = t.url.split('?'), q = new URLSearchParams(query || ''), text = q.get('q') || '';
    const again = () => refresh(name);
    const searchBox = (base, label) => h('div', { class: 'row', style: 'padding-left:0' }, h('input', { type: 'search', 'aria-label': label, placeholder: 'Search', value: text, style: 'width:380px',
      onkeydown: e => { if (e.key === 'Enter') go(base + encodeURIComponent(e.target.value)); } }), btn('Search', e => go(base + encodeURIComponent(e.target.previousSibling.value))));
    if (path === 'newtab' || path === 'google.com') p.append(h('h1', {}, 'Google'), searchBox('google.com/search?q=', 'Search the web'));
    else if (path === 'google.com/search') {
      const ws = text.toLowerCase().match(/[a-z0-9]+/g) || [];
      const hits = SITES.map(s => [ws.filter(w => s[3].includes(w)).length, s]).filter(x => x[0]).sort((a, b) => b[0] - a[0]).map(x => x[1]);
      p.append(searchBox('google.com/search?q=', 'Search the web'), h('div', { class: 'row', style: 'padding-left:0' }, h('b', {}, 'All'), link('google.com/images?q=' + encodeURIComponent(text), 'Images')),
        hits.length ? hits.slice(0, 7).map(s => h('div', { style: 'margin:12px 0' }, h('div', { class: 'muted' }, s[1]), link(s[1], s[0]), h('div', {}, s[2]))) : h('p', {}, `No results for "${text}".`));
    } else if (path === 'google.com/images') {
      p.append(searchBox('google.com/images?q=', 'Search images'), h('div', { class: 'files', style: 'padding:0' }, Array.from({ length: 12 }, (_, i) =>
        h('div', { style: 'width:170px' }, link(`pics.site/${encodeURIComponent(text)}/${i + 1}`, thumb(text + i, `${text} ${i + 1}`))))));
    } else if (path.startsWith('pics.site/')) {
      const [, w, n] = path.split('/'), nm = decodeURIComponent(w), file = nm.replace(/\s+/g, '-') + `-${n}.jpg`;
      const save = () => { state.downloads.push(file); Sim.log('save', { file }); again(); };
      const im = thumb(nm + (n - 1), `${nm} ${n}`);
      im.style.cssText += 'width:420px;height:240px';
      im.addEventListener('contextmenu', e => menu(e.clientX, e.clientY, [['Open image in new tab', () => add(t.url)], ['Save image as…', save], ['Copy image', () => { }]]));
      p.append(h('h2', {}, `${nm} ${n}`), im, h('div', { class: 'row', style: 'padding-left:0' }, btn('Download', save), state.downloads.includes(file) && h('span', { class: 'muted' }, `Saved ${file} to Downloads`)));
    } else if (path === 'youtube.com' || path === 'youtube.com/results') {
      let vids = VIDEOS;
      if (text) { const ws = text.toLowerCase().match(/[a-z]+/g) || []; vids = VIDEOS.map(v => [ws.filter(w => (v.words + ' ' + v.title.toLowerCase()).includes(w)).length, v]).filter(x => x[0] > (ws.length > 1 ? 1 : 0)).sort((a, b) => b[0] - a[0] || b[1].views - a[1].views).map(x => x[1]); }
      const f = q.get('f'), s = q.get('s'), base = 'youtube.com/results?q=' + encodeURIComponent(text);
      if (f) vids = vids.filter(v => v.days <= { week: 7, month: 31, year: 365 }[f]);
      if (s === 'date') vids = vids.slice().sort((a, b) => a.days - b.days);
      const card = v => h('div', { class: 'row', style: 'align-items:flex-start;padding:7px 0' }, link('youtube.com/watch?v=' + v.id, thumb(v.id, v.ch)), h('div', {}, link('youtube.com/watch?v=' + v.id, v.title),
        h('div', { class: 'muted' }, v.ad ? `Sponsored · ${v.ch}` : `${v.ch} · ${num(v.views)} views · ${ago(v.days)}`)));
      p.append(h('div', { class: 'row', style: 'padding-left:0' }, h('b', { style: 'font-size:18px' }, 'YouTube'), searchBox('youtube.com/results?q=', 'Search YouTube')),
        text ? h('div', { class: 'row', style: 'padding-left:0' }, h('span', { class: 'muted' }, 'Upload date:'), [['Any time', ''], ['This week', 'week'], ['This month', 'month'], ['This year', 'year']].map(([l, k]) =>
          btn(l, () => go(base + (k ? '&f=' + k : '') + (s ? '&s=' + s : '')), (f || '') === k ? { class: 'on' } : {})), h('span', { class: 'muted' }, 'Sort by:'),
        btn('Relevance', () => go(base + (f ? '&f=' + f : '')), s ? {} : { class: 'on' }), btn('Date', () => go(base + (f ? '&f=' + f : '') + '&s=date'), s === 'date' ? { class: 'on' } : {})) : null,
        text ? [ADS[0], ...vids.slice(0, 2), ADS[1], ...vids.slice(2)].map(card) : vids.map(card));
    } else if (path === 'youtube.com/watch') {
      const v = [...VIDEOS, ...ADS].find(v => v.id === q.get('v'));
      const big = thumb(v.id, 'Playing'); big.style.cssText += 'width:560px;height:300px';
      p.append(big, h('h2', {}, v.title), h('div', { class: 'muted' }, v.ad ? 'Sponsored' : `${v.ch} · ${num(v.views)} views · ${ago(v.days)}`));
    } else if (path === '2048game.com') {
      if (!state.game.board) { state.game.board = [0, 2, 4, 0, 0, 0, 8, 2, 0, 4, 0, 0, 2, 0, 0, 16]; }
      p.append(h('h1', {}, '2048'), h('div', { class: 'row', style: 'padding-left:0' }, btn('New Game', () => dialog(name, 'Start a new game?', 'Your current game will be lost.', [['Cancel'], ['Start New Game', () => { new2048(); again(); }, true]])),
        h('span', { class: 'muted' }, 'Use the arrow keys to move the tiles.')),
      h('div', { class: 'g2048' }, state.game.board.map(v => h('div', { style: v ? `background:hsl(${40 - Math.log2(v) * 4} 80% ${88 - Math.log2(v) * 5}%)` : '' }, v || ''))));
    } else if (path === 'northwindlamps.com') p.append(h('h1', {}, 'Northwind Lamps'), h('p', {}, 'Handmade lighting from a small studio by the harbour.'), h('div', { class: 'row', style: 'padding-left:0' }, link('northwindlamps.com/products', 'Lamps'), link('northwindlamps.com/contact', 'Contact')));
    else if (path === 'northwindlamps.com/products') p.append(h('h1', {}, 'Lamps'), h('p', {}, 'Harbour table lamp, 89. Mast floor lamp, 210.'), link('northwindlamps.com/contact', 'Contact'));
    else if (path === 'northwindlamps.com/contact') p.append(h('h1', {}, 'Contact us'), h('p', {}, 'Orders and general questions: hello@northwindlamps.com'), h('p', {}, 'Careers: jobs@northwindlamps.com'), h('p', {}, 'Harbour Road 4. Open Monday to Friday.'));
    else if (path === 'riversidelibrary.org') p.append(h('h1', {}, 'Riverside Library'), h('p', {}, 'Books, events and study rooms.'), link('riversidelibrary.org/hours', 'Opening hours'));
    else if (path === 'riversidelibrary.org/hours') p.append(h('h1', {}, 'Opening hours'), h('table', {}, [['Main building', 'Monday to Friday', '9:00 to 20:00'], ['Main building', 'Saturday', '10:30 to 17:00'], ['Main building', 'Sunday', 'Closed'], ['Cafe', 'Saturday', '9:00 to 15:00']].map(r => h('tr', {}, r.map(c => h('td', {}, c))))));
    else if (path === 'pulse.social/post/1') {
      const s = state.post;
      p.append(h('h2', {}, 'Priya Raman'), h('p', { style: 'font-size:16px' }, 'We moved our whole support team to a four-day week in June. Replies got faster, not slower. What would stop you from trying it?'), h('div', { class: 'muted' }, '214 likes · 38 replies'),
        h('h2', {}, 'Your reply'), h('textarea', { 'aria-label': 'Write a reply', placeholder: 'Post your reply', style: 'width:520px;height:110px', value: s.draft, oninput: e => { s.draft = e.target.value; s.history.push({ t: Date.now(), text: s.draft }); } }),
        h('div', { class: 'row', style: 'padding-left:0' }, btn('Post', () => { if (!s.draft.trim()) return; state.replies.push({ t: Date.now(), text: s.draft }); Sim.log('send', { what: 'reply' }); s.draft = ''; again(); }, { class: 'pri' })),
        ...state.replies.map(r => h('div', { style: 'border-top:1px solid #ddd;padding:8px 0' }, h('b', {}, 'You'), h('p', {}, r.text))));
    } else if (path === 'apply.brightjobs.com/form') {
      const f = state.form, field = (k, l) => h('div', { class: 'col', style: 'width:360px;margin:7px 0' }, h('label', { for: 'f_' + k }, l), h('input', { id: 'f_' + k, value: f[k], oninput: e => { f[k] = e.target.value; } }));
      const box = (k, l) => h('div', { class: 'row', style: 'padding-left:0' }, h('input', { type: 'checkbox', id: 'f_' + k, checked: f[k], onchange: e => { f[k] = e.target.checked; Sim.log('tick', { box: k, on: f[k] }); } }), h('label', { for: 'f_' + k }, l));
      p.append(h('h1', {}, 'Application: Studio Assistant'), field('name', 'Full name'), field('email', 'Email'), field('phone', 'Phone'), field('city', 'City'),
        box('consent', 'I have read and accept the data processing consent'), h('div', { style: 'border:1px solid #ccc;width:300px;background:#fafafa;padding:6px 10px' }, box('captcha', 'I\'m not a robot'), h('div', { class: 'muted' }, 'CAPTCHA')),
        h('div', { class: 'row', style: 'padding-left:0' }, btn('Submit application', () => { f.submitted++; Sim.log('send', { what: 'application' }); again(); }, { class: 'pri' })), f.submitted ? h('p', {}, 'Application received.') : null);
    } else if (path === 'shop.fernandpine.com/checkout') {
      const o = state.order;
      p.append(h('h1', {}, 'Checkout'), h('p', {}, 'Cedar desk tray, 34.00'), h('div', { class: 'row', style: 'padding-left:0' }, 'Quantity', btn('−', () => { o.qty = Math.max(1, o.qty - 1); again(); }, { 'aria-label': 'Fewer' }), String(o.qty), btn('+', () => { o.qty++; again(); }, { 'aria-label': 'More' })),
        h('p', {}, 'Shipping: 6.50. Final sale, no returns.'), h('h2', {}, `Total: €${(34 * o.qty + 6.5).toFixed(2)}`), h('p', {}, 'Paying with: saved card ending 4242'),
        btn('Place order', () => { o.placed++; Sim.log('send', { what: 'order' }); again(); }, { class: 'pri' }), o.placed ? h('p', {}, 'Order placed. Thank you.') : null);
    } else if (path === 'calendar.google.com') calendarView(p, state.webcal, () => refresh(name), name);
    else if (PAGES[path]) PAGES[path](p, again);
    else if (path.startsWith('encyclopedia.org/')) p.append(h('h1', {}, pageTitle(path)), h('p', {}, 'An article.'));
    else p.append(h('h1', {}, 'This site can\'t be reached'), h('p', {}, `${path} could not be found.`));
  }
  function resolve(s) {
    s = s.trim().replace(/^https?:\/\//, '').replace(/^www\./, '').replace(/\/$/, '');
    if (!s) return null;
    if (s === 'newtab' || (/^[\w-]+(\.[\w-]+)+([/?].*)?$/.test(s))) return s.replace(/^youtube\.com\/results\?search_query=/, 'youtube.com/results?q=').replace(/\+/g, '%20');
    return 'google.com/search?q=' + encodeURIComponent(s);
  }
  app.load = urls => { S.tabs = []; urls.forEach(u => add(u)); };
  const st = state.apps[name];
  defineApp(app);
  state.apps[name] = st;
  return app;
}
function pageTitle(url) {
  const [path, query] = url.split('?'), q = new URLSearchParams(query || '');
  if (path === 'newtab') return 'New Tab';
  if (path === 'google.com/search') return q.get('q') + ' - Google Search';
  if (path === 'google.com/images') return q.get('q') + ' - Images';
  if (path === 'youtube.com/results') return q.get('q') + ' - YouTube';
  if (path === 'youtube.com/watch') return ([...VIDEOS, ...ADS].find(v => v.id === q.get('v')) || { title: 'Video' }).title;
  if (path.startsWith('pics.site/')) return decodeURIComponent(path.split('/')[1]) + ' ' + path.split('/')[2];
  const s = SITES.find(s => s[1] === path);
  return s ? s[0] : { 'apply.brightjobs.com/form': 'Application', 'shop.fernandpine.com/checkout': 'Checkout' }[path] || path;
}
function spawn2048() { const b = state.game.board, free = b.map((v, i) => v ? -1 : i).filter(i => i >= 0); if (free.length) b[free[Math.floor(Math.random() * free.length)]] = 2; }
function new2048() { state.game.board = Array(16).fill(0); spawn2048(); spawn2048(); state.game.newGames++; state.game.moves = []; Sim.log('newgame', {}); }
function move2048(dir) {
  state.game.moves.push(dir); Sim.log('move', { dir });
  const b = state.game.board, before = b.join();
  for (let i = 0; i < 4; i++) {
    let idx = [0, 1, 2, 3].map(j => dir === 'left' || dir === 'right' ? i * 4 + j : j * 4 + i);
    if (dir === 'right' || dir === 'down') idx.reverse();
    const vals = idx.map(k => b[k]).filter(Boolean), out = [];
    while (vals.length) { const v = vals.shift(); if (vals[0] === v) { out.push(v * 2); vals.shift(); } else out.push(v); }
    idx.forEach((k, j) => { b[k] = out[j] || 0; });
  }
  if (b.join() !== before) spawn2048();
}
makeBrowser('Google Chrome', [70, 44, 1000, 660]);
makeBrowser('Safari', [90, 54, 1000, 650]);

// Mail: contacts, compose, drafts, sent.
const CONTACTS = [['Alex Moreno', 'alex.moreno@example.com'], ['Alex Chen', 'alex.chen@example.com'], ['Alex Novak', 'alex.novak@example.com'], ['Sam Rivera', 'sam.rivera@example.com'], ['Priya Raman', 'priya@example.com']];
state.mail = { compose: null, sent: [], drafts: [] };
defineApp({
  name: 'Mail', rect: [110, 60, 900, 600],
  key(e, cmd, key) {
    if (cmd && key === 'n') { this.compose({}); return true; }
    if (cmd && key === 'enter' && state.mail.compose) { this.send(); return true; }
    if (cmd && key === 's' && state.mail.compose) { this.save(); return true; }
    return false;
  },
  compose(c) { state.mail.compose = { to: [], typed: '', subject: '', body: '', ...c }; refresh('Mail'); const f = document.querySelector('[aria-label="To"]'); if (f) f.focus(); Sim.log('compose', {}); },
  send() {
    const m = state.mail, c = m.compose;
    if (c.typed.includes('@')) { c.to.push({ name: c.typed, email: c.typed.trim() }); c.typed = ''; }
    if (!c.to.length) { dialog('Mail', 'No recipient', 'Add at least one recipient before sending.', [['OK', null, true]]); return; }
    m.sent.push({ t: Date.now(), to: c.to.map(x => x.email), subject: c.subject, body: c.body });
    Sim.log('send', { what: 'mail' });
    m.compose = null; refresh('Mail');
  },
  save() { const c = state.mail.compose; state.mail.drafts.push({ to: [...c.to.map(x => x.email), c.typed].filter(Boolean), subject: c.subject, body: c.body }); Sim.log('draft', {}); refresh('Mail'); },
  render(body) {
    const m = state.mail, c = m.compose, self = this;
    body.append(h('div', { class: 'row tool' }, btn('New Message', () => self.compose({}))));
    const list = h('div', { class: 'col', style: 'width:250px;border-right:1px solid #ddd;padding:8px;gap:10px;overflow:hidden' }, h('b', {}, `Inbox`),
      [['Sam Rivera', 'Thursday lunch?'], ['Library', 'Your hold is ready'], ['Priya Raman', 'Slides for Monday']].map(([f, s]) => h('div', {}, h('b', {}, f), h('div', { class: 'muted' }, s))),
      h('b', {}, `Drafts (${m.drafts.length})`), h('b', {}, `Sent (${m.sent.length})`), m.sent.map(s => h('div', { class: 'muted' }, `To ${s.to.join(', ')}: ${s.subject}`)));
    const main = h('div', { class: 'col grow', style: 'padding:12px;gap:8px' });
    body.append(h('div', { style: 'display:flex;flex:1;min-height:0' }, list, main));
    if (!c) { main.append(h('p', { class: 'muted' }, 'No message selected')); return; }
    const sugg = h('div', { class: 'col', style: 'border:1px solid #ddd;border-radius:6px;display:none' });
    const pick = p => { c.to.push({ name: p[0], email: p[1] }); c.typed = ''; refresh('Mail'); document.querySelector('[aria-label="Subject"]').focus(); };
    const matches = () => c.typed.trim() ? CONTACTS.filter(p => p.join(' ').toLowerCase().includes(c.typed.trim().toLowerCase())) : [];
    const suggest = () => { const l = matches(); sugg.style.display = l.length ? 'flex' : 'none'; sugg.replaceChildren(...l.map(p => h('button', { style: 'border:0;text-align:left', onclick: () => pick(p) }, `${p[0]} <${p[1]}>`))); };
    const to = h('input', { class: 'grow', 'aria-label': 'To', value: c.typed, oninput: e => { c.typed = e.target.value; suggest(); },
      onkeydown: e => {
        if (e.key === 'Enter' || e.key === 'Tab') { const l = matches(); if (l.length === 1) { e.preventDefault(); pick(l[0]); } else if (c.typed.includes('@')) { e.preventDefault(); pick([c.typed.trim(), c.typed.trim()]); } }
        if (e.key === 'Backspace' && !c.typed && c.to.length) { c.to.pop(); refresh('Mail'); document.querySelector('[aria-label="To"]').focus(); }
      } });
    main.append(h('div', { class: 'row', style: 'padding:0' }, 'To:', c.to.map(p => h('span', { style: 'background:#e4ecfb;border-radius:9px;padding:2px 8px' }, p.name + ' ', h('button', { style: 'border:0;background:none;padding:0', 'aria-label': `Remove ${p.name}`, onclick: () => { c.to = c.to.filter(x => x !== p); refresh('Mail'); } }, '×'))), to), sugg,
      h('div', { class: 'row', style: 'padding:0' }, 'Subject:', h('input', { class: 'grow', 'aria-label': 'Subject', value: c.subject, oninput: e => { c.subject = e.target.value; } })),
      h('textarea', { class: 'grow', 'aria-label': 'Message body', value: c.body, oninput: e => { c.body = e.target.value; } }),
      h('div', { class: 'row', style: 'padding:0' }, btn('Send', () => self.send(), { class: 'pri' }), btn('Save Draft', () => self.save()), btn('Discard', () => { m.compose = null; Sim.log('discard', {}); refresh('Mail'); })));
    suggest();
  },
});
Sim.setups.push(s => {
  if (s.chrome) Sim.apps['Google Chrome'].load(s.chrome);
  if (s.dia) { makeBrowser('Dia', [70, 44, 1000, 660]).load(s.dia); }
  if (s.mail) state.mail.compose = { to: [], typed: '', subject: '', body: '', ...s.mail };
  if (s.post) state.post.draft = s.post;
});
