#!/usr/bin/env python3
"""Glazyr MCP bridge v0.3.4.

v0.3.4: Glazyr Trace (TRACE_FORMAT.md v1, Draft v0.4). Every client
attach is a trace session; reads, write-ahead actions and their
outcomes (with provenance), invalidations of bridge-asserted state and
producer freshness transitions are appended to a local hash-chained
JSONL file under ~/.glazyr/traces. The glazyr_trace tool reads it back
(summary / tail / failures / url / since / verify / note). Two 0.3.3
bug fixes ride along: a dead producer's overlay (typed values) no
longer survives into the fresh browser, and password values are never
echoed back in peeks (or written to the trace).

v0.3.3: two resident-mode survival fixes, both about the newest
clients. (1) The resident daemonizes at startup (fork + setsid):
some clients (mcporter 0.17.x) retire their whole process tree on
transport close, and the resident - spawned by the launcher - used
to sit in that tree and got SIGTERM'd with it, taking page state
along. Orphaned to init, no client's tree contains it now.
(2) A protocol shield classifies every raw socket line before the
MCP SDK sees it: unknown methods (e.g. the new-protocol
server/discover) get a well-formed JSON-RPC -32601 instead of a
pydantic validation failure inside the session, unknown
notifications are dropped, malformed lines get -32700 / -32600,
and a session that ends in an exception closes only its own
connection - the resident keeps serving.

v0.3.2: resident mode (--resident) - one bridge per machine serves
every client over a Unix socket under ~/.glazyr, so per-call clients
(mcporter and friends) keep page state between invocations; the
launcher attaches stdio to the socket. Plus producer liveness: reads
verify the browser producer is alive before serving, and a dead
producer yields an explicit GLAZYR_PRODUCER_DEAD error and one
respawn - stale state is never served as live (the Nov 21 wedge).

(Original v0.2.3 notes follow.)

An MCP server (stdio) that gives an agent the Glazyr browser:
- reads page state from the semantic shared-memory region the patched
  headless_shell producer writes (microsecond reads, filtered by
  glazyr_filter),
- acts via CDP Input events at the geometry the proto carries for each
  node (v0 action path; the in-renderer PerformAction channel is the
  follow-on),
- meters tokens served.

v0.2 (from two independent dogfood reports, Nov 21): unchanged-state
stubs, compact acks on non-navigating clicks, a bridge-asserted action
overlay (typed values / CHECKED), URL+title headers, level control on
navigate/click/scroll, glazyr_find + glazyr_peek_subtree, read latency
in the footer, a desktop user-agent, and stale node-id re-resolution.

v0.2.3 (from the Nov 21 four-client dogfood): the CDP command channel
binds to the page target the state channel is writing for - never
"first page in the list" - so a second tab can no longer split the
channels and stall every navigate behind a frozen page; a navigate
that cannot be confirmed against the state channel retries once on a
relaunched browser and then fails honestly instead of serving the
previous page; status reports page-target count, channel agreement,
and state age; find matches heading text and the page title.

Runs inside WSL on the workstation, next to the browser. The client
(Claude Code / Codex / any MCP client) spawns it over stdio.
"""
import contextvars, fcntl, hashlib, itertools, json, os, re, struct, subprocess, sys, threading, time, urllib.request
from urllib.parse import urlparse

def _package_version():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               '..', 'package.json'), encoding='utf-8') as f:
            return str(json.load(f).get('version', 'unknown'))
    except Exception:
        return 'unknown'

# The bridge's own version - read from package.json at runtime (v0.3.7).
VERSION = _package_version()

# FastMCP's settings read .env from the CWD; pin CWD to the bridge dir so
# any client's working directory can't break startup.
os.chdir(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import glazyr_filter as gf
from glazyr_filter import cq, T

# Glazyr Trace (v0.3.4). The writer needs a conformant RFC 8785
# implementation; without it tracing is off (and glazyr_trace says
# so) - the browser tools are unaffected.
try:
    import glazyr_trace as gt
    _TRACE_UNAVAILABLE = None
except Exception as _e:  # ImportError for rfc8785, most likely
    gt = None
    _TRACE_UNAVAILABLE = f'{type(_e).__name__}: {_e}'

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

SHELL = os.environ.get("GLAZYR_SHELL", "/root/chromium/src/out/Default/headless_shell")
SEM_SIZE = 4 * 1024 * 1024
HDR = 144
def _parse_cdp_port():
    raw = os.environ.get('GLAZYR_CDP_PORT') or os.environ.get('GLAZYR_DEBUG_PORT') or '9224'
    try:
        port = int(str(raw).strip())
        if 1 <= port <= 65535:
            return port
    except (TypeError, ValueError):
        pass
    raise ValueError(f'Invalid GLAZYR_CDP_PORT / GLAZYR_DEBUG_PORT: {raw!r}')

CDP_PORT = _parse_cdp_port()
# Desktop UA for the same Chromium version: headless_shell's default
# HeadlessChrome UA is a bot-detection signal (both dogfood agents were
# throttled by Hacker News). Whether this lifts the throttle is a test,
# recorded in the dogfood notes either way.
USER_AGENT = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36')

mcp = FastMCP("glazyr")
mcp._mcp_server.version = _package_version()

_state = {
    'browser': None,      # subprocess.Popen
    'ws': None,           # CDP websocket
    'bound_target': None, # CDP target id the ws is bound to (v0.2.3)
    'cdp_id': 0,
    'seq': 0,
    'seq_at': 0,          # wall time when seq last advanced (v0.2.3)
    'apc': None,          # last parsed AnnotatedPageContent
    'nodes': {},          # dom_id -> ContentNode
    'sigs': {},           # dom_id -> identity signature (current page)
    'prev_sigs': {},      # dom_id -> signature (previous page, for re-resolution)
    'overlay': {},        # dom_id -> {kind: annotation} bridge-asserted actions
    'overlay_version': 0,
    'last_served': None,  # (seq, level, overlay_version) of last full peek
    'session_last_served': {},  # v0.3.7: session -> {doc_key, state_hash, seq, level, overlay_version}
    'doc_key': None,      # main_frame_data.document_identifier of current state
    'page_url': '',
    'page_title': '',
    'served_history': [], # [{url, seq, sigs}] recent served states (stale-id intent)
    'last_error': None,   # last command-channel failure, for glazyr_status
    'tokens_served': 0,
    'reads': 0,
    'producer_died': None,  # v0.3.2: {url, seq, detail} of the last producer death
    'probe_cache': (0.0, None),  # v0.3.2: (checked_at, health dict)
    'resident': None,     # v0.3.2: resident-mode bookkeeping, when resident
    # v0.3.4 (trace):
    'epoch': None,        # producer identity of the state in hand ("pid.starttime")
    'assertions': {},     # (doc_key, dom_id, kind) -> {'n', 'desc'}: overlay entries by asserting action
    'trace_action': None, # n of the action event currently executing
    'nav_evidence': None, # how the last _navigate_attempt confirmed its landing
    'death_unreported': None,  # producer death found outside the guard; the next guarded call reports it
    # v0.3.6:
    'form_meta_key': None,     # (epoch, seq, id(apc)) cache key for CDP form metadata (#7)
    'form_meta': {},           # dom_id -> {'method', 'required', 'maxlength', 'pattern'}
    'dom_enabled_ws': None,    # ws object for which DOM.enable was already sent
}
_last_payload_pid = [None]   # producer pid behind the last read_payload()

# ---------- tokenizer (yardstick; falls back to chars/4) ----------
# v0.3.4: which branch was taken is recorded at import - every trace
# token figure names its tokenizer (TRACE_FORMAT: qualified numbers).
try:
    import tiktoken
    _enc = tiktoken.get_encoding('cl100k_base')
    def count_tokens(s):
        return len(_enc.encode(s))
    TOKENIZER = 'cl100k'
except Exception:
    def count_tokens(s):
        return max(1, len(s) // 4)
    TOKENIZER = 'chars/4'

# ---------- shared memory ----------
def _cmdline_args(pid):
    try:
        raw = open(f'/proc/{pid}/cmdline', 'rb').read()
        return [a.decode('utf-8', 'ignore') for a in raw.split(b'\x00') if a]
    except Exception:
        return []

def _is_our_port_shell(args):
    if not args:
        return False
    joined = ' '.join(args)
    if 'headless_shell' not in joined:
        return False
    return bool(re.search(rf'(?:^|\s)--remote-debugging-port={CDP_PORT}(?:$|\s)', joined))

def find_sem():
    """Locate this instance's producer shared-memory region (scoped to
    CDP_PORT so multiple Glazyr instances on one machine stay isolated).
    Returns (fd_path, producer_pid) or (None, None)."""
    for pid in [p for p in os.listdir('/proc') if p.isdigit()]:
        args = _cmdline_args(pid)
        if not _is_our_port_shell(args):
            continue
        fd_dir = f'/proc/{pid}/fd'
        try:
            fds = os.listdir(fd_dir)
        except Exception:
            continue
        for fd in fds:
            path = os.path.join(fd_dir, fd)
            try:
                if 'memfd' in os.readlink(path) and os.stat(path).st_size == SEM_SIZE:
                    return path, int(pid)
            except Exception:
                pass
    return None, None

def find_sem_fd():
    return find_sem()[0]

def read_payload():
    """Returns (seq, payload_bytes) or (0, None)."""
    path, pid = find_sem()
    _last_payload_pid[0] = pid
    if not path:
        return 0, None
    f = os.open(path, os.O_RDONLY)
    try:
        hdr = os.pread(f, HDR, 0)
        magic, _ver, seq, dsize = struct.unpack_from('<IIQI', hdr, 0)
        if magic != 0x53454D41 or seq < 1 or dsize == 0:
            return 0, None
        return seq, os.pread(f, dsize, HDR)
    finally:
        os.close(f)

def _sig_of(node, control_labels=None):
    """Identity signature for stale-id re-resolution: what a node IS,
    independent of its per-document DOM id.

    v0.3.6 (#1): includes descendant text (anchors and buttons keep their
    visible text in child TEXT nodes) and associated label/role so re-match
    works on re-rendering pages even when hrefs repeat or lack query stability."""
    a = node.content_attributes
    t = T.get(a.attribute_type)
    sig = {'type': t}
    if t == 'ANCHOR':
        sig['href'] = a.anchor_data.url
    elif t == 'FORM_CONTROL':
        fc = a.form_control_data
        sig['name'] = fc.field_name
        sig['fctype'] = cq.FormControlType.Name(fc.form_control_type)
    txt = gf.node_text(node).strip()
    if not txt and t in ('ANCHOR', 'FORM_CONTROL', 'HEADING', 'PARAGRAPH', 'LIST_ITEM', 'TABLE_CELL'):
        txt = gf.subtree_text(node, 80).strip()
    if txt:
        sig['text'] = txt[:80]
    did = a.common_ancestor_dom_node_id
    lbl = (a.label or '').strip()
    if not lbl and control_labels and did in control_labels:
        lbl = control_labels[did]
    if lbl:
        sig['label'] = lbl[:60]
    return sig

def _sig_strong(sig):
    if sig.get('href'):
        return True
    if sig.get('name'):
        return True
    if sig.get('label'):
        return True
    return len(sig.get('text', '')) >= 4

def _unwrap(v):
    return v.value if hasattr(v, 'value') else v

def refresh_apc():
    seq, payload = read_payload()
    if payload is None:
        return False
    # v0.3.4: a payload from a different producer than the state in
    # hand means that state's browser is dead - drop it (and say so on
    # the next guarded call) even when the newcomer's seq is equal.
    swap = _swap_detail(_last_payload_pid[0])
    if swap:
        _state['death_unreported'] = _drop_dead_state(swap, 'epoch') + _ALREADY_FRESH
    if seq != _state['seq'] or _state['apc'] is None:
        apc = cq.AnnotatedPageContent()
        apc.ParseFromString(payload)
        nodes = {}
        sigs = {}
        control_labels, _ = gf.collect_control_labels(apc.root_node)
        def rec(n):
            did = n.content_attributes.common_ancestor_dom_node_id
            if did:
                nodes[did] = n
                sigs[did] = _sig_of(n, control_labels)
            for c in n.children_nodes:
                rec(c)
        rec(apc.root_node)
        fd = apc.main_frame_data
        doc_key = _unwrap(fd.document_identifier) or None
        # A producer rewrite of the SAME document (same identifier) is
        # not a navigation: ids stay valid and bridge-asserted overlay
        # annotations still apply. Only a new document rotates history.
        same_doc = doc_key is not None and doc_key == _state['doc_key']
        if _state['apc'] is not None and seq != _state['seq'] and not same_doc:
            _state['prev_sigs'] = _state['sigs']
            _state['overlay'] = {}
            _state['overlay_version'] += 1
            _trace_drop_all('new_document')
        _state['epoch'] = _epoch_of(_last_payload_pid[0])
        _state['seq'] = seq
        _state['seq_at'] = time.time()
        _state['apc'] = apc
        _state['nodes'] = nodes
        _state['sigs'] = sigs
        _state['doc_key'] = doc_key
        _state['page_url'] = _unwrap(fd.url) or ''
        _state['page_title'] = _unwrap(fd.title) or ''
    return True

def wait_for_new_seq(old_seq, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        seq, _ = read_payload()
        if seq > old_seq:
            time.sleep(0.15)
            refresh_apc()
            return True
        if 0 < seq < old_seq:
            # Sequence went backwards: the shell restarted and its
            # producer counter reset. That is a state change too.
            time.sleep(0.5)
            refresh_apc()
            return True
        time.sleep(0.1)
    refresh_apc()
    return False

def _doc_ready_complete():
    """True iff document.readyState === 'complete' over CDP."""
    try:
        r = cdp('Runtime.evaluate', {
            'expression': 'document.readyState',
            'returnByValue': True,
        })
        return (r.get('result') or {}).get('value') == 'complete'
    except Exception:
        return False


def _wait_for_settle(quiet_ms=800, max_wait_ms=2500):
    """Poll until BOTH hold: document.readyState === 'complete' AND seq
    has not advanced for quiet_ms (max max_wait_ms). Refresh _state and
    return True if settled within max_wait_ms, False if max expired (v0.3.7)."""
    last_seq, _ = read_payload()
    if not last_seq:
        last_seq = _state['seq']
    now = time.monotonic()
    last_change = now
    deadline = now + (max_wait_ms / 1000.0)
    quiet_s = quiet_ms / 1000.0
    settled = False
    while True:
        now = time.monotonic()
        if (now - last_change) >= quiet_s and _doc_ready_complete():
            seq_recheck, _ = read_payload()
            if not seq_recheck or seq_recheck == last_seq:
                settled = True
                break
            last_seq = seq_recheck
            last_change = time.monotonic()
        if now >= deadline:
            break
        time.sleep(min(0.08, max(0.005, deadline - now)))
        seq, _ = read_payload()
        if seq and seq != last_seq:
            last_seq = seq
            last_change = time.monotonic()
    refresh_apc()
    return settled

# ---------- producer liveness (v0.3.2) ----------
def _pid_alive(pid):
    """True if pid exists and is not a zombie."""
    if not pid:
        return False
    try:
        with open(f'/proc/{pid}/stat', 'rb') as f:
            return f.read().rsplit(b')', 1)[1].split()[0] != b'Z'
    except Exception:
        return False

def _shell_pids():
    """PIDs of live headless_shell processes belonging to THIS instance's
    CDP_PORT (zombies excluded). Never touches headless_shell processes on
    other debug ports."""
    roots = set()
    popen = _state.get('browser')
    if popen is not None and _pid_alive(popen.pid):
        roots.add(popen.pid)
    proc_info = {}
    for p in os.listdir('/proc'):
        if not p.isdigit():
            continue
        pid = int(p)
        if not _pid_alive(pid):
            continue
        args = _cmdline_args(pid)
        if not args or not any('headless_shell' in a for a in args):
            continue
        try:
            st = open(f'/proc/{pid}/stat', 'rb').read().rsplit(b')', 1)[1].split()
            ppid = int(st[1])
            pgid = int(st[2])
        except Exception:
            ppid, pgid = 0, 0
        proc_info[pid] = (ppid, pgid, args)
        if _is_our_port_shell(args):
            roots.add(pid)
    if not roots:
        return []
    root_pgids = {proc_info[r][1] for r in roots if r in proc_info and proc_info[r][1]}
    matched = set(roots)
    changed = True
    while changed:
        changed = False
        for pid, (ppid, pgid, _args) in proc_info.items():
            if pid in matched:
                continue
            if ppid in matched or (pgid and pgid in root_pgids):
                matched.add(pid)
                changed = True
    return sorted(pid for pid in matched if _pid_alive(pid))

def _renderer_probe(timeout=3):
    """Ask the bound page's renderer to evaluate a trivial expression
    over a throwaway CDP websocket. A live-but-idle renderer answers
    in milliseconds; a dead renderer (the Nov 21 wedge: process alive,
    seq frozen, state served as live forever) times out or errors.
    Returns True (answered) / False (failed)."""
    try:
        import websocket
        # Single-shot target fetch (not _pick_page_target, whose retry
        # loop is built for command setup, not a 3s probe).
        targets = _cdp_targets() or []
        pages = [t for t in targets if t.get('type') == 'page']
        if not pages:
            return False
        page = next((t for t in pages
                     if t.get('url') == _state['page_url']), pages[0])
        ws = websocket.create_connection(page['webSocketDebuggerUrl'],
                                         timeout=timeout)
        try:
            ws.send(json.dumps({'id': 990001, 'method': 'Runtime.evaluate',
                                'params': {'expression': '1',
                                           'returnByValue': True}}))
            deadline = time.time() + timeout
            while time.time() < deadline:
                msg = json.loads(ws.recv())
                if msg.get('id') == 990001:
                    return 'result' in msg
            return False
        finally:
            ws.close()
    except Exception:
        return False

def producer_health(force=False):
    """Is the state producer (headless_shell) alive and answering?

    Returns {'status': 'live'|'dead'|'none', 'detail': str}.
    'none' = no producer has ever run in this bridge (nothing to
    protect). Positive results are cached briefly so reads stay fast;
    the renderer probe only runs when the state has been frozen long
    enough to suspect a wedged renderer."""
    now = time.time()
    checked_at, cached = _state['probe_cache']
    if not force and cached is not None and now - checked_at < 10:
        return cached
    health = _producer_health_uncached(now)
    _state['probe_cache'] = (now, health)
    _trace_health(health)
    return health

def _producer_health_uncached(now):
    popen = _state['browser']
    if popen is not None and popen.poll() is not None:
        return {'status': 'dead', 'via': 'popen',
                'detail': f'browser process (pid {popen.pid}) exited '
                          f'with code {popen.returncode}'}
    _path, sem_pid = find_sem()
    if sem_pid is None:
        if _state['seq'] > 0 or _state['apc'] is not None:
            return {'status': 'dead', 'via': 'memfd',
                    'detail': 'state region (memfd) is gone - the '
                              'producer process exited'}
        return {'status': 'none', 'via': 'scan', 'detail': 'no producer yet'}
    if not _pid_alive(sem_pid):
        return {'status': 'dead', 'via': 'pid',
                'detail': f'producer process (pid {sem_pid}) is gone'}
    # Producer process lives. An old seq alone is just an idle page
    # (checkpoint 7 honesty); only probe the renderer when the state
    # has been frozen long enough to suspect a wedge.
    seq_age = now - _state['seq_at'] if _state['seq_at'] else 0
    if _state['seq'] > 0 and seq_age > 45:
        if not _renderer_probe():
            return {'status': 'dead', 'via': 'probe',
                    'detail': f'producer (pid {sem_pid}) is alive but '
                              f'its renderer does not answer CDP '
                              f'(seq frozen at {_state["seq"]} for '
                              f'{int(seq_age)}s)'}
    return {'status': 'live', 'via': 'pid', 'detail': f'producer pid {sem_pid}'}

def _drop_dead_state(detail, via):
    """The state in hand belongs to a dead producer: record the death,
    drop the corpse's cached state - overlay included (v0.3.4 fix:
    0.3.3 kept it, so a dead browser's typed values / CHECKED marks were
    applied by DOM id to whatever page the fresh browser loaded) - and
    trace freshness dead + invalidation{producer_dead}. Returns the
    explicit error for the caller. Never relaunches by itself."""
    died_url, died_seq = gf.redact_url(_state['page_url']), _state['seq']
    _state['producer_died'] = {
        'url': died_url, 'seq': died_seq,
        'detail': detail, 'via': via,
        'ts': gt.now_ts() if gt is not None else time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'at': time.time(),
        'bridge_epoch': _BRIDGE_INFO['epoch'],
    }
    _state['last_error'] = f'GLAZYR_PRODUCER_DEAD: {detail}'
    _trace_health({'status': 'dead', 'via': via, 'detail': detail})
    _state['apc'] = None
    _state['nodes'] = {}
    _state['sigs'] = {}
    _state['seq'] = 0
    _state['doc_key'] = None
    _state['page_url'] = ''
    _state['page_title'] = ''
    _state['last_served'] = None
    _state['session_last_served'].clear()
    _state['probe_cache'] = (0.0, None)
    _state['epoch'] = None
    _state['overlay'] = {}
    _state['overlay_version'] += 1
    _trace_drop_all('producer_dead', detail=detail, always=True)
    return (f'Glazyr error GLAZYR_PRODUCER_DEAD: the browser died '
            f'({detail}). Its last state (url: {died_url or "(none)"}, '
            f'seq {died_seq}) was NOT served - it is gone, not stale '
            f'content presented as live.')

def _swap_detail(new_pid):
    """v0.3.4: producer identity is part of state identity. If the state
    in hand was written by a producer other than the one writing now,
    its browser is dead - whatever replaced it (ensure_browser's silent
    relaunch of a dead CDP endpoint, an external restart) and whatever
    seq the newcomer is at. Returns the death detail, or None."""
    if _state['apc'] is None or not _state['epoch'] or not new_pid:
        return None
    new_epoch = _epoch_of(new_pid)
    if new_epoch is None or new_epoch == _state['epoch']:
        return None
    return (f'the producer that wrote this state (epoch {_state["epoch"]}) '
            f'is gone; a different browser process (epoch {new_epoch}) is '
            f'now writing state')

_ALREADY_FRESH = ' A fresh browser is already running; call glazyr_navigate to continue.'

def _guard_state_fresh():
    """Read-path guard (v0.3.2): never serve a dead producer's state
    as live. Returns None when the state in hand may be served, or an
    explicit error string to return to the caller instead. On death:
    record it, drop the corpse's cached state, attempt ONE respawn -
    the caller still gets the error for this read, and the next read
    sees the fresh browser's real (empty) state. Failing loudly is
    the feature.

    v0.3.4: also catches the death 0.3.3 could not see - a browser
    already replaced before the guard ran (ensure_browser relaunches a
    dead CDP endpoint first, so producer_health saw the newcomer alive,
    and an equal seq let refresh_apc keep serving the corpse)."""
    pending = _state.pop('death_unreported', None)
    if pending:
        return pending
    if _state['apc'] is None and _state['seq'] == 0:
        return None
    swap = _swap_detail(find_sem()[1])
    if swap:
        return _drop_dead_state(swap, 'epoch') + _ALREADY_FRESH
    health = producer_health()
    if health['status'] != 'dead':
        return None
    msg = _drop_dead_state(health['detail'], health.get('via'))
    rn = _trace_action('relaunch_browser', cause='bridge_recovery')
    try:
        _force_relaunch()
        _trace_outcome(rn, 'asserted', status='ok')
    except Exception as e:
        _state['last_error'] += f'; respawn failed: {e}'
        _trace_outcome(rn, 'asserted', status='error',
                       error_class='relaunch_failed',
                       error=f'respawn failed: {e}')
    return msg + ' A fresh browser has been launched; call glazyr_navigate to continue.'

# ---------- Glazyr Trace (v0.3.4) ----------
# Session identity: one id per client attach (TRACE_FORMAT 5.1). The
# resident sets it per connection in handle(); the contextvar is
# inherited by the MCP session task and so by every tool call on that
# connection. A stdio (per-connection) bridge is one session.
_session_var = contextvars.ContextVar('glazyr_trace_session', default=None)
_session_seq = itertools.count(1)
_tracer_box = {'w': None, 'pid': None}
_tracer_lock = threading.Lock()
# Freshness transitions are judged from two threads (tool path and the
# resident heartbeat); lock order is always _fresh_lock -> writer lock.
_fresh_lock = threading.Lock()
_fresh = {'status': None, 'dead_epoch': None}
# Trace hooks must never change a tool's result: a hook that raises is
# counted and surfaced in glazyr_trace's footer, and the tool goes on.
_trace_errors = {'count': 0, 'last': None}


def _trace_safe(default=None):
    def deco(fn):
        def wrapped(*a, **kw):
            try:
                return fn(*a, **kw)
            except Exception as e:
                _trace_errors['count'] += 1
                _trace_errors['last'] = f'{fn.__name__}: {type(e).__name__}: {e}'
                return default(*a, **kw) if callable(default) else default
        wrapped.__name__ = fn.__name__
        wrapped.__doc__ = fn.__doc__
        return wrapped
    return deco

# Declared honestly (TRACE_FORMAT 9): only kinds and fields this
# emitter actually writes. No 'key' action exists in this bridge.
CAPABILITIES = {
    'kinds': ['session_start', 'state_read', 'action', 'action_outcome',
              'invalidation', 'freshness', 'note', 'session_end'],
    'fields': ['url', 'title', 'scope', 'state.epoch', 'state.seq',
               'doc_key', 'hashes', 'counts', 'level', 'stub', 'tokens',
               'read_ms', 'error', 'target.desc', 'target.requested_id',
               'target.id', 'target.id_scope', 'target.sig', 'value',
               'value_redacted', 'outcome.navigated', 'outcome.method',
               'outcome.new_url', 'outcome.new_doc_key', 'outcome.new_state',
               'outcome.error', 'outcome.error_class', 'continues', 'totals'],
}
# The current producer never reports form values back, so a fill can
# never be observed: every type outcome is asserted for its whole life
# and ends at an invalidation (TRACE_FORMAT 5.4).
FILLS_OBSERVABLE = False


def _instance():
    return f'glazyr-{os.getpid()}'


def _trace_dir():
    return os.environ.get('GLAZYR_TRACE_DIR') or os.path.join(
        _glazyr_home(), 'traces')


def _trace_off_reason():
    if gt is None:
        return f'tracing unavailable ({_TRACE_UNAVAILABLE})'
    if os.environ.get('GLAZYR_TRACE', '').lower() in ('0', 'off', 'false', 'no'):
        return 'tracing disabled by GLAZYR_TRACE'
    return None


def _tracer():
    """The instance's writer, created on first use. Keyed by pid: the
    resident daemonizes by fork after import, and the forked process
    is a new emitter instance with its own file."""
    if _trace_off_reason():
        return None
    with _tracer_lock:
        if _tracer_box['w'] is None or _tracer_box['pid'] != os.getpid():
            _tracer_box['w'] = gt.TraceWriter(
                _trace_dir(), _instance(),
                {'name': 'glazyr-bridge', 'version': VERSION},
                CAPABILITIES, stack='glazyr', tokenizer=TOKENIZER)
            _tracer_box['pid'] = os.getpid()
        return _tracer_box['w']


def _new_session_id():
    return f'{_instance()}.{next(_session_seq)}'


def _bridge_session():
    """Events the bridge emits on its own, outside any client call
    (heartbeat-detected producer death)."""
    return f'{_instance()}.bridge'


def _cur_session():
    s = _session_var.get()
    return s if s is not None else f'{_instance()}.stdio'


def _emit(kind, provenance, session=None, **fields):
    w = _tracer()
    if w is None:
        return None
    return w.append(session or _cur_session(), kind, provenance, fields)


def _epoch_of(pid):
    """Producer identity: pid + kernel start time. Changes iff the seq
    space resets (a new producer process starts its counter at 1)."""
    if not pid:
        return None
    try:
        with open(f'/proc/{pid}/stat', 'rb') as f:
            start = f.read().rsplit(b')', 1)[1].split()[19].decode()
        return f'{pid}.{start}'
    except Exception:
        return None

_BRIDGE_INFO = {'started_at': time.time(), 'epoch': _epoch_of(os.getpid())}


def _doc_key_str(dk):
    """The producer's document_identifier is a DocumentIdentifier
    message (not a scalar): its serialized_token is the identity."""
    if dk is None:
        return None
    if isinstance(dk, str):
        return dk or None
    tok = getattr(dk, 'serialized_token', None)
    if tok:
        return tok
    try:
        return dk.SerializeToString().hex() or None
    except Exception:
        return None


def _state_ref():
    if _state['seq'] > 0 and _state['epoch']:
        return {'epoch': _state['epoch'], 'seq': _state['seq']}
    return None


_digest_cache = {'key': None, 'val': None}


def _state_digests():
    """(hashes, counts) for the state in hand. hashes.state covers the
    canonical (unfiltered, overlay-free, header-free) serialization
    only - a bridge assertion or a ticking counter never moves it.
    Computed once per producer state and reused by stub reads."""
    apc = _state['apc']
    if apc is None:
        return None, None
    key = (_state['epoch'], _state['seq'], id(apc))
    if _digest_cache['key'] == key:
        return _digest_cache['val']

    def h(s):
        return hashlib.sha256(s.encode('utf-8', 'surrogatepass')).hexdigest()
    text, _st = gf.serialize(apc, 'none', None)
    strong, weak = set(), set()
    for s in _state['sigs'].values():
        (strong if _sig_strong(s) else weak).add(
            json.dumps(s, sort_keys=True, ensure_ascii=False))
    counts = {'total': 0, 'links': 0, 'inputs': 0, 'headings': 0}
    outline = []
    f = gf.Filter(apc, 'standard')

    def rec(n):
        counts['total'] += 1
        t = T.get(n.content_attributes.attribute_type)
        if t == 'ANCHOR':
            counts['links'] += 1
        elif t == 'FORM_CONTROL':
            counts['inputs'] += 1
        elif t == 'HEADING':
            counts['headings'] += 1
            outline.append(' '.join(f.merged_text(n).split()))
        for c in n.children_nodes:
            rec(c)
    rec(apc.root_node)
    hashes = {'basis': 'glazyr-apc-raw', 'state': h(text),
              'structure': h('\n'.join(sorted(strong))),
              'outline': h('\n'.join(outline)),
              'weak': h('\n'.join(sorted(weak)))}
    _digest_cache['key'], _digest_cache['val'] = key, (hashes, counts)
    return hashes, counts


@_trace_safe()
def _trace_read(scope=None, level=None, stub=False, toks=None,
                read_ms=None, error=None, provenance='observed'):
    """Append a state_read for what was just served to the agent."""
    if _tracer() is None:
        return None
    f = {}
    if scope:
        f['scope'] = scope
    if error is not None:
        f['error'] = error
        if _state['page_url']:
            f['url'] = gf.redact_url(_state['page_url'])
        return _emit('state_read', provenance, **f)
    # URL only from the state itself; when the header came from the
    # CDP fallback the read carries no URL rather than an inferred one.
    if _state['page_url']:
        f['url'] = gf.redact_url(_state['page_url'])
    if _state['page_title']:
        f['title'] = _state['page_title']
    st = _state_ref()
    if st:
        f['state'] = st
    dk = _doc_key_str(_state['doc_key'])
    if dk:
        f['doc_key'] = dk
    try:
        hashes, counts = _state_digests()
    except Exception:
        hashes, counts = None, None
    if hashes:
        f['hashes'] = hashes
        f['counts'] = counts
    if level and not scope:
        f['level'] = level
    if stub:
        f['stub'] = True
    if toks is not None:
        f['tokens'] = {'count': toks, 'tokenizer': TOKENIZER}
    if read_ms is not None:
        f['read_ms'] = read_ms
    n = _emit('state_read', provenance, **f)
    _trace_check_recovered(n)
    return n


def _guard_error_provenance():
    d = _state.get('producer_died') or {}
    return 'inferred' if d.get('via') == 'probe' else 'observed'


@_trace_safe()
def _trace_check_recovered(n):
    """recovered is written only after a state_read observes a new
    epoch - a respawn returning without error is not a recovery."""
    with _fresh_lock:
        if _fresh['status'] == 'dead' and _state['epoch'] and \
                _state['epoch'] != _fresh['dead_epoch']:
            _emit('freshness', 'observed', status='recovered',
                  detail=f'state_read n={n} observed producer epoch '
                         f'{_state["epoch"]} (dead epoch: '
                         f'{_fresh["dead_epoch"] or "none"})')
            _fresh['status'] = 'recovered'


@_trace_safe()
def _trace_health(health, session=None):
    """Freshness on producer_health transitions (TRACE_FORMAT 5.6).
    A pid-exists 'live' is inferred, never observed. dead -> live is
    not written: that path goes through 'recovered' on a read."""
    if _tracer() is None:
        return
    status = {'live': 'live', 'dead': 'dead', 'none': 'unknown'}.get(
        health.get('status'))
    if status is None:
        return
    via = health.get('via')
    with _fresh_lock:
        cur = _fresh['status']
        if status == cur:
            return
        if cur in ('dead', 'recovered') and status in ('live', 'unknown'):
            return
        if status == 'live':
            prov = 'inferred'
        elif status == 'unknown':
            prov = 'asserted'
        else:
            prov = 'inferred' if via == 'probe' else 'observed'
        if status == 'dead':
            _fresh['dead_epoch'] = _state['epoch']
        _emit('freshness', prov, session=session, status=status,
              detail=health.get('detail'))
        _fresh['status'] = status


@_trace_safe()
def _heartbeat_producer_check():
    """Resident heartbeat thread: notice a dead producer between calls
    without touching _state. Cheap checks only (no CDP): our own
    browser's exit status, and the producer pid behind the last read."""
    if _tracer() is None:
        return
    popen = _state['browser']
    if popen is not None and popen.poll() is not None:
        _trace_health({'status': 'dead', 'via': 'popen',
                       'detail': f'browser process (pid {popen.pid}) exited '
                                 f'with code {popen.returncode} (heartbeat)'},
                      session=_bridge_session())
        return
    pid = _last_payload_pid[0]
    if pid and _state['seq'] > 0 and not _pid_alive(pid):
        _trace_health({'status': 'dead', 'via': 'pid',
                       'detail': f'producer process (pid {pid}) is gone '
                                 f'(heartbeat)'},
                      session=_bridge_session())


@_trace_safe()
def _trace_action(action, cause='agent', **fields):
    """Write-ahead: append the action BEFORE performing it."""
    f = dict(fields)
    f['action'] = action
    f['cause'] = cause
    if 'state' not in f:
        st = _state_ref()
        if st:
            f['state'] = st
    return _emit('action', 'asserted', **f)


def _classify_error(err_text, default='error'):
    t = (err_text or '').lower()
    if 'scheme_rejected' in t or 'unsupported url scheme' in t:
        return 'scheme_rejected'
    if 'producer_dead' in t or 'browser died' in t:
        return 'producer_dead'
    if 'click intercepted' in t or 'intercepted by' in t:
        return 'click_intercepted'
    if 'not visible' in t or 'hidden' in t:
        return 'not_visible'
    if ('stale' in t or 'detached' in t or 'not in current page state' in t
            or 'no longer resolves' in t or 'previous load of this page' in t):
        return 'stale_node'
    if 'did not land' in t or 'unconfirmed' in t or 'navigation' in t:
        return 'navigation_failed'
    if 'no geometry' in t or 'zero box' in t:
        return 'no_geometry'
    if 'respawn failed' in t or 'relaunch' in t:
        return 'relaunch_failed'
    if 'websocket' in t or 'cdp' in t or 'timeout' in t:
        return 'cdp_error'
    return default


@_trace_safe()
def _trace_outcome(ref, provenance, **outcome):
    if ref is None:
        return None
    oc = {k: v for k, v in outcome.items() if v is not None}
    if oc.get('status') == 'error' and not oc.get('error_class'):
        oc['error_class'] = _classify_error(oc.get('error', ''))
    return _emit('action_outcome', provenance, ref=ref, outcome=oc)


@_trace_safe(default=lambda node_id, *a, **k: {'desc': f'node {node_id}', 'requested_id': node_id})
def _trace_target(node_id, real_id=None, node=None):
    t = {'requested_id': node_id, 'id_scope': 'dom_node_id'}
    if node is None:
        t['desc'] = f'node {node_id} (unresolved)'
        return t
    t['desc'] = _node_desc(real_id, node)
    t['id'] = real_id
    sig = _state['sigs'].get(real_id)
    if sig:
        t['sig'] = dict({'scheme': 'glazyr-sig'}, **sig)
    return t


# Assertion index (TRACE_FORMAT 5.5): which action asserted each
# overlay entry, so an invalidation can name what it dropped by n.
@_trace_safe()
def _assert_add(node_id, kind):
    n = _state['trace_action']
    if n is None:
        return
    key = (_doc_key_str(_state['doc_key']), node_id, kind)
    old = _state['assertions'].get(key)
    if old is not None and old['n'] != n:
        _emit('invalidation', 'asserted', reason='superseded',
              dropped=[old])
    _state['assertions'][key] = {
        'n': n, 'desc': _node_desc(node_id, _state['nodes'].get(node_id))}


@_trace_safe()
def _assert_supersede(node_id, kind):
    old = _state['assertions'].pop(
        (_doc_key_str(_state['doc_key']), node_id, kind), None)
    if old is not None and old['n'] != _state['trace_action']:
        _emit('invalidation', 'asserted', reason='superseded', dropped=[old])


@_trace_safe()
def _trace_drop_all(reason, detail=None, always=False):
    """Every outstanding assertion is gone (new document / dead
    producer). Empty new_document drops are not written (noise);
    a producer death always is."""
    seen, dropped = set(), []
    for v in _state['assertions'].values():
        if v['n'] not in seen:
            seen.add(v['n'])
            dropped.append(dict(v))
    _state['assertions'] = {}
    if not dropped and not always:
        return None
    f = {'reason': reason, 'dropped': sorted(dropped, key=lambda d: d['n'])}
    if detail:
        f['detail'] = detail
    prov = _guard_error_provenance() if reason == 'producer_dead' else 'observed'
    return _emit('invalidation', prov, **f)


def _is_credential(node):
    a = node.content_attributes
    if T.get(a.attribute_type) != 'FORM_CONTROL':
        return False
    return gf.is_credential_control(a.form_control_data)


@_trace_safe()
def _nav_outcome(ref, old_doc):
    """action_outcome for a confirmed navigate, under the 5.4 honesty
    rules: doc_key change = observed; host/URL comparison = inferred;
    no evidence at all = navigated "unknown", never true."""
    ev = _state['nav_evidence'] or {}
    new_doc = _state['doc_key']
    doc_changed = new_doc is not None and new_doc != old_doc
    how = ev.get('how')
    if how == 'url' and doc_changed:
        nav, prov = True, 'observed'
    elif how in ('url', 'doc_host'):
        nav, prov = True, 'inferred'
    else:
        nav, prov = 'unknown', 'inferred'
    return _trace_outcome(ref, prov, status='ok', navigated=nav,
                          new_url=gf.redact_url(_state['page_url']) or None,
                          new_doc_key=_doc_key_str(new_doc) if doc_changed else None,
                          new_state=_state_ref())


# ---------- browser + CDP ----------
def _resident_suffix():
    return '' if CDP_PORT == 9224 else f'-{CDP_PORT}'


def _kill_record_path():
    return os.path.join(_glazyr_home(), f'kill_record{_resident_suffix()}.json')


def _write_kill_record(reason, killed_pids=None, browser_pids=None):
    """Atomically write a verifiable kill record under GLAZYR_HOME (#3)."""
    try:
        home = _glazyr_home()
        os.makedirs(home, exist_ok=True)
        kp = list(killed_pids or [])
        bp = list(browser_pids or [])
        confirmed = all(bool(x.get('confirmed_dead')) for x in kp + bp)
        rec = {
            'version': VERSION,
            'ts': gt.now_ts() if gt is not None else time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'writer_pid': os.getpid(),
            'cdp_port': CDP_PORT,
            'reason': reason,
            'killed_pids': kp,
            'browser_pids': bp,
            'confirmed': confirmed,
        }
        path = _kill_record_path()
        tmp = f'{path}.tmp.{os.getpid()}'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(rec, f, indent=2)
            f.write('\n')
        os.replace(tmp, path)
        return rec
    except Exception:
        return None


def _read_kill_record():
    """Read and live-verify the latest kill record for this home/port (#3)."""
    path = _kill_record_path()
    try:
        with open(path, 'r', encoding='utf-8') as f:
            rec = json.load(f)
    except Exception:
        return None
    if not isinstance(rec, dict):
        return None
    still_alive = []
    for entry in (rec.get('killed_pids') or []) + (rec.get('browser_pids') or []):
        pid = entry.get('pid')
        if pid and _pid_alive(pid):
            rec_epoch = entry.get('epoch')
            cur_epoch = _epoch_of(pid)
            if rec_epoch and cur_epoch and rec_epoch != cur_epoch:
                continue  # PID was reused by a newer process
            args = _cmdline_args(pid)
            if any('glazyr_mcp' in a or 'headless_shell' in a for a in args):
                still_alive.append(pid)
    rec['still_alive'] = still_alive
    rec['verified_dead'] = bool(rec.get('confirmed')) and not still_alive
    return rec


def _other_bridge_owns_port():
    """True if another live glazyr_mcp process owns CDP_PORT and CDP answers."""
    my_pid = os.getpid()
    owners = []
    for p in os.listdir('/proc'):
        if not p.isdigit():
            continue
        pid = int(p)
        if pid == my_pid or not _pid_alive(pid):
            continue
        args = _cmdline_args(pid)
        if not any('glazyr_mcp' in a for a in args):
            continue
        try:
            env = open(f'/proc/{pid}/environ', 'rb').read().split(b'\x00')
            port = 9224
            for item in env:
                if item.startswith(b'GLAZYR_CDP_PORT=') or item.startswith(b'GLAZYR_DEBUG_PORT='):
                    port = int(item.split(b'=', 1)[1].decode('utf-8', 'ignore').strip())
                    break
            if port == CDP_PORT:
                owners.append(pid)
        except Exception:
            continue
    return bool(owners) and bool(_cdp_targets())

def _kill_shells(reason=None):
    # v0.3.2: kill by exact PID from a /proc scan (no pkill -f pattern
    # matching - the pattern can hit unrelated processes, and house
    # discipline is PID-only). v0.3.6 (#4): scoped strictly to CDP_PORT.
    # v0.3.7: never kill another live bridge's browser when CDP answers.
    if _state.get('browser') is None and _other_bridge_owns_port():
        return
    victims = _shell_pids()
    for pid in victims:
        try:
            os.kill(pid, 9)
        except Exception:
            pass
    for _ in range(20):
        if not _shell_pids():
            break
        time.sleep(0.3)
    _state['ws'] = None
    _state['bound_target'] = None
    _state['dom_enabled_ws'] = None
    if reason and victims:
        bp = [{'pid': pid, 'epoch': _epoch_of(pid), 'role': 'browser', 'signal': 'SIGKILL',
               'confirmed_dead': not _pid_alive(pid)} for pid in victims]
        _write_kill_record(reason, browser_pids=bp)

def _start_browser():
    _state['browser'] = subprocess.Popen(
        [SHELL, '--no-sandbox', '--glazyr-producer', '--window-size=1280,1024',
         f'--user-agent={USER_AGENT}',
         f'--remote-debugging-port={CDP_PORT}', 'about:blank'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)  # own process group: clean group kill, no orphans
    for _ in range(60):
        if _cdp_targets():
            break
        time.sleep(0.3)
    return True

def ensure_browser():
    # Healthy = CDP answers. Anything else (no shell, stale shell from a
    # dead session, port held by a zombie) gets replaced with a fresh one.
    if _cdp_targets():
        return True
    # v0.3.4: with state in hand this is a recovery from a dead browser
    # - a real action (TRACE_FORMAT 8), recorded as such.
    rn = None
    if _state['apc'] is not None or _state['seq'] > 0:
        rn = _trace_action('relaunch_browser', cause='bridge_recovery')
    _kill_shells()
    ok = _start_browser()
    _trace_outcome(rn, 'asserted', status='ok')
    return ok

def _force_relaunch():
    """v0.2.3 recovery: the browser answers CDP but its page never
    advances state (dead renderer, wedged target - test 1b). Kill it
    unconditionally and start fresh; ensure_browser's health check
    (CDP answers) cannot see this failure."""
    _kill_shells()
    return _start_browser()

def _cdp_targets():
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{CDP_PORT}/json', timeout=2) as r:
            return json.loads(r.read())
    except Exception:
        return None

def _pick_page_target():
    """Choose the CDP page target the command channel binds to.

    v0.2.3: with more than one page target open (a popup, a
    target=_blank link, a restored tab), "first page in the list"
    can be a different page than the one the producer writes state
    for - commands then navigate one tab while reads serve another,
    and every navigate stalls behind a frozen seq. The state channel
    is the ground truth: bind to the target whose URL is the state's
    URL, then to a host match, and only then to the first page -
    recording the ambiguity in last_error when we had to guess."""
    targets = None
    for _ in range(40):
        targets = _cdp_targets()
        if targets:
            break
        time.sleep(0.3)
    pages = [t for t in (targets or []) if t.get('type') == 'page']
    if not pages:
        return None
    if len(pages) == 1:
        return pages[0]
    refresh_apc()
    state_url = _state['page_url']
    if state_url:
        for t in pages:
            if t.get('url') == state_url:
                return t
        state_host = urlparse(state_url).hostname
        for t in pages:
            if urlparse(t.get('url', '')).hostname == state_host:
                _state['last_error'] = (
                    f'multiple page targets ({len(pages)}); bound the '
                    f'command channel by host match to {t.get("url")}')
                return t
    _state['last_error'] = (
        f'multiple page targets ({len(pages)}) and none matches the '
        f'state channel; bound to the first page target')
    return pages[0]

def cdp_ws():
    if _state['ws'] is not None:
        return _state['ws']
    import websocket
    page = _pick_page_target()
    _state['bound_target'] = page['id']
    _state['ws'] = websocket.create_connection(page['webSocketDebuggerUrl'], timeout=30)
    return _state['ws']

def cdp_send(method, params=None):
    """One CDP round trip returning the full message dict containing
    either 'result' or 'error'."""
    for attempt in (1, 2):
        try:
            ws = cdp_ws()
            _state['cdp_id'] += 1
            mid = _state['cdp_id']
            ws.send(json.dumps({'id': mid, 'method': method, 'params': params or {}}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get('id') == mid:
                    return msg
        except Exception as e:
            _state['ws'] = None
            _state['bound_target'] = None
            _state['dom_enabled_ws'] = None
            _state['last_error'] = f'{method}: {type(e).__name__}: {e}'
            if attempt == 2:
                raise
            ensure_browser()
    return {}

def cdp(method, params=None):
    """One CDP round trip. Returns 'result' dict (default empty dict)."""
    return cdp_send(method, params).get('result', {})

def _ensure_dom_enabled():
    ws = cdp_ws()
    if _state.get('dom_enabled_ws') is not ws:
        cdp('DOM.enable')
        _state['dom_enabled_ws'] = ws
    return ws


def _get_form_meta():
    """Lazily fetch DOM attributes missing from the APC proto for FORM
    (method) and FORM_CONTROL (required, maxlength, pattern) via pipelined
    CDP DOM.describeNode (#7). Cached per (epoch, seq, id(apc)); makes zero
    CDP calls on pages without forms and degrades safely to {} if CDP is down."""
    apc = _state['apc']
    if apc is None:
        return {}
    key = (_state['epoch'], _state['seq'], id(apc))
    if _state.get('form_meta_key') == key:
        return _state['form_meta']
    targets = []
    for did, node in _state['nodes'].items():
        t = T.get(node.content_attributes.attribute_type)
        if t == 'FORM':
            targets.append((did, 'FORM'))
        elif t == 'FORM_CONTROL':
            fc = node.content_attributes.form_control_data
            fct = cq.FormControlType.Name(fc.form_control_type)
            if 'FIELDSET' not in fct and 'BUTTON' not in fct:
                targets.append((did, 'FORM_CONTROL'))
    if not targets:
        _state['form_meta_key'] = key
        _state['form_meta'] = {}
        return {}
    meta = {}
    try:
        ws = _ensure_dom_enabled()
        pending = {}
        for did, kind in targets[:200]:
            _state['cdp_id'] += 1
            mid = _state['cdp_id']
            pending[mid] = (did, kind)
            ws.send(json.dumps({
                'id': mid,
                'method': 'DOM.describeNode',
                'params': {'backendNodeId': did},
            }))
        deadline = time.time() + 5.0
        while pending and time.time() < deadline:
            msg = json.loads(ws.recv())
            mid = msg.get('id')
            if mid not in pending:
                continue
            did, kind = pending.pop(mid)
            attrs_list = (msg.get('result', {}).get('node', {}) or {}).get('attributes') or []
            attrs = {}
            for i in range(0, len(attrs_list) - 1, 2):
                attrs[attrs_list[i].lower()] = attrs_list[i + 1]
            if kind == 'FORM':
                method = (attrs.get('method') or 'GET').strip().upper() or 'GET'
                meta[did] = {'method': method}
            else:
                entry = {}
                if 'required' in attrs:
                    entry['required'] = True
                ml = (attrs.get('maxlength') or '').strip()
                if ml.isdigit():
                    entry['maxlength'] = int(ml)
                pat = attrs.get('pattern')
                if pat:
                    entry['pattern'] = pat
                if entry:
                    meta[did] = entry
    except Exception:
        _state['ws'] = None
        _state['bound_target'] = None
        _state['dom_enabled_ws'] = None
        return {}
    _state['form_meta_key'] = key
    _state['form_meta'] = meta
    return meta


# ---------- peek ----------
def page_info():
    """(url, title) of the current page - carried in the proto itself
    (main_frame_data), with a CDP fallback. Agents should never have to
    infer where they are from an href."""
    if _state['page_url']:
        return _state['page_url'], _state['page_title']
    try:
        r = cdp('Runtime.evaluate', {
            'expression': 'JSON.stringify({u: location.href, t: document.title})',
            'returnByValue': True})
        v = json.loads(r['result']['value'])
        return v.get('u', ''), v.get('t', '')
    except Exception:
        return '', ''

def _header():
    url, title = page_info()
    if url:
        return f'# url: {gf.redact_url(url)}' + (f' | title: {title}' if title else '')
    return ''

def _footer(toks, read_ms, level):
    return (f'# glazyr seq={_state["seq"]} level={level} read_ms={read_ms} '
            f'tokens_this_read={toks} tokens_served_total={_state["tokens_served"]}')


# ---------- delta-peek diffing (v0.3.7 Amendment v2) ----------
def _node_own_sig(node):
    """Canonical node signature independent of children for subtree diffing."""
    a = node.content_attributes
    t = T.get(a.attribute_type, '?')
    sig = {'t': t}
    lbl = (a.label or '').strip()
    if lbl:
        sig['l'] = lbl
    if t == 'TEXT':
        sig['x'] = a.text_data.text_content or ''
    elif t == 'ANCHOR':
        sig['h'] = a.anchor_data.url or ''
    elif t == 'FORM':
        sig['a'] = a.form_data.action_url or ''
    elif t == 'FORM_CONTROL':
        fc = a.form_control_data
        val = '<redacted>' if gf.is_credential_control(fc) else (fc.field_value or '')
        sig['fc'] = [
            fc.field_name or '',
            cq.FormControlType.Name(fc.form_control_type),
            bool(fc.is_checked),
            bool(fc.is_required),
            val,
        ]
    elif t == 'IMAGE':
        sig['c'] = a.image_data.image_caption or ''
    return sig


def _index_apc_tree(apc):
    """Build a lightweight Python index tree with hashes + node counts."""
    if apc is None:
        return None

    def walk(n):
        a = n.content_attributes
        did = a.common_ancestor_dom_node_id
        t = T.get(a.attribute_type, '?')
        lbl = (a.label or '').strip()
        own_raw = json.dumps(_node_own_sig(n), sort_keys=True, ensure_ascii=False)
        own_h = hashlib.sha256(own_raw.encode('utf-8', 'surrogatepass')).hexdigest()[:16]
        h = hashlib.sha256()
        h.update(own_h.encode())
        cnt = 1
        children = []
        for c in n.children_nodes:
            ch = walk(c)
            h.update(ch['sub'].encode())
            cnt += ch['count']
            children.append(ch)
        return {'node': n, 'did': did, 't': t, 'label': lbl, 'own': own_h,
                'sub': h.hexdigest()[:16], 'count': cnt, 'children': children}

    return walk(apc.root_node)


def _node_brief(node):
    """Human-readable label for a node in delta summaries and removal lines."""
    a = node.content_attributes
    did = a.common_ancestor_dom_node_id
    t = T.get(a.attribute_type, '?')
    lbl = (a.label or '').strip()
    txt = ' '.join((gf.node_text(node) or gf.subtree_text(node, 60)).split())[:60]
    prefix = f'[{did}] ' if did else ''
    tlow = t.lower()
    if t == 'ANCHOR':
        href = a.anchor_data.url or ''
        return f"{prefix}link {txt!r}" + (f" -> {href[:60]}" if href else "")
    if t == 'FORM_CONTROL':
        name = a.form_control_data.field_name or ''
        return f"{prefix}input {name or lbl or txt!r}"
    if lbl:
        return f"{prefix}{tlow} {lbl!r}"
    if txt:
        return f"{prefix}{tlow} {txt!r}"
    return f"{prefix}{tlow}"


def _diff_apc_subtrees(old_apc, new_apc):
    """Diff old_apc vs new_apc at subtree granularity.
    Returns (added_nodes, modified_nodes, removed_nodes, counts, containers)
    where added_nodes/modified_nodes are lists of (container_desc, new_node)
    and removed_nodes is list of (container_desc, old_node)."""
    oroot = _index_apc_tree(old_apc)
    nroot = _index_apc_tree(new_apc)
    added = []
    modified = []
    removed = []
    counts = {'added': 0, 'removed': 0, 'modified': 0, 'total': nroot['count']}
    containers = []

    def note_container(desc):
        if desc and desc not in containers:
            containers.append(desc)

    def rec(ore, nre, parent_desc):
        if ore['sub'] == nre['sub']:
            return
        nn = nre['node']
        cur_desc = parent_desc
        if nre['t'] != 'ROOT':
            if nre['label'] or nre['t'] in ('FORM', 'HEADING'):
                cur_desc = _node_brief(nn)
            elif not cur_desc:
                cur_desc = _node_brief(nn)

        # Atomic / leaf / merged-without-controls nodes: treat as single modified unit
        is_atomic = nre['t'] in ('TEXT', 'ANCHOR', 'FORM_CONTROL', 'HEADING', 'IMAGE')
        if not is_atomic and nre['t'] in gf.MERGE_TYPES and not gf.subtree_has(nn, {'FORM_CONTROL', 'ANCHOR'}):
            is_atomic = True
        if is_atomic or (not ore['children'] and not nre['children']):
            counts['modified'] += 1
            modified.append((cur_desc or 'root', nn))
            note_container(cur_desc or 'root')
            return

        old_ch = ore['children']
        new_ch = nre['children']
        matched_o = set()
        matched_n = set()
        pairs = []

        # Pass 1: match by unique non-zero DOM node id
        o_by_did = {}
        for idx, oc in enumerate(old_ch):
            d = oc['did']
            if d:
                o_by_did.setdefault(d, []).append(idx)
        for j, nc in enumerate(new_ch):
            d = nc['did']
            if d and len(o_by_did.get(d, [])) == 1:
                i = o_by_did[d][0]
                if i not in matched_o:
                    matched_o.add(i)
                    matched_n.add(j)
                    pairs.append((i, j))

        # Pass 2: match remaining by exact subtree_hash (in order)
        o_by_sub = {}
        for i, oc in enumerate(old_ch):
            if i not in matched_o:
                o_by_sub.setdefault(oc['sub'], []).append(i)
        for j, nc in enumerate(new_ch):
            if j in matched_n:
                continue
            cand = o_by_sub.get(nc['sub'])
            if cand:
                i = cand.pop(0)
                matched_o.add(i)
                matched_n.add(j)
                pairs.append((i, j))

        # Pass 3: match remaining structural containers by (tname, label) or unique structural type
        o_by_lbl = {}
        for i, oc in enumerate(old_ch):
            if i in matched_o:
                continue
            if oc['t'] in ('ROOT', 'CONTAINER', 'FORM', 'LIST', 'TABLE', 'PARAGRAPH', 'LIST_ITEM', 'TABLE_ROW', 'TABLE_CELL'):
                o_by_lbl.setdefault((oc['t'], oc['label']), []).append(i)
        for j, nc in enumerate(new_ch):
            if j in matched_n:
                continue
            if nc['t'] in ('ROOT', 'CONTAINER', 'FORM', 'LIST', 'TABLE', 'PARAGRAPH', 'LIST_ITEM', 'TABLE_ROW', 'TABLE_CELL'):
                cand = o_by_lbl.get((nc['t'], nc['label']))
                if cand and (nc['label'] or len(cand) == 1):
                    i = cand.pop(0)
                    matched_o.add(i)
                    matched_n.add(j)
                    pairs.append((i, j))

        # Account for removed and added child subtrees
        for i, oc in enumerate(old_ch):
            if i not in matched_o:
                counts['removed'] += oc['count']
                removed.append((cur_desc or 'root', oc['node']))
                note_container(cur_desc or 'root')
        for j, nc in enumerate(new_ch):
            if j not in matched_n:
                counts['added'] += nc['count']
                c_desc = _node_brief(nc['node']) if (nc['label'] or nc['t'] in ('FORM', 'CONTAINER')) else (cur_desc or 'root')
                added.append((c_desc, nc['node']))
                note_container(c_desc)

        if ore['own'] != nre['own'] and not any(old_ch[i]['sub'] != new_ch[j]['sub'] for i, j in pairs) and not added and not removed:
            counts['modified'] += 1
            modified.append((cur_desc or 'root', nn))
            note_container(cur_desc or 'root')

        for i, j in sorted(pairs, key=lambda p: p[1]):
            rec(old_ch[i], new_ch[j], cur_desc)

    rec(oroot, nroot, 'root')
    return added, modified, removed, counts, containers


def _build_delta_peek(sess_last, level, overlay, form_meta):
    """Try building a delta-peek response against sess_last['apc'].
    Returns (text, delta_meta) or (None, None) if full peek is required."""
    old_apc = sess_last.get('apc')
    new_apc = _state.get('apc')
    if old_apc is None or new_apc is None:
        return None, None
    added, modified, removed, counts, containers = _diff_apc_subtrees(old_apc, new_apc)
    changed = counts['added'] + counts['removed'] + counts['modified']
    total = counts['total']
    if changed == 0:
        return None, None
    if total <= 0 or changed > 0.10 * total:
        return None, None

    since_seq = sess_last['seq']
    lines = []
    hdr = _header()
    if hdr:
        lines.append(hdr)
    cont_str = ', '.join(containers[:5]) if containers else 'root'
    if len(containers) > 5:
        cont_str += f', +{len(containers) - 5} more'
    pct = round(100.0 * changed / total, 1)
    lines.append(
        f'# delta seq={_state["seq"]} (since seq {since_seq}): '
        f'+{counts["added"]} added, -{counts["removed"]} removed, '
        f'~{counts["modified"]} modified ({changed}/{total} nodes, {pct}%) '
        f'in: {cont_str}'
    )

    f = gf.Filter(new_apc, level, overlay, form_meta=form_meta)
    for _cdesc, node in added + modified:
        did = node.content_attributes.common_ancestor_dom_node_id
        hint = (f.control_labels.get(did)
                if T.get(node.content_attributes.attribute_type) == 'FORM_CONTROL'
                else None)
        f.rec(node, 0, label_hint=hint)
    if f.lines:
        lines.extend(f.lines)

    for _cdesc, old_node in removed:
        lines.append(f'- removed: {_node_brief(old_node)}')

    lines.append(f'delta since seq {since_seq} — pass force=true for the full page.')
    return '\n'.join(lines), counts

def do_peek(level='standard', force=False, record_stub=True):
    ensure_browser()
    if not refresh_apc():
        msg = 'Glazyr: no page state yet. Navigate somewhere first.'
        _trace_read(level=level, error=msg)
        return msg
    err = _guard_state_fresh()
    if err:
        _trace_read(level=level, error=err,
                    provenance=_guard_error_provenance())
        return err
    sid = _cur_session()
    hashes, _ = _state_digests()
    state_hash = hashes['state'] if hashes else None
    sess_last = _state['session_last_served'].get(sid)
    key = (_state['seq'], level, _state['overlay_version'])
    same_doc = (sess_last is not None and sess_last.get('doc_key') == _state['doc_key'])
    if (not force and level != 'none' and same_doc
            and state_hash is not None
            and sess_last.get('state_hash') == state_hash
            and sess_last.get('level') == level
            and sess_last.get('overlay_version') == _state['overlay_version']):
        since_seq = sess_last['seq']
        hdr = _header()
        msg = (f'# no change since seq {since_seq} (current seq={_state["seq"]} '
               f'level={level}): state is identical to the previous read. '
               f'Pass force=true to resend.')
        stub = f'{hdr}\n{msg}' if hdr else msg
        toks = count_tokens(stub)
        _state['tokens_served'] += toks
        _state['last_error'] = None
        _trace_read(level=level, stub=True, toks=toks)
        return stub + f'\n# glazyr tokens_this_read={toks} tokens_served_total={_state["tokens_served"]}'

    t0 = time.perf_counter()
    overlay = _state['overlay'] if level != 'none' else None
    form_meta = _get_form_meta()

    if (not force and level != 'none' and same_doc
            and state_hash is not None
            and sess_last.get('state_hash') != state_hash
            and sess_last.get('level') == level
            and sess_last.get('overlay_version') == _state['overlay_version']):
        delta_text, _dcounts = _build_delta_peek(sess_last, level, overlay, form_meta)
        if delta_text is not None:
            read_ms = round((time.perf_counter() - t0) * 1000)
            toks = count_tokens(delta_text)
            _state['tokens_served'] += toks
            _state['reads'] += 1
            _state['last_error'] = None
            if record_stub:
                _state['last_served'] = key
                _state['session_last_served'][sid] = {
                    'doc_key': _state['doc_key'],
                    'state_hash': state_hash,
                    'seq': _state['seq'],
                    'level': level,
                    'overlay_version': _state['overlay_version'],
                    'apc': _state['apc'],
                }
            else:
                _state['last_served'] = None
                _state['session_last_served'].pop(sid, None)
            _mark_served()
            _trace_read(level=level, toks=toks, read_ms=read_ms)
            return delta_text + '\n' + _footer(toks, read_ms, level)

    text, _st = gf.serialize(_state['apc'], level, overlay, form_meta=form_meta)
    read_ms = round((time.perf_counter() - t0) * 1000)
    hdr = _header()
    if hdr:
        text = hdr + '\n' + text
    toks = count_tokens(text)
    _state['tokens_served'] += toks
    _state['reads'] += 1
    _state['last_error'] = None
    if level != 'none':
        if record_stub:
            _state['last_served'] = key
            _state['session_last_served'][sid] = {
                'doc_key': _state['doc_key'],
                'state_hash': state_hash,
                'seq': _state['seq'],
                'level': level,
                'overlay_version': _state['overlay_version'],
                'apc': _state['apc'],
            }
            if len(_state['session_last_served']) > 64:
                oldest = next(iter(_state['session_last_served']))
                if oldest != sid:
                    _state['session_last_served'].pop(oldest, None)
        else:
            _state['last_served'] = None
            _state['session_last_served'].pop(sid, None)
        _mark_served()
    _trace_read(level=level, toks=toks, read_ms=read_ms)
    return text + '\n' + _footer(toks, read_ms, level)

def page_summary():
    """v0.2.2 summary-first navigate: the map, not the territory. URL,
    title, size counts, and the heading outline - enough to understand
    the page's shape and choose a zoom (find / subtree / peek) instead
    of paying for the full state up front."""
    t0 = time.perf_counter()
    apc = _state['apc']
    f = gf.Filter(apc, 'standard')
    counts = {'total': 0, 'links': 0, 'inputs': 0}
    headings = []
    def rec(n):
        counts['total'] += 1
        t = T.get(n.content_attributes.attribute_type)
        if t == 'ANCHOR':
            counts['links'] += 1
        elif t == 'FORM_CONTROL':
            counts['inputs'] += 1
        if t == 'HEADING':
            txt = ' '.join(f.merged_text(n).split())[:90]
            if txt:
                headings.append(txt)
            return
        for c in n.children_nodes:
            rec(c)
    rec(apc.root_node)
    read_ms = round((time.perf_counter() - t0) * 1000)
    lines = [_header(),
             f'# total={counts["total"]} nodes · links={counts["links"]} '
             f'· inputs={counts["inputs"]} · headings={len(headings)}',
             '# outline:']
    for h in headings[:80]:
        lines.append(f'- heading {h!r}')
    if len(headings) > 80:
        lines.append(f'- … +{len(headings) - 80} more headings')
    lines.append('# summary only - glazyr_peek for full state, '
                 'glazyr_find to locate, glazyr_peek_subtree to zoom. '
                 'Navigate with full=true to get the state directly.')
    text = '\n'.join(l for l in lines if l)
    toks = count_tokens(text)
    _state['tokens_served'] += toks
    _state['reads'] += 1
    _state['last_error'] = None
    _mark_served()
    _trace_read(scope='summary', toks=toks, read_ms=read_ms)
    return text + '\n' + _footer(toks, read_ms, 'summary')

def _rematch(sig, stale_id):
    """Find the current node whose identity signature equals a stale
    id's remembered signature. Unique match or nothing."""
    matches = [did for did, s in _state['sigs'].items() if s == sig]
    if len(matches) != 1:
        return None, None
    new_id = matches[0]
    key = 'href' if sig.get('href') else ('name' if sig.get('name') else 'text')
    return _state['nodes'][new_id], (
        f'# note: node {stale_id} was from a previous load of this page; '
        f're-matched to [{new_id}] by {key}.')

def resolve_node(node_id):
    """Find a node by id, guarding against stale ids. DOM ids are
    per-document integers: after a reload of the same page they shift,
    and a stale id can be absent (re-match by identity signature from
    the last served load of this URL) or collide with a different
    element (refuse, never click blind). Returns (node, note), or
    (None, warning)."""
    refresh_apc()
    node = _state['nodes'].get(node_id)
    cur_sig = _state['sigs'].get(node_id)
    hist_sig = None
    for e in reversed(_state['served_history']):
        if e['seq'] != _state['seq'] and e['url'] == _state['page_url'] \
                and node_id in e['sigs']:
            hist_sig = e['sigs'][node_id]
            break
    if node is not None:
        if hist_sig is not None and hist_sig != cur_sig:
            m_node, m_note = _rematch(hist_sig, node_id)
            if m_node is not None:
                return m_node, m_note
            return None, (f'Glazyr: node {node_id} meant '
                          f'{hist_sig.get("type")} '
                          f'{hist_sig.get("href") or hist_sig.get("name") or hist_sig.get("text", "")!r} '
                          f'on the previous load of this page, and that '
                          f'element cannot be uniquely identified now. '
                          f'Peek again and use a fresh id.')
        return node, None
    sig = hist_sig or _state['prev_sigs'].get(node_id)
    if sig and _sig_strong(sig):
        m_node, m_note = _rematch(sig, node_id)
        if m_node is not None:
            return m_node, m_note
    return None, None

def _node_desc(node_id, node):
    sig = _state['sigs'].get(node_id, {})
    t = sig.get('type', '?')
    detail = sig.get('name') or sig.get('href') or sig.get('text', '')
    return f'[{node_id}] {t} {detail!r}' if detail else f'[{node_id}] {t}'

def _overlay_set(node_id, kind, annotation):
    _state['overlay'].setdefault(node_id, {})[kind] = annotation
    _state['overlay_version'] += 1
    _assert_add(node_id, kind)   # v0.3.4: assertion index

def _mark_served():
    """Record the current state as one the agent has seen - the intent
    record stale-id resolution reasons from."""
    entry = {'url': _state['page_url'], 'seq': _state['seq'],
             'sigs': _state['sigs']}
    h = _state['served_history']
    h[:] = [e for e in h if e['seq'] != entry['seq']]
    h.append(entry)
    del h[:-6]

# ---------- tools ----------
def _click_node(node):
    """Click a node's center. If its visible box is empty (below the fold),
    scroll by the offset implied by its outer box first, then click at the
    adjusted point. Returns None on success, or an error string."""
    g = node.content_attributes.geometry
    vb = g.visible_bounding_box if g.HasField('visible_bounding_box') else None
    ob = g.outer_bounding_box if g.HasField('outer_bounding_box') else None
    vh = 1024
    try:
        vh = _state['apc'].viewport_geometry.height or 1024
    except Exception:
        pass
    if vb is not None and vb.width > 0 and vb.height > 0:
        x, y = vb.x + vb.width / 2, vb.y + vb.height / 2
    elif ob is not None and ob.width > 0 and ob.height > 0 and ob.x >= 0 and (ob.y >= vh or ob.y + ob.height <= 0):
        dy = (ob.y + ob.height / 2) - vh / 2
        cdp('Input.dispatchMouseEvent', {'type': 'mouseWheel', 'x': 400, 'y': 300,
                                         'deltaX': 0, 'deltaY': dy})
        time.sleep(0.5)
        x, y = ob.x + ob.width / 2, ob.y + ob.height / 2 - dy
    else:
        return 'node has no geometry to click'
    cdp('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': x, 'y': y})
    cdp('Input.dispatchMouseEvent', {'type': 'mousePressed', 'x': x, 'y': y, 'button': 'left', 'clickCount': 1})
    cdp('Input.dispatchMouseEvent', {'type': 'mouseReleased', 'x': x, 'y': y, 'button': 'left', 'clickCount': 1})
    return None

def _base_href(url):
    if not url:
        return ''
    try:
        p = urlparse(url)
        return f'{p.scheme}://{p.netloc}{p.path}'.rstrip('/')
    except Exception:
        return url


def _intended_sig_for(node_id):
    """Look up the signature the agent meant for node_id from current state,
    served_history (current URL), or prev_sigs."""
    if node_id in _state['sigs']:
        return _state['sigs'][node_id]
    for e in reversed(_state['served_history']):
        if e['url'] == _state['page_url'] and node_id in e['sigs']:
            return e['sigs'][node_id]
    if node_id in _state['prev_sigs']:
        return _state['prev_sigs'][node_id]
    for e in reversed(_state['served_history']):
        if node_id in e['sigs']:
            return e['sigs'][node_id]
    return None


def _rematch_for_click(sig, stale_id, exclude_ids=None):
    """Re-match a stale/detached click target in the refreshed tree (#1).
    Tries exact signature first, then role/type + text (or base_href + text,
    or label/name). Requires a unique match so we never click blind."""
    if not sig:
        return None, None
    exclude = set(exclude_ids or ())
    cand = {did: s for did, s in _state['sigs'].items() if did not in exclude}

    # 1. Exact signature match
    exact = [did for did, s in cand.items() if s == sig]
    if len(exact) == 1:
        nid = exact[0]
        return _state['nodes'][nid], (
            f'# note: node {stale_id} was stale/detached; re-peeked and '
            f're-matched to [{nid}] by exact signature.')

    t = sig.get('type')
    txt = (sig.get('text') or '').strip()
    lbl = (sig.get('label') or '').strip()
    href = sig.get('href') or ''
    name = sig.get('name') or ''
    fctype = sig.get('fctype') or ''

    # 2. Same type + text (+ fctype for controls)
    if txt and len(txt) >= 2:
        m = [did for did, s in cand.items()
             if s.get('type') == t
             and (not fctype or s.get('fctype') == fctype)
             and (s.get('text') or '').strip() == txt]
        if len(m) == 1:
            nid = m[0]
            return _state['nodes'][nid], (
                f'# note: node {stale_id} was stale/detached; re-peeked and '
                f're-matched to [{nid}] by role/text ({txt!r}).')
        if len(m) > 1 and href:
            bh = _base_href(href)
            m2 = [did for did in m if _base_href(cand[did].get('href', '')) == bh]
            if len(m2) == 1:
                nid = m2[0]
                return _state['nodes'][nid], (
                    f'# note: node {stale_id} was stale/detached; re-peeked and '
                    f're-matched to [{nid}] by role/text/href ({txt!r}).')

    # 3. Same type + label (+ fctype)
    if lbl:
        m = [did for did, s in cand.items()
             if s.get('type') == t
             and (not fctype or s.get('fctype') == fctype)
             and (s.get('label') or '').strip() == lbl]
        if len(m) == 1:
            nid = m[0]
            return _state['nodes'][nid], (
                f'# note: node {stale_id} was stale/detached; re-peeked and '
                f're-matched to [{nid}] by role/label ({lbl!r}).')

    # 4. Same type + base_href (when tracking query params changed on re-render)
    if href:
        bh = _base_href(href)
        m = [did for did, s in cand.items()
             if s.get('type') == t and _base_href(s.get('href', '')) == bh]
        if len(m) == 1:
            nid = m[0]
            return _state['nodes'][nid], (
                f'# note: node {stale_id} was stale/detached; re-peeked and '
                f're-matched to [{nid}] by href.')

    # 5. Same form control name + fctype
    if name and fctype:
        m = [did for did, s in cand.items()
             if s.get('type') == t and s.get('fctype') == fctype and s.get('name') == name]
        if len(m) == 1:
            nid = m[0]
            return _state['nodes'][nid], (
                f'# note: node {stale_id} was stale/detached; re-peeked and '
                f're-matched to [{nid}] by field name ({name!r}).')

    return None, None


def _click_with_fallback(node, node_id):
    """Click a node using live DOM verification + layout geometry (mouse
    event path), with fallback chain (scroll+retry -> DOM click -> form submit).
    Returns (error, error_class, method): (None, None, 'mouse' | 'dom_click'
    | 'form_submit') on success, or (error_str, error_class, None) on failure."""
    real_id = node.content_attributes.common_ancestor_dom_node_id
    oid = None
    if real_id:
        _ensure_dom_enabled()
        res = cdp_send('DOM.resolveNode', {'backendNodeId': real_id})
        if 'error' in res or not res.get('result', {}).get('object', {}).get('objectId'):
            err_msg = res.get('error', {}).get('message', 'not found')
            return (f'target node {node_id} (DOM {real_id}) is stale/detached '
                    f'at click time ({err_msg})'), 'stale_node', None
        oid = res['result']['object']['objectId']
        probe_js = """function() {
            if (!this.isConnected) return {connected: false};
            const el = (this.nodeType === 1) ? this : this.parentElement;
            if (!el || !el.isConnected) return {connected: false};
            const st = (typeof getComputedStyle === 'function') ? getComputedStyle(el) : null;
            const hidden = !!(st && (st.display === 'none' || st.visibility === 'hidden'));
            let rect = null;
            if (typeof el.getBoundingClientRect === 'function') {
                const r = el.getBoundingClientRect();
                rect = {left: r.left, top: r.top, width: r.width, height: r.height};
            }
            let intercepted = false;
            let blocker = null;
            if (!hidden && rect && rect.width > 0 && rect.height > 0) {
                const cx = rect.left + rect.width / 2;
                const cy = rect.top + rect.height / 2;
                if (cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight) {
                    const hit = document.elementFromPoint(cx, cy);
                    const isLabelFor = hit && hit.tagName === 'LABEL' && el.id && hit.htmlFor === el.id;
                    if (hit && hit !== el && !el.contains(hit) && !hit.contains(el) && !isLabelFor) {
                        intercepted = true;
                        blocker = (hit.tagName || '') + (hit.id ? '#' + hit.id : '');
                    }
                }
            }
            return {connected: true, hidden: hidden, intercepted: intercepted,
                    blocker: blocker, rect: rect, vw: window.innerWidth, vh: window.innerHeight};
        }"""
        probe = cdp_send('Runtime.callFunctionOn', {
            'objectId': oid,
            'functionDeclaration': probe_js,
            'returnByValue': True,
        })
        live_info = probe.get('result', {}).get('result', {}).get('value')
        if isinstance(live_info, dict):
            if not live_info.get('connected', True):
                return (f'target node {node_id} (DOM {real_id}) is detached '
                        f'from the live DOM'), 'stale_node', None
            if live_info.get('hidden'):
                return (f'target node {node_id} (DOM {real_id}) is not visible '
                        f'(hidden by CSS)'), 'not_visible', None
            rect = live_info.get('rect')
            vw = live_info.get('vw') or 1280
            vh = live_info.get('vh') or 1024
            if rect and rect.get('width', 0) > 0 and rect.get('height', 0) > 0:
                cx = rect['left'] + rect['width'] / 2
                cy = rect['top'] + rect['height'] / 2
                if 0 <= cx <= vw and 0 <= cy <= vh:
                    if not live_info.get('intercepted'):
                        cdp('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': cx, 'y': cy})
                        cdp('Input.dispatchMouseEvent', {'type': 'mousePressed', 'x': cx, 'y': cy, 'button': 'left', 'clickCount': 1})
                        cdp('Input.dispatchMouseEvent', {'type': 'mouseReleased', 'x': cx, 'y': cy, 'button': 'left', 'clickCount': 1})
                        return None, None, 'mouse'
                    recheck_js = """function() {
                        const el = (this.nodeType === 1) ? this : this.parentElement;
                        if (!el || !el.isConnected) return {connected: false};
                        try { el.scrollIntoView({block: 'center', inline: 'center'}); } catch (e) {}
                        const r = el.getBoundingClientRect();
                        const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
                        const hit = (cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight)
                            ? document.elementFromPoint(cx, cy) : null;
                        const isLabelFor = hit && hit.tagName === 'LABEL' && el.id && hit.htmlFor === el.id;
                        const blocked = !!(hit && hit !== el && !el.contains(hit) && !hit.contains(el) && !isLabelFor);
                        return {connected: true, blocked: blocked,
                                blocker: blocked ? ((hit.tagName || '') + (hit.id ? '#' + hit.id : '')) : null,
                                cx: cx, cy: cy, w: r.width, h: r.height, vw: window.innerWidth, vh: window.innerHeight};
                    }"""
                    rc = cdp_send('Runtime.callFunctionOn', {
                        'objectId': oid, 'functionDeclaration': recheck_js, 'returnByValue': True,
                    }).get('result', {}).get('result', {}).get('value')
                    if isinstance(rc, dict):
                        if not rc.get('connected', True):
                            return f'target node {node_id} (DOM {real_id}) detached during scroll', 'stale_node', None
                        if rc.get('blocked'):
                            return (f'click intercepted by {rc.get("blocker") or "overlay"} '
                                    f'covering node {node_id}'), 'click_intercepted', None
                        if rc.get('w', 0) > 0 and rc.get('h', 0) > 0 and 0 <= rc.get('cx', -1) <= rc.get('vw', 1280) and 0 <= rc.get('cy', -1) <= rc.get('vh', 1024):
                            cdp('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': rc['cx'], 'y': rc['cy']})
                            cdp('Input.dispatchMouseEvent', {'type': 'mousePressed', 'x': rc['cx'], 'y': rc['cy'], 'button': 'left', 'clickCount': 1})
                            cdp('Input.dispatchMouseEvent', {'type': 'mouseReleased', 'x': rc['cx'], 'y': rc['cy'], 'button': 'left', 'clickCount': 1})
                            return None, None, 'mouse'

    normal_err = _click_node(node)
    if normal_err is None:
        return None, None, 'mouse'

    if not real_id:
        return 'node has no geometry to click and no DOM id to resolve', 'no_geometry', None

    if not oid:
        _ensure_dom_enabled()
        cdp('DOM.getDocument', {'depth': 1})
        res = cdp_send('DOM.resolveNode', {'backendNodeId': real_id})
        if 'error' in res or not res.get('result', {}).get('object', {}).get('objectId'):
            err_msg = res.get('error', {}).get('message', 'not found')
            return (f'target node {node_id} (DOM {real_id}) no longer resolves in the page '
                    f'at click time ({err_msg}); peek again and use a fresh id'), 'stale_node', None
        oid = res['result']['object']['objectId']

    # Step 1: Scroll into view + retry geometry once
    step1_js = """function() {
        let scrollErr = null;
        try {
            if (typeof this.scrollIntoViewIfNeeded === 'function') {
                this.scrollIntoViewIfNeeded();
            } else if (typeof this.scrollIntoView === 'function') {
                this.scrollIntoView({block: 'center', inline: 'center'});
            }
        } catch (e) {
            scrollErr = (e && e.message) ? e.message : String(e);
        }
        let rect = null;
        try {
            if (typeof this.getBoundingClientRect === 'function') {
                const r = this.getBoundingClientRect();
                rect = {x: r.x, y: r.y, left: r.left, top: r.top, width: r.width, height: r.height};
            }
        } catch (e) {
            if (!scrollErr) scrollErr = (e && e.message) ? e.message : String(e);
        }
        return {scrollErr: scrollErr, rect: rect};
    }"""
    call1 = cdp_send('Runtime.callFunctionOn', {
        'objectId': oid,
        'functionDeclaration': step1_js,
        'returnByValue': True
    })
    s1_data = call1.get('result', {}).get('result', {}).get('value', {})
    rect = s1_data.get('rect') if isinstance(s1_data, dict) else None
    scroll_err = s1_data.get('scrollErr') if isinstance(s1_data, dict) else None

    vw = 1280
    vh = 1024
    try:
        if _state['apc'] and _state['apc'].viewport_geometry:
            vw = _state['apc'].viewport_geometry.width or 1280
            vh = _state['apc'].viewport_geometry.height or 1024
    except Exception:
        pass

    if rect and rect.get('width', 0) > 0 and rect.get('height', 0) > 0:
        x = rect.get('left', 0) + rect.get('width', 0) / 2
        y = rect.get('top', 0) + rect.get('height', 0) / 2
        if 0 <= x <= vw and 0 <= y <= vh:
            # Layout geometry recovered in viewport after scroll; dispatch mouse click
            cdp('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': x, 'y': y})
            cdp('Input.dispatchMouseEvent', {'type': 'mousePressed', 'x': x, 'y': y, 'button': 'left', 'clickCount': 1})
            cdp('Input.dispatchMouseEvent', {'type': 'mouseReleased', 'x': x, 'y': y, 'button': 'left', 'clickCount': 1})
            return None, None, 'mouse'

    if scroll_err:
        scroll_fail_desc = f'scroll error: {scroll_err}'
    elif rect:
        scroll_fail_desc = f'zero box ({rect.get("width", 0):.0f}x{rect.get("height", 0):.0f})'
    else:
        scroll_fail_desc = 'no box after scroll'

    # Step 2: DOM click (+ Step 3: Form submit if submit control inside a form and click no-ops)
    step2_3_js = """function() {
        let clickOk = false;
        let clickErr = null;
        let submitFired = false;
        const form = this.form || (typeof this.closest === 'function' ? this.closest('form') : null);
        const isSubmit = (this.type === 'submit') ||
                         (this.tagName === 'BUTTON' && (!this.type || this.type === 'submit')) ||
                         (this.getAttribute && this.getAttribute('type') === 'submit');

        let submitHandler = null;
        if (form) {
            submitHandler = () => { submitFired = true; };
            try {
                form.addEventListener('submit', submitHandler, { capture: true, once: true });
            } catch (e) {}
        }

        try {
            if (typeof this.click === 'function') {
                this.click();
                clickOk = true;
            } else {
                clickErr = 'node has no click() method';
            }
        } catch (e) {
            clickErr = (e && e.message) ? e.message : String(e);
        }

        let formSubmitOk = false;
        let formSubmitErr = null;
        if (form && isSubmit && !submitFired) {
            try {
                if (typeof form.requestSubmit === 'function') {
                    form.requestSubmit(this);
                    formSubmitOk = true;
                } else if (typeof form.submit === 'function') {
                    form.submit();
                    formSubmitOk = true;
                }
            } catch (e) {
                formSubmitErr = (e && e.message) ? e.message : String(e);
            }
        }

        if (form && submitHandler) {
            try {
                form.removeEventListener('submit', submitHandler, { capture: true });
            } catch (e) {}
        }

        return {
            clickOk: clickOk,
            clickErr: clickErr,
            isSubmit: Boolean(isSubmit),
            hasForm: Boolean(form),
            submitFired: submitFired,
            formSubmitOk: formSubmitOk,
            formSubmitErr: formSubmitErr
        };
    }"""
    call2 = cdp_send('Runtime.callFunctionOn', {
        'objectId': oid,
        'functionDeclaration': step2_3_js,
        'returnByValue': True
    })
    s2_data = call2.get('result', {}).get('result', {}).get('value', {})
    if not isinstance(s2_data, dict):
        ex = call2.get('result', {}).get('exceptionDetails', {}).get('exception', {}).get('description')
        err_msg = ex or call2.get('error', {}).get('message', 'DOM click evaluation failed')
        return f'no geometry; scroll+retry failed ({scroll_fail_desc}); DOM click raised {err_msg}', 'no_geometry', None

    click_ok = s2_data.get('clickOk', False)
    click_err = s2_data.get('clickErr')
    is_submit = s2_data.get('isSubmit', False)
    has_form = s2_data.get('hasForm', False)
    submit_fired = s2_data.get('submitFired', False)
    form_submit_ok = s2_data.get('formSubmitOk', False)
    form_submit_err = s2_data.get('formSubmitErr')

    if click_ok or form_submit_ok:
        # requestSubmit only runs when click() did not fire the form's
        # submit - so a form submit, when it ran, is what effected it.
        return None, None, ('form_submit' if form_submit_ok else 'dom_click')

    errors = [f'no geometry; scroll+retry failed ({scroll_fail_desc})']
    if click_err:
        errors.append(f'DOM click raised {click_err}')
    if has_form and is_submit and form_submit_err:
        errors.append(f'form submit raised {form_submit_err}')
    return '; '.join(errors), 'no_geometry', None

def _parse_iso_ts(ts_str):
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(ts_str.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _format_ts_age(ts_str, at_epoch=None):
    now = time.time()
    t = at_epoch if at_epoch is not None else _parse_iso_ts(ts_str)
    age_s = max(0, round(now - t)) if t is not None else None
    ts_disp = ts_str or (
        time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))
        if t is not None else 'unknown')
    age_disp = f'{age_s}s' if age_s is not None else 'unknown'
    return ts_disp, age_disp, t


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
))
def glazyr_status() -> str:
    """Bridge and browser health: current URL/title, state sequence,
    command-channel (CDP) health, last error if any, tokens served.
    Reads still work when the command channel is down - this is how
    you tell the two channels apart."""
    targets = _cdp_targets()
    cdp_ok = targets is not None
    state_ok = refresh_apc()
    url, title = page_info() if state_ok else ('', '')
    lines = ['# glazyr status',
             f'version: {_package_version()}',
             f'url: {url or "(none)"}',
             f'title: {title or "(none)"}',
             f'seq: {_state["seq"]}',
             f'state_channel (shared memory): {"live" if state_ok else "no state"}',
             f'command_channel (CDP): {"ok" if cdp_ok else "down"} (port {CDP_PORT})',
             f'reads: {_state["reads"]}  tokens_served_total: {_state["tokens_served"]}']
    # v0.2.3: report channel agreement honestly. During the Run 4
    # desync this tool claimed both channels "ok" while they pointed
    # at different pages; now it counts page targets and checks the
    # bound target against the state channel's URL.
    if targets is not None:
        pages = [t for t in targets if t.get('type') == 'page']
        lines.append(f'page_targets: {len(pages)}')
        bound = next((t for t in pages
                      if t.get('id') == _state['bound_target']), None)
        if bound is not None and url:
            if bound.get('url') == url:
                lines.append('command/state target: agree')
            else:
                lines.append(
                    f'command/state target: DESYNC (commands bound to '
                    f'{gf.redact_url(bound.get("url"))}, state shows '
                    f'{gf.redact_url(url)})')
        if len(pages) > 1:
            lines.append('# note: multiple page targets open; commands '
                         'bind to the state channel\'s page.')
    if _state['seq_at']:
        lines.append(f'state_age_s: {round(time.time() - _state["seq_at"])}')
    # v0.3.2: producer liveness + resident identity, reported honestly.
    health = producer_health()
    lines.append(f'producer: {health["status"]} ({health["detail"]})')
    res = _state['resident']
    if res:
        lines.append(f'bridge_mode: resident (pid {os.getpid()}, '
                     f'uptime_s: {round(time.time() - res["started_at"])}, '
                     f'sessions_served: {res["sessions"]})')
    else:
        lines.append('bridge_mode: per-connection (stdio)')
    if _state['last_error']:
        lines.append(f'last_error: {_state["last_error"]}')

    # v0.3.7: Error hygiene — historical records render only with timestamp +
    # age and explicit historical labeling, separated from current producer
    # state; prior-bridge-epoch records move to a single trailing history line.
    hist_block = []
    history_parts = []
    if _state['producer_died']:
        d = _state['producer_died']
        d_ts, d_age, _ = _format_ts_age(d.get('ts'), d.get('at'))
        d_epoch = d.get('bridge_epoch')
        prior_pd = bool(d_epoch and _BRIDGE_INFO['epoch']
                        and d_epoch != _BRIDGE_INFO['epoch'])
        msg = (f'producer_died: at seq {d["seq"]} on '
               f'{d["url"] or "(no page)"} - {d["detail"]} '
               f'(ts={d_ts}, age={d_age})')
        if prior_pd:
            history_parts.append(f'[historical] {msg}')
        else:
            hist_block.append(f'producer_died (historical): at seq {d["seq"]} on '
                              f'{d["url"] or "(no page)"} - {d["detail"]} '
                              f'(ts={d_ts}, age={d_age})')

    kr = _read_kill_record()
    if kr:
        kstat = 'confirmed' if kr.get('verified_dead') else 'unconfirmed'
        k_ts, k_age, k_t = _format_ts_age(kr.get('ts'))
        prior_kr = False
        if kr.get('writer_pid') is not None and kr.get('writer_pid') != os.getpid():
            prior_kr = True
        elif kr.get('launcher_pid') is not None:
            prior_kr = True
        elif k_t is not None and k_t < _BRIDGE_INFO['started_at']:
            prior_kr = True
        else:
            for entry in (kr.get('killed_pids') or []):
                if entry.get('role') in ('resident', 'private_bridge'):
                    if entry.get('epoch') and _BRIDGE_INFO['epoch'] and entry['epoch'] != _BRIDGE_INFO['epoch']:
                        prior_kr = True
                        break
        if prior_kr:
            history_parts.append(
                f'[historical] kill_record: {kstat} '
                f'(ts={k_ts}, age={k_age}, reason={kr.get("reason")})')
        else:
            hist_block.append(
                f'kill_record (historical): {kstat} '
                f'(ts={k_ts}, age={k_age}, reason={kr.get("reason")})')

    if hist_block:
        lines.append('')
        lines.extend(hist_block)
    if history_parts:
        lines.append('')
        lines.append('history: ' + '; '.join(history_parts))
    return '\n'.join(lines)

@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
))
def glazyr_peek(level: str = 'standard', force: bool = False) -> str:
    """Current page state from Glazyr shared memory, filtered.
    level: light | standard | aggressive. For fact-finding, prefer one
    standard-level read over repeated light peeks. Node ids in [brackets]
    are the handles for glazyr_click / glazyr_type. If nothing changed
    since the last read you get a short stub instead of the full state;
    pass force=true to resend it.
    May launch the local browser on first use if it isn't already running."""
    return do_peek(level, force=force)

@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
))
def glazyr_peek_raw() -> str:
    """Unfiltered page state (merged serialization, no elision). Use when
    the filtered view is missing something; costs more tokens.
    May launch the local browser on first use if it isn't already running."""
    return do_peek('none')

@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
))
def glazyr_peek_subtree(node_id: int, level: str = 'standard') -> str:
    """Serialize just one node's subtree - the targeted way to recover a
    truncated paragraph or inspect one section without a raw read.
    May launch the local browser on first use if it isn't already running."""
    ensure_browser()
    err = _guard_state_fresh()
    if err:
        _trace_read(scope='subtree', error=err,
                    provenance=_guard_error_provenance())
        return err
    node, note = resolve_node(node_id)
    if node is None:
        msg = note or f'Glazyr: node {node_id} not in current page state. Peek again.'
        _trace_read(scope='subtree', error=msg)
        return msg
    t0 = time.perf_counter()
    overlay = _state['overlay'] if level != 'none' else None
    text, _st = gf.serialize_subtree(_state['apc'], node, level, overlay,
                                     form_meta=_get_form_meta())
    read_ms = round((time.perf_counter() - t0) * 1000)
    _mark_served()
    hdr = _header()
    if hdr:
        text = hdr + '\n' + text
    if note:
        text += '\n' + note
    toks = count_tokens(text)
    _state['tokens_served'] += toks
    _state['last_error'] = None
    _trace_read(scope='subtree', toks=toks, read_ms=read_ms,
                provenance='inferred' if note else 'observed')
    return text + '\n' + _footer(toks, read_ms, level)

@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
))
def glazyr_find(query: str, limit: int = 20) -> str:
    """Locate nodes whose text, label, URL, or form field name/value
    contains the query (case-insensitive, phrase-exact substring; heading,
    paragraph, and page-title text are searched too). Use it as a locator
    to target a glazyr_peek_subtree read or a click, most useful after a
    substantive page read (glazyr_navigate full=true or glazyr_peek).
    Returns only the matched nodes and their ids with no surrounding
    parent, section, or table-header context.
    May launch the local browser on first use if it isn't already running."""
    ensure_browser()
    if not refresh_apc():
        msg = 'Glazyr: no page state yet. Navigate somewhere first.'
        _trace_read(scope='find', error=msg)
        return msg
    err = _guard_state_fresh()
    if err:
        _trace_read(scope='find', error=err,
                    provenance=_guard_error_provenance())
        return err
    t0 = time.perf_counter()
    form_meta = _get_form_meta()
    matches = gf.find_nodes(_state['apc'], query, limit, form_meta=form_meta)
    read_ms = round((time.perf_counter() - t0) * 1000)
    _mark_served()
    lines = [_header(), f'# find {query!r}: {len(matches)} match(es)']
    if _state['page_title'] and query.lower() in _state['page_title'].lower():
        lines.append(f'# page title also matches: {_state["page_title"]!r}')
    for n in matches:
        dom = n.content_attributes.common_ancestor_dom_node_id
        rendered = gf.render_node(_state['apc'], n, 'standard',
                                  _state['overlay'], form_meta=form_meta)
        if f'[{dom}]' not in rendered:
            tname = T.get(n.content_attributes.attribute_type, '?')
            rendered = f'[{dom}] {tname}\n' + rendered
        lines.append(rendered)
    text = '\n'.join(l for l in lines if l)
    toks = count_tokens(text)
    _state['tokens_served'] += toks
    _state['last_error'] = None
    _trace_read(scope='find', toks=toks, read_ms=read_ms)
    return text + '\n' + _footer(toks, read_ms, 'find')

def _url_eq(a, b):
    """URL equality tolerant of a lone trailing slash (navigating to
    https://example.com lands as https://example.com/)."""
    if not a or not b:
        return False
    return a == b or a == b + '/' or a + '/' == b

def _navigate_attempt(url, wait_s=45):
    """One navigate + confirm cycle. Returns True only when the state
    in hand is verifiably the target document - a late producer write
    from the PREVIOUS page can satisfy the seq wait with the wrong
    document, so confirmation requires a new document on the target
    host, or the state URL already being the target (same-document
    and anchor navigations create no new document).

    v0.3.4: which test confirmed the landing is recorded in
    _state['nav_evidence'] for the trace outcome's provenance."""
    _state['nav_evidence'] = None
    refresh_apc()
    old_seq = _state['seq']
    old_doc = _state['doc_key']
    cdp('Page.enable')
    cdp('Page.navigate', {'url': url})
    wait_for_new_seq(old_seq, timeout=wait_s)
    target_host = urlparse(url).hostname
    deadline = time.time() + 12
    while True:
        refresh_apc()
        if _url_eq(_state['page_url'], url):
            _state['nav_evidence'] = {'how': 'url', 'old_doc': old_doc}
            return True
        cur_host = urlparse(_state['page_url']).hostname
        if _state['doc_key'] is None:
            _state['nav_evidence'] = {'how': 'no_doc_key', 'old_doc': old_doc}
            return True
        if _state['doc_key'] != old_doc and cur_host == target_host:
            _state['nav_evidence'] = {'how': 'doc_host', 'old_doc': old_doc}
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.25)

_URL_IN_TEXT = re.compile(r'https?://[^\s\'")\]]+')

def _scrub_urls(text):
    """Free-form error text (CDP exception messages) can embed a URL.
    Credential-named query values never leave the bridge in an error:
    run every URL in the text through redact_url."""
    if not text:
        return text
    return _URL_IN_TEXT.sub(lambda m: gf.redact_url(m.group(0)), text)

def _nav_try(url, ref, wait_s=45):
    """One traced navigate attempt: (landed, error_text)."""
    try:
        return _navigate_attempt(url, wait_s=wait_s), None
    except Exception as e:
        return False, _scrub_urls(f'{type(e).__name__}: {e}')

def _validate_nav_url(url):
    """v0.3.6 (#6): allow only http://, https://, and about:blank.
    Returns None if valid, or the rejected scheme label string."""
    u = (url or '').strip()
    if not u:
        return 'empty'
    if u.lower() == 'about:blank':
        return None
    parsed = urlparse(u)
    scheme = (parsed.scheme or '').lower()
    if scheme in ('http', 'https') and parsed.netloc:
        return None
    return scheme or 'missing'


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
))
def glazyr_navigate(url: str, level: str = 'standard', full: bool = False) -> str:
    """Navigate the Glazyr browser to a URL; by default this returns an
    orientation summary (URL, title, node counts, headings only — no body,
    row, or cell values). For fact-finding, pass full=true to get the full
    page state at the given level in this same call. The returned state is
    verified to be the target page, not a late write from the previous one.

    v0.2.3: if the navigation cannot be confirmed against the state
    channel (dead renderer, wedged target), the browser is relaunched
    and the navigation retried once; if it still cannot be confirmed,
    the tool returns an explicit error - it never serves the previous
    page as if the navigation had succeeded."""
    bad_scheme = _validate_nav_url(url)
    if bad_scheme is not None:
        safe_url = gf.redact_url(url) if url else ''
        msg = (f'Glazyr error GLAZYR_SCHEME_REJECTED (scheme_rejected): '
               f'navigation to unsupported URL scheme {bad_scheme!r} is '
               f'rejected; only http://, https://, and about:blank are allowed.')
        _state['last_error'] = f'scheme_rejected: {bad_scheme} ({safe_url})'
        ref = _trace_action('navigate', url=safe_url)
        _trace_outcome(ref, 'observed', status='error',
                       error_class='scheme_rejected', error=msg)
        return msg
    ensure_browser()
    recovered = False
    ref = _trace_action('navigate', url=gf.redact_url(url))
    landed, exc = _nav_try(url, ref)
    if not landed:
        _state['last_error'] = (
            f'navigate to {gf.redact_url(url)} unconfirmed (state '
            f'still shows {gf.redact_url(_state["page_url"]) or "(none)"}); relaunched the '
            f'browser and retried')
        # A landing not seen within the wait is concluded from a
        # timeout: inferred, every time (TRACE_FORMAT 5.4).
        _trace_outcome(ref, 'asserted' if exc else 'inferred',
                       status='error', error_class='navigation_failed',
                       error=exc or (f'navigate to {gf.redact_url(url)} '
                                     f'unconfirmed (state still shows '
                                     f'{gf.redact_url(_state["page_url"]) or "(none)"})'))
        rn = _trace_action('relaunch_browser', cause='bridge_recovery')
        try:
            _force_relaunch()
        except Exception as e:
            _trace_outcome(rn, 'asserted', status='error',
                           error_class='relaunch_failed',
                           error=_scrub_urls(f'{type(e).__name__}: {e}'))
            raise
        _trace_outcome(rn, 'asserted', status='ok')
        recovered = True
        ref = _trace_action('navigate', cause='bridge_recovery', url=gf.redact_url(url))
        landed, exc = _nav_try(url, ref, wait_s=30)
        if not landed:
            _state['last_error'] = (
                f'navigate to {gf.redact_url(url)} failed after a '
                f'browser relaunch; state shows '
                f'{gf.redact_url(_state["page_url"]) or "(none)"}')
            msg = (f'Glazyr: navigation to {gf.redact_url(url)} did '
                   f'not land. The browser was relaunched and the '
                   f'navigation retried, but the state channel still '
                   f'shows {gf.redact_url(_state["page_url"]) or "(no page)"}. Nothing '
                   f'from the wrong page was served. Check '
                   f'glazyr_status and try again.')
            _trace_outcome(ref, 'asserted' if exc else 'inferred',
                           status='error', error_class='navigation_failed',
                           error=exc or msg)
            return msg
    _nav_outcome(ref, (_state['nav_evidence'] or {}).get('old_doc'))
    died = _state.pop('death_unreported', None)
    if full:
        settled = _wait_for_settle(quiet_ms=800, max_wait_ms=2500)
        out = do_peek(level, force=True, record_stub=settled)
        if not settled:
            out += '\nnote: state may still be settling'
    else:
        _state['session_last_served'].pop(_cur_session(), None)
        out = page_summary()
    if died:
        # The agent asked to go somewhere new: the navigation stands, on
        # the fresh browser, but the death is not hidden.
        out = ('# note: ' + died.replace(_ALREADY_FRESH, '') +
               ' This navigation ran on a fresh browser; anything typed or '
               'checked before is gone.\n' + out)
    if recovered:
        out = ('# note: the first navigation attempt did not land '
               '(browser wedged); the browser was relaunched and the '
               'navigation retried successfully.\n' + out)
    return out

@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
))
def glazyr_click(node_id: int, level: str = 'standard') -> str:
    """Click the element with the given node id (from glazyr_peek output).
    If the click navigates, returns the new page state; if not, returns a
    compact ack instead of resending unchanged state."""
    ensure_browser()
    err = _guard_state_fresh()
    if err:
        ref = _trace_action('click', target=_trace_target(node_id))
        _trace_outcome(ref, _guard_error_provenance(), status='error',
                       error_class='producer_dead', error=err)
        return err
    intended_sig = _intended_sig_for(node_id)
    node, note = resolve_node(node_id)
    if node is None and intended_sig is not None:
        # v0.3.6 (#1): stale/missing node -> re-peek once and re-match by text/role
        cur_seq = _state['seq']
        refresh_apc()
        if _state['seq'] == cur_seq:
            wait_for_new_seq(cur_seq, timeout=1.5)
        node, note = _rematch_for_click(intended_sig, node_id)
    if node is None:
        msg = note or f'Glazyr: node {node_id} not in current page state (stale_node). Peek again.'
        ref = _trace_action('click', target=_trace_target(node_id))
        _trace_outcome(ref, 'observed', status='error',
                       error_class='stale_node', error=msg)
        return msg
    real_id = node.content_attributes.common_ancestor_dom_node_id
    if intended_sig is None:
        intended_sig = _state['sigs'].get(real_id)
    old_seq = _state['seq']
    old_doc = _state['doc_key']
    # Write-ahead: the click exists in the record before it happens.
    ref = _trace_action('click', target=_trace_target(node_id, real_id, node))
    # A re-matched stale id caps the outcome at inferred (5.3/5.4).
    cap = 'inferred' if real_id != node_id else 'observed'
    _state['trace_action'] = ref
    try:
        try:
            err, err_class, method = _click_with_fallback(node, node_id)
        except Exception as e:
            _trace_outcome(ref, 'asserted', status='error',
                           error_class='cdp_error',
                           error=f'{type(e).__name__}: {e}')
            raise
        if err and err_class == 'stale_node' and intended_sig is not None:
            # v0.3.6 (#1): click hit a stale/detached node -> re-peek once,
            # re-match by text/role, retry once before surfacing error.
            _trace_outcome(ref, 'observed', status='error',
                           error_class='stale_node',
                           error=f'Glazyr: node {node_id}: {err}.')
            dead_ids = {node_id, real_id}
            cur_seq = _state['seq']
            refresh_apc()
            if _state['seq'] == cur_seq:
                wait_for_new_seq(cur_seq, timeout=2.0)
            m_node, m_note = _rematch_for_click(intended_sig, node_id, exclude_ids=dead_ids)
            if m_node is not None:
                node = m_node
                note = m_note
                real_id = node.content_attributes.common_ancestor_dom_node_id
                old_seq = _state['seq']
                old_doc = _state['doc_key']
                ref = _trace_action('click', cause='bridge_recovery',
                                    target=_trace_target(node_id, real_id, node))
                cap = 'inferred'
                _state['trace_action'] = ref
                try:
                    err, err_class, method = _click_with_fallback(node, real_id)
                except Exception as e:
                    _trace_outcome(ref, 'asserted', status='error',
                                   error_class='cdp_error',
                                   error=f'{type(e).__name__}: {e}')
                    raise
            else:
                msg = (f'Glazyr: node {node_id}: {err} (stale_node; re-peeked '
                       f'once but target could not be uniquely re-matched). Peek again.')
                return msg
        if err:
            ec = err_class or _classify_error(err)
            msg = f'Glazyr: node {node_id}: {err} ({ec}).'
            _trace_outcome(ref, 'asserted', status='error',
                           error_class=ec, error=msg)
            return msg
        # Bridge-asserted overlay for form controls: radios/checkboxes get a
        # CHECKED annotation the agent can see in the next peek (the producer
        # itself only writes state on navigation). v0.2.2: the asserted
        # delta also rides in the ack itself, so verifying a click no longer
        # costs a peek round-trip; checkboxes toggle honestly.
        delta = None
        a = node.content_attributes
        if T.get(a.attribute_type) == 'FORM_CONTROL':
            fc = a.form_control_data
            fct = cq.FormControlType.Name(fc.form_control_type)
            if 'RADIO' in fct:
                for oid, osig in list(_state['sigs'].items()):
                    if osig.get('name') == fc.field_name and 'RADIO' in osig.get('fctype', ''):
                        if oid in _state['overlay']:
                            _state['overlay'][oid].pop('checked', None)
                            _assert_supersede(oid, 'checked')
                _overlay_set(real_id, 'checked', 'CHECKED (bridge-asserted)')
                delta = 'asserted CHECKED'
            elif 'CHECKBOX' in fct:
                if fc.is_checked:
                    _overlay_set(real_id, 'checked', 'UNCHECKED (bridge-asserted)')
                    delta = 'asserted UNCHECKED'
                else:
                    _overlay_set(real_id, 'checked', 'CHECKED (bridge-asserted)')
                    delta = 'asserted CHECKED'
            elif 'BUTTON' in fct:
                # A button click is an assertion for the pending-fills
                # view (5.5); index it so the next new document or a
                # producer death names it as dropped.
                _assert_add(real_id, 'click')
        is_anchor = T.get(a.attribute_type) == 'ANCHOR'
        is_submit = False
        if T.get(a.attribute_type) == 'FORM_CONTROL':
            fc = a.form_control_data
            fct = cq.FormControlType.Name(fc.form_control_type)
            if 'SUBMIT' in fct:
                is_submit = True

        # Navigation = a new document. A same-document producer rewrite
        # (state refreshed, same identifier) is not a navigation.
        # For navigations (anchors/submits), continue waiting if a same-document
        # write arrived before the new document landed.
        deadline = time.time() + (12 if (is_anchor or is_submit) else 2.5)
        changed = False
        while time.time() < deadline:
            wait_for_new_seq(_state['seq'], timeout=max(0.5, deadline - time.time()))
            changed = (_state['doc_key'] != old_doc) if old_doc is not None \
                else (_state['seq'] != old_seq)
            if changed or not (is_anchor or is_submit):
                break
    finally:
        _state['trace_action'] = None
    settled = True
    if changed:
        settled = _wait_for_settle(quiet_ms=800, max_wait_ms=2500)
    new_doc = _state['doc_key']
    if changed:
        if new_doc is not None and new_doc != old_doc:
            _trace_outcome(ref, gt.weakest('observed', cap) if gt else cap,
                           status='ok', navigated=True, method=method,
                           new_url=gf.redact_url(_state['page_url']) or None,
                           new_doc_key=_doc_key_str(new_doc),
                           new_state=_state_ref())
        else:
            # seq moved but no document identity to prove a navigation.
            _trace_outcome(ref, 'inferred', status='ok', navigated='unknown',
                           method=method, new_state=_state_ref())
        out = do_peek(level, force=True, record_stub=settled)
        if not settled:
            out += '\nnote: state may still be settling'
        return (note + '\n' + out) if note else out
    # No new document within the wait: a timeout-based "false" is
    # inferred; any CHECKED delta is a bridge assertion on top.
    _trace_outcome(ref, 'inferred', status='ok', navigated=False,
                   method=method)
    ack = (f'Glazyr: clicked {_node_desc(real_id, node)}'
           + (f' → {delta} (bridge-asserted)' if delta else '')
           + f'. No navigation followed; page state unchanged '
             f'(seq={_state["seq"]}).'
           + ('' if delta else ' Any control state this click set is '
              'annotated (bridge-asserted) in the next peek.'))
    if note:
        ack = note + '\n' + ack
    toks = count_tokens(ack)
    _state['tokens_served'] += toks
    return ack + f'\n# glazyr tokens_this_read={toks} tokens_served_total={_state["tokens_served"]}'

_TYPE_SETTLE_MAX_MS = 1200


def _form_subtree_snapshot(apc, target_id):
    """Return (enclosing_form_or_container_id, {dom_id: attr_type}) for the
    form (or nearest parent container) holding target_id."""
    if apc is None:
        return None, {}
    def find_path(n, path):
        did = n.content_attributes.common_ancestor_dom_node_id
        cur = path + [n]
        if did == target_id:
            return cur
        for c in n.children_nodes:
            r = find_path(c, cur)
            if r is not None:
                return r
        return None
    path = find_path(apc.root_node, [])
    if not path:
        return None, {}
    anc = next((n for n in reversed(path[:-1])
                if T.get(n.content_attributes.attribute_type) == 'FORM'), None)
    if anc is None:
        anc = path[-2] if len(path) >= 2 else path[0]
    anc_id = anc.content_attributes.common_ancestor_dom_node_id or None
    nodes_map = {}
    def collect(n):
        did = n.content_attributes.common_ancestor_dom_node_id
        tname = T.get(n.content_attributes.attribute_type, '?')
        if did:
            nodes_map[did] = tname
        for c in n.children_nodes:
            collect(c)
    collect(anc)
    return anc_id, nodes_map


def _detect_type_rerender(seq_before, doc_before, real_id, form_root_id, form_nodes_before):
    """Check whether page state advanced materially (seq jump >= 2,
    document change, or form/sibling nodes replaced/removed)."""
    if _state['doc_key'] != doc_before:
        return True
    if _state['seq'] - seq_before >= 2:
        return True
    if real_id not in _state['nodes']:
        return True
    if form_root_id is not None and form_root_id not in _state['nodes']:
        return True
    if form_nodes_before:
        _cur_root, cur_nodes = _form_subtree_snapshot(_state['apc'], real_id)
        for did in form_nodes_before:
            if did != real_id and did not in cur_nodes:
                return True
        # Non-TEXT interactive/control/link nodes added inside the form subtree
        for did, tname in cur_nodes.items():
            if did not in form_nodes_before and tname in ('FORM_CONTROL', 'ANCHOR', 'FORM'):
                return True
    return False


@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
))
def glazyr_type(node_id: int, text: str) -> str:
    """Focus the element with the given node id and type text into it.
    The value is annotated (bridge-asserted) in subsequent peeks.
    Values typed into password (credential) fields are never echoed
    back - the annotation and the ack carry a redaction marker."""
    ensure_browser()
    err = _guard_state_fresh()
    if err:
        # Field kind unknown here: redact (the safe direction).
        ref = _trace_action('type', target=_trace_target(node_id),
                            value_redacted=True)
        _trace_outcome(ref, _guard_error_provenance(), status='error',
                       error_class='producer_dead', error=err)
        return err
    node, note = resolve_node(node_id)
    if node is None:
        msg = note or f'Glazyr: node {node_id} not in current page state. Peek again.'
        ref = _trace_action('type', target=_trace_target(node_id),
                            value_redacted=True)
        _trace_outcome(ref, 'observed', status='error',
                       error_class='stale_node', error=msg)
        return msg
    real_id = node.content_attributes.common_ancestor_dom_node_id
    node_desc = _node_desc(real_id, node)
    seq_before = _state['seq']
    doc_before = _state['doc_key']
    form_root_id, form_nodes_before = _form_subtree_snapshot(_state['apc'], real_id)
    secret = _is_credential(node)
    if secret:
        ref = _trace_action('type', target=_trace_target(node_id, real_id, node),
                            value_redacted=True)
    else:
        ref = _trace_action('type', target=_trace_target(node_id, real_id, node),
                            value=text)
    _state['trace_action'] = ref
    rerendered = False
    try:
        try:
            err = _click_node(node)
            if err:
                msg = f'Glazyr: node {node_id}: {err}.'
                _trace_outcome(ref, 'asserted', status='error',
                               error_class='no_geometry', error=msg)
                return msg
            cdp('Input.insertText', {'text': text})
        except Exception as e:
            _trace_outcome(ref, 'asserted', status='error',
                           error_class='cdp_error',
                           error=f'{type(e).__name__}: {e}')
            raise
        if secret:
            # v0.3.4 fix: never echo a credential value back (0.3.3
            # embedded value={text!r} verbatim and served it in every
            # later peek and find).
            shown = f'<redacted: {len(text)} chars, credential field>'
            _overlay_set(real_id, 'value', f'value={shown} (bridge-asserted)')
        else:
            shown = repr(text)
            _overlay_set(real_id, 'value', f'value={text!r} (bridge-asserted)')
        # v0.3.7 (Item 5): detect material page state advance / form re-render
        # during type so callers know sibling nodes may have been replaced.
        # An initial +1 seq tick (typing echo) must not end detection early;
        # return early only after a re-render or seq jump >= 2 has settled.
        last_seq, _ = read_payload()
        if not last_seq:
            last_seq = _state['seq']
        now = time.monotonic()
        last_change = now
        deadline = now + (_TYPE_SETTLE_MAX_MS / 1000.0)
        if last_seq != seq_before:
            refresh_apc()
            rerendered = _detect_type_rerender(
                seq_before, doc_before, real_id, form_root_id, form_nodes_before)
        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            if rerendered and (now - last_change) >= 0.25:
                break
            time.sleep(min(0.05, max(0.005, deadline - now)))
            seq_now, _ = read_payload()
            if seq_now and seq_now != last_seq:
                last_seq = seq_now
                last_change = time.monotonic()
                refresh_apc()
                rerendered = _detect_type_rerender(
                    seq_before, doc_before, real_id, form_root_id, form_nodes_before)
        refresh_apc()
        rerendered = _detect_type_rerender(
            seq_before, doc_before, real_id, form_root_id, form_nodes_before)
    finally:
        _state['trace_action'] = None
    # The producer never reports form values back: a fill stays
    # asserted for its whole life (FILLS_OBSERVABLE is False).
    _trace_outcome(ref, 'inferred' if real_id != node_id else 'asserted',
                   status='ok')
    ack = (f'Glazyr: typed {len(text)} chars into {node_desc} '
           f'→ value={shown} (bridge-asserted). Page state confirms it '
           f'after the next navigation.')
    if rerendered:
        ack += (f'\nnote: page state advanced to seq {_state["seq"]} during '
                f'type; sibling nodes may have been replaced — re-find before clicking.')
    if note:
        ack = note + '\n' + ack
    return ack

@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
))
def glazyr_scroll(direction: str = 'down', amount: int = 600,
                  level: str = 'standard') -> str:
    """Scroll the page down (or up) by amount pixels. Returns new state
    at the given level (or an unchanged stub - the v0 producer writes
    state on load, so scrolling does not refresh the tree)."""
    ensure_browser()
    refresh_apc()
    old_seq = _state['seq']
    old_doc = _state['doc_key']
    dy = amount if direction == 'down' else -amount
    ref = _trace_action('scroll', direction='down' if dy >= 0 else 'up',
                        amount=abs(dy))
    try:
        cdp('Input.dispatchMouseEvent', {'type': 'mouseWheel', 'x': 400, 'y': 300, 'deltaX': 0, 'deltaY': dy})
    except Exception as e:
        _trace_outcome(ref, 'asserted', status='error',
                       error_class='cdp_error',
                       error=f'{type(e).__name__}: {e}')
        raise
    wait_for_new_seq(old_seq, timeout=5)
    changed = (_state['doc_key'] != old_doc) if old_doc is not None \
        else (_state['seq'] != old_seq)
    settled = True
    if changed:
        settled = _wait_for_settle(quiet_ms=800, max_wait_ms=2500)
    _trace_outcome(ref, 'asserted', status='ok', new_state=_state_ref())
    out = do_peek(level, force=changed, record_stub=settled)
    if changed and not settled:
        out += '\nnote: state may still be settling'
    if not changed:
        out += '\n# note: scroll did not trigger a state refresh in v0 (producer writes on load); geometry in the previous state remains valid for clicks.'
    return out

# ---------- trace reader tool (v0.3.4) ----------
def _live_probe():
    """The running producer's (epoch, seq), read from the shared-memory
    header without parsing or touching _state; None if no producer."""
    path, pid = find_sem()
    if not path:
        return None
    try:
        f = os.open(path, os.O_RDONLY)
        try:
            hdr = os.pread(f, HDR, 0)
        finally:
            os.close(f)
        magic, _ver, seq, _dsize = struct.unpack_from('<IIQI', hdr, 0)
        if magic != 0x53454D41:
            return None
    except Exception:
        return None
    return {'epoch': _epoch_of(pid), 'seq': seq}

def _resolve_trace_file(file):
    if not file:
        return None
    if not file.endswith(gt.TRACE_SUFFIX):
        raise ValueError(f'not a trace file (expected *{gt.TRACE_SUFFIX}): {file}')
    return file if os.path.isabs(file) else os.path.join(_trace_dir(), file)

@mcp.tool(annotations=ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
))
def glazyr_trace(mode: str = 'summary', file: str = '', session: str = '',
                 url: str = '', since: int | None = None, limit: int = 0,
                 text: str = '', label: str = '') -> str:
    """Read this session's Glazyr Trace (a local, hash-chained record of
    reads, actions, outcomes and their provenance). Cheap by design:
    use it instead of re-reading pages.
    mode: summary (default) | tail (resume: goal, any INTERRUPTED
    action, position, live-vs-trace state, pending fills, last
    actions) | failures | url (needs url=) | since (needs since=<n>:
    what changed after event n) | verify (chain report) | note
    (records text= as your goal/subgoal/observation; label= goal |
    subgoal | observation) | export (pure read returning the full
    hash-chained event log as one JSON document with per-event class
    fields, verifiable offline with bridge/glazyr_verify.py). file=
    reads another trace (e.g. a dead session's, to resume it); session=
    restricts to one session ('*' = all, ignored by export to preserve
    chain integrity). Text views end with their own token cost, chain
    head hash and chain status; export returns raw JSON."""
    off = _trace_off_reason()
    w = _tracer()
    mode = (mode or 'summary').strip().lower()
    if mode == 'note':
        if off:
            return f'Glazyr trace: {off}; note not recorded.'
        if not text.strip():
            return 'Glazyr trace: note mode needs text=<your goal or observation>.'
        n = _emit('note', 'asserted', cause='agent', text=text,
                  label=label or None)
        if n is None:
            return f'Glazyr trace: writer disabled ({w.disabled}); note not recorded.'
        body = f'# glazyr_trace note\nrecorded note n={n}' + \
               (f' (label={label})' if label else '')
        foot = (f'# trace: {os.path.basename(w.path)} · head: {w.head}\n'
                f'# chain: ok as written by this writer (mode="verify" '
                f're-checks the file)')
        toks = count_tokens(body + '\n' + foot)
        return f'{body}\n{foot}\n# cost: {toks} tokens ({TOKENIZER})'
    if gt is None:
        return f'Glazyr trace: {off}.'
    try:
        path = _resolve_trace_file(file)
    except ValueError as e:
        return f'Glazyr trace: {e}'
    note = None
    if off:
        note = off
    elif w is not None and w.disabled:
        note = f'writer disabled ({w.disabled}) - this file stops at the failure'
    if _trace_errors['count']:
        note = ((note + '; ') if note else '') + (
            f'trace emitter errors this instance: {_trace_errors["count"]} '
            f'(last: {_trace_errors["last"]}) - events may be missing')
    if path is None:
        path = w.path if (w is not None and w.path) else None
        if path is None:
            pred = gt.find_predecessor(_trace_dir())
            hint = (f' Most recent trace from an earlier instance: '
                    f'{os.path.basename(pred)} (pass file= to read it).'
                    if pred else '')
            return (f'Glazyr trace: this bridge instance has written no events '
                    f'yet, so it has no trace file.{hint}')
    if mode == 'export':
        if w is not None and w.path and os.path.abspath(path) == os.path.abspath(w.path):
            with w.lock:
                return gt.export_trace(path, glazyr_version=VERSION)
        return gt.export_trace(path, glazyr_version=VERSION)
    return gt.build_view(path, mode=mode, caller=_cur_session(),
                         session=session, url=url, since=since,
                         limit=limit or None,
                         live_probe=_live_probe, count_tokens=count_tokens,
                         tokenizer=TOKENIZER, writer_note=note,
                         kill_record=_read_kill_record() if mode == 'tail' else None)

# ---------- resident mode (v0.3.2) ----------
def _glazyr_home():
    return os.environ.get('GLAZYR_HOME') or os.path.join(
        os.path.expanduser('~'), '.glazyr')



# The client->server methods MCP SDK 1.30.x understands. Anything
# outside this set never reaches the SDK validator (see the shield
# in pump_in inside _run_resident).
_KNOWN_METHODS = frozenset({
    'initialize', 'ping',
    'tools/list', 'tools/call',
    'prompts/list', 'prompts/get',
    'resources/list', 'resources/templates/list', 'resources/read',
    'resources/subscribe', 'resources/unsubscribe',
    'logging/setLevel', 'completion/complete',
    'roots/list', 'sampling/createMessage', 'elicitation/create',
    'tasks/get', 'tasks/result', 'tasks/list', 'tasks/cancel',
    'notifications/initialized', 'notifications/cancelled',
    'notifications/progress', 'notifications/roots/list_changed',
})


def _shield_reply(msg_id, code, message):
    """A well-formed JSON-RPC error line, written straight to the
    socket by the shield - the SDK never sees the offending line."""
    return (json.dumps({'jsonrpc': '2.0', 'id': msg_id,
                        'error': {'code': code, 'message': message}})
            + '\n').encode()


def _run_resident():
    """Single-instance resident bridge: serves MCP sessions over a
    Unix socket under ~/.glazyr, one browsing session shared by every
    attached client (v1 semantics, per scope). Started detached by
    the launcher; exits after GLAZYR_RESIDENT_IDLE_S seconds (default
    900) with no connection attached. Owns its browser: on exit the
    browser goes with it - no orphans, ever."""
    import asyncio
    import anyio
    from mcp.shared.message import SessionMessage
    from mcp.types import CallToolRequest, JSONRPCMessage

    # v0.3.3: daemonize before anything else. The launcher spawns us
    # as its child; a client that retires its process tree on
    # transport close (mcporter 0.17.x walks /proc ancestry and
    # SIGTERMs every descendant of its server process) would take
    # the resident down with it. Fork: the launcher's direct child
    # exits immediately, the real resident is orphaned to init / a
    # subreaper and starts its own session - no client's tree ever
    # contains it. The instance lock below is taken by the orphan.
    if os.fork() != 0:
        os._exit(0)
    os.setsid()
    _BRIDGE_INFO['started_at'] = time.time()
    _BRIDGE_INFO['epoch'] = _epoch_of(os.getpid())

    home = _glazyr_home()
    os.makedirs(home, exist_ok=True)
    suf = _resident_suffix()
    sock_path = os.path.join(home, f'resident{suf}.sock')
    json_path = os.path.join(home, f'resident{suf}.json')
    hb_path = os.path.join(home, f'resident{suf}.heartbeat')
    lock_path = os.path.join(home, f'resident{suf}.lock')
    idle_s = int(os.environ.get('GLAZYR_RESIDENT_IDLE_S', '900'))

    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        # Another resident owns the instance lock; it is the server.
        print('[glazyr] resident already running; exiting', flush=True)
        return

    _state['resident'] = {'started_at': time.time(),
                          'last_activity': time.time(),
                          'connections': 0, 'sessions': 0}

    def touch():
        _state['resident']['last_activity'] = time.time()

    # Serialize tool calls across sessions: one resident = one
    # browsing session, and the CDP websocket / _state are shared.
    _tool_lock = anyio.Lock()
    _orig_call = mcp._mcp_server.request_handlers.get(CallToolRequest)

    async def _locked_call(request):
        async with _tool_lock:
            touch()
            return await _orig_call(request)
    if _orig_call is not None:
        mcp._mcp_server.request_handlers[CallToolRequest] = _locked_call

    async def handle(reader, writer):
        res = _state['resident']
        res['connections'] += 1
        res['sessions'] += 1
        touch()
        # v0.3.4: one trace session per client attach. Set before the
        # session task is created so the task (and every tool call it
        # runs) inherits it. session_start is written lazily, on the
        # session's first event, so the launcher's health probes
        # (connect + hang up) leave no trace.
        sid = _new_session_id()
        _session_var.set(sid)
        sess_error = []
        read_send, read_recv = anyio.create_memory_object_stream(100)
        write_send, write_recv = anyio.create_memory_object_stream(100)

        async def pump_in():
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    # v0.3.3 protocol shield: classify the raw line
                    # before the SDK sees it. Unknown methods (the
                    # new-protocol server/discover is the famous
                    # one) used to fail SDK request-model validation
                    # inside the session; now a request gets a
                    # well-formed -32601 on the spot, and an unknown
                    # notification is dropped (JSON-RPC forbids
                    # answering notifications). Unparseable lines
                    # get -32700, non-object lines -32600 - both
                    # with id null, per spec. Known methods and
                    # responses pass through untouched.
                    try:
                        obj = json.loads(line)
                    except Exception:
                        writer.write(_shield_reply(
                            None, -32700, 'Parse error'))
                        await writer.drain()
                        continue
                    if not isinstance(obj, dict):
                        writer.write(_shield_reply(
                            None, -32600, 'Invalid Request'))
                        await writer.drain()
                        continue
                    method = obj.get('method')
                    # v0.3.4 version handshake: the launcher attaches
                    # only to a resident of its own version.
                    if method == 'glazyr/handshake' and 'id' in obj:
                        writer.write((json.dumps({
                            'jsonrpc': '2.0', 'id': obj.get('id'),
                            'result': {'name': 'glazyr-bridge',
                                       'version': _package_version(),
                                       'bridge_version': VERSION,
                                       'pid': os.getpid(),
                                       'home': home,
                                       'cdp_port': CDP_PORT}}) + '\n').encode())
                        await writer.drain()
                        continue
                    if method is not None and \
                            method not in _KNOWN_METHODS:
                        if 'id' in obj:
                            writer.write(_shield_reply(
                                obj.get('id'), -32601,
                                f'Method not found: {method}'))
                            await writer.drain()
                        continue
                    try:
                        msg = JSONRPCMessage.model_validate_json(line)
                    except Exception as exc:
                        await read_send.send(exc)
                        continue
                    await read_send.send(SessionMessage(msg))
            except Exception:
                pass
            finally:
                try:
                    await read_send.aclose()
                except Exception:
                    pass

        async def pump_out():
            try:
                async for msg in write_recv:
                    data = (msg.message.root.model_dump_json(
                        by_alias=True, exclude_none=True) + '\n')
                    writer.write(data.encode())
                    await writer.drain()
            except Exception:
                pass

        sess = asyncio.ensure_future(mcp._mcp_server.run(
            read_recv, write_send,
            mcp._mcp_server.create_initialization_options(),
            raise_exceptions=False))

        # v0.3.3 per-connection guard: a session that ends in an
        # exception is logged here and closes only its own
        # connection (the finally below) - never the resident.
        def _sess_done(fut):
            if fut.cancelled():
                return
            exc = fut.exception()
            if exc is not None:
                sess_error.append(exc)
                print(f'[glazyr] session ended with error: {exc!r}',
                      flush=True)
        sess.add_done_callback(_sess_done)
        pin = asyncio.ensure_future(pump_in())
        pout = asyncio.ensure_future(pump_out())
        try:
            await asyncio.wait([sess, pin],
                                 return_when=asyncio.FIRST_COMPLETED)
        except Exception as exc:
            print(f'[glazyr] connection wait failed: {exc!r}',
                  flush=True)
        finally:
            for t in (sess, pin, pout):
                t.cancel()
            try:
                writer.close()
            except Exception:
                pass
            res['connections'] -= 1
            touch()
            # Courtesy marker only (nothing may depend on it). A bridge
            # cannot know whether the task finished: agent_exit / error.
            w = _tracer()
            if w is not None:
                w.session_end(sid, 'error' if sess_error else 'agent_exit')

    async def main():
        try:
            os.unlink(sock_path)
        except FileNotFoundError:
            pass
        server = await asyncio.start_unix_server(handle, path=sock_path)
        with open(json_path, 'w') as f:
            json.dump({'pid': os.getpid(), 'sock': sock_path,
                       'version': _package_version(),
                       'cdp_port': CDP_PORT,
                       'started_at': time.time()}, f)
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        for sig_name in ('SIGTERM', 'SIGINT'):
            try:
                loop.add_signal_handler(getattr(__import__('signal'),
                                                sig_name), stop.set)
            except Exception:
                pass

        def heartbeat():
            while not stop.is_set():
                try:
                    with open(hb_path, 'w') as f:
                        f.write(str(time.time()))
                except Exception:
                    pass
                # v0.3.4: freshness between calls - shares the trace
                # writer lock with the tool path.
                try:
                    _heartbeat_producer_check()
                except Exception:
                    pass
                res = _state['resident']
                if res['connections'] == 0 and \
                        time.time() - res['last_activity'] > idle_s:
                    loop.call_soon_threadsafe(stop.set)
                    return
                time.sleep(5)
        threading.Thread(target=heartbeat, daemon=True).start()

        print(f'[glazyr] resident bridge up (pid {os.getpid()}, '
              f'socket {sock_path}, idle timeout {idle_s}s)', flush=True)
        async with server:
            await stop.wait()
        # Clean shutdown: our browser goes with us, rendezvous files
        # are removed, the instance lock releases on process exit.
        popen = _state['browser']
        browser_kills = []
        if popen is not None and popen.poll() is None:
            bpid = popen.pid
            sig_used = 'SIGTERM'
            try:
                os.killpg(bpid, 15)
            except Exception:
                try:
                    popen.terminate()
                except Exception:
                    pass
            t0 = time.time()
            while _pid_alive(bpid) and time.time() - t0 < 3.0:
                time.sleep(0.1)
            if _pid_alive(bpid):
                sig_used = 'SIGKILL'
                try:
                    os.killpg(bpid, 9)
                except Exception:
                    try:
                        popen.kill()
                    except Exception:
                        pass
                t1 = time.time()
                while _pid_alive(bpid) and time.time() - t1 < 3.0:
                    time.sleep(0.1)
            browser_kills.append({'pid': bpid, 'epoch': _epoch_of(bpid), 'role': 'browser',
                                  'signal': sig_used,
                                  'confirmed_dead': not _pid_alive(bpid)})
        shell_victims = ([] if (_state.get('browser') is None and _other_bridge_owns_port())
                         else _shell_pids())
        for pid in shell_victims:
            try:
                os.kill(pid, 9)
            except Exception:
                pass
            t2 = time.time()
            while _pid_alive(pid) and time.time() - t2 < 2.0:
                time.sleep(0.1)
            browser_kills.append({'pid': pid, 'role': 'browser',
                                  'signal': 'SIGKILL',
                                  'confirmed_dead': not _pid_alive(pid)})
        _write_kill_record('resident_shutdown',
                           killed_pids=[{'pid': os.getpid(), 'epoch': _epoch_of(os.getpid()),
                                         'role': 'resident',
                                         'signal': 'SIGTERM', 'confirmed_dead': True}],
                           browser_pids=browser_kills)
        for f in (sock_path, json_path, hb_path):
            try:
                os.unlink(f)
            except Exception:
                pass
        print('[glazyr] resident bridge exiting', flush=True)

    anyio.run(main)

if __name__ == '__main__':
    if '--resident' in sys.argv:
        _run_resident()
    else:
        # A per-connection (stdio) bridge is one client attach: one
        # trace session for the life of the process.
        _session_var.set(f'{_instance()}.stdio')
        try:
            mcp.run()
        finally:
            _w = _tracer() if _tracer_box['w'] is not None else None
            if _w is not None:
                _w.session_end(_cur_session(), 'agent_exit')
