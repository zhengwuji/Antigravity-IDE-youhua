/**
 * Stdio MCP launcher for Billion Context Studio.
 * Resolves a real Python 3 executable (bypassing broken Windows Store stubs)
 * and transparently forwards stdin/stdout/stderr for JSON-RPC transport.
 */
import { spawn } from 'node:child_process';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  clearPythonCache,
  isPythonLaunchFailureCode,
  resolvePythonExe,
  withPythonUtf8,
} from '../scripts/resolve_python.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const SERVER_PY = join(__dirname, 'mcp_server.py');
const PASSTHROUGH_ARGS = process.argv.slice(2);

let child = null;
let shuttingDown = false;

function forwardSignal(sig) {
  shuttingDown = true;
  if (child && !child.killed) {
    try { child.kill(sig); } catch (_) {}
  }
}

process.on('SIGINT', () => forwardSignal('SIGINT'));
process.on('SIGTERM', () => forwardSignal('SIGTERM'));

function start(forceRefresh = false, allowRetry = true) {
  let pyExe;
  try {
    pyExe = resolvePythonExe({ forceRefresh });
  } catch (err) {
    process.stderr.write(`[billion-context] ${err.message}\n`);
    process.exit(1);
    return;
  }

  child = spawn(pyExe, [SERVER_PY, ...PASSTHROUGH_ARGS], {
    stdio: 'inherit',
    windowsHide: true,
    env: withPythonUtf8(process.env),
  });

  child.on('error', (err) => {
    if (allowRetry && !shuttingDown) {
      clearPythonCache();
      start(true, false);
      return;
    }
    process.stderr.write(`[billion-context] Failed to start MCP server with ${pyExe}: ${err.message}\n`);
    process.exit(1);
  });

  child.on('close', (code, signal) => {
    if (allowRetry && !shuttingDown && isPythonLaunchFailureCode(code)) {
      clearPythonCache();
      start(true, false);
      return;
    }
    if (signal) {
      process.kill(process.pid, signal);
      return;
    }
    process.exit(code ?? 0);
  });
}

start(false, true);
