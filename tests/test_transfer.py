"""Offline Chromium regressions for upload failures hidden by expect_response."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from playwright.sync_api import sync_playwright
from videa_uploader._transfer import transfer_video


@unittest.skipUnless(os.getenv('VIDEA_BROWSER_TESTS') == '1', 'Set VIDEA_BROWSER_TESTS=1')
class TransferBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.video = Path(self.tmp.name) / 'video.mp4'
        self.video.write_bytes(b'local-fixture-never-uploaded')
        self.context = self.browser.new_context()
        self.addCleanup(self.context.close)
        self.context.set_offline(True)
        self.page = self.context.new_page()
        self.url = 'https://videa.hu/upload?token=secret-token'
        self.snapshots = []

    def fixture(self, *, status=200, body=None, abort=False, stall=False, no_start=False,
                waiting=False, unrelated=False, progress=False, delayed=False):
        script = """
        document.querySelector('#upFile').onchange = e => {
          const xhr = new XMLHttpRequest();
          xhr.open('POST', '/upload?token=secret-token');
          xhr.send(e.target.files[0]);
        };
        """
        if stall or waiting:
            script = "XMLHttpRequest.prototype.send = function() {" + (
                "this.upload.dispatchEvent(new ProgressEvent('progress', {loaded: 12, total: 99, lengthComputable: true}));" +
                ("this.upload.dispatchEvent(new Event('load'));" if waiting else '')
                ) + '};' + script
        if no_start:
            script = "document.querySelector('#upFile').onchange = () => {throw new Error('secret-password');};"
        if unrelated:
            script = script.replace("const xhr = new XMLHttpRequest();", """
              fetch('/advert?token=secret-token', {method:'POST'}).catch(() => {});
              const xhr = new XMLHttpRequest();""")
        if progress:
            script = """XMLHttpRequest.prototype.send = function() {
              let loaded = 0;
              window.progressTimer = setInterval(() => {
                loaded += 4;
                this.upload.dispatchEvent(new ProgressEvent('progress', {loaded, total:999, lengthComputable:true}));
              }, 50);
            };""" + script
        if delayed:
            script = 'setTimeout(() => {' + script + '}, 1000);'
        fixture = '<input id="upFile" type="file"><script>' + script + '</script>'
        def route(r):
            if '/advert' in r.request.url:
                r.abort('failed')
            elif r.request.method == 'GET':
                r.fulfill(status=200, content_type='text/html', body=fixture)
            elif abort:
                r.abort('connectionreset')
            else:
                r.fulfill(status=status, content_type='application/json',
                          body=body if body is not None else json.dumps({'response': {'code': 0, 'vcode': 'abcdefghijkl1234'}}))
        self.context.route('**/*', route)
        self.page.goto('https://videa.hu/feltoltes')

    def transfer(self, **kwargs):
        options = dict(timeout_seconds=5, stall_timeout_seconds=0.15)
        options.update(kwargs)
        with redirect_stdout(io.StringIO()):
            return transfer_video(self.page, self.video, self.url,
                                  report=self.snapshots.append, **options)

    def test_success_and_diagnostics_do_not_contain_response_or_credentials(self):
        self.fixture()
        data = self.transfer()
        self.assertEqual(data['response']['vcode'], 'abcdefghijkl1234')
        self.assertEqual(self.snapshots[-1]['phase'], 'finished')
        self.assertEqual(self.snapshots[-1]['status'], 200)
        self.assertNotIn('secret', json.dumps(self.snapshots))
        self.assertNotIn('body', self.snapshots[-1])
        self.assertFalse(self.page.evaluate("() => '__videaUploaderTransfer' in window"))

    def test_file_selection_waits_for_deferred_change_handler(self):
        self.fixture(delayed=True)
        self.assertEqual(self.transfer()['response']['code'], 0)
        self.assertEqual(self.snapshots[-1]['phase'], 'finished')

    def test_network_reset_reports_failure_instead_of_waiting_for_total_timeout(self):
        self.fixture(abort=True)
        with self.assertRaisesRegex(RuntimeError, 'megszakadt.*ERR_CONNECTION_RESET'):
            self.transfer()
        self.assertEqual(self.snapshots[-1]['network_error'], 'net::ERR_CONNECTION_RESET')

    def test_http_and_non_json_responses_are_not_success(self):
        for status, body, expected in ((413, '{}', 'HTTP 413'), (200, '<html>secret-token</html>', 'ismeretlen')):
            with self.subTest(status=status):
                self.fixture(status=status, body=body)
                with self.assertRaisesRegex(RuntimeError, expected) as error:
                    self.transfer()
                self.assertNotIn('secret', str(error.exception))

    def test_stalled_upload_and_stalled_response_are_distinguished(self):
        for waiting, phase in ((False, 'sending'), (True, 'waiting_response')):
            with self.subTest(waiting=waiting):
                self.fixture(stall=True, waiting=waiting)
                with self.assertRaisesRegex(RuntimeError, 'elakadt: '+phase):
                    self.transfer()
                self.assertEqual(self.snapshots[-1]['loaded'], 12)

    def test_javascript_rejection_never_leaks_the_error_text(self):
        self.fixture(no_start=True)
        with self.assertRaisesRegex(RuntimeError, 'not_started.*JavaScript-hibák: 1') as error:
            self.transfer()
        self.assertNotIn('secret', str(error.exception))
        self.assertNotIn('secret', json.dumps(self.snapshots))

    def test_unrelated_failed_requests_do_not_abort_a_successful_upload(self):
        self.fixture(unrelated=True)
        self.assertEqual(self.transfer()['response']['code'], 0)

    def test_progress_prevents_idle_timeout_but_total_timeout_is_still_enforced(self):
        self.fixture(progress=True)
        with self.assertRaisesRegex(RuntimeError, 'teljes időkorlátot'):
            self.transfer(timeout_seconds=0.8)
        self.assertGreater(self.snapshots[-1]['loaded'], 0)
