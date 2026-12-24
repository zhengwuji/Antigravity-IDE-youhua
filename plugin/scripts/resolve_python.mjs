/**
 * Cross-platform Python 3 resolver for Billion Context Studio.
 *
 * Avoids broken Windows Microsoft Store App Execution Aliases (`WindowsApps\python.exe`),
 * supports `BILLION_CONTEXT_PYTHON`, caches the verified real `sys.executable` path for
 * near-zero hook startup overhead, and enforces UTF-8 I/O for non-ASCII workspace paths.
 */
import { spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, readdirSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';

const CACHE_FILE = join(tmpdir(), 'billion-context-python-cache-v1.json');
const PROBE_CODE = 'import sys; sys.exit(0 if sys.version_info[0] >= 3 else 2); ';
const PRINT_EXE_CODE = 'import sys; sys.exit(2) if sys.version_info[0] < 3 else print(sys.executable)';

function isWindowsStoreStubPath(p) {
  return process.platform === 'win32' && /\\microsoft\\windowsapps\\python(?:3)?\.exe$/i.test(String(p || ''));
}

export function withPythonUtf8(env = process.env) {
  const out = { ...env };
  if (!out.PYTHONUTF8) out.PYTHONUTF8 = '1';
  if (!out.PYTHONIOENCODING) out.PYTHONIOENCODING = 'utf-8';
  return out;
}

export function clearPythonCache() {
  try {
    if (existsSync(CACHE_FILE)) unlinkSync(CACHE_FILE);
  } catch (_) {}
}

function readCachedExe() {
  try {
    if (!existsSync(CACHE_FILE)) return null;
    const obj = JSON.parse(readFileSync(CACHE_FILE, 'utf-8'));
    if (!obj || typeof obj.exe !== 'string' || !obj.exe.trim()) return null;
    const exe = obj.exe.trim();
    if (isWindowsStoreStubPath(exe)) return null;
    if (!existsSync(exe)) return null;
    return exe;
  } catch (_) {
    return null;
  }
}

function writeCachedExe(exe) {
  if (!exe || isWindowsStoreStubPath(exe)) return;
  try {
    mkdirSync(dirname(CACHE_FILE), { recursive: true });
    writeFileSync(CACHE_FILE, JSON.stringify({ exe, ts: Date.now() }), 'utf-8');
  } catch (_) {}
}

function probeCandidate(cmd, args = []) {
  try {
    const res = spawnSync(cmd, [...args, '-c', PRINT_EXE_CODE], {
      encoding: 'utf-8',
      timeout: 3000,
      windowsHide: true,
      env: withPythonUtf8(process.env),
    });
    if (res.error || res.status !== 0) return null;
    const lines = String(res.stdout || '').trim().split(/\r?\n/).filter(Boolean);
    const exe = lines.length ? lines[lines.length - 1].trim() : '';
    if (!exe) return null;
    if (!existsSync(exe)) return null;
    return exe;
  } catch (_) {
    return null;
  }
}

function listSubdirPythons(baseDir, dirRegex, relExe = 'python.exe') {
  const found = [];
  if (!baseDir || !existsSync(baseDir)) return found;
  try {
    const entries = readdirSync(baseDir, { withFileTypes: true });
    const matched = entries
      .filter((d) => d.isDirectory() && dirRegex.test(d.name))
      .map((d) => d.name)
      .sort((a, b) => b.localeCompare(a, undefined, { numeric: true, sensitivity: 'base' }));
    for (const name of matched) {
      const candidate = join(baseDir, name, relExe);
      if (existsSync(candidate)) found.push(candidate);
    }
  } catch (_) {}
  return found;
}

function buildCandidates(env = process.env) {
  const list = [];
  if (process.platform === 'win32') {
    list.push({ cmd: 'python', args: [] });
    list.push({ cmd: 'py', args: ['-3'] });
    list.push({ cmd: 'python3', args: [] });

    const localAppData = env.LOCALAPPDATA || '';
    const programFiles = env.ProgramFiles || 'C:\\Program Files';
    const programFilesX86 = env['ProgramFiles(x86)'] || 'C:\\Program Files (x86)';
    const userProfile = env.USERPROFILE || '';

    const directPaths = [
      ...listSubdirPythons(join(localAppData, 'Programs', 'Python'), /^Python\d+/i),
      ...listSubdirPythons(join(localAppData, 'Python'), /^pythoncore-/i),
      join(localAppData, 'Python', 'bin', 'python.exe'),
      ...listSubdirPythons(programFiles, /^Python\d+/i),
      ...listSubdirPythons(programFilesX86, /^Python\d+/i),
      ...listSubdirPythons('C:\\', /^Python\d+/i),
      ...listSubdirPythons(userProfile, /^(miniconda|anaconda)\d*/i),
      join(userProfile, '.pyenv', 'pyenv-win', 'shims', 'python.exe'),
    ];
    for (const p of directPaths) {
      if (p && existsSync(p)) list.push({ cmd: p, args: [] });
    }
  } else {
    list.push({ cmd: 'python3', args: [] });
    list.push({ cmd: 'python', args: [] });
    for (const p of ['/opt/homebrew/bin/python3', '/usr/local/bin/python3', '/usr/bin/python3']) {
      if (existsSync(p)) list.push({ cmd: p, args: [] });
    }
  }
  return list;
}

/**
 * Resolve a verified working Python 3 executable path.
 * Throws a descriptive Error if no usable Python 3 runtime is found.
 */
export function resolvePythonExe({ env = process.env, forceRefresh = false } = {}) {
  const override = String(env.BILLION_CONTEXT_PYTHON || '').trim();
  if (override) {
    const exe = probeCandidate(override, []);
    if (exe) return exe;
    throw new Error(`BILLION_CONTEXT_PYTHON="${override}" is not a working Python 3 executable`);
  }

  if (!forceRefresh) {
    const cached = readCachedExe();
    if (cached) return cached;
  }

  const seen = new Set();
  const candidates = buildCandidates(env);
  for (const cand of candidates) {
    const key = `${cand.cmd}\0${cand.args.join('\0')}`;
    if (seen.has(key)) continue;
    seen.add(key);
    const exe = probeCandidate(cand.cmd, cand.args);
    if (exe) {
      writeCachedExe(exe);
      return exe;
    }
  }

  throw new Error(
    `No working Python 3 executable found (tried ${candidates.length} candidates). ` +
    'Install Python 3 or set BILLION_CONTEXT_PYTHON.'
  );
}

/**
 * Spawn a Python script cleanly, returning the ChildProcess.
 * Retries once after clearing the cache if the cached path is missing or hits Windows Store stub.
 */
export function isPythonLaunchFailureCode(code) {
  return code === 9009 || code === 49;
}

export function getProbeSnippet() {
  return PROBE_CODE;
}
