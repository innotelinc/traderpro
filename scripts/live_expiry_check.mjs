#!/usr/bin/env node
/**
 * Live options expiry browser check for a deployed TraderPro Terminal.
 *
 * Opens the deployed site in headless Chrome with the timezone forced to America/New_York,
 * then checks that the Options expiry picker and meta show the server UTC expiry dates for
 * BTC-USD and AAPL. It runs GET requests only and fails on any non-GET /api/ request.
 *
 * Usage: node scripts/live_expiry_check.mjs --base-url https://trader.innotel.tech
 */

import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const IS_WIN = process.platform === 'win32';
const CHROME_CANDIDATES = [
  process.env.CHROME_PATH,
  IS_WIN && 'C:/Program Files/Google/Chrome/Application/chrome.exe',
  IS_WIN && 'C:/Program Files (x86)/Google/Chrome/Application/chrome.exe',
  IS_WIN && 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  IS_WIN && 'C:/Program Files/Microsoft/Edge/Application/msedge.exe',
  !IS_WIN && '/usr/bin/google-chrome',
  !IS_WIN && '/usr/bin/chromium',
  !IS_WIN && '/usr/bin/chromium-browser',
].filter(Boolean);

const UNDERLYINGS = ['BTC-USD', 'AAPL'];
const TZ = 'America/New_York';
const dayMs = 86400000;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const utcDate = (ts) => new Date(ts).toISOString().slice(0, 10);
const nyDate = (isoDay) => {
  const d = new Date(`${isoDay}T00:00:00Z`);
  const parts = new Intl.DateTimeFormat('en-CA', { timeZone: TZ, year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(d);
  const get = (type) => parts.find((p) => p.type === type).value;
  return `${get('year')}-${get('month')}-${get('day')}`;
};

function parseArgs() {
  const args = process.argv.slice(2);
  let baseUrl = process.env.LIVE_BASE_URL || 'https://trader.innotel.tech';
  for (let i = 0; i < args.length; i += 1) {
    if (args[i] === '--base-url' && args[i + 1]) baseUrl = args[i + 1];
    else if (args[i].startsWith('--base-url=')) baseUrl = args[i].slice('--base-url='.length);
  }
  return { baseUrl: String(baseUrl).replace(/\/+$/, '') };
}

function findChrome() {
  for (const candidate of CHROME_CANDIDATES) {
    if (candidate && fs.existsSync(candidate)) return candidate;
  }
  throw new Error('No Chrome or Edge binary found. Set CHROME_PATH to a Chromium-based browser.');
}

function killTree(child) {
  if (!child || !child.pid) return;
  if (IS_WIN) {
    try { spawnSync('taskkill', ['/pid', String(child.pid), '/T', '/F'], { stdio: 'ignore', timeout: 5000 }); } catch { /* ignore */ }
  } else {
    try { child.kill('SIGKILL'); } catch { /* ignore */ }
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
      ws.addEventListener('open', () => { clearTimeout(timer); resolve(); });
      ws.addEventListener('error', () => { clearTimeout(timer); reject(new Error('CDP WebSocket connection failed')); });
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
  if (process.platform === 'linux') args.unshift('--no-sandbox');
  const child = spawn(chrome, args, { stdio: ['ignore', 'ignore', 'pipe'], windowsHide: true });
  let stderr = '';
  let spawnError = null;
  child.stderr.on('data', (chunk) => { stderr = `${stderr}${String(chunk)}`.slice(-2000); });
  child.once('error', (err) => { spawnError = err; });
  const portFile = path.join(profileDir, 'DevToolsActivePort');
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    if (spawnError) throw new Error(`Could not start headless browser: ${spawnError.message}`);
    if (child.exitCode !== null) throw new Error(`Headless browser exited early (code ${child.exitCode}). ${stderr.trim()}`);
    if (fs.existsSync(portFile)) {
      const lines = fs.readFileSync(portFile, 'utf8').split(/\r?\n/).filter(Boolean);
      const port = Number(lines[0]);
      if (lines.length >= 2 && Number.isFinite(port) && port > 0) return { child, port };
    }
    await sleep(100);
  }
  killTree(child);
  throw new Error(`Headless browser did not expose a DevTools port. ${stderr.trim()}`);
}

async function getJson(baseUrl, apiPath) {
  const res = await fetch(baseUrl + apiPath, { headers: { Accept: 'application/json', 'User-Agent': 'traderpro-live-expiry-check/1.0' } });
  if (!res.ok) throw new Error(`GET ${apiPath} returned HTTP ${res.status}`);
  const data = await res.json();
  if (!data || typeof data !== 'object') throw new Error(`GET ${apiPath} did not return a JSON object`);
  return data;
}

async function runCheck(cdp, sessionId, baseUrl) {
  const exceptions = [];
  const nonGetApi = [];
  cdp.onEvent = (msg) => {
    if (msg.method === 'Runtime.exceptionThrown') {
      const details = msg.params?.exceptionDetails || {};
      exceptions.push(details.exception?.description || details.text || 'Uncaught exception');
    } else if (msg.method === 'Network.requestWillBeSent') {
      const req = msg.params?.request || {};
      let pathname = '';
      try { pathname = new URL(req.url).pathname; } catch { /* ignore */ }
      if (pathname.startsWith('/api/') && String(req.method || '').toUpperCase() !== 'GET') {
        nonGetApi.push(`${req.method} ${pathname}`);
      }
    }
  };

  const send = (method, params = {}) => cdp.send(method, params, sessionId);

  async function evaluate(expression) {
    const res = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true, userGesture: true });
    if (res.exceptionDetails) {
      const text = res.exceptionDetails.exception?.description || res.exceptionDetails.text || 'JS error';
      throw new Error(`Evaluation failed: ${text}`);
    }
    return res.result ? res.result.value : undefined;
  }

  async function waitFor(label, expression, predicate, timeoutMs = 20000) {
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
      await sleep(150);
    }
    const suffix = lastErr ? `; last error: ${lastErr.message}` : `; last value: ${JSON.stringify(last)}`;
    throw new Error(`Timed out waiting for ${label}${suffix}`);
  }

  function assert(condition, message) {
    if (!condition) throw new Error(message);
  }

  await send('Runtime.enable');
  await send('Page.enable');
  await send('Network.enable');
  await send('Emulation.setTimezoneOverride', { timezoneId: TZ });
  await send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false });
  await send('Page.navigate', { url: `${baseUrl}/#options` });
  await waitFor(
    'terminal boot',
    `(() => !!(window.TP && TP.state && TP.state.summary && document.readyState === 'complete'))()`,
    (v) => v === true,
    30000,
  );

  for (const symbol of UNDERLYINGS) {
    const server = await getJson(baseUrl, `/api/terminal/options?underlying=${encodeURIComponent(symbol)}`);
    const expirations = Array.isArray(server.expirations) ? server.expirations.map(Number).filter(Number.isFinite) : [];
    assert(Boolean(server.expiration), `${symbol}: server default response has no expiration`);
    const serverUniqueDates = [...new Set(expirations.map(utcDate))];
    assert(serverUniqueDates.length >= 2, `${symbol}: server returned fewer than 2 expiry dates (${JSON.stringify(serverUniqueDates)})`);
    const defaultDate = utcDate(server.expiration);
    assert(serverUniqueDates.includes(defaultDate), `${symbol}: default expiry ${defaultDate} is not in server expirations`);

    // Switch the options view to this underlying.
    const already = await evaluate(`(() => !!(TP.state.options && TP.state.options.current === ${JSON.stringify(symbol)}))()`);
    if (!already) {
      await evaluate(`(() => {
        const input = document.querySelector('#options-underlying');
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
        setter.call(input, ${JSON.stringify(symbol)});
        input.dispatchEvent(new Event('input', { bubbles: true }));
        input.dispatchEvent(new Event('change', { bubbles: true }));
        return true;
      })()`);
    }
    const initial = await waitFor(
      `${symbol} options expiry picker loaded`,
      `(() => {
        const sel = document.querySelector('#options-expiry');
        const o = TP.state.options || {};
        const d = o.data || {};
        if (!sel || sel.disabled || o.current !== ${JSON.stringify(symbol)}) return null;
        const dates = Array.from(sel.options).map((opt) => opt.value).filter((v) => /^\\d{4}-\\d{2}-\\d{2}$/.test(v));
        if (dates.length < 2 || !o.expiration) return null;
        return {
          dates,
          value: sel.value,
          expiration: o.expiration,
          dataDate: d.expiration ? new Date(d.expiration).toISOString().slice(0, 10) : null,
          meta: (document.querySelector('#options-meta') || {}).innerText || '',
          rows: document.querySelectorAll('#options-chain tbody tr').length,
          tzOffset: new Date(0).getTimezoneOffset(),
          dte: d.dte,
        };
      })()`,
      (v) => v && v.dates.length >= 2 && v.value && v.dataDate && v.rows > 0,
      30000,
    );
    assert(initial.tzOffset === 300, `${symbol}: browser timezone is not ${TZ} (UTC offset ${initial.tzOffset})`);
    const pickerDates = [...initial.dates].sort();
    assert(
      pickerDates.length === serverUniqueDates.length && pickerDates.every((d, i) => d === [...serverUniqueDates].sort()[i]),
      `${symbol}: picker dates ${JSON.stringify(pickerDates)} do not match server UTC expiry dates ${JSON.stringify(serverUniqueDates)}`,
    );
    assert(initial.value === defaultDate, `${symbol}: default picker value ${initial.value} does not match server UTC expiry date ${defaultDate}`);
    assert(initial.expiration === defaultDate, `${symbol}: state expiry ${initial.expiration} is not the UTC date ${defaultDate}`);
    assert(initial.dataDate === defaultDate, `${symbol}: data expiry date ${initial.dataDate} is not the UTC date ${defaultDate}`);
    assert(new RegExp(`Expiry\\s+${defaultDate}`).test(initial.meta), `${symbol}: options meta does not show UTC expiry ${defaultDate}: ${initial.meta}`);

    // Pick a date whose midnight-UTC value is the previous day in New York.
    const candidates = serverUniqueDates.filter((d) => nyDate(d) !== d && d !== defaultDate);
    const fallback = serverUniqueDates.filter((d) => nyDate(d) !== d);
    const targetDate = candidates[0] || fallback[0];
    assert(Boolean(targetDate), `${symbol}: no expiry date differs between UTC and ${TZ}`);
    const utcTs = expirations.find((ts) => utcDate(ts) === targetDate);
    assert(Boolean(utcTs), `${symbol}: no server timestamp for target date ${targetDate}`);

    await evaluate(`(() => {
      const sel = document.querySelector('#options-expiry');
      const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set;
      setter.call(sel, ${JSON.stringify(targetDate)});
      sel.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    })()`);
    const selected = await waitFor(
      `${symbol} expiry change to ${targetDate}`,
      `(() => {
        const sel = document.querySelector('#options-expiry');
        const o = TP.state.options || {};
        const d = o.data || {};
        return {
          value: sel ? sel.value : null,
          expiration: o.expiration,
          dataDate: d.expiration ? new Date(d.expiration).toISOString().slice(0, 10) : null,
          dte: d.dte,
          meta: (document.querySelector('#options-meta') || {}).innerText || '',
          rows: document.querySelectorAll('#options-chain tbody tr').length,
        };
      })()`,
      (v) => v && v.value === targetDate && v.expiration === targetDate && v.dataDate === targetDate && v.rows > 0,
      30000,
    );
    assert(new RegExp(`Expiry\\s+${targetDate}`).test(selected.meta), `${symbol}: meta did not show UTC expiry ${targetDate}: ${selected.meta}`);
    const localShifted = nyDate(targetDate);
    assert(!new RegExp(`Expiry\\s+${localShifted}`).test(selected.meta), `${symbol}: meta showed local-date shift ${localShifted}: ${selected.meta}`);
    console.log(
      `PASS ${symbol}: ${pickerDates.length} picker dates match server UTC expiries; ` +
      `${defaultDate} -> ${targetDate} (NY local ${localShifted}) shows meta expiry ${targetDate}, ${selected.rows} rows`,
    );
  }

  assert(exceptions.length === 0, `uncaught browser exceptions: ${exceptions.slice(0, 3).join(' | ')}`);
  assert(nonGetApi.length === 0, `non-GET /api/ requests observed: ${JSON.stringify(nonGetApi.slice(0, 5))}`);
  console.log(`PASS no uncaught browser exceptions and no non-GET /api/ requests (timezone ${TZ})`);
}

async function main() {
  const { baseUrl } = parseArgs();
  const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'traderpro-live-expiry-'));
  let chrome = null;
  let cdp = null;
  try {
    chrome = await launchChrome(tempRoot);
    cdp = new CDP('');
    const versionRes = await fetch(`http://127.0.0.1:${chrome.port}/json/version`);
    if (!versionRes.ok) throw new Error(`Could not read DevTools version endpoint (${versionRes.status})`);
    const version = await versionRes.json();
    cdp.wsUrl = version.webSocketDebuggerUrl;
    await cdp.connect();
    const target = await cdp.send('Target.createTarget', { url: 'about:blank' });
    const attached = await cdp.send('Target.attachToTarget', { targetId: target.targetId, flatten: true });
    await runCheck(cdp, attached.sessionId, baseUrl);
    console.log(`Live expiry browser check passed against ${baseUrl}.`);
    process.exitCode = 0;
  } catch (err) {
    console.error(`FAIL ${err && err.message ? err.message : String(err)}`);
    process.exitCode = 1;
  } finally {
    try { cdp?.close(); } catch { /* ignore */ }
    if (chrome?.child) killTree(chrome.child);
    await sleep(250);
    try { fs.rmSync(tempRoot, { recursive: true, force: true, maxRetries: 3, retryDelay: 150 }); } catch { /* ignore */ }
  }
}

main();
