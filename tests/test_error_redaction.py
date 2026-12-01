#!/usr/bin/env python3
"""0.3.5 regression: navigate error text must not leak credential-bearing
URLs. A failed navigate embeds the target URL and the still-showing page
URL in its agent-facing message, last_error, and trace error. Both can
carry credential-named query values (a GET form puts ?password= in the
URL). They must leave the bridge redacted, like every other URL surface.
"""
import os
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, 'bridge'))

TARGET = 'https://shop.test/checkout?otp=123456&item=9'
SHOWING = 'https://bank.test/home?password=hunter2&next=/x'


class NavigateErrorRedaction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp()
        os.environ['GLAZYR_TRACE_DIR'] = cls.d
        import glazyr_mcp as gm
        cls.gm = gm

    def test_scrub_urls(self):
        gm = self.gm
        out = gm._scrub_urls('boom at https://x.test/a?password=hunter2&ok=1 end')
        self.assertNotIn('hunter2', out)
        self.assertIn('REDACTED', out)
        self.assertIn('ok=1', out)
        self.assertEqual(gm._scrub_urls('no urls here'), 'no urls here')
        self.assertEqual(gm._scrub_urls(''), '')

    def test_failed_navigate_message_and_trace(self):
        gm = self.gm
        gm.ensure_browser = lambda: None
        gm._navigate_attempt = lambda url, wait_s=45: False
        gm._force_relaunch = lambda: None
        gm._state['page_url'] = SHOWING
        fn = getattr(gm.glazyr_navigate, 'fn', gm.glazyr_navigate)
        msg = fn(TARGET)
        self.assertIn('did not land', msg)
        for secret in ('hunter2', '123456'):
            self.assertNotIn(secret, msg)
            self.assertNotIn(secret, gm._state['last_error'])
        self.assertIn('REDACTED', msg)
        # the trace file carries the same error text; it must be clean too
        blob = ''
        for root, _, files in os.walk(self.d):
            for f in files:
                blob += open(os.path.join(root, f), errors='ignore').read()
        self.assertNotIn('hunter2', blob)
        self.assertNotIn('123456', blob)


if __name__ == '__main__':
    unittest.main()
