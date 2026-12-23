#!/usr/bin/env node
/**
 * Small deterministic browser check for TraderPro Terminal UI flows:
 *   1. Options expiry picker
 *   2. Automation new-rule form layout (including paper-order fields)
 *   3. Admin token wrong/reject then real-token/write flow
 *   4. Any-ticker search, arbitrary options underlying, OCC option routing
 *   5. Ticket topline equity/cash/exposure, close position, cancel open order
 *
 * Uses only Node built-ins, headless Chrome/Edge DevTools Protocol, and a local Python
 * server backed by tests/terminal_fakes.py. No network calls and no npm install needed.
 */

import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const IS_WIN = process.platform === 'win32';
const CHROME_CANDIDATES = [
  process.env.CHROME_PATH,
  IS_WIN && 'C:/Program Files/Google/Chrome/Application/chrome.exe',
  IS_WIN && 'C:/Program Files (x86)/Google/Chrome/Application/chrome.exe',
  IS_WIN && 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  IS_WIN && 'C:/Program Files/Microsoft/Edge/Application/msedge.exe',
  !IS_WIN && '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  !IS_WIN && '/usr/bin/google-chrome',
  !IS_WIN && '/usr/bin/chromium',
  !IS_WIN && '/usr/bin/chromium-browser',
].filter(Boolean);

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function findChrome() {
  for (const candidate of CHROME_CANDIDATES) {
    if (candidate && fs.existsSync(candidate)) return candidate;
  }
  throw new Error('No Chrome or Edge binary found. Set CHROME_PATH to a Chromium-based browser.');
}

function findPython() {
  const venv = IS_WIN ? path.join(ROOT, '.venv', 'Scripts', 'python.exe') : path.join(ROOT, '.venv', 'bin', 'python');
  if (fs.existsSync(venv)) return venv;
  return IS_WIN ? 'python' : 'python3';
}

function killTree(child) {
  if (!child || !child.pid) return;
  if (IS_WIN) {
    try {
      spawnSync('taskkill', ['/pid', String(child.pid), '/T', '/F'], { stdio: 'ignore', timeout: 5000 });
    } catch { /* ignore */ }
  } else {
    try { child.kill('SIGKILL'); } catch { /* ignore */ }
  }
}

function removeDir(dir) {
  for (let i = 0; i < 8; i += 1) {
    try {
      fs.rmSync(dir, { recursive: true, force: true, maxRetries: 3, retryDelay: 150 });
      if (!fs.existsSync(dir)) return;
    } catch { /* retry */ }
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 150);
  }
}

class CDP {
  constructor(wsUrl) {
    this.wsUrl = wsUrl;
    this.nextId = 1;
    this.pending = new Map();
    this.ws = null;
  }

  async connect() {
    await new Promise((resolve, reject) => {
      const ws = new WebSocket(this.wsUrl);
      this.ws = ws;
      const timer = setTimeout(() => reject(new Error('CDP WebSocket connect timed out')), 10000);
      ws.addEventListener('open', () => {
        clearTimeout(timer);
        resolve();
      });
      ws.addEventListener('error', () => {
        clearTimeout(timer);
        reject(new Error('CDP WebSocket connection failed'));
      });
      ws.addEventListener('message', (event) => {
        let msg;
        try { msg = JSON.parse(String(event.data)); } catch { return; }
        if (msg.id && this.pending.has(msg.id)) {
          const { resolve: res, reject: rej } = this.pending.get(msg.id);
          this.pending.delete(msg.id);
          if (msg.error) rej(new Error(`${msg.error.message || 'CDP error'} (${msg.error.code || ''})`));
          else res(msg.result || {});
        } else if (this.onEvent) {
          this.onEvent(msg);
        }
      });
    });
  }

  send(method, params = {}, sessionId = null) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP ${method} timed out`));
      }, 20000);
      this.pending.set(id, {
        resolve: (value) => { clearTimeout(timer); resolve(value); },
        reject: (err) => { clearTimeout(timer); reject(err); },
      });
      const payload = { id, method, params };
      if (sessionId) payload.sessionId = sessionId;
      this.ws.send(JSON.stringify(payload));
    });
  }

  close() {
    try { this.ws?.close(); } catch { /* ignore */ }
  }
}

async function startCheckServer(tempRoot, token) {
  const python = findPython();
  const serverScript = path.join(ROOT, 'scripts', 'browser_check_server.py');
  const child = spawn(python, [serverScript], {
    cwd: ROOT,
    env: {
      ...process.env,
      BROWSER_CHECK_TMP: path.join(tempRoot, 'server'),
      BROWSER_CHECK_TOKEN: token,
      PYTHONUNBUFFERED: '1',
      PYTHONDONTWRITEBYTECODE: '1',
    },
    stdio: ['pipe', 'pipe', 'pipe'],
    windowsHide: true,
  });
  let stderr = '';
  child.stderr.on('data', (chunk) => { stderr += String(chunk); });
  const info = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      reject(new Error(`Check server did not start in time. stderr: ${stderr.slice(-1200)}`));
    }, 25000);
    let buffer = '';
    child.stdout.on('data', (chunk) => {
      buffer += String(chunk);
      const lines = buffer.split(/\r?\n/);
      buffer = lines.pop() ?? '';
      for (const line of lines) {
        if (!line.trim()) continue;
        try {
          const parsed = JSON.parse(line);
          if (parsed && parsed.url) {
            clearTimeout(timer);
            resolve(parsed);
            return;
          }
        } catch { /* keep waiting */ }
      }
    });
    child.once('exit', (code) => {
      clearTimeout(timer);
      reject(new Error(`Check server exited early (code ${code}). stderr: ${stderr.slice(-1200)}`));
    });
  });
  child.removeAllListeners('exit');
  return { child, url: info.url, token: info.token || token };
}

async function launchChrome(tempRoot) {
  const chrome = findChrome();
  const profileDir = path.join(tempRoot, 'chrome-profile');
  fs.mkdirSync(profileDir, { recursive: true });
  const child = spawn(chrome, [
    '--headless=new',
    '--remote-debugging-port=0',
    `--user-data-dir=${profileDir}`,
    '--remote-allow-origins=*',
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-gpu',
    '--disable-extensions',
    '--disable-background-networking',
    '--disable-sync',
    '--disable-dev-shm-usage',
    '--window-size=1440,1000',
    'about:blank',
  ], {
    cwd: ROOT,
    stdio: 'ignore',
    windowsHide: true,
  });
  const portFile = path.join(profileDir, 'DevToolsActivePort');
  const deadline = Date.now() + 20000;
  while (Date.now() < deadline) {
    if (fs.existsSync(portFile)) {
      const lines = fs.readFileSync(portFile, 'utf8').split(/\r?\n/).filter(Boolean);
      if (lines.length >= 2) {
        const port = Number(lines[0]);
        if (Number.isFinite(port) && port > 0) {
          return { child, port, profileDir };
        }
      }
    }
    await sleep(100);
  }
  throw new Error('Headless browser did not expose a DevTools port.');
}

async function runChecks(cdp, sessionId, baseUrl, token) {
  const exceptions = [];
  cdp.onEvent = (msg) => {
    if (msg.method === 'Runtime.exceptionThrown') {
      const details = msg.params?.exceptionDetails || {};
      exceptions.push(details.exception?.description || details.text || 'Uncaught exception');
    }
  };

  const send = (method, params = {}) => cdp.send(method, params, sessionId);

  async function evaluate(expression) {
    const res = await send('Runtime.evaluate', {
      expression,
      awaitPromise: true,
      returnByValue: true,
      userGesture: true,
    });
    if (res.exceptionDetails) {
      const text = res.exceptionDetails.exception?.description || res.exceptionDetails.text || 'JS error';
      throw new Error(`Evaluation failed: ${text}`);
    }
    return res.result ? res.result.value : undefined;
  }

  async function waitFor(label, expression, predicate, timeoutMs = 15000) {
    const deadline = Date.now() + timeoutMs;
    let last;
    let lastErr = null;
    while (Date.now() < deadline) {
      try {
        last = await evaluate(expression);
        if (predicate(last)) return last;
      } catch (err) {
        lastErr = err;
      }
      await sleep(120);
    }
    const suffix = lastErr ? `; last error: ${lastErr.message}` : `; last value: ${JSON.stringify(last)}`;
    throw new Error(`Timed out waiting for ${label}${suffix}`);
  }

  function assert(condition, message) {
    if (!condition) throw new Error(message);
  }

  async function setViewport(width, height = 1000) {
    await send('Emulation.setDeviceMetricsOverride', {
      width,
      height,
      deviceScaleFactor: 1,
      mobile: false,
    });
    await sleep(180);
  }

  await send('Runtime.enable');
  await send('Page.enable');
  await send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false });
  await send('Page.navigate', { url: `${baseUrl}/#options` });
  await waitFor('terminal boot', `(() => !!(window.TP && TP.state && TP.state.summary && document.readyState === 'complete'))()`, (v) => v === true, 20000);

  // ---------------------------------------------------------------- 1. Options expiry picker
  const initial = await waitFor(
    'options expiry picker loaded',
    `(() => {
      const sel = document.querySelector('#options-expiry');
      if (!sel || sel.disabled) return null;
      const dates = Array.from(sel.options).map((o) => o.value).filter((v) => /^\\d{4}-\\d{2}-\\d{2}$/.test(v));
      if (dates.length < 2) return null;
      const d = TP.state.options && TP.state.options.data;
      return {
        dates,
        value: sel.value,
        meta: (document.querySelector('#options-meta') || {}).innerText || '',
        dataDate: d && d.expiration ? TP.fmtDate(d.expiration) : null,
        dte: d ? d.dte : null,
      };
    })()`,
    (v) => v && v.dates.length >= 2 && v.value && v.dataDate,
    20000,
  );
  assert(initial.dates.includes(initial.value), `initial expiry ${initial.value} is not in picker choices ${JSON.stringify(initial.dates)}`);
  const targetDate = initial.dates.find((d) => d !== initial.value);
  assert(Boolean(targetDate), 'no second expiry date available');
  await evaluate(`(() => {
    const sel = document.querySelector('#options-expiry');
    const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set;
    setter.call(sel, ${JSON.stringify(targetDate)});
    sel.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  })()`);
  const selected = await waitFor(
    `expiry change to ${targetDate}`,
    `(() => {
      const sel = document.querySelector('#options-expiry');
      const d = TP.state.options && TP.state.options.data;
      const dates = sel ? Array.from(sel.options).map((o) => o.value).filter((v) => /^\\d{4}-\\d{2}-\\d{2}$/.test(v)) : [];
      return {
        value: sel ? sel.value : null,
        exp: TP.state.options ? TP.state.options.expiration : null,
        dataDate: d && d.expiration ? TP.fmtDate(d.expiration) : null,
        dte: d ? d.dte : null,
        meta: (document.querySelector('#options-meta') || {}).innerText || '',
        rows: document.querySelectorAll('#options-chain tbody tr').length,
        dates,
      };
    })()`,
    (v) => v && v.value === targetDate && v.exp === targetDate && v.dataDate === targetDate && v.rows > 0 && v.dates.length >= 2,
    20000,
  );
  assert(selected.dates.includes(targetDate), 'selected expiry disappeared from picker choices');
  assert(Number(selected.dte) > Number(initial.dte), `DTE did not increase after selecting a later expiry (${initial.dte} -> ${selected.dte})`);
  assert(/Expiry\s+\d{4}-\d{2}-\d{2}/i.test(selected.meta), `options meta did not show selected expiry: ${selected.meta}`);
  console.log(`PASS options expiry picker (${initial.value} DTE ${initial.dte} -> ${targetDate} DTE ${selected.dte}; ${selected.rows} contract rows)`);

  // ---------------------------------------------------------------- 2. Automation form layout
  await setViewport(1440);
  await evaluate(`(() => {
    const nav = document.querySelector('.nav-item[data-view="automation"]');
    if (!nav) throw new Error('Automation nav button missing');
    nav.click();
    return true;
  })()`);
  await waitFor(
    'automation view loaded',
    `(() => {
      return !!(TP.state.view === 'automation' && document.querySelector('#rule-new-btn') && !document.querySelector('#automation-rules .empty'));
    })()`,
    (v) => v === true,
    20000,
  );
  await evaluate(`(() => {
    document.querySelector('#rule-new-btn').click();
    return true;
  })()`);
  await waitFor(
    'new rule form visible',
    `(() => {
      const wrap = document.querySelector('#rule-form-wrap');
      return !!(wrap && !wrap.hidden && document.querySelector('#rule-kind'));
    })()`,
    (v) => v === true,
  );
  await evaluate(`(() => {
    const kind = document.querySelector('#rule-kind');
    const kset = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set;
    kset.call(kind, 'sniper_scan');
    kind.dispatchEvent(new Event('change', { bubbles: true }));
    const check = document.querySelector('#rule-paper-ticket');
    if (!check.checked) {
      check.checked = true;
      check.dispatchEvent(new Event('change', { bubbles: true }));
    }
    return true;
  })()`);
  await waitFor(
    'paper-order fields visible',
    `(() => {
      const fields = document.querySelector('#rule-paper-fields');
      return !!(fields && !fields.hidden && fields.querySelectorAll(':scope > .field').length === 4);
    })()`,
    (v) => v === true,
  );

  const layoutExpression = `(() => {
    const box = (el) => {
      const r = el.getBoundingClientRect();
      return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height };
    };
    const fields = document.querySelector('#rule-paper-fields');
    const formEl = document.querySelector('#rule-form');
    const submitEl = document.querySelector('#rule-form .field-submit');
    if (!fields || !formEl || !submitEl) return { missing: true };
    const fb = box(fields);
    const formB = box(formEl);
    const submitB = box(submitEl);
    const widths = window.innerWidth;
    const children = Array.from(fields.querySelectorAll(':scope > .field')).map((el) => ({
      label: (el.querySelector('label') || {}).innerText || '',
      ...box(el),
    }));
    const outside = children.filter((c) => c.left < fb.left - 1 || c.right > fb.right + 1);
    return {
      viewport: widths,
      overflow: document.documentElement.scrollWidth - widths,
      fieldsHidden: fields.hidden,
      fieldsBox: fb,
      childrenCount: children.length,
      outside,
      children,
      formBox: formB,
      submitBox: submitB,
      submitInsideForm: submitB.left >= formB.left - 1 && submitB.right <= formB.right + 1,
      formInsideViewport: formB.left >= -1 && formB.right <= widths + 1,
    };
  })()`;

  for (const width of [1440, 400]) {
    await setViewport(width);
    const layout = await waitFor(
      `automation layout at ${width}px`,
      layoutExpression,
      (v) => v && v.viewport === width,
      8000,
    );
    assert(!layout.missing, `automation form elements missing at ${width}px`);
    assert(layout.childrenCount === 4, `expected 4 paper fields at ${width}px, got ${layout.childrenCount}`);
    assert(layout.fieldsHidden === false, `paper-order fields hidden at ${width}px`);
    assert(layout.overflow <= 1, `page overflows horizontally by ${layout.overflow}px at ${width}px`);
    assert(layout.outside.length === 0, `paper fields exceed container at ${width}px: ${JSON.stringify(layout.outside)}`);
    assert(layout.submitInsideForm, `submit row exceeds form bounds at ${width}px: submit=${JSON.stringify(layout.submitBox)} form=${JSON.stringify(layout.formBox)}`);
    assert(layout.formInsideViewport, `form extends outside viewport at ${width}px: ${JSON.stringify(layout.formBox)}`);
    assert(layout.fieldsBox.width > 0, `paper fields have zero width at ${width}px`);
    console.log(`PASS automation form layout at ${width}px (no overflow; 4 paper fields contained; submit row inside form)`);
  }

  // ---------------------------------------------------------------- 3. Admin token flow
  await setViewport(1440);
  const beforeToken = await evaluate(`(() => ({
    token: TP.state.token || '',
    modalHidden: document.querySelector('#modal').hidden,
    allowed: !!(TP.state.summary && TP.state.summary.write_access && TP.state.summary.write_access.allowed),
  }))()`);
  assert(beforeToken.token === '', 'browser check expected no saved token at start');
  await evaluate(`(() => { document.querySelector('#token-btn').click(); return true; })()`);
  await waitFor('token modal open', `(() => document.querySelector('#modal').hidden === false)()`, (v) => v === true, 5000);
  await evaluate(`(() => {
    const input = document.querySelector('#token-input');
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    setter.call(input, 'wrong-token-browser-check');
    input.dispatchEvent(new Event('input', { bubbles: true }));
    document.querySelector('#token-save').click();
    return true;
  })()`);
  const rejected = await waitFor(
    'wrong admin token rejection',
    `(() => ({
      modalHidden: document.querySelector('#modal').hidden,
      toast: (document.querySelector('#toast') || {}).innerText || '',
      token: TP.state.token || '',
    }))()`,
    (v) => v && v.modalHidden === false && /admin token was not accepted/i.test(v.toast) && v.token === '',
    10000,
  );
  assert(rejected.modalHidden === false, 'token modal closed after wrong token');
  assert(/admin token was not accepted/i.test(rejected.toast), `wrong token toast missing: ${rejected.toast}`);
  assert(rejected.token === '', 'wrong token stayed in browser state');
  console.log('PASS admin token wrong token rejected and modal stayed open');

  await evaluate(`(() => {
    const input = document.querySelector('#token-input');
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    setter.call(input, ${JSON.stringify(token)});
    input.dispatchEvent(new Event('input', { bubbles: true }));
    document.querySelector('#token-save').click();
    return true;
  })()`);
  const accepted = await waitFor(
    'real admin token accepted',
    `(() => ({
      modalHidden: document.querySelector('#modal').hidden,
      allowed: !!(TP.state.summary && TP.state.summary.write_access && TP.state.summary.write_access.allowed),
      tokenBtn: (document.querySelector('#token-btn') || {}).innerText || '',
      token: TP.state.token || '',
    }))()`,
    (v) => v && v.modalHidden === true && v.allowed === true && /Admin token/i.test(v.tokenBtn),
    10000,
  );
  assert(accepted.modalHidden === true, 'token modal stayed open after valid token');
  assert(accepted.allowed === true, 'write access not allowed after valid token');
  assert(/Admin token/i.test(accepted.tokenBtn), `token button label wrong: ${accepted.tokenBtn}`);

  const beforeScan = await evaluate(`(async () => {
    const nav = document.querySelector('.nav-item[data-view="overview"]');
    nav.click();
    await new Promise((resolve) => setTimeout(resolve, 150));
    const s = TP.state.summary || {};
    return { scans: (s.sniper || {}).n_scans || 0 };
  })()`);
  await waitFor('scan button ready', `(() => { const b = document.querySelector('#ov-scan-btn'); return !!(b && !b.disabled); })()`, (v) => v === true, 10000);
  await evaluate(`(() => { document.querySelector('#ov-scan-btn').click(); return true; })()`);
  const scanResult = await waitFor(
    'scan write result',
    `(() => ({
      toast: (document.querySelector('#toast') || {}).innerText || '',
      allowed: !!(TP.state.summary && TP.state.summary.write_access && TP.state.summary.write_access.allowed),
    }))()`,
    (v) => v && /Scan finished/i.test(v.toast),
    20000,
  );
  assert(/Scan finished/i.test(scanResult.toast), `scan write did not finish: ${scanResult.toast}`);
  assert(scanResult.allowed === true, 'write access was lost after scan write');
  const afterScan = await waitFor(
    'summary scan count refreshed',
    `(async () => {
      await TP.reloadSummary();
      const s = TP.state.summary || {};
      return { scans: (s.sniper || {}).n_scans || 0, allowed: !!(s.write_access || {}).allowed };
    })()`,
    (v) => v && v.allowed === true && v.scans > beforeScan.scans,
    10000,
  );
  assert(afterScan.allowed === true, 'write access not allowed after scan refresh');
  assert(afterScan.scans > beforeScan.scans, `scan count did not increase (${beforeScan.scans} -> ${afterScan.scans})`);
  console.log(`PASS admin token accepted and scan write succeeded (scans ${beforeScan.scans} -> ${afterScan.scans})`);

  // ---------------------------------------------------------------- 4. Arbitrary symbol and option lookup
  await setViewport(1440);
  await evaluate(`(() => { document.querySelector('.nav-item[data-view="markets"]').click(); return true; })()`);
  await waitFor('markets view for search', `(() => TP.state.view === 'markets' && !!document.querySelector('#market-search-btn') && (TP.state.markets.quotes || []).length >= 2)()`, (v) => v === true, 15000);
  await evaluate(`(() => {
    const input = document.querySelector('#market-search');
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    setter.call(input, 'AMD');
    input.dispatchEvent(new Event('input', { bubbles: true }));
    document.querySelector('#market-search-btn').click();
    return true;
  })()`);
  await waitFor(
    'search results for AMD',
    `(() => {
      const rows = Array.from(document.querySelectorAll('#market-search-results [data-search-index]'));
      return { count: rows.length, texts: rows.map((b) => b.innerText), hidden: document.querySelector('#market-search-results').hidden };
    })()`,
    (v) => v && v.count > 0 && v.hidden === false && v.texts.some((t) => t.includes('AMD')),
    15000,
  );
  await evaluate(`(() => { document.querySelector('#market-search-results [data-search-index]').click(); return true; })()`);
  const searched = await waitFor(
    'AMD quote loaded',
    `(() => {
      const m = TP.state.markets || {};
      return {
        chartSymbol: m.chartSymbol,
        quotes: (m.quotes || []).map((q) => q.symbol),
        results: (m.searchResults || []).length,
        toast: (document.querySelector('#toast') || {}).innerText || '',
      };
    })()`,
    (v) => v && v.chartSymbol === 'AMD' && v.quotes.includes('AMD') && v.results === 0 && /AMD loaded/i.test(v.toast),
    20000,
  );
  assert(searched.chartSymbol === 'AMD', 'AMD quote did not become the active chart symbol');
  console.log('PASS arbitrary stock search loads AMD quote and chart');

  await evaluate(`(() => { document.querySelector('.nav-item[data-view="options"]').click(); return true; })()`);
  await waitFor('options view for arbitrary ticker', `(() => TP.state.view === 'options' && !!document.querySelector('#options-underlying'))()`, (v) => v === true, 10000);
  await waitFor('existing options chain ready', `(() => !!(TP.state.options && TP.state.options.data && document.querySelector('#options-chain tbody tr')))()`, (v) => v === true, 15000);
  await evaluate(`(() => {
    const input = document.querySelector('#options-underlying');
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    setter.call(input, 'AMD');
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  })()`);
  const arbitraryChain = await waitFor(
    'AMD option chain loaded',
    `(() => {
      const o = TP.state.options || {};
      const d = o.data || {};
      return {
        current: o.current,
        assetClass: d.asset_class,
        underlying: d.underlying,
        rows: document.querySelectorAll('#options-chain tbody tr').length,
        meta: (document.querySelector('#options-meta') || {}).innerText || '',
      };
    })()`,
    (v) => v && v.current === 'AMD' && v.assetClass === 'stock_option' && v.underlying === 'AMD' && v.rows > 0,
    20000,
  );
  assert(/AMD/.test(arbitraryChain.meta), `options meta did not show AMD: ${arbitraryChain.meta}`);
  console.log(`PASS arbitrary options underlying loads AMD chain (${arbitraryChain.rows} rows)`);

  await evaluate(`(() => { document.querySelector('.nav-item[data-view="markets"]').click(); return true; })()`);
  await waitFor('markets view for OCC search', `(() => TP.state.view === 'markets' && !!document.querySelector('#market-search-btn'))()`, (v) => v === true, 10000);
  const occSymbol = 'AAPL270115C00200000';
  await evaluate(`(() => {
    const input = document.querySelector('#market-search');
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    setter.call(input, ${JSON.stringify(occSymbol)});
    input.dispatchEvent(new Event('input', { bubbles: true }));
    document.querySelector('#market-search-btn').click();
    return true;
  })()`);
  await waitFor(
    'OCC search result',
    `(() => {
      const rows = Array.from(document.querySelectorAll('#market-search-results [data-search-index]'));
      return { texts: rows.map((b) => b.innerText) };
    })()`,
    (v) => v && v.texts.some((t) => t.includes('AAPL') && t.includes('Option')),
    15000,
  );
  await evaluate(`(() => { document.querySelector('#market-search-results [data-search-index]').click(); return true; })()`);
  const occRouted = await waitFor(
    'OCC option opens chain',
    `(() => {
      const o = TP.state.options || {};
      const d = o.data || {};
      return {
        view: TP.state.view,
        current: o.current,
        underlying: d.underlying,
        assetClass: d.asset_class,
        rows: document.querySelectorAll('#options-chain tbody tr').length,
      };
    })()`,
    (v) => v && v.view === 'options' && v.current === 'AAPL' && v.underlying === 'AAPL' && v.assetClass === 'stock_option' && v.rows > 0,
    20000,
  );
  assert(occRouted.underlying === 'AAPL', 'OCC result did not open the AAPL option chain');
  console.log('PASS OCC option symbol routes to AAPL option chain');

  // ---------------------------------------------------------------- 5. Ticket topline, close and cancel
  await evaluate(`(async () => {
    document.querySelector('.nav-item[data-view="portfolio"]').click();
    await new Promise((resolve) => setTimeout(resolve, 250));
    await TP.api('/api/terminal/ticket/order', { method: 'POST', body: {
      asset_class: 'crypto', symbol: 'BTC/USDT', side: 'buy', order_type: 'market', quantity: 0.1,
    } });
    await TP.api('/api/terminal/ticket/order', { method: 'POST', body: {
      asset_class: 'stock', symbol: 'AAPL', side: 'buy', order_type: 'limit', quantity: 1, limit_price: 50.0,
    } });
    await TP.loadPortfolio();
    return true;
  })()`);
  const ticketTopline = await waitFor(
    'ticket portfolio topline',
    `(() => {
      const pf = TP.state.portfolio || {};
      const tk = pf.ticket || {};
      return {
        view: TP.state.view,
        cash: tk.cash,
        equity: tk.equity,
        exposure: tk.exposure,
        positionsValue: tk.positions_value,
        positions: (tk.positions || []).length,
        openOrders: tk.open_orders,
        topText: (document.querySelector('#pf-topline') || {}).innerText || '',
        closeButtons: document.querySelectorAll('#pf-ticket-positions [data-ticket-close]').length,
        cancelButtons: document.querySelectorAll('#pf-ticket-orders [data-ticket-cancel]').length,
        ticketCards: (document.querySelector('#pf-ticket-cards') || {}).innerText || '',
      };
    })()`,
    (v) => v && v.view === 'portfolio' && v.positions === 1 && v.openOrders === 1 && v.closeButtons === 1 && v.cancelButtons === 1 && /paper equity/i.test(v.topText) && /exposure/i.test(v.topText) && /ticket equity/i.test(v.ticketCards),
    20000,
  );
  assert(ticketTopline.equity > 0 && ticketTopline.positionsValue > 0 && ticketTopline.exposure > 0, `ticket topline values missing: ${JSON.stringify(ticketTopline)}`);
  assert(/cash/i.test(ticketTopline.topText), 'topline has no cash tile');
  console.log(`PASS paper topline shows equity ${ticketTopline.equity}, cash ${ticketTopline.cash}, exposure ${ticketTopline.exposure}`);

  await evaluate(`(() => { document.querySelector('.nav-item[data-view="overview"]').click(); return true; })()`);
  const overviewTopline = await waitFor(
    'overview combined topline',
    `(() => ({
      view: TP.state.view,
      equity: (document.querySelector('#ov-equity') || {}).innerText || '',
      equitySub: (document.querySelector('#ov-equity-sub') || {}).innerText || '',
      exposureSub: (document.querySelector('#ov-exposure-sub') || {}).innerText || '',
    }))()`,
    (v) => v && v.view === 'overview' && /ticket/i.test(v.equitySub) && /99,999/.test(v.equitySub) && /99,999/.test(v.equity) && /cash/i.test(v.exposureSub),
    20000,
  );
  assert(/strategy/i.test(overviewTopline.equitySub), `overview equity sub missing strategy split: ${overviewTopline.equitySub}`);
  console.log(`PASS overview topline reflects ticket fill (${overviewTopline.equity} · ${overviewTopline.equitySub})`);

  await evaluate(`(() => { document.querySelector('.nav-item[data-view="portfolio"]').click(); return true; })()`);
  await waitFor('portfolio view after overview', `(() => TP.state.view === 'portfolio' && document.querySelectorAll('#pf-ticket-positions [data-ticket-close]').length === 1)()`, (v) => v === true, 15000);
  await evaluate(`(() => {
    window.confirm = () => true;
    document.querySelector('#pf-ticket-positions [data-ticket-close]').click();
    return true;
  })()`);
  const closedUi = await waitFor(
    'ticket position closed in UI',
    `(() => {
      const tk = ((TP.state.portfolio || {}).ticket) || {};
      return {
        positions: (tk.positions || []).length,
        exposure: tk.exposure,
        cash: tk.cash,
        closeButtons: document.querySelectorAll('#pf-ticket-positions [data-ticket-close]').length,
        cancelButtons: document.querySelectorAll('#pf-ticket-orders [data-ticket-cancel]').length,
        toast: (document.querySelector('#toast') || {}).innerText || '',
      };
    })()`,
    (v) => v && v.positions === 0 && v.exposure === 0 && v.closeButtons === 0 && v.cash > ticketTopline.cash,
    20000,
  );
  assert(closedUi.cancelButtons === 1, 'open order cancel button missing after closing position');
  await evaluate(`(() => { document.querySelector('#pf-ticket-orders [data-ticket-cancel]').click(); return true; })()`);
  const cancelledUi = await waitFor(
    'ticket open order cancelled in UI',
    `(() => {
      const tk = ((TP.state.portfolio || {}).ticket) || {};
      return {
        openOrders: tk.open_orders,
        cancelButtons: document.querySelectorAll('#pf-ticket-orders [data-ticket-cancel]').length,
        ordersText: (document.querySelector('#pf-ticket-orders') || {}).innerText || '',
      };
    })()`,
    (v) => v && v.openOrders === 0 && v.cancelButtons === 0 && /cancelled/i.test(v.ordersText),
    20000,
  );
  assert(cancelledUi.openOrders === 0, 'cancelled order still counted as open');
  console.log('PASS ticket close position and cancel resting order from UI');

  assert(exceptions.length === 0, `uncaught browser exceptions: ${exceptions.slice(0, 3).join(' | ')}`);
  console.log('PASS no uncaught browser exceptions');
}

async function main() {
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'traderpro-browser-check-'));
  const token = `check-${Math.random().toString(36).slice(2)}-${Date.now()}`;
  let server = null;
  let chrome = null;
  let cdp = null;
  try {
    server = await startCheckServer(tempRoot, token);
    chrome = await launchChrome(tempRoot);
    cdp = new CDP(`ws://127.0.0.1:${chrome.port}/devtools/browser`);
    // DevToolsActivePort gives only the port; resolve the browser WebSocket path from /json/version.
    const versionRes = await fetch(`http://127.0.0.1:${chrome.port}/json/version`);
    if (!versionRes.ok) throw new Error(`Could not read DevTools version endpoint (${versionRes.status})`);
    const version = await versionRes.json();
    cdp.wsUrl = version.webSocketDebuggerUrl;
    await cdp.connect();
    const target = await cdp.send('Target.createTarget', { url: 'about:blank' });
    const attached = await cdp.send('Target.attachToTarget', { targetId: target.targetId, flatten: true });
    await runChecks(cdp, attached.sessionId, server.url, server.token);
    console.log('Browser check passed.');
    process.exitCode = 0;
  } catch (err) {
    console.error(`FAIL ${err && err.message ? err.message : String(err)}`);
    process.exitCode = 1;
  } finally {
    try { cdp?.close(); } catch { /* ignore */ }
    if (chrome?.child) killTree(chrome.child);
    if (server?.child) {
      try { server.child.stdin.end(); } catch { /* ignore */ }
      killTree(server.child);
    }
    await sleep(250);
    removeDir(tempRoot);
  }
}

main();
