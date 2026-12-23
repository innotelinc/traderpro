/* TraderPro Terminal: risk limits, latest decision, events, position calculator. */
(() => {
  'use strict';
  const TP = window.TP;
  const {
    $, esc, num, api, state, applyShell, fmtNum, fmtMoney, fmtPct, fmtQty, fmtPrice, fmtTs, humanize, emptyRow,
  } = TP;

  async function loadRisk() {
    const results = await Promise.all([api('/api/terminal/portfolio'), api('/api/terminal/summary')]);
    state.portfolio = results[0];
    state.summary = results[1];
    applyShell();
    renderRisk();
    // The correlation monitor and allocation planner call public candle providers; never hold up the risk panels for them.
    loadCorrelation().catch(() => {});
    loadAllocation().catch(() => {});
  }

  async function loadAllocation() {
    let timer = null;
    try {
      const timeout = new Promise((_resolve, reject) => {
        timer = setTimeout(() => reject(new Error('Allocation request timed out after 20 seconds.')), 20000);
      });
      state.allocation = await Promise.race([api('/api/terminal/allocation'), timeout]);
    } catch (err) {
      state.allocation = { error: (err && err.message) || String(err) };
    } finally {
      if (timer) clearTimeout(timer);
    }
    renderAllocation();
  }

  function renderAllocation() {
    const data = state.allocation || {};
    const box = $('#risk-alloc');
    const badge = $('#risk-alloc-badge');
    const pairsEl = $('#risk-alloc-pairs');
    const notesEl = $('#risk-alloc-notes');
    if (!box) return;
    if (data.error) {
      if (badge) { badge.textContent = 'UNAVAILABLE'; badge.className = 'badge badge-warn'; }
      box.innerHTML = '<div class="empty">Allocation planner unavailable: ' + esc(data.error) + '</div>';
      if (pairsEl) pairsEl.innerHTML = '';
      if (notesEl) notesEl.textContent = '';
      return;
    }
    const rows = data.rows || [];
    const okRows = rows.filter((r) => r.ok);
    if (!okRows.length) {
      if (badge) { badge.textContent = 'NO SYMBOLS'; badge.className = 'badge badge-locked'; }
      box.innerHTML = '<div class="empty">' + (rows.length
        ? 'No watchlist symbol has enough daily history and non-zero volatility for the allocation plan.'
        : 'Add watchlist symbols to build the allocation plan.') + '</div>';
      if (pairsEl) pairsEl.innerHTML = '';
      if (notesEl) notesEl.textContent = [(data.reasons || []).join(' '), data.notes || ''].filter(Boolean).join(' ');
      return;
    }
    if (badge) { badge.textContent = 'PLAN READY'; badge.className = 'badge badge-ok'; }
    box.innerHTML = '<table class="data-table"><thead><tr><th>Symbol</th><th>Class</th><th class="num">Ann. vol</th><th class="num">Target weight</th><th class="num">Risk share</th><th class="num">Obs.</th><th>Status</th></tr></thead><tbody>' +
      rows.map((r) => {
        if (!r.ok) {
          return '<tr><td><strong>' + esc(r.symbol || '?') + '</strong></td><td>' + esc(TP.assetClassLabel(r.asset_class)) + '</td><td class="num muted">—</td><td class="num muted">—</td><td class="num muted">—</td><td class="num">' + esc(fmtNum(r.observations, 0)) + '</td><td class="wrap muted">' + esc(r.error || 'unavailable') + '</td></tr>';
        }
        return '<tr><td><strong>' + esc(r.symbol) + '</strong><div class="fine-print">' + esc(r.name || '') + '</div></td><td>' + esc(TP.assetClassLabel(r.asset_class)) + '</td><td class="num">' + esc(fmtPct(r.annualized_volatility, 1, false)) + '</td><td class="num"><strong>' + esc(fmtPct(r.weight, 1, false)) + '</strong></td><td class="num">' + esc(r.risk_contribution === null || r.risk_contribution === undefined ? '—' : fmtPct(r.risk_contribution, 1, false)) + '</td><td class="num">' + esc(fmtNum(r.observations, 0)) + '</td><td><span class="badge badge-ok">OK</span></td></tr>';
      }).join('') + '</tbody></table>';
    if (pairsEl) {
      const chips = [
        '<span class="chip chip-muted">Allocated ' + esc(fmtPct(data.allocated_weight, 1, false)) + '</span>',
        '<span class="chip chip-muted">Cash ' + esc(fmtPct(data.cash_weight, 1, false)) + '</span>',
        '<span class="chip chip-muted">Cap ' + esc(fmtPct(data.max_weight, 0, false)) + ' per symbol · ' + esc(String(data.lookback_days || 60)) + '-day lookback</span>',
      ];
      pairsEl.innerHTML = chips.join('');
    }
    if (notesEl) notesEl.textContent = [(data.reasons || []).join(' '), data.notes || ''].filter(Boolean).join(' ');
  }

  async function loadCorrelation() {
    let timer = null;
    try {
      const timeout = new Promise((_resolve, reject) => {
        timer = setTimeout(() => reject(new Error('Correlation request timed out after 20 seconds.')), 20000);
      });
      state.correlation = await Promise.race([api('/api/terminal/correlation'), timeout]);
    } catch (err) {
      state.correlation = { error: (err && err.message) || String(err) };
    } finally {
      if (timer) clearTimeout(timer);
    }
    renderCorrelation();
  }

  function fmtPolicyValue(key, value) {
    if (typeof value === 'boolean') return value ? 'Yes' : 'No';
    if (typeof value === 'number') {
      if (/(pct|weight|exposure|cash|vol|drawdown|loss)/.test(key) && Math.abs(value) <= 5) return fmtPct(value, 1, false);
      if (/_ms$/.test(key)) return fmtNum(value, 0) + ' ms';
      if (/(seconds|age_s|_s$)/.test(key)) return fmtNum(value, 0) + ' s';
      if (/bps/.test(key)) return fmtNum(value, 1) + ' bps';
      return fmtNum(value, 2);
    }
    return String(value);
  }

  function renderRisk() {
    const pf = state.portfolio || {};
    const risk = pf.risk || {};
    const summary = state.summary || {};
    const policy = risk.policy || (summary.risk && summary.risk.policy) || {};
    const policyEl = $('#risk-policy');
    if (policyEl) {
      const entries = Object.entries(policy).filter((pair) => ['number', 'string', 'boolean'].includes(typeof pair[1]));
      if (!entries.length) {
        policyEl.innerHTML = '<div class="card empty" style="grid-column:1/-1">Risk policy unavailable.</div>';
      } else {
        policyEl.innerHTML = entries.map((pair) => '<div class="kpi policy-card"><div class="kpi-label">' + esc(humanize(pair[0])) +
          '</div><div class="policy-value">' + esc(fmtPolicyValue(pair[0], pair[1])) + '</div></div>').join('');
      }
    }

    const dec = risk.latest || (summary.risk && summary.risk.latest_decision) || null;
    const latestEl = $('#risk-latest');
    if (latestEl) {
      if (!dec) {
        latestEl.innerHTML = '<div class="empty">No risk decisions yet. Run a paper cycle to create one.</div>';
      } else {
        let html = '<div class="chips">' +
          '<span class="badge ' + (dec.approved ? 'badge-ok' : 'badge-error') + '">' + (dec.approved ? 'APPROVED' : 'BLOCKED') + '</span>' +
          (dec.halted ? '<span class="badge badge-error">HALTED</span>' : '') +
          (dec.new_entries_allowed === false ? '<span class="badge badge-warn">NO NEW ENTRIES</span>' : '<span class="badge badge-ok">NEW ENTRIES ALLOWED</span>') +
          '<span class="chip chip-muted">' + esc(dec.source || 'risk') + ' · ' + esc(fmtTs(dec.ts)) + '</span></div>';
        if (dec.reasons && dec.reasons.length) {
          html += '<ul class="conn-list">' + dec.reasons.map((r) => '<li>' + esc(r) + '</li>').join('') + '</ul>';
        }
        const checks = dec.checks || [];
        if (checks.length) {
          html += '<ul class="check-list">' + checks.map((c) => {
            const obj = typeof c === 'string' ? { name: c, passed: true } : (c || {});
            const passed = obj.passed !== undefined ? obj.passed : (obj.ok !== undefined ? obj.ok : true);
            const name = obj.name || obj.check || obj.key || 'check';
            return '<li class="' + (passed ? 'pass' : 'fail') + '"><span><strong>' + esc(humanize(name)) + '</strong>' + (obj.detail ? ': ' + esc(obj.detail) : '') + '</span></li>';
          }).join('') + '</ul>';
        } else {
          html += '<div class="fine-print">No detailed checks stored for this decision.</div>';
        }
        latestEl.innerHTML = html;
      }
    }

    const eventsEl = $('#risk-events');
    if (eventsEl) {
      const events = risk.events || [];
      if (!events.length) {
        eventsEl.innerHTML = emptyRow(4, 'No risk events recorded.');
      } else {
        eventsEl.innerHTML = '<table class="data-table"><thead><tr><th>When</th><th>Type</th><th>Severity</th><th>Message</th></tr></thead><tbody>' +
          events.map((e) => '<tr><td class="nowrap">' + esc(fmtTs(e.ts)) + '</td><td>' + esc(e.event_type || '') + '</td><td>' + esc(e.severity || '') + '</td><td class="wrap">' + esc(e.message || '') + '</td></tr>').join('') +
          '</tbody></table>';
      }
    }
    calcRisk();
  }

  function renderCorrelation() {
    const data = state.correlation || {};
    const box = $('#risk-corr');
    const badge = $('#risk-corr-badge');
    const pairsEl = $('#risk-corr-pairs');
    const notesEl = $('#risk-corr-notes');
    if (!box) return;
    if (data.error) {
      if (badge) { badge.textContent = 'UNAVAILABLE'; badge.className = 'badge badge-warn'; }
      box.innerHTML = '<div class="empty">Correlation monitor unavailable: ' + esc(data.error) + '</div>';
      if (pairsEl) pairsEl.innerHTML = '';
      if (notesEl) notesEl.textContent = '';
      return;
    }
    const symbols = data.symbols || [];
    const matrix = data.matrix || [];
    if (!symbols.length) {
      if (badge) { badge.textContent = 'NO SYMBOLS'; badge.className = 'badge badge-locked'; }
      box.innerHTML = '<div class="empty">Add watchlist symbols to build the correlation monitor.</div>';
      if (pairsEl) pairsEl.innerHTML = '';
      if (notesEl) notesEl.textContent = data.notes || '';
      return;
    }
    const label = String(data.overlap_label || 'Unavailable');
    if (badge) {
      badge.textContent = label.toUpperCase();
      badge.className = 'badge ' + (data.average_correlation === null || data.average_correlation === undefined
        ? 'badge-locked' : label === 'High overlap' ? 'badge-error' : label === 'Moderate overlap' ? 'badge-warn' : 'badge-ok');
    }
    const header = '<tr><th>Symbol</th>' + symbols.map((s) => {
      const vol = s.annualized_volatility === null || s.annualized_volatility === undefined ? '' : '<br><span class="fine-print">vol ' + esc(fmtPct(s.annualized_volatility, 1, false)) + '</span>';
      return '<th title="' + esc((s.name || '') + (s.ok ? '' : ' · ' + (s.error || 'unavailable'))) + '">' + esc(s.symbol || '?') + vol + '</th>';
    }).join('') + '</tr>';
    const body = symbols.map((s, i) => {
      const cells = symbols.map((_other, j) => {
        const v = (matrix[i] || [])[j];
        if (v === null || v === undefined) return '<td class="num muted">—</td>';
        const cls = i === j ? 'muted' : v >= (data.high_correlation_threshold || 0.8) ? 'neg' : v >= 0.4 ? 'warn' : 'pos';
        return '<td class="num ' + cls + '">' + esc(Number(v).toFixed(2)) + '</td>';
      }).join('');
      return '<tr><td><strong>' + esc(s.symbol || '?') + '</strong>' + (s.ok ? '' : ' <span class="badge badge-locked">N/A</span>') + '</td>' + cells + '</tr>';
    }).join('');
    box.innerHTML = '<table class="data-table corr-table"><thead>' + header + '</thead><tbody>' + body + '</tbody></table>';

    if (pairsEl) {
      const chips = [];
      if (data.average_correlation !== null && data.average_correlation !== undefined) {
        chips.push('<span class="chip chip-muted">Average ' + esc(Number(data.average_correlation).toFixed(2)) + ' · ' + esc(String(data.observations || 0)) + ' daily returns</span>');
      }
      (data.high_pairs || []).forEach((p) => {
        chips.push('<span class="chip chip-muted"><span class="neg">High overlap</span> ' + esc(p.a) + ' / ' + esc(p.b) + ' · ' + esc(Number(p.correlation).toFixed(2)) + '</span>');
      });
      if (!(data.high_pairs || []).length && data.average_correlation !== null && data.average_correlation !== undefined) {
        chips.push('<span class="chip chip-muted">No pairs at or above ' + esc(Number(data.high_correlation_threshold || 0.8).toFixed(2)) + '</span>');
      }
      pairsEl.innerHTML = chips.join('');
    }
    if (notesEl) {
      const reasons = (data.reasons || []).join(' ');
      notesEl.textContent = [data.notes || '', reasons].filter(Boolean).join(' ');
    }
  }

  function calcRisk() {
    const out = $('#rc-out');
    if (!out) return;
    const equity = num($('#rc-equity').value);
    const entry = num($('#rc-entry').value);
    const stop = num($('#rc-stop').value);
    const targetRaw = $('#rc-target').value.trim();
    const target = targetRaw === '' ? null : num(targetRaw);
    const riskPct = num($('#rc-risk').value);
    if (equity === null || equity <= 0 || entry === null || entry <= 0 || stop === null || stop <= 0 || riskPct === null || riskPct <= 0) {
      out.innerHTML = '<div class="empty">Enter positive equity, risk %, entry, and stop to size a trade.</div>';
      return;
    }
    if (Math.abs(entry - stop) < 1e-12) {
      out.innerHTML = '<div class="empty">Stop price must differ from the entry price.</div>';
      return;
    }
    const long = stop < entry;
    const perUnit = Math.abs(entry - stop);
    const riskAmount = equity * riskPct / 100;
    const qtyByRisk = riskAmount / perUnit;
    const cap = equity * 0.25;
    const rawNotional = qtyByRisk * entry;
    const capped = rawNotional > cap + 1e-9;
    const notional = Math.min(rawNotional, cap);
    const qty = notional / entry;
    let rr = null;
    let rrNote = '';
    if (target !== null && target > 0) {
      const validTarget = long ? target > entry : target < entry;
      if (validTarget) rr = Math.abs(target - entry) / perUnit;
      else rrNote = 'Target is on the wrong side of entry for this stop.';
    }
    const rows = [
      ['Risk amount', fmtMoney(riskAmount)],
      ['Risk per unit', fmtPrice(perUnit)],
      ['Notional (cap 25%)', fmtMoney(notional)],
      ['Position weight', fmtPct(notional / equity, 2, false) + ' of equity'],
      ['Reward / risk', rr === null ? '—' : fmtNum(rr, 2)],
      ['Direction', long ? 'Long (stop below entry)' : 'Short (stop above entry)'],
    ];
    out.innerHTML = '<div class="calc-big">' + esc(fmtQty(qty)) + ' units</div>' +
      rows.map((r) => '<div class="kv-row"><span class="k">' + esc(r[0]) + '</span><span class="v">' + esc(r[1]) + '</span></div>').join('') +
      '<div class="fine-print">' + (capped ? 'Size is capped by the 25% maximum notional rule. ' : '') +
      (rrNote ? esc(rrNote) + ' ' : '') +
      'Planning estimate only. Ticket checks and costs apply at preview.</div>';
  }

  function bindRiskEvents() {
    ['#rc-equity', '#rc-risk', '#rc-entry', '#rc-stop', '#rc-target'].forEach((sel) => {
      const el = $(sel);
      if (el) el.addEventListener('input', calcRisk);
    });
    calcRisk();
  }

  TP.loadRisk = loadRisk;
  TP.bindRiskEvents = bindRiskEvents;
})();
