# Changelog

## 0.3.7 - unreleased (branch 0.3.7)

Bridge, launcher, and docs fix pass; the browser bundle (v0.3.0) is unchanged.

- **Click settle + no-change stub + delta-peek (amended Dec 10, 2026 — Amendment v2):** Actions that serve full page state (`click`, `navigate(full=True)`, `scroll` on change) wait for `document.readyState === 'complete'` AND `seq` quiet for 800 ms (max 2,500 ms; on expiry, append `note: state may still be settling` and omit stub recording). `glazyr_peek` compares against the session's last-served state for the same `doc_key`: identical `state_hash` returns a `"no change since seq N"` stub; same-doc changed `state_hash` with ≤ 10% changed nodes (added + removed + modified) serves a subtree-granularity delta (`delta since seq N — pass force=true for the full page.`) updating the session's last-served hash/seq; > 10% changed nodes, `doc_key` changes, or `force=true` serve the full page (`peek_raw` and `peek_subtree` unchanged).
- **Version visibility:** `glazyr_status` reports `version: <package.json version>` read at runtime, and MCP `initialize` `serverInfo.version` reports the same package version.
- **Error hygiene in status:** `last_error` clears after the next successful read; `kill_record` and `producer_died` render only with timestamp + age and explicit `historical` labeling, separated from current producer state (and move to a single trailing `history:` line when from a prior bridge epoch).
- **Cross-instance browser kill guard:** Before stopping a browser judged "stale or unreachable", `launcher.js` probes CDP and checks whether its owning bridge is alive; if alive and CDP answers, it takes an alternate port instead of killing.
- **Type re-render hint:** `glazyr_type` detects material state advances (`seq` jump or form subtree re-render) and appends a note advising callers to re-find before clicking.
- **Install docs:** `README.md` documents exact per-client config file paths (including Antigravity global `~/.gemini/config/mcp_config.json` and workspace `.mcp.json`) and Windows `wsl.exe` entries.

## 0.3.6 - unreleased (branch 0.3.6)

Bridge + launcher release; the browser bundle (v0.3.0) is unchanged.

- **Scheme rejection (#6):** `glazyr_navigate` validates URL schemes before any browser launch/relaunch (`http://`, `https://`, and `about:blank` only). Disallowed schemes (`view-source:`, `javascript:`, `file:`, etc.) fail in <1 s with `GLAZYR_SCHEME_REJECTED` (`error_class: "scheme_rejected"`).
- **Form semantics (#7, #9):** `form` nodes always emit the absolute `action` URL in every read mode (`peek`, `peek_raw`, `peek_subtree`, `find`) and surface `method` (`GET`/`POST`). Form controls surface validation attributes (`required`, `maxlength`, `pattern`).
- **`glazyr_find` ancestors (#8):** `ROOT` and `CONTAINER` ancestors are no longer returned as matches or counted; `find` returns deepest matching nodes and resolves form fields by their associated labels.
- **Trace receipt-binding note (#10):** `TRACE_FORMAT.md` documents that `node_id` is ephemeral across navigations/relaunches and downstream consumers must bind to URL + `seq` + field `name`/`label`, never `node_id` alone.
- **Error classes in Trace outcomes (#2):** Every failed `action_outcome` carries a one-word `error_class` (`stale_node`, `not_visible`, `click_intercepted`, `navigation_failed`, `scheme_rejected`, `producer_dead`, `no_geometry`, `cdp_error`, `relaunch_failed`).
- **Click recovery (#1):** On a stale/detached-node click failure, `glazyr_click` re-peeks once, re-matches by role/text/label/href, and retries once before surfacing the classified error.
- **Verifiable kill record (#3):** The launcher writes an atomic `kill_record.json` (confirming resident + browser death) on reclaim, `--kill`, and private-mode shutdown, and both launcher startup and `glazyr_trace(mode="tail")` verify it before resuming.
- **Configurable debug port (#4):** Settable via `GLAZYR_CDP_PORT` (or `GLAZYR_DEBUG_PORT`), defaulting to `9224`. Shared-memory discovery, browser kill scans, and resident rendezvous files are port-scoped so multiple instances run independently on one machine.
- **Browser bundle checksum verification (#5):** `launcher.js` verifies the downloaded bundle tarball and installed `headless_shell` binary against their pinned SHA-256 hashes and fails loudly on mismatch.


## 0.3.5

Bridge only; the browser bundle is unchanged.

- Fix: a failed navigate's error text could carry a credential-bearing
  URL out of the bridge. The target URL and the still-showing page URL
  are now redacted (credential-named query values stripped, per
  `redact_url`) in the agent-facing failure message, `last_error`, and
  the trace outcome; free-form exception text from the navigate attempt
  is scrubbed for embedded URLs the same way. The producer-death record
  redacts the dead page's URL at capture, so the death message and
  `glazyr_status` inherit the redaction, and the status DESYNC line
  redacts both URLs it prints. Regression coverage:
  `tests/test_error_redaction.py`.
- The external acceptance suite now fails a test when a tool returns an
  MCP error instead of treating the error text as page content (the
  miss that let a typed-then-errored `glazyr_type` pass in November);
  tests that deliberately exercise an error path opt out explicitly.


## 0.3.4

Glazyr Trace, per TRACE_FORMAT.md (Draft v0.4, copied into this repo
with its conformance fixtures). Bridge and launcher only; the browser
bundle (0.3.0) is unchanged and no producer changes were made.

- Trace writer: every client attach is a trace session. Reads
  (`state_read`, with `scope` for summary / find / subtree), write-ahead
  `action` events and their `action_outcome` (with provenance under the
  section 5.4 honesty rules), `invalidation` of bridge-asserted state,
  and `freshness` transitions of the producer are appended to
  `~/.glazyr/traces/glazyr-<pid>-<utc>.trace.jsonl`: JSON Lines, RFC 8785
  (JCS) + SHA-256 hash chain from the genesis seed, one writer lock
  shared by the tool path and the resident heartbeat. A restarted
  bridge starts a new file and links back with `session_start.continues`.
  Bridge-initiated browser relaunches are recorded as
  `cause: bridge_recovery` actions.
- New tool `glazyr_trace` (section 13): modes summary / tail / failures /
  url / since / verify / note, `file=` to read a predecessor's trace,
  a footer with the response's own token cost, the chain head hash and
  chain status, and the section 13.4 cut order under budget.
- `VERSION` constant in the bridge; the tokenizer branch taken at import
  (`cl100k` or `chars/4`) is recorded and named on every token figure.
- `_click_with_fallback` reports which method effected the click
  (`mouse` / `dom_click` / `form_submit`).
- Fix: on producer death the guard now clears the bridge overlay too
  (0.3.3 kept it, so a dead browser's typed values / CHECKED marks
  could be applied by DOM id to the fresh browser's page), bumps
  `overlay_version`, and emits `invalidation{producer_dead}`.
- Fix: a dead browser is no longer served as live. Every read called
  `ensure_browser()` before the guard; it silently replaced a dead
  browser, so the guard saw the newcomer alive, and when the new
  producer's seq equalled the old one `refresh_apc` (keyed on seq only)
  kept serving the dead page and its overlay - and actions resolved
  stale node ids against it. Producer identity (pid + start time) is now
  part of state identity: a state written by a producer other than the
  one writing now is dropped as `producer_dead` (overlay cleared,
  invalidation emitted) and the next call answers GLAZYR_PRODUCER_DEAD,
  without a second relaunch; a navigate that discovers it says so.
  `ensure_browser`'s relaunch is traced as a `bridge_recovery` action.
  Drill: `tests/test_dead_browser.py`, `tests/acceptance/drill_dead_browser.py`.
- Fix: values typed into password (credential) fields are never echoed:
  not in the type ack, not in later peeks / finds (overlay and the
  producer's own field value), not as a find match, not in the trace
  (`value_redacted: true`), and credential-named query parameters of a
  GET-submitted form show as `REDACTED` in URLs.
- Resident version handshake: the launcher attaches only to a resident
  of its own version. The resident answers `glazyr/handshake` in its
  protocol shield ({version, bridge_version, pid, home}); a resident
  of another version - or a pre-0.3.4 one, which has no handshake - is
  stopped and replaced, never attached to (one resident owns the
  browser per machine, so a private bridge beside it is not an option).
  Residents for this home are also found by /proc scan, so one whose
  resident.json / socket were deleted while it kept the instance lock is
  reclaimed instead of forcing a 30 s wait and a private-bridge fallback
  on every call. Limitation: launchers older than 0.3.4 have no
  handshake and still attach to whatever resident answers.
  Drill: `tests/acceptance/drill_version_handshake.py`.
- Launcher: adds `rfc8785` to the bridge venv (and to venvs created by
  earlier versions). Without it the bridge runs with tracing off and
  `glazyr_trace` says why. `GLAZYR_TRACE=off` disables tracing;
  `GLAZYR_TRACE_DIR` moves it.

Compatibility: all 0.3.3 tools and outputs unchanged apart from the two
fixes; diagnostic suite 19/19 PASS (same as 0.3.3); Gauntlet smoke
outputs byte-identical to the 0.3.3 post-publish smoke.

## 0.3.3 - 2026-11-24

Resident-mode survival fixes, found by the v0.3.2 registry smoke
test. Bridge only; the launcher and the browser bundle (0.3.0) are
unchanged.

- The resident bridge now daemonizes at startup (fork + setsid).
  Some clients (mcporter 0.17.x) retire their whole process tree
  on transport close; the resident, spawned by the launcher, was
  a descendant of the client's server process and received
  SIGTERM with the tree - page state was lost between calls.
  Orphaned to init, the resident is in no client's tree and
  survives.
- A protocol shield classifies raw socket lines before the MCP
  SDK validator: unknown methods (e.g. the new-protocol
  `server/discover`) get a well-formed JSON-RPC -32601, unknown
  notifications are dropped, malformed lines get -32700 / -32600,
  and a session that ends in an exception closes only its own
  connection - the resident keeps serving.

Compatibility: no tool or protocol changes for existing clients;
verified against the newest-protocol client path (two-call state
persistence) and by an OpenClaw end-to-end regression run (8/8).

## 0.3.2 - 2026-11-24

Baseline import of the shipped 0.3.2 sources into version control
(0.3.2 was originally released from a staging tree). Resident
bridge session, producer liveness / state-freshness checks,
suite-runner fix.
