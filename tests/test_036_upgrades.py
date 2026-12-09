#!/usr/bin/env python3
"""Unit tests for Glazyr 0.3.6 upgrades (items #1-#10)."""
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, 'bridge'))

import glazyr_filter as gf
import glazyr_mcp as gm
import glazyr_trace as gt
from glazyr_filter import cq


def _make_node(attr_type, dom_id, text='', label='', action_url='',
               field_name='', field_value='', fctype=None, required=False,
               href='', children=None, label_for=0):
    n = cq.ContentNode()
    a = n.content_attributes
    a.attribute_type = attr_type
    a.common_ancestor_dom_node_id = dom_id
    if label:
        a.label = label
    if label_for:
        a.label_for_dom_node_id = label_for
    if text:
        a.text_data.text_content = text
    if action_url:
        a.form_data.action_url = action_url
    if fctype is not None or field_name or required:
        a.form_control_data.field_name = field_name
        a.form_control_data.field_value = field_value
        if fctype is not None:
            a.form_control_data.form_control_type = fctype
        if required:
            a.form_control_data.is_required = True
    if href:
        a.anchor_data.url = href
    for c in (children or []):
        n.children_nodes.add().CopyFrom(c)
    return n


def _make_form_apc():
    apc = cq.AnnotatedPageContent()
    apc.main_frame_data.url = 'https://example.org/forms/post'
    apc.main_frame_data.title = 'Order Form'
    apc.main_frame_data.security_origin.value = 'https://example.org'

    T_TYPE = cq.ContentAttributeType
    FCT = cq.FormControlType

    root = _make_node(T_TYPE.CONTENT_ATTRIBUTE_ROOT, 1, children=[
        _make_node(T_TYPE.CONTENT_ATTRIBUTE_CONTAINER, 2, children=[
            _make_node(T_TYPE.CONTENT_ATTRIBUTE_FORM, 10, action_url='/post', children=[
                _make_node(T_TYPE.CONTENT_ATTRIBUTE_CONTAINER, 11, label_for=12, children=[
                    _make_node(T_TYPE.CONTENT_ATTRIBUTE_TEXT, 110, text='Customer Name'),
                ]),
                _make_node(T_TYPE.CONTENT_ATTRIBUTE_FORM_CONTROL, 12,
                           field_name='custname', fctype=FCT.FORM_CONTROL_TYPE_INPUT_TEXT,
                           required=True),
                _make_node(T_TYPE.CONTENT_ATTRIBUTE_CONTAINER, 13, children=[
                    _make_node(T_TYPE.CONTENT_ATTRIBUTE_FORM_CONTROL, 14,
                               field_name='topping', fctype=FCT.FORM_CONTROL_TYPE_INPUT_CHECKBOX),
                    _make_node(T_TYPE.CONTENT_ATTRIBUTE_TEXT, 140, text='Bacon'),
                ]),
                _make_node(T_TYPE.CONTENT_ATTRIBUTE_CONTAINER, 15, children=[
                    _make_node(T_TYPE.CONTENT_ATTRIBUTE_FORM_CONTROL, 16,
                               field_name='topping', fctype=FCT.FORM_CONTROL_TYPE_INPUT_CHECKBOX),
                    _make_node(T_TYPE.CONTENT_ATTRIBUTE_TEXT, 160, text='Cheese'),
                ]),
            ]),
        ]),
    ])
    apc.root_node.CopyFrom(root)
    return apc


class PhaseAUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_env = os.environ.get('GLAZYR_TRACE_DIR')
        os.environ['GLAZYR_TRACE_DIR'] = self.tmp
        gm._tracer_box['w'] = None
        gm._tracer_box['pid'] = None

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop('GLAZYR_TRACE_DIR', None)
        else:
            os.environ['GLAZYR_TRACE_DIR'] = self._old_env
        gm._tracer_box['w'] = None
        gm._tracer_box['pid'] = None
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_scheme_rejection_before_launch_and_trace_class(self):
        called = []
        with mock.patch.object(gm, 'ensure_browser', side_effect=lambda: called.append(1)):
            for bad in ['view-source:https://example.com', 'javascript:alert(1)',
                        'file:///etc/passwd', 'chrome://settings', 'data:text/html,hi', '']:
                out = gm.glazyr_navigate(bad)
                self.assertIn('GLAZYR_SCHEME_REJECTED', out)
                self.assertIn('scheme_rejected', out)
        self.assertEqual(called, [], 'ensure_browser must not run on rejected schemes')
        self.assertIsNone(gm._validate_nav_url('https://example.com/a'))
        self.assertIsNone(gm._validate_nav_url('http://127.0.0.1:8080/x'))
        self.assertIsNone(gm._validate_nav_url('about:blank'))

        w = gm._tracer()
        with open(w.path, encoding='utf-8') as f:
            evs = [json.loads(line) for line in f]
        outcomes = [e for e in evs if e['kind'] == 'action_outcome']
        self.assertGreaterEqual(len(outcomes), 6)
        for o in outcomes:
            self.assertEqual(o['outcome']['status'], 'error')
            self.assertEqual(o['outcome']['error_class'], 'scheme_rejected')

    def test_form_action_absolute_and_validation_attrs(self):
        apc = _make_form_apc()
        meta = {
            10: {'method': 'POST'},
            12: {'required': True, 'maxlength': 40, 'pattern': '[A-Za-z ]+'},
        }
        std, _ = gf.serialize(apc, 'standard', form_meta=meta)
        raw, _ = gf.serialize(apc, 'none', form_meta=meta)
        for text in (std, raw):
            self.assertIn("form method=POST action='https://example.org/post'", text)
            self.assertIn("required maxlength=40 pattern='[A-Za-z ]+'", text)
            self.assertIn("label='Customer Name'", text)

    def test_find_excludes_root_container_and_matches_field_labels(self):
        apc = _make_form_apc()
        meta = {10: {'method': 'POST'}, 12: {'required': True, 'maxlength': 40, 'pattern': '[A-Za-z ]+'}}

        m_top = gf.find_nodes(apc, 'topping', form_meta=meta)
        types = [gf.T.get(n.content_attributes.attribute_type) for n in m_top]
        self.assertEqual(len(m_top), 2)
        self.assertNotIn('ROOT', types)
        self.assertNotIn('CONTAINER', types)

        m_bacon = gf.find_nodes(apc, 'Bacon', form_meta=meta)
        self.assertEqual([n.content_attributes.common_ancestor_dom_node_id for n in m_bacon], [14])

        m_cname = gf.find_nodes(apc, 'Customer Name', form_meta=meta)
        self.assertEqual([n.content_attributes.common_ancestor_dom_node_id for n in m_cname], [12])

        m_ml = gf.find_nodes(apc, 'maxlength', form_meta=meta)
        self.assertEqual([n.content_attributes.common_ancestor_dom_node_id for n in m_ml], [12])

    def test_trace_format_has_receipt_binding_note(self):
        tf = open(os.path.join(REPO, 'TRACE_FORMAT.md'), encoding='utf-8').read()
        self.assertIn('Receipt and approval-gate binding', tf)
        self.assertIn('never to `node_id` alone', tf)
        self.assertIn('error_class', tf)


class PhaseBUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_home = os.environ.get('GLAZYR_HOME')
        os.environ['GLAZYR_HOME'] = self.tmp
        os.environ['GLAZYR_TRACE_DIR'] = os.path.join(self.tmp, 'traces')
        gm._tracer_box['w'] = None
        gm._tracer_box['pid'] = None

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop('GLAZYR_HOME', None)
        else:
            os.environ['GLAZYR_HOME'] = self._old_home
        os.environ.pop('GLAZYR_TRACE_DIR', None)
        gm._tracer_box['w'] = None
        gm._tracer_box['pid'] = None
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_rematch_for_click_by_role_and_text(self):
        T_TYPE = cq.ContentAttributeType
        n1 = _make_node(T_TYPE.CONTENT_ATTRIBUTE_ANCHOR, 50, href='https://shop.test/p/1?rank=1',
                        children=[_make_node(T_TYPE.CONTENT_ATTRIBUTE_TEXT, 51, text='Robot Vacuum X')])
        n2 = _make_node(T_TYPE.CONTENT_ATTRIBUTE_ANCHOR, 150, href='https://shop.test/p/1?rank=2',
                        children=[_make_node(T_TYPE.CONTENT_ATTRIBUTE_TEXT, 151, text='Robot Vacuum X')])
        old_sig = gm._sig_of(n1)
        self.assertEqual(old_sig.get('text'), 'Robot Vacuum X')
        gm._state['nodes'] = {150: n2}
        gm._state['sigs'] = {150: gm._sig_of(n2)}
        matched, note = gm._rematch_for_click(old_sig, 50, exclude_ids={50})
        self.assertIsNotNone(matched)
        self.assertEqual(matched.content_attributes.common_ancestor_dom_node_id, 150)
        self.assertIn('re-matched to [150]', note)

    def test_kill_record_write_read_and_tail_display(self):
        rec = gm._write_kill_record(
            'launcher_kill',
            killed_pids=[{'pid': 999999, 'role': 'resident', 'signal': 'SIGTERM', 'confirmed_dead': True}],
            browser_pids=[{'pid': 999998, 'role': 'browser', 'signal': 'SIGKILL', 'confirmed_dead': True}],
        )
        self.assertIsNotNone(rec)
        self.assertTrue(rec['confirmed'])
        loaded = gm._read_kill_record()
        self.assertTrue(loaded['verified_dead'])
        self.assertEqual(loaded['still_alive'], [])

        # Confirm build_view tail mode surfaces kill_record
        w = gt.TraceWriter(os.path.join(self.tmp, 'traces'), 'glazyr-test',
                           {'name': 'glazyr-bridge', 'version': '0.3.6'},
                           gm.CAPABILITIES, stack='glazyr', tokenizer='chars/4')
        w.append('s1', 'note', 'asserted', {'cause': 'agent', 'label': 'goal', 'text': 'Resume test'})
        out = gt.build_view(w.path, mode='tail', kill_record=loaded)
        self.assertIn('kill_record: confirmed', out)

    def test_launcher_checksum_mismatch_fails_loudly(self):
        # Serve a corrupt bundle tarball over local HTTP and assert launcher fails loudly
        home = os.path.join(self.tmp, 'bad-bundle-home')
        os.makedirs(os.path.join(home, 'venv', 'bin'), exist_ok=True)
        # Stub python binary so ensureVenv passes without creating a real venv
        py_stub = os.path.join(home, 'venv', 'bin', 'python')
        with open(py_stub, 'w') as f:
            f.write('#!/bin/sh\nexit 0\n')
        os.chmod(py_stub, 0o755)

        class BadBundleHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                self.send_response(200)
                data = b'corrupt-not-a-valid-bundle'
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), BadBundleHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            env = dict(os.environ, GLAZYR_HOME=home,
                       GLAZYR_BUNDLE_URL=f'http://127.0.0.1:{port}/bundle.tar.xz')
            r = subprocess.run(['/opt/node22/bin/node', os.path.join(REPO, 'launcher.js')],
                               env=env, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('checksum mismatch', r.stderr.lower())
            self.assertFalse(os.path.exists(os.path.join(home, 'browser', 'headless_shell')))
        finally:
            srv.shutdown()

    def test_launcher_installed_shell_checksum_mismatch_fails_loudly(self):
        home = os.path.join(self.tmp, 'tampered-shell-home')
        os.makedirs(os.path.join(home, 'venv', 'bin'), exist_ok=True)
        os.makedirs(os.path.join(home, 'browser'), exist_ok=True)
        py_stub = os.path.join(home, 'venv', 'bin', 'python')
        with open(py_stub, 'w') as f:
            f.write('#!/bin/sh\nexit 0\n')
        os.chmod(py_stub, 0o755)
        shell = os.path.join(home, 'browser', 'headless_shell')
        with open(shell, 'wb') as f:
            f.write(b'tampered-binary')
        os.chmod(shell, 0o755)
        env = dict(os.environ, GLAZYR_HOME=home)
        r = subprocess.run(['/opt/node22/bin/node', os.path.join(REPO, 'launcher.js')],
                           env=env, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('checksum mismatch', r.stderr.lower())


if __name__ == '__main__':
    unittest.main()
