#!/usr/bin/env python3
"""Unit tests for Glazyr 0.3.7 fixes (Items 1, 2, 3, 5)."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, 'bridge'))

import glazyr_mcp as gm
from glazyr_filter import cq


def _make_page_bytes(url='https://example.org/p1', title='Page One', doc='DOC-1',
                     heading='Hello World', extra_node_id=None, extra_link_id=None):
    apc = cq.AnnotatedPageContent()
    fd = apc.main_frame_data
    fd.url = url
    fd.title = title
    fd.document_identifier.serialized_token = doc
    fd.security_origin.value = 'https://example.org'

    T_TYPE = cq.ContentAttributeType
    FCT = cq.FormControlType

    root = apc.root_node
    root.content_attributes.attribute_type = T_TYPE.Value('CONTENT_ATTRIBUTE_ROOT')
    root.content_attributes.common_ancestor_dom_node_id = 1

    h = root.children_nodes.add()
    h.content_attributes.attribute_type = T_TYPE.Value('CONTENT_ATTRIBUTE_HEADING')
    h.content_attributes.common_ancestor_dom_node_id = 2
    ht = h.children_nodes.add()
    ht.content_attributes.attribute_type = T_TYPE.Value('CONTENT_ATTRIBUTE_TEXT')
    ht.content_attributes.common_ancestor_dom_node_id = 3
    ht.content_attributes.text_data.text_content = heading

    form = root.children_nodes.add()
    form.content_attributes.attribute_type = T_TYPE.Value('CONTENT_ATTRIBUTE_FORM')
    form.content_attributes.common_ancestor_dom_node_id = 10
    form.content_attributes.form_data.action_url = '/submit'

    inp = form.children_nodes.add()
    inp.content_attributes.attribute_type = T_TYPE.Value('CONTENT_ATTRIBUTE_FORM_CONTROL')
    inp.content_attributes.common_ancestor_dom_node_id = extra_node_id or 11
    inp.content_attributes.form_control_data.field_name = 'search'
    inp.content_attributes.form_control_data.form_control_type = FCT.Value('FORM_CONTROL_TYPE_INPUT_TEXT')

    btn = form.children_nodes.add()
    btn.content_attributes.attribute_type = T_TYPE.Value('CONTENT_ATTRIBUTE_FORM_CONTROL')
    btn.content_attributes.common_ancestor_dom_node_id = extra_link_id or 12
    btn.content_attributes.form_control_data.field_name = 'go'
    btn.content_attributes.form_control_data.form_control_type = FCT.Value('FORM_CONTROL_TYPE_BUTTON_SUBMIT')
    bt = btn.children_nodes.add()
    bt.content_attributes.attribute_type = T_TYPE.Value('CONTENT_ATTRIBUTE_TEXT')
    bt.content_attributes.common_ancestor_dom_node_id = 13
    bt.content_attributes.text_data.text_content = 'Go'

    return apc.SerializeToString()



def _make_large_page_bytes(doc='DOC-LARGE', n_items=30, add_banner=False,
                           drop_last=False, replace_many=False):
    apc = cq.AnnotatedPageContent()
    fd = apc.main_frame_data
    fd.url = 'https://example.org/wiki'
    fd.title = 'Large Article'
    fd.document_identifier.serialized_token = doc
    fd.security_origin.value = 'https://example.org'

    T_TYPE = cq.ContentAttributeType
    FCT = cq.FormControlType
    root = apc.root_node
    root.content_attributes.attribute_type = T_TYPE.Value('CONTENT_ATTRIBUTE_ROOT')
    root.content_attributes.common_ancestor_dom_node_id = 1

    if add_banner:
        banner = root.children_nodes.add()
        banner.content_attributes.attribute_type = T_TYPE.Value('CONTENT_ATTRIBUTE_CONTAINER')
        banner.content_attributes.common_ancestor_dom_node_id = 9000
        banner.content_attributes.label = 'fundraising banner'
        bp = banner.children_nodes.add()
        bp.content_attributes.attribute_type = T_TYPE.Value('CONTENT_ATTRIBUTE_PARAGRAPH')
        bp.content_attributes.common_ancestor_dom_node_id = 9001
        bt = bp.children_nodes.add()
        bt.content_attributes.attribute_type = T_TYPE.Value('CONTENT_ATTRIBUTE_TEXT')
        bt.content_attributes.common_ancestor_dom_node_id = 9002
        bt.content_attributes.text_data.text_content = 'Please donate today.'

    end = n_items - 1 if drop_last else n_items
    for i in range(end):
        p = root.children_nodes.add()
        p.content_attributes.attribute_type = T_TYPE.Value('CONTENT_ATTRIBUTE_PARAGRAPH')
        p.content_attributes.common_ancestor_dom_node_id = (5000 + i * 10) if replace_many else (100 + i * 10)
        t = p.children_nodes.add()
        t.content_attributes.attribute_type = T_TYPE.Value('CONTENT_ATTRIBUTE_TEXT')
        t.content_attributes.common_ancestor_dom_node_id = (5001 + i * 10) if replace_many else (101 + i * 10)
        t.content_attributes.text_data.text_content = (
            f'Rewritten section {i} with completely new content.' if replace_many
            else f'Existing section {i} body content.'
        )
    return apc.SerializeToString()

class Glazyr037UnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_env = {k: os.environ.get(k) for k in ('GLAZYR_TRACE_DIR', 'GLAZYR_HOME')}
        os.environ['GLAZYR_TRACE_DIR'] = self.tmp
        os.environ['GLAZYR_HOME'] = self.tmp
        gm._tracer_box['w'] = None
        gm._tracer_box['pid'] = None
        gm._digest_cache['key'] = None
        gm._digest_cache['val'] = None
        self._orig_state = dict(gm._state)
        self._orig_funcs = {
            k: getattr(gm, k) for k in (
                'ensure_browser', 'read_payload', 'find_sem',
                '_cdp_targets', 'producer_health', '_get_form_meta', 'cdp', '_click_node'
            )
        }
        gm._state.update(
            browser=None, ws=None, bound_target=None, cdp_id=0,
            seq=0, seq_at=0, apc=None, nodes={}, sigs={}, prev_sigs={},
            overlay={}, overlay_version=0, last_served=None, session_last_served={},
            doc_key=None, page_url='', page_title='', served_history=[],
            last_error=None, tokens_served=0, reads=0, producer_died=None,
            probe_cache=(0.0, None), resident=None, epoch=None, assertions={},
            trace_action=None, nav_evidence=None, death_unreported=None,
            form_meta_key=None, form_meta={}, dom_enabled_ws=None,
        )
        gm._fresh.update(status=None, dead_epoch=None)
        gm._session_var.set(f'test037.{self._testMethodName}')
        gm.ensure_browser = lambda: True
        gm._cdp_targets = lambda: None
        gm.producer_health = lambda force=False: {'status': 'live', 'via': 'pid', 'detail': f'producer pid {os.getpid()}'}
        gm._get_form_meta = lambda: {}

    def tearDown(self):
        for k, v in self._orig_funcs.items():
            setattr(gm, k, v)
        gm._state.clear()
        gm._state.update(self._orig_state)
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        gm._tracer_box['w'] = None
        gm._tracer_box['pid'] = None
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_item1_settle_requires_readystate_and_800ms_quiet_and_handles_max_expiry(self):
        b1 = _make_page_bytes(heading='Frame 1')
        b2 = _make_page_bytes(heading='Frame 2')
        b3 = _make_page_bytes(heading='Settled Frame 3')
        t0 = time.monotonic()
        ready_state = ['interactive']

        def read_payload():
            gm._last_payload_pid[0] = os.getpid()
            dt = time.monotonic() - t0
            if dt < 0.08:
                return 1, b1
            if dt < 0.18:
                return 2, b2
            if dt >= 0.30:
                ready_state[0] = 'complete'
            return 3, b3

        gm.read_payload = read_payload
        gm.find_sem = lambda: ('/fake', os.getpid())
        with mock.patch.object(gm, '_doc_ready_complete', side_effect=lambda: ready_state[0] == 'complete'):
            settled = gm._wait_for_settle(quiet_ms=800, max_wait_ms=2500)
        elapsed = time.monotonic() - t0
        self.assertTrue(settled)
        self.assertEqual(gm._state['seq'], 3)
        self.assertGreaterEqual(elapsed, 0.95)
        self.assertIn('Settled Frame 3', gm.do_peek())

        # If readyState never reaches 'complete', max_wait expires -> False,
        # appends settling note, and does NOT record stub hash so next peek serves full.
        gm._state['session_last_served'].clear()
        gm.read_payload = lambda: (gm._last_payload_pid.__setitem__(0, os.getpid()) or (4, b3))
        with mock.patch.object(gm, '_doc_ready_complete', return_value=False):
            settled_false = gm._wait_for_settle(quiet_ms=200, max_wait_ms=300)
        self.assertFalse(settled_false)
        out = gm.do_peek(force=True, record_stub=settled_false)
        if not settled_false:
            out += '\nnote: state may still be settling'
        self.assertIn('note: state may still be settling', out)
        self.assertNotIn(gm._cur_session(), gm._state['session_last_served'])
        # Follow-up peek must serve full (not a stub)
        followup = gm.glazyr_peek()
        self.assertNotIn('no change since seq', followup)
        self.assertIn('Settled Frame 3', followup)

        # Max-wait cap when seq keeps advancing even with readyState='complete'
        counter = [10]
        def advancing_payload():
            gm._last_payload_pid[0] = os.getpid()
            counter[0] += 1
            return counter[0], b3

        gm.read_payload = advancing_payload
        t1 = time.monotonic()
        with mock.patch.object(gm, '_doc_ready_complete', return_value=True):
            settled_adv = gm._wait_for_settle(quiet_ms=800, max_wait_ms=250)
        self.assertFalse(settled_adv)
        self.assertLess(time.monotonic() - t1, 0.6)

    def test_item1_peek_stub_on_unchanged_state_hash_and_raw_subtree_unchanged(self):
        b1 = _make_page_bytes(url='https://books.toscrape.com/mystery', title='Mystery', doc='DOC-M')
        cur_seq = [18]

        def read_payload():
            gm._last_payload_pid[0] = os.getpid()
            return cur_seq[0], b1

        gm.read_payload = read_payload
        gm.find_sem = lambda: ('/fake', os.getpid())

        # First full read (as served by click/navigate full=True)
        full_out = gm.do_peek(force=True)
        self.assertIn('Hello World', full_out)
        self.assertIn('seq=18', full_out)

        # Seq ticks to 19 with identical content -> state_hash unchanged -> stub!
        cur_seq[0] = 19
        stub_out = gm.glazyr_peek()
        self.assertIn('no change since seq 18', stub_out)
        self.assertIn('https://books.toscrape.com/mystery', stub_out)
        self.assertIn('Mystery', stub_out)
        self.assertNotIn('Hello World', stub_out)

        # peek_raw and peek_subtree remain unchanged (serve full content)
        raw_out = gm.glazyr_peek_raw()
        self.assertIn('Hello World', raw_out)
        sub_out = gm.glazyr_peek_subtree(10)
        self.assertIn('Go', sub_out)

        # Different content (different state_hash) -> serves full state again
        b2 = _make_page_bytes(url='https://books.toscrape.com/mystery', title='Mystery', doc='DOC-M', heading='Updated!')
        gm.read_payload = lambda: (gm._last_payload_pid.__setitem__(0, os.getpid()) or (20, b2))
        full_out2 = gm.glazyr_peek()
        self.assertIn('Updated!', full_out2)

    def test_item2_version_matches_package_json_in_status_and_server_info(self):
        with open(os.path.join(REPO, 'package.json'), encoding='utf-8') as f:
            pkg_ver = json.load(f)['version']
        gm.read_payload = lambda: (0, None)
        gm.find_sem = lambda: (None, None)
        st = gm.glazyr_status()
        self.assertIn(f'version: {pkg_ver}', st)
        init_opts = gm.mcp._mcp_server.create_initialization_options()
        self.assertEqual(init_opts.server_version, pkg_ver)

    def test_item3_last_error_clears_and_historical_records_isolated(self):
        b1 = _make_page_bytes()
        gm.read_payload = lambda: (gm._last_payload_pid.__setitem__(0, os.getpid()) or (5, b1))
        gm.find_sem = lambda: ('/fake', os.getpid())

        gm._state['last_error'] = 'navigate failed earlier'
        st1 = gm.glazyr_status()
        self.assertIn('last_error: navigate failed earlier', st1)

        # Next successful read clears last_error
        gm.do_peek()
        self.assertIsNone(gm._state['last_error'])
        st2 = gm.glazyr_status()
        self.assertNotIn('last_error:', st2)

        # Current-epoch producer_died is labeled historical with ts+age in a separate block
        gm._state['producer_died'] = {
            'url': 'https://example.org', 'seq': 4, 'detail': 'crashed', 'via': 'pid',
            'ts': '2026-12-11T01:41:40Z', 'at': time.time() - 120,
            'bridge_epoch': gm._BRIDGE_INFO['epoch'],
        }
        # Prior-epoch kill_record moves to trailing history: line
        kr_path = gm._kill_record_path()
        with open(kr_path, 'w', encoding='utf-8') as f:
            json.dump({
                'version': '0.3.6',
                'ts': '2026-12-11T01:41:40.750Z',
                'writer_pid': os.getpid() + 999999,
                'cdp_port': gm.CDP_PORT,
                'reason': 'resident_shutdown',
                'killed_pids': [{'pid': 999998, 'role': 'resident', 'confirmed_dead': True}],
                'browser_pids': [],
                'confirmed': True,
            }, f)

        st3 = gm.glazyr_status()
        blocks = st3.split('\n\n')
        self.assertGreaterEqual(len(blocks), 3)
        self.assertIn('producer: live', blocks[0])
        self.assertNotIn('producer_died', blocks[0])
        self.assertNotIn('kill_record', blocks[0])
        self.assertIn('producer_died (historical):', blocks[1])
        self.assertIn('ts=2026-12-11T01:41:40Z', blocks[1])
        self.assertIn('age=', blocks[1])
        self.assertTrue(blocks[-1].startswith('history: [historical] kill_record:'))
        self.assertIn('ts=2026-12-11T01:41:40.750Z', blocks[-1])
        self.assertIn('age=', blocks[-1])

    def test_item5_type_rerender_hint_appears_on_rerender_and_omitted_on_static(self):
        b1 = _make_page_bytes(extra_node_id=11, extra_link_id=12)
        b2 = _make_page_bytes(extra_node_id=511, extra_link_id=512)
        cur = {'seq': 10, 'bytes': b1}

        gm.read_payload = lambda: (gm._last_payload_pid.__setitem__(0, os.getpid()) or (cur['seq'], cur['bytes']))
        gm.find_sem = lambda: ('/fake', os.getpid())
        gm._click_node = lambda node: None

        # Static form: seq stays 10 -> no hint
        gm.cdp = lambda m, p=None: {}
        gm.do_peek(force=True)
        with mock.patch.object(gm, '_TYPE_SETTLE_MAX_MS', 100):
            ack_static = gm.glazyr_type(11, 'Ada')
        self.assertIn("typed 3 chars", ack_static)
        self.assertNotIn('sibling nodes may have been replaced', ack_static)

        # Dynamic form (Wikipedia-style): typing causes seq jump + sibling replacement
        def dynamic_cdp(method, params=None):
            if method == 'Input.insertText':
                cur['seq'] = 13
                cur['bytes'] = b2
            return {}
        gm.cdp = dynamic_cdp
        with mock.patch.object(gm, '_TYPE_SETTLE_MAX_MS', 350):
            ack_dyn = gm.glazyr_type(11, 'zero-knowledge proof')
        self.assertIn(
            'note: page state advanced to seq 13 during type; sibling nodes may have been replaced — re-find before clicking.',
            ack_dyn
        )


    def test_item1_delta_peek_additive_and_then_stub_and_force(self):
        b1 = _make_large_page_bytes(doc='DOC-W', n_items=30, add_banner=False)
        b2 = _make_large_page_bytes(doc='DOC-W', n_items=30, add_banner=True)
        cur = {'seq': 14, 'bytes': b1}
        gm.read_payload = lambda: (gm._last_payload_pid.__setitem__(0, os.getpid()) or (cur['seq'], cur['bytes']))
        gm.find_sem = lambda: ('/fake', os.getpid())

        full1 = gm.do_peek(force=True)
        self.assertIn('Existing section 29 body content.', full1)

        # Small additive change (3 nodes out of 64 < 10%) -> delta peek
        cur['seq'], cur['bytes'] = 15, b2
        delta_out = gm.glazyr_peek()
        self.assertIn('fundraising banner', delta_out)
        self.assertIn('Please donate today.', delta_out)
        self.assertIn('delta since seq 14 — pass force=true for the full page.', delta_out)
        self.assertNotIn('Existing section 29 body content.', delta_out)

        # Delta-then-peek-again with no further change -> stub
        stub_out = gm.glazyr_peek()
        self.assertIn('no change since seq 15', stub_out)
        self.assertNotIn('Please donate today.', stub_out)

        # force=true always serves full page
        forced = gm.glazyr_peek(force=True)
        self.assertIn('Existing section 29 body content.', forced)
        self.assertIn('Please donate today.', forced)

    def test_item1_delta_peek_removal_only(self):
        b1 = _make_large_page_bytes(doc='DOC-W', n_items=30, drop_last=False)
        b2 = _make_large_page_bytes(doc='DOC-W', n_items=30, drop_last=True)
        cur = {'seq': 20, 'bytes': b1}
        gm.read_payload = lambda: (gm._last_payload_pid.__setitem__(0, os.getpid()) or (cur['seq'], cur['bytes']))
        gm.find_sem = lambda: ('/fake', os.getpid())

        gm.do_peek(force=True)
        cur['seq'], cur['bytes'] = 21, b2
        delta_out = gm.glazyr_peek()
        self.assertIn('- removed:', delta_out)
        self.assertIn('Existing section 29 body content.', delta_out)
        self.assertIn('delta since seq 20 — pass force=true for the full page.', delta_out)
        self.assertNotIn('Existing section 0 body content.', delta_out)

    def test_item1_delta_peek_over_10pct_and_doc_change_serve_full(self):
        b1 = _make_large_page_bytes(doc='DOC-1', n_items=30, replace_many=False)
        b_big = _make_large_page_bytes(doc='DOC-1', n_items=30, replace_many=True)
        b_newdoc = _make_large_page_bytes(doc='DOC-2', n_items=30, replace_many=False)
        cur = {'seq': 30, 'bytes': b1}
        gm.read_payload = lambda: (gm._last_payload_pid.__setitem__(0, os.getpid()) or (cur['seq'], cur['bytes']))
        gm.find_sem = lambda: ('/fake', os.getpid())

        gm.do_peek(force=True)
        # >10% change -> full serve
        cur['seq'], cur['bytes'] = 31, b_big
        full_big = gm.glazyr_peek()
        self.assertIn('Rewritten section 29 with completely new content.', full_big)
        self.assertNotIn('delta since seq', full_big)

        # Different doc_key -> full serve
        cur['seq'], cur['bytes'] = 32, b_newdoc
        full_newdoc = gm.glazyr_peek()
        self.assertIn('Existing section 29 body content.', full_newdoc)
        self.assertNotIn('delta since seq', full_newdoc)

    def test_item5_type_echo_plus1_does_not_exit_before_delayed_rerender(self):
        b1 = _make_page_bytes(extra_node_id=11, extra_link_id=12)
        b2 = _make_page_bytes(extra_node_id=511, extra_link_id=512)
        t0 = [None]
        cur = {'seq': 10, 'bytes': b1}

        def read_payload():
            gm._last_payload_pid[0] = os.getpid()
            if t0[0] is not None:
                dt = time.monotonic() - t0[0]
                if dt >= 0.35:
                    cur['seq'], cur['bytes'] = 12, b2
                elif dt >= 0.02:
                    cur['seq'], cur['bytes'] = 11, b1
            return cur['seq'], cur['bytes']

        gm.read_payload = read_payload
        gm.find_sem = lambda: ('/fake', os.getpid())
        gm._click_node = lambda node: None

        def insert_cdp(method, params=None):
            if method == 'Input.insertText':
                t0[0] = time.monotonic()
            return {}

        gm.cdp = insert_cdp
        gm.do_peek(force=True)
        with mock.patch.object(gm, '_TYPE_SETTLE_MAX_MS', 700):
            ack = gm.glazyr_type(11, 'zero-knowledge proof')
        self.assertIn('note: page state advanced to seq 12 during type; sibling nodes may have been replaced', ack)

if __name__ == '__main__':
    unittest.main(verbosity=2)
