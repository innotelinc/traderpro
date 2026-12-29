/* TraderPro Terminal: shared helpers, state, API client, shell. */
(() => {
  'use strict';

  const TP = {};
  window.TP = TP;

  function readToken() {
    try { return sessionStorage.getItem('tp_token') || ''; } catch (err) { return ''; }
  }
  function writeToken(value) {
    try {
      if (value) sessionStorage.setItem('tp_token', value);
      else sessionStorage.removeItem('tp_token');
    } catch (err) { /* storage can be blocked; keep in memory only */ }
  }

  function readTradingMode() {
    try { return localStorage.getItem('tp_trading_mode') === 'live' ? 'live' : 'paper'; } catch (err) { return 'paper'; }
  }

  const state = {
    token: readToken(),
    mode: readTradingMode(),
    summary: null,
    portfolio: null,
    overviewQuotes: null,
    overviewLive: null,
    view: 'overview',
    marketPick: null,
    markets: {
      scope: 'all', quotes: [], errors: [], asOf: null, search: '', searchResults: [], searching: false,
      chartSymbol: null, chartClass: null, chartName: '', timeframe: null, chart: null, chartKey: '',
    },
    sniper: { scan: null, history: [], rejectedOpen: false },
    automation: { rules: [], runs: [], editingRule: null, runningId: null },
    options: { loaded: false, list: [], current: null, pending: null, data: null, side: 'all', expiration: null, expirations: [], reqKey: '' },
    research: null,
    researchReport: null,
    live: { overview: null, loading: false },
    connections: null,
    connectionsMsg: null,
    correlation: null,
    ticketPreview: null,
  };
  TP.state = state;
  TP.loaders = {};
  TP.viewNames = ['overview', 'sniper', 'live', 'markets', 'options', 'automation', 'portfolio', 'risk', 'research', 'connections'];

  // ---------------------------------------------------------------- DOM/format helpers
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  TP.$ = $;
  TP.$$ = $$;

  const ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  function esc(value) {
    return String(value === null || value === undefined ? '' : value).replace(/[&<>"']/g, (ch) => ESC_MAP[ch]);
  }
  TP.esc = esc;

  function num(value) {
    if (value === null || value === undefined || value === '') return null;
    const x = typeof value === 'number' ? value : parseFloat(value);
    return Number.isFinite(x) ? x : null;
  }
  TP.num = num;

  function fmtNum(value, digits) {
    const x = num(value);
    if (x === null) return '—';
    const d = digits === undefined ? 2 : digits;
    return x.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
  }
  TP.fmtNum = fmtNum;

  function fmtInt(value) {
    const x = num(value);
    return x === null ? '—' : Math.round(x).toLocaleString('en-US');
  }
  TP.fmtInt = fmtInt;

  function fmtMoney(value, digits, signed) {
    const x = num(value);
    if (x === null) return '—';
    const d = digits === undefined ? 2 : digits;
    const abs = Math.abs(x).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
    if (x < 0) return '-$' + abs;
    return (signed && x > 0 ? '+$' : '$') + abs;
  }
  TP.fmtMoney = fmtMoney;

  function fmtPct(value, digits, signed) {
    const x = num(value);
    if (x === null) return '—';
    const d = digits === undefined ? 2 : digits;
    const v = x * 100;
    const text = v.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
    const sign = signed === false ? '' : (v > 0 ? '+' : '');
    return sign + text + '%';
  }
  TP.fmtPct = fmtPct;

  function fmtPrice(value) {
    const x = num(value);
    if (x === null) return '—';
    const a = Math.abs(x);
    const maxDigits = a >= 100 ? 2 : a >= 1 ? 3 : a >= 0.01 ? 5 : 7;
    return x.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: maxDigits });
  }
  TP.fmtPrice = fmtPrice;

  function fmtQty(value) {
    const x = num(value);
    if (x === null) return '—';
    return x.toLocaleString('en-US', { maximumFractionDigits: 8 });
  }
  TP.fmtQty = fmtQty;

  function fmtGreek(value, digits) {
    const x = num(value);
    if (x === null) return '—';
    const d = digits === undefined ? 4 : digits;
    return String(Number(x.toFixed(d)));
  }
  TP.fmtGreek = fmtGreek;

  function fmtCompact(value) {
    const x = num(value);
    if (x === null) return '—';
    const a = Math.abs(x);
    if (a >= 1e9) return (x / 1e9).toFixed(2) + 'B';
    if (a >= 1e6) return (x / 1e6).toFixed(2) + 'M';
    if (a >= 1e3) return (x / 1e3).toFixed(1) + 'K';
    return x.toLocaleString('en-US', { maximumFractionDigits: 2 });
  }
  TP.fmtCompact = fmtCompact;

  function fmtMoneyCompact(value) {
    const x = num(value);
    if (x === null) return '—';
    return (x < 0 ? '-$' : '$') + fmtCompact(Math.abs(x));
  }
  TP.fmtMoneyCompact = fmtMoneyCompact;

  function fmtVolPts(value) {
    const x = num(value);
    if (x === null) return '—';
    const v = x * 100;
    return (v > 0 ? '+' : '') + v.toFixed(1) + ' pts';
  }
  TP.fmtVolPts = fmtVolPts;

  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  function toDate(value) {
    if (value === null || value === undefined || value === '') return null;
    if (typeof value === 'number') {
      const d = new Date(Math.abs(value) < 1e12 ? value * 1000 : value);
      return isNaN(d.getTime()) ? null : d;
    }
    const s = String(value);
    if (/^\d+$/.test(s)) {
      const n = Number(s);
      const d = new Date(n < 1e12 ? n * 1000 : n);
      return isNaN(d.getTime()) ? null : d;
    }
    const d = new Date(s);
    return isNaN(d.getTime()) ? null : d;
  }
  TP.toDate = toDate;

  function pad2(n) { return String(n).padStart(2, '0'); }

  function fmtTs(value) {
    const d = toDate(value);
    if (!d) return '—';
    return MONTHS[d.getMonth()] + ' ' + pad2(d.getDate()) + ' ' + pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }
  TP.fmtTs = fmtTs;

  function fmtShortTs(value) {
    const d = toDate(value);
    if (!d) return '—';
    return pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()) + ' ' + pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }
  TP.fmtShortTs = fmtShortTs;

  function fmtDate(value) {
    const d = toDate(value);
    if (!d) return '—';
    return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
  }
  TP.fmtDate = fmtDate;

  // Option expiries are calendar dates, not instants. The server sends stock expiries as
  // midnight UTC (or a UTC instant on the expiry date), so format them in UTC; a local-time
  // format moves the date one day back for viewers west of UTC.
  function fmtDateUTC(value) {
    const d = toDate(value);
    if (!d) return '—';
    return d.getUTCFullYear() + '-' + pad2(d.getUTCMonth() + 1) + '-' + pad2(d.getUTCDate());
  }
  TP.fmtDateUTC = fmtDateUTC;

  function safeUrl(value) {
    const s = String(value || '');
    return /^https?:\/\//i.test(s) ? s : null;
  }
  TP.safeUrl = safeUrl;

  function humanize(key) {
    return String(key || '').replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
  }
  TP.humanize = humanize;

  // ---------------------------------------------------------------- badge builders
  function statusBadge(status) {
    const s = String(status || '').toLowerCase();
    let cls = 'badge-info';
    if (['ok', 'filled', 'approved', 'submitted', 'armed'].includes(s)) cls = 'badge-ok';
    else if (['partial', 'open', 'would_rest', 'warn', 'paused', 'unknown'].includes(s)) cls = 'badge-warn';
    else if (['error', 'rejected', 'failed', 'blocked', 'halted'].includes(s)) cls = 'badge-error';
    else if (['skipped', 'idle', 'not started', 'never run', 'cancelled'].includes(s)) cls = 'badge-neutral';
    return '<span class="badge ' + cls + '">' + esc(status || 'unknown') + '</span>';
  }
  TP.statusBadge = statusBadge;

  function biasBadge(bias) {
    const b = String(bias || '').toUpperCase();
    if (b === 'LONG') return '<span class="badge badge-long">LONG</span>';
    if (b === 'SHORT') return '<span class="badge badge-short">SHORT</span>';
    return '<span class="badge badge-neutral">' + esc(b || 'NEUTRAL') + '</span>';
  }
  TP.biasBadge = biasBadge;

  function sideBadge(side) {
    const s = String(side || '').toLowerCase();
    if (s === 'buy') return '<span class="badge badge-long">BUY</span>';
    if (s === 'sell') return '<span class="badge badge-short">SELL</span>';
    return '<span class="badge badge-neutral">' + esc(s || '—') + '</span>';
  }
  TP.sideBadge = sideBadge;

  function gradeClass(grade) {
    const g = String(grade || 'D').toUpperCase();
    if (g === 'A+') return 'g-aplus';
    if (g === 'A') return 'g-a';
    if (g === 'B') return 'g-b';
    if (g === 'C') return 'g-c';
    return 'g-d';
  }
  TP.gradeClass = gradeClass;

  function gradeBadge(grade) {
    const g = String(grade || 'D').toUpperCase();
    return '<span class="grade-badge ' + gradeClass(g) + '">' + esc(g) + '</span>';
  }
  TP.gradeBadge = gradeBadge;

  function scopeLabel(scope) {
    const map = { all: 'All markets', crypto: 'Crypto spot', stocks: 'Stocks & ETFs', options: 'Options underlyings' };
    return map[String(scope || '').toLowerCase()] || String(scope || '');
  }
  TP.scopeLabel = scopeLabel;

  function assetClassLabel(cls) {
    const map = { crypto: 'Crypto', stock: 'Stock', etf: 'ETF', crypto_option: 'Crypto option', stock_option: 'Stock option' };
    return map[String(cls || '').toLowerCase()] || String(cls || '');
  }
  TP.assetClassLabel = assetClassLabel;

  function kpiCard(label, value, sub, cls) {
    return '<div class="kpi"><div class="kpi-label">' + esc(label) + '</div>' +
      '<div class="kpi-value ' + (cls || '') + '">' + esc(value) + '</div>' +
      (sub ? '<div class="kpi-sub">' + esc(sub) + '</div>' : '') + '</div>';
  }
  TP.kpiCard = kpiCard;

  function statPill(label, value, cls) {
    return '<div class="stat-pill"><span class="l">' + esc(label) + '</span><span class="v ' + (cls || '') + '">' + esc(value) + '</span></div>';
  }
  TP.statPill = statPill;

  function stackRow(label, valueHtml) {
    return '<div class="stack-row"><span class="label">' + esc(label) + '</span><span class="value">' + valueHtml + '</span></div>';
  }
  TP.stackRow = stackRow;

  function emptyRow(colspan, text) {
    return '<tr><td colspan="' + Number(colspan) + '"><div class="empty">' + esc(text) + '</div></td></tr>';
  }
  TP.emptyRow = emptyRow;

  function newsHtml(items) {
    if (!Array.isArray(items) || !items.length) {
      return '<div class="empty">No stored news articles yet. Run the news pipeline to populate this panel.</div>';
    }
    return items.map((n) => {
      const score = num(n.sentiment);
      const rawLabel = String(n.sentiment_label || '').toLowerCase();
      let label = rawLabel || (score === null ? 'neutral' : score > 0.15 ? 'positive' : score < -0.15 ? 'negative' : 'neutral');
      let cls = 'neutral';
      if (label.indexOf('pos') === 0 || (score !== null && score > 0.15)) cls = 'pos';
      else if (label.indexOf('neg') === 0 || (score !== null && score < -0.15)) cls = 'neg';
      const url = safeUrl(n.url);
      const title = esc(n.title || '(untitled)');
      const link = url
        ? '<a class="news-title" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + title + '</a>'
        : '<span class="news-title">' + title + '</span>';
      return '<div class="news-item"><div class="news-time">' + esc(fmtShortTs(n.published_at)) + '</div>' +
        '<div>' + link + '<div class="news-source">' + esc(n.source || 'public RSS') + '</div></div>' +
        '<span class="sentiment ' + cls + '">' + esc(label) + '</span></div>';
    }).join('');
  }
  TP.newsHtml = newsHtml;

  function pulseHtml(pulse) {
    const p = pulse || {};
    const total = Number(p.total || 0);
    if (!total) return '<span class="chip chip-muted">No stored headlines yet</span>';
    const label = String(p.label || 'neutral');
    const cls = label === 'positive' ? 'pos' : label === 'negative' ? 'neg' : '';
    const avg = num(p.avg_sentiment);
    const chips = [
      '<span class="chip chip-muted">' + fmtInt(total) + ' headlines</span>',
      '<span class="chip chip-muted">Avg tone <strong class="' + cls + '">' + esc(avg === null ? '—' : avg.toFixed(2)) + '</strong> · ' + esc(label) + '</span>',
      '<span class="chip chip-green">Positive ' + fmtInt(p.positive) + '</span>',
      '<span class="chip chip-muted">Neutral ' + fmtInt(p.neutral) + '</span>',
      '<span class="chip chip-red">Negative ' + fmtInt(p.negative) + '</span>',
    ];
    const sources = p.sources || [];
    if (sources.length) {
      chips.push('<span class="chip chip-muted">Top sources: ' + esc(sources.slice(0, 3).map((s) => (s.source || '?') + ' (' + s.count + ')').join(', ')) + '</span>');
    }
    return chips.join('');
  }
  TP.pulseHtml = pulseHtml;

  // ---------------------------------------------------------------- API + toast + token modal
  let toastTimer = null;
  function toast(message, kind) {
    const el = $('#toast');
    if (!el) return;
    el.textContent = String(message || '');
    el.className = 'toast show ' + (kind === 'err' ? 'err' : kind === 'ok' ? 'ok' : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.className = 'toast'; }, 4600);
  }
  TP.toast = toast;

  async function api(path, options) {
    const opts = Object.assign({}, options || {});
    opts.headers = Object.assign({}, opts.headers || {});
    if (state.token) opts.headers['X-Desk-Token'] = state.token;
    if (opts.body && typeof opts.body !== 'string') {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.body);
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch (err) {
      throw new Error('Network error. Check that the server is running.');
    }
    const text = await res.text();
    let data = null;
    let validJson = true;
    if (text) { try { data = JSON.parse(text); } catch (err) { data = null; validJson = false; } }
    if (!res.ok) {
      const msg = data && data.error ? data.error : 'Request failed (' + res.status + ')';
      if (res.status === 403 && /admin token|DESK_ADMIN_TOKEN/i.test(msg)) openTokenModal();
      const error = new Error(msg);
      error.status = res.status;
      throw error;
    }
    if (!validJson) throw new Error('Server returned an invalid response.');
    return data;
  }
  TP.api = api;

  async function withBusy(btn, busyText, fn) {
    const original = btn ? btn.textContent : '';
    if (btn) { btn.disabled = true; btn.textContent = busyText; }
    try {
      return await fn();
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = original; }
    }
  }
  TP.withBusy = withBusy;

  function openTokenModal(message) {
    const modal = $('#modal');
    if (!modal) return;
    modal.hidden = false;
    const input = $('#token-input');
    if (input) { input.value = state.token || ''; setTimeout(() => { try { input.focus(); } catch (err) {} }, 20); }
    if (message) toast(message, 'err');
  }
  TP.openTokenModal = openTokenModal;

  function closeTokenModal() {
    const modal = $('#modal');
    if (modal) modal.hidden = true;
  }
  async function saveTokenFromModal() {
    const value = ($('#token-input').value || '').trim();
    state.token = value;
    writeToken(value);
    let summary;
    try {
      summary = await reloadSummary();
    } catch (err) {
      toast(err.message || String(err), 'err');
      return;
    }
    if (value && !((summary.write_access || {}).allowed)) {
      state.token = '';
      writeToken('');
      openTokenModal('Admin token was not accepted. Check DESK_ADMIN_TOKEN.');
      return;
    }
    closeTokenModal();
    toast(value ? 'Admin token accepted. Writes are unlocked for this tab.' : 'Token cleared.', 'ok');
    refreshCurrent().catch(() => {});
  }
  function clearTokenFromModal() {
    state.token = '';
    writeToken('');
    const input = $('#token-input');
    if (input) input.value = '';
    toast('Token cleared from this tab.', 'ok');
    reloadSummary().then(() => refreshCurrent()).catch(() => {});
  }

  // ---------------------------------------------------------------- shell + navigation
  function applyShell() {
    const s = state.summary;
    if (!s) return;
    const live = s.live || {};
    const paper = s.paper || {};
    const liveNav = $('#nav-live');
    if (liveNav) {
      const liveVisible = !!(live.submit_unlocked || live.armed || (live.configured && live.gate_ok));
      liveNav.hidden = !liveVisible;
      const liveTag = $('#nav-live-tag');
      if (liveTag) {
        liveTag.hidden = !live.armed;
        liveTag.textContent = live.armed ? (live.real_money ? 'LIVE' : 'ARMED') : '';
      }
    }
    const wa = s.write_access || {};

    const mode = state.mode === 'live' ? 'live' : 'paper';
    document.body.classList.toggle('mode-live', mode === 'live');
    document.body.classList.toggle('mode-paper', mode === 'paper');
    const paperBtn = $('#mode-paper-btn');
    if (paperBtn) {
      paperBtn.classList.toggle('active', mode === 'paper');
      paperBtn.setAttribute('aria-pressed', mode === 'paper' ? 'true' : 'false');
    }
    const liveBtn = $('#mode-live-btn');
    if (liveBtn) {
      liveBtn.classList.toggle('active', mode === 'live');
      liveBtn.setAttribute('aria-pressed', mode === 'live' ? 'true' : 'false');
      liveBtn.classList.toggle('live-ready', !!(live.submit_unlocked && live.armed));
    }
    const modeBadge = $('#mode-badge');
    if (modeBadge) {
      if (mode === 'live') {
        modeBadge.textContent = live.armed ? 'LIVE MODE' : 'LIVE MODE · NOT ARMED';
        modeBadge.className = 'badge ' + (live.armed ? 'badge-live' : 'badge-warn');
      } else {
        modeBadge.textContent = 'PAPER MODE';
        modeBadge.className = 'badge badge-paper';
      }
    }
    const liveBadge = $('#live-badge');
    if (liveBadge) {
      if (live.armed && live.real_money) { liveBadge.textContent = 'LIVE ARMED'; liveBadge.className = 'badge badge-live'; }
      else if (live.armed) { liveBadge.textContent = live.environment === 'paper' ? 'ALPACA PAPER ARMED' : 'SESSION ARMED'; liveBadge.className = 'badge badge-armed'; }
      else if (live.real_money) { liveBadge.textContent = 'LIVE READY · NOT ARMED'; liveBadge.className = 'badge badge-warn'; }
      else if (live.submit_unlocked && live.environment === 'paper') { liveBadge.textContent = 'ALPACA PAPER · NOT ARMED'; liveBadge.className = 'badge badge-info'; }
      else { liveBadge.textContent = 'LIVE LOCKED'; liveBadge.className = 'badge badge-locked'; }
    }
    const sideMode = $('#side-mode');
    if (sideMode) {
      if (mode === 'live') {
        sideMode.textContent = 'Live · ' + (live.broker_label || 'broker') + (live.armed ? ' · armed' : ' · not armed');
        sideMode.className = 'side-mode live';
      } else {
        sideMode.textContent = paper.exists && paper.halted ? 'Paper (halted by risk)' : 'Paper simulator';
        sideMode.className = 'side-mode';
      }
    }
    const sideLive = $('#side-live');
    if (sideLive) {
      const base = live.mode_label || 'Live broker locked';
      sideLive.textContent = live.armed ? base + ' · session armed' : base;
      sideLive.className = live.real_money && live.armed ? 'foot-muted neg' : 'foot-muted';
    }
    const tokenBtn = $('#token-btn');
    if (tokenBtn) tokenBtn.textContent = wa.allowed ? 'Admin token' : 'Unlock writes';
    const unlockBtn = $('#live-unlock-btn');
    if (unlockBtn) {
      unlockBtn.textContent = live.armed ? (live.real_money ? 'Live armed' : 'Session armed') : 'Unlock live trading';
      unlockBtn.className = 'btn ' + (live.armed ? 'btn-danger' : 'btn-ghost');
      unlockBtn.title = live.submit_unlocked
        ? 'Open the live trading unlock dialog for ' + (live.broker_label || 'the live broker')
        : 'View the server settings needed to unlock live trading';
    }

    const sniperCount = $('#nav-sniper-count');
    if (sniperCount) {
      const n = Number((s.sniper || {}).n_candidates || 0);
      sniperCount.hidden = !(s.sniper && s.sniper.last_scan_ts);
      sniperCount.textContent = String(n);
    }
    const autoCount = $('#nav-auto-count');
    if (autoCount) {
      const enabled = Number((s.automation || {}).enabled || 0);
      autoCount.hidden = enabled <= 0;
      autoCount.textContent = String(enabled);
    }
  }
  TP.applyShell = applyShell;

  // Dynamic symbol lookup datalist for any US stock/ETF or crypto input.
  const suggestTimers = new WeakMap();
  function attachSymbolSearch(input, list, opts) {
    if (!input || !list) return;
    const options = opts || {};
    let defaults = null;
    input.addEventListener('input', () => {
      const raw = String(input.value || '').trim();
      if (!raw || raw.includes(',')) {
        if (defaults !== null) list.innerHTML = defaults;
        return;
      }
      if (defaults === null) defaults = list.innerHTML;
      const timer = suggestTimers.get(input);
      if (timer) clearTimeout(timer);
      suggestTimers.set(input, setTimeout(async () => {
        try {
          const res = await api('/api/terminal/search?q=' + encodeURIComponent(raw));
          if (String(input.value || '').trim() !== raw) return;
          const items = (res.results || []).filter((r) => {
            const cls = String(r.asset_class || '').toLowerCase();
            if (cls === 'crypto') return options.allowCrypto !== false;
            return ['stock', 'etf'].includes(cls);
          }).slice(0, 12);
          if (!items.length) {
            list.innerHTML = '';
            return;
          }
          list.innerHTML = items.map((r) => {
            const cls = String(r.asset_class || '').toLowerCase();
            let value = String(r.symbol || '');
            if (cls === 'crypto' && options.cryptoStyle === 'dash') value = value.split('/')[0] + '-USD';
            const kind = cls === 'etf' ? 'ETF' : cls === 'crypto' ? 'Crypto' : 'Stock';
            return '<option value="' + esc(value) + '">' + esc((r.name || value) + ' · ' + kind + (r.exchange ? ' · ' + r.exchange : '')) + '</option>';
          }).join('');
        } catch (err) { /* keep existing suggestions on a failed lookup */ }
      }, 220));
    });
  }
  TP.attachSymbolSearch = attachSymbolSearch;

  async function reloadSummary() {
    const s = await api('/api/terminal/summary');
    state.summary = s;
    if (TP.syncLiveClock) TP.syncLiveClock(s.live);
    applyShell();
    return s;
  }
  TP.reloadSummary = reloadSummary;

  function showView(view) {
    if (!TP.viewNames.includes(view)) view = 'overview';
    state.view = view;
    $$('.nav-item').forEach((b) => b.classList.toggle('active', b.dataset.view === view));
    $$('.view').forEach((sec) => sec.classList.toggle('active', sec.id === 'view-' + view));
    try { history.replaceState(null, '', '#' + view); } catch (err) { /* ignore */ }
    const loader = TP.loaders[view];
    if (loader) Promise.resolve().then(() => loader()).catch((err) => toast(err.message || String(err), 'err'));
  }
  TP.showView = showView;

  function refreshCurrent() {
    const loader = TP.loaders[state.view];
    if (!loader) return Promise.resolve();
    return Promise.resolve().then(() => loader()).catch((err) => toast(err.message || String(err), 'err'));
  }
  TP.refreshCurrent = refreshCurrent;

  function initBase() {
    // clock
    const clock = $('#clock');
    const tick = () => {
      if (!clock) return;
      const now = new Date();
      clock.textContent = pad2(now.getHours()) + ':' + pad2(now.getMinutes()) + ':' + pad2(now.getSeconds());
    };
    tick();
    setInterval(tick, 1000);

    // token modal
    const modal = $('#modal');
    const closeBtn = $('#token-close');
    const saveBtn = $('#token-save');
    const clearBtn = $('#token-clear');
    if (closeBtn) closeBtn.addEventListener('click', closeTokenModal);
    if (saveBtn) saveBtn.addEventListener('click', saveTokenFromModal);
    if (clearBtn) clearBtn.addEventListener('click', clearTokenFromModal);
    if (modal) modal.addEventListener('click', (event) => { if (event.target === modal) closeTokenModal(); });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && modal && !modal.hidden) closeTokenModal();
    });
    const tokenBtn = $('#token-btn');
    if (tokenBtn) tokenBtn.addEventListener('click', () => openTokenModal());
    const refreshBtn = $('#refresh-btn');
    if (refreshBtn) refreshBtn.addEventListener('click', () => {
      refreshBtn.disabled = true;
      reloadSummary()
        .then(() => refreshCurrent())
        .catch((err) => toast(err.message || String(err), 'err'))
        .finally(() => { refreshBtn.disabled = false; });
    });
    // nav
    const nav = $('#nav');
    if (nav) nav.addEventListener('click', (event) => {
      const btn = event.target.closest('.nav-item');
      if (btn && btn.dataset.view) showView(btn.dataset.view);
    });
  }
  TP.initBase = initBase;
})();
