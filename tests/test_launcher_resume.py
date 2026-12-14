import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAUNCHER = os.path.join(REPO, 'launcher.js')
NODE_BIN = os.environ.get('GLAZYR_TEST_NODE', 'node')


def make_valid_bundle():
    """Build a valid .tar.xz bundle containing package/headless_shell."""
    shell_bytes = b'#!/bin/sh\necho fake-glazyr-shell\n'
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:xz') as tf:
        ti = tarfile.TarInfo('glazyr-browser/headless_shell')
        ti.size = len(shell_bytes)
        ti.mode = 0o755
        tf.addfile(ti, io.BytesIO(shell_bytes))
    bundle_bytes = buf.getvalue()
    return (
        bundle_bytes,
        hashlib.sha256(bundle_bytes).hexdigest(),
        hashlib.sha256(shell_bytes).hexdigest(),
    )


def make_home(base, name):
    home = os.path.join(base, name)
    os.makedirs(os.path.join(home, 'venv', 'bin'), exist_ok=True)
    py_stub = os.path.join(home, 'venv', 'bin', 'python')
    with open(py_stub, 'w') as f:
        f.write('#!/bin/sh\nexit 0\n')
    os.chmod(py_stub, 0o755)
    return home


class LauncherResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='glazyr-resume-test-')
        self.bundle, self.bundle_sha, self.shell_sha = make_valid_bundle()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_launcher(self, home, url, sha=None, extra_env=None, timeout=30):
        env = dict(os.environ,
                   GLAZYR_HOME=home,
                   GLAZYR_BUNDLE_URL=url,
                   GLAZYR_BUNDLE_SHA256=sha or self.bundle_sha,
                   GLAZYR_RESIDENT='off')
        if extra_env:
            env.update(extra_env)
        return subprocess.run([NODE_BIN, LAUNCHER],
                              env=env, capture_output=True, text=True, timeout=timeout)

    def test_206_resume_after_truncation_sends_range_and_if_range(self):
        bundle = self.bundle
        etag = '"v1-etag"'
        last_mod = 'Mon, 23 Nov 2026 03:33:34 GMT'
        requests_log = []
        cut = max(16, len(bundle) // 3)

        class Server(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *a): pass
            def do_GET(self):
                requests_log.append({
                    'range': self.headers.get('Range'),
                    'if_range': self.headers.get('If-Range'),
                })
                rng = self.headers.get('Range')
                if not rng:
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(bundle)))
                    self.send_header('ETag', etag)
                    self.send_header('Last-Modified', last_mod)
                    self.send_header('Accept-Ranges', 'bytes')
                    self.end_headers()
                    self.wfile.write(bundle[:cut])
                    self.wfile.flush()
                    self.close_connection = True
                    return
                start = int(rng.split('=')[1].split('-')[0])
                rem = bundle[start:]
                self.send_response(206)
                self.send_header('Content-Length', str(len(rem)))
                self.send_header('Content-Range', f'bytes {start}-{len(bundle)-1}/{len(bundle)}')
                self.send_header('ETag', etag)
                self.send_header('Last-Modified', last_mod)
                self.end_headers()
                self.wfile.write(rem)

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Server)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            home = make_home(self.tmp, 'resume206')
            url = f'http://127.0.0.1:{srv.server_address[1]}/bundle.tar.xz'

            r1 = self._run_launcher(home, url)
            self.assertNotEqual(r1.returncode, 0)
            partials = [f for f in os.listdir(home) if f.startswith('bundle-') and f.endswith('.tar.xz')]
            self.assertEqual(len(partials), 1)
            self.assertEqual(os.path.getsize(os.path.join(home, partials[0])), cut)
            with open(os.path.join(home, partials[0] + '.meta.json')) as mf:
                meta = json.load(mf)
            self.assertEqual(meta['etag'], etag)

            r2 = self._run_launcher(home, url)
            self.assertEqual(r2.returncode, 0, msg=r2.stderr)
            self.assertEqual(requests_log[1]['range'], f'bytes={cut}-')
            self.assertEqual(requests_log[1]['if_range'], etag)
            self.assertTrue(os.path.exists(os.path.join(home, 'browser', 'headless_shell')))
            self.assertEqual([f for f in os.listdir(home) if f.startswith('bundle-')], [])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_200_clean_restart_when_server_ignores_range(self):
        bundle = self.bundle
        seen_ranges = []

        class Server(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *a): pass
            def do_GET(self):
                seen_ranges.append(self.headers.get('Range'))
                self.send_response(200)
                self.send_header('Content-Length', str(len(bundle)))
                self.send_header('ETag', '"fresh-v2"')
                self.end_headers()
                self.wfile.write(bundle)

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Server)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            home = make_home(self.tmp, 'restart200')
            url = f'http://127.0.0.1:{srv.server_address[1]}/bundle.tar.xz'
            partial = os.path.join(home, 'bundle-999998.tar.xz')
            with open(partial, 'wb') as f:
                f.write(b'stale-prefix-bytes')
            with open(partial + '.meta.json', 'w') as f:
                json.dump({'url': url, 'etag': '"old-v1"', 'total': len(bundle)}, f)

            r = self._run_launcher(home, url)
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            self.assertEqual(seen_ranges[0], f'bytes={len(b"stale-prefix-bytes")}-')
            self.assertIn('restarting clean download', r.stderr.lower())
            self.assertTrue(os.path.exists(os.path.join(home, 'browser', 'headless_shell')))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_206_etag_mismatch_restarts_cleanly_without_splicing(self):
        bundle = self.bundle
        seen_requests = []

        class Server(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *a): pass
            def do_GET(self):
                rng = self.headers.get('Range')
                seen_requests.append((rng, self.headers.get('If-Range')))
                if rng:
                    start = int(rng.split('=')[1].split('-')[0])
                    rem = bundle[start:]
                    self.send_response(206)
                    self.send_header('Content-Length', str(len(rem)))
                    self.send_header('Content-Range', f'bytes {start}-{len(bundle)-1}/{len(bundle)}')
                    self.send_header('ETag', '"new-etag"')
                    self.end_headers()
                    self.wfile.write(rem)
                else:
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(bundle)))
                    self.send_header('ETag', '"new-etag"')
                    self.end_headers()
                    self.wfile.write(bundle)

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Server)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            home = make_home(self.tmp, 'mismatch206')
            url = f'http://127.0.0.1:{srv.server_address[1]}/bundle.tar.xz'
            partial = os.path.join(home, 'bundle-999997.tar.xz')
            with open(partial, 'wb') as f:
                f.write(b'\x00' * 32)
            with open(partial + '.meta.json', 'w') as f:
                json.dump({'url': url, 'etag': '"old-etag"', 'total': len(bundle)}, f)

            r = self._run_launcher(home, url)
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            self.assertEqual(len(seen_requests), 2)
            self.assertEqual(seen_requests[0], ('bytes=32-', '"old-etag"'))
            self.assertEqual(seen_requests[1], (None, None))
            self.assertIn('metadata mismatch', r.stderr.lower())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_416_complete_partial_proceeds_to_hash_and_extracts(self):
        bundle = self.bundle
        seen_ranges = []

        class Server(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *a): pass
            def do_GET(self):
                seen_ranges.append(self.headers.get('Range'))
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{len(bundle)}')
                self.send_header('ETag', '"exact-etag"')
                self.end_headers()

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Server)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            home = make_home(self.tmp, 'complete416')
            url = f'http://127.0.0.1:{srv.server_address[1]}/bundle.tar.xz'
            partial = os.path.join(home, 'bundle-999996.tar.xz')
            with open(partial, 'wb') as f:
                f.write(bundle)

            r = self._run_launcher(home, url)
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            self.assertEqual(seen_ranges, [f'bytes={len(bundle)}-'])
            self.assertIn('http 416', r.stderr.lower())
            self.assertIn('checksum verified', r.stderr.lower())
            self.assertTrue(os.path.exists(os.path.join(home, 'browser', 'headless_shell')))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_416_oversized_and_unknown_total_restart_cleanly(self):
        bundle = self.bundle

        for mode in ('oversized', 'unknown'):
            seen = []

            class Server(http.server.BaseHTTPRequestHandler):
                protocol_version = 'HTTP/1.1'
                def log_message(self, *a): pass
                def do_GET(self):
                    rng = self.headers.get('Range')
                    seen.append(rng)
                    if rng:
                        self.send_response(416)
                        if mode == 'oversized':
                            self.send_header('Content-Range', f'bytes */{len(bundle)}')
                        else:
                            self.send_header('Content-Range', 'bytes */*')
                        self.end_headers()
                    else:
                        self.send_response(200)
                        self.send_header('Content-Length', str(len(bundle)))
                        self.end_headers()
                        self.wfile.write(bundle)

            srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Server)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                home = make_home(self.tmp, f'mode_{mode}')
                url = f'http://127.0.0.1:{srv.server_address[1]}/bundle.tar.xz'
                partial = os.path.join(home, 'bundle-999995.tar.xz')
                with open(partial, 'wb') as f:
                    f.write(bundle + b'extra-garbage')

                r = self._run_launcher(home, url)
                self.assertEqual(r.returncode, 0, msg=r.stderr)
                self.assertEqual(len(seen), 2)
                self.assertIsNotNone(seen[0])
                self.assertIsNone(seen[1])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_concurrent_launches_do_not_corrupt_partials(self):
        bundle = self.bundle
        half = len(bundle) // 2
        barrier = threading.Barrier(2, timeout=10)
        observed_two = threading.Event()
        partial_names = []
        lock = threading.Lock()
        home = make_home(self.tmp, 'concurrent')

        class Server(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *a): pass
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', str(len(bundle)))
                self.end_headers()
                self.wfile.write(bundle[:half])
                self.wfile.flush()
                barrier.wait()
                # Wait briefly for both live Node processes to create and flush their PID partials
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    files = sorted(f for f in os.listdir(home)
                                   if f.startswith('bundle-') and f.endswith('.tar.xz'))
                    if len(files) == 2:
                        with lock:
                            partial_names.append(files)
                        observed_two.set()
                        break
                    time.sleep(0.02)
                observed_two.wait(timeout=1.0)
                self.wfile.write(bundle[half:])

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Server)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f'http://127.0.0.1:{srv.server_address[1]}/bundle.tar.xz'
            env = dict(os.environ,
                       GLAZYR_HOME=home,
                       GLAZYR_BUNDLE_URL=url,
                       GLAZYR_BUNDLE_SHA256=self.bundle_sha,
                       GLAZYR_RESIDENT='off')
            p1 = subprocess.Popen([NODE_BIN, LAUNCHER], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            p2 = subprocess.Popen([NODE_BIN, LAUNCHER], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            _, err1 = p1.communicate(timeout=30)
            _, err2 = p2.communicate(timeout=30)
            self.assertEqual(p1.returncode, 0, msg=err1)
            self.assertEqual(p2.returncode, 0, msg=err2)
            self.assertTrue(any(len(files) == 2 for files in partial_names), msg=partial_names)
            self.assertTrue(os.path.exists(os.path.join(home, 'browser', 'headless_shell')))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()