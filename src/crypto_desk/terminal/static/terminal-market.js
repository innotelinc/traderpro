/* TraderPro Terminal: overview and Sniper views. */
(() => {
  'use strict';
  const TP = window.TP;
  const {
    $, esc, num, api, toast, state, applyShell, showView, reloadSummary, withBusy,
    fmtNum, fmtInt, fmtMoney, fmtPct, fmtPrice, fmtQty, fmtVolPts, fmtTs, fmtShortTs,
    kpiCard, statPill, stackRow, biasBadge, gradeBadge, statusBadge, gradeClass, scopeLabel, assetClassLabel,
  } = TP;

  // ================================================================ overview
  async function refreshOverview() {
    const results = await Promise.all([
      api('/api/terminal/summary'),
      api('/api/terminal/portfolio'),
      api('/api/terminal/quotes?asset_class=all').catch((err) => ({ quotes: [], errors: [{ symbol: '*', error: err.message }], as_of: null })),
      state.mode === 'live'
        ? api('/api/terminal/live/overview').catch((err) => ({ error: err.message, account: null, analysis: {} }))
        : Promise.resolve(null),
    ]);
    state.summary = results[0];
    state.portfolio = results[1];
    state.overviewQuotes = results[2];
    state.overviewLive = results[3];
    applyShell();
    renderOverview();
  }

  function setKpi(valueId, value, valueCls, subId, sub) {
    const v = $(valueId), s = $(subId);
    if (v) { v.textContent = value; v.className = 'kpi-value' + (valueCls ? ' ' + valueCls : ''); }
    if (s) s.textContent = sub;
  }

  function renderOverview() {
    const s = state.summary;
    if (!s) return;
    const pf = state.portfolio || {};
    const p = pf.paper || {};
    const sn = s.sniper || {};
    const scan = s.latest_scan || null;
    const live = s.live || {};
    const wa = s.write_access || {};
    const risk = s.risk || {};

    // headline KPIs follow the global Paper/Live toggle
    const mode = state.mode === 'live' ? 'live' : 'paper';
    const labels = mode === 'live'
      ? { eq: 'Live equity', pnl: 'Unrealized P&L', exp: 'Live exposure', dd: 'Buying power' }
      : { eq: 'Paper equity', pnl: 'Day P&L', exp: 'Exposure', dd: 'Drawdown' };
    const setLabel = (id, text) => { const el = $(id); if (el) el.textContent = text; };
    setLabel('#ov-equity-label', labels.eq);
    setLabel('#ov-daypnl-label', labels.pnl);
    setLabel('#ov-exposure-label', labels.exp);
    setLabel('#ov-drawdown-label', labels.dd);
    const subtitle = $('#ov-subtitle');
    if (subtitle) {
      subtitle.textContent = mode === 'live'
        ? 'Live Public.com account, Sniper setups, market heat, and system state from public data.'
        : 'Paper books, Sniper setups, market heat, and system state from public data.';
    }
    const tk = pf.ticket || {};
    if (mode === 'live') {
      const lo = state.overviewLive || {};
      const liveState = state.live.overview || {};
      const acct = lo.account || liveState.account || null;
      const lv = lo.live || liveState.live || live;
      const acctErr = lo.error || lo.account_error || liveState.account_error || 'Live account snapshot unavailable';
      if (acct) {
        const eq = num(acct.equity) || 0;
        const pv = num(acct.positions_value) || 0;
        const cash = num(acct.cash) || 0;
        const bp = num(acct.buying_power);
        const exp = eq > 0 ? pv / eq : null;
        const positions = Array.isArray(acct.positions) ? acct.positions : [];
        const upnl = positions.reduce((sum, pos) => sum + (num(pos.unrealized_gain) || 0), 0);
        const broker = lv.broker_label || (lv.broker === 'alpaca' ? 'Alpaca' : 'Public.com');
        setKpi('#ov-equity', fmtMoney(eq), '', '#ov-equity-sub', broker + ' · ' + (lv.armed ? 'session armed' : 'session not armed'));
        setKpi('#ov-daypnl', fmtMoney(upnl, 2, true), upnl > 0 ? 'pos' : upnl < 0 ? 'neg' : '', '#ov-daypnl-sub', 'Unrealized on ' + positions.length + ' open position(s)');
        setKpi('#ov-exposure', exp === null ? '—' : fmtPct(exp, 1, false), exp !== null && exp > 0.75 ? 'warn' : '', '#ov-exposure-sub', fmtMoney(pv) + ' positions · ' + fmtMoney(cash) + ' cash');
        setKpi('#ov-drawdown', bp === null ? '—' : fmtMoney(bp), '', '#ov-drawdown-sub', 'Available for new live orders');
      } else {
        setKpi('#ov-equity', 'Unavailable', '', '#ov-equity-sub', acctErr);
        setKpi('#ov-daypnl', '—', '', '#ov-daypnl-sub', 'Live account snapshot needed');
        setKpi('#ov-exposure', '—', '', '#ov-exposure-sub', 'Live account snapshot needed');
        setKpi('#ov-drawdown', '—', '', '#ov-drawdown-sub', 'Live account snapshot needed');
      }
    } else if (p.exists || tk.exists) {
      const paperEquity = num(p.equity) || 0;
      const ticketEquity = num(tk.equity) || 0;
      const totalEquity = paperEquity + ticketEquity;
      const paperCash = num(p.cash) || 0;
      const ticketCash = num(tk.cash) || 0;
      const totalCash = paperCash + ticketCash;
      const paperPvRaw = num(p.positions_value);
      const paperPv = paperPvRaw !== null ? paperPvRaw : Math.max(0, paperEquity - paperCash);
      const totalPv = paperPv + (num(tk.positions_value) || 0);
      const exp = totalEquity > 0 ? totalPv / totalEquity : null;
      const opens = Number(p.open_positions || 0) + (tk.positions || []).length;
      setKpi('#ov-equity', fmtMoney(totalEquity), '', '#ov-equity-sub',
        'Strategy ' + fmtMoney(paperEquity) + ' · Ticket ' + fmtMoney(ticketEquity));
      const dp = num(p.day_pnl);
      setKpi('#ov-daypnl', dp === null ? '—' : fmtMoney(dp, 2, true), dp === null ? '' : dp > 0 ? 'pos' : dp < 0 ? 'neg' : '',
        '#ov-daypnl-sub', dp === null ? 'Strategy account only' : fmtPct(p.day_pnl_pct, 2, true) + ' today · strategy');
      setKpi('#ov-exposure', exp === null ? '—' : fmtPct(exp, 1, false), exp !== null && exp > 0.75 ? 'warn' : '',
        '#ov-exposure-sub', fmtMoney(totalCash) + ' cash · ' + opens + ' position(s) at public marks');
      const dd = num(p.drawdown);
      setKpi('#ov-drawdown', dd === null ? '—' : fmtPct(dd, 2, false), dd !== null && dd > 0.05 ? 'neg' : dd !== null && dd > 0 ? 'warn' : '',
        '#ov-drawdown-sub', !p.exists ? 'Strategy account not started' : p.halted ? 'HALTED: ' + (p.halt_reason || 'risk kill switch') : (p.high_water_mark != null ? 'High-water ' + fmtMoney(p.high_water_mark) : 'From high-water mark'));
    } else {
      setKpi('#ov-equity', 'Not started', '', '#ov-equity-sub', 'Run a paper cycle or ticket order');
      setKpi('#ov-daypnl', '—', '', '#ov-daypnl-sub', 'No equity snapshot yet');
      setKpi('#ov-exposure', '—', '', '#ov-exposure-sub', 'Positions at public marks');
      setKpi('#ov-drawdown', '—', '', '#ov-drawdown-sub', 'From high-water mark');
    }

    if (sn.last_scan_ts) {
      const gc = scan && scan.grade_counts ? scan.grade_counts : {};
      setKpi('#ov-setups', fmtInt(sn.n_candidates || 0), '', '#ov-setups-sub',
        'Last scan ' + fmtShortTs(sn.last_scan_ts) + ' · A+ ' + (gc['A+'] || 0) + ' · A ' + (gc.A || 0) + ' · B ' + (gc.B || 0));
    } else {
      setKpi('#ov-setups', '0', '', '#ov-setups-sub', 'No scan yet · use Run Sniper scan');
    }
    const au = s.automation || {};
    const lastRun = (au.recent_runs || [])[0];
    setKpi('#ov-automation', (au.enabled || 0) + ' / ' + (au.total || 0), (au.enabled || 0) > 0 ? 'pos' : 'warn', '#ov-automation-sub',
      lastRun ? 'Last run ' + fmtShortTs(lastRun.started_at) + ' · ' + (lastRun.status || 'done') : 'Scheduled rules idle');

    // top sniper table
    const sniperEl = $('#ov-sniper');
    if (scan && (scan.candidates || []).length) {
      const rows = scan.candidates.slice(0, 5).map((c) => '<tr class="clickable" data-open-sniper="1">' +
        '<td>' + gradeBadge(c.grade) + '</td>' +
        '<td><div class="sym-cell"><strong>' + esc(c.symbol) + '</strong><span>' + esc(c.name || assetClassLabel(c.asset_class)) + '</span></div></td>' +
        '<td>' + biasBadge(c.bias) + '</td>' +
        '<td>' + esc(c.setup || '') + '</td>' +
        '<td class="num">' + esc(fmtNum(c.score, 0)) + '</td>' +
        '<td class="num">' + esc(fmtPrice(c.entry)) + '</td>' +
        '<td class="num">' + esc(fmtPrice(c.stop)) + '</td>' +
        '<td class="num">' + esc(fmtPrice(c.target)) + '</td></tr>').join('');
      sniperEl.innerHTML = '<table class="data-table"><thead><tr><th>Grade</th><th>Symbol</th><th>Bias</th><th>Setup</th><th class="num">Score</th><th class="num">Entry</th><th class="num">Stop</th><th class="num">Target</th></tr></thead><tbody>' + rows + '</tbody></table>';
    } else {
      sniperEl.innerHTML = '<div class="empty">' + (scan ? 'The latest scan found no eligible setups.' : 'No Sniper scan yet. Use "Run Sniper scan" above.') + '</div>';
    }

    // scan meta chip
    const metaChip = $('#ov-scan-meta');
    if (metaChip) {
      if (scan) {
        const cls = scan.status === 'ok' ? 'chip-green' : scan.status === 'partial' ? 'chip-paper' : 'chip-red';
        metaChip.className = 'chip ' + cls;
        metaChip.textContent = 'Last scan ' + fmtShortTs(scan.ts) + ' · ' + (scan.status || 'ok') + ' · ' + (scan.n_scanned || 0) + ' scanned';
      } else {
        metaChip.className = 'chip chip-muted';
        metaChip.textContent = 'No scan yet';
      }
    }

    // watchlist heat
    const watchEl = $('#ov-watch');
    const watch = s.watchlist || [];
    if (!watch.length) {
      watchEl.innerHTML = '<div class="empty">Your watchlist is empty. Add symbols in Markets.</div>';
    } else {
      const qMap = new Map(((state.overviewQuotes && state.overviewQuotes.quotes) || []).map((q) => [q.symbol, q]));
      watchEl.innerHTML = watch.map((w) => {
        const q = qMap.get(w.symbol);
        if (!q) {
          return '<div class="heat-tile" data-market-symbol="' + esc(w.symbol) + '" data-market-class="' + esc(w.asset_class) + '" data-market-name="' + esc(w.name || '') + '">' +
            '<div class="heat-top"><span class="heat-sym">' + esc(w.symbol) + '</span><span class="chip chip-muted">' + esc(w.asset_class) + '</span></div>' +
            '<div class="heat-name">' + esc(w.name || '') + '</div><div class="heat-price">No quote</div></div>';
        }
        const chg = num(q.change_pct);
        const dir = chg === null ? '' : chg > 0 ? 'up' : chg < 0 ? 'down' : '';
        return '<div class="heat-tile ' + dir + '" data-market-symbol="' + esc(q.symbol) + '" data-market-class="' + esc(q.asset_class) + '" data-market-name="' + esc(q.name || '') + '">' +
          '<div class="heat-top"><span class="heat-sym">' + esc(q.symbol) + '</span><span class="chip chip-muted">' + esc(q.asset_class) + '</span></div>' +
          '<div class="heat-name">' + esc(q.name || '') + '</div>' +
          '<div class="heat-price">' + esc(fmtPrice(q.price)) + '</div>' +
          '<div class="heat-chg ' + (chg === null ? '' : chg > 0 ? 'pos' : chg < 0 ? 'neg' : '') + '">' + esc(fmtPct(chg, 2, true)) + '</div></div>';
      }).join('');
    }

    // equity sparkline
    const eqCanvas = $('#ov-equity-chart');
    if (p.exists && p.equity_curve && p.equity_curve.length) TP.drawLineChart(eqCanvas, p.equity_curve);
    else TP.drawEmpty(eqCanvas, 'No equity snapshots yet');

    // risk + execution block
    const dec = risk.latest_decision;
    let riskHtml = '';
    if (dec) {
      riskHtml += stackRow('Latest decision',
        (dec.approved ? '<span class="badge badge-ok">APPROVED</span>' : '<span class="badge badge-error">BLOCKED</span>') +
        (dec.halted ? ' <span class="badge badge-error">HALTED</span>' : '') +
        (dec.new_entries_allowed === false ? ' <span class="badge badge-warn">NO NEW ENTRIES</span>' : ''));
      riskHtml += stackRow('Checked', esc(fmtTs(dec.ts)) + ' · ' + esc(dec.source || 'risk'));
    } else {
      riskHtml += stackRow('Latest decision', '<span class="badge badge-neutral">NO DECISION YET</span>');
    }
    riskHtml += stackRow('Kill switch', p.exists && p.halted ? '<span class="badge badge-error">HALTED</span>' : '<span class="badge badge-ok">CLEAR</span>');
    riskHtml += stackRow('Live gateway', '<span class="badge ' + (live.armed ? (live.real_money ? 'badge-live' : 'badge-armed') : 'badge-locked') + '">' + esc(live.armed ? 'ARMED' : 'LOCKED') + '</span> <span class="card-sub">' + esc(live.mode_label || 'Live broker locked') + '</span>');
    riskHtml += stackRow('Write access', wa.allowed ? '<span class="badge badge-ok">ALLOWED</span> <span class="card-sub">' + esc(wa.reason || '') + '</span>' : '<span class="badge badge-locked">LOCKED</span> <span class="card-sub">' + esc(wa.reason || 'Enter the admin token in Connections') + '</span>');
    const feedErrors = (state.overviewQuotes && state.overviewQuotes.errors) || [];
    riskHtml += stackRow('Public data feeds', feedErrors.length ? '<span class="badge badge-warn">' + feedErrors.length + ' ISSUE(S)</span>' : '<span class="badge badge-ok">OK</span>');
    if (dec && dec.reasons && dec.reasons.length) {
      riskHtml += '<div class="fine-print">' + esc(dec.reasons.slice(0, 3).join(' · ')) + '</div>';
    }
    $('#ov-risk').innerHTML = riskHtml;

    const ovPulse = $('#ov-pulse');
    if (ovPulse) ovPulse.innerHTML = TP.pulseHtml(s.pulse || {});
    $('#ov-news').innerHTML = TP.newsHtml(s.news || []);
  }

  async function quickScan(btn) {
    await withBusy(btn, 'Scanning…', async () => {
      try {
        const res = await api('/api/terminal/sniper/scan', { method: 'POST', body: { asset_class: 'all', timeframe: 'auto' } });
        const nErr = (res.errors || []).length;
        toast('Scan finished: ' + res.n_candidates + ' setup(s) from ' + res.n_scanned + ' scanned' + (nErr ? ' · ' + nErr + ' feed issue(s)' : ''), nErr ? '' : 'ok');
        const hist = await api('/api/terminal/sniper').catch(() => null);
        if (hist && hist.scan) { state.sniper.scan = hist.scan; state.sniper.history = hist.history || []; }
        await refreshOverview();
      } catch (err) { toast(err.message, 'err'); }
    });
  }

  async function paperCycleOverview(btn) {
    await withBusy(btn, 'Running paper cycle…', async () => {
      try {
        const res = await api('/api/terminal/paper/cycle', { method: 'POST', body: {} });
        const fills = (res.fills || []).length;
        toast('Paper cycle ' + (res.status || 'done') + ': ' + fills + ' fill(s), equity ' + fmtMoney(res.equity) + (res.halted ? ' · HALTED' : ''), res.halted ? '' : 'ok');
        await refreshOverview();
      } catch (err) { toast(err.message, 'err'); }
    });
  }

  function openMarket(symbol, assetClass, name) {
    state.marketPick = { symbol: symbol, asset_class: assetClass, name: name || '' };
    showView('markets');
  }

  function openOptionsUnderlying(symbol) {
    state.options.pending = symbol;
    showView('options');
  }

  // ================================================================ sniper
  async function loadSniper() {
    const data = await api('/api/terminal/sniper');
    state.sniper.scan = data.scan || null;
    state.sniper.history = data.history || [];
    renderSniper();
  }

  function planCell(label, value) {
    return '<div class="plan-cell"><span class="l">' + esc(label) + '</span><span class="v">' + esc(value) + '</span></div>';
  }

  function candidateCard(c) {
    const extra = c.extra || {};
    const isOption = c.asset_class === 'crypto_option' || c.asset_class === 'stock_option';
    const gcls = gradeClass(c.grade);
    const score = num(c.score) || 0;
    const chg = num(c.change_pct);
    const chgCls = chg === null ? '' : chg > 0 ? 'pos' : chg < 0 ? 'neg' : '';
    let html = '<div class="card setup-card ' + gcls + '">';
    html += '<div class="setup-top"><div><div class="setup-id"><span class="grade-badge ' + gcls + '">' + esc(c.grade || 'D') + '</span>' +
      '<span class="setup-symbol">' + esc(c.symbol) + '</span>' + biasBadge(c.bias) +
      (isOption ? '<span class="chip chip-violet">option idea</span>' : '') + '</div>' +
      '<div class="setup-name">' + esc(c.name || '') + ' · ' + esc(assetClassLabel(c.asset_class)) + '</div></div>' +
      '<div class="setup-score"><div class="score-num">' + esc(fmtNum(score, 0)) + '<span class="score-cap"> / 100</span></div><div class="score-cap">score</div></div></div>';
    html += '<div class="score-bar"><i style="width:' + Math.max(2, Math.min(100, score)) + '%"></i></div>';
    html += '<div class="setup-meta"><span class="chip chip-cyan">' + esc(c.setup || '') + '</span>' +
      '<span class="chip chip-muted">' + esc(String(c.timeframe || '').toUpperCase()) + '</span>' +
      '<span class="setup-price">' + esc(fmtPrice(c.price)) + '</span>' +
      '<span class="' + chgCls + '">' + esc(fmtPct(chg, 2, true)) + '</span>' +
      '<span>RSI ' + esc(fmtNum(c.rsi, 1)) + '</span><span>ATR ' + esc(fmtPct(c.atr_pct, 2, false)) + '</span>' +
      '<span>Vol ' + esc(fmtNum(c.volume_ratio, 2)) + 'x</span></div>';
    if (isOption) {
      const om = extra.option_metrics || {};
      const chips = [];
      if (om.atm_iv !== null && om.atm_iv !== undefined) chips.push('<span class="chip chip-violet">ATM IV ' + esc(fmtPct(om.atm_iv, 1, false)) + '</span>');
      const pcr = om.pcr_oi !== null && om.pcr_oi !== undefined ? om.pcr_oi : om.pcr_volume;
      if (pcr !== null && pcr !== undefined) chips.push('<span class="chip">PCR ' + esc(fmtNum(pcr, 2)) + '</span>');
      if (om.skew !== null && om.skew !== undefined) chips.push('<span class="chip">Skew ' + esc(fmtVolPts(om.skew)) + '</span>');
      if (om.max_pain !== null && om.max_pain !== undefined) chips.push('<span class="chip">Max pain ' + esc(fmtPrice(om.max_pain)) + '</span>');
      if (om.dte !== null && om.dte !== undefined) chips.push('<span class="chip">DTE ' + esc(fmtNum(om.dte, 0)) + '</span>');
      if (chips.length) html += '<div class="chips">' + chips.join('') + '</div>';
    }
    html += '<div class="plan-grid">' + planCell('Entry', fmtPrice(c.entry)) + planCell('Stop', fmtPrice(c.stop)) + planCell('Target', fmtPrice(c.target)) +
      planCell('Reward / risk', fmtNum(c.reward_risk, 2)) + planCell('Size (units)', fmtQty(c.position_size)) + planCell('Notional', fmtMoney(c.position_notional, 0)) + '</div>';
    if (isOption) {
      html += '<div class="fine-print">Plan levels refer to the underlying price' + (extra.underlying_symbol ? ' (' + esc(extra.underlying_symbol) + ')' : '') + '. The listed structure is a descriptive overlay idea, not an order.</div>';
    }
    const reasons = c.reasons || [];
    if (reasons.length) html += '<ul class="reason-list">' + reasons.slice(0, 5).map((r) => '<li>' + esc(r) + '</li>').join('') + '</ul>';
    html += '<div class="setup-foot">';
    if (isOption) {
      html += '<button class="btn btn-primary btn-sm" type="button" data-open-options="' + esc(c.symbol) + '">Options chain</button>';
      if (extra.underlying_symbol) {
        html += '<button class="btn btn-ghost btn-sm" type="button" data-chart-symbol="' + esc(extra.underlying_symbol) + '" data-chart-class="' + esc(c.asset_class === 'crypto_option' ? 'crypto' : 'stock') + '" data-chart-name="' + esc(c.name || '') + '">Chart underlying</button>';
      }
    } else {
      html += '<button class="btn btn-primary btn-sm" type="button" data-ticket-symbol="' + esc(c.symbol) + '" data-ticket-class="' + esc(c.asset_class) + '" data-ticket-side="' + esc(c.bias === 'SHORT' ? 'sell' : 'buy') + '" data-ticket-qty="' + esc(c.position_size) + '">Paper ticket</button>';
      html += '<button class="btn btn-ghost btn-sm" type="button" data-chart-symbol="' + esc(c.symbol) + '" data-chart-class="' + esc(c.asset_class) + '" data-chart-name="' + esc(c.name || '') + '">Chart</button>';
    }
    html += '<span class="card-sub">Risk budget ' + esc(fmtMoney(c.risk_amount, 0)) + ' · paper only</span></div></div>';
    return html;
  }

  function renderSniper() {
    const { scan, history, rejectedOpen } = state.sniper;
    const metaEl = $('#sniper-meta');
    const statsEl = $('#sniper-stats');
    const candEl = $('#sniper-candidates');
    const rejToggle = $('#sniper-rejected-toggle');
    const rejEl = $('#sniper-rejected');
    const histEl = $('#sniper-history');

    if (!scan) {
      metaEl.innerHTML = 'No scan recorded yet. Run a scan above, or wait for the enabled automation rule.';
      statsEl.innerHTML = '';
      candEl.innerHTML = '<div class="card empty">No scan loaded yet. Choose a market and run a scan.</div>';
      rejEl.hidden = true;
      rejEl.innerHTML = '';
      if (rejToggle) { rejToggle.textContent = 'Show'; rejToggle.hidden = true; }
      histEl.innerHTML = '<div class="empty">No scans recorded yet.</div>';
      return;
    }

    const errors = scan.errors || [];
    let meta = 'Scan ' + esc(fmtTs(scan.ts)) + ' · ' + esc(scopeLabel(scan.asset_class)) + ' · ' +
      esc(scan.timeframe === 'auto' ? 'Auto timeframe' : String(scan.timeframe).toUpperCase()) + ' · ' +
      esc(fmtInt(scan.n_scanned)) + ' scanned · ' + esc(fmtInt(scan.duration_ms)) + ' ms ' + statusBadge(scan.status);
    if (errors.length) {
      meta += ' <span class="chip chip-red" title="' + esc(errors.map((e) => (e.symbol || '*') + ': ' + (e.error || '')).join(' | ')) + '">' + errors.length + ' feed issue(s)</span>';
    }
    metaEl.innerHTML = meta;

    const gc = scan.grade_counts || {};
    statsEl.innerHTML = [
      statPill('Scanned', fmtInt(scan.n_scanned)),
      statPill('Eligible', fmtInt(scan.n_candidates), (scan.n_candidates || 0) > 0 ? 'pos' : ''),
      statPill('Rejected', fmtInt(scan.n_rejected)),
      statPill('Grade A+', fmtInt(gc['A+'] || 0)),
      statPill('Grade A', fmtInt(gc.A || 0)),
      statPill('Grade B', fmtInt(gc.B || 0)),
      statPill('Grade C', fmtInt(gc.C || 0)),
      statPill('Filters', 'min score ' + fmtNum(scan.filters && scan.filters.min_score, 0)),
    ].join('');

    const candidates = scan.candidates || [];
    candEl.innerHTML = candidates.length
      ? candidates.map(candidateCard).join('')
      : '<div class="card empty">No eligible setups in this scan. Open "Rejected candidates" below to see why each symbol failed.</div>';

    const rejected = scan.rejected || [];
    if (rejToggle) rejToggle.hidden = rejected.length === 0;
    rejEl.hidden = !(rejectedOpen && rejected.length);
    if (rejToggle) rejToggle.textContent = rejectedOpen ? 'Hide' : 'Show';
    if (rejected.length) {
      const rows = rejected.map((c) => '<tr><td><strong>' + esc(c.symbol) + '</strong></td><td>' + esc(assetClassLabel(c.asset_class)) + '</td>' +
        '<td class="num">' + esc(fmtNum(c.score, 1)) + '</td><td>' + gradeBadge(c.grade) + '</td>' +
        '<td class="wrap">' + esc((c.reject_reasons || []).join('; ') || '—') + '</td></tr>').join('');
      rejEl.innerHTML = '<table class="data-table"><thead><tr><th>Symbol</th><th>Class</th><th class="num">Score</th><th>Grade</th><th>Reject reasons</th></tr></thead><tbody>' + rows + '</tbody></table>';
    } else {
      rejEl.innerHTML = '<div class="empty">No rejected candidates recorded for this scan.</div>';
    }

    if (history && history.length) {
      const rows = history.map((h) => '<tr><td>' + esc(fmtTs(h.ts)) + '</td><td>' + esc(scopeLabel(h.asset_class)) + '</td>' +
        '<td>' + esc(String(h.timeframe || '').toUpperCase()) + '</td><td>' + statusBadge(h.status) + '</td>' +
        '<td class="num">' + esc(fmtInt(h.n_scanned)) + '</td><td class="num">' + esc(fmtInt(h.n_candidates)) + '</td>' +
        '<td class="num">' + esc(fmtInt(h.duration_ms)) + '</td></tr>').join('');
      histEl.innerHTML = '<table class="data-table"><thead><tr><th>When</th><th>Scope</th><th>Timeframe</th><th>Status</th><th class="num">Scanned</th><th class="num">Setups</th><th class="num">Duration ms</th></tr></thead><tbody>' + rows + '</tbody></table>';
    } else {
      histEl.innerHTML = '<div class="empty">No scans recorded yet.</div>';
    }
  }

  async function submitSniperForm(event) {
    event.preventDefault();
    const btn = $('#sniper-scan-btn');
    const body = {
      asset_class: $('#sniper-asset').value,
      timeframe: $('#sniper-timeframe').value,
      filters: {
        min_score: Number($('#sniper-grade').value),
        equity: Number($('#sniper-equity').value) || 100000,
        risk_pct: Number($('#sniper-risk').value) || 1,
      },
    };
    const symbols = $('#sniper-symbols').value.trim();
    if (symbols) body.symbols = symbols;
    await withBusy(btn, 'Scanning…', async () => {
      try {
        const result = await api('/api/terminal/sniper/scan', { method: 'POST', body });
        const nErr = (result.errors || []).length;
        toast('Scan finished: ' + result.n_candidates + ' setup(s) from ' + result.n_scanned + ' scanned' + (nErr ? ' · ' + nErr + ' feed issue(s)' : ''), nErr ? '' : 'ok');
        const hist = await api('/api/terminal/sniper').catch(() => null);
        state.sniper.scan = (hist && hist.scan) || result;
        state.sniper.history = (hist && hist.history) || [];
        renderSniper();
        reloadSummary().catch(() => {});
      } catch (err) { toast(err.message, 'err'); }
    });
  }

  function bindMarketEvents() {
    const scanBtn = $('#ov-scan-btn');
    if (scanBtn) scanBtn.addEventListener('click', () => quickScan(scanBtn));
    const paperBtn = $('#ov-paper-btn');
    if (paperBtn) paperBtn.addEventListener('click', () => paperCycleOverview(paperBtn));
    const openSniperBtn = $('#ov-sniper-open');
    if (openSniperBtn) openSniperBtn.addEventListener('click', () => showView('sniper'));
    const openMarketsBtn = $('#ov-markets-open');
    if (openMarketsBtn) openMarketsBtn.addEventListener('click', () => showView('markets'));
    const openResearchBtn = $('#ov-research-open');
    if (openResearchBtn) openResearchBtn.addEventListener('click', () => showView('research'));

    const ovSniper = $('#ov-sniper');
    if (ovSniper) ovSniper.addEventListener('click', (event) => {
      if (event.target.closest('tr[data-open-sniper]')) showView('sniper');
    });
    const ovWatch = $('#ov-watch');
    if (ovWatch) ovWatch.addEventListener('click', (event) => {
      const tile = event.target.closest('[data-market-symbol]');
      if (tile) openMarket(tile.dataset.marketSymbol, tile.dataset.marketClass, tile.dataset.marketName || '');
    });

    const form = $('#sniper-form');
    if (form) form.addEventListener('submit', submitSniperForm);
    TP.attachSymbolSearch($('#sniper-symbols'), $('#sniper-symbols-list'), { allowCrypto: true });
    const rejToggle = $('#sniper-rejected-toggle');
    if (rejToggle) rejToggle.addEventListener('click', () => {
      state.sniper.rejectedOpen = !state.sniper.rejectedOpen;
      renderSniper();
    });
    const candidates = $('#sniper-candidates');
    if (candidates) candidates.addEventListener('click', (event) => {
      const ticketBtn = event.target.closest('[data-ticket-symbol]');
      if (ticketBtn) {
        if (typeof TP.prefillTicket === 'function') {
          TP.prefillTicket({
            symbol: ticketBtn.dataset.ticketSymbol,
            asset_class: ticketBtn.dataset.ticketClass,
            side: ticketBtn.dataset.ticketSide || 'buy',
            quantity: num(ticketBtn.dataset.ticketQty),
          });
        }
        return;
      }
      const optionsBtn = event.target.closest('[data-open-options]');
      if (optionsBtn) { openOptionsUnderlying(optionsBtn.dataset.openOptions); return; }
      const chartBtn = event.target.closest('[data-chart-symbol]');
      if (chartBtn) openMarket(chartBtn.dataset.chartSymbol, chartBtn.dataset.chartClass, chartBtn.dataset.chartName || '');
    });
  }

  TP.refreshOverview = refreshOverview;
  TP.renderOverview = renderOverview;
  TP.loadSniper = loadSniper;
  TP.renderSniper = renderSniper;
  TP.openMarket = openMarket;
  TP.openOptionsUnderlying = openOptionsUnderlying;
  TP.bindMarketEvents = bindMarketEvents;
})();
