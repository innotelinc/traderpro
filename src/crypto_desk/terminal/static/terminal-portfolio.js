/* TraderPro Terminal: portfolio, cashflow, and sim order ticket. */
(() => {
  'use strict';
  const TP = window.TP;
  const {
    $, esc, num, api, toast, state, showView, withBusy,
    fmtNum, fmtMoney, fmtPct, fmtPrice, fmtQty, fmtTs, kpiCard, statusBadge, sideBadge, assetClassLabel, emptyRow,
  } = TP;

  async function loadPortfolio() {
    const pf = await api('/api/terminal/portfolio');
    state.portfolio = pf;
    renderPortfolio();
    TP.updateSymbolList();
  }

  function signedMoney(value) {
    return '<span class="' + (num(value) !== null && num(value) > 0 ? 'pos' : num(value) !== null && num(value) < 0 ? 'neg' : '') + '">' + esc(fmtMoney(value, 2, true)) + '</span>';
  }

  function renderPortfolio() {
    const pf = state.portfolio || {};
    const paper = pf.paper || {};
    const tk = pf.ticket || {};
    const recon = pf.live_reconciliation || {};
    const blocks = TP.reconBlocks || {};
    if (blocks.setBadge) blocks.setBadge($('#pf-live-recon-badge'), recon);
    const reconEl = $('#pf-live-recon');
    if (reconEl) {
      if (!pf.live_reconciliation) {
        reconEl.innerHTML = '<div class="empty">No live reconciliation state yet.</div>';
      } else {
        reconEl.innerHTML = (blocks.summaryHtml ? blocks.summaryHtml(recon) : '') +
          (blocks.warningsHtml ? blocks.warningsHtml(recon) : '') +
          '<div class="grid-2" style="margin-top:0.5rem"><div><h3 class="subhead">Open orders</h3><div class="table-wrap">' + (blocks.ordersHtml ? blocks.ordersHtml(recon) : '') + '</div></div>' +
          '<div><h3 class="subhead">Fills</h3><div class="table-wrap">' + (blocks.fillsHtml ? blocks.fillsHtml(recon) : '') + '</div></div></div>';
      }
    }

    const topEl = $('#pf-topline');
    if (topEl) {
      if (!paper.exists && !tk.exists) {
        topEl.innerHTML = '<div class="card empty" style="grid-column:1/-1">No paper books yet. Run a paper cycle or submit a ticket order.</div>';
      } else {
        const paperEquity = num(paper.equity) || 0;
        const ticketEquity = num(tk.equity) || 0;
        const totalEquity = paperEquity + ticketEquity;
        const paperCash = num(paper.cash) || 0;
        const ticketCash = num(tk.cash) || 0;
        const totalCash = paperCash + ticketCash;
        const paperPosValueRaw = num(paper.positions_value);
        const paperPosValue = paperPosValueRaw !== null ? paperPosValueRaw : Math.max(0, paperEquity - paperCash);
        const ticketPosValue = num(tk.positions_value) || 0;
        const totalPosValue = paperPosValue + ticketPosValue;
        const totalExposure = totalEquity > 0 ? totalPosValue / totalEquity : null;
        const paperOpen = Number(paper.open_positions || 0);
        const ticketOpen = (tk.positions || []).length;
        topEl.innerHTML = [
          kpiCard('Paper equity', fmtMoney(totalEquity), 'Strategy ' + fmtMoney(paperEquity) + ' · Ticket ' + fmtMoney(ticketEquity)),
          kpiCard('Cash', fmtMoney(totalCash), 'Strategy ' + fmtMoney(paperCash) + ' · Ticket ' + fmtMoney(ticketCash)),
          kpiCard('Exposure', fmtPct(totalExposure, 1, false), fmtMoney(totalPosValue) + ' at public marks'),
          kpiCard('Open positions', String(paperOpen + ticketOpen), 'Strategy ' + paperOpen + ' · Ticket ' + ticketOpen),
        ].join('');
      }
    }

    const paperCards = $('#pf-paper-cards');

    if (paperCards) {
      if (paper.exists) {
        const dd = num(paper.drawdown);
        paperCards.innerHTML = [
          kpiCard('Equity', fmtMoney(paper.equity), fmtPct(paper.return_pct, 2, true) + ' since inception'),
          kpiCard('Cash', fmtMoney(paper.cash), 'Starting ' + fmtMoney(paper.starting_cash)),
          kpiCard('Exposure', fmtPct(paper.exposure, 1, false), (paper.open_positions || 0) + ' open position(s)'),
          kpiCard('Drawdown', fmtPct(dd, 2, false), paper.halted ? 'HALTED: ' + (paper.halt_reason || 'kill switch') : 'From high-water mark', dd !== null && dd > 0.05 ? 'neg' : ''),
          kpiCard('Realized PnL', fmtMoney(paper.cashflow && paper.cashflow.realized_pnl, 2, true), 'Fees paid ' + fmtMoney(paper.cashflow && paper.cashflow.fees_paid), num(paper.cashflow && paper.cashflow.realized_pnl) > 0 ? 'pos' : num(paper.cashflow && paper.cashflow.realized_pnl) < 0 ? 'neg' : ''),
          kpiCard('Unrealized PnL', fmtMoney(paper.cashflow && paper.cashflow.unrealized_pnl, 2, true), 'Equity minus starting cash and realized', num(paper.cashflow && paper.cashflow.unrealized_pnl) > 0 ? 'pos' : num(paper.cashflow && paper.cashflow.unrealized_pnl) < 0 ? 'neg' : ''),
        ].join('');
      } else {
        paperCards.innerHTML = '<div class="card empty" style="grid-column:1/-1">Strategy paper account has not started yet. Run a paper cycle to create the first snapshot.</div>';
      }
    }

    const eqCanvas = $('#pf-equity-chart');
    if (paper.exists && paper.equity_curve && paper.equity_curve.length) TP.drawLineChart(eqCanvas, paper.equity_curve);
    else TP.drawEmpty(eqCanvas, 'No paper equity snapshots yet');

    const pc = paper.cashflow || {};
    const tc = tk.cashflow || {};
    const cfEl = $('#pf-cashflow');
    if (cfEl) {
      const cfRows = [
        ['Starting cash', pc.starting_cash, tc.starting_cash],
        ['Buy notional', pc.buy_notional, tc.buy_notional],
        ['Sell notional', pc.sell_notional, tc.sell_notional],
        ['Fees paid', pc.fees_paid, tc.fees_paid],
        ['Realized PnL', pc.realized_pnl, tc.realized_pnl],
        ['Unrealized PnL', pc.unrealized_pnl, null],
        ['Cash', pc.cash, tc.cash],
        ['Equity (ticket at public marks)', pc.equity, tc.equity],
        ['Equity at cost', null, tc.equity_at_cost],
      ];
      cfEl.innerHTML = '<table class="data-table cashflow-table"><thead><tr><th>Item</th><th class="num">Strategy paper</th><th class="num">Ticket book</th></tr></thead><tbody>' +
        cfRows.map((r) => '<tr><td>' + esc(r[0]) + '</td><td class="num">' + esc(fmtMoney(r[1])) + '</td><td class="num">' + esc(fmtMoney(r[2])) + '</td></tr>').join('') +
        '</tbody></table>';
    }

    const posEl = $('#pf-positions');
    if (posEl) {
      const positions = paper.positions || [];
      if (!positions.length) posEl.innerHTML = emptyRow(5, 'No open paper positions.');
      else posEl.innerHTML = '<table class="data-table"><thead><tr><th>Symbol</th><th class="num">Qty</th><th class="num">Avg entry</th><th>Strategy</th><th>Entry time</th></tr></thead><tbody>' +
        positions.map((p) => '<tr><td><strong>' + esc(p.symbol) + '</strong></td><td class="num">' + esc(fmtQty(p.quantity)) + '</td><td class="num">' + esc(fmtPrice(p.avg_entry_price)) + '</td><td class="contract-cell" title="' + esc(p.strategy_id || '') + '">' + esc(p.strategy_id || '—') + '</td><td>' + esc(fmtTs(p.entry_ts)) + '</td></tr>').join('') +
        '</tbody></table>';
    }

    const ordersEl = $('#pf-orders');
    if (ordersEl) {
      const orders = paper.orders || [];
      if (!orders.length) ordersEl.innerHTML = emptyRow(8, 'No paper orders yet.');
      else ordersEl.innerHTML = '<table class="data-table"><thead><tr><th>When</th><th>Symbol</th><th>Side</th><th>Status</th><th class="num">Qty</th><th class="num">Fill</th><th class="num">Notional</th><th>Reason</th></tr></thead><tbody>' +
        orders.map((o) => '<tr><td class="nowrap">' + esc(fmtTs(o.ts)) + '</td><td><strong>' + esc(o.symbol) + '</strong></td><td>' + sideBadge(o.side) + '</td><td>' + statusBadge(o.status) + '</td><td class="num">' + esc(fmtQty(o.quantity)) + '</td><td class="num">' + esc(fmtPrice(o.fill_price)) + '</td><td class="num">' + esc(fmtMoney(o.notional)) + '</td><td class="wrap">' + esc(o.reason || '—') + '</td></tr>').join('') +
        '</tbody></table>';
    }

    const tradesEl = $('#pf-trades');
    if (tradesEl) {
      const trades = paper.trades || [];
      if (!trades.length) tradesEl.innerHTML = emptyRow(8, 'No closed paper trades yet.');
      else tradesEl.innerHTML = '<table class="data-table"><thead><tr><th>Exit</th><th>Symbol</th><th class="num">Qty</th><th class="num">Entry</th><th class="num">Exit price</th><th class="num">PnL</th><th class="num">Return</th><th>Exit reason</th></tr></thead><tbody>' +
        trades.map((t) => '<tr><td class="nowrap">' + esc(fmtTs(t.exit_ts)) + '</td><td><strong>' + esc(t.symbol) + '</strong></td><td class="num">' + esc(fmtQty(t.quantity)) + '</td><td class="num">' + esc(fmtPrice(t.entry_price)) + '</td><td class="num">' + esc(fmtPrice(t.exit_price)) + '</td><td class="num ' + (num(t.pnl) > 0 ? 'pos' : num(t.pnl) < 0 ? 'neg' : '') + '">' + esc(fmtMoney(t.pnl, 2, true)) + '</td><td class="num ' + (num(t.return_pct) > 0 ? 'pos' : num(t.return_pct) < 0 ? 'neg' : '') + '">' + esc(fmtPct(t.return_pct, 2, true)) + '</td><td class="wrap">' + esc(t.exit_reason || '—') + '</td></tr>').join('') +
        '</tbody></table>';
    }

    const tkCards = $('#pf-ticket-cards');
    if (tkCards) {
      if (tk.exists) {
        tkCards.innerHTML = [
          kpiCard('Ticket equity', fmtMoney(tk.equity), 'Cash + positions at public marks'),
          kpiCard('Ticket cash', fmtMoney(tk.cash), 'Starting ' + fmtMoney(tk.starting_cash)),
          kpiCard('Ticket exposure', fmtPct(tk.exposure, 1, false), fmtMoney(tk.positions_value) + ' at public marks'),
          kpiCard('Realized PnL', fmtMoney(tc.realized_pnl, 2, true), 'Closed ticket lots', num(tc.realized_pnl) > 0 ? 'pos' : num(tc.realized_pnl) < 0 ? 'neg' : ''),
          kpiCard('Unrealized PnL', fmtMoney(tc.unrealized_pnl, 2, true), 'Positions at public marks minus cost', num(tc.unrealized_pnl) > 0 ? 'pos' : num(tc.unrealized_pnl) < 0 ? 'neg' : ''),
          kpiCard('Open orders', String(tk.open_orders || 0), 'Resting limits can be cancelled'),
        ].join('');
      } else {
        tkCards.innerHTML = '<div class="card empty" style="grid-column:1/-1">Ticket account is not initialized yet.</div>';
      }
    }

    const tkPos = $('#pf-ticket-positions');
    if (tkPos) {
      const positions = tk.positions || [];
      if (!positions.length) tkPos.innerHTML = emptyRow(9, 'No ticket positions. Use the paper order ticket to simulate a trade.');
      else tkPos.innerHTML = '<table class="data-table"><thead><tr><th>Symbol</th><th>Class</th><th class="num">Qty</th><th class="num">Avg entry</th><th class="num">Mark</th><th class="num">Cost basis</th><th class="num">Market value</th><th class="num">Unrealized</th><th>Action</th></tr></thead><tbody>' +
        positions.map((p) => {
          const upl = num(p.unrealized_pnl);
          const costTag = (p.mark_source && p.mark_source !== 'cost_basis') ? '' : ' <span class="chip chip-muted">cost</span>';
          return '<tr><td><strong>' + esc(p.symbol) + '</strong></td><td>' + esc(assetClassLabel(p.asset_class)) + '</td><td class="num">' + esc(fmtQty(p.quantity)) + '</td><td class="num">' + esc(fmtPrice(p.avg_entry_price)) + '</td><td class="num">' + esc(fmtPrice(p.market_price)) + costTag + '</td><td class="num">' + esc(fmtMoney((num(p.quantity) || 0) * (num(p.avg_entry_price) || 0))) + '</td><td class="num">' + esc(fmtMoney(p.market_value)) + '</td><td class="num ' + (upl > 0 ? 'pos' : upl < 0 ? 'neg' : '') + '">' + esc(fmtMoney(p.unrealized_pnl, 2, true)) + '</td><td class="ticket-action-cell"><button class="btn btn-ghost btn-sm" type="button" data-ticket-close="' + esc(p.symbol) + '">Close</button></td></tr>';
        }).join('') +
        '</tbody></table>';
    }

    const tkOrders = $('#pf-ticket-orders');
    if (tkOrders) {
      const orders = tk.orders || [];
      if (!orders.length) tkOrders.innerHTML = emptyRow(12, 'No ticket orders yet.');
      else tkOrders.innerHTML = '<table class="data-table"><thead><tr><th>When</th><th>Symbol</th><th>Side</th><th>Type</th><th>Status</th><th class="num">Qty</th><th class="num">Limit</th><th class="num">Fill</th><th class="num">Notional</th><th class="num">Fee</th><th class="num">Realized PnL</th><th>Action</th></tr></thead><tbody>' +
        orders.map((o) => '<tr><td class="nowrap">' + esc(fmtTs(o.ts)) + '</td><td><strong>' + esc(o.symbol) + '</strong></td><td>' + sideBadge(o.side) + '</td><td>' + esc(String(o.order_type || '').toUpperCase()) + '</td><td>' + statusBadge(o.status) + '</td><td class="num">' + esc(fmtQty(o.quantity)) + '</td><td class="num">' + (o.limit_price === null || o.limit_price === undefined ? '—' : esc(fmtPrice(o.limit_price))) + '</td><td class="num">' + (o.fill_price === null || o.fill_price === undefined ? '—' : esc(fmtPrice(o.fill_price))) + '</td><td class="num">' + esc(fmtMoney(o.notional)) + '</td><td class="num">' + esc(fmtMoney(o.fee, 4)) + '</td><td class="num ' + (num(o.realized_pnl) > 0 ? 'pos' : num(o.realized_pnl) < 0 ? 'neg' : '') + '">' + esc(fmtMoney(o.realized_pnl, 2, true)) + '</td><td class="ticket-action-cell">' + (o.status === 'open' ? '<button class="btn btn-ghost btn-sm" type="button" data-ticket-cancel="' + esc(o.order_id) + '">Cancel</button>' : '—') + '</td></tr>').join('') +
        '</tbody></table>';
    }

    const protEl = $('#pf-ticket-protections');
    if (protEl) {
      const prot = tk.protections || {};
      const chips = [];
      if (prot.buy_blocked) {
        chips.push('<span class="chip chip-red">NEW BUYS PAUSED: ' + esc(prot.block_reason || 'ticket protection active') + '</span>');
      }
      Object.values(prot.symbols || {}).forEach((p) => {
        if (p && p.cooldown_until && Number(p.cooldown_until) > Date.now()) {
          chips.push('<span class="chip chip-paper">' + esc(p.symbol) + ' cooldown until ' + esc(fmtTs(p.cooldown_until)) + '</span>');
        }
      });
      if (prot.enabled === false) {
        chips.push('<span class="chip chip-muted">Protections OFF (server setting)</span>');
      } else {
        const rules = [];
        if (Number(prot.cooldown_minutes) > 0) rules.push(esc(prot.cooldown_minutes) + '-min cooldown after a losing close');
        if (Number(prot.max_losing_closes_per_day) > 0) rules.push('pause after ' + esc(prot.max_losing_closes_per_day) + ' losing closes');
        if (Number(prot.daily_loss_limit_pct) > 0) {
          rules.push('or -' + esc(Math.round(Number(prot.daily_loss_limit_pct) * 100)) + '% day (limit ' + esc(fmtMoney(prot.daily_loss_limit_usd)) + ')');
        }
        chips.push('<span class="chip chip-muted">' + (rules.length ? 'Protections: ' + rules.join(' · ') : 'Protections ON (all guards at zero)') + '</span>');
      }
      protEl.innerHTML = '<div class="chips">' + chips.join('') + '</div>';
    }

    const eventsEl = $('#pf-ticket-events');
    if (eventsEl) {
      const events = tk.events || [];
      if (!events.length) {
        eventsEl.innerHTML = emptyRow(5, 'No ticket events yet.');
      } else {
        eventsEl.innerHTML = '<table class="data-table"><thead><tr><th>When</th><th>Symbol</th><th>Event</th><th>Order</th><th>Detail</th></tr></thead><tbody>' +
          events.slice(0, 12).map((e) => {
            const det = e.detail || {};
            const parts = [];
            if (det.side) parts.push(String(det.side).toUpperCase());
            if (det.fill_price !== undefined && det.fill_price !== null) parts.push('fill ' + fmtPrice(det.fill_price));
            if (det.limit_price !== undefined && det.limit_price !== null) parts.push('limit ' + fmtPrice(det.limit_price));
            if (det.realized_pnl !== undefined && det.realized_pnl !== null && num(det.realized_pnl) !== 0) parts.push('PnL ' + fmtMoney(det.realized_pnl, 2, true));
            if (det.reason) parts.push(String(det.reason));
            if (det.by) parts.push('by ' + String(det.by));
            const badgeCls = e.event_type === 'filled' ? 'badge-ok' : e.event_type === 'cancelled' ? 'badge-warn' : 'badge-info';
            return '<tr><td class="nowrap">' + esc(fmtTs(e.ts)) + '</td><td><strong>' + esc(e.symbol || '—') + '</strong></td><td><span class="badge ' + badgeCls + '">' + esc(String(e.event_type || '').toUpperCase()) + '</span></td><td class="contract-cell" title="' + esc(e.order_id || '') + '">' + esc(e.order_id || '—') + '</td><td class="wrap">' + esc(parts.join(' · ') || '—') + '</td></tr>';
          }).join('') + '</tbody></table>';
      }
    }
  }

  // ================================================================ order ticket
  function syncTicketType() {
    const typeEl = $('#ticket-type');
    if (!typeEl) return;
    const type = typeEl.value;
    const limit = $('#ticket-limit');
    if (limit) {
      limit.disabled = type !== 'limit';
      if (type !== 'limit') limit.value = '';
    }
    const help = $('#ticket-help');
    if (help) {
      help.textContent = type === 'limit'
        ? 'A marketable limit fills at the public top of book (capped at your limit) plus costs. A resting limit is recorded open and fills when Sync open orders or the paper loop sees a quote through your limit.'
        : 'Market orders fill at the public ask (buy) or bid (sell) plus the configured cost model.';
    }
  }

  function clearTicketPreview() {
    state.ticketPreview = null;
    const box = $('#ticket-preview');
    if (box) box.innerHTML = '';
    const btn = $('#ticket-submit-btn');
    if (btn) { btn.disabled = true; btn.textContent = 'Submit simulated order'; }
  }

  function ticketPayload() {
    const asset = $('#ticket-asset').value;
    const side = $('#ticket-side').value;
    const symbol = $('#ticket-symbol').value.trim();
    const orderType = $('#ticket-type').value;
    const qtyRaw = $('#ticket-qty').value.trim();
    const notionalRaw = $('#ticket-notional').value.trim();
    const limitRaw = $('#ticket-limit').value.trim();
    const body = { asset_class: asset, side: side, symbol: symbol, order_type: orderType };
    if (qtyRaw !== '') body.quantity = Number(qtyRaw);
    if (notionalRaw !== '') body.notional = Number(notionalRaw);
    if (orderType === 'limit' && limitRaw !== '') body.limit_price = Number(limitRaw);
    return body;
  }

  function renderTicketPreview(p) {
    const box = $('#ticket-preview');
    if (!box) return;
    const ok = !!p.ok;
    const fillBadge = p.status === 'would_fill'
      ? '<span class="badge badge-ok">WOULD FILL</span>'
      : '<span class="badge badge-warn">WOULD REST</span>';
    const quote = p.quote || {};
    const kvs = [
      ['Reference', fmtPrice(quote.price)],
      ['Bid / ask', fmtPrice(quote.bid) + ' / ' + fmtPrice(quote.ask)],
      [p.status === 'would_fill' ? 'Fill estimate' : 'Resting price', p.status === 'would_fill' ? fmtPrice(p.fill_price) : fmtPrice(p.limit_price)],
      ['Fee', fmtMoney(p.fee, 4)],
      ['Notional', fmtMoney(p.notional)],
      ['Cash after', fmtMoney(p.cash_after)],
      ['Position after', fmtQty(p.position_after)],
    ];
    const checks = (p.checks || []).map((c) => '<li class="' + (c.passed ? 'pass' : 'fail') + '"><span>' + esc(c.detail || c.name) + '</span></li>').join('');
    box.innerHTML = '<div class="preview-box ' + (ok ? 'ok' : 'bad') + '">' +
      '<div class="preview-head"><strong>' + esc(p.symbol) + ' · ' + esc(String(p.side || '').toUpperCase()) + ' ' + esc(fmtQty(p.quantity)) + ' · ' + esc(String(p.order_type || '').toUpperCase()) + '</strong>' +
      '<span>' + fillBadge + (ok ? '' : ' <span class="badge badge-error">BLOCKED</span>') + '</span></div>' +
      (p.reason ? '<div class="neg">' + esc(p.reason) + '</div>' : '') +
      '<div class="preview-grid">' + kvs.map((kv) => '<div class="preview-kv"><span class="l">' + esc(kv[0]) + '</span><span class="v">' + esc(kv[1]) + '</span></div>').join('') + '</div>' +
      (checks ? '<ul class="check-list">' + checks + '</ul>' : '') +
      '<div class="fine-print">Quote source ' + esc(quote.source || 'public') + (quote.delayed ? ' (delayed)' : '') + (quote.spread_available === false ? ' · spread unavailable, using last price' : '') + ' · ' + esc(p.cost_model || '') + ' · paper ledger only</div>' +
      '</div>';
    const btn = $('#ticket-submit-btn');
    if (btn) {
      btn.disabled = !ok;
      btn.textContent = p.status === 'would_rest' ? 'Record open limit order' : 'Submit simulated order';
    }
  }

  async function previewTicket() {
    const btn = $('#ticket-preview-btn');
    clearTicketPreview();
    await withBusy(btn, 'Checking…', async () => {
      try {
        const p = await api('/api/terminal/ticket/preview', { method: 'POST', body: ticketPayload() });
        state.ticketPreview = p;
        renderTicketPreview(p);
      } catch (err) {
        state.ticketPreview = null;
        const box = $('#ticket-preview');
        if (box) box.innerHTML = '<div class="preview-box bad"><div class="preview-head"><strong>Order preview failed</strong><span class="badge badge-error">ERROR</span></div><div>' + esc(err.message) + '</div></div>';
        toast(err.message, 'err');
      }
    });
  }

  async function submitTicket() {
    if (!state.ticketPreview || !state.ticketPreview.ok) { toast('Preview the order first.', 'err'); return; }
    const btn = $('#ticket-submit-btn');
    await withBusy(btn, 'Submitting…', async () => {
      try {
        const res = await api('/api/terminal/ticket/order', { method: 'POST', body: ticketPayload() });
        toast(res.message || 'Simulated order processed.', 'ok');
        clearTicketPreview();
        const q = $('#ticket-qty'); if (q) q.value = '';
        const n = $('#ticket-notional'); if (n) n.value = '';
        await loadPortfolio();
        TP.reloadSummary().catch(() => {});
      } catch (err) {
        toast(err.message, 'err');
        state.ticketPreview = null;
        const box = $('#ticket-preview');
        if (box) box.innerHTML = '<div class="preview-box bad"><div class="preview-head"><strong>Order rejected</strong><span class="badge badge-error">REJECTED</span></div><div>' + esc(err.message) + '</div></div>';
      }
    });
    if (!state.ticketPreview) {
      const submitBtn = $('#ticket-submit-btn');
      if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = 'Submit simulated order'; }
    }
  }

  function prefillTicket(opts) {
    const cls = opts.asset_class === 'crypto' ? 'crypto' : opts.asset_class === 'etf' ? 'etf' : 'stock';
    const setVal = (sel, value) => { const el = $(sel); if (el) el.value = value; };
    setVal('#ticket-asset', cls);
    setVal('#ticket-symbol', opts.symbol || '');
    setVal('#ticket-side', opts.side === 'sell' || opts.side === 'short' || opts.side === 'SHORT' ? 'sell' : 'buy');
    setVal('#ticket-type', 'market');
    const limit = $('#ticket-limit');
    if (limit) limit.value = '';
    setVal('#ticket-notional', '');
    const qty = num(opts.quantity);
    setVal('#ticket-qty', qty !== null && qty > 0 ? String(Number(qty.toPrecision(6))) : '');
    syncTicketType();
    clearTicketPreview();
    showView('portfolio');
    toast('Ticket prefilled: ' + opts.symbol + ' (' + cls + '). Preview before submitting.', 'ok');
  }

  async function paperCycleFromPortfolio(btn) {
    await withBusy(btn, 'Running paper cycle…', async () => {
      try {
        const res = await api('/api/terminal/paper/cycle', { method: 'POST', body: {} });
        const fills = (res.fills || []).length;
        toast('Paper cycle ' + (res.status || 'done') + ': ' + fills + ' fill(s), equity ' + fmtMoney(res.equity) + (res.halted ? ' · HALTED' : ''), res.halted ? '' : 'ok');
        await loadPortfolio();
        TP.reloadSummary().catch(() => {});
      } catch (err) { toast(err.message, 'err'); }
    });
  }

  function csvCell(value) {
    if (value === null || value === undefined) return '';
    const text = String(value);
    return /[",\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
  }

  function exportTicketOrdersCsv() {
    const tk = (state.portfolio && state.portfolio.ticket) || {};
    const orders = tk.orders || [];
    if (!orders.length) { toast('No ticket orders to export.', 'err'); return; }
    const cols = ['order_id', 'ts', 'symbol', 'asset_class', 'side', 'order_type', 'quantity', 'limit_price', 'status', 'fill_price', 'fee', 'slippage_cost', 'notional', 'realized_pnl', 'mode', 'broker'];
    const lines = [cols.join(',')].concat(orders.map((o) => cols.map((c) => {
      if (c === 'ts') return csvCell(o.ts ? new Date(Number(o.ts)).toISOString() : '');
      return csvCell(o[c]);
    }).join(',')));
    const blob = new Blob([lines.join('\n') + '\n'], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    const stamp = new Date().toISOString().slice(0, 10).replace(/-/g, '');
    a.href = url;
    a.download = 'traderpro-ticket-orders-' + stamp + '.csv';
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast('Exported ' + orders.length + ' ticket order(s) to CSV.', 'ok');
  }

  function bindPortfolioEvents() {
    const syncBtn = $('#pf-ticket-sync-btn');
    if (syncBtn) syncBtn.addEventListener('click', async () => {
      await withBusy(syncBtn, 'Syncing…', async () => {
        try {
          const res = await api('/api/terminal/ticket/sync', { method: 'POST', body: {} });
          const note = $('#pf-ticket-sync-note');
          if (note) note.textContent = res.message || '';
          toast(res.message || 'Order sync complete.', 'ok');
          await loadPortfolio();
          TP.reloadSummary().catch(() => {});
        } catch (err) { toast(err.message, 'err'); }
      });
    });
    const exportBtn = $('#pf-ticket-export-btn');
    if (exportBtn) exportBtn.addEventListener('click', exportTicketOrdersCsv);
    const cycleBtn = $('#pf-paper-cycle-btn');
    if (cycleBtn) cycleBtn.addEventListener('click', () => paperCycleFromPortfolio(cycleBtn));
    const form = $('#ticket-form');
    if (form) {
      form.addEventListener('submit', (event) => { event.preventDefault(); previewTicket(); });
      form.addEventListener('input', (event) => {
        const t = event.target;
        if (t && (t.id === 'ticket-qty' || t.id === 'ticket-notional' || t.id === 'ticket-limit' || t.id === 'ticket-symbol')) clearTicketPreview();
      });
      form.addEventListener('change', (event) => {
        const t = event.target;
        if (!t) return;
        if (t.id === 'ticket-type') syncTicketType();
        if (['ticket-asset', 'ticket-side', 'ticket-type'].includes(t.id)) clearTicketPreview();
      });
    }
    const typeEl = $('#ticket-type');
    if (typeEl) syncTicketType();
    const previewBtn = $('#ticket-preview-btn');
    if (previewBtn) previewBtn.addEventListener('click', previewTicket);
    const submitBtn = $('#ticket-submit-btn');
    if (submitBtn) submitBtn.addEventListener('click', submitTicket);
    const resetBtn = $('#ticket-reset-btn');
    if (resetBtn) resetBtn.addEventListener('click', () => {
      if (form) form.reset();
      syncTicketType();
      clearTicketPreview();
    });
    const tkPosEl = $('#pf-ticket-positions');
    if (tkPosEl) tkPosEl.addEventListener('click', async (event) => {
      const btn = event.target.closest('[data-ticket-close]');
      if (!btn) return;
      const symbol = btn.dataset.ticketClose;
      if (!window.confirm('Close the paper ticket position in ' + symbol + ' at market? This is a simulated order only.')) return;
      await withBusy(btn, 'Closing…', async () => {
        try {
          const res = await api('/api/terminal/ticket/close', { method: 'POST', body: { symbol: symbol } });
          toast(res.message || ('Closed ' + symbol + '.'), 'ok');
          clearTicketPreview();
          await loadPortfolio();
          TP.reloadSummary().catch(() => {});
        } catch (err) { toast(err.message, 'err'); }
      });
    });
    const tkOrdersEl = $('#pf-ticket-orders');
    if (tkOrdersEl) tkOrdersEl.addEventListener('click', async (event) => {
      const btn = event.target.closest('[data-ticket-cancel]');
      if (!btn) return;
      const orderId = btn.dataset.ticketCancel;
      await withBusy(btn, 'Cancelling…', async () => {
        try {
          const res = await api('/api/terminal/ticket/cancel', { method: 'POST', body: { order_id: orderId } });
          toast(res.message || 'Order cancelled.', 'ok');
          await loadPortfolio();
          TP.reloadSummary().catch(() => {});
        } catch (err) { toast(err.message, 'err'); }
      });
    });
  }

  TP.loadPortfolio = loadPortfolio;
  TP.renderPortfolio = renderPortfolio;
  TP.prefillTicket = prefillTicket;
  TP.bindPortfolioEvents = bindPortfolioEvents;
})();
