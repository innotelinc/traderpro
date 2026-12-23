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
