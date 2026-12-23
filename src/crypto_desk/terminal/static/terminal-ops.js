/* TraderPro Terminal: research and connections views, event wiring, boot. */
(() => {
  'use strict';
  const TP = window.TP;
  const {
    $, $$, esc, num, api, toast, state, withBusy, reloadSummary, applyShell, showView, openTokenModal, safeUrl,
    fmtNum, fmtInt, fmtMoney, fmtPct, fmtTs, kpiCard, stackRow, emptyRow,
  } = TP;

  // ================================================================ research
  async function loadResearch() {
    const r = await api('/api/terminal/research');
    state.research = r;
    const rep = r.latest_report;
    if (state.researchReport && rep && state.researchReport.reportId !== rep.report_id) state.researchReport = null;
    renderResearch();
  }

  function renderResearchReport() {
    const el = $('#research-report');
    if (!el) return;
    const rep = state.research && state.research.latest_report;
    const saved = state.researchReport;
    if (saved && saved.text) {
      el.innerHTML = '<div class="meta-line">' + esc(saved.reportDate || '') + (saved.createdAt ? ' · ' + esc(fmtTs(saved.createdAt)) : '') +
        ' · ' + esc(String(saved.sections || 0)) + ' sections · Markdown preview</div>' +
        '<pre class="report-pre">' + esc(saved.text) + '</pre>';
    } else if (rep) {
      el.innerHTML = '<div class="empty">Latest report: ' + esc(rep.report_date) + ' (' + esc(String(rep.n_sections)) + ' sections). Click "Load report preview" to fetch the Markdown.</div>';
    } else {
      el.innerHTML = '<div class="empty">No daily report has been generated yet. Run a report refresh rule or the CLI report step.</div>';
    }
  }

  async function loadReportPreview() {
    const btn = $('#research-report-btn');
    await withBusy(btn, 'Loading report…', async () => {
      try {
        const res = await fetch('/report', { cache: 'no-store' });
        const text = await res.text();
        if (!res.ok) {
          let msg = 'No report available.';
          try { const j = JSON.parse(text); if (j && j.error) msg = j.error; } catch (err) { /* keep default */ }
          throw new Error(msg);
        }
        const rep = (state.research && state.research.latest_report) || {};
        state.researchReport = {
          reportId: rep.report_id || null,
          reportDate: rep.report_date || '',
          createdAt: rep.created_at || '',
          sections: rep.n_sections || 0,
          text: text,
        };
        renderResearchReport();
        toast('Report loaded.', 'ok');
      } catch (err) { toast(err.message, 'err'); }
    });
  }

  function renderResearch() {
    const r = state.research;
    if (!r) return;
    const v = r.validations || {};
    const d = r.data || {};
    const strat = r.strategies || {};
    const exp = r.experiments || {};
    const stratTotal = Object.values(strat).reduce((a, b) => a + Number(b || 0), 0);
    const expTotal = Object.values(exp).reduce((a, b) => a + Number(b || 0), 0);
    const expKinds = Object.entries(exp).map(([k, n]) => k + ' ' + n).join(' · ');
    const rep = r.latest_report;

    const statsEl = $('#research-stats');
    if (statsEl) {
      statsEl.innerHTML = [
        kpiCard('Validations passed', (v.passed || 0) + ' / ' + (v.total || 0), 'All holdout gates must pass'),
        kpiCard('Validated strategies', String(strat.validated || 0), stratTotal + ' registered · candidate ' + (strat.candidate || 0)),
        kpiCard('ML models', String(d.ml_models || 0), 'Optional; same holdout gates'),
        kpiCard('Experiments', String(expTotal), expKinds || 'No experiments yet'),
        kpiCard('Candles stored', fmtInt(d.candles), (d.symbols || 0) + ' symbol(s) · ' + fmtInt(d.funding_rows) + ' funding rows'),
        kpiCard('News articles', fmtInt(d.news_articles), 'Stored public RSS'),
        kpiCard('Anomalies', fmtInt(d.anomalies), 'Causal volume and funding outliers'),
        kpiCard('Latest report', rep ? String(rep.report_date) : 'None', rep ? rep.n_sections + ' sections · ' + fmtTs(rep.created_at) : 'Not generated yet'),
      ].join('');
    }

    const vals = v.latest || [];
    const valEl = $('#research-validations');
    if (valEl) {
      if (!vals.length) {
        valEl.innerHTML = emptyRow(8, 'No holdout validations yet.');
      } else {
        valEl.innerHTML = '<table class="data-table"><thead><tr><th>Symbol</th><th>Family</th><th>Strategy</th><th>Gates</th><th class="num">Holdout</th><th class="num">Sharpe</th><th class="num">Max DD</th><th class="num">Trades</th></tr></thead><tbody>' +
          vals.map((x) => {
            const h = x.holdout || {};
            return '<tr><td><strong>' + esc(x.symbol) + '</strong></td><td>' + esc(String(x.family || '').toUpperCase()) + '</td>' +
              '<td class="contract-cell" title="' + esc(x.strategy_id || '') + '">' + esc(x.strategy_id || '—') + '</td>' +
              '<td>' + (x.passed ? '<span class="badge badge-ok">PASS</span>' : '<span class="badge badge-error">FAIL</span>') + '</td>' +
              '<td class="num ' + (num(h.total_return) > 0 ? 'pos' : num(h.total_return) < 0 ? 'neg' : '') + '">' + esc(fmtPct(h.total_return)) + '</td>' +
              '<td class="num">' + esc(fmtNum(h.sharpe)) + '</td>' +
              '<td class="num">' + esc(fmtPct(h.max_drawdown, 2, false)) + '</td>' +
              '<td class="num">' + esc(fmtInt(h.trades_closed)) + '</td></tr>';
          }).join('') + '</tbody></table>';
      }
    }

    const stratEl = $('#research-strategies');
    if (stratEl) {
      const rows = r.strategy_rows || [];
      if (!rows.length) {
        stratEl.innerHTML = emptyRow(5, 'No strategies registered yet.');
      } else {
        stratEl.innerHTML = '<table class="data-table"><thead><tr><th>Strategy</th><th>Name</th><th>Template</th><th>Status</th><th>Created</th></tr></thead><tbody>' +
          rows.map((s) => {
            const st = String(s.status || '');
            const cls = st === 'validated' ? 'badge-ok' : st === 'candidate' ? 'badge-info' : st === 'rejected' ? 'badge-error' : 'badge-neutral';
            return '<tr><td class="contract-cell" title="' + esc(s.strategy_id || '') + '">' + esc(s.strategy_id || '') + '</td>' +
              '<td>' + esc(s.name || '') + '</td><td>' + esc(s.template || '') + '</td>' +
              '<td><span class="badge ' + cls + '">' + esc(st || 'unknown') + '</span></td>' +
              '<td class="nowrap">' + esc(fmtTs(s.created_at)) + '</td></tr>';
          }).join('') + '</tbody></table>';
      }
    }

    const newsEl = $('#research-news');
    if (newsEl) newsEl.innerHTML = TP.newsHtml(r.news || []);

    const anEl = $('#research-anomalies');
    if (anEl) {
      const anomalies = r.anomalies || [];
      if (!anomalies.length) {
        anEl.innerHTML = emptyRow(6, 'No anomalies recorded.');
      } else {
        anEl.innerHTML = '<table class="data-table"><thead><tr><th>Available</th><th>Symbol</th><th>Kind</th><th>Direction</th><th class="num">Value</th><th class="num">Score</th></tr></thead><tbody>' +
          anomalies.map((a) => '<tr><td class="nowrap">' + esc(fmtTs(a.available_at)) + '</td><td><strong>' + esc(a.symbol) + '</strong></td><td>' + esc(a.kind || '') + '</td><td>' + esc(a.direction || '') + '</td><td class="num">' + esc(fmtNum(a.value, 4)) + '</td><td class="num">' + esc(fmtNum(a.score, 2)) + '</td></tr>').join('') +
          '</tbody></table>';
      }
    }

    renderResearchReport();
  }

  // ================================================================ connections
  async function loadConnections() {
    const results = await Promise.all([api('/api/terminal/connections'), api('/api/terminal/summary')]);
    state.connections = results[0];
    state.summary = results[1];
    applyShell();
    renderConnections();
  }

  function setConnMsg(text, kind) {
    state.connectionsMsg = text ? { text: text, kind: kind || 'ok' } : null;
    const el = $('#conn-live-result');
    if (!el) return;
    el.innerHTML = text ? '<span class="' + (kind === 'err' ? 'neg' : 'pos') + '">' + esc(text) + '</span>' : '';
  }

  function renderConnections() {
    const data = state.connections;
    if (!data) return;
    const live = data.live || {};
    const wa = (state.summary && state.summary.write_access) || { allowed: false, reason: 'Summary unavailable', token_required: true };

    // providers
    const pEl = $('#conn-providers');
    if (pEl) {
      const providers = data.providers || [];
      let html = providers.map((p) => '<div class="provider-row"><div><div class="provider-name">' + esc(p.name) + '</div>' +
        '<div class="provider-use">' + esc(p.use || '') + '</div></div><span class="badge badge-ok">PUBLIC · NO KEY</span></div>').join('');
      if (!providers.length) html = '<div class="empty">No provider status available.</div>';
      html += '<div class="fine-print">Cached responses: ' + esc(String(data.cache_entries || 0)) + '. Public endpoints can be delayed or rate-limited. Feed errors never block paper ledgers.</div>';
      const errs = Object.entries(data.provider_errors || {});
      if (errs.length) {
        html += '<div class="fine-print neg">Recent feed errors: ' + esc(errs.map((pair) => pair[0] + ': ' + ((pair[1] && pair[1].error) || String(pair[1]))).join(' | ')) + '</div>';
      }
      pEl.innerHTML = html;
    }

    // admin token
    const tokenEl = $('#conn-token');
    if (tokenEl) {
      tokenEl.innerHTML = stackRow('Write actions', wa.allowed ? '<span class="badge badge-ok">ALLOWED</span>' : '<span class="badge badge-locked">LOCKED</span>') +
        stackRow('Reason', esc(wa.reason || '')) +
        stackRow('Browser token', state.token ? 'Saved in this tab' : 'Not set') +
        '<p class="fine-print">Set DESK_ADMIN_TOKEN on the server, restart, and enter the same value here. The browser sends it as X-Desk-Token. It stays in sessionStorage and is never written to DuckDB or logs.</p>' +
        '<div class="btn-row"><button class="btn btn-primary btn-sm" type="button" data-open-token="1">' + (state.token ? 'Change token' : 'Enter admin token') + '</button>' +
        (state.token ? '<button class="btn btn-ghost btn-sm" type="button" data-clear-token="1">Clear token</button>' : '') + '</div>';
    }

    // paper gateway
    const paperEl = $('#conn-paper');
    if (paperEl) {
      const pg = data.paper_gateway || {};
      paperEl.innerHTML = '<div class="card-head"><div><h2>Paper gateway</h2><p class="card-sub">Strategy paper loop and sim order ticket</p></div><span class="badge badge-ok">ACTIVE</span></div>' +
        stackRow('Mode', 'Paper only') +
        stackRow('Ticket book', esc(pg.book || 'sim-ticket')) +
        stackRow('Strategy account', esc(pg.strategy_account || 'paper')) +
        '<p class="fine-print">Both paper books use DuckDB ledgers and public quotes. Market and marketable-limit fills apply fees and slippage. No real order leaves this path.</p>';
    }

    // live broker
    const liveEl = $('#conn-live');
    if (liveEl) {
      const badgeCls = live.submit_unlocked ? (live.real_money ? 'badge-live' : 'badge-warn') : 'badge-locked';
      let html = '<div class="card-head"><div><h2>Live broker · Alpaca</h2><p class="card-sub">Limit-only gateway with server env gates and session arming.</p></div>' +
        '<span class="badge ' + badgeCls + '">' + esc(live.mode_label || 'Locked') + '</span></div>';
      html += stackRow('Broker', 'Alpaca Trading API v2');
      html += stackRow('Environment', esc(live.environment || 'paper'));
      html += stackRow('API keys', live.configured ? '<span class="pos">Configured on server</span>' : '<span class="muted">Missing</span>');
      html += stackRow('Env gate', live.gate_ok ? '<span class="pos">Unlocked</span>' : '<span class="muted">Locked</span>');
      html += stackRow('Order path', live.submit_unlocked ? '<span class="pos">Unlocked</span>' : '<span class="muted">Locked</span>');
      html += stackRow('Session', live.armed ? '<span class="badge badge-armed">ARMED · ' + esc(String(live.remaining_seconds || 0)) + 's left</span>' : '<span class="badge badge-locked">NOT ARMED</span>');
      html += stackRow('Credential test', live.verified_with_credentials ? '<span class="pos">Verified</span>' : '<span class="warn">Not verified (mock tests only)</span>');
      if ((live.reasons || []).length) {
        html += '<div class="fine-print warn">To unlock:</div><ul class="conn-list">' + live.reasons.map((s) => '<li>' + esc(s) + '</li>').join('') + '</ul>';
      }
      html += '<div class="fine-print">Server env: ' + (live.env_vars || []).map((x) => '<code>' + esc(x) + '</code>').join(' · ') + '</div>';
      html += '<div class="fine-print">' + esc(live.order_policy || '') + '</div>';
      liveEl.innerHTML = html;
    }

    // arm controls
    const armForm = $('#conn-arm-form');
    if (armForm) armForm.hidden = !live.submit_unlocked;
    const disarmBtn = $('#conn-disarm-btn');
    if (disarmBtn) disarmBtn.hidden = !live.armed;
    const testBtn = $('#conn-live-test');
    if (testBtn) testBtn.disabled = !live.configured;
    const phraseInput = $('#conn-arm-phrase');
    if (phraseInput) phraseInput.placeholder = 'Type "' + (live.arm_phrase || 'ARM LIVE TRADING') + '" exactly';

    // live order gate
    const canSubmit = !!(live.submit_unlocked && live.armed);
    const submitBtn = $('#live-submit-btn');
    if (submitBtn) submitBtn.disabled = !canSubmit;
    const wrap = $('#live-order-wrap');
    if (wrap) wrap.classList.toggle('locked', !canSubmit);
    const gateBadge = $('#live-gate-badge');
    if (gateBadge) {
      if (canSubmit) {
        gateBadge.textContent = live.real_money ? 'ARMED · REAL MONEY' : 'ARMED · ALPACA PAPER';
        gateBadge.className = 'badge ' + (live.real_money ? 'badge-live' : 'badge-armed');
      } else if (live.submit_unlocked) {
        gateBadge.textContent = 'UNLOCKED · NOT ARMED';
        gateBadge.className = 'badge badge-warn';
      } else {
        gateBadge.textContent = 'LOCKED';
        gateBadge.className = 'badge badge-locked';
      }
    }

    // last live message
    const msgEl = $('#conn-live-result');
    if (msgEl) {
      msgEl.innerHTML = state.connectionsMsg
        ? '<span class="' + (state.connectionsMsg.kind === 'err' ? 'neg' : 'pos') + '">' + esc(state.connectionsMsg.text) + '</span>'
        : '';
    }

    // audits
    const auditsEl = $('#conn-audits');
    if (auditsEl) {
      const audits = data.execution_audits || [];
      if (!audits.length) {
        auditsEl.innerHTML = emptyRow(9, 'No live order attempts yet.');
      } else {
        auditsEl.innerHTML = '<table class="data-table"><thead><tr><th>When</th><th>Mode</th><th>Symbol</th><th>Side</th><th class="num">Qty</th><th class="num">Limit</th><th>Status</th><th>Broker order id</th><th>Error</th></tr></thead><tbody>' +
          audits.map((a) => '<tr><td class="nowrap">' + esc(fmtTs(a.ts)) + '</td><td>' + esc(a.mode || '') + '</td><td><strong>' + esc(a.symbol || '') + '</strong></td>' +
            '<td>' + esc(a.side || '') + '</td><td class="num">' + esc(String(a.quantity === null || a.quantity === undefined ? '—' : a.quantity)) + '</td>' +
            '<td class="num">' + esc(String(a.limit_price === null || a.limit_price === undefined ? '—' : a.limit_price)) + '</td>' +
            '<td>' + TP.statusBadge(a.status || 'unknown') + '</td><td class="contract-cell">' + esc(a.broker_order_id || '—') + '</td><td class="wrap">' + esc(a.error || '—') + '</td></tr>').join('') +
          '</tbody></table>';
      }
    }

    // telegram
    const tgEl = $('#conn-telegram');
    if (tgEl) {
      const tg = data.telegram || {};
      tgEl.innerHTML = stackRow('Mode', tg.configured ? '<span class="badge badge-ok">TELEGRAM</span>' : '<span class="badge badge-paper">DRY-RUN OUTBOX</span>') +
        stackRow('Configured', tg.configured ? 'Yes' : 'No') +
        '<p class="fine-print">Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID on the server for real alerts. Otherwise alerts go to the dry-run outbox. Sniper alerts fire only when a setup meets the rule grade and the rule has "Send Telegram alert" enabled.</p>';
    }

    // migrations
    const noteEl = $('#conn-migration-note');
    if (noteEl) noteEl.textContent = data.migration_note || '';
    const migEl = $('#conn-migrations');
    if (migEl) {
      const mig = data.migrations || [];
      if (!mig.length) {
        migEl.innerHTML = '<div class="empty">No feature map entries.</div>';
      } else {
        migEl.innerHTML = '<table class="data-table"><thead><tr><th>Project</th><th>Source focus</th><th>Adapted in TraderPro</th><th>Status</th></tr></thead><tbody>' +
          mig.map((m) => {
            const url = safeUrl(m.url);
            const repo = url ? '<a href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + esc(m.repo) + '</a>' : esc(m.repo);
            return '<tr><td>' + repo + '</td><td class="wrap">' + esc(m.source_focus || '') + '</td><td class="wrap">' + esc(m.migrated || '') + '</td>' +
              '<td><span class="badge ' + (m.status === 'implemented' ? 'badge-ok' : 'badge-warn') + '">' + esc(m.status || 'partial') + '</span></td></tr>';
          }).join('') + '</tbody></table>';
      }
    }
  }

  async function onArm(event) {
    event.preventDefault();
    const input = $('#conn-arm-phrase');
    const btn = $('#conn-arm-btn');
    const phrase = input ? input.value : '';
    if (!phrase.trim()) { toast('Type the arm phrase exactly.', 'err'); return; }
    let ok = false;
    await withBusy(btn, 'Arming…', async () => {
      try {
        await api('/api/terminal/live/arm', { method: 'POST', body: { phrase: phrase } });
        ok = true;
      } catch (err) { toast(err.message, 'err'); setConnMsg(err.message, 'err'); }
    });
    if (!ok) return;
    if (input) input.value = '';
    setConnMsg('', 'ok');
    toast('Live session armed. It expires automatically.', 'ok');
    await loadConnections().catch(() => {});
    reloadSummary().catch(() => {});
  }

  async function onDisarm() {
    const btn = $('#conn-disarm-btn');
    let ok = false;
    await withBusy(btn, 'Disarming…', async () => {
      try {
        await api('/api/terminal/live/disarm', { method: 'POST', body: {} });
        ok = true;
      } catch (err) { toast(err.message, 'err'); setConnMsg(err.message, 'err'); }
    });
    if (!ok) return;
    setConnMsg('Live session disarmed.', 'ok');
    toast('Live session disarmed.', 'ok');
    await loadConnections().catch(() => {});
    reloadSummary().catch(() => {});
  }

  async function onLiveTest() {
    const btn = $('#conn-live-test');
    let ok = false;
    await withBusy(btn, 'Testing…', async () => {
      try {
        const res = await api('/api/terminal/live/test', { method: 'POST', body: {} });
        const msg = 'Alpaca connection OK · ' + (res.environment || '') + (res.real_money ? ' (real money)' : ' (paper)') +
          ' · status ' + (res.status || 'n/a') + ' · buying power ' + fmtMoney(res.buying_power) + ' · cash ' + fmtMoney(res.cash);
        setConnMsg(msg, 'ok');
        toast('Alpaca connection OK.', 'ok');
        ok = true;
      } catch (err) {
        setConnMsg(err.message, 'err');
        toast(err.message, 'err');
      }
    });
    if (btn && !ok) btn.disabled = !(state.connections && state.connections.live && state.connections.live.configured);
  }

  async function onLiveOrder(event) {
    event.preventDefault();
    const live = (state.connections && state.connections.live) || {};
    if (!(live.submit_unlocked && live.armed)) {
      toast('Live routing is locked. Unlock the server gates and arm the session first.', 'err');
      return;
    }
    const body = {
      asset_class: $('#live-asset').value,
      symbol: $('#live-symbol').value.trim(),
      side: $('#live-side').value,
      quantity: Number($('#live-qty').value),
      limit_price: Number($('#live-limit').value),
    };
    if (!body.symbol || !(body.quantity > 0) || !(body.limit_price > 0)) {
      toast('Symbol, positive quantity, and positive limit price are required.', 'err');
      return;
    }
    if (live.real_money) {
      const ok = window.confirm('Submit a REAL-MONEY limit order to Alpaca?\n\n' + body.side.toUpperCase() + ' ' + body.quantity + ' ' + body.symbol + ' @ limit ' + body.limit_price + '\n\nThis can place a real order.');
      if (!ok) return;
    }
    const btn = $('#live-submit-btn');
    let done = false;
    let msgText = '';
    let isErr = false;
    await withBusy(btn, 'Submitting…', async () => {
      try {
        const res = await api('/api/terminal/live/order', { method: 'POST', body: body });
        msgText = (res.message || 'Order submitted.') + ' Broker order id: ' + ((res.order && res.order.id) || '—') + ' · client id ' + (res.client_order_id || '—');
        done = true;
      } catch (err) {
        msgText = err.message;
        isErr = true;
      }
    });
    setConnMsg(msgText, isErr ? 'err' : 'ok');
    toast(msgText, isErr ? 'err' : 'ok');
    if (done) {
      const q = $('#live-qty'); if (q) q.value = '';
      const l = $('#live-limit'); if (l) l.value = '';
    }
    await loadConnections().catch(() => {});
    reloadSummary().catch(() => {});
  }

  function bindOpsEvents() {
    const reportBtn = $('#research-report-btn');
    if (reportBtn) reportBtn.addEventListener('click', loadReportPreview);

    const tokenEl = $('#conn-token');
    if (tokenEl) tokenEl.addEventListener('click', (event) => {
      if (event.target.closest('[data-open-token]')) { openTokenModal(); return; }
      if (event.target.closest('[data-clear-token]')) {
        state.token = '';
        try { sessionStorage.removeItem('tp_token'); } catch (err) { /* ignore */ }
        toast('Token cleared from this tab.', 'ok');
        reloadSummary().then(() => TP.refreshCurrent()).catch(() => {});
      }
    });
    const armForm = $('#conn-arm-form');
    if (armForm) armForm.addEventListener('submit', onArm);
    const disarmBtn = $('#conn-disarm-btn');
    if (disarmBtn) disarmBtn.addEventListener('click', onDisarm);
    const testBtn = $('#conn-live-test');
    if (testBtn) testBtn.addEventListener('click', onLiveTest);
    const liveForm = $('#live-form');
    if (liveForm) liveForm.addEventListener('submit', onLiveOrder);
  }

  // ================================================================ boot
  function init() {
    TP.initBase();
    TP.loaders = {
      overview: TP.refreshOverview,
      sniper: TP.loadSniper,
      markets: TP.enterMarkets,
      options: TP.enterOptions,
      automation: TP.loadAutomation,
      portfolio: TP.loadPortfolio,
      risk: TP.loadRisk,
      research: loadResearch,
      connections: loadConnections,
    };
    TP.bindMarketEvents();
    TP.bindDeskEvents();
    TP.bindAutomationEvents();
    TP.bindPortfolioEvents();
    TP.bindRiskEvents();
    bindOpsEvents();

    let resizeTimer = null;
    window.addEventListener('resize', () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        if (state.view === 'markets' && state.markets.chart) TP.drawCandles($('#price-chart'), state.markets.chart);
        if (state.view === 'overview') {
          const p = state.portfolio && state.portfolio.paper;
          if (p && p.equity_curve && p.equity_curve.length) TP.drawLineChart($('#ov-equity-chart'), p.equity_curve);
        }
        if (state.view === 'portfolio') {
          const p = state.portfolio && state.portfolio.paper;
          if (p && p.equity_curve && p.equity_curve.length) TP.drawLineChart($('#pf-equity-chart'), p.equity_curve);
        }
      }, 180);
    });

    setInterval(() => {
      if (document.hidden || state.view !== 'overview') return;
      if (state.token === undefined) return;
      TP.refreshOverview().catch(() => {});
    }, 30000);

    const initial = String(window.location.hash || '').replace('#', '');
    const start = TP.viewNames.includes(initial) ? initial : 'overview';
    reloadSummary()
      .then(() => showView(start))
      .catch((err) => {
        toast(err.message || 'Could not load the terminal summary.', 'err');
        showView(start);
      });
  }

  TP.loadResearch = loadResearch;
  TP.loadConnections = loadConnections;
  TP.init = init;
})();
