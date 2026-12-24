/**
 * Fast Python script runner for Antigravity hooks (`hooks.json`).
 * Resolves a real Python 3 executable (bypassing broken Windows Store stubs)
 * with cached discovery so hook latency stays minimal.
 */
import { spawn } from 'node:child_process';
import {
  clearPythonCache,
  isPythonLaunchFailureCode,
  resolvePythonExe,
  withPythonUtf8,
} from './resolve_python.mjs';

const args = process.argv.slice(2);
if (!args.length) {
  process.stderr.write('[billion-context] run_py.mjs requires a Python script path\n');
  process.exit(1);
}

let shuttingDown = false;
let child = null;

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

  child = spawn(pyExe, args, {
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
    process.stderr.write(`[billion-context] Failed to run ${args[0]} with ${pyExe}: ${err.message}\n`);
    process.exit(1);
  });

  child.on('close', (code) => {
    if (allowRetry && !shuttingDown && isPythonLaunchFailureCode(code)) {
      clearPythonCache();
      start(true, false);
      return;
    }
    process.exit(code ?? 0);
  });
}

start(false, true);
