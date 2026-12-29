/* TraderPro Terminal: research and connections views, event wiring, boot. */
(() => {
  'use strict';
  const TP = window.TP;
  const {
    $, $$, esc, num, api, toast, state, withBusy, reloadSummary, applyShell, showView, openTokenModal, safeUrl,
    fmtNum, fmtInt, fmtMoney, fmtPct, fmtPrice, fmtQty, fmtTs, kpiCard, stackRow, emptyRow,
  } = TP;

  // Live session countdown: keep a server-clock offset so expiry is accurate even with clock skew.
  let liveClockOffset = 0;
  let liveExpiryNotified = false;

  function syncLiveClock(live) {
    liveExpiryNotified = false;
    if (live && live.armed) {
      const remaining = Math.max(0, Number(live.remaining_seconds) || 0);
      const armedUntil = Number(live.armed_until);
      liveClockOffset = Number.isFinite(armedUntil) && armedUntil > 0
        ? (armedUntil - remaining * 1000) - Date.now()
        : 0;
    } else {
      liveClockOffset = 0;
    }
  }
  TP.syncLiveClock = syncLiveClock;

  function liveRemainingSeconds(live) {
    if (!live || !live.armed) return 0;
    const armedUntil = Number(live.armed_until);
    if (Number.isFinite(armedUntil) && armedUntil > 0) {
      return Math.max(0, Math.ceil((armedUntil - (Date.now() + liveClockOffset)) / 1000));
    }
    return Math.max(0, Math.ceil(Number(live.remaining_seconds) || 0));
  }

  function liveIsArmed(live) {
    return !!(live && live.armed && liveRemainingSeconds(live) > 0);
  }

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

    const pulseEl = $('#research-pulse');
    if (pulseEl) pulseEl.innerHTML = TP.pulseHtml(r.pulse || {});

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

  // ================================================================ research lab
  const LAB_DEFAULT = { crypto: 'BTC/USDT', stock: 'AAPL', etf: 'SPY' };

  function syncLabFields() {
    const assetEl = $('#lab-asset');
    const tfEl = $('#lab-timeframe');
    if (!assetEl) return;
    const cls = assetEl.value;
    if (tfEl) {
      Array.from(tfEl.options).forEach((opt) => {
        const off = cls !== 'crypto' && opt.value === '4h';
        opt.hidden = off;
        opt.disabled = off;
      });
      if (cls !== 'crypto' && tfEl.value === '4h') tfEl.value = '1d';
    }
    const symEl = $('#lab-symbol');
    if (symEl) {
      const cur = symEl.value.trim();
      if (!cur || Object.values(LAB_DEFAULT).includes(cur.toUpperCase())) symEl.value = LAB_DEFAULT[cls] || '';
    }
  }

  function signedLabCell(value) {
    const x = num(value);
    return '<td class="num ' + (x > 0 ? 'pos' : x < 0 ? 'neg' : '') + '">' + esc(fmtPct(value, 2, true)) + '</td>';
  }

  function labGateValue(g) {
    const key = String(g.key || '');
    const value = g.value;
    if (value === null || value === undefined) return '—';
    if (key.includes('return') || key.includes('drawdown')) return fmtPct(value, 2, key.includes('return'));
    if (typeof value === 'number') return fmtNum(value, 2);
    return String(value);
  }

  function labGateHtml(gates) {
    return '<details class="gate-details"><summary>' + gates.filter((g) => g.passed).length + '/' + gates.length + ' gates</summary><ul class="gate-list">' +
      gates.map((g) => '<li class="' + (g.passed ? 'pass' : 'fail') + '"><strong>' + esc(g.passed ? 'PASS' : 'FAIL') + '</strong> ' +
        esc(g.label || g.key) + ' · ' + esc(labGateValue(g)) + ' <span class="muted">(need ' + esc(g.threshold || '') + ')</span></li>').join('') +
      '</ul></details>';
  }

  function labPromoteButton(model, eligible, gates) {
    if (eligible) {
      return '<button class="btn btn-primary btn-sm" type="button" data-lab-promote="' + esc(model) + '">Promote to paper</button>';
    }
    const failedGates = (gates || []).filter((g) => !g.passed);
    const failed = failedGates.length;
    const detail = failedGates.map((g) => esc(g.label || g.key) + ' ' + esc(labGateValue(g)) + ' (need ' + esc(g.threshold || '') + ')').join('; ');
    const title = 'All holdout and walk-forward gates must pass. Failing: ' + failedGates.map((g) => (g.label || g.key) + ' ' + labGateValue(g) + ' (need ' + (g.threshold || '') + ')').join('; ');
    return '<span class="badge badge-error" title="' + esc(title) + '">BLOCKED · ' + (detail || (failed + ' gate(s)')) + '</span>';
  }

  function renderLabPromotion() {
    const promo = state.labPromotion;
    if (!promo) return '';
    if (promo.error) {
      return '<div class="preview-box bad" style="margin-bottom:0.7rem"><div class="preview-head"><strong>Promotion blocked</strong><span class="badge badge-error">REFUSED</span></div>' +
        '<div class="fine-print neg">' + esc(promo.error) + '</div></div>';
    }
    const rule = promo.rule || {};
    const cond = rule.conditions || {};
    return '<div class="preview-box ok" style="margin-bottom:0.7rem"><div class="preview-head"><strong>Promoted to paper: ' + esc(promo.model) + ' on ' + esc(promo.symbol) + '</strong>' +
      '<span class="badge badge-ok">PAPER ONLY</span></div>' +
      '<div class="fine-print">Strategy <span class="contract-cell">' + esc((promo.strategy || {}).strategy_id || '') + '</span> · validation ' + esc(promo.validation_id || '') + '</div>' +
      '<div class="fine-print">Automation rule: ' + esc(rule.name || '—') + ' · ' + esc(rule.enabled ? 'enabled' : 'paused') +
      ((promo.paper_ready === false && promo.paper_ready_reason) ? ' · ' + esc(promo.paper_ready_reason) : '') +
      ' · max $' + esc(String(cond.paper_max_order_notional !== undefined ? cond.paper_max_order_notional : 250)) + '/order, ' +
      esc(String(cond.paper_max_orders_per_run !== undefined ? cond.paper_max_orders_per_run : 1)) + '/run, ' +
      esc(String(cond.paper_max_orders_per_day !== undefined ? cond.paper_max_orders_per_day : 2)) + '/day · no live orders</div></div>';
  }

  function renderLab(r) {
    const meta = $('#lab-meta');
    const out = $('#lab-out');
    if (state.lastLab) state.lastLab.result = r;
    if (meta) {
      const wf = r.walk_forward || {};
      meta.textContent = r.symbol + ' · ' + String(r.timeframe || '').toUpperCase() + ' · ' + fmtInt(r.bars) + ' bars · ' +
        fmtInt(r.train_rows) + ' train / ' + fmtInt(r.test_rows) + ' holdout rows · fees ' + fmtNum(r.fee_bps, 1) +
        ' bps + slippage ' + fmtNum(r.slippage_bps, 1) + ' bps = ' + fmtNum(r.cost_bps, 1) + ' bps per change · walk-forward ' +
        fmtInt(wf.n_folds) + ' fold(s)';
    }
    if (!out) return;
    const models = r.models || [];
    const modelRows = models.map((m) => {
      const wf = m.walk_forward || {};
      return '<tr><td><strong>' + esc(m.name) + '</strong><div class="fine-print">' + esc(m.description || '') + '</div>' + labGateHtml(m.gates || []) + '</td>' +
        '<td class="num">' + esc(fmtPct(m.accuracy, 1, false)) + '</td>' + signedLabCell(m.strategy_return) +
        '<td class="num ' + (num(wf.strategy_return) > 0 ? 'pos' : num(wf.strategy_return) < 0 ? 'neg' : '') + '">' + esc(fmtPct(wf.strategy_return, 2, true)) + '</td>' +
        signedLabCell(m.buy_hold_return) +
        '<td class="num">' + esc(fmtPct(m.max_drawdown, 2, false)) + '</td><td class="num">' + esc(fmtInt(m.trades)) + '</td>' +
        '<td>' + labPromoteButton(m.name, !!m.eligible_for_promotion, m.gates || []) + '</td></tr>';
    }).join('');
    const rl = r.rl || {};
    const rlwf = rl.walk_forward || {};
    const rlRows = [
      ['Strategy return (holdout)', fmtPct(rl.strategy_return, 2, true), num(rl.strategy_return)],
      ['Walk-forward return (' + fmtInt(rlwf.n_folds) + ' fold)', fmtPct(rlwf.strategy_return, 2, true), num(rlwf.strategy_return)],
      ['Buy & hold (holdout)', fmtPct(rl.buy_hold_return, 2, true), num(rl.buy_hold_return)],
      ['Max drawdown', fmtPct(rl.max_drawdown, 2, false), null],
      ['Trades / long bars', fmtInt(rl.trades) + ' / ' + fmtInt(rl.long_bars), null],
      ['Hit rate on long bars', rl.hit_rate === null || rl.hit_rate === undefined ? '—' : fmtPct(rl.hit_rate, 1, false), null],
      ['Final position', rl.final_position || '—', null],
      ['Q-table', fmtInt(rl.states) + ' states · alpha ' + fmtNum(rl.alpha, 2) + ' · gamma ' + fmtNum(rl.gamma, 2), null],
    ];
    const qRows = (rl.q_table || [])
      .filter((q) => q.action === 'long' || (num(q.q_flat) || 0) > 0 || (num(q.q_long) || 0) > 0)
      .slice(0, 16)
      .map((q) => '<tr><td>' + esc(q.state) + '</td><td class="num">' + esc(fmtNum(q.q_flat, 4)) + '</td><td class="num">' + esc(fmtNum(q.q_long, 4)) + '</td><td>' + esc(q.action) + '</td></tr>')
      .join('');
    const wfRows = models.map((m) => {
      const wf = m.walk_forward || {};
      return '<tr><td><strong>' + esc(m.name) + '</strong></td><td class="num">' + esc(fmtInt(wf.n_folds)) + '</td>' +
        '<td class="num">' + esc(fmtPct(wf.strategy_return, 2, true)) + '</td><td class="num">' + esc(fmtPct(wf.buy_hold_return, 2, true)) + '</td>' +
        '<td class="num">' + esc(fmtNum(wf.sharpe)) + '</td><td class="num">' + esc(fmtInt(wf.trades)) + '</td></tr>';
    }).join('');
    const wfRowsRl = '<tr><td><strong>tabular_q_learning</strong></td><td class="num">' + esc(fmtInt(rlwf.n_folds)) + '</td>' +
      '<td class="num">' + esc(fmtPct(rlwf.strategy_return, 2, true)) + '</td><td class="num">' + esc(fmtPct(rlwf.buy_hold_return, 2, true)) + '</td>' +
      '<td class="num">' + esc(fmtNum(rlwf.sharpe)) + '</td><td class="num">' + esc(fmtInt(rlwf.trades)) + '</td></tr>';
    out.innerHTML = renderLabPromotion() +
      '<div class="grid-2">' +
        '<div><h3 class="subhead">Prediction model zoo &amp; holdout gates</h3><div class="table-wrap"><table class="data-table"><thead><tr><th>Model</th><th class="num">Accuracy</th><th class="num">Holdout</th><th class="num">Walk-forward</th><th class="num">Buy &amp; hold</th><th class="num">Max DD</th><th class="num">Trades</th><th>Paper promotion</th></tr></thead><tbody>' + modelRows + '</tbody></table></div></div>' +
        '<div><h3 class="subhead">Tabular Q-learning agent</h3><div class="table-wrap"><table class="data-table"><tbody>' +
          rlRows.map((x) => '<tr><td>' + esc(x[0]) + '</td><td class="num ' + (x[2] !== null && x[2] > 0 ? 'pos' : x[2] !== null && x[2] < 0 ? 'neg' : '') + '">' + esc(x[1]) + '</td></tr>').join('') +
        '</tbody></table></div>' +
        '<div class="lab-gate-wrap">' + labGateHtml(rl.gates || []) + '<div style="margin-top:0.5rem">' + labPromoteButton('tabular_q_learning', !!rl.eligible_for_promotion, rl.gates || []) + '</div></div>' +
        (qRows ? '<details class="fine-print" style="margin-top:0.5rem"><summary>Q-table actions (non-trivial states)</summary><div class="table-wrap"><table class="data-table"><thead><tr><th>State</th><th class="num">Q flat</th><th class="num">Q long</th><th>Action</th></tr></thead><tbody>' + qRows + '</tbody></table></div></details>' : '') +
        '</div>' +
      '</div>' +
      '<h3 class="subhead" style="margin-top:0.9rem">Walk-forward folds (fees + slippage on every position change)</h3>' +
      '<div class="table-wrap"><table class="data-table"><thead><tr><th>Model</th><th class="num">Folds</th><th class="num">WF return</th><th class="num">WF buy &amp; hold</th><th class="num">WF Sharpe</th><th class="num">WF trades</th></tr></thead><tbody>' + wfRows + wfRowsRl + '</tbody></table></div>' +
      '<div class="fine-print" style="margin-top:0.5rem">' + esc(r.note || '') + ' · features: ' + esc((r.features || []).join(', ')) + '</div>';
  }

  async function runLab() {
    const btn = $('#lab-run-btn');
    const asset = $('#lab-asset') ? $('#lab-asset').value : 'crypto';
    const symbol = $('#lab-symbol') ? $('#lab-symbol').value.trim() : '';
    const tf = $('#lab-timeframe') ? $('#lab-timeframe').value : '1d';
    const fee = num($('#lab-fee') ? $('#lab-fee').value : 10);
    const slip = num($('#lab-slip') ? $('#lab-slip').value : 5);
    if (!symbol) { toast('Enter a lab symbol.', 'err'); return; }
    if (fee === null || slip === null || fee < 0 || slip < 0 || fee > 500 || slip > 500) {
      toast('Fee and slippage must be between 0 and 500 bps.', 'err');
      return;
    }
    const meta = $('#lab-meta');
    const out = $('#lab-out');
    if (meta) meta.textContent = 'Running walk-forward research on public candles…';
    if (out) out.innerHTML = '<div class="empty">Running research lab with fees and slippage…</div>';
    await withBusy(btn, 'Running…', async () => {
      try {
        const r = await api('/api/terminal/research/lab?symbol=' + encodeURIComponent(symbol) +
          '&asset_class=' + encodeURIComponent(asset) + '&timeframe=' + encodeURIComponent(tf) +
          '&fee_bps=' + encodeURIComponent(String(fee)) + '&slippage_bps=' + encodeURIComponent(String(slip)));
        state.lastLab = { result: r, fee: fee, slip: slip };
        state.labPromotion = null;
        renderLab(r);
      } catch (err) {
        if (meta) meta.textContent = '';
        if (out) out.innerHTML = '<div class="empty neg">Research lab failed: ' + esc(err.message) + '</div>';
        toast(err.message, 'err');
      }
    });
  }

  async function promoteLabModel(btn, model) {
    const last = state.lastLab;
    if (!last || !last.result) { toast('Run the lab again before promoting.', 'err'); return; }
    const r = last.result;
    await withBusy(btn, 'Promoting…', async () => {
      try {
        const res = await api('/api/terminal/research/promote', {
          method: 'POST',
          body: {
            symbol: r.symbol, asset_class: r.asset_class, timeframe: r.timeframe, model: model,
            fee_bps: last.fee, slippage_bps: last.slip,
          },
        });
        state.labPromotion = res;
        toast('Promoted to paper strategy and capped paper rule (no live orders).', 'ok');
        renderLab(r);
        reloadSummary().catch(() => {});
        if (state.research) loadResearch().catch(() => {});
      } catch (err) {
        state.labPromotion = { error: err.message };
        renderLab(r);
        toast(err.message, 'err');
      }
    });
  }

  // ================================================================ live reconciliation helpers
  function reconBadge(recon) {
    const status = String((recon && recon.status) || 'unknown');
    if (status === 'ok' && recon && recon.ok) return { text: 'SYNCED · READ-ONLY', cls: 'badge badge-ok' };
    if (status === 'stale') return { text: 'STALE DATA', cls: 'badge badge-warn' };
    if (status === 'failed') return { text: 'SYNC FAILED', cls: 'badge badge-error' };
    if (status === 'not_configured') return { text: 'NOT CONFIGURED', cls: 'badge badge-locked' };
    return { text: String(status || 'unknown').toUpperCase(), cls: 'badge badge-neutral' };
  }

  function reconSummaryHtml(recon) {
    if (!recon) return '<div class="empty">No reconciliation state yet.</div>';
    const cred = recon.credential_health || {};
    const age = recon.age_seconds === null || recon.age_seconds === undefined ? '—' : fmtInt(recon.age_seconds) + 's ago';
    const rows = [
      stackRow('Sync status', '<span class="badge ' + (recon.stale ? 'badge-warn' : recon.credential_ok ? 'badge-ok' : 'badge-error') + '">' + esc(recon.stale ? 'STALE' : recon.credential_ok ? 'FRESH' : 'FAILED') + '</span> <span class="card-sub">' + (recon.cached ? 'cached view · ' : '') + 'read-only</span>'),
      stackRow('Credential health', (cred.ok ? '<span class="badge badge-ok">OK</span> ' : '<span class="badge badge-error">CHECK</span> ') + '<span class="card-sub">' + esc(cred.message || '—') + '</span>'),
      stackRow('Last successful sync', '<span class="mono">' + esc(recon.last_success_at ? fmtTs(recon.last_success_at) : 'never') + '</span> <span class="card-sub">' + (recon.last_success_at ? '(' + esc(age) + ')' : '') + '</span>'),
      stackRow('Cash / buying power / equity', '<span class="mono">' + esc(fmtMoney(recon.cash)) + ' · ' + esc(fmtMoney(recon.buying_power)) + ' · ' + esc(fmtMoney(recon.equity)) + '</span>'),
      stackRow('Synced records', '<span class="mono">' + esc(String((recon.positions || []).length)) + ' position(s) · ' + esc(String(recon.open_orders_count || (recon.open_orders || []).length)) + ' open order(s) · ' + esc(String((recon.fills || []).length)) + ' fill(s)</span>'),
      stackRow('Sync cadence', '<span class="card-sub">every ' + esc(String(recon.interval_seconds || 60)) + 's · stale after ' + esc(String(recon.stale_after_seconds || 180)) + 's · read-only loop, no live orders</span>'),
    ];
    return rows.join('');
  }

  function reconWarningsHtml(recon) {
    const warns = (recon && recon.warnings) || [];
    if (!warns.length) return '<div class="fine-print pos">No stale-data or drift warnings.</div>';
    return '<div class="fine-print warn"><strong>Warnings</strong></div><ul class="recon-list">' + warns.map((w) => '<li>' + esc(w) + '</li>').join('') + '</ul>';
  }

  function reconOrdersHtml(recon) {
    const rows = (recon && recon.open_orders) || [];
    if (!rows.length) return '<div class="empty">No open orders reported by the broker.</div>';
    return '<table class="data-table"><thead><tr><th>Symbol</th><th>Side</th><th>Status</th><th class="num">Qty</th><th class="num">Limit</th><th>Order</th></tr></thead><tbody>' +
      rows.slice(0, 12).map((o) => '<tr><td><strong>' + esc(o.symbol || '—') + '</strong></td><td>' + esc(String(o.side || '—').toUpperCase()) + '</td>' +
        '<td>' + esc(String(o.status || '—').toUpperCase()) + '</td><td class="num">' + esc(fmtQty(o.quantity)) + '</td>' +
        '<td class="num">' + esc(fmtPrice(o.limit_price)) + '</td><td class="contract-cell" title="' + esc(o.order_id || '') + '">' + esc(o.order_id || '—') + '</td></tr>').join('') + '</tbody></table>';
  }

  function reconFillsHtml(recon) {
    const rows = (recon && recon.fills) || [];
    if (!rows.length) return '<div class="empty">No fills reported by the broker.</div>';
    return '<table class="data-table"><thead><tr><th>Symbol</th><th>Side</th><th class="num">Qty</th><th class="num">Fill price</th><th>Status</th><th>When</th></tr></thead><tbody>' +
      rows.slice(0, 12).map((f) => '<tr><td><strong>' + esc(f.symbol || '—') + '</strong></td><td>' + esc(String(f.side || '—').toUpperCase()) + '</td>' +
        '<td class="num">' + esc(fmtQty(f.quantity)) + '</td><td class="num">' + esc(fmtPrice(f.price)) + '</td>' +
        '<td>' + esc(String(f.status || '—').toUpperCase()) + '</td><td class="nowrap">' + esc(f.ts ? fmtTs(f.ts) : '—') + '</td></tr>').join('') + '</tbody></table>';
  }

  function setReconBadge(el, recon) {
    if (!el) return;
    const b = reconBadge(recon);
    el.textContent = b.text;
    el.className = b.cls;
  }

  TP.reconBlocks = { summaryHtml: reconSummaryHtml, warningsHtml: reconWarningsHtml, ordersHtml: reconOrdersHtml, fillsHtml: reconFillsHtml, badge: reconBadge, setBadge: setReconBadge };

  // ================================================================ live trading view
  function renderLiveRecon(recon) {
    setReconBadge($('#live-recon-badge'), recon);
    const summaryEl = $('#live-recon-summary');
    if (summaryEl) summaryEl.innerHTML = reconSummaryHtml(recon);
    const warnEl = $('#live-recon-warnings');
    if (warnEl) warnEl.innerHTML = reconWarningsHtml(recon);
    const ordersEl = $('#live-open-orders');
    if (ordersEl) ordersEl.innerHTML = reconOrdersHtml(recon);
    const fillsEl = $('#live-fills');
    if (fillsEl) fillsEl.innerHTML = reconFillsHtml(recon);
  }

  function liveCheckBadge(status) {
    const s = String(status || '');
    if (s === 'ok') return '<span class="badge badge-ok">OK</span>';
    if (s === 'warn') return '<span class="badge badge-warn">CHECK</span>';
    if (s === 'blocked') return '<span class="badge badge-error">BLOCKED</span>';
    return '<span class="badge badge-neutral">INFO</span>';
  }

  async function loadLive(refresh) {
    state.live.loading = true;
    try {
      const data = await api('/api/terminal/live/overview' + (refresh ? '?refresh=1' : ''));
      state.live.overview = data;
      const live = data.session || data.live || {};
      syncLiveClock(live);
      if (state.connections) state.connections.live = live;
      if (state.summary) state.summary.live = live;
      applyShell();
      renderLive();
      return data;
    } finally {
      state.live.loading = false;
    }
  }

  function renderLive() {
    const data = state.live.overview;
    const section = $('#view-live');
    if (!data || !section) return;
    const live = data.session || data.live || {};
    const acct = data.account || null;
    const analysis = data.analysis || {};
    const basis = analysis.basis || {};
    const brokerLabel = liveBrokerLabel(live);
    const armed = liveIsArmed(live);
    const remaining = liveRemainingSeconds(live);
    const verified = !!live.verified_with_credentials;
    const wa = (state.summary && state.summary.write_access) || { allowed: false };

    const recon = data.reconciliation || {};
    const meta = $('#live-meta');
    if (meta) {
      const parts = [brokerLabel + (live.real_money ? ' · live (real money)' : live.environment === 'paper' ? ' · Alpaca paper endpoint' : ' · locked')];
      if (verified) parts.push('credentials verified' + (live.credential_test && live.credential_test.checked_at ? ' · ' + fmtTs(live.credential_test.checked_at) : ''));
      else parts.push('not yet verified with credentials');
      if (armed) parts.push('session armed · ' + remaining + 's left');
      else if (live.submit_unlocked) parts.push('session not armed');
      parts.push('mode: ' + (live.mode_label || 'Locked'));
      meta.innerHTML = esc(parts.join(' · ')) + '<br><span class="fine-print">Read-only reconciliation sync: ' +
        esc(recon.last_success_at ? 'last success ' + fmtTs(recon.last_success_at) + (recon.cached ? ' (cached)' : '') : 'no successful sync yet') +
        (recon.stale ? ' · <strong class="warn">STALE DATA</strong>' : '') +
        ((recon.drift_warnings || []).length ? ' · <strong class="warn">' + esc(String(recon.drift_warnings.length)) + ' drift warning(s)</strong>' : '') +
        (wa.allowed ? '' : ' · Live actions need the admin token.') + '</span>';
    }

    const kpiEl = $('#live-kpis');
    if (kpiEl) {
      if (acct) {
        kpiEl.innerHTML = [
          kpiCard('Live equity', fmtMoney(acct.equity), (acct.account_type || 'Brokerage account') + (acct.open_orders ? ' · ' + acct.open_orders + ' open order(s)' : '')),
          kpiCard('Live cash', fmtMoney(acct.cash), 'Broker-reported cash'),
          kpiCard('Buying power', fmtMoney(acct.buying_power), 'One-order ceiling ' + fmtMoney(basis.effective_order_ceiling)),
          kpiCard('Options level', acct.options_trading_level || '—', 'Single-leg OCC only in this terminal'),
          kpiCard('Session', armed ? 'ARMED' : (live.submit_unlocked ? 'READY' : 'LOCKED'), armed ? remaining + 's left' : (live.submit_unlocked ? 'Arm before an order' : 'Server gate locked')),
        ].join('');
      } else {
        kpiEl.innerHTML = kpiCard('Live account', 'Unavailable', data.account_error || 'Run Test connection after server setup') +
          kpiCard('Session', armed ? 'ARMED' : 'NOT ARMED', live.mode_label || 'Locked');
      }
    }

    renderLiveRecon(recon);

    const badge = $('#live-analysis-badge');
    if (badge) {
      const checks = analysis.checks || [];
      const blocked = checks.some((c) => c.status === 'blocked');
      const warn = checks.some((c) => c.status === 'warn');
      badge.textContent = blocked ? 'ACTION NEEDED' : warn ? 'REVIEW' : 'READY';
      badge.className = 'badge ' + (blocked ? 'badge-error' : warn ? 'badge-warn' : 'badge-ok');
    }
    const checksEl = $('#live-analysis-checks');
    if (checksEl) {
      const checks = analysis.checks || [];
      checksEl.innerHTML = checks.length
        ? checks.map((c) => stackRow(c.label || '', liveCheckBadge(c.status) + ' ' + esc(c.detail || ''))).join('')
        : '<div class="empty">No analysis yet.</div>';
    }
    const notesEl = $('#live-analysis-notes');
    if (notesEl) {
      const lines = (analysis.notes || []).slice();
      if (basis.max_option_premium_per_share) {
        lines.push('With ' + fmtMoney(basis.effective_order_ceiling) + ' usable buying power, one option contract needs a per-share premium of ' + fmtMoney(basis.max_option_premium_per_share, 2) + ' or less.');
      }
      if (analysis.note) lines.push(analysis.note);
      notesEl.innerHTML = lines.length ? lines.map((n) => '• ' + esc(n)).join('<br>') : '';
    }

    const oppsEl = $('#live-analysis-opps');
    if (oppsEl) {
      const opps = analysis.opportunities || [];
      if (!opps.length) {
        oppsEl.innerHTML = '<div class="empty">' + esc(acct
          ? 'No Sniper setups or watchlist quotes are available yet. Run a Sniper scan or add symbols in Markets.'
          : 'No live account snapshot available. ' + (data.account_error || '')) + '</div>';
      } else {
        const rows = opps.map((o, idx) => {
          const cls = String(o.asset_class || '').toLowerCase();
          const clsLabel = cls === 'etf' ? 'ETF' : cls === 'crypto' ? 'Crypto' : 'Stock';
          const units = cls === 'crypto' ? fmtQty(o.fractional_units) : fmtInt(o.whole_units);
          const score = o.score !== null && o.score !== undefined ? esc(fmtNum(o.score, 0)) + (o.grade ? ' · ' + esc(o.grade) : '') : '—';
          const fit = o.fits_whole_unit ? '<span class="badge badge-ok">FITS</span>' : '<span class="badge badge-warn">TOO BIG</span>';
          return '<tr><td><div class="sym-cell"><strong>' + esc(o.symbol) + '</strong><span>' + esc(o.name || '') + '</span></div></td>' +
            '<td>' + esc(clsLabel) + '</td>' +
            '<td>' + esc(o.source === 'sniper' ? 'Sniper ' + score : 'Watchlist') + '</td>' +
            '<td class="num">' + esc(fmtPrice(o.price)) + '</td>' +
            '<td class="num">' + esc(fmtMoney(o.one_unit_cost)) + '</td>' +
            '<td class="num">' + esc(units) + '</td>' +
            '<td class="num">' + esc(fmtMoney(o.estimated_cost)) + '</td>' +
            '<td>' + fit + '</td>' +
            '<td class="wrap">' + esc(o.reason || '') + '</td>' +
            '<td><button class="btn btn-ghost btn-sm" type="button" data-live-prefill="' + idx + '">Prefill ticket</button></td></tr>';
        }).join('');
        oppsEl.innerHTML = '<table class="data-table"><thead><tr><th>Symbol</th><th>Asset</th><th>Source</th><th class="num">Price</th><th class="num">1-unit cost</th><th class="num">Units in BP</th><th class="num">Est. cost</th><th>Fit</th><th>Reason</th><th></th></tr></thead><tbody>' + rows + '</tbody></table>';
      }
    }

    const optEl = $('#live-option-contracts');
    if (optEl) {
      const rows = analysis.option_contracts || [];
      if (!rows.length) {
        optEl.innerHTML = '<div class="empty">' + esc(acct
          ? 'No single-leg option contracts were returned for the current watchlist underlyings.'
          : 'No live account snapshot available.') + '</div>';
      } else {
        const html = rows.map((o, idx) => {
          const wfits = !o.live_ticket_eligible
            ? '<span class="badge badge-locked">INFO ONLY</span>'
            : o.fits
              ? '<span class="badge badge-ok">FITS ' + esc(String(o.contracts_affordable || 0)) + '</span>'
              : '<span class="badge badge-warn">TOO BIG</span>';
          const fitCell = !o.live_ticket_eligible
            ? '—'
            : o.fits ? esc(String(o.contracts_affordable || 0)) + ' · ' + esc(fmtMoney(o.estimated_cost)) : '0';
          const sideCls = o.side === 'call' ? 'option-side-call' : 'option-side-put';
          const expiry = o.expiration ? (o.expiration + (o.dte !== null && o.dte !== undefined ? ' · ' + esc(String(o.dte)) + 'd' : '')) : '—';
          const prefill = o.live_ticket_eligible
            ? '<button class="btn btn-ghost btn-sm" type="button" data-live-option-prefill="' + idx + '" data-live-option-contract="' + esc(o.contract || '') + '">Prefill</button>'
            : '<span class="fine-print">paper/informational only</span>';
          return '<tr><td class="contract-cell" title="' + esc(o.contract || '') + '"><strong>' + esc(o.underlying || '') + '</strong> ' + esc(o.contract || '') + '</td>' +
            '<td class="' + sideCls + '">' + esc(String(o.side || '').toUpperCase()) + '</td>' +
            '<td class="num">' + esc(fmtPrice(o.strike)) + '</td><td class="nowrap">' + expiry + '</td>' +
            '<td class="num">' + esc(o.premium_per_share === null || o.premium_per_share === undefined ? '—' : '$' + Number(o.premium_per_share).toFixed(2)) + '</td>' +
            '<td class="num">' + esc(fmtMoney(o.premium_per_contract)) + '</td>' +
            '<td class="num">' + esc(o.breakeven === null || o.breakeven === undefined ? '—' : fmtPrice(o.breakeven)) + '</td>' +
            '<td class="num">' + esc(fmtMoney(o.max_loss_per_contract)) + '</td>' +
            '<td class="num">' + fitCell + '</td>' +
            '<td>' + wfits + '</td><td class="wrap">' + esc(o.reason || '') + '</td><td>' + prefill + '</td></tr>';
        }).join('');
        optEl.innerHTML = '<table class="data-table"><thead><tr><th>Contract</th><th>Side</th><th class="num">Strike</th><th>Expiry</th><th class="num">Premium/sh</th><th class="num">Premium/contract</th><th class="num">Breakeven</th><th class="num">Max loss/contract</th><th class="num">Fit</th><th>Status</th><th>Reason</th><th></th></tr></thead><tbody>' + html + '</tbody></table>';
      }
    }
    const optNote = $('#live-option-note');
    if (optNote) {
      const cap = num(basis.options_max_loss_cap);
      optNote.textContent = 'Usable option budget: ' + fmtMoney(basis.options_budget) + ' = min(order ceiling, defined-risk cap ' + fmtMoney(cap) + '). ' +
        'Single-leg long options have defined max loss equal to the premium paid. Opening short options is blocked by the guarded ticket.';
    }

    const posEl = $('#live-positions');
    if (posEl) {
      const positions = (acct && acct.positions) || [];
      if (!positions.length) {
        posEl.innerHTML = '<div class="empty">' + esc(acct ? 'No open positions in this account snapshot.' : 'No live account snapshot available.') + '</div>';
      } else {
        const rows = positions.map((p) => {
          const gain = num(p.unrealized_gain);
          return '<tr><td><strong>' + esc(p.symbol) + '</strong><div class="fine-print">' + esc(p.name || '') + '</div></td>' +
            '<td>' + esc(String(p.type || p.asset_class || '').toUpperCase()) + '</td>' +
            '<td class="num">' + esc(fmtQty(p.quantity)) + '</td>' +
            '<td class="num">' + esc(fmtPrice(p.last_price)) + '</td>' +
            '<td class="num">' + esc(fmtMoney(p.current_value)) + '</td>' +
            '<td class="num">' + esc(fmtPct(p.percent_of_portfolio, 1, false)) + '</td>' +
            '<td class="num">' + esc(fmtMoney(p.cost_basis)) + '</td>' +
            '<td class="num ' + (gain === null ? '' : gain > 0 ? 'pos' : gain < 0 ? 'neg' : '') + '">' + esc(fmtMoney(p.unrealized_gain, 2, true)) + '</td></tr>';
        }).join('');
        posEl.innerHTML = '<table class="data-table"><thead><tr><th>Symbol</th><th>Type</th><th class="num">Qty</th><th class="num">Last</th><th class="num">Value</th><th class="num">% Port.</th><th class="num">Cost basis</th><th class="num">Unrealized</th></tr></thead><tbody>' + rows + '</tbody></table>';
      }
    }

    const sessionBadge = $('#live-session-badge');
    if (sessionBadge) {
      if (armed) {
        sessionBadge.textContent = 'ARMED · ' + remaining + 's left';
        sessionBadge.className = 'badge badge-armed';
      } else if (live.submit_unlocked) {
        sessionBadge.textContent = 'READY · NOT ARMED';
        sessionBadge.className = 'badge badge-warn';
      } else {
        sessionBadge.textContent = 'LOCKED';
        sessionBadge.className = 'badge badge-locked';
      }
    }
    const sessionBox = $('#live-session-box');
    if (sessionBox) {
      let html = stackRow('Broker', live.broker === 'alpaca' ? 'Alpaca Trading API v2' : 'Public.com Trading API');
      html += stackRow('API keys', live.configured ? '<span class="pos">Configured on server</span>' : '<span class="muted">Missing</span>');
      html += stackRow('Env gate', live.gate_ok ? '<span class="pos">Unlocked</span>' : '<span class="muted">Locked</span>');
      html += stackRow('Session', armed ? '<span class="pos">Armed · ' + esc(String(remaining)) + 's left</span>' : '<span class="muted">Not armed</span>');
      html += stackRow('Credential test', verified
        ? '<span class="pos">Verified' + (live.credential_test && live.credential_test.checked_at ? ' · ' + esc(fmtTs(live.credential_test.checked_at)) : '') + '</span>'
        : '<span class="warn">Not verified · run Test connection</span>');
      if ((live.reasons || []).length) {
        html += '<div class="fine-print warn">Server setup needed:</div><ul class="conn-list">' + live.reasons.map((s) => '<li>' + esc(s) + '</li>').join('') + '</ul>';
      }
      html += '<div class="fine-print">' + esc(live.order_policy || 'Limit DAY orders only. Every armed attempt is audited. Automation cannot send live orders.') + '</div>';
      sessionBox.innerHTML = html;
    }
    const lvUnlock = $('#lv-unlock-btn');
    if (lvUnlock) lvUnlock.textContent = armed ? 'Manage live session' : 'Unlock live trading';
    const lvDisarm = $('#lv-disarm-btn');
    if (lvDisarm) lvDisarm.hidden = !armed;
    const lvTest = $('#lv-test-btn');
    if (lvTest) {
      lvTest.disabled = !live.configured;
      lvTest.textContent = 'Test ' + brokerLabel + ' connection';
    }
    const testResult = $('#lv-test-result');
    if (testResult) {
      testResult.innerHTML = state.connectionsMsg
        ? '<span class="' + (state.connectionsMsg.kind === 'err' ? 'neg' : 'pos') + '">' + esc(state.connectionsMsg.text) + '</span>'
        : '';
    }

    const canSubmit = !!(live.submit_unlocked && armed);
    const lvSubmit = $('#lv-submit-btn');
    if (lvSubmit) lvSubmit.disabled = !canSubmit;
    const lvCard = $('#lv-order-card');
    if (lvCard) lvCard.classList.toggle('locked', !canSubmit);
    const lvBadge = $('#lv-gate-badge');
    if (lvBadge) {
      if (canSubmit) {
        lvBadge.textContent = live.real_money ? 'ARMED · REAL MONEY' : 'ARMED · ALPACA PAPER';
        lvBadge.className = 'badge ' + (live.real_money ? 'badge-live' : 'badge-armed');
      } else if (live.submit_unlocked) {
        lvBadge.textContent = 'UNLOCKED · NOT ARMED';
        lvBadge.className = 'badge badge-warn';
      } else {
        lvBadge.textContent = 'LOCKED';
        lvBadge.className = 'badge badge-locked';
      }
    }
    const lvNote = $('#lv-order-note');
    if (lvNote) {
      lvNote.textContent = (live.broker === 'alpaca'
        ? 'Real-money orders go to Alpaca when ALPACA_ENV=live; otherwise they go to the Alpaca paper endpoint. Keys stay in server env.'
        : 'Public.com live brokerage uses real money. Limit DAY orders for stocks/ETFs, single-leg OCC options, and crypto. Keys stay in server env.') +
        (verified ? ' Credentials verified with a live account read.' : ' Credentials are not verified yet; run Test connection.') +
        ' Automation rules cannot send live orders.';
    }

    const auditsEl = $('#live-audits');
    if (auditsEl) {
      const audits = data.audits || [];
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
  }

  function prefillLiveTicket(index) {
    const data = state.live.overview;
    const opp = ((data && data.analysis && data.analysis.opportunities) || [])[Number(index)];
    if (!opp) return;
    const cls = String(opp.asset_class || 'stock').toLowerCase();
    const assetEl = $('#lv-asset');
    if (assetEl) assetEl.value = cls === 'etf' ? 'etf' : cls === 'crypto' ? 'crypto' : 'stock';
    syncLiveAssetFields('lv');
    const symEl = $('#lv-symbol');
    if (symEl) {
      let sym = String(opp.symbol || '');
      if (cls === 'crypto') sym = sym.replace(/\/(USDT|USDC)$/i, '/USD');
      symEl.value = sym;
    }
    const limitEl = $('#lv-limit');
    if (limitEl && opp.price) limitEl.value = String(Number(Number(opp.price).toFixed(4)));
    const qtyEl = $('#lv-qty');
    if (qtyEl) qtyEl.value = Number(opp.suggested_qty) > 0 ? String(opp.suggested_qty) : '';
    const sideEl = $('#lv-side');
    if (sideEl) sideEl.value = 'buy';
    const ocEl = $('#lv-open-close');
    if (ocEl) ocEl.value = 'open';
    const msg = 'Live ticket prefilled: ' + symEl.value + ' @ ' + fmtPrice(opp.price) + '. ' +
      (opp.fits_whole_unit ? 'Suggested quantity ' + fmtQty(opp.suggested_qty) + '.' : 'One unit does not fit buying power; adjust quantity.') +
      ' Confirm every real-money order.';
    toast(msg, opp.fits_whole_unit ? 'ok' : '');
    try { const card = $('#lv-order-card'); if (card && card.scrollIntoView) card.scrollIntoView({ behavior: 'smooth', block: 'start' }); } catch (err) { /* ignore */ }
  }

  function prefillOptionTicket(index) {
    const data = state.live.overview;
    const opt = ((data && data.analysis && data.analysis.option_contracts) || [])[Number(index)];
    if (!opt || !opt.contract) return;
    if (!opt.live_ticket_eligible) { toast('This contract is informational only; the live ticket accepts OCC stock option symbols.', 'err'); return; }
    const assetEl = $('#lv-asset');
    if (assetEl) assetEl.value = 'option';
    syncLiveAssetFields('lv');
    const symEl = $('#lv-symbol');
    if (symEl) symEl.value = String(opt.contract || '');
    const sideEl = $('#lv-side');
    if (sideEl) sideEl.value = 'buy';
    const ocEl = $('#lv-open-close');
    if (ocEl) ocEl.value = 'open';
    const qtyEl = $('#lv-qty');
    if (qtyEl) qtyEl.value = Number(opt.suggested_contracts) > 0 ? String(opt.suggested_contracts) : '1';
    const limitEl = $('#lv-limit');
    if (limitEl && opt.premium_per_share) limitEl.value = String(Number(Number(opt.premium_per_share).toFixed(4)));
    const msg = 'Live option ticket prefilled: ' + opt.contract + ' buy to open · limit ' + fmtPrice(opt.premium_per_share) +
      ' · max loss ' + fmtMoney(opt.max_loss) + '.';
    toast(msg, opt.fits ? 'ok' : '');
    try { const card = $('#lv-order-card'); if (card && card.scrollIntoView) card.scrollIntoView({ behavior: 'smooth', block: 'start' }); } catch (err) { /* ignore */ }
  }

  async function syncLiveNow(btn) {
    await withBusy(btn, 'Syncing…', async () => {
      try {
        await api('/api/terminal/live/reconcile', { method: 'POST', body: {} });
        toast('Read-only reconciliation synced. No live order was sent.', 'ok');
        if (state.view === 'live') await loadLive(true);
        else if (state.view === 'portfolio' && TP.loadPortfolio) await TP.loadPortfolio();
      } catch (err) { toast(err.message, 'err'); }
    });
  }

  // ================================================================ connections
  async function loadConnections() {
    const results = await Promise.all([api('/api/terminal/connections'), api('/api/terminal/summary')]);
    state.connections = results[0];
    state.summary = results[1];
    syncLiveClock((results[0] && results[0].live) || (results[1] && results[1].live));
    applyShell();
    renderConnections();
  }

  function setConnMsg(text, kind) {
    state.connectionsMsg = text ? { text: text, kind: kind || 'ok' } : null;
    const html = text ? '<span class="' + (kind === 'err' ? 'neg' : 'pos') + '">' + esc(text) + '</span>' : '';
    for (const id of ['#conn-live-result', '#lv-test-result']) {
      const el = $(id);
      if (el) el.innerHTML = html;
    }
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
    const brokerLabel = live.broker_label || (live.broker === 'alpaca' ? 'Alpaca' : 'Public.com');
    const armed = liveIsArmed(live);
    const remaining = liveRemainingSeconds(live);
    const liveEl = $('#conn-live');
    if (liveEl) {
      const badgeCls = live.submit_unlocked ? (live.real_money ? 'badge-live' : 'badge-warn') : 'badge-locked';
      let html = '<div class="card-head"><div><h2>Live broker · ' + esc(brokerLabel) + '</h2><p class="card-sub">Limit-only gateway with real-money confirmation, session arming, and server env gates.</p></div>' +
        '<span class="badge ' + badgeCls + '">' + esc(live.mode_label || 'Locked') + '</span></div>';
      html += stackRow('Broker', live.broker === 'alpaca' ? 'Alpaca Trading API v2' : 'Public.com Trading API');
      html += stackRow('Environment', live.broker === 'public' ? 'live (real money)' : esc(live.environment || 'paper'));
      html += stackRow('API keys', live.configured ? '<span class="pos">Configured on server</span>' : '<span class="muted">Missing</span>');
      html += stackRow('Env gate', live.gate_ok ? '<span class="pos">Unlocked</span>' : '<span class="muted">Locked</span>');
      html += stackRow('Order path', live.submit_unlocked ? '<span class="pos">Unlocked</span>' : '<span class="muted">Locked</span>');
      html += stackRow('Session', armed ? '<span id="conn-live-session-badge" class="badge badge-armed">ARMED · ' + esc(String(remaining)) + 's left</span>' : '<span class="badge badge-locked">NOT ARMED</span>');
      html += stackRow('Credential test', live.verified_with_credentials
        ? '<span class="pos">Verified' + (live.credential_test && live.credential_test.checked_at ? ' · ' + esc(fmtTs(live.credential_test.checked_at)) : '') + '</span>'
        : '<span class="warn">Not verified · run Test connection</span>');
      if ((live.reasons || []).length) {
        html += '<div class="fine-print warn">To unlock:</div><ul class="conn-list">' + live.reasons.map((s) => '<li>' + esc(s) + '</li>').join('') + '</ul>';
      }
      html += '<div class="fine-print">Server env: ' + (live.env_vars || []).map((x) => '<code>' + esc(x) + '</code>').join(' · ') + '</div>';
      html += '<div class="fine-print">' + esc(live.order_policy || '') + '</div>';
      liveEl.innerHTML = html;
    }

    // arm controls
    const unlockBtn = $('#conn-unlock-btn');
    if (unlockBtn) {
      unlockBtn.disabled = false;
      unlockBtn.textContent = armed ? 'Manage live session' : 'Unlock live trading';
      unlockBtn.title = live.submit_unlocked ? 'Open the live unlock dialog' : 'View the server settings needed to unlock live trading';
    }
    const disarmBtn = $('#conn-disarm-btn');
    if (disarmBtn) disarmBtn.hidden = !armed;
    const testBtn = $('#conn-live-test');
    if (testBtn) {
      testBtn.disabled = !live.configured;
      testBtn.textContent = 'Test ' + brokerLabel + ' connection';
    }

    // live order gate
    const canSubmit = !!(live.submit_unlocked && armed);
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
    const liveNote = $('#live-order-note');
    if (liveNote) {
      liveNote.textContent = (live.broker === 'alpaca'
        ? 'Real-money orders go to Alpaca when ALPACA_ENV=live. With ALPACA_ENV=paper they go to Alpaca\'s paper endpoint. Keys stay in server env; the browser never sees them.'
        : 'Public.com live brokerage uses real money. Limit DAY orders for stocks/ETFs, single-leg OCC options, and crypto. The server exchanges PUBLIC_API_SECRET for a short-lived bearer token; the browser never sees keys.') +
        (live.verified_with_credentials ? ' Credentials verified with a live account read.' : ' Offline tests use mocked HTTP; run Test connection to verify with the real account.') +
        ' Automation rules cannot send live orders.';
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
            const statusText = m.status_label || m.status || 'partial';
            const limitText = m.limitations ? '<div class="fine-print warn">' + esc(m.limitations) + '</div>' : '';
            return '<tr><td>' + repo + '</td><td class="wrap">' + esc(m.source_focus || '') + '</td><td class="wrap">' + esc(m.migrated || '') + limitText + '</td>' +
              '<td><span class="badge ' + (m.status === 'implemented' ? 'badge-ok' : 'badge-warn') + '">' + esc(statusText) + '</span></td></tr>';
          }).join('') + '</tbody></table>';
      }
    }
  }

  function liveState() {
    return ((state.connections && state.connections.live) ||
      (state.live.overview && (state.live.overview.session || state.live.overview.live)) ||
      (state.summary && state.summary.live) || {});
  }

  function liveBrokerLabel(live) {
    return live.broker_label || (live.broker === 'alpaca' ? 'Alpaca' : 'Public.com');
  }

  function persistTradingMode(mode) {
    try { localStorage.setItem('tp_trading_mode', mode); } catch (err) { /* storage can be blocked */ }
  }

  async function setTradingMode(mode, opts) {
    const next = mode === 'live' ? 'live' : 'paper';
    const options = opts || {};
    state.mode = next;
    persistTradingMode(next);
    applyShell();
    if (next === 'live') {
      if (!options.keepView) showView('live');
      if (!options.noModal && !liveIsArmed(liveState())) openLiveModal();
    } else if (!options.keepView) {
      if (state.view === 'live') showView('overview');
      else if (state.view === 'overview') TP.refreshOverview().catch(() => {});
    }
  }
  TP.setTradingMode = setTradingMode;

  function setLiveModalResult(text, kind) {
    const el = $('#live-modal-result');
    if (!el) return;
    el.innerHTML = text ? '<span class="' + (kind === 'err' ? 'neg' : 'pos') + '">' + esc(text) + '</span>' : '';
  }

  function syncLiveUnlockButton() {
    const live = liveState();
    const confirm = $('#live-modal-confirm');
    const btn = $('#live-modal-unlock-btn');
    if (!btn) return;
    btn.disabled = !(live.submit_unlocked && confirm && confirm.checked);
  }

  function renderLiveModal() {
    const live = liveState();
    const label = liveBrokerLabel(live);
    const armed = liveIsArmed(live);
    const remaining = liveRemainingSeconds(live);
    const brokerEl = $('#live-modal-broker');
    if (brokerEl) brokerEl.textContent = 'Live broker · ' + label + (live.real_money ? ' · real money' : live.environment === 'paper' ? ' · paper endpoint' : '');
    const statusEl = $('#live-modal-status');
    if (statusEl) {
      const badgeCls = live.submit_unlocked ? (live.real_money ? 'badge-live' : 'badge-warn') : 'badge-locked';
      let html = stackRow('Mode', '<span class="badge ' + badgeCls + '">' + esc(live.mode_label || 'Locked') + '</span>');
      html += stackRow('API keys', live.configured ? '<span class="pos">Configured on server</span>' : '<span class="muted">Missing</span>');
      html += stackRow('Env gate', live.gate_ok ? '<span class="pos">Unlocked</span>' : '<span class="muted">Locked</span>');
      html += stackRow('Session', armed ? '<span id="live-modal-session-badge" class="badge badge-armed">ARMED · ' + esc(String(remaining)) + 's left</span>' : '<span class="badge badge-locked">NOT ARMED</span>');
      html += stackRow('Credential test', live.verified_with_credentials
        ? '<span class="pos">Verified' + (live.credential_test && live.credential_test.checked_at ? ' · ' + esc(fmtTs(live.credential_test.checked_at)) : '') + '</span>'
        : '<span class="warn">Not verified · run Test connection</span>');
      statusEl.innerHTML = html;
    }
    const reasonsEl = $('#live-modal-reasons');
    if (reasonsEl) {
      const reasons = live.reasons || [];
      reasonsEl.innerHTML = reasons.length
        ? '<strong class="warn">Server setup needed before unlock:</strong><ul class="conn-list">' + reasons.map((s) => '<li>' + esc(s) + '</li>').join('') + '</ul>'
        : '';
    }
    const policyEl = $('#live-modal-policy');
    if (policyEl) policyEl.textContent = live.order_policy || 'Limit orders only. Every armed attempt is audited.';
    const confirm = $('#live-modal-confirm');
    const confirmText = $('#live-modal-confirm-text');
    const armedBox = $('#live-modal-armed');
    const armedText = $('#live-modal-armed-text');
    const form = $('#live-modal-form');
    const unlocked = !!live.submit_unlocked;
    if (confirm) confirm.disabled = !unlocked;
    if (confirmText) {
      if (live.broker === 'public') {
        confirmText.textContent = 'I understand this unlocks real-money order routing to Public.com. Each order needs a second real-money confirmation.';
      } else if (live.real_money) {
        confirmText.textContent = 'I understand this unlocks real-money order routing to Alpaca. Each order needs a second real-money confirmation.';
      } else {
        confirmText.textContent = 'I understand this arms an external Alpaca paper session. Orders go to the Alpaca paper endpoint.';
      }
    }
    if (armedBox) armedBox.hidden = !armed;
    if (armedText) {
      armedText.textContent = armed
        ? 'Session armed for ' + String(remaining) + 's. ' + (live.real_money ? 'The live order ticket is enabled for real-money orders with a second confirmation.' : 'The external paper order ticket is enabled.') + ' Disarm when finished.'
        : '';
    }
    if (form) form.hidden = armed;
    const btn = $('#live-modal-unlock-btn');
    if (btn) btn.textContent = unlocked ? 'Unlock live trading' : 'Server setup needed';
    syncLiveUnlockButton();
  }

  async function openLiveModal() {
    const modal = $('#live-modal');
    if (!modal) return;
    if (!state.connections) {
      try { await loadConnections(); } catch (err) { toast(err.message, 'err'); return; }
    }
    setLiveModalResult('', 'ok');
    const confirm = $('#live-modal-confirm');
    if (confirm) confirm.checked = false;
    modal.hidden = false;
    renderLiveModal();
    if (confirm && !confirm.disabled) {
      setTimeout(() => { try { confirm.focus(); } catch (err) { /* ignore */ } }, 20);
    }
  }

  function closeLiveModal() {
    const modal = $('#live-modal');
    if (modal) modal.hidden = true;
  }

  async function onLiveUnlockSubmit(event) {
    event.preventDefault();
    const live = liveState();
    const confirmEl = $('#live-modal-confirm');
    const btn = $('#live-modal-unlock-btn');
    if (!live.submit_unlocked) {
      toast('Live routing is locked by server settings. Set the missing env vars first.', 'err');
      return;
    }
    if (!(confirmEl && confirmEl.checked)) { toast('Tick the confirmation checkbox first.', 'err'); return; }
    let ok = false;
    await withBusy(btn, 'Unlocking…', async () => {
      try {
        await api('/api/terminal/live/arm', { method: 'POST', body: { confirm_real_money: true } });
        ok = true;
      } catch (err) {
        setLiveModalResult(err.message, 'err');
        toast(err.message, 'err');
      }
    });
    if (!ok) { renderLiveModal(); return; }
    if (confirmEl) confirmEl.checked = false;
    closeLiveModal();
    setConnMsg('Live session armed. It expires automatically.', 'ok');
    toast('Live session armed. It expires automatically.', 'ok');
    await loadConnections().catch(() => {});
    await reloadSummary().catch(() => {});
    await setTradingMode('live', { noModal: true });
  }

  async function disarmLive(btn) {
    let ok = false;
    await withBusy(btn, 'Disarming…', async () => {
      try {
        await api('/api/terminal/live/disarm', { method: 'POST', body: {} });
        ok = true;
      } catch (err) {
        toast(err.message, 'err');
        setConnMsg(err.message, 'err');
        setLiveModalResult(err.message, 'err');
      }
    });
    if (!ok) return;
    setConnMsg('Live session disarmed.', 'ok');
    toast('Live session disarmed.', 'ok');
    closeLiveModal();
    await loadConnections().catch(() => {});
    reloadSummary().catch(() => {});
    if (state.view === 'live') loadLive().catch(() => {});
  }

  let liveConfirmResolve = null;

  function closeLiveConfirm(result) {
    const modal = $('#live-confirm-modal');
    if (modal) modal.hidden = true;
    const resolve = liveConfirmResolve;
    liveConfirmResolve = null;
    if (resolve) resolve(!!result);
  }

  function openLiveConfirm(detail, confirmLabel) {
    return new Promise((resolve) => {
      if (liveConfirmResolve) { const previous = liveConfirmResolve; liveConfirmResolve = null; previous(false); }
      liveConfirmResolve = resolve;
      const modal = $('#live-confirm-modal');
      if (!modal) { liveConfirmResolve = null; resolve(false); return; }
      const detailEl = $('#live-confirm-detail');
      if (detailEl) detailEl.textContent = detail;
      const check = $('#live-confirm-check');
      if (check) check.checked = false;
      const submit = $('#live-confirm-submit');
      if (submit) { submit.disabled = true; submit.textContent = confirmLabel || 'Submit real-money order'; }
      modal.hidden = false;
    });
  }

  function syncLiveConfirm() {
    const check = $('#live-confirm-check');
    const submit = $('#live-confirm-submit');
    if (submit) submit.disabled = !(check && check.checked);
  }

  async function onLiveTest(button) {
    const btn = button || $('#conn-live-test');
    let ok = false;
    await withBusy(btn, 'Testing…', async () => {
      try {
        const res = await api('/api/terminal/live/test', { method: 'POST', body: {} });
        const label = liveBrokerLabel(res);
        const envText = res.broker === 'public' ? 'live (real money)' : (res.environment || '') + (res.real_money ? ' (real money)' : ' (paper)');
        let msg = label + ' connection OK · ' + envText + ' · status ' + (res.status || 'n/a') +
          ' · buying power ' + fmtMoney(res.buying_power) + ' · cash ' + fmtMoney(res.cash);
        if (res.equity !== null && res.equity !== undefined) msg += ' · equity ' + fmtMoney(res.equity);
        if (res.options_trading_level) msg += ' · options ' + res.options_trading_level;
        setConnMsg(msg, 'ok');
        toast(label + ' connection OK.', 'ok');
        ok = true;
      } catch (err) {
        setConnMsg(err.message, 'err');
        toast(err.message, 'err');
      }
    });
    if (btn && !ok) {
      const live = liveState();
      btn.disabled = !live.configured;
    }
    await reloadSummary().catch(() => {});
    if (state.view === 'live') await loadLive(true).catch(() => {});
    else if (state.connections) await loadConnections().catch(() => {});
  }

  function updateLiveCountdown() {
    const live = liveState();
    if (!live || !live.armed) return;
    const remaining = liveRemainingSeconds(live);
    if (remaining > 0) {
      const connBadge = $('#conn-live-session-badge');
      if (connBadge) connBadge.textContent = 'ARMED · ' + remaining + 's left';
      const liveSessionBadge = $('#live-session-badge');
      if (liveSessionBadge) liveSessionBadge.textContent = 'ARMED · ' + remaining + 's left';
      const modalBadge = $('#live-modal-session-badge');
      if (modalBadge) modalBadge.textContent = 'ARMED · ' + remaining + 's left';
      const armedText = $('#live-modal-armed-text');
      if (armedText) {
        armedText.textContent = 'Session armed for ' + remaining + 's. ' + (live.real_money ? 'The live order ticket is enabled for real-money orders with a second confirmation.' : 'The external paper order ticket is enabled.') + ' Disarm when finished.';
      }
      return;
    }
    if (liveExpiryNotified) return;
    liveExpiryNotified = true;
    const expired = Object.assign({}, live, { armed: false, armed_until: null, remaining_seconds: 0 });
    if (state.connections) state.connections.live = expired;
    if (state.summary && state.summary.live) {
      state.summary.live = expired;
    }
    applyShell();
    if (state.live.overview) {
      if (state.live.overview.session) Object.assign(state.live.overview.session, { armed: false, armed_until: null, remaining_seconds: 0 });
      if (state.live.overview.live) Object.assign(state.live.overview.live, { armed: false, armed_until: null, remaining_seconds: 0 });
      if (state.view === 'live') renderLive();
    }
    renderConnections();
    const modal = $('#live-modal');
    if (modal && !modal.hidden) renderLiveModal();
    toast('Live session expired. Unlock live trading again to send orders.', 'err');
    loadConnections().catch(() => {});
  }

  function syncLiveAssetFields(prefix) {
    const p = prefix === 'lv' ? 'lv' : 'live';
    const asset = $('#' + p + '-asset');
    const field = $('#' + p + '-open-close-field');
    if (!field || !asset) return;
    field.hidden = asset.value !== 'option';
  }

  async function submitLiveOrder(event, p) {
    event.preventDefault();
    const live = liveState();
    const label = liveBrokerLabel(live);
    if (!(live.submit_unlocked && liveIsArmed(live))) {
      toast('Live routing is locked. Unlock the server gates and arm the session first.', 'err');
      return;
    }
    const openCloseEl = $('#' + p.openClose);
    const body = {
      asset_class: $('#' + p.asset).value,
      symbol: $('#' + p.symbol).value.trim(),
      side: $('#' + p.side).value,
      open_close: openCloseEl ? openCloseEl.value : 'open',
      quantity: Number($('#' + p.qty).value),
      limit_price: Number($('#' + p.limit).value),
    };
    if (!body.symbol || !(body.quantity > 0) || !(body.limit_price > 0)) {
      toast('Symbol, positive quantity, and positive limit price are required.', 'err');
      return;
    }
    if (live.real_money) {
      const detail = label + ' REAL-MONEY limit order\n\n' + body.side.toUpperCase() + ' ' + body.quantity + ' ' + body.symbol +
        ' @ limit ' + body.limit_price + (body.asset_class === 'option' ? ' · ' + String(body.open_close).toUpperCase() : '') +
        '\n\nThis can place a real order. Check your ' + label + ' account after submitting.';
      const ok = await openLiveConfirm(detail, 'Submit real-money order');
      if (!ok) return;
      body.confirm_real_money = true;
    }
    const btn = $('#' + p.submit);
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
      const q = $('#' + p.qty); if (q) q.value = '';
      const l = $('#' + p.limit); if (l) l.value = '';
    }
    await loadConnections().catch(() => {});
    reloadSummary().catch(() => {});
    if (state.view === 'live') loadLive().catch(() => {});
  }

  function onLiveOrder(event) {
    return submitLiveOrder(event, {
      asset: 'live-asset', symbol: 'live-symbol', side: 'live-side', openClose: 'live-open-close',
      qty: 'live-qty', limit: 'live-limit', submit: 'live-submit-btn',
    });
  }

  function onLvOrder(event) {
    return submitLiveOrder(event, {
      asset: 'lv-asset', symbol: 'lv-symbol', side: 'lv-side', openClose: 'lv-open-close',
      qty: 'lv-qty', limit: 'lv-limit', submit: 'lv-submit-btn',
    });
  }

  function bindOpsEvents() {
    const reportBtn = $('#research-report-btn');
    if (reportBtn) reportBtn.addEventListener('click', loadReportPreview);
    const labBtn = $('#lab-run-btn');
    if (labBtn) labBtn.addEventListener('click', runLab);
    const labOut = $('#lab-out');
    if (labOut) labOut.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-lab-promote]');
      if (btn) promoteLabModel(btn, btn.dataset.labPromote);
    });
    const labFee = $('#lab-fee');
    if (labFee) labFee.addEventListener('keydown', (event) => { if (event.key === 'Enter') { event.preventDefault(); runLab(); } });
    const labSlip = $('#lab-slip');
    if (labSlip) labSlip.addEventListener('keydown', (event) => { if (event.key === 'Enter') { event.preventDefault(); runLab(); } });
    const labAsset = $('#lab-asset');
    if (labAsset) labAsset.addEventListener('change', syncLabFields);
    const labSymbol = $('#lab-symbol');
    if (labSymbol) labSymbol.addEventListener('keydown', (event) => { if (event.key === 'Enter') { event.preventDefault(); runLab(); } });
    syncLabFields();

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
    const openLive = (event) => {
      if (event) event.preventDefault();
      openLiveModal();
    };
    const paperModeBtn = $('#mode-paper-btn');
    if (paperModeBtn) paperModeBtn.addEventListener('click', () => setTradingMode('paper'));
    const liveModeBtn = $('#mode-live-btn');
    if (liveModeBtn) liveModeBtn.addEventListener('click', () => setTradingMode('live'));
    const lvRefresh = $('#lv-refresh-btn');
    if (lvRefresh) lvRefresh.addEventListener('click', () => {
      withBusy(lvRefresh, 'Refreshing…', () => loadLive(true).catch((err) => toast(err.message, 'err')));
    });
    const lvUnlock = $('#lv-unlock-btn');
    if (lvUnlock) lvUnlock.addEventListener('click', openLive);
    const lvDisarm = $('#lv-disarm-btn');
    if (lvDisarm) lvDisarm.addEventListener('click', () => disarmLive(lvDisarm));
    const lvTest = $('#lv-test-btn');
    if (lvTest) lvTest.addEventListener('click', () => onLiveTest(lvTest));
    const liveOpps = $('#live-analysis-opps');
    if (liveOpps) liveOpps.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-live-prefill]');
      if (btn) prefillLiveTicket(btn.dataset.livePrefill);
    });
    const liveOpts = $('#live-option-contracts');
    if (liveOpts) liveOpts.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-live-option-prefill]');
      if (btn) prefillOptionTicket(btn.dataset.liveOptionPrefill);
    });
    const lvSync = $('#lv-sync-btn');
    if (lvSync) lvSync.addEventListener('click', () => syncLiveNow(lvSync));
    const pfSync = $('#pf-live-sync-btn');
    if (pfSync) pfSync.addEventListener('click', () => syncLiveNow(pfSync));
    const topUnlock = $('#live-unlock-btn');
    if (topUnlock) topUnlock.addEventListener('click', openLive);
    const connUnlock = $('#conn-unlock-btn');
    if (connUnlock) connUnlock.addEventListener('click', openLive);
    const disarmBtn = $('#conn-disarm-btn');
    if (disarmBtn) disarmBtn.addEventListener('click', () => disarmLive(disarmBtn));
    const modalDisarm = $('#live-modal-disarm-btn');
    if (modalDisarm) modalDisarm.addEventListener('click', () => disarmLive(modalDisarm));
    const liveModalClose = $('#live-modal-close');
    if (liveModalClose) liveModalClose.addEventListener('click', closeLiveModal);
    const liveModalCancel = $('#live-modal-cancel-btn');
    if (liveModalCancel) liveModalCancel.addEventListener('click', closeLiveModal);
    const liveModal = $('#live-modal');
    if (liveModal) liveModal.addEventListener('click', (event) => { if (event.target === liveModal) closeLiveModal(); });
    const liveModalForm = $('#live-modal-form');
    if (liveModalForm) liveModalForm.addEventListener('submit', onLiveUnlockSubmit);
    const modalConfirm = $('#live-modal-confirm');
    if (modalConfirm) modalConfirm.addEventListener('change', syncLiveUnlockButton);

    const confirmModal = $('#live-confirm-modal');
    if (confirmModal) confirmModal.addEventListener('click', (event) => { if (event.target === confirmModal) closeLiveConfirm(false); });
    const confirmCheck = $('#live-confirm-check');
    if (confirmCheck) confirmCheck.addEventListener('change', syncLiveConfirm);
    const confirmSubmit = $('#live-confirm-submit');
    if (confirmSubmit) confirmSubmit.addEventListener('click', () => closeLiveConfirm(true));
    const confirmCancel = $('#live-confirm-cancel');
    if (confirmCancel) confirmCancel.addEventListener('click', () => closeLiveConfirm(false));
    const confirmClose = $('#live-confirm-close');
    if (confirmClose) confirmClose.addEventListener('click', () => closeLiveConfirm(false));
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape') return;
      if (confirmModal && !confirmModal.hidden) { closeLiveConfirm(false); return; }
      if (liveModal && !liveModal.hidden) closeLiveModal();
    });

    const testBtn = $('#conn-live-test');
    if (testBtn) testBtn.addEventListener('click', () => onLiveTest(testBtn));
    const liveAsset = $('#live-asset');
    if (liveAsset) liveAsset.addEventListener('change', () => syncLiveAssetFields('live'));
    syncLiveAssetFields('live');
    const liveForm = $('#live-form');
    if (liveForm) liveForm.addEventListener('submit', onLiveOrder);
    const lvAsset = $('#lv-asset');
    if (lvAsset) lvAsset.addEventListener('change', () => syncLiveAssetFields('lv'));
    syncLiveAssetFields('lv');
    const lvForm = $('#lv-form');
    if (lvForm) lvForm.addEventListener('submit', onLvOrder);
    TP.attachSymbolSearch($('#lv-symbol'), $('#lv-symbol-list'), { allowCrypto: true });
  }

  // ================================================================ boot
  function init() {
    TP.initBase();
    TP.loaders = {
      overview: TP.refreshOverview,
      sniper: TP.loadSniper,
      live: () => loadLive(),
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

    // Adaptive refresh: visible views refresh on their own cadence, hidden tabs only tick the clock.
    // Repeated failures back off; live armed sessions refresh faster; quote refresh stays silent.
    const baseDelays = { overview: 30000, portfolio: 30000, live: 30000, markets: 45000 };
    const lastRefreshAt = {};
    let refreshFailures = 0;
    let refreshTimer = null;
    async function refreshVisibleView() {
      if (document.hidden) return;
      const view = state.view;
      if (!Object.prototype.hasOwnProperty.call(baseDelays, view)) return;
      try {
        if (view === 'overview') await TP.refreshOverview();
        else if (view === 'portfolio') await TP.loadPortfolio();
        else if (view === 'live') {
          if (!state.live.loading) await loadLive(false);
        } else if (view === 'markets' && TP.refreshMarketsQuotes) await TP.refreshMarketsQuotes();
        lastRefreshAt[view] = Date.now();
        refreshFailures = 0;
      } catch (err) {
        refreshFailures = Math.min(refreshFailures + 1, 3);
      }
    }
    function scheduleRefresh() {
      clearTimeout(refreshTimer);
      const view = state.view;
      let base = baseDelays[view] || 0;
      if (!base || document.hidden) {
        refreshTimer = setTimeout(scheduleRefresh, document.hidden ? 15000 : 5000);
        return;
      }
      const live = state.live.overview && (state.live.overview.session || state.live.overview.live);
      if (view === 'live' && live && live.armed) base = 15000;
      const delay = Math.min(base * (refreshFailures > 0 ? Math.pow(2, refreshFailures) : 1), 240000);
      const last = lastRefreshAt[view] || 0;
      const wait = Math.max(3000, delay - (Date.now() - last));
      refreshTimer = setTimeout(async () => {
        await refreshVisibleView();
        scheduleRefresh();
      }, wait);
    }
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) refreshVisibleView().catch(() => {});
      scheduleRefresh();
    });
    scheduleRefresh();
    setInterval(updateLiveCountdown, 1000);

    const initial = String(window.location.hash || '').replace('#', '');
    const start = TP.viewNames.includes(initial) ? initial : (state.mode === 'live' ? 'live' : 'overview');
    reloadSummary()
      .then(() => showView(start))
      .catch((err) => {
        toast(err.message || 'Could not load the terminal summary.', 'err');
        showView(start);
      });
  }

  TP.loadResearch = loadResearch;
  TP.loadLive = loadLive;
  TP.renderLive = renderLive;
  TP.loadConnections = loadConnections;
  TP.init = init;
})();
