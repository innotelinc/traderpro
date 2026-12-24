#!/usr/bin/env node
/**
 * Small deterministic browser check for TraderPro Terminal UI flows:
 *   1. Options expiry picker
 *   2. Automation new-rule form layout (including paper-order fields)
 *   3. Admin token wrong/reject then real-token/write flow
 *   4. Any-ticker search, arbitrary options underlying, OCC option routing
 *   5. Ticket topline equity/cash/exposure, close position, cancel open order
 *   6. SPCX watchlist quote, dynamic ticker/name search, explicit and broad Sniper scans
 *   7. Live view KPIs ($20 account, LEVEL_3), analysis and SPCX affordability, prefill, credential test
 *   8. Automation broad symbol hints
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
      killTree(child);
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
  const args = [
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
  ];
  // Ubuntu 24.04+ CI runners block the Chromium sandbox (no usable unprivileged user
  // namespaces). This check loads only local test pages, so the sandbox can be off on Linux.
  if (process.platform === 'linux') args.unshift('--no-sandbox');
  const child = spawn(chrome, args, {
    cwd: ROOT,
    stdio: ['ignore', 'ignore', 'pipe'],
    windowsHide: true,
  });
  let stderr = '';
  let spawnError = null;
  child.stderr.on('data', (chunk) => {
    stderr = `${stderr}${String(chunk)}`.slice(-2000);
  });
  child.once('error', (err) => { spawnError = err; });
  const browserOutput = () => (stderr.trim() ? ` Browser output: ${stderr.trim()}` : '');
  const portFile = path.join(profileDir, 'DevToolsActivePort');
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    if (spawnError) {
      throw new Error(`Could not start headless browser: ${spawnError.message}`);
    }
    if (child.exitCode !== null) {
      throw new Error(`Headless browser exited early (code ${child.exitCode}).${browserOutput()}`);
    }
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
  killTree(child);
  throw new Error(`Headless browser did not expose a DevTools port.${browserOutput()}`);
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
  // Run as a viewer west of UTC so date-only values such as option expiries must be shown
  // from their UTC date; local-time formatting would shift midnight-UTC expiries back a day.
  await send('Emulation.setTimezoneOverride', { timezoneId: 'America/New_York' });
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
        dataDate: d && d.expiration ? new Date(d.expiration).toISOString().slice(0, 10) : null,
        expiryDates: ((d && d.expirations) || []).map((ts) => new Date(ts).toISOString().slice(0, 10)),
        tzOffset: new Date(0).getTimezoneOffset(),
        dte: d ? d.dte : null,
      };
    })()`,
    (v) => v && v.dates.length >= 2 && v.value && v.dataDate,
    20000,
  );
  assert(initial.tzOffset === 300, `browser check expected the America/New_York timezone, got UTC offset ${initial.tzOffset}`);
  assert(initial.dates.includes(initial.value), `initial expiry ${initial.value} is not in picker choices ${JSON.stringify(initial.dates)}`);
  assert(initial.value === initial.dataDate, `default expiry ${initial.value} does not match the server UTC expiry date ${initial.dataDate}`);
  assert(initial.dates.every((d) => initial.expiryDates.includes(d)), `picker dates ${JSON.stringify(initial.dates)} do not match the server UTC expiry dates ${JSON.stringify(initial.expiryDates)}`);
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
        dataDate: d && d.expiration ? new Date(d.expiration).toISOString().slice(0, 10) : null,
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
  console.log(`PASS options expiry picker in America/New_York shows UTC expiry dates (${initial.value} DTE ${initial.dte} -> ${targetDate} DTE ${selected.dte}; ${selected.rows} contract rows)`);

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

  // New panels: cross-venue check, SEC insight, allocation planner, research lab, ticket journal/export/sync.
  await evaluate(`(() => { document.querySelector('.nav-item[data-view="markets"]').click(); return true; })()`);
  await evaluate(`(() => {
    const search = document.querySelector('#market-search');
    if (search) { search.value = ''; search.dispatchEvent(new Event('input', { bubbles: true })); }
    const btn = document.querySelector('#quote-scope [data-scope="all"]');
    if (btn) btn.click();
    return true;
  })()`);
  const marketsNew = await waitFor(
    'markets venues and AAPL quote row',
    `(() => {
      const venues = document.querySelector('#venues');
      const rows = document.querySelectorAll('#venues tbody tr').length;
      const aapl = document.querySelector('#quotes-body tr[data-quote-symbol="AAPL"]');
      return { view: TP.state.view, rows, venuesText: venues ? venues.innerText : '', hasAapl: !!aapl };
    })()`,
    (v) => v && v.view === 'markets' && v.rows > 0 && v.hasAapl && /coinbase/i.test(v.venuesText),
    20000,
  );
  assert(marketsNew.rows > 0, 'cross-venue table did not render');
  await evaluate(`(() => { document.querySelector('#quotes-body tr[data-quote-symbol="AAPL"]').click(); return true; })()`);
  await waitFor(
    'AAPL stock chart selected',
    `(() => ({ sym: TP.state.markets.chartSymbol, cls: TP.state.markets.chartClass, disabled: (document.querySelector('#chart-company-btn') || {}).disabled }))()`,
    (v) => v && v.sym === 'AAPL' && v.cls === 'stock' && v.disabled === false,
    20000,
  );
  await evaluate(`(() => { document.querySelector('#chart-company-btn').click(); return true; })()`);
  const insight = await waitFor(
    'SEC company insight render',
    `(() => { const el = document.querySelector('#company-insight'); return { hidden: el ? el.hidden : true, text: el ? el.innerText : '' }; })()`,
    (v) => v && !v.hidden && /AAPL Corp/.test(v.text) && /10-Q/.test(v.text) && /Revenues/.test(v.text),
    20000,
  );
  assert(/SEC filings/i.test(insight.text), 'company insight filings table missing');
  console.log('PASS markets cross-venue table and SEC company insight render');

  await evaluate(`(() => { document.querySelector('.nav-item[data-view="risk"]').click(); return true; })()`);
  const riskNew = await waitFor(
    'allocation planner settled',
    `(() => {
      const badge = document.querySelector('#risk-alloc-badge');
      const box = document.querySelector('#risk-alloc');
      return { view: TP.state.view, badge: badge ? badge.textContent : '', text: box ? box.innerText : '' };
    })()`,
    (v) => v && v.view === 'risk' && v.badge && v.badge !== 'LOADING' && v.text.length > 0,
    20000,
  );
  assert(['PLAN READY', 'NO SYMBOLS'].includes(riskNew.badge), `unexpected allocation badge: ${riskNew.badge}`);
  console.log(`PASS allocation planner card renders (${riskNew.badge})`);

  await evaluate(`(() => { document.querySelector('.nav-item[data-view="research"]').click(); return true; })()`);
  await waitFor(
    'research view loaded',
    `(() => ({ view: TP.state.view, hasBtn: !!document.querySelector('#lab-run-btn'), pulse: (document.querySelector('#research-pulse') || {}).innerText || '' }))()`,
    (v) => v && v.view === 'research' && v.hasBtn && v.pulse.length > 0,
    20000,
  );
  await evaluate(`(() => {
    const tf = document.querySelector('#lab-timeframe');
    const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set;
    setter.call(tf, '1h');
    tf.dispatchEvent(new Event('change', { bubbles: true }));
    document.querySelector('#lab-run-btn').click();
    return true;
  })()`);
  const lab = await waitFor(
    'research lab walk-forward results render',
    `(() => {
      const out = document.querySelector('#lab-out');
      const meta = document.querySelector('#lab-meta');
      const fee = document.querySelector('#lab-fee');
      const slip = document.querySelector('#lab-slip');
      const promote = document.querySelector('#lab-out [data-lab-promote]');
      return {
        text: out ? out.innerText : '',
        meta: meta ? meta.innerText : '',
        fee: fee ? fee.value : '', slip: slip ? slip.value : '',
        promoteModel: promote ? promote.dataset.labPromote : '',
        gates: document.querySelectorAll('#lab-out .gate-details').length,
        blocked: document.querySelectorAll('#lab-out .badge-error').length,
      };
    })()`,
    (v) => v && /Prediction model zoo/i.test(v.text) && /Q-learning/i.test(v.text) && /boosted_stumps/.test(v.text) && /Width.*holdout|holdout rows/i.test(v.meta) &&
      /fees 10(?:\.0)? bps \+ slippage 5(?:\.0)? bps/i.test(v.meta) && /walk-forward 4 fold/i.test(v.meta) &&
      /Walk-forward folds/i.test(v.text) && /gates/i.test(v.text) && v.promoteModel && v.gates >= 4 && v.blocked >= 1 &&
      v.fee === '10' && v.slip === '5',
    30000,
  );
  assert(lab.promoteModel.length > 0, 'no promotable model button in the research lab');
  await evaluate(`(() => { document.querySelector('#lab-out [data-lab-promote]').click(); return true; })()`);
  const promoted = await waitFor(
    'research lab promotion to paper',
    `(async () => {
      const out = document.querySelector('#lab-out');
      const box = out ? out.querySelector('.preview-box.ok') : null;
      const rules = await TP.api('/api/terminal/automation');
      const rule = (rules.rules || []).find((r) => r.kind === 'paper_cycle' && (r.conditions || {}).promoted_from === 'research_lab');
      return {
        text: box ? box.innerText : '',
        toast: (document.querySelector('#toast') || {}).innerText || '',
        rule: rule || null,
      };
    })()`,
    (v) => v && /Promoted to paper/i.test(v.text) && /PAPER ONLY/i.test(v.text) && v.rule &&
      v.rule.conditions.source_strategy_id && v.rule.conditions.paper_max_order_notional === 250 &&
      v.rule.conditions.paper_max_orders_per_run === 1 && v.rule.conditions.paper_max_orders_per_day === 2 &&
      v.rule.conditions.live_orders === false && v.rule.enabled === true,
    30000,
  );
  assert(/no live orders/i.test(promoted.text), `promotion result missing paper-only caps: ${promoted.text}`);
  console.log(`PASS research lab shows walk-forward fees/slippage/gates and promotes ${lab.promoteModel} to a capped paper rule`);

  await evaluate(`(() => { document.querySelector('.nav-item[data-view="portfolio"]').click(); return true; })()`);
  await waitFor(
    'ticket journal and protections render',
    `(() => {
      const ev = document.querySelector('#pf-ticket-events');
      const pr = document.querySelector('#pf-ticket-protections');
      return { view: TP.state.view, events: ev ? ev.innerText : '', prot: pr ? pr.innerText : '' };
    })()`,
    (v) => v && v.view === 'portfolio' && /FILLED/.test(v.events) && /CANCELLED/.test(v.events) && /Protections/i.test(v.prot),
    20000,
  );
  await evaluate(`(() => { document.querySelector('#pf-ticket-export-btn').click(); return true; })()`);
  await waitFor(
    'CSV export toast',
    `(() => (document.querySelector('#toast') || {}).innerText || '')()`,
    (v) => /exported/i.test(v),
    10000,
  );
  await evaluate(`(() => { document.querySelector('#pf-ticket-sync-btn').click(); return true; })()`);
  await waitFor(
    'ticket sync toast',
    `(() => (document.querySelector('#toast') || {}).innerText || '')()`,
    (v) => /No open resting limit orders/i.test(v),
    10000,
  );
  const protViews = await evaluate(`(() => {
    const tk = TP.state.portfolio.ticket;
    const old = tk.protections;
    tk.protections = { enabled: false, buy_blocked: false, symbols: {} };
    TP.renderPortfolio();
    const offText = (document.querySelector('#pf-ticket-protections') || {}).innerText || '';
    tk.protections = { enabled: true, buy_blocked: false, symbols: {}, cooldown_minutes: 15, max_losing_closes_per_day: 4, daily_loss_limit_pct: 0.03, daily_loss_limit_usd: 3000 };
    TP.renderPortfolio();
    const tunedText = (document.querySelector('#pf-ticket-protections') || {}).innerText || '';
    tk.protections = old;
    TP.renderPortfolio();
    return { offText, tunedText };
  })()`);
  assert(/Protections OFF \(server setting\)/i.test(protViews.offText), `protections disabled chip missing: ${protViews.offText}`);
  assert(/15-min cooldown/i.test(protViews.tunedText) && /4 losing closes/i.test(protViews.tunedText) && /3% day/i.test(protViews.tunedText), `tuned protections chip missing: ${protViews.tunedText}`);
  console.log('PASS ticket order journal, protections (on, off, tuned), CSV export, and order sync UI');

  const portfolioRecon = await waitFor(
    'Portfolio live reconciliation card',
    `(() => {
      const card = document.querySelector('#pf-live-recon-card');
      const box = document.querySelector('#pf-live-recon');
      const recon = (TP.state.portfolio || {}).live_reconciliation || {};
      return {
        view: TP.state.view,
        badge: (document.querySelector('#pf-live-recon-badge') || {}).innerText || '',
        text: box ? box.innerText : '',
        readOnly: recon.read_only,
        openOrders: recon.open_orders_count,
        warnings: (recon.warnings || []).length,
        cardText: card ? card.innerText : '',
      };
    })()`,
    (v) => v && v.view === 'portfolio' && /SYNCED|READ-ONLY/i.test(v.badge) && /Credential health/i.test(v.text) && /AAPL/i.test(v.text) && /MSFT/i.test(v.text) &&
      /not in the terminal audit trail/i.test(v.text) && /Open orders/i.test(v.cardText) && /Fills/i.test(v.cardText) && v.readOnly === true,
    25000,
  );
  assert(portfolioRecon.readOnly === true && Number(portfolioRecon.openOrders) >= 1 && Number(portfolioRecon.warnings) >= 1, `portfolio reconciliation missing data: ${JSON.stringify(portfolioRecon)}`);
  await evaluate(`(() => { const t = document.querySelector('#toast'); if (t) t.textContent = ''; document.querySelector('#pf-live-sync-btn').click(); return true; })()`);
  await waitFor(
    'Portfolio read-only reconciliation sync',
    `(() => (document.querySelector('#toast') || {}).innerText || '')()`,
    (v) => /Read-only reconciliation synced/i.test(v) && !/failed/i.test(v),
    25000,
  );
  console.log('PASS Portfolio shows read-only live reconciliation with open order, fill, credential health, and drift warnings');

  // ---------------------------------------------------------------- 6. SPCX quote, search, and broad scans
  await evaluate(`(async () => {
    await TP.api('/api/terminal/watchlist', { method: 'POST', body: { symbol: 'SPCX', asset_class: 'stock' } });
    document.querySelector('.nav-item[data-view="overview"]').click();
    return true;
  })()`);
  const spcxTile = await waitFor(
    'SPCX watchlist quote on Overview',
    `(() => {
      const tile = document.querySelector('#ov-watch .heat-tile[data-market-symbol="SPCX"]');
      if (!tile) return null;
      return {
        text: tile.innerText,
        price: (tile.querySelector('.heat-price') || {}).innerText || '',
        cls: (tile.querySelector('.chip') || {}).innerText || '',
      };
    })()`,
    (v) => v && v.price && !/No quote/i.test(v.price) && /\b100\.00\b/.test(v.price) && /Space Exploration/i.test(v.text) && /stock/i.test(v.cls),
    20000,
  );
  assert(!/No quote/i.test(spcxTile.text), 'SPCX watchlist tile has no quote');
  console.log(`PASS SPCX watchlist quote shows on Overview (${spcxTile.price.trim()})`);

  await evaluate(`(() => { document.querySelector('.nav-item[data-view="options"]').click(); return true; })()`);
  await waitFor(
    'options view loaded',
    `(() => ({ view: TP.state.view, hasInput: !!document.querySelector('#options-underlying') }))()`,
    (v) => v && v.view === 'options' && v.hasInput,
    15000,
  );
  await evaluate(`(() => {
    const el = document.querySelector('#options-underlying');
    el.value = 'space';
    el.dispatchEvent(new Event('input', { bubbles: true }));
    return true;
  })()`);
  const optSuggest = await waitFor(
    'dynamic option underlying search suggestion',
    `(() => {
      const list = document.querySelector('#options-underlying-list');
      return { view: TP.state.view, vals: list ? Array.from(list.querySelectorAll('option')).map((o) => o.value) : [] };
    })()`,
    (v) => v && v.view === 'options' && v.vals.includes('SPCX'),
    15000,
  );
  assert(optSuggest.vals.includes('SPCX'), 'SPCX missing from option underlying suggestions');
  const spcxScan = await evaluate(`(async () => {
    const res = await TP.api('/api/terminal/sniper/scan', { method: 'POST', body: {
      asset_class: 'stocks', symbols: 'SPCX', filters: { min_score: 0, allow_short: false },
    } });
    const syms = [...(res.candidates || []), ...(res.rejected || [])].map((c) => c.symbol);
    return { n: res.n_scanned, has: syms.includes('SPCX') };
  })()`);
  assert(spcxScan.n === 1 && spcxScan.has, `explicit SPCX Sniper scan failed: ${JSON.stringify(spcxScan)}`);
  const broadScan = await evaluate(`(async () => {
    const res = await TP.api('/api/terminal/sniper/scan', { method: 'POST', body: {
      asset_class: 'stocks', filters: { min_score: 0, allow_short: false },
    } });
    const syms = [...(res.candidates || []), ...(res.rejected || [])].map((c) => c.symbol);
    return { n: res.n_scanned, hasSpcx: syms.includes('SPCX'), hasAmd: syms.includes('AMD') };
  })()`);
  assert(broadScan.n > 9 && broadScan.hasSpcx && broadScan.hasAmd, `broad Sniper universe failed: ${JSON.stringify(broadScan)}`);
  console.log('PASS SPCX is searchable and Sniper scans both explicit SPCX and the broad stock universe');

  // ---------------------------------------------------------------- 7. Live view
  const liveNav = await evaluate(`(() => {
    const nav = document.querySelector('#nav-live');
    return { exists: !!nav, hidden: !nav || nav.hidden, text: nav ? nav.innerText : '' };
  })()`);
  assert(liveNav.exists && !liveNav.hidden, 'Live nav item is hidden with an unlocked gateway');
  await evaluate(`(() => { document.querySelector('#nav-live').click(); return true; })()`);
  const liveView = await waitFor(
    'Live view account analysis',
    `(() => {
      const o = TP.state.live.overview || {};
      const kpis = document.querySelector('#live-kpis');
      const checks = document.querySelector('#live-analysis-checks');
      const opps = document.querySelector('#live-analysis-opps');
      const spcxRow = Array.from(document.querySelectorAll('#live-analysis-opps tbody tr')).find((tr) => /SPCX/.test(tr.innerText));
      const reconCard = document.querySelector('#live-recon-card');
      const openOrders = document.querySelector('#live-open-orders');
      const fills = document.querySelector('#live-fills');
      const warnings = document.querySelector('#live-recon-warnings');
      const optRows = Array.from(document.querySelectorAll('#live-option-contracts tbody tr'));
      const fitBtn = document.querySelector('#live-option-contracts [data-live-option-prefill][data-live-option-contract$="270115C00105000"]');
      const fitRow = fitBtn ? fitBtn.closest('tr') : null;
      return {
        view: TP.state.view,
        hasAcct: !!o.account,
        kpis: kpis ? kpis.innerText : '',
        checks: checks ? checks.innerText : '',
        oppsText: opps ? opps.innerText : '',
        rows: document.querySelectorAll('#live-analysis-opps tbody tr').length,
        spcx: spcxRow ? spcxRow.innerText : '',
        submitDisabled: (document.querySelector('#lv-submit-btn') || {}).disabled,
        notes: (document.querySelector('#live-analysis-notes') || {}).innerText || '',
        badge: (document.querySelector('#live-analysis-badge') || {}).innerText || '',
        reconBadge: (document.querySelector('#live-recon-badge') || {}).innerText || '',
        reconText: reconCard ? reconCard.innerText : '',
        reconSummary: (document.querySelector('#live-recon-summary') || {}).innerText || '',
        openOrders: openOrders ? openOrders.innerText : '',
        fills: fills ? fills.innerText : '',
        warnings: warnings ? warnings.innerText : '',
        optRows: optRows.length,
        optText: (document.querySelector('#live-option-contracts') || {}).innerText || '',
        fitContract: fitBtn ? fitBtn.dataset.liveOptionContract : '',
        optNote: (document.querySelector('#live-option-note') || {}).innerText || '',
      };
    })()`,
    (v) => v && v.view === 'live' && v.hasAcct && /\$20\.00/.test(v.kpis) && /LEVEL_3/.test(v.kpis) && /Buying power/i.test(v.checks) && /Order ceiling/i.test(v.checks) && /Options permission/i.test(v.checks) && v.rows > 0 && v.spcx &&
      /SYNCED|READ-ONLY/i.test(v.reconBadge) && /Credential health/i.test(v.reconSummary) && /AAPL/i.test(v.openOrders) && /MSFT/i.test(v.fills) &&
      /not in the terminal audit trail/i.test(v.warnings) && /Read-only/i.test(v.reconText) && v.optRows > 0 && /Breakeven/i.test(v.optText) &&
      /Max loss/i.test(v.optText) && /Expiry/i.test(v.optText) && /FITS/i.test(v.optText) && v.fitContract && /defined-risk cap/i.test(v.optNote),
    30000,
  );
  assert(/LEVEL_3/.test(liveView.kpis) && /\$20\.00/.test(liveView.kpis), 'live KPIs missing $20.00 or LEVEL_3');
  assert(/TOO BIG/i.test(liveView.spcx), `SPCX should be TOO BIG for a $20 account: ${liveView.spcx}`);
  assert(/Order ceiling/i.test(liveView.checks) && /Automation/i.test(liveView.checks), 'live analysis checks missing');
  assert(/0\.20/.test(liveView.notes), 'live analysis option premium note missing');
  assert(liveView.submitDisabled === true, 'live order submit must stay disabled before arming');
  assert(liveView.fitContract.endsWith('270115C00105000'), `unexpected fitting option contract: ${liveView.fitContract}`);
  assert(/0\.15/.test(liveView.optText) && /\$15\.00/.test(liveView.optText), 'option table missing cheap call premium details');
  console.log(`PASS Live view shows $20.00 / LEVEL_3 analysis, read-only reconciliation (open order, fill, drift), and ${liveView.optRows} option affordability rows`);

  await evaluate(`(() => { document.querySelector('#live-option-contracts [data-live-option-prefill][data-live-option-contract$="270115C00105000"]').click(); return true; })()`);
  const optionPrefill = await evaluate(`(() => ({
    symbol: (document.querySelector('#lv-symbol') || {}).value,
    limit: (document.querySelector('#lv-limit') || {}).value,
    asset: (document.querySelector('#lv-asset') || {}).value,
    side: (document.querySelector('#lv-side') || {}).value,
    openClose: (document.querySelector('#lv-open-close') || {}).value,
    qty: (document.querySelector('#lv-qty') || {}).value,
  }))()`);
  assert(optionPrefill.asset === 'option' && optionPrefill.symbol.endsWith('270115C00105000') && optionPrefill.side === 'buy' &&
    optionPrefill.openClose === 'open' && Number(optionPrefill.qty) >= 1 && Math.abs(Number(optionPrefill.limit) - 0.15) < 0.001,
    `live option prefill failed: ${JSON.stringify(optionPrefill)}`);
  console.log(`PASS Live option affordability row prefills a defined-risk buy-to-open ticket (${optionPrefill.symbol} @ ${optionPrefill.limit})`);

  await evaluate(`(() => { const t = document.querySelector('#toast'); if (t) t.textContent = ''; document.querySelector('#lv-sync-btn').click(); return true; })()`);
  const liveSynced = await waitFor(
    'Live read-only reconciliation sync',
    `(() => ({
      toast: (document.querySelector('#toast') || {}).innerText || '',
      recon: !!(TP.state.live.overview && TP.state.live.overview.reconciliation),
      lastSuccess: ((TP.state.live.overview || {}).reconciliation || {}).last_success_at || '',
      readOnly: ((TP.state.live.overview || {}).reconciliation || {}).read_only,
    }))()`,
    (v) => v && /Read-only reconciliation synced/i.test(v.toast) && v.recon && v.readOnly === true && v.lastSuccess,
    25000,
  );
  assert(liveSynced.readOnly === true, 'live reconciliation is not read-only');
  console.log('PASS Live Sync now refreshes the read-only reconciliation without live orders');

  await evaluate(`(() => {
    const row = Array.from(document.querySelectorAll('#live-analysis-opps tbody tr')).find((tr) => /SPCX/.test(tr.innerText));
    row.querySelector('[data-live-prefill]').click();
    return true;
  })()`);
  const prefilled = await evaluate(`(() => ({
    symbol: (document.querySelector('#lv-symbol') || {}).value,
    limit: (document.querySelector('#lv-limit') || {}).value,
    asset: (document.querySelector('#lv-asset') || {}).value,
  }))()`);
  assert(prefilled.symbol === 'SPCX' && Number(prefilled.limit) > 0 && prefilled.asset === 'stock', `live prefill failed: ${JSON.stringify(prefilled)}`);
  console.log('PASS Live opportunity row prefills the guarded limit ticket');

  await evaluate(`(() => { document.querySelector('#lv-test-btn').click(); return true; })()`);
  const verified = await waitFor(
    'Live credential verification',
    `(() => {
      const o = TP.state.live.overview || {};
      const lv = o.live || {};
      const res = document.querySelector('#lv-test-result');
      const box = document.querySelector('#live-session-box');
      return {
        verified: !!lv.verified_with_credentials,
        checkedAt: lv.credential_test ? lv.credential_test.checked_at : '',
        result: res ? res.innerText : '',
        box: box ? box.innerText : '',
      };
    })()`,
    (v) => v && v.verified && v.checkedAt && /connection OK/i.test(v.result) && /\$20\.00/.test(v.result) && /LEVEL_3/.test(v.result) && /Verified/i.test(v.box),
    25000,
  );
  assert(/\$20\.00/.test(verified.result) && /LEVEL_3/.test(verified.result), 'credential test result missing account fields');
  console.log('PASS Test connection records verified credentials on the Live view');

  await evaluate(`(() => { document.querySelector('.nav-item[data-view="connections"]').click(); return true; })()`);
  const connCred = await waitFor(
    'Connections verified credential label',
    `(() => { const el = document.querySelector('#conn-live'); return { view: TP.state.view, text: el ? el.innerText : '' }; })()`,
    (v) => v && v.view === 'connections' && /Verified/i.test(v.text) && !/mock tests only/i.test(v.text),
    20000,
  );
  assert(!/mock tests only/i.test(connCred.text), 'Connections still shows the stale mock-tests-only label');
  console.log('PASS Connections shows Verified instead of the stale mock-tests-only label');
  const featureRows = await evaluate(`(() => {
    const table = document.querySelector('#conn-migrations');
    const text = table ? table.innerText : '';
    const rows = Array.from(document.querySelectorAll('#conn-migrations tbody tr'));
    const thin = {};
    for (const name of ['worldmonitor', 'TradeMaster', 'Stock-Prediction-Models', 'QuantDinger']) {
      const row = rows.find((tr) => tr.innerText.includes(name));
      thin[name] = row ? row.innerText : '';
    }
    return { text, thin };
  })()`);
  for (const [name, row] of Object.entries(featureRows.thin)) {
    assert(/adapted scope only/i.test(row), `${name} row missing adapted-scope label: ${row}`);
    assert(/not full parity/i.test(row), `${name} row missing stated limits: ${row}`);
  }
  console.log('PASS feature table marks the four thin adaptations as adapted scope only');

  // ---------------------------------------------------------------- 8. Automation broad symbol hints
  await evaluate(`(() => { document.querySelector('.nav-item[data-view="automation"]').click(); return true; })()`);
  const autoHints = await waitFor(
    'Automation broad symbol hints',
    `(() => {
      const list = document.querySelector('#rule-symbols-list');
      const view = document.querySelector('#view-automation');
      return {
        view: TP.state.view,
        vals: list ? Array.from(list.querySelectorAll('option')).map((o) => o.value) : [],
        text: view ? view.innerText : '',
      };
    })()`,
    (v) => v && v.view === 'automation' && v.vals.includes('SPCX') && v.vals.includes('AMD') && /broad default universe/i.test(v.text) && /Promoted strategy/i.test(v.text) && /paper only, no live orders/i.test(v.text),
    20000,
  );
  assert(autoHints.vals.includes('SPCX'), 'Automation symbols datalist missing watchlist SPCX');
  console.log('PASS Automation form lists broad symbols and the promoted capped paper-only rule');

  // ---------------------------------------------------------------- 9. Mobile layout
  await setViewport(400);
  for (const view of ['live', 'portfolio', 'research']) {
    await evaluate(`(() => { document.querySelector('.nav-item[data-view="${view}"]').click(); return true; })()`);
    await waitFor(
      `${view} view at 400px`,
      `(() => {
        const sec = document.querySelector('#view-${view}');
        const width = window.innerWidth;
        return {
          view: TP.state.view,
          visible: !!(sec && !sec.hidden),
          overflow: document.documentElement.scrollWidth - width,
          width,
        };
      })()`,
      (v) => v && v.view === view && v.visible === true,
      15000,
    );
    await sleep(500);
    const mobile = await evaluate(`(() => ({
      view: TP.state.view,
      overflow: document.documentElement.scrollWidth - window.innerWidth,
      liveReconInside: (() => { const el = document.querySelector('#live-recon-card'); if (!el) return true; const r = el.getBoundingClientRect(); return r.left >= -1 && r.right <= window.innerWidth + 1; })(),
      pfReconInside: (() => { const el = document.querySelector('#pf-live-recon-card'); if (!el) return true; const r = el.getBoundingClientRect(); return r.left >= -1 && r.right <= window.innerWidth + 1; })(),
      labToolbarWrap: (() => { const el = document.querySelector('.lab-toolbar'); if (!el) return true; const r = el.getBoundingClientRect(); return r.left >= -1 && r.right <= window.innerWidth + 1; })(),
    }))()`);
    assert(mobile.overflow <= 1, `${view} view overflows horizontally by ${mobile.overflow}px at 400px`);
    assert(mobile.liveReconInside && mobile.pfReconInside && mobile.labToolbarWrap, `${view} view card escaped the 400px viewport: ${JSON.stringify(mobile)}`);
    console.log(`PASS ${view} view mobile layout at 400px (no page overflow; cards contained)`);
  }
  await setViewport(1440);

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
