"""Videa-feltöltés tesztjei hamis böngészővel, külső műveletek nélkül."""

import json
from html import escape
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from playwright.sync_api import TimeoutError as PlaywrightTimeout

import videa_uploader.upload as u


VCODE = 'abcdefghijkl1234'
PARAMS = {'upload_url': 'https://upload.videa.hu/upload', 'maxfilesize': 1000,
          'upload_limit_bytes': 2000, 'upload_limit_seconds': 7200}


def response(data, *, ok=True):
    result = MagicMock(ok=ok)
    result.status = 200 if ok else 500
    result.json.return_value = {'response': data}
    return result


class UploadTests(unittest.TestCase):
    def test_multiword_tags_are_entered_separately_and_confirmed(self):
        page = MagicMock()
        tags = ['Series 25 magyar felirattal', 'Series 25 rész', 'Series 25']
        locators = {}
        page.locator.side_effect = lambda selector: locators.setdefault(selector, MagicMock())
        page.locator('.videa-keyword[data-value]').evaluate_all.return_value = tags
        u.fill_metadata(page, 'Title', 'Description', tags=tags)
        field = page.locator('#video-upload-keywords-text')
        self.assertEqual([c.args[0] for c in field.fill.call_args_list], tags)
        self.assertEqual([c.args[0] for c in field.press.call_args_list], ['Enter'] * 3)

    def test_unregistered_tags_stop_before_metadata_is_saved(self):
        page = MagicMock()
        page.locator.return_value.evaluate_all.return_value = []
        with self.assertRaisesRegex(RuntimeError, 'címkét'):
            u.fill_metadata(page, 'Title', '', tags=['Missing tag'])

    def test_tags_are_normalized_and_invalid_tags_fail_before_upload(self):
        self.assertEqual(u.normalize_tags([' Series 25 ', 'Series 25', 'Series 26']), ['Series 25', 'Series 26'])
        for tags in ('one string', [''], ['two,tags'], ['<tag>'], ['a\nb'], [123]):
            with self.subTest(tags=tags), tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
                video = Path(tmp) / 'video.mp4'
                video.write_bytes(b'video')
                with self.assertRaises(ValueError):
                    u.upload_video(video, title='Title', tags=tags)
                playwright.assert_not_called()
                self.assertFalse(video.with_suffix('.videa.json').exists())

    def test_force_preserves_previous_state_and_uploads_again(self):
        for status in ('complete', 'transferring'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
                video = Path(tmp) / 'video.webm'
                video.write_bytes(b'video')
                target = Path(tmp) / 'custom.json'
                previous = json.dumps({'file': {}, 'status': status, 'url': 'old-url'})
                target.write_text(previous)
                _, page = self.setup_browser(playwright)
                transfer, saved = MagicMock(), MagicMock()
                transfer.value = response({'code': 0, 'vcode': VCODE})
                saved.value = response({'code': 0})
                page.expect_response.return_value.__enter__.side_effect = [saved]
                url = u.upload_video(video, title='New title', force=True, headless=True,
                                     state_path=target, session_path=Path(tmp) / 'session.json')
                self.assertEqual(url, u.HOME + '/player?v=' + VCODE)
                backups = list(Path(tmp).glob('custom.backup-*.json'))
                self.assertEqual(len(backups), 1)
                self.assertEqual(backups[0].read_text(), previous)
                self.assertEqual(json.loads(target.read_text())['status'], 'complete')
                self.transfer.assert_called_once()
                playwright.return_value.__enter__.return_value.chromium.launch.assert_called_once_with(headless=True)

    def setup_browser(self, playwright):
        browser = playwright.return_value.__enter__.return_value.chromium.launch.return_value
        context = browser.new_context.return_value
        context.storage_state.return_value = {'cookies': [], 'origins': []}
        page = context.new_page.return_value
        page.url = u.HOME + '/feltoltes'
        page.locator.return_value.all_text_contents.return_value = [
            'page = new VIDEA.pages.feltoltes(' + json.dumps(PARAMS) + ');']
        self.transfer = self.enterContext(patch('videa_uploader.upload.transfer_video',
            return_value={'response': {'code': 0, 'vcode': VCODE}}))
        return browser, page

    def test_parameters_are_read_from_real_page_shape(self):
        self.assertEqual(u.upload_parameters(['unrelated',
            'page = new VIDEA.pages.feltoltes(' + json.dumps(PARAMS) + ');']), PARAMS)
        with self.assertRaisesRegex(RuntimeError, 'beállításai'):
            u.upload_parameters(['page = new VIDEA.pages.other({"a":1});'])

    def test_success_requires_both_responses_and_restart_does_not_launch_browser(self):
        with tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
            video = Path(tmp) / 'episode.mp4'
            video.write_bytes(b'video')
            session = Path(tmp) / 'session.json'
            browser, page = self.setup_browser(playwright)
            transfer = MagicMock()
            transfer.value = response({'code': 0, 'vcode': VCODE})
            saved = MagicMock()
            saved.value = response({'code': 0})
            page.expect_response.return_value.__enter__.side_effect = [saved]
            url = u.upload_video(video, title='Test episode', session_path=session)
            self.assertEqual(url, u.HOME + '/player?v=' + VCODE)
            state = json.loads(video.with_suffix('.videa.json').read_text())
            self.assertEqual(state['status'], 'complete')
            self.assertEqual(page.expect_response.call_count, 1)
            browser.close.assert_called_once()
            self.assertEqual(session.stat().st_mode & 0o777, 0o600)
            u.upload_video(video, title='Test episode', session_path=session)
            self.assertEqual(playwright.call_count, 1)

    def test_uncertain_transfer_is_not_retried_on_restart(self):
        with tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
            video = Path(tmp) / 'episode.mp4'
            video.write_bytes(b'video')
            _, page = self.setup_browser(playwright)
            self.transfer.side_effect = RuntimeError('Videa fájlfeltöltés megszakadt: net::ERR_CONNECTION_RESET')
            with self.assertRaisesRegex(RuntimeError, 'ERR_CONNECTION_RESET'):
                u.upload_video(video, title='Test', session_path=Path(tmp) / 'session.json')
            self.assertEqual(json.loads(video.with_suffix('.videa.json').read_text())['status'], 'transferring')
            with self.assertRaisesRegex(RuntimeError, 'bizonytalan'):
                u.upload_video(video, title='Test')
            self.assertEqual(playwright.call_count, 1)

    def test_save_failure_keeps_video_id_and_is_not_marked_complete(self):
        with tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
            video = Path(tmp) / 'episode.mp4'
            video.write_bytes(b'video')
            _, page = self.setup_browser(playwright)
            transfer, saved = MagicMock(), MagicMock()
            transfer.value = response({'code': 0, 'vcode': VCODE})
            saved.value = response({'code': 4})
            page.expect_response.return_value.__enter__.side_effect = [saved]
            with self.assertRaisesRegex(RuntimeError, 'adatlapmentés.*4'):
                u.upload_video(video, title='Test', session_path=Path(tmp) / 'session.json')
            state = json.loads(video.with_suffix('.videa.json').read_text())
            self.assertEqual(state['status'], 'publishing')
            self.assertEqual(state['vcode'], VCODE)

    def test_changed_video_is_not_treated_as_previously_uploaded(self):
        with tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
            video = Path(tmp) / 'episode.mp4'
            video.write_bytes(b'changed')
            video.with_suffix('.videa.json').write_text(json.dumps(
                {'file': {}, 'status': 'complete', 'url': 'https://videa.hu/player?v=' + VCODE}))
            with self.assertRaisesRegex(RuntimeError, 'megváltozott'):
                u.upload_video(video, title='Test')
            playwright.assert_not_called()

    def test_no_login_or_changed_page_does_not_reserve_a_transfer(self):
        with tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
            video = Path(tmp) / 'episode.mp4'
            video.write_bytes(b'video')
            self.setup_browser(playwright)
            with patch('videa_uploader.upload.open_upload', side_effect=RuntimeError('Login required')):
                with self.assertRaises(RuntimeError):
                    u.upload_video(video, title='Test')
            self.assertFalse(video.with_suffix('.videa.json').exists())

    def test_size_limit_stops_before_file_selection(self):
        with tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
            video = Path(tmp) / 'episode.mp4'
            video.write_bytes(b'x' * 2000)
            _, page = self.setup_browser(playwright)
            with self.assertRaisesRegex(ValueError, 'méretkorlátját'):
                u.upload_video(video, title='Test', session_path=Path(tmp) / 'session.json')
            page.expect_response.assert_not_called()
            page.locator.return_value.set_input_files.assert_not_called()
            self.assertFalse(video.with_suffix('.videa.json').exists())

    def test_large_files_use_account_size_and_duration_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / 'large.mp4'
            video.write_bytes(b'x' * 1500)
            for duration, allowed in (('7199', True), ('7200', False), ('nan', False), ('0', False)):
                with self.subTest(duration=duration), patch.object(u.shutil, 'which', return_value='/usr/bin/ffprobe'), \
                        patch.object(u.subprocess, 'run', return_value=MagicMock(stdout=duration)):
                    if allowed:
                        u.check_upload_limits(video, PARAMS)
                    else:
                        with self.assertRaisesRegex(ValueError, 'időkorlátját'):
                            u.check_upload_limits(video, PARAMS)

    def test_failed_transfer_preserves_sanitized_diagnostics_and_requires_review(self):
        with tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
            video = Path(tmp) / 'episode.mp4'
            video.write_bytes(b'video')
            self.setup_browser(playwright)
            snapshot = {'phase': 'error', 'loaded': 12, 'network_error': 'net::ERR_CONNECTION_RESET'}
            def failed(*args, report, **kwargs):
                report(snapshot)
                raise RuntimeError('Videa fájlfeltöltés megszakadt')
            self.transfer.side_effect = failed
            with self.assertRaisesRegex(RuntimeError, 'megszakadt'):
                u.upload_video(video, title='Test', session_path=Path(tmp)/'session.json')
            saved = json.loads(video.with_suffix('.videa.json').read_text())
            self.assertEqual(saved['status'], 'transferring')
            self.assertEqual(saved['transfer'], snapshot)
            self.assertFalse(video.with_suffix('.videa.json.lock').exists())
            with self.assertRaisesRegex(RuntimeError, 'bizonytalan'):
                u.upload_video(video, title='Test')
            self.assertEqual(self.transfer.call_count, 1)

    def test_login_error_never_exposes_password_in_exception(self):
        page = MagicMock()
        page.url = u.HOME + '/belepes/feltoltes'
        page.locator.return_value.fill.side_effect = u.PlaywrightError('secret-password-in-call-log')
        with patch.dict('os.environ', {'VIDEA_EMAIL': 'test@example.com', 'VIDEA_PASSWORD': 'secret'}):
            with self.assertRaises(RuntimeError) as error:
                u.open_upload(page, email='test@example.com', password='secret')
        self.assertNotIn('secret', str(error.exception))

    def test_invalid_responses_never_mean_success(self):
        for data, ok in (({'code': 8}, True), ({}, True), ({'code': 0}, False)):
            with self.subTest(data=data, ok=ok), self.assertRaises(RuntimeError):
                u.checked_response(response(data, ok=ok), 'test')

    def test_save_matcher_rejects_other_requests(self):
        r = MagicMock()
        r.request.method = 'POST'
        r.url = 'https://videa.hu/interface?logcmd=shareThisByRequest'
        self.assertTrue(u.is_save_response(r))
        r.url = 'https://videa.hu/interface?logcmd=other'
        self.assertFalse(u.is_save_response(r))

    def test_save_matcher_accepts_videakid_response(self):
        r = MagicMock()
        r.request.method = 'POST'
        r.url = 'https://videakid.hu/interface?logcmd=shareThisByRequest'
        self.assertTrue(u.is_save_response(r))

    def test_only_exact_video_link_from_known_domains_confirms_save(self):
        correct = 'https://videakid.hu/videok/animacio/test-' + VCODE
        self.assertEqual(u.saved_video_url(f'<a href="{correct}">Teszt</a>', VCODE), correct)
        self.assertIsNone(u.saved_video_url(f'<a href="https://other.example/videok/a/test-{VCODE}">Teszt</a>', VCODE))
        self.assertIsNone(u.saved_video_url('<a href="/videok/a/test-othercode">Teszt</a>', VCODE))
        self.assertIsNone(u.saved_video_url('<p>' + VCODE + '</p>', VCODE))

    def test_save_timeout_is_not_confirmed_by_a_listed_draft(self):
        for found in (True, False):
            with self.subTest(found=found), tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
                video = Path(tmp) / 'episode.mp4'
                video.write_bytes(b'video')
                browser, page = self.setup_browser(playwright)
                transfer = MagicMock()
                transfer.value = response({'code': 0, 'vcode': VCODE})
                page.expect_response.return_value.__enter__.side_effect = [PlaywrightTimeout('timeout')]
                url = 'https://videa.hu/videok/film-animacio/test-' + VCODE
                listing = browser.new_context.return_value.request.get.return_value
                listing.ok = True
                listing.text.return_value = f'<a href="{url}">Test</a>' if found else '<p>Más videók</p>'
                with self.assertRaisesRegex(RuntimeError, 'publishing'):
                    u.upload_video(video, title='Test', session_path=Path(tmp) / 'session.json')
                state = json.loads(video.with_suffix('.videa.json').read_text())
                self.assertEqual(state['status'], 'publishing')
                self.assertEqual(page.expect_response.call_count, 1)

    def test_metadata_selects_regular_videa_film_category(self):
        page = MagicMock()
        locators = {}
        page.locator.side_effect = lambda selector: locators.setdefault(selector, MagicMock())
        u.fill_metadata(page, 'Test', '')
        page.get_by_label.assert_not_called()
        page.locator('#item_content_rating').select_option.assert_called_once_with('0')
        page.locator('#category_select').select_option.assert_called_once_with(value='13')

    def uploaded_state(self, video, status='uploaded'):
        stat = video.stat()
        data = {'file': {'path': str(video.resolve()), 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns},
                'status': status, 'vcode': VCODE, 'url': u.HOME + '/player?v=' + VCODE}
        video.with_suffix('.videa.json').write_text(json.dumps(data))
        return data

    def prepare_resume(self, playwright):
        browser, page = self.setup_browser(playwright)
        params = dict(PARAMS, vcode=VCODE, is_draft=True)
        page.locator.return_value.all_text_contents.return_value = [
            'page = new VIDEA.pages.upload(' + json.dumps(params) + ');']
        listing = browser.new_context.return_value.request.get.return_value
        listing.ok = True
        listing.text.return_value = f'<a href="/feltoltes/{VCODE}">Edit</a>'
        saved = MagicMock()
        saved.value = response({'code': 0})
        page.expect_response.return_value.__enter__.return_value = saved
        return browser, page

    def test_uploaded_draft_resumes_metadata_without_another_file_transfer(self):
        with tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
            video = Path(tmp) / 'episode.mp4'
            video.write_bytes(b'video')
            self.uploaded_state(video)
            browser, page = self.prepare_resume(playwright)
            with patch('videa_uploader.upload.open_upload') as opened:
                url = u.upload_video(video, title='Correct title', session_path=Path(tmp) / 'session.json')
                opened.assert_called_once_with(page, email=None, password=None, vcode=VCODE)
            self.assertEqual(url, u.HOME + '/player?v=' + VCODE)
            page.locator.return_value.set_input_files.assert_not_called()
            self.assertEqual(page.expect_response.call_count, 1)
            self.assertEqual(json.loads(video.with_suffix('.videa.json').read_text())['status'], 'complete')
            browser.close.assert_called_once()

    def test_unowned_or_different_or_published_draft_is_never_saved_or_uploaded(self):
        for failure in ('ownership', 'vcode', 'published'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
                video = Path(tmp) / 'episode.mp4'
                video.write_bytes(b'video')
                before = self.uploaded_state(video)
                browser, page = self.prepare_resume(playwright)
                if failure == 'ownership':
                    browser.new_context.return_value.request.get.return_value.text.return_value = f'<a href="/player?v={VCODE}">Public only</a>'
                else:
                    params = dict(PARAMS, vcode='differentcode123' if failure == 'vcode' else VCODE, is_draft=failure != 'published')
                    page.locator.return_value.all_text_contents.return_value = ['new VIDEA.pages.upload(' + json.dumps(params) + ');']
                with self.assertRaisesRegex(RuntimeError, 'piszkozatként'), patch('videa_uploader.upload.fill_metadata') as fill:
                    u.upload_video(video, title='Test', session_path=Path(tmp) / 'session.json')
                fill.assert_not_called()
                page.expect_response.assert_not_called()
                page.locator.return_value.set_input_files.assert_not_called()
                self.assertEqual(json.loads(video.with_suffix('.videa.json').read_text()), before)

    def test_metadata_timeout_retains_uploaded_receipt_and_reports_the_field(self):
        page = MagicMock()
        page.locator.return_value.select_option.side_effect = PlaywrightTimeout('private call log')
        with self.assertRaisesRegex(RuntimeError, 'tartalomtípus; hibatípus: TimeoutError') as error:
            u.fill_metadata(page, 'Test', '')
        self.assertNotIn('private call log', str(error.exception))
        with tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
            video = Path(tmp) / 'episode.mp4'
            video.write_bytes(b'video')
            before = self.uploaded_state(video)
            self.prepare_resume(playwright)
            with patch('videa_uploader.upload.fill_metadata', side_effect=RuntimeError('tartalomtípus')):
                with self.assertRaisesRegex(RuntimeError, 'tartalomtípus'):
                    u.upload_video(video, title='Test', session_path=Path(tmp) / 'session.json')
            self.assertEqual(json.loads(video.with_suffix('.videa.json').read_text()), before)
            self.assertFalse(video.with_suffix('.videa.json.lock').exists())

    def test_unverified_publishing_never_saves_or_uploads_again(self):
        with tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
            video = Path(tmp) / 'episode.mp4'
            video.write_bytes(b'video')
            self.uploaded_state(video, status='publishing')
            with self.assertRaisesRegex(RuntimeError, 'nem igazolható'):
                u.upload_video(video, title='Test')
            page = playwright.return_value.__enter__.return_value.chromium.launch.return_value.new_context.return_value.new_page.return_value
            page.expect_response.assert_not_called()
            page.locator.return_value.set_input_files.assert_not_called()

    def test_active_or_crashed_uploader_lock_prevents_duplicate_calls(self):
        with tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
            video = Path(tmp) / 'episode.mp4'
            video.write_bytes(b'video')
            lock = video.with_suffix('.videa.json.lock')
            lock.write_text('')
            with self.assertRaisesRegex(RuntimeError, 'zárolása'):
                u.upload_video(video, title='Test')
            self.assertTrue(lock.exists())
            playwright.assert_not_called()

    def test_only_exact_owned_edit_link_confirms_resume(self):
        for link, expected in ((f'/feltoltes/{VCODE}', True),
                               (f'https://other.example/feltoltes/{VCODE}', False),
                               (f'/player?v={VCODE}', False),
                               ('/feltoltes/differentcode123', False)):
            self.assertEqual(u.owns_draft_link(f'<a href="{link}">Edit</a>', VCODE), expected)

    def verified_context(self, context, *, title='Test', description='Description', tags=('Episode 26',),
                         category_path='film-animacio', editor_vcode=VCODE):
        editor = MagicMock(ok=True, url=u.HOME + '/video_adatai/' + VCODE)
        editor.text.return_value = (
            '<form id="form-upload-video"><input id="video-title" value="' + escape(title, quote=True) + '">'
            '<textarea id="video-description">' + escape('<p>'+description+'</p>') + '</textarea>'
            '<input name="video-upload-keywords" value="' + escape(','.join(tags), quote=True) + '"></form>'
            '<script>new VIDEA.pages.update(' + json.dumps({'vcode': editor_vcode}) + ');</script>')
        listing = MagicMock(ok=True)
        listing.text.return_value = f'<a href="{u.HOME}/videok/{category_path}/test-{VCODE}">Test</a>'
        context.request.get.side_effect = [editor, listing]
        return editor, listing

    def test_readback_requires_all_metadata_and_the_exact_video(self):
        for mismatch in ('none', 'title', 'description', 'tag', 'id', 'category', 'login', 'missing_field', 'not_listed'):
            with self.subTest(mismatch=mismatch):
                context = MagicMock()
                editor, listing = self.verified_context(context,
                    title='Wrong' if mismatch == 'title' else 'Test',
                    description='Wrong' if mismatch == 'description' else 'Description',
                    tags=('Wrong',) if mismatch == 'tag' else ('Episode 26',),
                    editor_vcode='differentcode123' if mismatch == 'id' else VCODE,
                    category_path='sport' if mismatch == 'category' else 'film-animacio')
                if mismatch == 'login': editor.url = u.HOME + '/belepes'
                if mismatch == 'missing_field': editor.text.return_value = '<form id="form-upload-video"></form>'
                if mismatch == 'not_listed': listing.text.return_value = '<p>Other video</p>'
                result = u.verified_saved_metadata(context, VCODE, 'Test', 'Description', ['Episode 26'], 'film/animáció')
                self.assertEqual(bool(result), mismatch == 'none')
                context.request.post.assert_not_called()

    def test_readback_accepts_html_description_and_server_truncated_keywords(self):
        context = MagicMock()
        long_tag = 'Daha 17 26 rész magyar felirattal'
        self.verified_context(context, description='First paragraph.</p><p><br></p><p>Second paragraph.', tags=(long_tag[:30],))
        result = u.verified_saved_metadata(context, VCODE, 'Test', 'First paragraph.\n\nSecond paragraph.', [long_tag], '13')
        self.assertTrue(result)

    def test_publishing_receipt_is_reconciled_without_another_save_or_upload(self):
        with tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
            video = Path(tmp) / 'episode.mp4'; video.write_bytes(b'video')
            self.uploaded_state(video, status='publishing')
            browser, page = self.setup_browser(playwright)
            self.verified_context(browser.new_context.return_value)
            with patch('videa_uploader.upload.open_upload') as opened:
                url = u.upload_video(video, title='Test', description='Description', tags=['Episode 26'], session_path=Path(tmp)/'session.json')
            opened.assert_not_called()
            page.expect_response.assert_not_called()
            page.locator.return_value.set_input_files.assert_not_called()
            self.assertTrue(url.endswith(VCODE))
            self.assertEqual(json.loads(video.with_suffix('.videa.json').read_text())['status'], 'complete')

    def test_lost_save_body_is_recovered_only_from_complete_metadata_readback(self):
        with tempfile.TemporaryDirectory() as tmp, patch('videa_uploader.upload.sync_playwright') as playwright:
            video = Path(tmp) / 'episode.mp4'; video.write_bytes(b'video')
            browser, page = self.setup_browser(playwright)
            transfer, saved = MagicMock(), MagicMock()
            transfer.value = response({'code': 0, 'vcode': VCODE})
            saved.value = response({'code': 0})
            saved.value.json.side_effect = u.PlaywrightError('Response body lost during navigation')
            page.expect_response.return_value.__enter__.side_effect = [saved]
            self.verified_context(browser.new_context.return_value)
            self.assertTrue(u.upload_video(video, title='Test', description='Description', tags=[], session_path=Path(tmp)/'session.json').endswith(VCODE))
            self.assertEqual(json.loads(video.with_suffix('.videa.json').read_text())['status'], 'complete')
            page.locator.return_value.click.assert_any_call(no_wait_after=True)

    def test_readback_does_not_ignore_literal_markup_in_requested_plaintext(self):
        context = MagicMock()
        self.verified_context(context, title='Test', description='<b>Literal</b>')
        self.assertIsNone(u.verified_saved_metadata(context, VCODE, 'Test', '<b>Literal</b>', ['Episode 26'], '13'))
