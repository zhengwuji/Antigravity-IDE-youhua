/**
 * Unified Antigravity Sidecar:
 *   1. Native Sidecar Web UI (`SIDECAR_UI_ENTRYPOINT_AUX_PANE`) serving `dashboard.html`
 *      with `/preload.js` injected so `window.sidecar.conversationId` automatically tracks
 *      whichever conversation tab the user opens (and resets to empty on `+ 新建对话`).
 *   2. Background Watchdog & Auto-Keepalive daemon ticking `watchdog_sidecar.py --once` every 20s.
 */
import { spawn } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { SidecarApp, Response } from 'sidecar_sdk';

const __dirname = dirname(fileURLToPath(import.meta.url));
const PLUGIN_ROOT = join(__dirname, '..', '..');
const DASHBOARD_HTML = join(PLUGIN_ROOT, 'ui', 'dashboard.html');
const BRIDGE_PY = join(__dirname, 'bridge.py');
const WATCHDOG_PY = join(__dirname, 'watchdog_sidecar.py');
const PYTHON_EXE = process.env.BILLION_CONTEXT_PYTHON || 'python';

function callBridge(action, args = {}, timeoutMs = 12000) {
  return new Promise((resolve, reject) => {
    const child = spawn(PYTHON_EXE, [BRIDGE_PY], {
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
    });
    let out = '';
    let err = '';
    let settled = false;
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      try { child.kill(); } catch (_) {}
      reject(new Error(`bridge timeout after ${timeoutMs}ms (${action})`));
    }, timeoutMs);
    child.stdout.on('data', (d) => { out += d.toString('utf-8'); });
    child.stderr.on('data', (d) => { err += d.toString('utf-8'); });
    child.on('error', (e) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      reject(e);
    });
    child.on('close', (code) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (code !== 0) {
        reject(new Error(err.trim() || `bridge exited with code ${code}`));
        return;
      }
      try {
        resolve(JSON.parse(out || '{}'));
      } catch (e) {
        reject(new Error(`Invalid JSON from bridge: ${e.message}`));
      }
    });
    child.stdin.write(JSON.stringify({ action, args }));
    child.stdin.end();
  });
}

let watchdogBusy = false;
function tickWatchdog() {
  if (watchdogBusy) return;
  watchdogBusy = true;
  let settled = false;
  const child = spawn(PYTHON_EXE, [WATCHDOG_PY, '--once'], {
    stdio: 'ignore',
    windowsHide: true,
  });
  const finish = () => {
    if (settled) return;
    settled = true;
    clearTimeout(timer);
    watchdogBusy = false;
  };
  const timer = setTimeout(() => {
    try { child.kill(); } catch (_) {}
    finish();
  }, 15000);
  child.on('error', finish);
  child.on('close', finish);
}

const app = new SidecarApp();

// Inject `/preload.js` so Antigravity sets `window.sidecar.conversationId` & `window.sidecar.fetch`
app.page('/', () => {
  const html = readFileSync(DASHBOARD_HTML, 'utf-8');
  return html.replace('<head>', '<head>\n  <script src="/preload.js"></script>', 1);
});

// GET /api/snapshot?conversationId=<cid>
app.api('/api/snapshot', async (data) => {
  const conv = (data && typeof data.conversationId === 'string' && data.conversationId.trim())
    ? data.conversationId.trim()
    : '__empty__';
  try {
    return await callBridge('snapshot', { conversation_id: conv });
  } catch (e) {
    return new Response(JSON.stringify({ error: String(e.message || e) }), {
      status: 500,
      contentType: 'application/json',
    });
  }
}, 'GET');

// POST /api/action  { action, conversationId, args }
app.api('/api/action', async (data) => {
  const action = (data && data.action) || 'snapshot';
  const args = (data && data.args && typeof data.args === 'object') ? { ...data.args } : {};
  if (!args.conversation_id) {
    args.conversation_id = (data && typeof data.conversationId === 'string' && data.conversationId.trim())
      ? data.conversationId.trim()
      : '__empty__';
  }
  try {
    return await callBridge(action, args);
  } catch (e) {
    return new Response(JSON.stringify({ error: String(e.message || e) }), {
      status: 500,
      contentType: 'application/json',
    });
  }
}, 'POST');

app.run().then(() => {
  tickWatchdog();
  setInterval(tickWatchdog, 20000);
});
