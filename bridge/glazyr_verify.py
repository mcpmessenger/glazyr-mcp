#!/usr/bin/env python3
"""Standalone stock-Python-3 verifier for Glazyr trace exports.

Usage:
    python3 glazyr_verify.py <export.json>

Verifies the RFC 8785 (JCS) SHA-256 hash chain across all exported events
using only the Python 3 standard library (no Glazyr install or third-party
packages required). Prints PASS or FAIL plus event counts by class, and
exits 0 on PASS or 1 on FAIL.
"""
import collections
import hashlib
import io
import json
import math
import re
import sys

GENESIS = hashlib.sha256(b'').hexdigest()
REQUIRED_HEADERS = ('format', 'glazyr_version', 'exported_at', 'event_count', 'chain_head')

_INT_MIN = -(2 ** 53) + 1
_INT_MAX = 2 ** 53 - 1
_ESCAPE_RE = re.compile(r'[\x00-\x1f\\"]')
_ESCAPE_MAP = {
    '\\': '\\\\',
    '"': '\\"',
    '\b': '\\b',
    '\f': '\\f',
    '\n': '\\n',
    '\r': '\\r',
    '\t': '\\t',
}
for _i in range(0x20):
    _ESCAPE_MAP.setdefault(chr(_i), f'\\u{_i:04x}')


def _jcs_str(s, sink):
    sink.write(b'"')
    escaped = _ESCAPE_RE.sub(lambda m: _ESCAPE_MAP[m.group(0)], s)
    try:
        sink.write(escaped.encode('utf-8'))
    except UnicodeEncodeError as e:
        raise ValueError('string contains invalid Unicode scalar (surrogate)') from e
    sink.write(b'"')


def _jcs_float(f, sink):
    if math.isnan(f) or math.isinf(f):
        raise ValueError(f'{f} is not representable in JCS')
    if f == 0:
        sink.write(b'0')
        return
    if f < 0:
        sink.write(b'-')
        _jcs_float(-f, sink)
        return
    stringified = str(f)
    exponent_str = ''
    exponent_value = 0
    q = stringified.find('e')
    if q > 0:
        exponent_str = stringified[q:]
        if exponent_str[2:3] == '0':
            exponent_str = exponent_str[:2] + exponent_str[3:]
        stringified = stringified[:q]
        exponent_value = int(exponent_str[1:])
    first = stringified
    dot = ''
    last = ''
    q = stringified.find('.')
    if q > 0:
        dot = '.'
        first = stringified[:q]
        last = stringified[q + 1:]
    if last == '0':
        dot = ''
        last = ''
    if 0 < exponent_value < 21:
        first += last
        last = ''
        dot = ''
        exponent_str = ''
        q = exponent_value - len(first)
        while q >= 0:
            q -= 1
            first += '0'
    elif -7 < exponent_value < 0:
        last = first + last
        first = '0'
        dot = '.'
        exponent_str = ''
        q = exponent_value
        while q < -1:
            q += 1
            last = '0' + last
    sink.write(f'{first}{dot}{last}{exponent_str}'.encode('ascii'))


def _jcs_dump(obj, sink):
    if obj is None:
        sink.write(b'null')
    elif isinstance(obj, bool):
        sink.write(b'true' if obj else b'false')
    elif isinstance(obj, int):
        if obj < _INT_MIN or obj > _INT_MAX:
            raise ValueError(f'{obj} exceeds safe integer domain for JCS')
        sink.write(str(obj).encode('utf-8'))
    elif isinstance(obj, str):
        _jcs_str(obj, sink)
    elif isinstance(obj, float):
        _jcs_float(obj, sink)
    elif isinstance(obj, (list, tuple)):
        sink.write(b'[')
        for idx, elem in enumerate(obj):
            if idx > 0:
                sink.write(b',')
            _jcs_dump(elem, sink)
        sink.write(b']')
    elif isinstance(obj, dict):
        try:
            items = sorted(obj.items(), key=lambda kv: kv[0].encode('utf-16be'))
        except (AttributeError, UnicodeEncodeError) as e:
            raise ValueError('object keys must be valid Unicode strings') from e
        sink.write(b'{')
        for idx, (k, v) in enumerate(items):
            if idx > 0:
                sink.write(b',')
            _jcs_str(k, sink)
            sink.write(b':')
            _jcs_dump(v, sink)
        sink.write(b'}')
    else:
        raise ValueError(f'unsupported type: {type(obj).__name__}')


def hash_event(ev):
    """Hash one exported event after stripping the export-added 'class' field."""
    raw = {k: v for k, v in ev.items() if k != 'class'}
    sink = io.BytesIO()
    _jcs_dump(raw, sink)
    return hashlib.sha256(sink.getvalue()).hexdigest()


def _reject_constant(c):
    raise ValueError(f'non-JSON constant {c}')


def _print_result(ok, summary, fmt, ver, counts):
    print(f'{"PASS" if ok else "FAIL"}: {summary}')
    print(f'format: {fmt} · glazyr_version: {ver}')
    print('counts by class:')
    if counts:
        for cls, n in sorted(counts.items()):
            print(f'  {cls}: {n}')
    else:
        print('  (none)')


def verify_export_doc(doc):
    """Verify an already-parsed export JSON document.
    Returns (ok, summary, fmt, ver, counts)."""
    if not isinstance(doc, dict):
        return False, 'root JSON value must be an object', '?', '?', collections.Counter()
    fmt = doc.get('format', '?')
    ver = doc.get('glazyr_version', '?')
    missing = [h for h in REQUIRED_HEADERS if h not in doc]
    events = doc.get('events')
    counts = collections.Counter()
    if isinstance(events, list):
        for ev in events:
            if not isinstance(ev, dict):
                counts['<invalid>'] += 1
            else:
                cls = ev.get('class')
                counts[cls if isinstance(cls, str) and cls else '<missing>'] += 1
    if missing:
        return False, f'missing header field(s): {", ".join(missing)}', fmt, ver, counts
    if not isinstance(events, list):
        return False, 'missing or invalid "events" list', fmt, ver, counts

    expected_prev = GENESIS
    last_hash = GENESIS
    prev_idx = None
    prev_n = None

    for idx, ev in enumerate(events):
        if not isinstance(ev, dict):
            return False, f'invalid event at index {idx}: expected object', fmt, ver, counts
        ev_n = ev.get('n', idx + 1)
        cls = ev.get('class')
        if not isinstance(cls, str) or not cls:
            return False, f'missing class at index {idx} (n={ev_n})', fmt, ver, counts
        if 'kind' in ev and cls != ev['kind']:
            return (False,
                    f'class mismatch at index {idx} (n={ev_n}): '
                    f'class={cls!r} != kind={ev["kind"]!r}',
                    fmt, ver, counts)
        if ev.get('prev_hash') != expected_prev:
            if prev_idx is None:
                return (False,
                        f'broken chain at index {idx} (n={ev_n}): '
                        f'prev_hash does not match genesis hash',
                        fmt, ver, counts)
            return (False,
                    f'broken chain at index {prev_idx} (n={prev_n}): '
                    f'outgoing hash does not match next event prev_hash',
                    fmt, ver, counts)
        try:
            h = hash_event(ev)
        except ValueError as e:
            return False, f'canonicalization failed at index {idx} (n={ev_n}): {e}', fmt, ver, counts
        expected_prev = h
        last_hash = h
        prev_idx = idx
        prev_n = ev_n

    if doc.get('event_count') != len(events):
        return (False,
                f'event_count mismatch: header={doc.get("event_count")!r} != actual={len(events)}',
                fmt, ver, counts)
    if doc.get('chain_head') != last_hash:
        if events:
            return (False,
                    f'broken chain at index {prev_idx} (n={prev_n}): '
                    f'final event hash does not match chain_head',
                    fmt, ver, counts)
        return (False,
                'broken chain: chain_head does not match genesis hash for empty export',
                fmt, ver, counts)
    if 'class_counts' in doc and doc['class_counts'] != dict(sorted(counts.items())):
        return (False,
                f'class_counts mismatch: header={doc["class_counts"]!r} != actual={dict(sorted(counts.items()))!r}',
                fmt, ver, counts)

    return True, f'{len(events)} events verified (chain_head={last_hash})', fmt, ver, counts


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] in ('-h', '--help'):
        print('FAIL: usage: python3 glazyr_verify.py <export.json>')
        return 1
    path = args[0]
    try:
        with open(path, 'r', encoding='utf-8') as f:
            doc = json.load(f, parse_constant=_reject_constant)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        print(f'FAIL: cannot read or parse {path}: {e}')
        return 1

    ok, summary, fmt, ver, counts = verify_export_doc(doc)
    _print_result(ok, summary, fmt, ver, counts)
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
