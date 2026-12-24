/* TraderPro Terminal: markets (quotes + chart) and options views. */
(() => {
  'use strict';
  const TP = window.TP;
  const {
    $, $$, esc, num, api, toast, state, withBusy, showView,
    fmtNum, fmtPrice, fmtPct, fmtMoney, fmtCompact, fmtTs, fmtShortTs, fmtDateUTC, fmtVolPts, fmtGreek,
    kpiCard, statPill, assetClassLabel,
  } = TP;

  const SYMBOL_HINTS = [
    'BTC/USDT', 'ETH/USDT', 'SOL/USDT', 'XRP/USDT', 'BNB/USDT', 'DOGE/USDT', 'ADA/USDT', 'AVAX/USDT',
    'SPCX', 'AAPL', 'MSFT', 'NVDA', 'TSLA', 'AMZN', 'GOOGL', 'META', 'AMD', 'AVGO', 'PLTR', 'COIN',
    'SPY', 'QQQ', 'IWM', 'DIA', 'VTI', 'GLD',
  ];

  function updateSymbolList() {
    const list = $('#symbol-list');
    if (!list) return;
    const set = new Set(SYMBOL_HINTS);
    (state.markets.quotes || []).forEach((q) => set.add(q.symbol));
    ((state.summary && state.summary.watchlist) || []).forEach((w) => set.add(w.symbol));
    list.innerHTML = Array.from(set).map((s) => '<option value="' + esc(s) + '"></option>').join('');
  }

  // ================================================================ markets
  function normalizeChartClass(assetClass) {
    const cls = String(assetClass || '').toLowerCase();
    if (cls === 'crypto') return 'crypto';
    if (cls === 'etf') return 'etf';
    return 'stock';
  }

  function timeframesFor(cls) {
    return cls === 'crypto' ? ['15m', '1h', '4h', '1d'] : ['15m', '1h', '1d'];
  }

  async function enterMarkets() {
    const m = state.markets;
    const pick = state.marketPick;
    state.marketPick = null;
    if (pick) { m.scope = 'all'; m.chartSymbol = null; }
    m.searchResults = [];
    renderSearchResults();
    loadVenues().catch(() => {});
    await loadQuotes(pick);
  }

  async function loadQuotes(pick, opts) {
    const m = state.markets;
    const silent = !!(opts && opts.silent);
    const body = $('#quotes-body');
    if (body && !silent) body.innerHTML = '<tr><td colspan="5"><div class="empty">Loading quotes…</div></td></tr>';
    try {
      const res = await api('/api/terminal/quotes?asset_class=' + encodeURIComponent(m.scope));
      m.quotes = res.quotes || [];
      m.errors = res.errors || [];
      m.asOf = res.as_of;
    } catch (err) {
      if (silent) throw err;
      m.quotes = [];
      m.errors = [{ symbol: '*', error: err.message }];
      m.asOf = null;
    }
    updateSymbolList();
    if (silent) {
      renderQuotes();
      return;
    }
    if (pick) {
      const q = m.quotes.find((x) => x.symbol === pick.symbol);
      selectChart(pick.symbol, (q && q.asset_class) || pick.asset_class, (q && q.name) || pick.name || '');
    } else if (!m.chartSymbol) {
      const q = m.quotes.find((x) => x.symbol === 'BTC/USDT') || m.quotes[0];
      if (q) selectChart(q.symbol, q.asset_class, q.name || '');
      else renderQuotes();
    } else {
      renderQuotes();
    }
  }

  function renderChartTimeframes(tfs) {
    const wrap = $('#chart-timeframes');
    if (!wrap) return;
    const m = state.markets;
    wrap.innerHTML = tfs.map((tf) => '<button class="seg-btn ' + (m.timeframe === tf ? 'active' : '') + '" type="button" data-tf="' + esc(tf) + '">' + esc(tf.toUpperCase()) + '</button>').join('');
  }

  function selectChart(symbol, assetClass, name) {
    const m = state.markets;
    const cls = normalizeChartClass(assetClass);
    m.chartSymbol = symbol;
    m.chartClass = cls;
    m.chartName = name || '';
    const tfs = timeframesFor(cls);
    if (!tfs.includes(m.timeframe)) m.timeframe = cls === 'crypto' ? '1h' : '1d';
    const companyBtn = $('#chart-company-btn');
    if (companyBtn) {
      companyBtn.disabled = cls === 'crypto';
      companyBtn.title = cls === 'crypto' ? 'SEC company insight is for US stocks and ETFs' : 'Load SEC EDGAR filings and fundamentals';
    }
    const insightBox = $('#company-insight');
    if (insightBox) { insightBox.hidden = true; insightBox.innerHTML = ''; }
    renderChartTimeframes(tfs);
    renderQuotes();
    loadChart();
  }

  async function loadChart() {
    const m = state.markets;
    if (!m.chartSymbol) return;
    const symbol = m.chartSymbol, cls = m.chartClass, tf = m.timeframe;
    const key = symbol + '|' + cls + '|' + tf;
    m.chartKey = key;
    const title = $('#chart-title');
    if (title) title.textContent = symbol + (m.chartName ? ' · ' + m.chartName : '');
    const src = $('#chart-source');
    if (src) src.textContent = 'Loading chart…';
    try {
      const chart = await api('/api/terminal/chart?symbol=' + encodeURIComponent(symbol) + '&asset_class=' + encodeURIComponent(cls) + '&timeframe=' + encodeURIComponent(tf));
      if (m.chartKey !== key) return;
      m.chart = chart;
      renderChart();
      renderQuotes();
    } catch (err) {
      if (m.chartKey !== key) return;
      m.chart = null;
      if (src) src.textContent = err.message;
      const stats = $('#chart-stats');
      if (stats) stats.innerHTML = '';
      TP.drawEmpty($('#price-chart'), 'Chart unavailable');
      toast(err.message, 'err');
    }
  }

  function renderChart() {
    const m = state.markets;
    const chart = m.chart;
    const canvas = $('#price-chart');
    if (!chart) {
      TP.drawEmpty(canvas, 'Select an instrument');
      return;
    }
    const title = $('#chart-title');
    if (title) title.textContent = chart.symbol + (m.chartName ? ' · ' + m.chartName : '');
    const src = $('#chart-source');
    if (src) src.textContent = (chart.source || 'public') + ' · ' + String(chart.timeframe || '').toUpperCase() + ' · ' + ((chart.bars || []).length) + ' closed bars · public data';
    TP.drawCandles(canvas, chart);
    const s = chart.summary || {};
    const chg = num(s.change_pct);
    const stats = [
      statPill('Last', fmtPrice(s.price)),
      statPill('Change', fmtPct(chg, 2, true), chg === null ? '' : chg > 0 ? 'pos' : chg < 0 ? 'neg' : ''),
      statPill('RSI 14', fmtNum(s.rsi, 1)),
      statPill('ATR', fmtPct(s.atr_pct, 2, false)),
      statPill('SMA20', fmtPrice(s.sma20)),
      statPill('SMA50', fmtPrice(s.sma50)),
      statPill('Vol ratio', fmtNum(s.vol_ratio, 2) + 'x'),
      statPill('Bars', fmtNum(s.n_bars, 0)),
      '<span class="chip chip-cyan">SMA20</span>',
      '<span class="chip chip-paper">SMA50</span>',
    ];
    const statsEl = $('#chart-stats');
    if (statsEl) statsEl.innerHTML = stats.join('');
  }

  function renderQuotes() {
    const m = state.markets;
    const query = String(m.search || '').trim().toLowerCase();
    const rows = (m.quotes || []).filter((q) => !query || q.symbol.toLowerCase().includes(query) || String(q.name || '').toLowerCase().includes(query));
    const body = $('#quotes-body');
    if (body) {
      if (!rows.length) {
        body.innerHTML = '<tr><td colspan="5"><div class="empty">' + (m.quotes.length ? 'No symbols match the search.' : 'No quotes returned for this scope.') + '</div></td></tr>';
      } else {
        body.innerHTML = rows.map((q) => {
          const chg = num(q.change_pct);
          const cls = chg === null ? '' : chg > 0 ? 'change-up' : chg < 0 ? 'change-down' : '';
          const selected = m.chartSymbol === q.symbol;
          return '<tr class="clickable ' + (selected ? 'selected' : '') + '" data-quote-symbol="' + esc(q.symbol) + '" data-quote-class="' + esc(q.asset_class) + '" data-quote-name="' + esc(q.name || '') + '">' +
            '<td><div class="sym-cell"><strong>' + esc(q.symbol) + '</strong><span>' + esc(q.name || '') + '</span></div></td>' +
            '<td class="num">' + esc(fmtPrice(q.price)) + '</td>' +
            '<td class="num ' + cls + '">' + esc(fmtPct(chg, 2, true)) + '</td>' +
            '<td><span class="chip chip-muted">' + esc(q.source || '') + '</span>' + (q.delayed ? ' <span class="chip chip-paper">delayed</span>' : '') + '</td>' +
            '<td><button class="star-btn ' + (q.watched ? 'on' : '') + '" type="button" data-star-symbol="' + esc(q.symbol) + '" title="' + (q.watched ? 'Remove from watchlist' : 'Add to watchlist') + '" aria-label="Toggle watchlist">' + (q.watched ? '★' : '☆') + '</button></td></tr>';
        }).join('');
      }
    }
    const meta = $('#quotes-meta');
    if (meta) {
      const errs = m.errors || [];
      let text = rows.length + ' of ' + (m.quotes || []).length + ' quote(s)' + (m.asOf ? ' · fetched ' + fmtTs(m.asOf) : '');
      if (errs.length) {
        text += ' · ' + errs.length + ' feed issue(s): ' + errs.slice(0, 2).map((e) => (e.symbol ? e.symbol + ': ' : '') + (e.error || 'error')).join('; ');
      }
      meta.textContent = text;
    }
    $$('#quote-scope .seg-btn').forEach((b) => b.classList.toggle('active', b.dataset.scope === m.scope));
    updateSymbolList();
  }

  async function toggleWatch(quote) {
    try {
      if (quote.watched) {
        await api('/api/terminal/watchlist?symbol=' + encodeURIComponent(quote.symbol) + '&asset_class=' + encodeURIComponent(quote.asset_class), { method: 'DELETE' });
        quote.watched = false;
        toast(quote.symbol + ' removed from watchlist.', 'ok');
      } else {
        await api('/api/terminal/watchlist', { method: 'POST', body: { symbol: quote.symbol, asset_class: quote.asset_class } });
        quote.watched = true;
        toast(quote.symbol + ' added to watchlist.', 'ok');
      }
      renderQuotes();
      TP.reloadSummary().catch(() => {});
    } catch (err) { toast(err.message, 'err'); }
  }

  function ticketFromChart() {
    const m = state.markets;
    if (!m.chartSymbol) { toast('Select an instrument first.', 'err'); return; }
    if (typeof TP.prefillTicket === 'function') {
      TP.prefillTicket({ symbol: m.chartSymbol, asset_class: m.chartClass, side: 'buy' });
    }
  }

  // ---------------------------------------------------------------- cross-venue + SEC insight
  async function loadVenues() {
    const box = $('#venues');
    if (box && !(state.markets.venues && (state.markets.venues.rows || []).length)) {
      box.innerHTML = '<div class="empty">Loading cross-venue quotes…</div>';
    }
    try {
      state.markets.venues = await api('/api/terminal/venues');
    } catch (err) {
      state.markets.venues = { rows: [], errors: [], error: err.message };
    }
    renderVenues();
  }

  function venueCell(side) {
    if (!side) return '<td class="num muted">—</td>';
    const spread = side.spread_bps === null || side.spread_bps === undefined ? '—' : fmtNum(side.spread_bps, 1) + ' bps';
    return '<td class="num">' + esc(fmtPrice(side.bid)) + ' / ' + esc(fmtPrice(side.ask)) +
      '<div class="fine-print">spread ' + esc(spread) + '</div></td>';
  }

  function renderVenues() {
    const data = state.markets.venues || {};
    const rows = data.rows || [];
    const box = $('#venues');
    const meta = $('#venues-meta');
    if (box) {
      if (!rows.length) {
        box.innerHTML = '<div class="empty">Cross-venue quotes unavailable' + (data.error ? ': ' + esc(data.error) : '.') + '</div>';
      } else {
        box.innerHTML = '<table class="data-table"><thead><tr><th>Symbol</th><th>OKX bid / ask (USDT)</th><th>Coinbase bid / ask (USD)</th><th class="num">Cross gap</th><th>Cheaper buy</th><th>Better sell</th></tr></thead><tbody>' +
          rows.map((r) => {
            const gap = num(r.cross_gap_bps);
            const gapTxt = gap === null ? '—' : fmtNum(gap, 1) + ' bps';
            return '<tr><td><strong>' + esc(r.symbol) + '</strong><div class="fine-print">' + esc(r.name || '') + '</div></td>' +
              venueCell(r.okx) + venueCell(r.coinbase) +
              '<td class="num ' + (gap !== null && gap > 0 ? 'pos' : gap !== null && gap < 0 ? 'neg' : '') + '">' + esc(gapTxt) + '</td>' +
              '<td>' + esc(r.cheaper_to_buy || '—') + '</td><td>' + esc(r.better_to_sell || '—') + '</td></tr>';
          }).join('') + '</tbody></table>';
      }
    }
    if (meta) {
      const errs = data.errors || [];
      let text = (data.note || '') + (data.as_of ? ' · fetched ' + fmtTs(data.as_of) : '');
      if (errs.length) text += ' · ' + errs.length + ' feed issue(s): ' + errs.slice(0, 2).map((e) => (e.symbol ? e.symbol + ': ' : '') + (e.error || 'error')).join('; ');
      meta.textContent = text;
    }
  }

  function fmtFactVal(v, unit) {
    const x = num(v);
    if (x === null) return '—';
    if (unit === 'USD/shares') return '$' + fmtNum(x, 2);
    if (unit === 'USD') {
      const a = Math.abs(x);
      if (a >= 1e9) return '$' + fmtNum(x / 1e9, 2) + 'B';
      if (a >= 1e6) return '$' + fmtNum(x / 1e6, 1) + 'M';
      return fmtMoney(x, 0);
    }
    return fmtNum(x, 2) + (unit ? ' ' + unit : '');
  }

  function renderCompanyInsight(d) {
    const box = $('#company-insight');
    if (!box) return;
    box.hidden = false;
    if (!d.available) {
      box.innerHTML = '<div class="empty">' + esc(d.reason || 'No company insight available.') + '</div>';
      return;
    }
    const head = '<div class="card-head"><div><h2>' + esc(d.name || d.symbol) + ' <span class="chip chip-muted">CIK ' + esc(d.cik) + '</span></h2>' +
      '<p class="card-sub">' + esc(d.sic_description || 'SEC registrant') +
      (d.exchanges && d.exchanges.length ? ' · ' + esc(d.exchanges.join(', ')) : '') +
      (d.fiscal_year_end ? ' · FY end ' + esc(d.fiscal_year_end) : '') + '</p></div></div>';
    const funds = d.fundamentals || [];
    const fHtml = funds.length
      ? '<table class="data-table"><thead><tr><th>Metric</th><th class="num">Latest value</th><th>Period</th><th>Form</th><th class="num">Prior value</th></tr></thead><tbody>' +
        funds.map((f) => {
          const vals = f.values || [];
          const v0 = vals[0] || {};
          const v1 = vals[1] || {};
          return '<tr><td><strong>' + esc(f.label || f.concept) + '</strong></td><td class="num">' + esc(fmtFactVal(v0.val, f.unit)) + '</td>' +
            '<td>' + esc(String(v0.end || '—')) + (v0.fy || v0.fp ? ' · ' + esc([v0.fy, v0.fp].filter(Boolean).join(' ')) : '') + '</td>' +
            '<td>' + esc(v0.form || '—') + '</td><td class="num">' + esc(fmtFactVal(v1.val, f.unit)) + '</td></tr>';
        }).join('') + '</tbody></table>'
      : '<div class="empty">No XBRL fundamentals extracted (filings are still listed).</div>';
    const filings = d.filings || [];
    const filHtml = filings.length
      ? '<table class="data-table"><thead><tr><th>Form</th><th>Filed</th><th>Report date</th><th>Document</th></tr></thead><tbody>' +
        filings.map((f) => {
          const url = TP.safeUrl(f.url);
          return '<tr><td><strong>' + esc(f.form) + '</strong></td><td>' + esc(f.filing_date || '—') + '</td><td>' + esc(f.report_date || '—') + '</td>' +
            '<td>' + (url ? '<a class="link-btn" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + esc(f.document || 'filings index') + '</a>' : '—') + '</td></tr>';
        }).join('') + '</tbody></table>'
      : '<div class="empty">No recent filings returned.</div>';
    box.innerHTML = head +
      '<div class="fine-print" style="margin-bottom:0.5rem">Recent SEC filings (' + filings.length + ')</div><div class="table-wrap">' + filHtml + '</div>' +
      '<div class="fine-print" style="margin:0.7rem 0 0.5rem">Key XBRL facts (latest and prior period)</div><div class="table-wrap">' + fHtml + '</div>' +
      '<div class="fine-print" style="margin-top:0.5rem">' + esc(d.note || '') + ' · sources: ' + esc((d.sources || []).join(', ')) + '</div>';
  }

  async function loadCompanyInsight() {
    const m = state.markets;
    if (!m.chartSymbol) { toast('Select an instrument first.', 'err'); return; }
    if (m.chartClass === 'crypto') { toast('SEC company insight is available for US stocks and ETFs.', 'err'); return; }
    const btn = $('#chart-company-btn');
    const box = $('#company-insight');
    await withBusy(btn, 'Loading SEC…', async () => {
      if (box) { box.hidden = false; box.innerHTML = '<div class="empty">Loading SEC EDGAR company insight…</div>'; }
      try {
        const data = await api('/api/terminal/company?symbol=' + encodeURIComponent(m.chartSymbol));
        renderCompanyInsight(data);
      } catch (err) {
        if (box) box.innerHTML = '<div class="empty neg">Company insight failed: ' + esc(err.message) + '</div>';
        toast(err.message, 'err');
      }
    });
  }

  function renderSearchResults() {
    const box = $('#market-search-results');
    if (!box) return;
    const results = state.markets.searchResults || [];
    if (!results.length) {
      box.hidden = true;
      box.innerHTML = '';
      return;
    }
    box.hidden = false;
    box.innerHTML = results.map((r, idx) => {
      const cls = r.asset_class === 'crypto' ? 'Crypto' : r.asset_class === 'etf' ? 'ETF' : r.asset_class === 'option' ? 'Option' : 'Stock';
      const label = r.symbol + ' · ' + (r.name || '') + ' · ' + cls;
      return '<button class="btn btn-ghost btn-sm" type="button" data-search-index="' + idx + '" title="' + esc(label) + '">' +
        esc(r.symbol) + ' <span class="muted">' + esc(r.name || '') + '</span> <span class="chip chip-muted">' + esc(cls) + '</span></button>';
    }).join('');
  }

  async function lookupSymbol(result) {
    if (!result) return;
    if (result.asset_class === 'option') {
      state.options.pending = { symbol: result.underlying, expiration: result.expiration || null };
      showView('options');
      return;
    }
    const cls = result.asset_class === 'crypto' ? 'crypto' : result.asset_class === 'etf' ? 'etf' : 'stock';
    const btn = $('#market-search-btn');
    const load = async () => {
      try {
        const res = await api('/api/terminal/quote?symbol=' + encodeURIComponent(result.symbol) + '&asset_class=' + encodeURIComponent(cls));
        const q = res.quote;
        const m = state.markets;
        m.quotes = [q].concat((m.quotes || []).filter((x) => !(x.symbol === q.symbol && x.asset_class === q.asset_class)));
        m.searchResults = [];
        m.search = '';
        const input = $('#market-search');
        if (input) input.value = '';
        renderSearchResults();
        updateSymbolList();
        selectChart(q.symbol, q.asset_class, q.name || '');
        toast(q.symbol + ' loaded from public quotes.', 'ok');
      } catch (err) { toast(err.message, 'err'); }
    };
    if (btn) await withBusy(btn, 'Loading…', load);
    else await load();
  }

  async function globalSearch(autoPick) {
    const input = $('#market-search');
    const q = String((input && input.value) || '').trim();
    if (!q) { toast('Type a ticker, company name, or OCC option symbol.', 'err'); return; }
    const m = state.markets;
    const btn = $('#market-search-btn');
    const doFetch = async () => {
      const res = await api('/api/terminal/search?q=' + encodeURIComponent(q));
      m.searchResults = res.results || [];
      renderSearchResults();
      return m.searchResults;
    };
    let results = [];
    try {
      m.searching = true;
      results = btn ? await withBusy(btn, 'Searching…', doFetch) : await doFetch();
    } catch (err) {
      toast(err.message, 'err');
      return;
    } finally {
      m.searching = false;
    }
    if (!results.length) {
      toast('No symbols found for "' + q + '".', 'err');
      return;
    }
    if (autoPick) {
      const upper = q.toUpperCase();
      const exact = results.find((r) => String(r.symbol).toUpperCase() === upper) || (results.length === 1 ? results[0] : null);
      if (exact) await lookupSymbol(exact);
    }
  }

  // ================================================================ options
  async function enterOptions() {
    const o = state.options;
    const sel = $('#options-underlying');
    const listEl = $('#options-underlying-list');
    if (!o.loaded) {
      try {
        const res = await api('/api/terminal/options/underlyings');
        o.list = res.underlyings || [];
        if (listEl) {
          listEl.innerHTML = o.list.map((u) => '<option value="' + esc(u.symbol) + '">' + esc(u.name + ' · ' + (u.asset_class === 'crypto_option' ? 'crypto options' : 'US options')) + '</option>').join('');
        }
        o.loaded = true;
      } catch (err) { toast(err.message, 'err'); }
    }
    if (o.pending) {
      if (typeof o.pending === 'object') {
        o.current = o.pending.symbol;
        o.expiration = o.pending.expiration || null;
      } else {
        o.current = o.pending;
        o.expiration = null;
      }
      o.pending = null;
    }
    if (!o.current) {
      const first = (o.list || []).find((u) => u.symbol === 'BTC-USD') || (o.list || [])[0];
      o.current = first ? first.symbol : 'BTC-USD';
    }
    if (sel && o.current) sel.value = o.current;
    if (o.current) await fetchOptions(o.current, o.expiration);
    else if (o.data) renderOptions();
  }

  function renderExpiryPicker(data) {
    const sel = $('#options-expiry');
    const o = state.options;
    if (!sel) return;
    const incoming = data && Array.isArray(data.expirations) && data.expirations.length ? data.expirations : null;
    const list = incoming || o.expirations || [];
    if (incoming) o.expirations = incoming.slice();
    const selected = data && data.expiration ? fmtDateUTC(data.expiration) : (o.expiration || '');
    const seen = new Set();
    const opts = ['<option value="">Default expiry</option>'];
    list.forEach((ts) => {
      const value = fmtDateUTC(ts);
      if (!value || value === '—' || seen.has(value)) return;
      seen.add(value);
      const days = Math.max(0, Math.ceil((Number(ts) - Date.now()) / 86400000));
      opts.push('<option value="' + esc(value) + '">' + esc(value) + ' · ' + days + 'd</option>');
    });
    if (selected && selected !== '—' && !seen.has(selected)) {
      seen.add(selected);
      opts.push('<option value="' + esc(selected) + '">' + esc(selected) + '</option>');
    }
    sel.innerHTML = opts.join('');
    sel.disabled = list.length === 0;
    sel.value = selected && seen.has(selected) ? selected : '';
  }

  async function fetchOptions(symbol, expiration) {
    const o = state.options;
    const requested = String(symbol || '').trim().toUpperCase();
    if (!requested) { toast('Enter any stock ticker or BTC-USD / ETH-USD.', 'err'); return; }
    const exp = expiration === undefined ? (o.expiration || null) : (expiration || null);
    o.current = requested;
    o.expiration = exp;
    const key = requested + '|' + (exp || '');
    o.reqKey = key;
    o.loadingKey = key;
    const meta = $('#options-meta');
    if (meta) meta.textContent = 'Loading option chain for ' + requested + (exp ? ' · expiry ' + exp : '') + '…';
    try {
      const url = '/api/terminal/options?underlying=' + encodeURIComponent(requested) +
        (exp ? '&expiration=' + encodeURIComponent(exp) : '');
      const data = await api(url);
      if (o.reqKey !== key) return;
      o.data = data;
      o.expiration = data && data.expiration ? fmtDateUTC(data.expiration) : exp;
      renderOptions();
    } catch (err) {
      if (o.reqKey !== key) return;
      o.data = { underlying: requested, error: err.message, contracts: [], tags: [] };
      renderOptions();
    } finally {
      if (o.loadingKey === key) o.loadingKey = null;
    }
  }

  function qualityBadge(quality) {
    const q = quality || {};
    const level = String(q.level || '');
    const cls = level === 'good' ? 'badge-ok' : level === 'fair' ? 'badge-warn' : level === 'poor' ? 'badge-error' : 'badge-neutral';
    const label = q.label || (level ? level + ' quote' : 'n/a');
    const title = (q.flags || []).join('; ') || (q.score !== undefined ? 'Score ' + q.score : '');
    return '<span class="badge ' + cls + '" title="' + esc(title) + '">' + esc(label) + '</span>';
  }

  function renderOptionsIncome(d) {
    const card = $('#options-chain-card');
    if (!card) return;
    let box = $('#options-income');
    if (!box) {
      box = document.createElement('div');
      box.id = 'options-income';
      box.className = 'subcard';
      box.style.marginTop = '0.85rem';
      const notes = $('#options-notes');
      if (notes && notes.parentNode === card) card.insertBefore(box, notes);
      else card.appendChild(box);
    }
    const inc = d && !d.error ? d.income : null;
    if (!inc) {
      box.innerHTML = '';
      box.hidden = true;
      return;
    }
    box.hidden = false;
    const note = inc.note ? '<div class="fine-print">' + esc(inc.note) + '</div>' : '';
    if (!inc.available) {
      const reason = inc.reason || inc.note || 'No wheel candidates are available.';
      if (String(d.asset_class || '') === 'stock_option') {
        box.innerHTML = '<div class="card-head"><div><h2>Cashflow wheel planner</h2><p class="card-sub">Cash-secured puts and covered calls from quotes that pass the quality gate.</p></div><span class="badge badge-locked">NO CANDIDATES</span></div>' +
          '<div class="empty">' + esc(reason) + '</div>' + note;
      } else {
        box.innerHTML = '<div class="empty">Cashflow wheel planner: ' + esc(reason) + '</div>';
      }
      return;
    }
    const putRows = inc.puts || [];
    const callRows = inc.calls || [];
    const tableHtml = (rows, collateralLabel) => {
      const head = '<thead><tr><th>Contract</th><th class="num">Strike</th><th class="num">Bid</th><th class="num">Delta</th><th class="num">Ann. yield</th><th class="num">' + esc(collateralLabel) + '</th><th>Quality</th></tr></thead>';
      const body = rows.map((r) => {
        const q = { level: r.quality_level, label: (r.quality_level === 'good' ? 'Good quote' : r.quality_level === 'fair' ? 'Fair quote' : 'Poor quote'), score: r.quality_score, flags: [] };
        return '<tr>' +
          '<td class="contract-cell" title="' + esc(r.contract || '') + '">' + esc(r.contract || '—') + '</td>' +
          '<td class="num">' + esc(fmtPrice(r.strike)) + '</td>' +
          '<td class="num">' + esc(fmtPrice(r.bid)) + '</td>' +
          '<td class="num">' + esc(fmtGreek(r.delta, 3)) + '</td>' +
          '<td class="num">' + esc(fmtPct(r.annualized_yield, 1, false)) + '</td>' +
          '<td class="num">' + esc(fmtMoney(r.collateral_usd)) + '</td>' +
          '<td>' + qualityBadge(q) + '</td></tr>';
      }).join('');
      return '<div class="table-wrap"><table class="data-table">' + head + '<tbody>' + body + '</tbody></table></div>';
    };
    box.innerHTML = '<div class="card-head"><div><h2>Cashflow wheel planner</h2><p class="card-sub">Sell cash-secured puts, then covered calls if assigned. Top 3 by annualized premium yield. Descriptive only.</p></div><span class="badge badge-info">GROSS OF FEES</span></div>' +
      '<div class="grid-2">' +
      '<div><h3>Cash-secured puts</h3><p class="card-sub">Sell a put below spot to collect premium.</p>' +
      (putRows.length ? tableHtml(putRows, 'Collateral') : '<div class="empty">No cash-secured put passed the quality, strike, and delta gates.</div>') + '</div>' +
      '<div><h3>Covered calls</h3><p class="card-sub">Sell a call above spot against 100 shares.</p>' +
      (callRows.length ? tableHtml(callRows, 'Shares cost') : '<div class="empty">No covered call passed the quality, strike, and delta gates.</div>') + '</div>' +
      '</div>' + note;
  }

  function renderOptions() {
    const o = state.options;
    const d = o.data;
    const meta = $('#options-meta');
    const summaryEl = $('#options-summary');
    const ideaEl = $('#options-idea');
    const cardEl = $('#options-chain-card');
    if (!d) {
      if (meta) meta.textContent = '';
      if (summaryEl) summaryEl.innerHTML = '<div class="card empty">Choose an underlying and load its option chain.</div>';
      if (ideaEl) ideaEl.hidden = true;
      if (cardEl) cardEl.hidden = true;
      renderOptionsIncome(null);
      return;
    }
    const srcLabel = d.source ? String(d.source) : 'public';
    const clsLabel = assetClassLabel(d.asset_class || '');
    if (d.error) {
      renderExpiryPicker(d);
      if (meta) meta.innerHTML = '<span class="chip chip-red">' + esc(clsLabel) + '</span> <span class="chip chip-muted">' + esc(srcLabel) + '</span> · ' + esc(d.underlying || o.current || '') + ' · data unavailable';
      if (summaryEl) summaryEl.innerHTML = '<div class="card empty">Option chain unavailable: ' + esc(d.error) + '</div>';
      if (ideaEl) ideaEl.hidden = true;
      if (cardEl) cardEl.hidden = true;
      renderOptionsIncome(null);
      return;
    }
    renderExpiryPicker(d);
    if (meta) {
      meta.innerHTML = '<span class="chip chip-cyan">' + esc(clsLabel) + '</span> <span class="chip chip-muted">' + esc(srcLabel) + '</span>' +
        (d.delayed ? ' <span class="chip chip-paper">delayed</span>' : '') +
        ' · ' + esc(d.underlying || o.current || '') + ' · Expiry ' + esc(fmtDateUTC(d.expiration)) + ' · DTE ' + esc(fmtNum(d.dte, 0)) +
        (d.data_ts ? ' · data ' + esc(fmtTs(d.data_ts)) : '');
    }
    const hasPcrOi = d.pcr_oi !== null && d.pcr_oi !== undefined;
    const pcr = hasPcrOi ? d.pcr_oi : d.pcr_volume;
    const pcrBasis = hasPcrOi ? 'open interest' : (d.pcr_volume !== null && d.pcr_volume !== undefined ? 'volume' : 'unavailable');
    const em = num(d.expected_move);
    const cards = [
      kpiCard('Spot', fmtPrice(d.spot), 'Underlying reference'),
      kpiCard('ATM IV', fmtPct(d.atm_iv, 1, false), 'Nearest strike implied volatility'),
      kpiCard('Expected move', em === null ? '—' : '±' + fmtPrice(em), fmtPct(d.expected_move_pct, 1, false) + ' of spot over ' + (d.dte !== null && d.dte !== undefined ? d.dte + ' day(s)' : 'expiry')),
      kpiCard('Put / call', pcr === null || pcr === undefined ? '—' : fmtNum(pcr, 2), 'Basis: ' + pcrBasis),
      kpiCard('25d skew', d.skew === null || d.skew === undefined ? '—' : fmtVolPts(d.skew), d.skew_basis ? 'Basis: ' + d.skew_basis + ' (put IV minus call IV)' : 'Put IV minus call IV'),
      kpiCard('Max pain', fmtPrice(d.max_pain), d.max_pain_basis ? 'From ' + String(d.max_pain_basis).replace(/_/g, ' ') : 'Lowest total payout strike'),
      kpiCard('Open interest', d.total_oi === null || d.total_oi === undefined ? '—' : fmtCompact(d.total_oi), 'Calls ' + fmtCompact(d.call_oi) + ' · Puts ' + fmtCompact(d.put_oi)),
      kpiCard('Volume', fmtCompact(d.total_volume), 'Calls ' + fmtCompact(d.call_volume) + ' · Puts ' + fmtCompact(d.put_volume)),
    ];
    if (summaryEl) summaryEl.innerHTML = cards.join('');
    if (ideaEl) {
      const q = d.quote_quality;
      let qualityChip = '';
      if (q) {
        const qCls = q.level === 'good' ? 'chip-green' : q.level === 'poor' ? 'chip-red' : 'chip-paper';
        qualityChip = '<span class="chip ' + qCls + '" title="' + esc((q.flags || []).join('; ')) + '">Quotes: ' + esc(q.label || q.level || 'n/a') + ' · ' + esc(String(q.score === undefined || q.score === null ? '—' : q.score)) + '</span>';
      }
      const tags = qualityChip + (d.tags || []).map((t) => '<span class="chip chip-violet">' + esc(t) + '</span>').join('');
      ideaEl.innerHTML = '<div class="idea-title">' + esc(d.idea || 'Options read') + '</div>' +
        (tags ? '<div class="chips">' + tags + '</div>' : '') +
        '<div class="idea-detail">' + esc(d.idea_detail || '') + '</div>';
      ideaEl.hidden = false;
    }
    if (cardEl) cardEl.hidden = false;
    renderOptionsChain();
    renderOptionsIncome(d);
    const notes = $('#options-notes');
    if (notes) notes.textContent = (d.notes ? d.notes + ' ' : '') + 'Descriptive analytics from public quotes. Not investment advice; verify liquidity and contract terms with your broker.';
  }

  function renderOptionsChain() {
    const o = state.options;
    const d = o.data;
    if (!d || d.error) return;
    const side = o.side || 'all';
    const contracts = (d.contracts || []).filter((c) => side === 'all' || c.side === side);
    $$('#options-side .seg-btn').forEach((b) => b.classList.toggle('active', b.dataset.side === side));
    const sub = $('#options-chain-sub');
    if (sub) sub.textContent = contracts.length + ' near-the-money contract(s) · premium unit: ' + (d.premium_unit || 'quote currency');
    const wrap = $('#options-chain');
    if (!wrap) return;
    if (!contracts.length) {
      wrap.innerHTML = '<div class="empty">No contracts match this filter.</div>';
      return;
    }
    const head = '<thead><tr><th>Contract</th><th>Quality</th><th>Side</th><th class="num">Strike</th><th class="num">Bid</th><th class="num">Ask</th><th class="num">Mid</th><th class="num">IV</th><th class="num">Delta</th><th class="num">Gamma</th><th class="num">Theta</th><th class="num">Vega</th><th class="num">Volume</th><th class="num">OI</th></tr></thead>';
    const rows = contracts.map((c) => '<tr>' +
      '<td class="contract-cell" title="' + esc(c.contract) + '">' + esc(c.contract) + '</td>' +
      '<td>' + qualityBadge(c.quality) + '</td>' +
      '<td class="option-side-' + (c.side === 'put' ? 'put' : 'call') + '">' + esc(c.side || '') + '</td>' +
      '<td class="num">' + esc(fmtPrice(c.strike)) + '</td>' +
      '<td class="num">' + esc(fmtPrice(c.bid)) + '</td>' +
      '<td class="num">' + esc(fmtPrice(c.ask)) + '</td>' +
      '<td class="num">' + esc(fmtPrice(c.mid)) + '</td>' +
      '<td class="num">' + esc(fmtPct(c.iv, 1, false)) + '</td>' +
      '<td class="num">' + esc(fmtGreek(c.delta, 3)) + '</td>' +
      '<td class="num">' + esc(fmtGreek(c.gamma, 4)) + '</td>' +
      '<td class="num">' + esc(fmtGreek(c.theta, 4)) + '</td>' +
      '<td class="num">' + esc(fmtGreek(c.vega, 4)) + '</td>' +
      '<td class="num">' + esc(fmtCompact(c.volume)) + '</td>' +
      '<td class="num">' + (c.open_interest === null || c.open_interest === undefined ? '—' : esc(fmtCompact(c.open_interest))) + '</td></tr>').join('');
    wrap.innerHTML = '<table class="data-table">' + head + '<tbody>' + rows + '</tbody></table>';
  }

  function bindDeskEvents() {
    const scopeWrap = $('#quote-scope');
    if (scopeWrap) scopeWrap.addEventListener('click', (event) => {
      const btn = event.target.closest('.seg-btn');
      if (!btn) return;
      state.markets.scope = btn.dataset.scope || 'all';
      loadQuotes();
    });
    const search = $('#market-search');
    if (search) {
      search.addEventListener('input', () => {
        state.markets.search = search.value || '';
        if (!search.value.trim()) {
          state.markets.searchResults = [];
          renderSearchResults();
        }
        renderQuotes();
      });
      search.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
          event.preventDefault();
          globalSearch(true);
        }
      });
    }
    const searchBtn = $('#market-search-btn');
    if (searchBtn) searchBtn.addEventListener('click', () => globalSearch(false));
    const searchResults = $('#market-search-results');
    if (searchResults) searchResults.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-search-index]');
      if (!btn) return;
      const item = (state.markets.searchResults || [])[Number(btn.dataset.searchIndex)];
      if (item) lookupSymbol(item);
    });
    const refreshBtn = $('#quotes-refresh-btn');
    if (refreshBtn) refreshBtn.addEventListener('click', () => {
      withBusy(refreshBtn, 'Refreshing…', async () => { await Promise.all([loadQuotes(), loadVenues()]); });
    });
    const venuesBtn = $('#venues-refresh-btn');
    if (venuesBtn) venuesBtn.addEventListener('click', () => {
      withBusy(venuesBtn, 'Refreshing…', async () => { await loadVenues(); });
    });
    const companyBtn = $('#chart-company-btn');
    if (companyBtn) companyBtn.addEventListener('click', loadCompanyInsight);
    const body = $('#quotes-body');
    if (body) body.addEventListener('click', (event) => {
      const star = event.target.closest('[data-star-symbol]');
      if (star) {
        event.stopPropagation();
        const q = state.markets.quotes.find((x) => x.symbol === star.dataset.starSymbol);
        if (q) toggleWatch(q);
        return;
      }
      const row = event.target.closest('tr[data-quote-symbol]');
      if (row) selectChart(row.dataset.quoteSymbol, row.dataset.quoteClass, row.dataset.quoteName || '');
    });
    const tfWrap = $('#chart-timeframes');
    if (tfWrap) tfWrap.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-tf]');
      if (!btn) return;
      const m = state.markets;
      m.timeframe = btn.dataset.tf;
      renderChartTimeframes(timeframesFor(m.chartClass));
      loadChart();
    });
    const tradeBtn = $('#chart-trade-btn');
    if (tradeBtn) tradeBtn.addEventListener('click', ticketFromChart);

    TP.attachSymbolSearch($('#options-underlying'), $('#options-underlying-list'), { cryptoStyle: 'dash' });
    const optLoad = $('#options-load-btn');
    if (optLoad) optLoad.addEventListener('click', () => {
      const sel = $('#options-underlying');
      const expSel = $('#options-expiry');
      const symbol = String(sel ? sel.value : '').trim().toUpperCase();
      if (!symbol) { toast('Enter any stock ticker or BTC-USD / ETH-USD.', 'err'); return; }
      const exp = expSel ? (expSel.value || null) : null;
      if (state.options.loadingKey === symbol + '|' + (exp || '')) return;
      withBusy(optLoad, 'Loading…', () => fetchOptions(symbol, exp === null ? undefined : exp));
    });
    const optSel = $('#options-underlying');
    if (optSel) {
      optSel.addEventListener('input', () => {
        const o = state.options;
        const val = String(optSel.value || '').trim().toUpperCase();
        if (val !== String(o.current || '').toUpperCase()) {
          o.expiration = null;
          const expSel = $('#options-expiry');
          if (expSel) expSel.value = '';
        }
      });
      optSel.addEventListener('change', () => {
        const expSel = $('#options-expiry');
        if (expSel) expSel.value = '';
        state.options.expiration = null;
        if (String(optSel.value || '').trim()) fetchOptions(optSel.value, null);
      });
      optSel.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
          event.preventDefault();
          const expSel = $('#options-expiry');
          const symbol = String(optSel.value || '').trim().toUpperCase();
          if (symbol) fetchOptions(symbol, expSel ? (expSel.value || null) : null);
        }
      });
    }
    const expSel = $('#options-expiry');
    if (expSel) expSel.addEventListener('change', () => {
      const o = state.options;
      if (o.current) fetchOptions(o.current, expSel.value || null);
    });
    const sideWrap = $('#options-side');
    if (sideWrap) sideWrap.addEventListener('click', (event) => {
      const btn = event.target.closest('.seg-btn');
      if (!btn) return;
      state.options.side = btn.dataset.side || 'all';
      renderOptionsChain();
    });
  }

  TP.enterMarkets = enterMarkets;
      TP.loadQuotes = loadQuotes;
    TP.refreshMarketsQuotes = async () => {
      if (state.view !== 'markets') return;
      await loadQuotes(null, { silent: true });
    };
  TP.selectChart = selectChart;
  TP.renderQuotes = renderQuotes;
  TP.updateSymbolList = updateSymbolList;
  TP.loadVenues = loadVenues;
  TP.loadCompanyInsight = loadCompanyInsight;
  TP.globalSearch = globalSearch;
  TP.lookupSymbol = lookupSymbol;
  TP.renderSearchResults = renderSearchResults;
  TP.enterOptions = enterOptions;
  TP.fetchOptions = fetchOptions;
  TP.renderOptions = renderOptions;
  TP.bindDeskEvents = bindDeskEvents;
})();
