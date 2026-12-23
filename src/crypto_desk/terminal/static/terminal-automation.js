/* TraderPro Terminal: automation rules view. */
(() => {
  'use strict';
  const TP = window.TP;
  const { $, esc, api, toast, state, reloadSummary, withBusy, fmtTs, scopeLabel, statusBadge } = TP;

  const KIND_LABELS = {
    sniper_scan: 'Sniper scan',
    options_scan: 'Options review',
    paper_cycle: 'Paper cycle',
    daily_report: 'Report refresh',
  };

  function kindLabel(kind) {
    return KIND_LABELS[kind] || String(kind || 'rule');
  }

  const RULE_SYMBOL_HINTS = [
    'BTC/USDT', 'ETH/USDT', 'SOL/USDT', 'XRP/USDT', 'BTC-USD', 'ETH-USD',
    'SPCX', 'AAPL', 'MSFT', 'NVDA', 'TSLA', 'AMZN', 'GOOGL', 'META', 'AMD', 'AVGO', 'SPY', 'QQQ', 'IWM', 'DIA', 'GLD',
  ];

  function updateRuleSymbolList() {
    const list = $('#rule-symbols-list');
    if (!list) return;
    const set = new Set(RULE_SYMBOL_HINTS);
    ((state.summary && state.summary.watchlist) || []).forEach((w) => set.add(w.symbol));
    list.innerHTML = Array.from(set).map((s) => '<option value="' + esc(s) + '"></option>').join('');
  }

  async function loadAutomation() {
    const data = await api('/api/terminal/automation');
    state.automation.rules = data.rules || [];
    state.automation.runs = data.runs || [];
    updateRuleSymbolList();
    renderAutomation();
  }

  function ruleConditionText(r) {
    const cond = r.conditions || {};
    const parts = ['Every ' + r.interval_seconds + 's', scopeLabel(r.asset_class), 'TF ' + (r.timeframe || 'auto')];
    if ((r.symbols || []).length) parts.push(r.symbols.join(', '));
    else parts.push('broad default universe');
    let extra = '';
    if (r.kind === 'sniper_scan') {
      extra = 'Filters: min score ' + (cond.min_score !== undefined ? cond.min_score : '—') +
        ', max spread ' + (cond.max_spread_bps !== undefined ? cond.max_spread_bps : '—') + ' bps' +
        ', risk ' + (cond.risk_pct !== undefined ? cond.risk_pct : '—') + '% per trade' +
        ', alert grade >= ' + (cond.notify_min_grade || 'A');
      if ((r.actions || []).includes('paper_ticket')) {
        extra += ' · Paper ticket: long buys grade >= ' + (cond.paper_min_grade || 'A') +
          ', max $' + (cond.paper_max_order_notional !== undefined ? cond.paper_max_order_notional : 250) + ' all-in/order' +
          ', ' + (cond.paper_max_orders_per_run !== undefined ? cond.paper_max_orders_per_run : 1) + '/run' +
          ', ' + (cond.paper_max_orders_per_day !== undefined ? cond.paper_max_orders_per_day : 2) + '/day per rule' +
          ' (simulated; server ceiling 20 orders / $5,000 per day)';
      }
    } else if (r.kind === 'options_scan') {
      const iv = cond.notify_min_atm_iv;
      extra = 'Alert when ATM IV >= ' + (iv !== undefined && iv !== null ? (Number(iv) * 100).toFixed(0) + '%' : '—');
    } else if (r.kind === 'paper_cycle') {
      extra = 'Runs the validated-strategy paper cycle with independent risk checks.';
      if (cond.source_strategy_id) {
        extra += ' Promoted strategy ' + String(cond.source_strategy_id) + ' · capped: max $' +
          (cond.paper_max_order_notional !== undefined ? cond.paper_max_order_notional : 250) +
          '/order, ' + (cond.paper_max_orders_per_run !== undefined ? cond.paper_max_orders_per_run : 1) +
          '/run, ' + (cond.paper_max_orders_per_day !== undefined ? cond.paper_max_orders_per_day : 2) + '/day · paper only, no live orders.';
      }
    } else if (r.kind === 'daily_report') {
      extra = 'Rebuilds the Markdown daily report from stored data.';
    }
    return { summary: parts.join(' · '), extra: extra };
  }

  function ruleCard(r) {
    const id = esc(r.rule_id);
    const running = state.automation.runningId === r.rule_id;
    const text = ruleConditionText(r);
    const notify = (r.actions || []).includes('notify');
    const paperTicket = (r.actions || []).includes('paper_ticket');
    const last = r.last_run_at
      ? '<div>' + statusBadge(r.last_status || 'ok') + ' ' + esc(fmtTs(r.last_run_at)) + '</div><div>' + esc(r.last_summary || '') + '</div>'
      : '<div class="muted">Never run</div>';
    const next = r.enabled
      ? (r.next_run_at ? esc(fmtTs(r.next_run_at)) : 'due on next scheduler poll')
      : 'paused';
    const disabled = running ? 'disabled' : '';
    return '<div class="card rule-card ' + (r.enabled ? '' : 'disabled') + '">' +
      '<div class="rule-head"><div><div class="rule-name">' + esc(r.name) + '</div>' +
      '<div class="rule-kind">' + esc(kindLabel(r.kind)) + ' · ' + esc(r.kind) + '</div></div>' +
      '<button class="switch ' + (r.enabled ? 'on' : '') + '" type="button" role="switch" aria-checked="' + (r.enabled ? 'true' : 'false') + '" aria-label="Toggle rule ' + esc(r.name) + '" data-rule-toggle="' + id + '"></button></div>' +
      '<div class="rule-cond">' + esc(text.summary) + (text.extra ? '<br>' + esc(text.extra) : '') + '</div>' +
      '<div class="chips"><span class="chip ' + (notify ? 'chip-cyan' : 'chip-muted') + '">' + (notify ? 'Telegram alert' : (paperTicket ? 'Store + paper ticket' : 'Store only')) + '</span>' +
      (paperTicket ? '<span class="chip chip-paper">Paper ticket orders</span>' : '') +
      '<span class="chip ' + (r.enabled ? 'chip-green' : 'chip-muted') + '">' + (r.enabled ? 'Enabled' : 'Paused') + '</span></div>' +
      '<div class="rule-last"><div>Last run:</div>' + last + '<div style="margin-top:.3rem">Next run: ' + next + '</div></div>' +
      '<div class="btn-row">' +
      '<button class="btn btn-primary btn-sm" type="button" data-rule-run="' + id + '" ' + disabled + '>' + (running ? 'Running…' : 'Run now') + '</button>' +
      '<button class="btn btn-ghost btn-sm" type="button" data-rule-edit="' + id + '" ' + disabled + '>Edit</button>' +
      '<button class="btn btn-danger btn-sm" type="button" data-rule-delete="' + id + '" ' + disabled + '>Delete</button>' +
      '</div></div>';
  }

  function renderAutomation() {
    const { rules, runs } = state.automation;
    const meta = $('#automation-meta');
    if (meta) {
      const enabled = rules.filter((r) => r.enabled).length;
      meta.textContent = rules.length + ' rule(s) · ' + enabled + ' enabled · scheduler runs inside the desk server (desk serve) · paper ticket orders are simulated · rules never send live orders';
    }
    const wrap = $('#automation-rules');
    if (wrap) {
      wrap.innerHTML = rules.length
        ? rules.map(ruleCard).join('')
        : '<div class="card empty">No automation rules yet. Use "New rule" to create one.</div>';
    }
    const runsEl = $('#automation-runs');
    if (runsEl) {
      if (!runs.length) {
        runsEl.innerHTML = '<div class="empty">No automation runs recorded yet.</div>';
      } else {
        const names = new Map(rules.map((r) => [r.rule_id, r.name]));
        const rows = runs.map((run) => {
          const dur = (Number(run.finished_at) - Number(run.started_at)) / 1000;
          const durText = Number.isFinite(dur) && dur >= 0 ? dur.toFixed(1) + 's' : '—';
          return '<tr><td class="nowrap">' + esc(fmtTs(run.started_at)) + '</td>' +
            '<td>' + esc(names.get(run.rule_id) || run.rule_id) + '</td>' +
            '<td>' + esc(run.trigger || '') + '</td>' +
            '<td>' + statusBadge(run.status) + '</td>' +
            '<td class="wrap">' + esc(run.summary || '') + '</td>' +
            '<td class="num">' + esc(durText) + '</td></tr>';
        }).join('');
        runsEl.innerHTML = '<table class="data-table"><thead><tr><th>Started</th><th>Rule</th><th>Trigger</th><th>Status</th><th>Summary</th><th class="num">Duration</th></tr></thead><tbody>' + rows + '</tbody></table>';
      }
    }
  }

  function updateRuleKindFields() {
    const kindSel = $('#rule-kind');
    if (!kindSel) return;
    const kind = kindSel.value;
    const sniperFields = $('#rule-sniper-fields');
    const optionsFields = $('#rule-options-fields');
    const notify = $('#rule-notify');
    const paperWrap = $('#rule-paper-toggle-wrap');
    const paperFields = $('#rule-paper-fields');
    const paperCheck = $('#rule-paper-ticket');
    const isSniper = kind === 'sniper_scan';
    if (sniperFields) sniperFields.hidden = !isSniper;
    if (optionsFields) optionsFields.hidden = kind !== 'options_scan';
    if (notify) notify.disabled = !['sniper_scan', 'options_scan'].includes(kind);
    if (paperWrap) paperWrap.hidden = !isSniper;
    if (paperFields) paperFields.hidden = !isSniper || !(paperCheck && paperCheck.checked);
  }

  function openRuleForm(rule) {
    state.automation.editingRule = rule || null;
    const form = $('#rule-form');
    if (form) form.reset();
    const wrap = $('#rule-form-wrap');
    if (wrap) wrap.hidden = false;
    $('#rule-form-title').textContent = rule ? 'Edit rule: ' + rule.name : 'New automation rule';
    $('#rule-id').value = rule ? rule.rule_id : '';
    $('#rule-name').value = rule ? rule.name : '';
    $('#rule-kind').value = rule ? rule.kind : 'sniper_scan';
    $('#rule-kind').disabled = !!rule;
    $('#rule-asset').value = rule ? rule.asset_class : 'all';
    $('#rule-timeframe').value = rule ? rule.timeframe : 'auto';
    $('#rule-symbols').value = rule ? (rule.symbols || []).join(',') : '';
    $('#rule-interval').value = rule ? rule.interval_seconds : 300;
    $('#rule-enabled').checked = rule ? !!rule.enabled : true;
    $('#rule-notify').checked = rule ? (rule.actions || []).includes('notify') : false;
    const cond = (rule && rule.conditions) || {};
    $('#rule-sniper-grade').value = cond.notify_min_grade || 'A';
    $('#rule-options-iv').value = cond.notify_min_atm_iv !== undefined && cond.notify_min_atm_iv !== null ? cond.notify_min_atm_iv : 0.8;
    $('#rule-paper-ticket').checked = rule ? (rule.actions || []).includes('paper_ticket') : false;
    $('#rule-paper-grade').value = cond.paper_min_grade || 'A';
    $('#rule-paper-notional').value = cond.paper_max_order_notional !== undefined && cond.paper_max_order_notional !== null ? cond.paper_max_order_notional : 250;
    $('#rule-paper-run').value = cond.paper_max_orders_per_run !== undefined && cond.paper_max_orders_per_run !== null ? cond.paper_max_orders_per_run : 1;
    $('#rule-paper-day').value = cond.paper_max_orders_per_day !== undefined && cond.paper_max_orders_per_day !== null ? cond.paper_max_orders_per_day : 2;
    $('#rule-submit-btn').textContent = rule ? 'Save changes' : 'Create rule';
    updateRuleKindFields();
    if (wrap && wrap.scrollIntoView) wrap.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    try { $('#rule-name').focus(); } catch (err) { /* ignore */ }
  }

  function closeRuleForm() {
    state.automation.editingRule = null;
    const wrap = $('#rule-form-wrap');
    if (wrap) wrap.hidden = true;
    const form = $('#rule-form');
    if (form) form.reset();
    const kind = $('#rule-kind');
    if (kind) kind.disabled = false;
  }

  async function submitRuleForm(event) {
    event.preventDefault();
    const editing = state.automation.editingRule;
    const kind = editing ? editing.kind : $('#rule-kind').value;
    const payload = {
      name: $('#rule-name').value.trim(),
      asset_class: $('#rule-asset').value,
      timeframe: $('#rule-timeframe').value,
      symbols: $('#rule-symbols').value.trim(),
      interval_seconds: Number($('#rule-interval').value),
      enabled: $('#rule-enabled').checked,
    };
    if (!editing) payload.kind = kind;
    if (kind === 'sniper_scan') {
      const paperTicket = $('#rule-paper-ticket').checked;
      payload.conditions = Object.assign({}, (editing && editing.conditions) || {}, {
        notify_min_grade: $('#rule-sniper-grade').value,
        paper_min_grade: $('#rule-paper-grade').value,
        paper_max_order_notional: Number($('#rule-paper-notional').value),
        paper_max_orders_per_run: Number($('#rule-paper-run').value),
        paper_max_orders_per_day: Number($('#rule-paper-day').value),
      });
      const actions = ['store'];
      if ($('#rule-notify').checked) actions.push('notify');
      if (paperTicket) actions.push('paper_ticket');
      payload.actions = actions;
    } else if (kind === 'options_scan') {
      payload.conditions = Object.assign({}, (editing && editing.conditions) || {}, { notify_min_atm_iv: Number($('#rule-options-iv').value) });
      payload.actions = $('#rule-notify').checked ? ['store', 'notify'] : ['store'];
    }
    const btn = $('#rule-submit-btn');
    await withBusy(btn, 'Saving…', async () => {
      try {
        if (editing) {
          await api('/api/terminal/automation/rules/' + encodeURIComponent(editing.rule_id), { method: 'PATCH', body: payload });
        } else {
          await api('/api/terminal/automation/rules', { method: 'POST', body: payload });
        }
        toast(editing ? 'Rule updated.' : 'Rule created.', 'ok');
        closeRuleForm();
        await loadAutomation();
        reloadSummary().catch(() => {});
      } catch (err) { toast(err.message, 'err'); }
    });
  }

  async function runRuleNow(rule) {
    state.automation.runningId = rule.rule_id;
    renderAutomation();
    try {
      const res = await api('/api/terminal/automation/rules/' + encodeURIComponent(rule.rule_id) + '/run', { method: 'POST', body: {} });
      const result = (res && res.result) || {};
      toast('Rule ' + (result.status || 'finished') + ': ' + (result.summary || 'done'), result.status === 'error' ? 'err' : 'ok');
    } catch (err) {
      toast(err.message, 'err');
    } finally {
      state.automation.runningId = null;
      await loadAutomation().catch(() => {});
      reloadSummary().catch(() => {});
    }
  }

  function bindAutomationEvents() {
    const newBtn = $('#rule-new-btn');
    if (newBtn) newBtn.addEventListener('click', () => openRuleForm(null));
    const cancelBtn = $('#rule-cancel-btn');
    if (cancelBtn) cancelBtn.addEventListener('click', closeRuleForm);
    const kindSel = $('#rule-kind');
    if (kindSel) kindSel.addEventListener('change', updateRuleKindFields);
    const paperCheck = $('#rule-paper-ticket');
    if (paperCheck) paperCheck.addEventListener('change', updateRuleKindFields);
    const form = $('#rule-form');
    if (form) form.addEventListener('submit', submitRuleForm);

    const wrap = $('#automation-rules');
    if (wrap) wrap.addEventListener('click', async (event) => {
      const btn = event.target.closest('button');
      if (!btn) return;
      const rules = state.automation.rules;
      const findRule = (id) => rules.find((r) => r.rule_id === id);

      if (btn.dataset.ruleToggle) {
        const rule = findRule(btn.dataset.ruleToggle);
        if (!rule) return;
        try {
          await api('/api/terminal/automation/rules/' + encodeURIComponent(rule.rule_id), { method: 'PATCH', body: { enabled: !rule.enabled } });
          toast(rule.name + (rule.enabled ? ' paused.' : ' enabled.'), 'ok');
          await loadAutomation();
          reloadSummary().catch(() => {});
        } catch (err) { toast(err.message, 'err'); }
        return;
      }
      if (btn.dataset.ruleRun) {
        const rule = findRule(btn.dataset.ruleRun);
        if (rule) runRuleNow(rule);
        return;
      }
      if (btn.dataset.ruleEdit) {
        const rule = findRule(btn.dataset.ruleEdit);
        if (rule) openRuleForm(rule);
        return;
      }
      if (btn.dataset.ruleDelete) {
        const rule = findRule(btn.dataset.ruleDelete);
        if (!rule) return;
        if (!window.confirm('Delete automation rule "' + rule.name + '"? Past runs stay in the audit log.')) return;
        try {
          await api('/api/terminal/automation/rules/' + encodeURIComponent(rule.rule_id), { method: 'DELETE' });
          toast('Rule deleted.', 'ok');
          if (state.automation.editingRule && state.automation.editingRule.rule_id === rule.rule_id) closeRuleForm();
          await loadAutomation();
          reloadSummary().catch(() => {});
        } catch (err) { toast(err.message, 'err'); }
      }
    });
  }

  TP.loadAutomation = loadAutomation;
  TP.bindAutomationEvents = bindAutomationEvents;
})();
