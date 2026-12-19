/* MuseHub front-end — no build step, no framework. */
(() => {
  'use strict';

  const $ = (sel) => document.querySelector(sel);
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  };

  const state = {
    me: null,
    bots: [],
    rooms: [],
    room: null,
    messages: [],
    typing: new Map(),      // roomId -> Map(botId -> name)
    sse: null,
    sseOpen: false,
    pollTimer: null,
    mention: { open: false, items: [], index: 0, start: 0 },
    discussPrev: new Map(), // roomId -> auto_mode before the discuss toggle was switched on
    settingsOpen: false,
    modalCleanup: null,
    pending: [],            // attachments waiting to be sent
    maxUploadBytes: 25 * 1024 * 1024,
    desktop: false,         // Windows exe: settings shows the LAN switch
    lan: null,              // last /api/desktop/lan answer
  };

  const KIND_LABEL = { muse: 'Muse', openai: 'OpenAI 相容', gemini: 'Gemini', demo: '測試' };
  const AUTO_LABEL = { none: '不自動回', default: '指定預設成員回', all: '全員輪流回', discuss: '自動討論（全員 2 輪）' };
  const STATUS_LABEL = {
    ok: '正常', error: '錯誤', auth: '需要重新登入', unknown: '未測試',
    unconfigured: '未設定', unavailable: '暫時無法使用', timeout: '逾時', gateway: '通道錯誤',
  };
  const IMAGE_KINDS = new Set(['image']);
  const VIDEO_KINDS = new Set(['video']);
  const AUDIO_KINDS = new Set(['audio']);

  /* ---------------- API ---------------- */
  async function api(path, { method = 'GET', body, silent = false, sessionExpiry = true } = {}) {
    const headers = { 'X-MuseHub': '1' };
    let payload;
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      payload = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(path, { method, headers, body: payload, credentials: 'same-origin' });
    } catch (err) {
      if (!silent) toast('連線失敗，請確認網路。');
      throw err;
    }
    if (res.status === 401 && sessionExpiry) {
      showLogin();
      const err = new Error('需要登入');
      err.status = 401;
      throw err;
    }
    let data = null;
    const text = await res.text();
    if (text) { try { data = JSON.parse(text); } catch (_) { data = { detail: text }; } }
    if (!res.ok) {
      const err = new Error((data && (data.detail || data.message)) || `HTTP ${res.status}`);
      err.status = res.status;
      err.data = data;
      if (!silent) toast(err.message);
      throw err;
    }
    return data;
  }

  async function uploadAttachment(file) {
    const form = new FormData();
    form.append('file', file, file.name || 'file');
    let res;
    try {
      res = await fetch('/api/uploads', {
        method: 'POST', headers: { 'X-MuseHub': '1' }, body: form, credentials: 'same-origin',
      });
    } catch (err) {
      throw new Error('連線失敗，請確認網路。');
    }
    if (res.status === 401) { showLogin(); throw new Error('需要登入'); }
    const text = await res.text();
    let data = null;
    if (text) { try { data = JSON.parse(text); } catch (_) { data = { detail: text }; } }
    if (!res.ok) throw new Error((data && data.detail) || `上傳失敗（HTTP ${res.status}）`);
    return data.attachment;
  }

  function toast(message, ms = 2800) {
    const node = $('#toast');
    node.textContent = message;
    node.classList.remove('hidden');
    clearTimeout(toast._t);
    toast._t = setTimeout(() => node.classList.add('hidden'), ms);
  }

  /* ---------------- login ---------------- */
  // 未設定登入密碼時伺服器直接放行，登入頁根本不會出現；有設密碼的部署
  // （例如有設密碼的線上部署）才會走到這裡。
  function showLogin() {
    $('#app').classList.add('hidden');
    $('#settings-screen').classList.add('hidden');
    $('#password-screen').classList.add('hidden');
    $('#login-screen').classList.remove('hidden');
    setTimeout(() => $('#login-password').focus(), 50);
  }

  async function boot() {
    try {
      state.me = await api('/api/me', { silent: true });
    } catch (err) {
      showLogin();
      return;
    }
    try {
      await enterApp();
    } catch (err) {
      console.error('enterApp failed', err);
      toast('介面載入失敗：' + (err && err.message ? err.message : err), 5000);
    }
  }

  $('#login-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const btn = $('#login-btn');
    const pwd = $('#login-password').value;
    $('#login-error').textContent = '';
    btn.disabled = true;
    try {
      await api('/api/login', { method: 'POST', body: { password: pwd }, silent: true });
      $('#login-password').value = '';
      state.me = await api('/api/me', { silent: true });
      await enterApp();
    } catch (err) {
      $('#login-error').textContent = err.message || '登入失敗';
    } finally {
      btn.disabled = false;
    }
  });

  async function enterApp() {
    if (state.me && state.me.max_upload_bytes) state.maxUploadBytes = state.me.max_upload_bytes;
    state.desktop = !!(state.me && state.me.desktop);
    $('#login-screen').classList.add('hidden');
    $('#app').classList.remove('hidden');
    await refreshBots();
    await refreshRooms();
    connectSSE();
    renderStatus();
    renderRoomList();
    const hashRoom = decodeURIComponent(location.hash.replace('#room-', ''));
    if (hashRoom && state.rooms.some((r) => r.id === hashRoom)) openRoom(hashRoom);
    else if (window.innerWidth > 860 && state.rooms.length) openRoom(state.rooms[0].id);
  }

  /* ---------------- data ---------------- */
  async function refreshBots() {
    try { state.bots = (await api('/api/bots', { silent: true })).bots || []; } catch (_) {}
    renderStatus();
    if (state.settingsOpen) renderBots();
  }

  async function refreshRooms() {
    try { state.rooms = (await api('/api/rooms', { silent: true })).rooms || []; } catch (_) {}
    renderRoomList();
    if (state.room) {
      const fresh = state.rooms.find((r) => r.id === state.room.id);
      if (fresh) { state.room = fresh; renderHeader(); }
    }
  }

  function botById(id) { return state.bots.find((b) => b.id === id); }

  /* ---------------- SSE ---------------- */
  function connectSSE() {
    if (state.sse) state.sse.close();
    const es = new EventSource('/api/events');
    state.sse = es;
    state.sseOpen = false;  // the new socket is still connecting
    es.onopen = () => {
      if (state.sse !== es) return;  // an older socket answering late
      const reconnected = state.sseOpenedOnce;
      state.sseOpenedOnce = true;
      state.sseOpen = true;
      stopPolling();
      if (reconnected) { refreshRooms(); refreshCurrentMessages(); }
    };
    es.onerror = () => {
      if (state.sse !== es) return;  // a socket we already replaced
      state.sseOpen = false;
      startPolling();
    };
    const on = (name, fn) => es.addEventListener(name, (ev) => {
      let payload;
      try { payload = JSON.parse(ev.data); } catch (_) { return; }
      fn(payload.data || {});
    });
    on('message.created', ({ message }) => handleMessage(message));
    on('message.updated', ({ message }) => handleMessage(message));
    on('room.updated', ({ room }) => {
      const i = state.rooms.findIndex((r) => r.id === room.id);
      if (i >= 0) {
        if (!room.members) room.members = state.rooms[i].members;
        state.rooms[i] = room;
      } else state.rooms.unshift(room);
      sortRooms();
      renderRoomList();
      if (state.room && state.room.id === room.id) { state.room = room; renderHeader(); }
    });
    on('rooms.changed', () => refreshRooms());
    on('bot.updated', ({ bot }) => {
      const i = state.bots.findIndex((b) => b.id === bot.id);
      if (i >= 0) state.bots[i] = bot; else state.bots.push(bot);
      renderStatus();
      if (state.settingsOpen) renderBots();
    });
    on('bots.changed', () => refreshBots());
    on('typing', ({ room_id, bot_id, name, state: st }) => {
      const m = state.typing.get(room_id) || new Map();
      if (st === 'idle') m.delete(bot_id); else m.set(bot_id, name);
      state.typing.set(room_id, m);
      renderTyping();
      renderStopButton();
    });
    on('turn.done', () => { renderStopButton(); });
    on('schedules.changed', ({ room_id }) => {
      if (!state.room || state.room.id !== room_id) return;
      refreshScheduleBadge();
      // 清單「開著」才重畫；正在編輯表單時不動它。
      // 注意：關掉的彈窗只是被 hidden 蓋住，DOM 還留在 #modal 裡（closeModal 會清掉，
      // 但這裡仍要自己判斷可見性，否則排程一被觸發就會把彈窗彈回使用者面前）。
      if (!modalIsOpen()) return;
      if ($('#modal .sched-list')) renderSchedulesModal();
    });
  }

  /* ---------------- 回到前景時把畫面補回來 ---------------- */
  // 桌上版從系統匣／最小化恢復、iPhone 從背景或鎖螢幕切回時，瀏覽器可能已經把
  // SSE 連線收掉（或它停在那裡不再送事件），畫面就會停在舊內容。切回前景時一律
  // 檢查連線並重抓一次；visibilitychange／pageshow／focus 常常一起來，所以併成一次。
  const FOREGROUND_SYNC_MS = 1500;
  let lastForegroundSync = 0;

  function sseHealthy() {
    return !!state.sseOpen && !!state.sse && state.sse.readyState !== 2;
  }

  async function syncForeground() {
    if (!state.me || document.visibilityState !== 'visible') return;
    const now = Date.now();
    if (now - lastForegroundSync < FOREGROUND_SYNC_MS) return;
    lastForegroundSync = now;
    if (!sseHealthy()) connectSSE();
    await refreshRooms();
    await refreshBots();
    if (state.room) await refreshCurrentMessages();
    renderStopButton();
  }

  function startPolling() {
    if (state.pollTimer) return;
    state.pollTimer = setInterval(async () => {
      await refreshRooms();
      if (state.room) await refreshCurrentMessages();
      if (state.sseOpen) stopPolling();
    }, 4000);
  }
  function stopPolling() {
    if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
  }

  function handleMessage(message) {
    const inRoom = state.room && message.room_id === state.room.id;
    if (inRoom) {
      const idx = state.messages.findIndex((m) => m.id === message.id);
      if (idx >= 0) state.messages[idx] = message;
      else state.messages.push(message);
      renderMessages(message);
      if (message.sender_type !== 'user' && message.status !== 'thinking') scheduleMarkRead();
    }
    const r = state.rooms.find((x) => x.id === message.room_id);
    if (r) {
      if (message.id >= ((r.last_message && r.last_message.id) || 0)) r.last_message = message;
      if (!inRoom && message.sender_type !== 'user') r.unread = (r.unread || 0) + 1;
      renderRoomList();
    }
    renderStopButton();
  }

  /* ---------------- rooms list ---------------- */
  function sortRooms() {
    state.rooms.sort((a, b) => {
      const la = (a.last_message && a.last_message.id) || 0;
      const lb = (b.last_message && b.last_message.id) || 0;
      return lb - la;
    });
  }

  function roomTitle(room) {
    if (room.kind === 'group') return room.name || '未命名群組';
    const members = room.members || [];
    return members.length ? members[0].name : (room.name || '私人對話');
  }

  function roomAvatarNode(room) {
    const members = (room.members || []).filter(Boolean);
    if (room.kind === 'group') {
      const wrap = el('span', 'avatar-stack');
      members.slice(0, 3).forEach((b) => {
        const a = el('span', 'avatar sm');
        a.style.background = alpha(b.color, 0.18);
        a.style.color = b.color;
        a.textContent = b.emoji || '🤖';
        wrap.appendChild(a);
      });
      if (!members.length) {
        const a = el('span', 'avatar sm', '👥');
        wrap.appendChild(a);
      }
      return wrap;
    }
    const b = members[0];
    const a = el('span', 'avatar');
    if (b) {
      a.style.background = alpha(b.color, 0.18);
      a.style.color = b.color;
      a.textContent = b.emoji || '🤖';
    } else a.textContent = '💬';
    return a;
  }

  function renderRoomList() {
    const list = $('#room-list');
    const q = ($('#room-search').value || '').trim().toLowerCase();
    list.textContent = '';
    const rooms = state.rooms.filter((r) => !q || roomTitle(r).toLowerCase().includes(q));
    if (!rooms.length) {
      const hint = el('div', 'hint', state.rooms.length
        ? '沒有符合的對話。'
        : '還沒有對話。按右上「＋」建立 1 對 1 或群組聊天。');
      hint.style.margin = '12px 6px';
      list.appendChild(hint);
      return;
    }
    rooms.forEach((room) => {
      const item = el('button', 'room-item' + (state.room && state.room.id === room.id ? ' active' : ''));
      item.type = 'button';
      item.appendChild(roomAvatarNode(room));
      const meta = el('div', 'room-meta');
      const nameRow = el('div', 'room-name');
      nameRow.appendChild(el('span', '', roomTitle(room)));
      const last = room.last_message;
      nameRow.appendChild(el('span', '', last ? shortTime(last.created_at) : ''));
      meta.appendChild(nameRow);
      const preview = el('div', 'room-preview');
      const typingNames = typingNamesFor(room.id);
      if (typingNames.length) preview.textContent = `${typingNames.join('、')} 正在回覆…`;
      else if (last) {
        const hasAtt = (last.attachments || []).length;
        const label = last.text || (hasAtt ? `📎 ${last.attachments.length} 個附件` : '');
        preview.textContent = `${last.sender_type === 'user' ? '你：' : ''}${label.replace(/\s+/g, ' ').slice(0, 60)}`;
      }
      else preview.textContent = room.kind === 'group' ? [...new Set((room.members || []).map((b) => b && b.name))].join('、') || '沒有成員' : '新對話';
      meta.appendChild(preview);
      item.appendChild(meta);
      if (room.unread && (!state.room || state.room.id !== room.id)) {
        item.appendChild(el('span', 'badge', String(room.unread)));
      }
      item.addEventListener('click', () => openRoom(room.id));
      list.appendChild(item);
    });
  }

  /* ---------------- chat ---------------- */
  async function openRoom(roomId) {
    const room = state.rooms.find((r) => r.id === roomId);
    if (!room) return;
    state.room = room;
    state.messages = [];
    document.body.classList.add('view-chat');
    $('#empty-state').classList.add('hidden');
    $('#chat-view').classList.remove('hidden');
    renderHeader();
    renderRoomList();
    await refreshCurrentMessages();
    renderMessages();
    markRead(roomId);
    refreshScheduleBadge();
    history.replaceState(null, '', `#room-${encodeURIComponent(roomId)}`);
    if (window.innerWidth > 860) $('#composer-input').focus();
  }

  function closeChatOnMobile() {
    document.body.classList.remove('view-chat');
    state.room = null;
    $('#chat-view').classList.add('hidden');
    $('#empty-state').classList.remove('hidden');
    history.replaceState(null, '', location.pathname);
  }

  async function refreshCurrentMessages() {
    if (!state.room) return;
    try {
      const data = await api(`/api/rooms/${state.room.id}/messages?limit=80`, { silent: true });
      const incoming = data.messages || [];
      const sig = (m) => `${m.id}|${m.text}|${m.status}|${JSON.stringify(m.attachments || [])}`;
      const changed = incoming.length !== state.messages.length
        || incoming.some((m, i) => !state.messages[i] || sig(state.messages[i]) !== sig(m));
      if (changed) { state.messages = incoming; renderMessages(); }
    } catch (_) {}
  }

  let markReadTimer = null;
  function scheduleMarkRead() {
    if (!state.room) return;
    clearTimeout(markReadTimer);
    const roomId = state.room.id;
    markReadTimer = setTimeout(() => markRead(roomId), 600);
  }

  function markRead(roomId) {
    api(`/api/rooms/${roomId}/read`, { method: 'POST', silent: true }).then((data) => {
      const i = state.rooms.findIndex((r) => r.id === roomId);
      if (i >= 0 && data.room) {
        if (!data.room.members) data.room.members = state.rooms[i].members;
        data.room.unread = 0;
        state.rooms[i] = data.room;
        if (state.room && state.room.id === roomId) state.room.unread = 0;
        renderRoomList();
      }
    }).catch(() => {});
  }

  function renderHeader() {
    const room = state.room;
    if (!room) return;
    $('#chat-name').textContent = roomTitle(room);
    const members = (room.members || []).filter(Boolean);
    let sub;
    if (room.kind === 'group') {
      sub = `${members.map((b) => b.name).join('、')} ・ ${AUTO_LABEL[room.auto_mode] || ''}`;
    } else {
      const b = members[0];
      sub = b ? `${KIND_LABEL[b.kind] || b.kind}${b.status && b.status !== 'ok' ? ' ・ ' + (STATUS_LABEL[b.status] || b.status) : ''}` : '沒有成員';
    }
    $('#chat-sub').textContent = sub;
    const avatar = $('#chat-avatar');
    const b = members[0];
    avatar.textContent = room.kind === 'group' ? '👥' : (b ? b.emoji : '💬');
    avatar.style.color = b ? b.color : '';
    avatar.style.background = b ? alpha(b.color, 0.18) : '';
    renderTyping();
    renderStopButton();
    renderComposerTools();
  }

  function renderComposerTools() {
    const room = state.room;
    const isGroup = !!room && room.kind === 'group';
    $('#composer-tools').classList.toggle('hidden', !isGroup);
    const on = isGroup && (room.auto_mode || 'none') === 'discuss';
    const btn = $('#btn-discuss');
    btn.classList.toggle('on', on);
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    btn.textContent = on ? '💬 自動討論：開（2 輪）' : '💬 自動討論：關';
  }

  function applyRoomUpdate(room) {
    const i = state.rooms.findIndex((r) => r.id === room.id);
    if (i >= 0) {
      if (!room.members) room.members = state.rooms[i].members;
      state.rooms[i] = room;
    } else {
      state.rooms.unshift(room);
    }
    if (state.room && state.room.id === room.id) {
      if (!room.members) room.members = state.room.members;
      state.room = room;
      renderHeader();
    }
    sortRooms();
    renderRoomList();
  }

  async function setAutoMode(roomId, mode) {
    try {
      const data = await api(`/api/rooms/${roomId}`, { method: 'PATCH', body: { auto_mode: mode } });
      if (data && data.room) applyRoomUpdate(data.room);
      toast(mode === 'discuss' ? '已開啟自動討論：全員 2 輪' : '已關閉自動討論');
    } catch (_) {}
  }

  function typingNamesFor(roomId) {
    const m = state.typing.get(roomId);
    return m ? [...m.values()] : [];
  }

  function renderTyping() {
    const ind = $('#typing-indicator');
    const names = state.room ? typingNamesFor(state.room.id) : [];
    if (names.length) {
      ind.textContent = `${names.join('、')} 正在回覆`;
      ind.classList.remove('hidden');
    } else ind.classList.add('hidden');
  }

  function renderStopButton() {
    const busy = state.messages.some((m) => m.status === 'thinking' || m.status === 'streaming');
    $('#btn-stop').hidden = !busy;
  }

  function renderMessages(scrollHint) {
    const box = $('#messages');
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 120;
    box.textContent = '';
    let lastDay = '';
    state.messages.forEach((m) => {
      const day = dayLabel(m.created_at);
      if (day !== lastDay) { box.appendChild(el('div', 'day-sep', day)); lastDay = day; }
      box.appendChild(messageNode(m));
    });
    if (atBottom || scrollHint) box.scrollTop = box.scrollHeight;
  }

  function messageNode(m) {
    if (m.sender_type === 'notice' || m.sender_type === 'system') {
      return el('div', 'msg-notice', m.text || '');
    }
    const bot = m.bot_id ? botById(m.bot_id) : null;
    const isUser = m.sender_type === 'user';
    const row = el('div', 'msg-row ' + (isUser ? 'user' : 'bot'));
    if (!isUser) {
      const av = el('span', 'avatar sm');
      av.textContent = (bot && bot.emoji) || '🤖';
      if (bot) { av.style.background = alpha(bot.color, 0.18); av.style.color = bot.color; }
      row.appendChild(av);
    }
    const wrap = el('div', 'bubble-wrap');
    if (!isUser && state.room && state.room.kind === 'group') {
      const sp = el('div', 'speaker');
      sp.appendChild(el('span', '', m.sender_name || (bot && bot.name) || 'AI'));
      wrap.appendChild(sp);
    }
    const bubble = el('div', 'bubble');
    const atts = Array.isArray(m.attachments) ? m.attachments : [];
    if (m.status === 'thinking' && !m.text && !atts.length) {
      const dots = el('span', 'thinking');
      dots.appendChild(el('i')); dots.appendChild(el('i')); dots.appendChild(el('i'));
      bubble.appendChild(dots);
    } else {
      if (atts.length) bubble.appendChild(attachmentNodes(atts));
      if (m.text) bubble.appendChild(renderRich(m.text));
    }
    if (m.status === 'error' || m.status === 'cancelled') {
      bubble.classList.add('error');
      if (m.status === 'error') {
        bubble.appendChild(el('div', 'msg-time', m.error ? `⚠ ${m.error}` : '⚠ 回覆失敗'));
      } else {
        bubble.appendChild(el('div', 'msg-time', '已停止'));
      }
    }
    wrap.appendChild(bubble);
    if (m.status === 'done' || m.status === 'error') wrap.appendChild(el('div', 'msg-time', shortTime(m.created_at)));
    row.appendChild(wrap);
    return row;
  }

  /* ---------------- attachments ---------------- */
  function formatBytes(n) {
    const size = Number(n) || 0;
    if (size < 1024) return `${size} B`;
    if (size < 1024 * 1024) return `${(size / 1024).toFixed(0)} KB`;
    return `${(size / (1024 * 1024)).toFixed(1)} MB`;
  }

  function fileIcon(mime, kind) {
    if (kind === 'image') return '🖼';
    if (kind === 'video') return '🎬';
    if (kind === 'audio') return '🎵';
    if (mime === 'application/pdf') return '📕';
    if (mime === 'application/zip') return '🗜';
    if (mime.startsWith('text/') || mime === 'application/json') return '📄';
    return '📎';
  }

  function attachmentNodes(atts) {
    const box = el('div', 'attachments');
    const images = atts.filter((a) => IMAGE_KINDS.has(a.kind) || (a.mime || '').startsWith('image/'));
    const others = atts.filter((a) => !images.includes(a));
    if (images.length) {
      const grid = el('div', 'att-grid');
      images.forEach((a) => {
        const btn = el('button', 'att-image');
        btn.type = 'button';
        btn.title = a.name || a.filename || '圖片';
        const img = el('img');
        img.loading = 'lazy';
        img.alt = a.name || a.filename || '圖片';
        img.src = a.url;
        btn.appendChild(img);
        btn.addEventListener('click', () => openLightbox(a.url, img.alt));
        grid.appendChild(btn);
      });
      box.appendChild(grid);
    }
    others.forEach((a) => {
      const kind = a.kind || 'file';
      if (VIDEO_KINDS.has(kind) || (a.mime || '').startsWith('video/')) {
        const v = el('video', 'att-video');
        v.controls = true;
        v.preload = 'metadata';
        v.src = a.url;
        box.appendChild(v);
      } else if (AUDIO_KINDS.has(kind) || (a.mime || '').startsWith('audio/')) {
        const au = el('audio', 'att-audio');
        au.controls = true;
        au.preload = 'metadata';
        au.src = a.url;
        box.appendChild(au);
      } else {
        const link = el('a', 'att-file');
        link.href = a.url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.title = `${a.name || a.filename || '檔案'}（${formatBytes(a.size)}）`;
        link.appendChild(el('span', 'att-file-icon', fileIcon(a.mime || '', kind)));
        const meta = el('span', 'att-file-meta');
        meta.appendChild(el('span', 'att-file-name', a.name || a.filename || '檔案'));
        meta.appendChild(el('span', 'att-file-size', formatBytes(a.size)));
        link.appendChild(meta);
        box.appendChild(link);
      }
    });
    return box;
  }

  function openLightbox(url, alt) {
    const box = $('#lightbox');
    const img = $('#lightbox-img');
    img.src = url;
    img.alt = alt || '';
    box.classList.remove('hidden');
  }
  function closeLightbox() {
    $('#lightbox').classList.add('hidden');
    $('#lightbox-img').removeAttribute('src');
  }
  $('#lightbox').addEventListener('click', (ev) => {
    if (ev.target === $('#lightbox') || ev.target.id === 'lightbox-close') closeLightbox();
  });

  /* Minimal, safe rich text: escape everything, then code/bold/links. */
  function escapeHtml(s) {
    return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }
  function renderRich(text) {
    const frag = document.createDocumentFragment();
    const escaped = escapeHtml(text);
    const pattern = /(`[^`\n]+`)|(\*\*[^*\n]+\*\*)|(https?:\/\/[^\s<>"）)\]]+)/g;
    let last = 0, match;
    while ((match = pattern.exec(escaped))) {
      if (match.index > last) frag.appendChild(document.createTextNode(unescapeEntities(escaped.slice(last, match.index))));
      if (match[1]) { const c = el('code', '', match[1].slice(1, -1)); frag.appendChild(c); }
      else if (match[2]) { const b = el('strong', '', match[2].slice(2, -2)); frag.appendChild(b); }
      else {
        const a = el('a', '', match[3]);
        a.href = match[3]; a.target = '_blank'; a.rel = 'noopener noreferrer';
        frag.appendChild(a);
      }
      last = pattern.lastIndex;
    }
    if (last < escaped.length) frag.appendChild(document.createTextNode(unescapeEntities(escaped.slice(last))));
    return frag;
  }
  function unescapeEntities(s) {
    const t = document.createElement('textarea');
    t.innerHTML = s;
    return t.value;
  }

  /* ---------------- pending attachments ---------------- */
  function addFiles(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    if (!state.room) { toast('請先選擇一個對話'); return; }
    files.forEach((file) => {
      if (file.size > state.maxUploadBytes) {
        toast(`${file.name} 超過 ${formatBytes(state.maxUploadBytes)} 上限`, 4000);
        return;
      }
      const item = {
        key: `${Date.now()}-${Math.random().toString(16).slice(2)}`,
        file, name: file.name || 'file', size: file.size,
        mime: file.type || '', status: 'uploading', attachment: null,
        previewUrl: (file.type || '').startsWith('image/') ? URL.createObjectURL(file) : '',
      };
      state.pending.push(item);
    });
    renderTray();
    state.pending.filter((p) => p.status === 'uploading' && !p.started).forEach(runUpload);
  }

  async function runUpload(item) {
    item.started = true;
    try {
      const att = await uploadAttachment(item.file);
      item.attachment = att;
      item.status = 'ready';
      item.mime = att.mime || item.mime;
    } catch (err) {
      item.status = 'failed';
      item.error = err.message || '上傳失敗';
      toast(item.error, 4000);
    }
    renderTray();
  }

  function removePending(key) {
    const i = state.pending.findIndex((p) => p.key === key);
    if (i < 0) return;
    const [item] = state.pending.splice(i, 1);
    if (item.previewUrl) URL.revokeObjectURL(item.previewUrl);
    renderTray();
  }

  function clearPending() {
    state.pending.forEach((p) => { if (p.previewUrl) URL.revokeObjectURL(p.previewUrl); });
    state.pending = [];
    renderTray();
  }

  function renderTray() {
    const tray = $('#attachment-tray');
    tray.textContent = '';
    tray.classList.toggle('hidden', !state.pending.length);
    state.pending.forEach((p) => {
      const node = el('div', 'tray-item ' + p.status);
      if (p.previewUrl) {
        const img = el('img');
        img.src = p.previewUrl;
        img.alt = p.name;
        node.appendChild(img);
      } else {
        node.appendChild(el('span', 'tray-icon', fileIcon(p.mime, p.mime.startsWith('image/') ? 'image' : 'file')));
      }
      node.appendChild(el('span', 'tray-name', p.name));
      const rm = el('button', 'tray-remove', '×');
      rm.type = 'button';
      rm.setAttribute('aria-label', `移除 ${p.name}`);
      rm.addEventListener('click', () => removePending(p.key));
      node.appendChild(rm);
      tray.appendChild(node);
    });
  }

  async function sendMessage(ev) {
    if (ev) ev.preventDefault();
    const input = $('#composer-input');
    const text = input.value.trim();
    if (!state.room) return;
    if (state.pending.some((p) => p.status === 'uploading')) {
      toast('附件還在上傳中，請稍候。');
      return;
    }
    const ready = state.pending.filter((p) => p.status === 'ready' && p.attachment);
    if (!text && !ready.length) return;
    const body = { text, attachment_ids: ready.map((p) => p.attachment.id) };
    const sentText = text;
    input.value = '';
    autoGrow();
    hideMention();
    try {
      const data = await api(`/api/rooms/${state.room.id}/messages`, { method: 'POST', body });
      if (data.message && !state.messages.some((m) => m.id === data.message.id)) {
        state.messages.push(data.message);
        renderMessages(true);
      }
      clearPending();
    } catch (_) {
      input.value = sentText;
    }
  }

  /* ---------------- composer & mentions ---------------- */
  const input = $('#composer-input');
  function autoGrow() {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 140) + 'px';
  }
  input.addEventListener('input', () => { autoGrow(); updateMention(); });
  input.addEventListener('click', updateMention);
  input.addEventListener('keydown', (ev) => {
    if (state.mention.open) {
      if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
        ev.preventDefault();
        const n = state.mention.items.length;
        state.mention.index = (state.mention.index + (ev.key === 'ArrowDown' ? 1 : n - 1)) % n;
        renderMention();
        return;
      }
      if (ev.key === 'Enter' || ev.key === 'Tab') {
        ev.preventDefault();
        pickMention(state.mention.index);
        return;
      }
      if (ev.key === 'Escape') { hideMention(); return; }
    }
    if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) {
      ev.preventDefault();
      sendMessage(ev);
    }
  });
  $('#composer').addEventListener('submit', sendMessage);
  $('#btn-attach').addEventListener('click', () => $('#file-input').click());
  $('#file-input').addEventListener('change', (ev) => {
    addFiles(ev.target.files);
    ev.target.value = '';
  });
  document.addEventListener('paste', (ev) => {
    if (!state.room) return;
    const files = Array.from((ev.clipboardData && ev.clipboardData.files) || []);
    if (!files.length) return;
    const inComposer = document.activeElement === input
      || (ev.target && ev.target.closest && ev.target.closest('#chat-view'));
    if (!inComposer) return;
    ev.preventDefault();
    addFiles(files);
  });

  function mentionQuery() {
    const pos = input.selectionStart || 0;
    const before = input.value.slice(0, pos);
    const m = before.match(/[@＠]([^\s@＠]*)$/);
    if (!m) return null;
    return { start: pos - m[0].length, query: m[1] };
  }

  const ALL_ITEM = { id: '__all__', name: 'all', emoji: '👥', all: true };

  function updateMention() {
    const q = mentionQuery();
    if (!q || !state.room || state.room.kind !== 'group') return hideMention();
    const members = (state.room.members || []).filter((b) => b && b.enabled !== false);
    const ql = (q.query || '').toLowerCase();
    // "@all" stays at the top of the list: it starts a full two-round discussion.
    const allWords = ['all', 'everyone', '所有人', '全部', '全員', '討論'];
    const items = allWords.some((w) => w.includes(ql)) ? [ALL_ITEM] : [];
    members.forEach((b) => {
      if (!ql || b.name.toLowerCase().includes(ql)) items.push(b);
    });
    if (!items.length) return hideMention();
    state.mention = { open: true, items, index: 0, start: q.start };
    renderMention();
  }

  function renderMention() {
    const pop = $('#mention-pop');
    pop.textContent = '';
    if (!state.mention.open) return pop.classList.add('hidden');
    state.mention.items.forEach((b, i) => {
      const btn = el('button', 'mention-item' + (i === state.mention.index ? ' active' : ''));
      btn.type = 'button';
      const av = el('span', 'avatar tiny', b.all ? '👥' : (b.emoji || '🤖'));
      if (!b.all) { av.style.background = alpha(b.color, 0.18); av.style.color = b.color; }
      btn.appendChild(av);
      btn.appendChild(el('span', '', b.all ? '全員討論' : b.name));
      btn.appendChild(el('small', '', b.all ? '@all ・ 2 輪' : '@' + b.name));
      btn.addEventListener('mousedown', (ev) => { ev.preventDefault(); pickMention(i); });
      pop.appendChild(btn);
    });
    pop.classList.remove('hidden');
  }

  function pickMention(i) {
    const b = state.mention.items[i];
    if (!b) return hideMention();
    const pos = input.selectionStart || 0;
    const before = input.value.slice(0, state.mention.start);
    const after = input.value.slice(pos);
    const insert = b.all ? '@all ' : `@${b.name} `;
    input.value = before + insert + after;
    const caret = before.length + insert.length;
    input.setSelectionRange(caret, caret);
    hideMention();
    input.focus();
    autoGrow();
  }

  function hideMention() {
    state.mention.open = false;
    $('#mention-pop').classList.add('hidden');
  }

  /* ---------------- status footer ---------------- */
  function renderStatus() {
    const dot = $('#status-dot');
    const text = $('#status-text');
    const bots = state.bots;
    const ok = bots.filter((b) => b.status === 'ok').length;
    const bad = bots.filter((b) => ['error', 'auth', 'timeout', 'gateway', 'unavailable'].includes(b.status)).length;
    const unset = bots.filter((b) => !b.has_secret && b.kind !== 'demo').length;
    dot.className = 'dot ' + (bad ? 'err' : ok ? 'ok' : 'warn');
    text.textContent = `${ok} 個已連線` + (unset ? ` ・ ${unset} 個未設定` : '') + (bad ? ` ・ ${bad} 個異常` : '');
  }

  /* ---------------- settings ---------------- */
  function passwordEnabled() {
    return !!(state.me && state.me.password_enabled);
  }

  function openSettings() {
    state.settingsOpen = true;
    $('#settings-screen').classList.remove('hidden');
    $('#password-screen').classList.add('hidden');
    $('#version-text').textContent = 'MuseHub v' + (state.me ? state.me.version : '');
    renderBots();
    // 免密碼時登出沒有意義（再整理一次仍會直接進入）
    const logout = $('#btn-logout');
    if (logout) logout.classList.toggle('hidden', !passwordEnabled());
    const note = $('#settings-password-note');
    if (note) note.hidden = passwordEnabled();
    renderPasswordMeta();
    const lanSection = $('#lan-section');
    if (lanSection) lanSection.hidden = !state.desktop;
    if (state.desktop) loadLan();
  }

  /* ---------------- 登入密碼（獨立子頁） ---------------- */
  function openPasswordPage() {
    $('#settings-screen').classList.add('hidden');
    $('#password-screen').classList.remove('hidden');
    const form = $('#password-form');
    if (form) form.reset();
    const err = $('#pw-error'); if (err) err.textContent = '';
    const ok = $('#pw-success'); if (ok) ok.classList.add('hidden');
    renderPasswordPage();
  }

  function closePasswordPage() {
    $('#password-screen').classList.add('hidden');
    openSettings();
  }

  function renderPasswordPage() {
    const enabled = passwordEnabled();
    const stateNode = $('#pw-state');
    if (stateNode) {
      stateNode.textContent = enabled
        ? '目前已啟用登入密碼保護：開啟 MuseHub（或手機連進來）都要先輸入密碼。要換一組，請輸入目前密碼與新密碼。'
        : '目前未設定登入密碼：開啟 MuseHub 會直接進入主畫面。填好新密碼即可啟用登入保護。';
      stateNode.classList.toggle('warn', !enabled);
    }
    const currentField = $('#pw-current-field');
    if (currentField) currentField.hidden = !enabled;
    const current = $('#pw-current');
    if (current) {
      current.required = enabled;
      current.value = '';
    }
    const newLabel = $('#pw-new-label');
    if (newLabel) newLabel.textContent = enabled ? '新密碼（至少 6 碼）' : '登入密碼（至少 6 碼）';
    const submit = $('#pw-submit');
    if (submit) submit.textContent = enabled ? '修改登入密碼' : '設定登入密碼';
    renderPasswordMeta();
  }

  function renderPasswordMeta() {
    const meta = $('#pw-meta');
    if (!meta) return;
    const me = state.me || {};
    if (!me.password_enabled) {
      meta.textContent = '尚未設定';
      return;
    }
    if (me.password_changed_at) {
      const d = new Date(me.password_changed_at);
      const when = Number.isNaN(d.getTime()) ? me.password_changed_at : d.toLocaleString();
      meta.textContent = `上次修改：${when}`;
    } else {
      meta.textContent = '目前使用伺服器環境變數設定的密碼。';
    }
  }
  function closeSettings() {
    state.settingsOpen = false;
    $('#settings-screen').classList.add('hidden');
    $('#password-screen').classList.add('hidden');
  }

  /* ---------------- 手機區網連線（只有桌面版） ---------------- */
  function lanUi() {
    return {
      section: $('#lan-section'), toggle: $('#lan-toggle'), body: $('#lan-body'),
      url: $('#lan-url'), img: $('#lan-qr-img'), status: $('#lan-status'),
      error: $('#lan-error'), copy: $('#lan-copy'),
    };
  }

  async function loadLan() {
    const ui = lanUi();
    if (!ui.section) return;
    try {
      applyLanState(await api('/api/desktop/lan', { silent: true, sessionExpiry: false }));
    } catch (err) {
      if (err && err.status === 404) { state.desktop = false; ui.section.hidden = true; return; }
      if (!state.lan) ui.status.textContent = '無法取得區網狀態，請重新開啟設定。';
    }
  }

  function applyLanState(st) {
    const ui = lanUi();
    if (!ui.section || !st) return;
    state.lan = st;
    ui.section.hidden = false;
    const enabled = !!st.lan_enabled;
    ui.toggle.checked = enabled;
    ui.toggle.disabled = !!st.switching;
    ui.error.textContent = st.error || '';
    const note = $('#lan-password-note');
    if (note) note.classList.toggle('hidden', !(enabled && !passwordEnabled()));
    if (enabled && st.lan_url) {
      ui.body.classList.remove('hidden');
      ui.url.textContent = st.lan_url;
      setLanQr(st.lan_url);
    } else {
      ui.body.classList.add('hidden');
    }
    if (st.switching) {
      ui.status.textContent = '切換中…（正在重新綁定位址，視窗不會關，連線會自己接回來）';
    } else if (enabled) {
      ui.status.textContent = st.lan_url
        ? `已開放：目前聽 ${st.host}:${st.port}，手機請用上面的網址。`
        : `已開放，但沒有偵測到區網 IP（請確認這台電腦有連 Wi-Fi 或網路線）。`;
    } else {
      ui.status.textContent = `目前只聽本機（${st.local_url}），手機連不進來。`;
    }
  }

  function setLanQr(url) {
    const img = $('#lan-qr-img');
    if (!img || !url) return;
    if (img.dataset.url === url && img.getAttribute('src')) return;
    img.dataset.url = url;
    // Regenerate on the server so the QR always matches the URL below it.
    img.src = `/api/desktop/lan/qr.svg?u=${encodeURIComponent(url)}&v=${Date.now()}`;
  }

  async function waitForLan() {
    // The listener really rebinds, so requests fail for a moment; poll until the
    // new socket answers and the switch reports that it is done.
    for (let i = 0; i < 40; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 500));
      try {
        const st = await api('/api/desktop/lan', { silent: true, sessionExpiry: false });
        applyLanState(st);
        if (st.switching) continue;
        if (st.error) toast('區網切換失敗：' + st.error, 7000);
        else if (st.lan_enabled) toast('已開放區網連線，手機可連 ' + (st.lan_url || '（找不到區網 IP）'), 5000);
        else toast('已關閉區網連線，只留這台電腦。');
        // The listener was torn down and bound again while this window kept
        // running, so the old EventSource is pointing at a socket that no
        // longer exists — even when it still looks open. Rebuild it
        // unconditionally and re-pull whatever arrived meanwhile.
        connectSSE();
        await refreshRooms();
        await refreshBots();
        if (state.room) await refreshCurrentMessages();
        renderStopButton();
        return;
      } catch (_) { /* between the old and the new socket: try again */ }
    }
    toast('切換沒有回應，請關掉 MuseHub 再重新開啟。', 7000);
  }

  async function toggleLan(wanted) {
    const ui = lanUi();
    if (!ui.section) return;
    ui.error.textContent = '';
    ui.toggle.disabled = true;
    ui.status.textContent = wanted ? '正在開放區網連線…' : '正在收回區網連線…';
    try {
      const st = await api('/api/desktop/lan', {
        method: 'POST', body: { enabled: wanted }, silent: true, sessionExpiry: false,
      });
      applyLanState(st);
      if (st && st.switching) await waitForLan();
    } catch (err) {
      ui.toggle.disabled = false;
      ui.toggle.checked = !wanted;
      ui.error.textContent = (err && err.message) || '切換失敗，請再試一次。';
    }
  }

  function renderBots() {
    const list = $('#bot-list');
    list.textContent = '';
    state.bots.forEach((b) => {
      const card = el('div', 'bot-card');
      const av = el('span', 'avatar', b.emoji || '🤖');
      av.style.background = alpha(b.color, 0.18); av.style.color = b.color;
      card.appendChild(av);
      const main = el('div', 'bot-main');
      const nameRow = el('div', 'bot-name');
      nameRow.appendChild(el('span', '', b.name));
      nameRow.appendChild(el('span', 'chip ' + b.kind, KIND_LABEL[b.kind] || b.kind));
      nameRow.appendChild(el('span', 'status-pill ' + (b.status || 'unknown'),
        STATUS_LABEL[b.status] || b.status || '未測試'));
      if (!b.enabled) nameRow.appendChild(el('span', 'chip', '已停用'));
      main.appendChild(nameRow);
      if (b.account_label) main.appendChild(el('div', 'bot-account', `📧 ${b.account_label}`));
      const bits = [];
      if (b.kind === 'muse') bits.push(b.vm_id ? `VM ${b.vm_id}` : (b.has_secret ? 'Cookie 已儲存' : '尚未貼上 Cookie'));
      if (b.kind === 'openai' || b.kind === 'gemini') bits.push(b.model || '未指定模型');
      if (b.status_detail && !bits.includes(b.status_detail)) bits.push(b.status_detail);
      main.appendChild(el('div', 'bot-sub', bits.join(' ・ ')));
      card.appendChild(main);
      const actions = el('div', 'bot-actions');
      const testBtn = el('button', 'btn small', '測試');
      testBtn.type = 'button';
      testBtn.addEventListener('click', () => runTest(b.id, testBtn));
      actions.appendChild(testBtn);
      const editBtn = el('button', 'btn small', '編輯');
      editBtn.type = 'button';
      editBtn.addEventListener('click', () => openBotModal(b));
      actions.appendChild(editBtn);
      card.appendChild(actions);
      list.appendChild(card);
    });
  }

  async function runTest(botId, btn) {
    if (btn) { btn.disabled = true; btn.textContent = '測試中…'; }
    try {
      const data = await api(`/api/bots/${botId}/test`, { method: 'POST', silent: true, sessionExpiry: false });
      toast(data.result.detail || '連線成功', 4000);
    } catch (err) {
      toast(err.message || '連線失敗', 5000);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '測試'; }
      await refreshBots();
    }
  }

  function openBotModal(bot) {
    state.modalCleanup = null;
    const isNew = !bot;
    const b = bot || { name: '', emoji: '🤖', color: '#6C8CFF', kind: 'muse', model: '', base_url: '', system_prompt: '', enabled: true, muse_session_mode: 'per_room', has_secret: false };
    const modal = el('div');
    modal.appendChild(el('h3', '', isNew ? '新增機器人' : `編輯 ${b.name}`));
    modal.appendChild(el('p', 'sub', isNew ? 'Muse 帳號、OpenAI 相容 API 或 Gemini 都可以加入。' : '金鑰只會加密儲存在伺服器，不會再顯示。'));
    const form = el('div', 'form-grid');

    const row1 = el('div', 'form-row three');
    row1.appendChild(field('頭像', inputEl('emoji-input', b.emoji, { maxlength: 4 })));
    row1.appendChild(field('名稱', inputEl('name-input', b.name, { maxlength: 40, placeholder: '顯示名稱' })));
    row1.appendChild(field('顏色', colorEl('color-input', b.color)));
    form.appendChild(row1);

    const kindField = el('label', 'field');
    kindField.appendChild(el('span', '', '類型'));
    const kindSel = el('select', 'kind-select');
    Object.entries(KIND_LABEL).forEach(([v, label]) => {
      const o = el('option', '', label + (v === 'demo' ? '（不需設定，可先試介面）' : ''));
      o.value = v; if (v === b.kind) o.selected = true; kindSel.appendChild(o);
    });
    kindField.appendChild(kindSel);
    form.appendChild(kindField);

    const modelField = field('模型名稱', inputEl('model-input', b.model, { placeholder: '例如 gpt-4o-mini / gemini-2.5-flash' }));
    const urlField = field('API 網址（Base URL）', inputEl('url-input', b.base_url, { placeholder: 'https://api.openai.com/v1' }));
    form.appendChild(modelField); form.appendChild(urlField);

    const loginField = museLoginSection(b, isNew);
    form.appendChild(loginField);

    const accountField = field('登入帳號 / Email 備註（選填）', inputEl('account-label-input', b.account_label || '', {
      maxlength: 160, autocomplete: 'off', placeholder: '例如這個槽位用的 Muse Email，方便辨識',
    }));
    accountField.appendChild(el('p', 'form-note', '只用來顯示與辨識，不會當成密碼或 Cookie；手動貼 Cookie 的舊槽位也可以補填或修改。'));
    form.appendChild(accountField);

    const secretField = el('label', 'field');
    const secretLabel = el('span', '', '');
    secretField.appendChild(secretLabel);
    const secretArea = el('textarea', 'secret');
    secretArea.placeholder = '貼上 Cookie 或 API Key';
    secretField.appendChild(secretArea);
    const secretNote = el('p', 'form-note', '');
    secretField.appendChild(secretNote);
    form.appendChild(secretField);

    const promptField = field('角色設定（系統提示，可留白）', (() => {
      const t = el('textarea', 'secret');
      t.style.minHeight = '90px';
      t.value = b.system_prompt || '';
      t.placeholder = '例如：你是嚴謹的技術顧問，回覆精簡、先給結論。';
      t.classList.add('prompt-input');
      return t;
    })());
    form.appendChild(promptField);

    const sessionField = el('label', 'field');
    sessionField.appendChild(el('span', '', 'Muse 對話模式'));    const sessionSel = el('select', 'session-select');
    [['per_room', '每個聊天室用獨立 Muse 對話（建議）'], ['main', '全部聊天室共用 Muse 主對話']]
      .forEach(([v, label]) => { const o = el('option', '', label); o.value = v; if (b.muse_session_mode === v) o.selected = true; sessionSel.appendChild(o); });
    sessionField.appendChild(sessionSel);
    sessionField.appendChild(el('p', 'form-note', '獨立對話會在各 Muse 帳號裡建立一個專屬 session，群聊與私聊不會互相干擾。'));
    form.appendChild(sessionField);

    const enabledField = el('label', 'radio-item');
    const enabledCb = el('input'); enabledCb.type = 'checkbox'; enabledCb.checked = b.enabled !== false;
    enabledCb.classList.add('enabled-input');
    enabledField.appendChild(enabledCb);
    const enabledText = el('div');
    enabledText.appendChild(el('div', 'label', '啟用這個機器人'));
    enabledText.appendChild(el('div', 'desc', '停用後不會出現在成員選單，也不會回覆。'));
    enabledField.appendChild(enabledText);
    form.appendChild(enabledField);

    const result = el('div', 'test-result');
    form.appendChild(result);
    modal.appendChild(form);

    function syncKind() {
      const kind = kindSel.value;
      const isMuse = kind === 'muse';
      const isApi = kind === 'openai' || kind === 'gemini';
      modelField.classList.toggle('hidden', !isApi);
      urlField.classList.toggle('hidden', !isApi);
      sessionField.classList.toggle('hidden', !isMuse);
      loginField.classList.toggle('hidden', !isMuse);
      secretField.classList.toggle('hidden', kind === 'demo');
      if (isMuse) {
        secretLabel.textContent = 'Muse Cookie';
        secretArea.placeholder = 'hatch_sess=...; hatch_gw=...; datr=...（DevTools → Application → Cookies）';
        secretNote.textContent = b.has_secret && !isNew ? '目前已儲存 Cookie；留白＝不變更，貼上新的＝覆蓋。' : '貼上 muse.ai 登入後的 Cookie，至少要含 hatch_sess。';
      } else if (kind === 'openai') {
        secretLabel.textContent = 'API Key';
        secretArea.placeholder = 'sk-... 或 NVIDIA NIM 的 nvapi-...';
        secretNote.textContent = b.has_secret && !isNew ? '已儲存；留白＝不變更。' : 'NVIDIA NIM 的 Base URL 是 https://integrate.api.nvidia.com/v1';
        if (!b.base_url && isNew) urlField.querySelector('input').value = 'https://api.openai.com/v1';
      } else if (kind === 'gemini') {
        secretLabel.textContent = 'Gemini API Key';
        secretArea.placeholder = 'AIza...（Google AI Studio）';
        secretNote.textContent = b.has_secret && !isNew ? '已儲存；留白＝不變更。' : '模型預設 gemini-2.5-flash；Base URL 可留白。';
        if (!b.model && isNew) modelField.querySelector('input').value = 'gemini-2.5-flash';
      } else {
        secretNote.textContent = '測試用回聲，不需金鑰。';
      }
    }
    kindSel.addEventListener('change', syncKind);
    syncKind();

    const actions = el('div', 'form-actions');
    if (!isNew) {
      const del = el('button', 'btn danger small', '刪除');
      del.type = 'button';
      del.addEventListener('click', () => confirmDeleteBot(b));
      actions.appendChild(del);
    }
    const cancel = el('button', 'btn ghost', '取消'); cancel.type = 'button';
    cancel.addEventListener('click', closeModal);
    actions.appendChild(cancel);
    const save = el('button', 'btn primary', isNew ? '新增' : '儲存');
    save.type = 'button';
    save.addEventListener('click', async () => {
      const payload = {
        name: nameInput.value.trim(), emoji: emojiInput.value.trim() || '🤖',
        color: colorInput.value, kind: kindSel.value,
        model: modelInput.value.trim(), base_url: urlInput.value.trim(),
        system_prompt: promptInput.value, enabled: enabledCb.checked,
        muse_session_mode: sessionSel.value,
        account_label: accountInput.value.trim(),
      };
      const secret = secretArea.value;
      if (!payload.name) return toast('請填名稱');
      if (isNew) {
        if (secret) payload.secret = secret;
        try {
          await api('/api/bots', { method: 'POST', body: payload });
          toast('已新增'); closeModal(); await refreshBots();
        } catch (_) {}
      } else {
        if (secret) payload.secret = secret;
        try {
          await api(`/api/bots/${b.id}`, { method: 'PATCH', body: payload });
          toast('已儲存'); closeModal(); await refreshBots();
        } catch (_) {}
      }
    });
    actions.appendChild(save);
    const testBtn = el('button', 'btn small', '儲存並測試');
    testBtn.type = 'button';
    testBtn.addEventListener('click', async () => {
      await save.click();
      setTimeout(() => runTest(b.id, testBtn), 400);
    });
    if (!isNew) actions.appendChild(testBtn);
    modal.appendChild(actions);

    openModal(modal);
    const emojiInput = modal.querySelector('.emoji-input');
    const nameInput = modal.querySelector('.name-input');
    const colorInput = modal.querySelector('.color-input');
    const modelInput = modal.querySelector('.model-input');
    const urlInput = modal.querySelector('.url-input');
    const promptInput = modal.querySelector('.prompt-input');
    const enabledInput = modal.querySelector('.enabled-input');
    const accountInput = modal.querySelector('.account-label-input');
    setTimeout(() => nameInput.focus(), 30);
  }

  function field(label, control) {
    const wrap = el('label', 'field');
    wrap.appendChild(el('span', '', label));
    wrap.appendChild(control);
    return wrap;
  }

  /* Email / password login: the server drives muse.ai in an isolated headless
     Chromium and stores the cookie for this slot; the manual cookie box below
     stays as the fallback. */
  function museLoginSection(bot, isNew) {
    const box = el('div', 'muse-login');
    box.appendChild(el('div', 'muse-login-title', '📧 Email / 密碼登入（自動抓 Cookie）'));
    if (isNew) {
      box.appendChild(el('p', 'form-note', '先按下方按鈕建立這個槽位，之後再點「編輯」就能用 Email 自動登入。'));
      return box;
    }
    box.appendChild(el('p', 'form-note',
      '輸入這個槽位要用的 Muse 帳號 Email 或手機號碼，伺服器會用獨立的無頭瀏覽器登入，把驗證碼或密碼送給 muse.ai，成功後自動儲存 Cookie，不必自己開 F12。'));
    if (bot.account_label) {
      box.appendChild(el('p', 'form-note muse-login-bound', `目前綁定帳號：${bot.account_label}`));
    }

    const step1 = el('div', 'muse-login-row');
    const idInput = inputEl('muse-id-input', bot.account_label || '', {
      placeholder: 'muse.ai 的 Email 或手機號碼', autocomplete: 'off', inputmode: 'email',
    });
    const startBtn = el('button', 'btn small', '寄送驗證碼 / 下一步');
    startBtn.type = 'button';
    step1.appendChild(idInput);
    step1.appendChild(startBtn);
    box.appendChild(step1);

    const step2 = el('div', 'muse-login-row hidden');
    const step2Label = el('span', 'muse-login-label', '');
    const secretInput = el('input', 'muse-secret-input');
    secretInput.type = 'password';
    secretInput.autocomplete = 'one-time-code';
    secretInput.inputMode = 'numeric';
    const finishBtn = el('button', 'btn primary small', '完成登入並儲存');
    finishBtn.type = 'button';
    const cancelBtn = el('button', 'btn ghost small', '取消登入');
    cancelBtn.type = 'button';
    step2.appendChild(step2Label);
    step2.appendChild(secretInput);
    step2.appendChild(finishBtn);
    step2.appendChild(cancelBtn);
    box.appendChild(step2);

    const msg = el('p', 'form-note muse-login-msg', '');
    box.appendChild(msg);

    let session = null;
    const say = (text, bad) => {
      msg.textContent = text || '';
      msg.classList.toggle('bad', !!bad);
    };

    function resetStep2() {
      session = null;
      step2.classList.add('hidden');
      secretInput.value = '';
    }

    startBtn.addEventListener('click', async () => {
      const identifier = idInput.value.trim();
      if (!identifier) return say('請先輸入 Email 或手機號碼。', true);
      startBtn.disabled = true;
      const label = startBtn.textContent;
      startBtn.textContent = '登入中…';
      say('正在開啟 muse.ai 登入頁（最多約 1 分鐘）…');
      try {
        const data = await api(`/api/bots/${bot.id}/muse-login/start`, {
          method: 'POST', silent: true, body: { identifier },
        });
        session = data.login_session_id;
        const isCode = data.step === 'code';
        step2Label.textContent = isCode ? '輸入 6 碼驗證碼' : '輸入 Muse 密碼';
        secretInput.type = isCode ? 'text' : 'password';
        secretInput.inputMode = isCode ? 'numeric' : 'text';
        secretInput.autocomplete = isCode ? 'one-time-code' : 'current-password';
        secretInput.value = '';
        step2.classList.remove('hidden');
        say(data.message || '請輸入收到的驗證碼。');
        setTimeout(() => secretInput.focus(), 50);
      } catch (err) {
        say(err.message || '無法開始登入，請稍後再試。', true);
      } finally {
        startBtn.disabled = false;
        startBtn.textContent = label;
      }
    });

    finishBtn.addEventListener('click', async () => {
      if (!session) return say('請先按「寄送驗證碼 / 下一步」。', true);
      const secret = secretInput.value.trim();
      if (!secret) return say('請輸入驗證碼或密碼。', true);
      finishBtn.disabled = true;
      const label = finishBtn.textContent;
      finishBtn.textContent = '登入中…';
      say('正在送出並等待 muse.ai 回應（最多約 1 分鐘）…');
      try {
        const data = await api(`/api/bots/${bot.id}/muse-login/verify`, {
          method: 'POST', silent: true, body: { login_session_id: session, secret },
        });
        session = null;
        secretInput.value = '';
        state.modalCleanup = null;
        toast(`已自動登入並儲存 Cookie（${(data.cookies || []).join('、') || 'muse.ai'}）`, 5000);
        closeModal();
        await refreshBots();
      } catch (err) {
        say(err.message || '登入失敗，請再試一次。', true);
        secretInput.select();
      } finally {
        finishBtn.disabled = false;
        finishBtn.textContent = label;
      }
    });

    cancelBtn.addEventListener('click', async () => {
      const sid = session;
      resetStep2();
      say('已取消這次登入。');
      if (sid) {
        try {
          await api(`/api/bots/${bot.id}/muse-login/cancel`, {
            method: 'POST', silent: true, body: { login_session_id: sid },
          });
        } catch (_) {}
      }
    });

    state.modalCleanup = () => {
      if (!session) return;
      const sid = session;
      session = null;
      api(`/api/bots/${bot.id}/muse-login/cancel`, {
        method: 'POST', silent: true, body: { login_session_id: sid },
      }).catch(() => {});
    };
    return box;
  }
  function inputEl(cls, value, attrs = {}) {
    const n = el('input', cls);
    n.value = value || '';
    Object.entries(attrs).forEach(([k, v]) => n.setAttribute(k, v));
    return n;
  }
  function colorEl(cls, value) {
    const n = el('input', cls);
    n.type = 'color';
    n.value = /^#[0-9a-f]{6}$/i.test(value || '') ? value : '#6C8CFF';
    return n;
  }

  function confirmDeleteBot(b) {
    state.modalCleanup = null;
    const modal = el('div');
    modal.appendChild(el('h3', '', `刪除 ${b.name}？`));
    modal.appendChild(el('p', 'sub', '這個機器人會從所有聊天室移除，其 Cookie／API Key 也會刪除。'));
    const actions = el('div', 'form-actions');
    const cancel = el('button', 'btn ghost', '取消'); cancel.type = 'button'; cancel.addEventListener('click', closeModal);
    const del = el('button', 'btn danger', '刪除'); del.type = 'button';
    del.addEventListener('click', async () => {
      try { await api(`/api/bots/${b.id}`, { method: 'DELETE' }); closeModal(); toast('已刪除'); await refreshBots(); await refreshRooms(); } catch (_) {}
    });
    actions.appendChild(cancel); actions.appendChild(del);
    modal.appendChild(actions);
    openModal(modal);
  }

  /* ---------------- new chat ---------------- */
  function openNewChat() {
    state.modalCleanup = null;
    const modal = el('div');
    modal.appendChild(el('h3', '', '新增對話'));
    const tabs = el('div', 'tabs');
    const tabDirect = el('button', 'active', '1 對 1');
    const tabGroup = el('button', '', '群組');
    tabDirect.type = 'button'; tabGroup.type = 'button';
    tabs.appendChild(tabDirect); tabs.appendChild(tabGroup);
    modal.appendChild(tabs);
    const body = el('div');
    modal.appendChild(body);
    let mode = 'direct';

    function renderBody() {
      body.textContent = '';
      const enabled = state.bots.filter((b) => b.enabled);
      if (!enabled.length) {
        body.appendChild(el('p', 'hint', '尚無可用機器人。請先到「設定」新增或啟用。'));
        return;
      }
      if (mode === 'direct') {
        body.appendChild(el('p', 'sub', '選一位開始私人對話（同一位只會有一個對話）。'));
        const list = el('div', 'member-pick');
        list.style.flexDirection = 'column';
        enabled.forEach((b) => {
          const lab = el('label');
          lab.style.width = '100%';
          const cb = el('input'); cb.type = 'radio'; cb.name = 'direct-bot'; cb.value = b.id;
          const av = el('span', 'avatar tiny', b.emoji || '🤖');
          av.style.background = alpha(b.color, 0.18); av.style.color = b.color;
          lab.appendChild(cb); lab.appendChild(av);
          lab.appendChild(el('span', '', b.name));
          lab.appendChild(el('small', 'muted', KIND_LABEL[b.kind] || b.kind));
          list.appendChild(lab);
        });
        body.appendChild(list);
      } else {
        const nameField = field('群組名稱', inputEl('group-name', ''));
        body.appendChild(nameField);
        body.appendChild(el('p', 'form-note', '成員（至少一位）：'));
        const list = el('div', 'member-pick');
        enabled.forEach((b) => {
          const lab = el('label');
          const cb = el('input'); cb.type = 'checkbox'; cb.value = b.id;
          const av = el('span', 'avatar tiny', b.emoji || '🤖');
          av.style.background = alpha(b.color, 0.18); av.style.color = b.color;
          lab.appendChild(cb); lab.appendChild(av); lab.appendChild(el('span', '', b.name));
          list.appendChild(lab);
        });
        body.appendChild(list);
        const autoField = el('label', 'field');
        autoField.appendChild(el('span', '', '沒被 @ 點名時'));
        const sel = el('select');
        Object.entries(AUTO_LABEL).forEach(([v, label]) => { const o = el('option', '', label); o.value = v; sel.appendChild(o); });
        autoField.appendChild(sel);
        body.appendChild(autoField);
      }
      const actions = el('div', 'form-actions');
      const cancel = el('button', 'btn ghost', '取消'); cancel.type = 'button'; cancel.addEventListener('click', closeModal);
      const create = el('button', 'btn primary', '建立'); create.type = 'button';
      create.addEventListener('click', async () => {
        try {
          if (mode === 'direct') {
            const chosen = body.querySelector('input[name="direct-bot"]:checked');
            if (!chosen) return toast('請選一位機器人');
            const data = await api('/api/rooms', { method: 'POST', body: { kind: 'direct', bot_id: chosen.value } });
            closeModal(); await refreshRooms(); openRoom(data.room.id);
          } else {
            const name = body.querySelector('.group-name').value.trim();
            const picked = [...body.querySelectorAll('.member-pick input:checked')].map((c) => c.value);
            if (!picked.length) return toast('請至少選一位成員');
            const auto = body.querySelector('select') ? body.querySelector('select').value : 'none';
            const data = await api('/api/rooms', { method: 'POST', body: { kind: 'group', name: name || '新群組', member_ids: picked, auto_mode: auto, default_bot_id: picked[0] } });
            closeModal(); await refreshRooms(); openRoom(data.room.id);
          }
        } catch (_) {}
      });
      actions.appendChild(cancel); actions.appendChild(create);
      body.appendChild(actions);
    }

    tabDirect.addEventListener('click', () => { mode = 'direct'; tabDirect.classList.add('active'); tabGroup.classList.remove('active'); renderBody(); });
    tabGroup.addEventListener('click', () => { mode = 'group'; tabGroup.classList.add('active'); tabDirect.classList.remove('active'); renderBody(); });
    renderBody();
    openModal(modal);
  }

  /* ---------------- room settings ---------------- */
  function openRoomMenu() {
    if (!state.room) return;
    state.modalCleanup = null;
    const room = state.room;
    const modal = el('div');
    modal.appendChild(el('h3', '', room.kind === 'group' ? '群組設定' : '對話設定'));
    const form = el('div', 'form-grid');
    if (room.kind === 'group') {
      form.appendChild(field('群組名稱', inputEl('room-title-input', room.name, { maxlength: 60 })));
      const autoWrap = el('div', 'field');
      autoWrap.appendChild(el('span', '', '沒被 @ 點名時'));
      const radioList = el('div', 'radio-list');
      const radios = {};
      [['none', '不自動回', '只有 @ 點名時才回覆（預設，最省額度）'],
       ['default', '指定預設成員回', '由下面選定的成員負責回覆'],
       ['all', '全員輪流回', '每位成員依序各回一次'],
       ['discuss', '自動討論（全員 2 輪）', '每位成員依序發言兩輪，第二輪會接續、補充或反駁前面的觀點']].forEach(([v, label, desc]) => {
        const item = el('label', 'radio-item');
        const r = el('input'); r.type = 'radio'; r.name = 'auto-mode'; r.value = v;
        r.checked = (room.auto_mode || 'none') === v;
        radios[v] = r;
        item.appendChild(r);
        const txt = el('div');
        txt.appendChild(el('div', 'label', label));
        txt.appendChild(el('div', 'desc', desc));
        item.appendChild(txt);
        radioList.appendChild(item);
      });
      autoWrap.appendChild(radioList);
      form.appendChild(autoWrap);

      const defField = el('label', 'field');
      defField.appendChild(el('span', '', '預設回覆成員'));
      const defSel = el('select');
      defSel.classList.add('default-bot');
      (room.members || []).forEach((b) => {
        const o = el('option', '', b.name); o.value = b.id;
        if (b.id === room.default_bot_id) o.selected = true;
        defSel.appendChild(o);
      });
      defField.appendChild(defSel);
      form.appendChild(defField);

      const memberField = el('div', 'field');
      memberField.appendChild(el('span', '', '成員'));
      const list = el('div', 'member-pick');
      state.bots.filter((b) => b.enabled).forEach((b) => {
        const lab = el('label');
        const cb = el('input'); cb.type = 'checkbox'; cb.value = b.id;
        cb.checked = (room.member_ids || []).includes(b.id);
        const av = el('span', 'avatar tiny', b.emoji || '🤖');
        av.style.background = alpha(b.color, 0.18); av.style.color = b.color;
        lab.appendChild(cb); lab.appendChild(av); lab.appendChild(el('span', '', b.name));
        list.appendChild(lab);
      });
      memberField.appendChild(list);
      form.appendChild(memberField);
    } else {
      form.appendChild(el('p', 'sub', '私人對話。若要加入更多 AI，請建立群組。'));
    }
    modal.appendChild(form);

    const actions = el('div', 'form-actions');
    const del = el('button', 'btn danger small', '刪除對話');
    del.type = 'button';
    del.addEventListener('click', async () => {
      if (!confirm('確定刪除這個對話？訊息會一併刪除。')) return;
      try {
        await api(`/api/rooms/${room.id}`, { method: 'DELETE' });
        closeModal(); closeChatOnMobile(); await refreshRooms();
        toast('已刪除對話');
      } catch (_) {}
    });
    actions.appendChild(del);
    const cancel = el('button', 'btn ghost', '取消'); cancel.type = 'button'; cancel.addEventListener('click', closeModal);
    actions.appendChild(cancel);
    if (room.kind === 'group') {
      const save = el('button', 'btn primary', '儲存'); save.type = 'button';
      save.addEventListener('click', async () => {
        const picked = [...modal.querySelectorAll('.member-pick input:checked')].map((c) => c.value);
        if (!picked.length) return toast('至少需要一位成員');
        const auto = modal.querySelector('input[name="auto-mode"]:checked');
        const body = {
          name: modal.querySelector('.room-title-input').value.trim() || '未命名群組',
          auto_mode: auto ? auto.value : 'none',
          default_bot_id: modal.querySelector('.default-bot').value,
          member_ids: picked,
        };
        try {
          const data = await api(`/api/rooms/${room.id}`, { method: 'PATCH', body });
          state.room = data.room;
          const i = state.rooms.findIndex((r) => r.id === room.id);
          if (i >= 0) state.rooms[i] = data.room;
          closeModal(); renderHeader(); renderRoomList(); toast('已儲存');
        } catch (_) {}
      });
      actions.appendChild(save);
    }
    modal.appendChild(actions);
    openModal(modal);
  }

  /* ---------------- 定時討論 ---------------- */
  // 一個排程＝一句送進聊天室的話＋一張時間表。時間到後端會用跟手動送出完全
  // 相同的流程（add_user_message → turn），所以 @all、自動討論、歷史與 SSE 都一樣。
  async function fetchSchedules(roomId) {
    try {
      const data = await api(`/api/rooms/${roomId}/schedules`, { silent: true });
      return data.schedules || [];
    } catch (_) { return null; }
  }

  async function refreshScheduleBadge() {
    const btn = $('#btn-schedule');
    if (!btn) return;
    if (!state.room) { btn.classList.remove('has-schedules'); return; }
    const list = await fetchSchedules(state.room.id);
    // 已結束（超過截止日期）的排程不留小圓點，它已經不會再跑了。
    const active = (list || []).filter((s) => s.enabled && s.next_run_at && !s.expired).length;
    btn.classList.toggle('has-schedules', active > 0);
    btn.title = active ? `定時討論（${active} 個啟用）` : '定時討論';
  }

  function nextRunText(iso) {
    const d = new Date(iso);
    if (!iso || Number.isNaN(d.getTime())) return '';
    const pad = (n) => String(n).padStart(2, '0');
    const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    const now = new Date();
    const dayOf = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
    const days = Math.round((dayOf(d) - dayOf(now)) / 86400000);
    if (days === 0) return `今天 ${hm}`;
    if (days === 1) return `明天 ${hm}`;
    if (days > 1 && days < 7) return `週${'日一二三四五六'[d.getDay()]} ${hm}`;
    return `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
  }

  function scheduleMetaText(s) {
    const bits = [];
    if (s.expired) bits.push('已超過截止日期');
    else if (s.enabled && s.next_run_at) bits.push('下次 ' + nextRunText(s.next_run_at));
    else if (!s.enabled) bits.push('已暫停');
    if (s.last_status === 'running') bits.push('執行中');
    else if (s.last_status === 'error') bits.push('上次失敗：' + (s.last_error || '錯誤'));
    else if (s.last_status === 'skipped') bits.push('上次略過');
    else if (s.last_status === 'ok' && s.last_run_at) bits.push('上次 ' + nextRunText(s.last_run_at) + ' 正常');
    return bits.join(' ・ ');
  }

  function scheduleBadge(s) {
    if (s.expired) return ['off', '已結束'];
    return s.enabled ? ['on', '啟用'] : ['off', '暫停'];
  }

  function scheduleRow(s) {
    const row = el('div', 'sched-row');
    const main = el('div', 'sched-main');
    const title = el('div', 'sched-title');
    title.appendChild(el('span', '', s.summary || '—'));
    const [badgeClass, badgeText] = scheduleBadge(s);
    title.appendChild(el('span', 'sched-badge ' + badgeClass, badgeText));
    main.appendChild(title);
    const text = ((s.name ? s.name + '：' : '') + (s.prompt || '')).trim();
    main.appendChild(el('div', 'sched-prompt', text.length > 120 ? text.slice(0, 120) + '…' : text));
    const meta = scheduleMetaText(s);
    if (meta) main.appendChild(el('div', 'sched-meta' + (s.last_status === 'error' ? ' bad' : ''), meta));
    row.appendChild(main);

    const acts = el('div', 'sched-acts');
    const run = el('button', 'btn small', '▶');
    run.type = 'button';
    run.title = '立即執行一次（不會改下次時間）';
    run.addEventListener('click', async () => {
      run.disabled = true;
      run.textContent = '…';
      try {
        await api(`/api/schedules/${s.id}/run`, { method: 'POST', silent: true });
        toast('已送出，回覆會出現在聊天室', 4000);
      } catch (err) {
        toast((err.message || '執行失敗').slice(0, 45), 5000);
      } finally {
        run.disabled = false;
        run.textContent = '▶';
      }
      await renderSchedulesModal();
    });
    const toggle = el('button', 'btn small', s.enabled ? '暫停' : '啟用');
    toggle.type = 'button';
    // 已結束的排程不再給「暫停／啟用」：它已經沒有下一次，重新啟用也只會再判定為結束。
    if (s.expired) toggle.hidden = true;
    toggle.addEventListener('click', async () => {
      toggle.disabled = true;
      try {
        await api(`/api/schedules/${s.id}`, { method: 'PATCH', body: { enabled: !s.enabled }, silent: true });
        toast(s.enabled ? '已暫停這個排程' : '已啟用這個排程');
      } catch (err) {
        toast((err.message || '切換失敗').slice(0, 45), 5000);
      }
      await renderSchedulesModal();
      await refreshScheduleBadge();
    });
    const edit = el('button', 'btn small', '編輯');
    edit.type = 'button';
    edit.addEventListener('click', () => openScheduleForm(s));
    const del = el('button', 'btn small danger', '刪除');
    del.type = 'button';
    del.addEventListener('click', async () => {
      if (!confirm('確定刪除這個定時討論？')) return;
      try {
        await api(`/api/schedules/${s.id}`, { method: 'DELETE', silent: true });
        toast('已刪除');
      } catch (err) {
        toast((err.message || '刪除失敗').slice(0, 45), 5000);
      }
      await renderSchedulesModal();
      await refreshScheduleBadge();
    });
    [run, toggle, edit, del].forEach((b) => acts.appendChild(b));
    row.appendChild(acts);
    return row;
  }

  async function renderSchedulesModal() {
    const room = state.room;
    if (!room) return;
    const list = await fetchSchedules(room.id);
    const modal = el('div');
    modal.appendChild(el('h3', '', '⏰ 定時討論'));
    modal.appendChild(el('p', 'sub', '時間到會自動把內容送進這個聊天室，回覆就跟平常一樣。時間以台北／上海（UTC+8）計算。'));
    const box = el('div', 'sched-list');
    if (!list) box.appendChild(el('div', 'sched-empty', '讀不到排程，請稍後再試。'));
    else if (!list.length) box.appendChild(el('div', 'sched-empty', '還沒有排程。'));
    (list || []).forEach((s) => box.appendChild(scheduleRow(s)));
    modal.appendChild(box);

    const actions = el('div', 'form-actions');
    const close = el('button', 'btn ghost', '關閉');
    close.type = 'button';
    close.addEventListener('click', closeModal);
    const add = el('button', 'btn primary', '＋ 新增定時');
    add.type = 'button';
    add.addEventListener('click', () => openScheduleForm(null));
    actions.appendChild(close);
    actions.appendChild(add);
    modal.appendChild(actions);
    openModal(modal);
  }

  function openSchedules() {
    if (!state.room) return;
    state.modalCleanup = null;
    renderSchedulesModal();
  }

  function openScheduleForm(existing) {
    const room = state.room;
    if (!room) return;
    state.modalCleanup = null;
    const isNew = !existing;
    const s = existing || {
      prompt: room.kind === 'group' ? '@all ' : '', name: '',
      schedule_type: 'daily', time_hhmm: '09:00', weekdays: [1, 2, 3, 4, 5],
      interval_minutes: 60, enabled: true,
      window_start_hhmm: '', window_end_hhmm: '', start_date: '', end_date: '',
    };
    const modal = el('div');
    modal.appendChild(el('h3', '', isNew ? '新增定時討論' : '編輯定時討論'));
    modal.appendChild(el('p', 'sub', '時間到就把內容送進聊天室，AI 依這個聊天室原本的規則回覆。'));
    const form = el('div', 'form-grid');

    const promptField = el('label', 'field');
    promptField.appendChild(el('span', '', '送進聊天室的內容'));
    const promptArea = el('textarea', 'sched-prompt-input');
    promptArea.rows = 3;
    promptArea.value = s.prompt || '';
    promptArea.placeholder = room.kind === 'group' ? '@all 討論今天重點' : '例如：整理今天要做的三件事';
    promptField.appendChild(promptArea);
    promptField.appendChild(el('p', 'form-note', room.kind === 'group'
      ? '群組要用 @all 或 @成員，否則沒有人會回覆。'
      : '這一句會以你的身分送進對話。'));
    form.appendChild(promptField);

    form.appendChild(field('名稱（選填）', inputEl('sched-name-input', s.name || '',
      { maxlength: 60, placeholder: '例如：盤前討論' })));

    const typeField = el('label', 'field');
    typeField.appendChild(el('span', '', '重複方式'));
    const typeSel = el('select', 'sched-type');
    [['daily', '每天'], ['weekdays', '週一到週五'], ['weekly', '每週指定日'],
     ['interval', '每隔幾分鐘']].forEach(([v, label]) => {
      const o = el('option', '', label);
      o.value = v;
      if ((s.schedule_type || 'daily') === v) o.selected = true;
      typeSel.appendChild(o);
    });
    typeField.appendChild(typeSel);
    form.appendChild(typeField);

    const timeField = el('label', 'field');
    timeField.appendChild(el('span', '', '時間'));
    const timeInput = el('input', 'sched-time');
    timeInput.type = 'time';
    timeInput.value = s.time_hhmm || '09:00';
    timeField.appendChild(timeInput);
    form.appendChild(timeField);

    const weekField = el('div', 'field');
    weekField.appendChild(el('span', '', '星期'));
    const weekWrap = el('div', 'sched-weekdays');
    const dayBoxes = [];
    ['一', '二', '三', '四', '五', '六', '日'].forEach((label, i) => {
      const day = i + 1;
      const lab = el('label');
      const cb = el('input');
      cb.type = 'checkbox';
      cb.value = String(day);
      cb.checked = (s.weekdays || []).includes(day);
      lab.appendChild(cb);
      lab.appendChild(el('span', '', label));
      dayBoxes.push(cb);
      weekWrap.appendChild(lab);
    });
    weekField.appendChild(weekWrap);
    form.appendChild(weekField);

    const intervalField = el('label', 'field');
    intervalField.appendChild(el('span', '', '間隔（分鐘）'));
    const intervalInput = el('input', 'sched-interval');
    intervalInput.type = 'number';
    intervalInput.min = '1';
    intervalInput.max = '1440';
    intervalInput.inputMode = 'numeric';
    intervalInput.value = String(s.interval_minutes || 60);
    intervalField.appendChild(intervalInput);
    form.appendChild(intervalField);

    // 執行日（只在「每隔幾分鐘」時出現）：每天／上班日（週一到週五）／自選星期。
    // 舊資料 weekdays 是空的＝每天；週一到週五等同上班日，其餘當自選。
    const intDayField = el('div', 'field sched-int-day');
    intDayField.appendChild(el('span', '', '執行日'));
    const intDayChips = el('div', 'sched-daymode');
    const intDayWrap = el('div', 'sched-weekdays sched-int-days');
    const intDayBoxes = [];
    const initialDays = (s.weekdays || []).slice().sort((a, b) => a - b);
    let intDayMode = 'all';
    // 只有原本就是間隔模式的排程才把舊的執行日還原；從每週／每天切過來時先當「每天」。
    if (!isNew && (s.schedule_type || 'daily') === 'interval' && initialDays.length) {
      intDayMode = initialDays.join(',') === '1,2,3,4,5' ? 'workdays' : 'custom';
    }
    [['all', '每天'], ['workdays', '上班日（週一到週五）'], ['custom', '自選星期']]
      .forEach(([value, label]) => {
        const chip = el('button', 'sched-daymode-chip', label);
        chip.type = 'button';
        chip.dataset.mode = value;
        chip.addEventListener('click', () => { intDayMode = value; syncDayMode(); });
        intDayChips.appendChild(chip);
      });
    ['一', '二', '三', '四', '五', '六', '日'].forEach((label, i) => {
      const day = i + 1;
      const lab = el('label');
      const cb = el('input');
      cb.type = 'checkbox';
      cb.value = String(day);
      cb.checked = initialDays.length ? initialDays.includes(day) : true;
      lab.appendChild(cb);
      lab.appendChild(el('span', '', label));
      intDayBoxes.push(cb);
      intDayWrap.appendChild(lab);
    });
    intDayField.appendChild(intDayChips);
    intDayField.appendChild(intDayWrap);
    intDayField.appendChild(el('p', 'form-note',
      '上班日＝週一到週五。例如「上班日 09:00–13:30 每 60 分鐘」，週六日不跑。'));
    form.appendChild(intDayField);

    // 有效區間（選填）：限制這個排程只能在某些時段／日期內執行。
    const winBox = el('div', 'sched-window');
    winBox.appendChild(el('div', 'sched-window-head', '有效區間（選填，留空不限）'));
    const winTimeRow = el('div', 'sched-window-row');
    const winStartField = el('label', 'field');
    winStartField.appendChild(el('span', '', '每日開始時間'));
    const winStart = el('input', 'sched-win-start');
    winStart.type = 'time';
    winStart.value = s.window_start_hhmm || '';
    winStartField.appendChild(winStart);
    const winEndField = el('label', 'field');
    winEndField.appendChild(el('span', '', '每日結束時間'));
    const winEnd = el('input', 'sched-win-end');
    winEnd.type = 'time';
    winEnd.value = s.window_end_hhmm || '';
    winEndField.appendChild(winEnd);
    winTimeRow.appendChild(winStartField);
    winTimeRow.appendChild(winEndField);
    winBox.appendChild(winTimeRow);

    const winDateRow = el('div', 'sched-window-row');
    const startDateField = el('label', 'field');
    startDateField.appendChild(el('span', '', '開始日期'));
    const startDate = el('input', 'sched-start-date');
    startDate.type = 'date';
    startDate.value = s.start_date || '';
    startDateField.appendChild(startDate);
    const endDateField = el('label', 'field');
    endDateField.appendChild(el('span', '', '結束日期'));
    const endDate = el('input', 'sched-end-date');
    endDate.type = 'date';
    endDate.value = s.end_date || '';
    endDateField.appendChild(endDate);
    winDateRow.appendChild(startDateField);
    winDateRow.appendChild(endDateField);
    winBox.appendChild(winDateRow);
    winBox.appendChild(el('p', 'form-note',
      '例：只在 09:00～13:30、12/15～12/20 之間執行；跨夜時段可填 21:30～04:00。'));
    form.appendChild(winBox);

    const enabledField = el('label', 'radio-item');
    const enabledCb = el('input');
    enabledCb.type = 'checkbox';
    enabledCb.classList.add('sched-enabled');
    enabledCb.checked = s.enabled !== false;
    enabledField.appendChild(enabledCb);
    const enabledText = el('div');
    enabledText.appendChild(el('div', 'label', '啟用這個排程'));
    enabledText.appendChild(el('div', 'desc', '停用後時間到不會送訊息，排程會留著。'));
    enabledField.appendChild(enabledText);
    form.appendChild(enabledField);
    modal.appendChild(form);

    function syncType() {
      const t = typeSel.value;
      timeField.classList.toggle('hidden', t === 'interval');
      weekField.classList.toggle('hidden', t !== 'weekly');
      intervalField.classList.toggle('hidden', t !== 'interval');
      intDayField.classList.toggle('hidden', t !== 'interval');
    }
    typeSel.addEventListener('change', syncType);
    syncType();

    function syncDayMode() {
      Array.from(intDayChips.children).forEach((chip) => {
        chip.classList.toggle('on', chip.dataset.mode === intDayMode);
      });
      intDayWrap.classList.toggle('hidden', intDayMode !== 'custom');
    }
    syncDayMode();

    function intervalWeekdays() {
      if (intDayMode === 'workdays') return [1, 2, 3, 4, 5];
      if (intDayMode === 'all') return [];
      return intDayBoxes.filter((cb) => cb.checked).map((cb) => Number(cb.value));
    }

    const actions = el('div', 'form-actions');
    const back = el('button', 'btn ghost', '取消');
    back.type = 'button';
    back.addEventListener('click', () => renderSchedulesModal());
    const save = el('button', 'btn primary', isNew ? '新增' : '儲存');
    save.type = 'button';
    save.addEventListener('click', async () => {
      const type = typeSel.value;
      const payload = {
        prompt: promptArea.value.trim(),
        name: (modal.querySelector('.sched-name-input').value || '').trim(),
        schedule_type: type,
        time_hhmm: timeInput.value || '09:00',
        // 每種重複方式只送自己的星期設定，免得切換方式後留下上一個的日期。
        weekdays: type === 'weekly'
          ? dayBoxes.filter((cb) => cb.checked).map((cb) => Number(cb.value))
          : (type === 'interval' ? intervalWeekdays() : []),
        interval_minutes: Number(intervalInput.value || 60),
        window_start_hhmm: winStart.value || '',
        window_end_hhmm: winEnd.value || '',
        start_date: startDate.value || '',
        end_date: endDate.value || '',
        enabled: enabledCb.checked,
      };
      if (!payload.prompt) return toast('請輸入內容');
      if (payload.schedule_type === 'weekly' && !payload.weekdays.length) return toast('請選至少一天');
      if (payload.schedule_type === 'interval' && intDayMode === 'custom'
          && !payload.weekdays.length) return toast('請選至少一天');
      if (payload.window_start_hhmm && payload.window_end_hhmm
          && payload.window_start_hhmm === payload.window_end_hhmm) {
        return toast('開始與結束時間不可相同');
      }
      if (payload.start_date && payload.end_date && payload.end_date < payload.start_date) {
        return toast('結束日期不可早於開始日期');
      }
      save.disabled = true;
      try {
        if (isNew) {
          await api(`/api/rooms/${room.id}/schedules`, { method: 'POST', body: payload, silent: true });
          toast('已新增定時討論');
        } else {
          await api(`/api/schedules/${existing.id}`, { method: 'PATCH', body: payload, silent: true });
          toast('已儲存');
        }
        await renderSchedulesModal();
        await refreshScheduleBadge();
      } catch (err) {
        toast((err.message || '儲存失敗').slice(0, 45), 5000);
      } finally {
        save.disabled = false;
      }
    });
    actions.appendChild(back);
    actions.appendChild(save);
    modal.appendChild(actions);
    openModal(modal);
    setTimeout(() => promptArea.focus(), 30);
  }

  /* ---------------- modal plumbing ---------------- */
  function openModal(node) {
    const wrap = $('#modal');
    wrap.textContent = '';
    wrap.appendChild(node);
    $('#modal-backdrop').classList.remove('hidden');
  }
  function modalIsOpen() {
    const backdrop = $('#modal-backdrop');
    return !!backdrop && !backdrop.classList.contains('hidden');
  }
  function closeModal() {
    $('#modal-backdrop').classList.add('hidden');
    // 關掉就把內容清空：留在 DOM 裡的舊節點會讓「彈窗還開著嗎」的判斷誤觸發
    // （例如 schedules.changed 看到殘留的 .sched-list 又把清單彈出來）。
    $('#modal').textContent = '';
    const cleanup = state.modalCleanup;
    state.modalCleanup = null;
    if (cleanup) { try { cleanup(); } catch (_) {} }
  }
  $('#modal-backdrop').addEventListener('click', (ev) => { if (ev.target === $('#modal-backdrop')) closeModal(); });
  document.addEventListener('keydown', (ev) => {
    if (ev.key !== 'Escape') return;
    if (!$('#lightbox').classList.contains('hidden')) { closeLightbox(); return; }
    closeModal();
    hideMention();
    if (!$('#password-screen').classList.contains('hidden')) closePasswordPage();
  });

  /* ---------------- misc UI ---------------- */
  function shortTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }
  function dayLabel(iso) {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    const today = new Date();
    const sameDay = d.toDateString() === today.toDateString();
    if (sameDay) return '今天';
    const yesterday = new Date(today.getTime() - 86400000);
    if (d.toDateString() === yesterday.toDateString()) return '昨天';
    return d.toLocaleDateString();
  }
  function alpha(hex, a) {
    if (!/^#[0-9a-f]{6}$/i.test(hex || '')) return `rgba(124,108,255,${a})`;
    const r = parseInt(hex.slice(1, 3), 16), g = parseInt(hex.slice(3, 5), 16), b = parseInt(hex.slice(5, 7), 16);
    return `rgba(${r},${g},${b},${a})`;
  }

  /* ---------------- events ---------------- */
  $('#btn-new-chat').addEventListener('click', openNewChat);
  $('#btn-settings').addEventListener('click', openSettings);
  $('#btn-settings-close').addEventListener('click', closeSettings);
  $('#btn-add-bot').addEventListener('click', () => openBotModal(null));
  $('#btn-back').addEventListener('click', closeChatOnMobile);
  $('#btn-room-menu').addEventListener('click', openRoomMenu);
  $('#btn-schedule').addEventListener('click', openSchedules);
  $('#chat-title-btn').addEventListener('click', openRoomMenu);
  $('#room-search').addEventListener('input', renderRoomList);
  $('#btn-status').addEventListener('click', openSettings);
  $('#btn-logout').addEventListener('click', async () => {
    try { await api('/api/logout', { method: 'POST' }); } catch (_) {}
    location.reload();
  });

  $('#btn-password-page').addEventListener('click', openPasswordPage);
  $('#btn-password-back').addEventListener('click', closePasswordPage);

  $('#password-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const btn = $('#pw-submit');
    const errNode = $('#pw-error');
    const okNode = $('#pw-success');
    const wasEnabled = passwordEnabled();
    const current = $('#pw-current').value;
    const next = $('#pw-new').value;
    const confirm = $('#pw-confirm').value;
    errNode.textContent = '';
    okNode.classList.add('hidden');
    if (next !== confirm) { errNode.textContent = '兩次輸入的新密碼不一致。'; return; }
    if (next.length < 6) { errNode.textContent = '新密碼至少需要 6 碼。'; return; }
    if (wasEnabled && !current) { errNode.textContent = '請先輸入目前密碼。'; return; }
    btn.disabled = true;
    const label = btn.textContent;
    btn.textContent = '儲存中…';
    try {
      await api('/api/change-password', {
        method: 'POST', silent: true, sessionExpiry: false,
        body: { current_password: current, new_password: next, confirm_password: confirm },
      });
      $('#password-form').reset();
      try { state.me = await api('/api/me', { silent: true }); } catch (_) {}
      renderPasswordPage();
      okNode.textContent = wasEnabled
        ? '已更新登入密碼，下次登入請使用新密碼。'
        : '已設定登入密碼，之後開啟 MuseHub 或用手機連進來都要先輸入密碼。';
      okNode.classList.remove('hidden');
      toast(wasEnabled ? '登入密碼已更新' : '登入密碼已設定');
    } catch (err) {
      errNode.textContent = err.message || '儲存失敗，請稍後再試。';
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  });
  $('#btn-stop').addEventListener('click', async () => {
    if (!state.room) return;
    try { await api(`/api/rooms/${state.room.id}/stop`, { method: 'POST' }); toast('已送出停止'); } catch (_) {}
  });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') syncForeground();
  });
  window.addEventListener('pageshow', () => syncForeground());
  window.addEventListener('focus', () => syncForeground());

  const lanToggle = $('#lan-toggle');
  if (lanToggle) lanToggle.addEventListener('change', (ev) => toggleLan(!!ev.target.checked));
  const lanCopy = $('#lan-copy');
  if (lanCopy) lanCopy.addEventListener('click', async () => {
    const url = state.lan && state.lan.lan_url;
    if (!url) return;
    try {
      await navigator.clipboard.writeText(url);
      toast('已複製網址');
    } catch (_) {
      toast(url, 7000);  // clipboard blocked: show it so it can be typed
    }
  });
  $('#btn-discuss').addEventListener('click', async () => {
    const room = state.room;
    if (!room || room.kind !== 'group') return;
    const isOn = (room.auto_mode || 'none') === 'discuss';
    if (isOn) {
      const prev = state.discussPrev.get(room.id);
      state.discussPrev.delete(room.id);
      await setAutoMode(room.id, prev && prev !== 'discuss' ? prev : 'none');
    } else {
      state.discussPrev.set(room.id, room.auto_mode || 'none');
      await setAutoMode(room.id, 'discuss');
    }
  });

  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  }

  boot();
})();
