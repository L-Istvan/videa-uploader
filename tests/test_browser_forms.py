"""Real Chromium against local HU/EN fixtures. Every browser request is intercepted."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright
from videa_uploader.session import open_upload
import videa_uploader.upload as upload

VCODE = 'abcdefghijkl1234'


def form(language):
    labels = ('Content rating:', 'Tags:', 'Read', 'Save') if language == 'en' else ('Tartalom típusa:', 'Címkék:', 'Elolvasom', 'Mentés')
    params = {'upload_url': '//videa.hu/upload/VideoUpload.do', 'vcode': VCODE, 'is_draft': True}
    return '''<!doctype html><meta charset="utf-8">
    <form id="form-upload-video">
      <input id="upFile" type="file" hidden>
      <label for="item_content_rating">CONTENT</label>
      <select id="item_content_rating"><option value="">Choose</option><option value="0">Normal</option></select>
      <input id="title" name="title">
      <div class="se-wrapper-inner se-wrapper-wysiwyg" contenteditable="true"></div>
      <select id="category_select" style="display:none"><option value="">Choose</option></select>
      <label for="video-upload-keywords-text">TAGS</label><input id="video-upload-keywords-text">
      <div id="keywords"></div>
      <input id="paidpromotion-no" name="paidpromotion" type="radio" value="0">
      <button type="button" data-enable-input="copyright">READ</button>
      <input name="copyright" type="checkbox" disabled>
      <input type="submit" value="SAVE">
    </form>
    <div id="popup" style="display:none"><button class="videa-popup-content-close-button">Close</button></div>
    <script>
    var VIDEA={pages:{upload:function(){}}}; new VIDEA.pages.upload(PARAMS);
    document.querySelector('#item_content_rating').onchange=()=>{
      const select=document.querySelector('#category_select');
      select.innerHTML='<option value="">Choose</option><option value="13">CATEGORY</option>';
      select.style.display='block';
    };
    document.querySelector('#category_select').onchange=e=>{e.target.style.display='none'};
    document.querySelector('#video-upload-keywords-text').onkeydown=e=>{
      if(e.key==='Enter'){
        e.preventDefault(); const tag=document.createElement('span');
        tag.className='videa-keyword';tag.dataset.value=e.target.value;
        document.querySelector('#keywords').appendChild(tag);e.target.value='';
      }
    };
    document.querySelector('[data-enable-input]').onclick=()=>{
      document.querySelector('[name=copyright]').disabled=false;
      document.querySelector('#popup').style.display='block';
    };
    document.querySelector('.videa-popup-content-close-button').onclick=()=>{
      document.querySelector('#popup').style.display='none';
    };
    document.querySelector('#form-upload-video').onsubmit=async e=>{
      e.preventDefault();
      window.saved={title:document.querySelector('#title').value,
                    description:document.querySelector('[contenteditable]').innerText,
                    category:document.querySelector('#category_select').value,
                    copyright:document.querySelector('[name=copyright]').checked,
                    tags:[...document.querySelectorAll('.videa-keyword')].map(e=>e.dataset.value)};
      await fetch('/interface?logcmd=shareThisByRequest',{method:'POST',body:JSON.stringify(window.saved)});
    };
    </script>'''.replace('CONTENT', labels[0]).replace('TAGS', labels[1]).replace('READ', labels[2]).replace('SAVE', labels[3]).replace('CATEGORY', 'film & animation' if language == 'en' else 'film/animáció').replace('PARAMS', json.dumps(params))


@unittest.skipUnless(os.getenv('VIDEA_BROWSER_TESTS') == '1', 'Set VIDEA_BROWSER_TESTS=1 to run Chromium fixtures')
class BrowserFormsTests(unittest.TestCase):
    def setUp(self):
        self.playwright = sync_playwright().start()
        self.addCleanup(self.playwright.stop)

    def test_existing_uploaded_draft_can_be_published_on_hungarian_and_english_forms(self):
        for language in ('hu', 'en'):
            with self.subTest(language=language), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                browser = self.playwright.chromium.launch(headless=True)
                self.addCleanup(browser.close)
                original_new_context = browser.new_context
                seen = []
                contexts = []
                def route(request_route):
                    request = request_route.request
                    parsed = urlparse(request.url)
                    seen.append((request.method, parsed.path))
                    if request.method == 'GET' and parsed.path == '/feltoltes/' + VCODE:
                        request_route.fulfill(status=200, content_type='text/html', body=form(language))
                    elif request.method == 'POST' and parsed.path == '/interface':
                        payload = json.loads(request.post_data)
                        self.assertEqual(payload['title'], 'Daha 17 26')
                        self.assertEqual(payload['category'], '13')
                        self.assertTrue(payload['copyright'])
                        self.assertEqual(payload['description'], 'Description')
                        self.assertEqual(payload['tags'], ['Hungarian subtitles', 'Episode 26'])
                        request_route.fulfill(status=200, content_type='application/json', body='{"response":{"code":0}}')
                    else:
                        request_route.abort()
                        self.fail('Unexpected request: ' + request.method + ' ' + parsed.path)
                def new_context(**kwargs):
                    context = original_new_context(**kwargs)
                    context.set_offline(True)
                    context.route('**/*', route)
                    contexts.append(context)
                    listing = MagicMock(ok=True)
                    listing.text.return_value = f'<a href="/feltoltes/{VCODE}">Edit</a>'
                    stack.enter_context(patch.object(context.request, 'get', return_value=listing))
                    return context
                stack.enter_context(patch.object(browser, 'new_context', side_effect=new_context))
                fake = MagicMock()
                fake.return_value.__enter__.return_value.chromium.launch.return_value = browser
                stack.enter_context(patch('videa_uploader.upload.sync_playwright', fake))
                video = Path(tmp) / 'video.mp4'
                video.write_bytes(b'local-fixture-never-uploaded')
                stat = video.stat()
                state = {'file': {'path': str(video.resolve()), 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns},
                         'status': 'uploaded', 'vcode': VCODE, 'url': 'https://videa.hu/player?v=' + VCODE}
                receipt = video.with_suffix('.videa.json')
                receipt.write_text(json.dumps(state))
                self.assertEqual(upload.upload_video(video, title='Daha 17 26', description='Description',
                    tags=['Hungarian subtitles', 'Episode 26'], session_path=Path(tmp) / 'session.json'), state['url'])
                self.assertEqual(json.loads(receipt.read_text())['status'], 'complete')
                self.assertEqual(seen, [('GET', '/feltoltes/' + VCODE), ('POST', '/interface')])

    def test_login_submit_is_independent_of_button_language(self):
        for label in ('Belépés', 'Login'):
            with self.subTest(label=label):
                browser = self.playwright.chromium.launch(headless=True)
                try:
                    context = browser.new_context()
                    context.set_offline(True)
                    def route(request_route):
                        parsed = urlparse(request_route.request.url)
                        if parsed.path == '/feltoltes' and parsed.query:
                            body = '<input id="upFile" type="file">'
                        elif parsed.path.startswith('/belepes'):
                            body = '<button onclick="this.remove()">ACCEPT</button><form id="form-login"><input id="login-email"><input id="login-password" type="password"><input type="submit" value="'+label+'"></form><script>document.querySelector("form").onsubmit=e=>{e.preventDefault();location.href="/feltoltes?logged=1"}</script>'
                        elif parsed.path == '/feltoltes':
                            request_route.fulfill(status=200, content_type='text/html', body='<script>location.replace("/belepes/feltoltes")</script>')
                            return
                        else:
                            request_route.abort(); self.fail('Unexpected URL: ' + request_route.request.url)
                        request_route.fulfill(status=200, content_type='text/html', body=body)
                    context.route('**/*', route)
                    page = context.new_page()
                    page.set_default_timeout(3000)
                    open_upload(page, email='fixture@example.com', password='fixture-only')
                    self.assertIn('?logged=1', page.url)
                finally:
                    browser.close()
