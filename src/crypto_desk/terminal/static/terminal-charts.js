/* TraderPro Terminal: canvas charts (equity curve and candlesticks). */
(() => {
  'use strict';
  const TP = window.TP;
  const { num, fmtPrice, fmtCompact, fmtDate } = TP;

  function fitCanvas(canvas) {
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(280, Math.round(rect.width || 600));
    const h = Math.max(120, Math.round(rect.height || parseFloat(canvas.style.height) || 200));
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    return { ctx, w, h };
  }

  function drawEmpty(canvas, text) {
    if (!canvas) return;
    const { ctx, w, h } = fitCanvas(canvas);
    ctx.fillStyle = '#5f718a';
    ctx.font = '12px ui-monospace, "Cascadia Mono", Consolas, monospace';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(String(text || 'No chart data'), w / 2, h / 2);
  }

  const MONO = '10px ui-monospace, "Cascadia Mono", Consolas, monospace';

  function drawLineChart(canvas, points, color) {
    if (!canvas) return;
    const lineColor = color || '#38bdf8';
    const vals = (points || [])
      .map((p) => (p && typeof p === 'object' ? num(p.equity !== undefined ? p.equity : p.value) : num(p)))
      .filter((v) => v !== null);
    if (!vals.length) { drawEmpty(canvas, 'No equity snapshots yet'); return; }
    const { ctx, w, h } = fitCanvas(canvas);
    const padL = 8, padR = 64, padT = 12, padB = 20;
    const plotW = w - padL - padR;
    const plotH = h - padT - padB;
    const min = Math.min.apply(null, vals);
    const max = Math.max.apply(null, vals);
    const span = (max - min) || Math.max(1, Math.abs(max) * 0.01);
    const lo = min - span * 0.08;
    const hi = max + span * 0.08;
    const x = (i) => padL + (vals.length === 1 ? plotW / 2 : plotW * i / (vals.length - 1));
    const y = (v) => padT + plotH * (1 - (v - lo) / (hi - lo));

    ctx.strokeStyle = 'rgba(148, 163, 184, 0.10)';
    ctx.lineWidth = 1;
    for (let k = 0; k <= 3; k++) {
      const yy = padT + plotH * k / 3;
      ctx.beginPath();
      ctx.moveTo(padL, yy);
      ctx.lineTo(padL + plotW, yy);
      ctx.stroke();
    }

    const grad = ctx.createLinearGradient(0, padT, 0, padT + plotH);
    grad.addColorStop(0, 'rgba(56, 189, 248, 0.26)');
    grad.addColorStop(1, 'rgba(56, 189, 248, 0)');
    ctx.beginPath();
    ctx.moveTo(x(0), y(vals[0]));
    for (let i = 1; i < vals.length; i++) ctx.lineTo(x(i), y(vals[i]));
    ctx.lineTo(x(vals.length - 1), padT + plotH);
    ctx.lineTo(x(0), padT + plotH);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    ctx.beginPath();
    for (let i = 0; i < vals.length; i++) {
      if (i === 0) ctx.moveTo(x(i), y(vals[i]));
      else ctx.lineTo(x(i), y(vals[i]));
    }
    ctx.strokeStyle = lineColor;
    ctx.lineWidth = 1.8;
    ctx.lineJoin = 'round';
    ctx.stroke();

    const lx = x(vals.length - 1), ly = y(vals[vals.length - 1]);
    ctx.beginPath();
    ctx.arc(lx, ly, 2.8, 0, Math.PI * 2);
    ctx.fillStyle = lineColor;
    ctx.fill();

    ctx.font = MONO;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.fillStyle = '#8b9db6';
    ctx.fillText(TP.fmtMoneyCompact(max), padL + plotW + 6, padT + 4);
    ctx.fillText(TP.fmtMoneyCompact(min), padL + plotW + 6, padT + plotH - 4);
    ctx.fillStyle = '#5f718a';
    ctx.textBaseline = 'alphabetic';
    ctx.fillText(vals.length + ' snapshot' + (vals.length === 1 ? '' : 's'), padL, h - 5);
  }

  function drawCandles(canvas, chart) {
    if (!canvas) return;
    const bars = (chart && chart.bars) || [];
    if (!bars.length) { drawEmpty(canvas, 'No chart data'); return; }
    const { ctx, w, h } = fitCanvas(canvas);
    const padL = 6, padR = 64, padT = 10, padB = 22;
    const plotW = w - padL - padR;
    const volH = Math.max(28, Math.round((h - padT - padB) * 0.16));
    const priceH = Math.max(60, h - padT - padB - volH - 6);
    const volTop = padT + priceH + 6;

    const lows = bars.map((b) => b.low);
    const highs = bars.map((b) => b.high);
    let lo = Math.min.apply(null, lows);
    let hi = Math.max.apply(null, highs);
    const span = (hi - lo) || Math.max(1e-9, Math.abs(hi) * 0.01);
    lo -= span * 0.06;
    hi += span * 0.06;
    const y = (v) => padT + priceH * (1 - (v - lo) / (hi - lo));
    const step = plotW / bars.length;
    const bw = Math.max(1, Math.min(9, step * 0.62));
    const xc = (i) => padL + step * (i + 0.5);

    ctx.font = MONO;
    ctx.textBaseline = 'middle';
    for (let k = 0; k <= 4; k++) {
      const yy = padT + priceH * k / 4;
      const price = hi - (hi - lo) * k / 4;
      ctx.strokeStyle = 'rgba(148, 163, 184, 0.09)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padL, yy);
      ctx.lineTo(padL + plotW, yy);
      ctx.stroke();
      ctx.fillStyle = '#8b9db6';
      ctx.textAlign = 'left';
      ctx.fillText(fmtPrice(price), padL + plotW + 6, yy);
    }

    const vmax = Math.max.apply(null, bars.map((b) => num(b.volume) || 0)) || 1;
    for (let i = 0; i < bars.length; i++) {
      const b = bars[i];
      const up = b.close >= b.open;
      const xx = xc(i);
      const col = up ? '#34d399' : '#fb7185';
      ctx.strokeStyle = col;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(xx, y(b.high));
      ctx.lineTo(xx, y(b.low));
      ctx.stroke();
      const yo = y(b.open), yc = y(b.close);
      ctx.fillStyle = up ? 'rgba(52, 211, 153, 0.88)' : 'rgba(251, 113, 133, 0.88)';
      ctx.fillRect(xx - bw / 2, Math.min(yo, yc), bw, Math.max(1, Math.abs(yc - yo)));
      const vh = (h - padB - volTop) * ((num(b.volume) || 0) / vmax);
      ctx.fillStyle = up ? 'rgba(52, 211, 153, 0.32)' : 'rgba(251, 113, 133, 0.32)';
      ctx.fillRect(xx - bw / 2, h - padB - Math.max(1, vh), bw, Math.max(1, vh));
    }

    const drawSeries = (series, color) => {
      if (!Array.isArray(series) || !series.length) return;
      ctx.beginPath();
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.25;
      let started = false;
      const n = Math.min(bars.length, series.length);
      for (let i = 0; i < n; i++) {
        const v = num(series[i]);
        if (v === null) { started = false; continue; }
        const xx = xc(i), yy = y(v);
        if (!started) { ctx.moveTo(xx, yy); started = true; }
        else ctx.lineTo(xx, yy);
      }
      ctx.stroke();
    };
    drawSeries(chart.sma20, '#38bdf8');
    drawSeries(chart.sma50, '#fbbf24');

    ctx.fillStyle = '#5f718a';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'alphabetic';
    const n = bars.length;
    const ticks = Math.min(5, n);
    const tf = chart.timeframe;
    for (let t = 0; t < ticks; t++) {
      const idx = ticks === 1 ? 0 : Math.round((n - 1) * t / (ticks - 1));
      const xx = xc(idx);
      if (xx < padL + 18 || xx > padL + plotW - 18) continue;
      const label = (tf === '1d' || tf === '4h')
        ? fmtDate(bars[idx].ts).slice(5)
        : TP.fmtShortTs(bars[idx].ts).slice(6);
      ctx.fillText(label, xx, h - 6);
    }
  }

  TP.drawEmpty = drawEmpty;
  TP.drawLineChart = drawLineChart;
  TP.drawCandles = drawCandles;
})();
