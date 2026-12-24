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
import {
  clearPythonCache,
  isPythonLaunchFailureCode,
  resolvePythonExe,
  withPythonUtf8,
} from '../../scripts/resolve_python.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const PLUGIN_ROOT = join(__dirname, '..', '..');
const DASHBOARD_HTML = join(PLUGIN_ROOT, 'ui', 'dashboard.html');
const BRIDGE_PY = join(__dirname, 'bridge.py');
const WATCHDOG_PY = join(__dirname, 'watchdog_sidecar.py');

class BridgeWorker {
  constructor(bridgePy) {
    this.bridgePy = bridgePy;
    this.child = null;
    this.stdoutBuf = '';
    this.stderrTail = '';
    this.nextId = 1;
    this.pending = new Map();
    this.lastCrashMs = 0;
    this.lastPyExe = '';
  }

  _rejectAll(err) {
    for (const [, entry] of this.pending) {
      clearTimeout(entry.timer);
      entry.reject(err);
    }
    this.pending.clear();
  }

  _ensureStarted(forceRefresh = false) {
    if (this.child && !this.child.killed && this.child.exitCode === null) {
      return this.child;
    }
    const pyExe = resolvePythonExe({ forceRefresh });
    if (pyExe !== this.lastPyExe) {
      this.lastPyExe = pyExe;
      console.error(`[billion-context] bridge python: ${pyExe}`);
    }
    const child = spawn(pyExe, [this.bridgePy, '--serve'], {
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
      env: withPythonUtf8(process.env),
    });
    this.child = child;
    this.stdoutBuf = '';
    this.stderrTail = '';

    child.stdout.setEncoding('utf-8');
    child.stdout.on('data', (chunk) => {
      this.stdoutBuf += chunk;
      let nlIdx;
      while ((nlIdx = this.stdoutBuf.indexOf('\n')) !== -1) {
        const line = this.stdoutBuf.slice(0, nlIdx).trim();
        this.stdoutBuf = this.stdoutBuf.slice(nlIdx + 1);
        if (!line) continue;
        let msg;
        try {
          msg = JSON.parse(line);
        } catch (e) {
          continue;
        }
        const entry = this.pending.get(msg.id);
        if (!entry) continue;
        this.pending.delete(msg.id);
        clearTimeout(entry.timer);
        if (msg.ok) {
          entry.resolve(msg.result);
        } else {
          entry.reject(new Error(String(msg.error || 'bridge worker error')));
        }
      }
    });

    child.stderr.setEncoding('utf-8');
    child.stderr.on('data', (chunk) => {
      this.stderrTail = (this.stderrTail + chunk).slice(-800);
    });

    const onExit = (reason, code = null) => {
      if (this.child === child) {
        this.child = null;
        this.lastCrashMs = Date.now();
      }
      const detail = this.stderrTail.trim();
      if (isPythonLaunchFailureCode(code) || /Python was not found/i.test(detail)) {
        clearPythonCache();
      }
      if (detail) {
        console.error(`[billion-context] bridge exit (${reason}): ${detail}`);
      }
      this._rejectAll(new Error(detail || reason));
    };

    child.on('error', (err) => {
      clearPythonCache();
      onExit(`bridge worker spawn error: ${err.message}`);
    });
    child.on('close', (code) => onExit(`bridge worker exited with code ${code}`, code));
    return child;
  }

  call(action, args = {}, timeoutMs = 12000) {
    return new Promise((resolve, reject) => {
      let child;
      try {
        child = this._ensureStarted(false);
      } catch (err) {
        try {
          clearPythonCache();
          child = this._ensureStarted(true);
        } catch (err2) {
          reject(err2);
          return;
        }
      }
      const id = this.nextId++;
      const timer = setTimeout(() => {
        if (!this.pending.has(id)) return;
        this.pending.delete(id);
        reject(new Error(`bridge timeout after ${timeoutMs}ms (${action})`));
        // Restart wedged worker cleanly on timeout
        if (this.child === child) {
          try { child.kill(); } catch (_) {}
          this.child = null;
        }
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      try {
        child.stdin.write(JSON.stringify({ id, action, args }) + '\n');
      } catch (err) {
        this.pending.delete(id);
        clearTimeout(timer);
        reject(err);
      }
    });
  }

  dispose() {
    if (this.child) {
      try { this.child.kill(); } catch (_) {}
      this.child = null;
    }
    this._rejectAll(new Error('bridge worker disposed'));
  }
}

const bridgeWorker = new BridgeWorker(BRIDGE_PY);
process.on('exit', () => bridgeWorker.dispose());
process.on('SIGTERM', () => { bridgeWorker.dispose(); process.exit(0); });
process.on('SIGINT', () => { bridgeWorker.dispose(); process.exit(0); });

function callBridge(action, args = {}, timeoutMs = 12000) {
  return bridgeWorker.call(action, args, timeoutMs);
}

let watchdogBusy = false;
let lastWatchdogErrMs = 0;
function tickWatchdog() {
  if (watchdogBusy) return;
  let pyExe;
  try {
    pyExe = resolvePythonExe();
  } catch (err) {
    const now = Date.now();
    if (now - lastWatchdogErrMs > 60000) {
      lastWatchdogErrMs = now;
      console.error(`[billion-context] watchdog python error: ${err.message}`);
    }
    return;
  }
  watchdogBusy = true;
  let settled = false;
  let stderrTail = '';
  const child = spawn(pyExe, [WATCHDOG_PY, '--once'], {
    stdio: ['ignore', 'ignore', 'pipe'],
    windowsHide: true,
    env: withPythonUtf8(process.env),
  });
  child.stderr.setEncoding('utf-8');
  child.stderr.on('data', (chunk) => {
    stderrTail = (stderrTail + chunk).slice(-500);
  });
  const finish = (code = 0) => {
    if (settled) return;
    settled = true;
    clearTimeout(timer);
    watchdogBusy = false;
    if (isPythonLaunchFailureCode(code) || /Python was not found/i.test(stderrTail)) {
      clearPythonCache();
    }
    if (code && code !== 0 && stderrTail.trim()) {
      const now = Date.now();
      if (now - lastWatchdogErrMs > 60000) {
        lastWatchdogErrMs = now;
        console.error(`[billion-context] watchdog exit ${code}: ${stderrTail.trim()}`);
      }
    }
  };
  const timer = setTimeout(() => {
    try { child.kill(); } catch (_) {}
    finish(0);
  }, 15000);
  child.on('error', (err) => {
    clearPythonCache();
    stderrTail = err.message;
    finish(1);
  });
  child.on('close', (code) => finish(code));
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
