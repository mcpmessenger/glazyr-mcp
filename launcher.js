#!/usr/bin/env node
// Glazyr MCP launcher.
//
// Zero-dependency Node shim whose only job is to make
//   npx @glazyr/mcp
// behave like a native MCP server:
//   1. ensure a Python venv with the bridge's dependencies exists
//   2. ensure the patched Chromium (headless_shell) bundle is downloaded
//      and verified against its pinned SHA-256 checksum (v0.3.6)
//   3. connect the client to the bridge over stdio and get out of the way
//
// v0.3.6:
//   - Configurable browser debug port via GLAZYR_CDP_PORT (or GLAZYR_DEBUG_PORT),
//     default 9224; non-default ports isolate resident rendezvous files and
//     browser process management so multiple agents can run concurrently.
//   - Browser bundle download + installed binary checksum verification against
//     the pinned SHA-256 hash; mismatch fails loudly without extracting/running.
//   - Verifiable kill record (kill_record.json) written when the launcher stops
//     a resident/browser (reclaim, --kill, or private-mode signal), and verified
//     before resuming / starting a replacement resident.
//
// Everything is installed under ~/.glazyr (override with GLAZYR_HOME).
// All diagnostics go to stderr; stdout belongs to the MCP protocol.

const fs = require('fs');
const os = require('os');
const path = require('path');
const net = require('net');
const https = require('https');
const http = require('http');
const crypto = require('crypto');
const { spawn, spawnSync } = require('child_process');

const VERSION = require('./package.json').version;
const HOME = process.env.GLAZYR_HOME || path.join(os.homedir(), '.glazyr');
const VENV = path.join(HOME, 'venv');
const VENV_PY = path.join(VENV, 'bin', 'python');
const BROWSER_DIR = path.join(HOME, 'browser');
const SHELL = path.join(BROWSER_DIR, 'headless_shell');
const BUNDLE_STAMP = path.join(BROWSER_DIR, '.bundle.sha256');
const BRIDGE = path.join(__dirname, 'bridge', 'glazyr_mcp.py');

// The browser bundle versions independently of this package: a
// bridge-only release must keep pointing at the GitHub release that
// actually carries the bundle, or every fresh install 404s on first
// run. Bump BUNDLE_VERSION and its pinned hashes only when the browser
// binary changes.
const BUNDLE_VERSION = '0.3.0';
const BUNDLE_URL = process.env.GLAZYR_BUNDLE_URL ||
  `https://github.com/mcpmessenger/glazyr-mcp/releases/download/v${BUNDLE_VERSION}/glazyr-browser-linux-x64.tar.xz`;
const PINNED_BUNDLE_SHA256 = '61563ece395351be04435e1ab4e16fccdc0327c2dc30e293076b3b121f4575ee';
const PINNED_SHELL_SHA256 = '71a074930239907205246f09d6df2e2cd2c378ea6ad56c50d7622042477c0fd8';
const BUNDLE_SHA256 = (process.env.GLAZYR_BUNDLE_SHA256 || PINNED_BUNDLE_SHA256).trim().toLowerCase();
const HAS_CUSTOM_BUNDLE = Boolean(process.env.GLAZYR_BUNDLE_URL || process.env.GLAZYR_BUNDLE_SHA256);

const PIP_PACKAGES = ['mcp<2', 'protobuf', 'websocket-client', 'tiktoken', 'rfc8785'];

function parseCdpPort() {
  const raw = process.env.GLAZYR_CDP_PORT || process.env.GLAZYR_DEBUG_PORT || '9224';
  const port = Number(String(raw).trim());
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    console.error(`[glazyr] error: invalid GLAZYR_CDP_PORT / GLAZYR_DEBUG_PORT: ${raw}`);
    process.exit(1);
  }
  return port;
}

const EXPLICIT_CDP_PORT = Boolean(process.env.GLAZYR_CDP_PORT || process.env.GLAZYR_DEBUG_PORT);
let CDP_PORT = parseCdpPort();
let PORT_SUFFIX = '';
let RES_SOCK = '';
let RES_JSON = '';
let RES_HB = '';
let RES_LOG = '';
let KILL_RECORD = '';

function setCdpPort(port) {
  CDP_PORT = port;
  PORT_SUFFIX = CDP_PORT === 9224 ? '' : `-${CDP_PORT}`;
  // Resident bridge rendezvous (all under HOME; port-suffixed when non-default).
  RES_SOCK = path.join(HOME, `resident${PORT_SUFFIX}.sock`);
  RES_JSON = path.join(HOME, `resident${PORT_SUFFIX}.json`);
  RES_HB = path.join(HOME, `resident${PORT_SUFFIX}.heartbeat`);
  RES_LOG = path.join(HOME, `resident${PORT_SUFFIX}.log`);
  KILL_RECORD = path.join(HOME, `kill_record${PORT_SUFFIX}.json`);
}
setCdpPort(CDP_PORT);
const RESIDENT_OFF = ['0', 'off', 'false', 'no'].includes(
  (process.env.GLAZYR_RESIDENT || '').toLowerCase());
const HB_MAX_AGE_MS = 20000;      // resident touches heartbeat every 5s
const RES_START_TIMEOUT_MS = 30000;

function log(...args) { console.error('[glazyr]', ...args); }
function die(msg) { log('error:', msg); process.exit(1); }

function run(cmd, args, opts = {}) {
  const r = spawnSync(cmd, args, { stdio: ['ignore', 'pipe', 'inherit'], ...opts });
  if (r.error) die(`failed to run ${cmd}: ${r.error.message}`);
  return r;
}

function checkPlatform() {
  if (process.platform === 'win32') {
    die('on Windows, run Glazyr inside WSL2 — add it to your MCP config via wsl.exe ' +
        '(see the README), not via npx directly.');
  }
  if (process.platform !== 'linux' || process.arch !== 'x64') {
    die(`no prebuilt browser bundle yet for ${process.platform}/${process.arch} ` +
        '(Linux x64 and Windows-via-WSL are supported today).');
  }
}

// v0.3.4: Glazyr Trace canonicalizes with rfc8785 (RFC 8785 JCS). A
// venv created by an earlier version lacks it: add it once. If that
// fails the bridge still runs, with tracing off - glazyr_trace says so.
function ensureTraceDep() {
  const probe = spawnSync(VENV_PY, ['-c', 'import rfc8785'], { stdio: 'ignore' });
  if (probe.status === 0) return;
  log('adding rfc8785 (Glazyr Trace) to', VENV);
  const r = spawnSync(VENV_PY, ['-m', 'pip', 'install', '--quiet', 'rfc8785'],
    { stdio: ['ignore', 'ignore', 'inherit'] });
  if (r.status !== 0) log('warning: rfc8785 install failed; tracing will be off.');
}

function ensureVenv() {
  if (fs.existsSync(VENV_PY)) { ensureTraceDep(); return; }
  log('first run: creating Python environment in', VENV);
  const probe = run('python3', ['--version']);
  if (probe.status !== 0) die('python3 not found — install Python 3.10+ and retry.');
  const ver = (probe.stdout || '').toString().trim();
  const m = ver.match(/Python 3\.(\d+)/);
  if (!m || parseInt(m[1], 10) < 10) die(`need Python 3.10+, found: ${ver || 'unknown'}`);
  fs.mkdirSync(HOME, { recursive: true });
  let r = run('python3', ['-m', 'venv', VENV]);
  if (r.status !== 0) die('python3 -m venv failed (on Debian/Ubuntu: apt install python3-venv).');
  r = run(VENV_PY, ['-m', 'pip', 'install', '--quiet', ...PIP_PACKAGES]);
  if (r.status !== 0) die('pip install of bridge dependencies failed — see output above.');
  log('Python environment ready.');
}

function sha256File(filePath) {
  return new Promise((resolve, reject) => {
    const hash = crypto.createHash('sha256');
    const stream = fs.createReadStream(filePath);
    stream.on('data', (chunk) => hash.update(chunk));
    stream.on('end', () => resolve(hash.digest('hex')));
    stream.on('error', reject);
  });
}

function readBundleStamp() {
  try {
    return JSON.parse(fs.readFileSync(BUNDLE_STAMP, 'utf8'));
  } catch {
    return null;
  }
}

function writeBundleStamp(bundleHash, shellHash) {
  try {
    const st = fs.statSync(SHELL);
    const data = {
      bundle_version: BUNDLE_VERSION,
      bundle_sha256: bundleHash,
      shell_sha256: shellHash,
      shell_size: st.size,
      shell_mtime_ms: Math.floor(st.mtimeMs),
      verified_at: new Date().toISOString(),
    };
    const tmp = `${BUNDLE_STAMP}.tmp.${process.pid}`;
    fs.writeFileSync(tmp, JSON.stringify(data, null, 2) + '\n');
    fs.renameSync(tmp, BUNDLE_STAMP);
  } catch {}
}

function download(url, dest, redirects = 0) {
  return new Promise((resolve, reject) => {
    if (redirects > 5) return reject(new Error('too many redirects'));
    const transport = url.startsWith('https:') ? https : http;
    transport.get(url, (res) => {
      if (res.statusCode >= 300 && res.statusCode < 400 && res.headers.location) {
        res.resume();
        return resolve(download(res.headers.location, dest, redirects + 1));
      }
      if (res.statusCode !== 200) {
        res.resume();
        return reject(new Error(`download failed: HTTP ${res.statusCode} for ${url}`));
      }
      const total = parseInt(res.headers['content-length'] || '0', 10);
      let seen = 0, lastPct = -1;
      const out = fs.createWriteStream(dest);
      res.on('data', (chunk) => {
        seen += chunk.length;
        if (total) {
          const pct = Math.floor((seen / total) * 100);
          if (pct >= lastPct + 10) { lastPct = pct; log(`browser bundle: ${pct}%`); }
        }
      });
      res.pipe(out);
      out.on('finish', () => out.close(resolve));
      out.on('error', reject);
    }).on('error', reject);
  });
}

async function verifyInstalledShell() {
  const st = fs.statSync(SHELL);
  const stamp = readBundleStamp();
  const forceVerify = ['1', 'true', 'yes'].includes(
    (process.env.GLAZYR_VERIFY_SHELL || '').toLowerCase());
  if (!forceVerify && stamp &&
      stamp.bundle_sha256 === BUNDLE_SHA256 &&
      stamp.shell_size === st.size &&
      stamp.shell_mtime_ms === Math.floor(st.mtimeMs)) {
    return;
  }
  const actualShell = await sha256File(SHELL);
  if (!HAS_CUSTOM_BUNDLE && actualShell !== PINNED_SHELL_SHA256) {
    die(`installed headless_shell checksum mismatch at ${SHELL}: ` +
        `expected sha256=${PINNED_SHELL_SHA256}, got sha256=${actualShell} ` +
        '(refusing to launch corrupt or tampered browser binary; remove ' +
        `${BROWSER_DIR} to re-download).`);
  }
  if (stamp && stamp.shell_sha256 && actualShell !== stamp.shell_sha256) {
    die(`installed headless_shell checksum mismatch at ${SHELL}: ` +
        `expected sha256=${stamp.shell_sha256}, got sha256=${actualShell} ` +
        '(refusing to launch modified browser binary).');
  }
  writeBundleStamp(BUNDLE_SHA256, actualShell);
}

async function ensureBrowser() {
  if (fs.existsSync(SHELL)) {
    await verifyInstalledShell();
    return;
  }
  log('first run: downloading the Glazyr browser bundle (~100 MB) from', BUNDLE_URL);
  fs.mkdirSync(BROWSER_DIR, { recursive: true });
  const tmp = path.join(HOME, `bundle-${process.pid}.tar.xz`);
  await download(BUNDLE_URL, tmp).catch((e) => {
    try { fs.unlinkSync(tmp); } catch {}
    die(e.message);
  });
  // v0.3.6 (#5): verify downloaded bundle against its pinned SHA-256 hash
  const actual = await sha256File(tmp).catch((e) => {
    try { fs.unlinkSync(tmp); } catch {}
    die(`failed to hash downloaded bundle: ${e.message}`);
  });
  if (actual !== BUNDLE_SHA256) {
    try { fs.unlinkSync(tmp); } catch {}
    die(`browser bundle checksum mismatch for ${BUNDLE_URL}: ` +
        `expected sha256=${BUNDLE_SHA256}, got sha256=${actual} ` +
        '(refusing to extract partial, corrupt, or tampered bundle).');
  }
  log(`browser bundle checksum verified (sha256=${actual.slice(0, 12)}...).`);
  const r = run('tar', ['-xJf', tmp, '-C', BROWSER_DIR, '--strip-components=1']);
  try { fs.unlinkSync(tmp); } catch {}
  if (r.status !== 0 || !fs.existsSync(SHELL)) {
    die('browser bundle extraction failed (needs tar with xz support).');
  }
  fs.chmodSync(SHELL, 0o755);
  const shellHash = await sha256File(SHELL);
  if (!HAS_CUSTOM_BUNDLE && shellHash !== PINNED_SHELL_SHA256) {
    try { fs.unlinkSync(SHELL); } catch {}
    die(`extracted headless_shell checksum mismatch: ` +
        `expected sha256=${PINNED_SHELL_SHA256}, got sha256=${shellHash}.`);
  }
  writeBundleStamp(actual, shellHash);
  log('browser bundle ready.');
}

// ---------- process & kill record helpers (v0.3.6 #3, #4) ----------

function readResident() {
  try {
    return JSON.parse(fs.readFileSync(RES_JSON, 'utf8'));
  } catch {
    return null;
  }
}

function pidAlive(pid) {
  if (!pid) return false;
  try {
    process.kill(pid, 0);
    // Treat zombies as dead so death confirmation doesn't hang on unreaped children.
    try {
      const stat = fs.readFileSync(`/proc/${pid}/stat`, 'utf8');
      const state = stat.slice(stat.lastIndexOf(')') + 2).split(' ')[0];
      if (state === 'Z') return false;
    } catch {}
    return true;
  } catch {
    return false;
  }
}

function readCmdlineArgs(pid) {
  try {
    return fs.readFileSync(`/proc/${pid}/cmdline`, 'utf8').split('\0').filter(Boolean);
  } catch {
    return [];
  }
}

// Is `pid` really a Glazyr bridge? Guards against pid reuse after a
// crash - we only ever reclaim/kill a process we can identify.
function pidIsBridge(pid) {
  return readCmdlineArgs(pid).some((a) => a.includes('glazyr_mcp'));
}

function pidIsBrowser(pid) {
  return readCmdlineArgs(pid).some((a) => a.includes('headless_shell'));
}

function epochOf(pid) {
  if (!pid) return null;
  try {
    const stat = fs.readFileSync(`/proc/${pid}/stat`, 'utf8');
    const start = stat.slice(stat.lastIndexOf(')') + 2).split(' ')[19];
    return start ? `${pid}.${start}` : null;
  } catch {
    return null;
  }
}

function browserPidsForPort(port) {
  let pids = [];
  try { pids = fs.readdirSync('/proc').filter((p) => /^\d+$/.test(p)); } catch { return []; }
  const portRe = new RegExp(`(?:^|\\s)--remote-debugging-port=${port}(?:$|\\s)`);
  const info = new Map();
  const roots = new Set();
  for (const p of pids) {
    const pid = parseInt(p, 10);
    if (!pidAlive(pid)) continue;
    const args = readCmdlineArgs(pid);
    if (!args.some((a) => a.includes('headless_shell'))) continue;
    let ppid = 0, pgid = 0;
    try {
      const parts = fs.readFileSync(`/proc/${pid}/stat`, 'utf8').slice(
        fs.readFileSync(`/proc/${pid}/stat`, 'utf8').lastIndexOf(')') + 2).split(' ');
      ppid = parseInt(parts[1], 10) || 0;
      pgid = parseInt(parts[2], 10) || 0;
    } catch {}
    info.set(pid, { ppid, pgid, args });
    if (portRe.test(args.join(' '))) roots.add(pid);
  }
  if (!roots.size) return [];
  const rootPgids = new Set();
  for (const r of roots) {
    const e = info.get(r);
    if (e && e.pgid) rootPgids.add(e.pgid);
  }
  const matched = new Set(roots);
  let changed = true;
  while (changed) {
    changed = false;
    for (const [pid, e] of info.entries()) {
      if (matched.has(pid)) continue;
      if (matched.has(e.ppid) || (e.pgid && rootPgids.has(e.pgid))) {
        matched.add(pid);
        changed = true;
      }
    }
  }
  return [...matched].filter(pidAlive);
}

function writeKillRecord(reason, killedPids, browserPids) {
  try {
    fs.mkdirSync(HOME, { recursive: true });
    const all = [...killedPids, ...browserPids];
    const confirmed = all.every((x) => Boolean(x.confirmed_dead));
    const rec = {
      version: VERSION,
      ts: new Date().toISOString(),
      launcher_pid: process.pid,
      home: HOME,
      cdp_port: CDP_PORT,
      reason,
      killed_pids: killedPids,
      browser_pids: browserPids,
      confirmed,
    };
    const tmp = `${KILL_RECORD}.tmp.${process.pid}`;
    fs.writeFileSync(tmp, JSON.stringify(rec, null, 2) + '\n');
    fs.renameSync(tmp, KILL_RECORD);
    return rec;
  } catch (e) {
    log('warning: failed to write kill record:', e.message);
    return null;
  }
}

function readAndVerifyKillRecord() {
  try {
    const rec = JSON.parse(fs.readFileSync(KILL_RECORD, 'utf8'));
    if (!rec || typeof rec !== 'object') return null;
    const stillAlive = [];
    for (const entry of [...(rec.killed_pids || []), ...(rec.browser_pids || [])]) {
      const pid = entry && entry.pid;
      if (pid && pidAlive(pid)) {
        const curEpoch = epochOf(pid);
        if (entry.epoch && curEpoch && entry.epoch !== curEpoch) continue;
        if (pidIsBridge(pid) || pidIsBrowser(pid)) stillAlive.push(pid);
      }
    }
    rec.still_alive = stillAlive;
    rec.verified_dead = Boolean(rec.confirmed) && stillAlive.length === 0;
    return rec;
  } catch {
    return null;
  }
}

function heartbeatFresh() {
  try {
    const st = fs.statSync(RES_HB);
    return (Date.now() - st.mtimeMs) < HB_MAX_AGE_MS;
  } catch {
    return false;
  }
}

// v0.3.4 version handshake. The resident answers `glazyr/handshake`
// in its protocol shield (before the MCP SDK sees the line) with its
// version and pid. A pre-0.3.4 resident answers -32601: no handshake,
// which counts as a different version. Resolves {version, pid, cdp_port},
// {legacy: true}, or null (unreachable).
function handshake(timeoutMs = 2000) {
  return new Promise((resolve) => {
    const s = net.connect(RES_SOCK);
    let buf = '';
    let settled = false;
    const done = (v) => {
      if (settled) return;
      settled = true;
      try { s.destroy(); } catch {}
      resolve(v);
    };
    s.setTimeout(timeoutMs);
    s.once('connect', () => {
      s.write(JSON.stringify({ jsonrpc: '2.0', id: 'glazyr-handshake',
                               method: 'glazyr/handshake' }) + '\n');
    });
    s.on('data', (d) => {
      buf += d.toString();
      const i = buf.indexOf('\n');
      if (i < 0) return;
      try {
        const m = JSON.parse(buf.slice(0, i));
        if (m.result && m.result.version) {
          done({ version: String(m.result.version), pid: m.result.pid,
                 cdp_port: m.result.cdp_port });
        } else {
          done({ legacy: true });
        }
      } catch {
        done(null);
      }
    });
    s.once('timeout', () => done(null));
    s.once('error', () => done(null));
    s.once('close', () => done(null));
  });
}

async function residentStatus() {
  const info = readResident();
  const basic = info && info.pid && pidAlive(info.pid) && pidIsBridge(info.pid) &&
    heartbeatFresh() && (!info.sock || info.sock === RES_SOCK);
  const hs = await handshake();
  if (!hs) return { state: 'down', pid: info && info.pid };
  if (hs.legacy) {
    return { state: 'mismatch', pid: info && info.pid,
             version: `${(info && info.version) || 'unknown'} (pre-0.3.4, no handshake)` };
  }
  if (hs.version !== VERSION) return { state: 'mismatch', pid: hs.pid, version: hs.version };
  if (hs.cdp_port != null && Number(hs.cdp_port) !== CDP_PORT) {
    return { state: 'mismatch', pid: hs.pid, version: `${hs.version} (port ${hs.cdp_port})` };
  }
  if (!basic) return { state: 'down', pid: hs.pid };
  return { state: 'healthy', pid: hs.pid, version: hs.version };
}

async function residentHealthy() {
  return (await residentStatus()).state === 'healthy';
}

// Residents serving this HOME + CDP_PORT, found by /proc scan.
function residentsForHome(ignoreAge = false) {
  const out = [];
  let pids = [];
  try { pids = fs.readdirSync('/proc').filter((p) => /^\d+$/.test(p)); } catch { return out; }
  let clkTck = 100;
  let boot = 0;
  try {
    const up = parseFloat(fs.readFileSync('/proc/uptime', 'utf8').split(' ')[0]);
    boot = Date.now() / 1000 - up;
  } catch {}
  for (const p of pids) {
    const pid = parseInt(p, 10);
    if (pid === process.pid) continue;
    try {
      const cmd = fs.readFileSync(`/proc/${p}/cmdline`, 'utf8');
      if (!cmd.includes('glazyr_mcp') || !cmd.includes('--resident')) continue;
      const env = fs.readFileSync(`/proc/${p}/environ`, 'utf8').split('\0');
      const get = (k) => { const e = env.find((x) => x.startsWith(k + '=')); return e ? e.slice(k.length + 1) : null; };
      const home = get('GLAZYR_HOME') || path.join(get('HOME') || os.homedir(), '.glazyr');
      if (path.resolve(home) !== path.resolve(HOME)) continue;
      const procPort = parseInt(get('GLAZYR_CDP_PORT') || get('GLAZYR_DEBUG_PORT') || '9224', 10);
      if (procPort !== CDP_PORT) continue;
      if (!ignoreAge) {
        const stat = fs.readFileSync(`/proc/${p}/stat`, 'utf8');
        const start = parseInt(stat.slice(stat.lastIndexOf(')') + 2).split(' ')[19], 10) / clkTck;
        const ageMs = boot ? (Date.now() / 1000 - (boot + start)) * 1000 : Infinity;
        if (ageMs <= RES_START_TIMEOUT_MS) continue;
      }
      out.push(pid);
    } catch {}
  }
  return out;
}

async function stopPid(pid, why, role = 'resident') {
  if (!pid || !pidAlive(pid)) return null;
  if (role === 'resident' && !pidIsBridge(pid)) return null;
  if (role === 'browser' && !pidIsBrowser(pid)) return null;
  const epoch = epochOf(pid);
  log(`stopping ${role} pid ${pid} (${why})`);
  let signal = 'SIGTERM';
  try { process.kill(pid, 'SIGTERM'); } catch {}
  const t0 = Date.now();
  while (pidAlive(pid) && Date.now() - t0 < 3000) {
    await new Promise((r) => setTimeout(r, 100));
  }
  if (pidAlive(pid)) {
    signal = 'SIGKILL';
    try { process.kill(pid, 'SIGKILL'); } catch {}
    const t1 = Date.now();
    while (pidAlive(pid) && Date.now() - t1 < 3000) {
      await new Promise((r) => setTimeout(r, 100));
    }
  }
  return { pid, epoch, role, signal, confirmed_dead: !pidAlive(pid) };
}

function probeCdp(port, timeoutMs = 800) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (v) => { if (!settled) { settled = true; resolve(v); } };
    const req = http.get({ host: '127.0.0.1', port, path: '/json/version', timeout: timeoutMs }, (res) => {
      res.resume();
      done(res.statusCode >= 200 && res.statusCode < 300);
    });
    req.on('timeout', () => { try { req.destroy(); } catch {} done(false); });
    req.on('error', () => done(false));
  });
}

function portOwnerBridges(port) {
  const owners = new Set();
  let pids = [];
  try { pids = fs.readdirSync('/proc').filter((p) => /^\d+$/.test(p)); } catch { return []; }
  for (const p of pids) {
    const pid = parseInt(p, 10);
    if (pid === process.pid || !pidAlive(pid) || !pidIsBridge(pid)) continue;
    try {
      const env = fs.readFileSync(`/proc/${p}/environ`, 'utf8').split('\0');
      const get = (k) => { const e = env.find((x) => x.startsWith(k + '=')); return e ? e.slice(k.length + 1) : null; };
      const procPort = parseInt(get('GLAZYR_CDP_PORT') || get('GLAZYR_DEBUG_PORT') || '9224', 10);
      if (procPort === port) owners.add(pid);
    } catch {}
  }
  for (const bpid of browserPidsForPort(port)) {
    try {
      const stat = fs.readFileSync(`/proc/${bpid}/stat`, 'utf8');
      const ppid = parseInt(stat.slice(stat.lastIndexOf(')') + 2).split(' ')[1], 10);
      if (ppid && pidAlive(ppid) && pidIsBridge(ppid)) owners.add(ppid);
    } catch {}
  }
  return [...owners];
}

function tcpPortInUse(port) {
  return new Promise((resolve) => {
    const srv = net.createServer();
    srv.once('error', () => resolve(true));
    srv.once('listening', () => { srv.close(() => resolve(false)); });
    srv.listen(port, '127.0.0.1');
  });
}

async function findFreeCdpPort(startPort = 9225) {
  for (let p = startPort; p < startPort + 200 && p <= 65535; p++) {
    if (browserPidsForPort(p).length > 0) continue;
    if (portOwnerBridges(p).length > 0) continue;
    if (await probeCdp(p, 250)) continue;
    if (await tcpPortInUse(p)) continue;
    return p;
  }
  return startPort;
}

async function discoverExistingPortInHome() {
  if (EXPLICIT_CDP_PORT) return false;
  let files = [];
  try { files = fs.readdirSync(HOME); } catch { return false; }
  const savedPort = CDP_PORT;
  for (const f of files) {
    const m = /^resident-(\d+)\.json$/.exec(f);
    if (!m) continue;
    const p = parseInt(m[1], 10);
    if (!Number.isInteger(p) || p === savedPort) continue;
    setCdpPort(p);
    const st = await residentStatus();
    if (st.state === 'healthy') return true;
  }
  setCdpPort(savedPort);
  return false;
}

async function ensurePortSafeOrSwitch() {
  const remainingBrowsers = browserPidsForPort(CDP_PORT);
  const owners = portOwnerBridges(CDP_PORT);
  if (!remainingBrowsers.length && !owners.length) return false;
  const cdpUp = await probeCdp(CDP_PORT, 800);
  if (owners.length > 0 && (cdpUp || !remainingBrowsers.length)) {
    const alt = await findFreeCdpPort(CDP_PORT === 9224 ? 9225 : CDP_PORT + 1);
    log(`CDP port ${CDP_PORT} is owned by live bridge pid ${owners[0]}${cdpUp ? ' and CDP answers' : ''}; taking alternate port ${alt} instead of killing`);
    setCdpPort(alt);
    return true;
  }
  return false;
}

async function reclaimResident(status, ignoreAge = false) {
  const info = readResident();
  const why = (status && status.reason) || (status && status.state === 'mismatch'
    ? `version ${status.version}, launcher is ${VERSION}` : 'stale or unreachable');
  const pids = new Set([info && info.pid, status && status.pid, ...residentsForHome(ignoreAge)]);
  const killedPids = [];
  for (const pid of pids) {
    const rec = await stopPid(pid, why, 'resident');
    if (rec) killedPids.push(rec);
  }
  // v0.3.7 (Item 4): before stopping a browser judged "stale or unreachable",
  // probe its CDP endpoint AND check whether an owning bridge is alive.
  // If owner is alive and CDP answers, do NOT kill — take an alternate port.
  const remainingBrowsers = browserPidsForPort(CDP_PORT);
  const owners = portOwnerBridges(CDP_PORT);
  if (remainingBrowsers.length > 0 || owners.length > 0) {
    const cdpUp = await probeCdp(CDP_PORT, 800);
    if (owners.length > 0 && (cdpUp || !remainingBrowsers.length)) {
      if (!ignoreAge) {
        const alt = await findFreeCdpPort(CDP_PORT === 9224 ? 9225 : CDP_PORT + 1);
        log(`CDP port ${CDP_PORT} is owned by live bridge pid ${owners[0]}${cdpUp ? ' and CDP answers' : ''}; taking alternate port ${alt} instead of killing`);
        setCdpPort(alt);
        return null;
      }
      for (const f of [RES_SOCK, RES_JSON, RES_HB]) {
        try { fs.unlinkSync(f); } catch {}
      }
      return killedPids.length ? writeKillRecord(why, killedPids, []) : null;
    }
  }
  // Confirm any surviving browser processes on this port are stopped when owner is dead or CDP is unreachable
  const browserPids = [];
  for (const bpid of browserPidsForPort(CDP_PORT)) {
    const rec = await stopPid(bpid, why, 'browser');
    if (rec) browserPids.push(rec);
  }
  for (const f of [RES_SOCK, RES_JSON, RES_HB]) {
    try { fs.unlinkSync(f); } catch {}
  }
  if (killedPids.length || browserPids.length || ignoreAge) {
    const rec = writeKillRecord(why, killedPids, browserPids);
    if (rec && !rec.confirmed) {
      log('warning: kill record reports unconfirmed death:', JSON.stringify(rec));
    }
    return rec;
  }
  return null;
}

async function startResident() {
  fs.mkdirSync(HOME, { recursive: true });
  // v0.3.6 (#3): verify any prior kill record before starting a replacement resident
  const kr = readAndVerifyKillRecord();
  if (kr && !kr.verified_dead) {
    log('prior kill record unconfirmed; finishing cleanup before resume:', kr.still_alive);
    for (const pid of kr.still_alive) {
      const role = pidIsBrowser(pid) ? 'browser' : 'resident';
      await stopPid(pid, 'confirm prior kill before resume', role);
    }
    if (!(portOwnerBridges(CDP_PORT).length > 0 && await probeCdp(CDP_PORT, 800))) {
      const stillB = browserPidsForPort(CDP_PORT);
      for (const bpid of stillB) await stopPid(bpid, 'confirm prior kill before resume', 'browser');
    }
    writeKillRecord('confirmed_before_resume',
      (kr.killed_pids || []).map((x) => ({ ...x, confirmed_dead: !pidAlive(x.pid) })),
      (kr.browser_pids || []).map((x) => ({ ...x, confirmed_dead: !pidAlive(x.pid) })));
  }
  const logFd = fs.openSync(RES_LOG, 'a');
  const child = spawn(VENV_PY, [BRIDGE, '--resident'], {
    detached: true,
    stdio: ['ignore', logFd, logFd],
    env: { ...process.env, GLAZYR_SHELL: SHELL, GLAZYR_CDP_PORT: String(CDP_PORT) },
  });
  child.on('error', () => {});
  child.unref();
  fs.closeSync(logFd);
  const t0 = Date.now();
  while (Date.now() - t0 < RES_START_TIMEOUT_MS) {
    if (await residentHealthy()) return true;
    await new Promise((r) => setTimeout(r, 250));
  }
  return false;
}

function attachRelay() {
  return new Promise((resolve) => {
    const sock = net.connect(RES_SOCK);
    let settled = false;
    const done = (code) => {
      if (settled) return;
      settled = true;
      try { sock.destroy(); } catch {}
      resolve(code);
    };
    sock.once('error', (e) => {
      log('resident connection failed:', e.message);
      done(1);
    });
    sock.once('connect', () => {
      process.stdin.pipe(sock);
      sock.pipe(process.stdout);
    });
    sock.once('close', () => done(0));
    process.stdin.once('end', () => { try { sock.end(); } catch {} });
    for (const sig of ['SIGINT', 'SIGTERM']) {
      process.on(sig, () => done(0));
    }
  });
}

async function runResident() {
  let status = await residentStatus();
  if (status.state === 'down' && await discoverExistingPortInHome()) {
    status = await residentStatus();
  }
  if (status.state === 'healthy') {
    const code = await attachRelay();
    if (code === 0) return true;
    log('resident attach failed; restarting resident');
    status = { state: 'down', pid: status.pid };
  } else if (status.state === 'mismatch') {
    log(`resident bridge is version ${status.version} (pid ${status.pid}); ` +
        `this launcher is ${VERSION} - not attaching across versions, replacing it`);
  }
  await reclaimResident(status);
  if (!(await startResident())) return false;
  const code = await attachRelay();
  return code === 0;
}

async function runPrivate() {
  await ensurePortSafeOrSwitch();
  return new Promise((resolve) => {
    const child = spawn(VENV_PY, [BRIDGE], {
      stdio: 'inherit',
      env: { ...process.env, GLAZYR_SHELL: SHELL, GLAZYR_CDP_PORT: String(CDP_PORT) },
    });
    let killing = false;
    const onSig = async (sig) => {
      if (killing) return;
      killing = true;
      const killedPids = [];
      if (child.pid && pidAlive(child.pid)) {
        const childEpoch = epochOf(child.pid);
        try { child.kill(sig); } catch {}
        const t0 = Date.now();
        while (pidAlive(child.pid) && Date.now() - t0 < 2000) {
          await new Promise((r) => setTimeout(r, 100));
        }
        if (pidAlive(child.pid)) {
          try { process.kill(child.pid, 'SIGKILL'); } catch {}
          const t1 = Date.now();
          while (pidAlive(child.pid) && Date.now() - t1 < 2000) {
            await new Promise((r) => setTimeout(r, 100));
          }
        }
        killedPids.push({ pid: child.pid, epoch: childEpoch, role: 'private_bridge', signal: sig,
                          confirmed_dead: !pidAlive(child.pid) });
      }
      const browserPids = [];
      if (!(portOwnerBridges(CDP_PORT).length > 0 && await probeCdp(CDP_PORT, 800))) {
        for (const bpid of browserPidsForPort(CDP_PORT)) {
          const rec = await stopPid(bpid, `private launcher ${sig}`, 'browser');
          if (rec) browserPids.push(rec);
        }
      }
      writeKillRecord(`launcher_${sig.toLowerCase()}`, killedPids, browserPids);
      resolve(128 + (sig === 'SIGINT' ? 2 : 15));
    };
    for (const sig of ['SIGINT', 'SIGTERM']) {
      process.on(sig, () => { onSig(sig); });
    }
    child.on('exit', (code, signal) => {
      if (killing) return;
      if (signal) process.kill(process.pid, signal);
      resolve(code == null ? 1 : code);
    });
    child.on('error', (e) => { die(`failed to start bridge: ${e.message}`); resolve(1); });
  });
}

async function main() {
  checkPlatform();
  // v0.3.6 (#3): explicit kill command for resume/lifecycle workflows
  if (process.argv.includes('--kill')) {
    await discoverExistingPortInHome();
    const rec = await reclaimResident({ state: 'down', reason: 'launcher_kill' }, true);
    const verified = readAndVerifyKillRecord();
    const ok = Boolean(verified && verified.verified_dead);
    log(`kill record written to ${KILL_RECORD} (confirmed=${ok})`);
    process.exit(ok ? 0 : 1);
  }
  ensureVenv();
  await ensureBrowser();
  if (!RESIDENT_OFF) {
    try {
      if (await runResident()) process.exit(0);
      log('resident bridge unavailable; falling back to a private bridge');
    } catch (e) {
      log('resident bridge error:', e.message, '; falling back to a private bridge');
    }
  }
  process.exit(await runPrivate());
}

main().catch((e) => die(e.message));
