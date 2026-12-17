"""Unofficial Videa browser upload and receipt verification."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import shutil
import subprocess
from uuid import uuid4
from urllib.parse import parse_qs, urljoin, urlparse
from bs4 import BeautifulSoup
from playwright.sync_api import Error as PlaywrightError, sync_playwright
from ._storage import atomic_json
from .session import HOME, SESSION, open_upload
from ._transfer import transfer_video


def upload_parameters(scripts):
    """A bejelentkezett oldal tényleges feltöltési címe és fiókkorlátai."""
    for script in scripts:
        for match in re.finditer(r'new\s+VIDEA\.pages\.\w+\s*\(\s*', script):
            try:
                params, _ = json.JSONDecoder().raw_decode(script[match.end():])
            except ValueError:
                continue
            if isinstance(params, dict) and params.get('upload_url'):
                return params
    raise RuntimeError('A Videa feltöltési beállításai nem találhatók; az oldal megváltozhatott.')

def check_upload_limits(video, params):
    size = video.stat().st_size
    if size < params['maxfilesize']:
        return
    if size >= params['upload_limit_bytes']:
        raise ValueError('A videó meghaladja a Videa-fiók feltöltési méretkorlátját.')
    ffprobe = shutil.which('ffprobe')
    if not ffprobe:
        raise RuntimeError('A nagy videó időkorlátjának ellenőrzéséhez ffprobe szükséges.')
    result = subprocess.run([ffprobe, '-v', 'error', '-show_entries', 'format=duration',
                             '-of', 'default=noprint_wrappers=1:nokey=1', str(video)],
                            check=True, capture_output=True, text=True, timeout=30)
    duration = float(result.stdout.strip())
    if not 0 < duration < params['upload_limit_seconds']:
        raise ValueError('A videó meghaladja a Videa-fiók nagy fájlokra vonatkozó időkorlátját.')

def checked_response(response, action):
    if not response.ok:
        raise RuntimeError(f'Videa {action}: HTTP {response.status}.')
    try:
        payload = response.json()
    except ValueError:
        raise RuntimeError(f'Videa {action}: ismeretlen szerverválasz.') from None
    return checked_data(payload, action)


def checked_data(payload, action):
    try:
        data = payload['response']
        code = data['code']
    except (ValueError, KeyError, TypeError):
        raise RuntimeError(f'Videa {action}: ismeretlen szerverválasz.') from None
    if code != 0:
        raise RuntimeError(f'Videa {action}: szerverhibakód {code}.')
    return data

def normalize_tags(tags):
    if isinstance(tags, str):
        raise ValueError('A tags paraméter szövegek listája legyen, ne egyetlen szöveg.')
    result = []
    for tag in tags:
        if not isinstance(tag, str) or not tag.strip() or re.search(r'[\x00-\x1f,<>\"]', tag):
            raise ValueError('A címke nem lehet üres, és nem tartalmazhat vesszőt, idézőjelet vagy vezérlőkaraktert.')
        tag = tag.strip()
        if tag not in result:
            result.append(tag)
    return result


@contextmanager
def metadata_step(name):
    try:
        yield
    except PlaywrightError as error:
        # A Playwright hívásnaplója érzékeny mezőértékeket is tartalmazhat.
        raise RuntimeError(f'Videa adatlapkitöltés: {name}; hibatípus: {type(error).__name__}.') from None


def fill_metadata(page, title, description, *, category='film/animáció', tags=()):
    with metadata_step('tartalomtípus'):
        page.locator('#item_content_rating').select_option('0')
    with metadata_step('cím'):
        page.locator('#title').fill(title)
    with metadata_step('leírás'):
        page.locator('.se-wrapper-inner.se-wrapper-wysiwyg').fill(description)
    with metadata_step('kategória'):
        # A normál Videa film/animáció kategóriájának nyelvfüggetlen azonosítója.
        if category.casefold() in ('film/animáció', 'film & animation', '13'):
            page.locator('#category_select').select_option(value='13')
        elif category.isdecimal():
            page.locator('#category_select').select_option(value=category)
        else:
            page.locator('#category_select').select_option(label=category)
    with metadata_step('címkék'):
        if tags:
            field = page.locator('#video-upload-keywords-text')
            for tag in tags:
                field.fill(tag)
                field.press('Enter')
            registered = page.locator('.videa-keyword[data-value]').evaluate_all(
                '(nodes) => nodes.map(node => node.getAttribute("data-value"))')
            if not set(tags).issubset(registered):
                raise RuntimeError('A Videa nem vette át az összes megadott címkét.')
    with metadata_step('fizetett promóció és szerzői jogi nyilatkozat'):
        page.locator('#paidpromotion-no').check()
        copyright = page.locator('input[name="copyright"]')
        if copyright.is_disabled():
            page.locator('button[data-enable-input="copyright"]').click()
            page.locator('.videa-popup-content-close-button:visible').click()
        copyright.check()


def owns_draft_link(html, vcode):
    for link in BeautifulSoup(html, 'html.parser').find_all('a', href=True):
        url = urlparse(urljoin(HOME, link['href']))
        if (url.scheme == 'https' and url.hostname in ('videa.hu', 'www.videa.hu')
                and not url.username and not url.password and url.port in (None, 443)
                and url.path.rstrip('/') == '/feltoltes/' + vcode):
            return True
    return False


def is_save_response(response):
    url = urlparse(response.url)
    return (url.hostname in ('videa.hu', 'www.videa.hu', 'videakid.hu', 'www.videakid.hu')
            and url.path == '/interface'
            and parse_qs(url.query).get('logcmd') == ['shareThisByRequest']
            and response.request.method == 'POST')

def saved_video_url(html, vcode):
    """A konkrét videó linkje; önmagában nem igazolja az adatlap sikeres mentését."""
    for link in BeautifulSoup(html, 'html.parser').find_all('a', href=True):
        href = urljoin(HOME, link['href'])
        url = urlparse(href)
        if url.hostname not in ('videa.hu', 'www.videa.hu', 'videakid.hu', 'www.videakid.hu'):
            continue
        if (url.path.startswith('/videok/') and url.path.endswith('-' + vcode)
                or url.path == '/player' and parse_qs(url.query).get('v') == [vcode]):
            return href
    return None

def _text(value):
    return ' '.join(value.split())


def verified_saved_metadata(context, vcode, title, description, tags, category):
    """Only GETs: require the exact owned editor and all requested stored metadata."""
    try:
        editor = context.request.get(HOME + '/video_adatai/' + vcode, timeout=30000)
        location = urlparse(editor.url) if isinstance(editor.url, str) else None
        if (not editor.ok or location is None or location.scheme != 'https'
                or location.hostname not in ('videa.hu', 'www.videa.hu')
                or location.path.rstrip('/') != '/video_adatai/' + vcode):
            return None
        html = editor.text()
        if not isinstance(html, str):
            return None
        soup = BeautifulSoup(html, 'html.parser')
        identity = False
        for script in soup.select('script:not([src])'):
            text = script.get_text()
            for match in re.finditer(r'new\s+VIDEA\.pages\.\w+\s*\(\s*', text):
                try:
                    params, _ = json.JSONDecoder().raw_decode(text[match.end():])
                except ValueError:
                    continue
                if isinstance(params, dict) and params.get('vcode') == vcode:
                    identity = True
        form = soup.select_one('#form-upload-video')
        if not identity or form is None:
            return None
        saved_title = form.select_one('#video-title')
        saved_description = form.select_one('#video-description')
        keywords = form.select_one('input[name="video-upload-keywords"]')
        if saved_title is None or saved_description is None or keywords is None:
            return None
        if _text(saved_title.get('value', '')) != _text(title):
            return None
        saved_plaintext = BeautifulSoup(saved_description.get_text(), 'html.parser').get_text(' ', strip=True)
        if _text(saved_plaintext) != _text(description):
            return None
        saved_tags = {tag.strip() for tag in keywords.get('value', '').split(',')}
        # The Videa editor returns server-normalized keywords capped at 30 characters.
        if not {tag[:30] for tag in tags}.issubset(saved_tags):
            return None
        # Unknown numeric categories cannot be verified from an editor's tag text.
        film = category.casefold() in ('film/animáció', 'film & animation', '13')
        if not film and (category.isdecimal() or category not in saved_tags):
            return None
        listing = context.request.get(HOME + '/videoim', timeout=30000)
        if not listing.ok:
            return None
        listing_html = listing.text()
        if not isinstance(listing_html, str):
            return None
        url = saved_video_url(listing_html, vcode)
        if not url:
            return None
        location = urlparse(url)
        if (location.scheme != 'https' or location.username or location.password
                or location.port not in (None, 443)
                or film and not location.path.startswith('/videok/film-animacio/')):
            return None
        return url
    except PlaywrightError:
        return None


def upload_video(video, *, title, description='', headless=False,
                 timeout_seconds=7200, session_path=SESSION, email=None, password=None,
                 category='film/animáció', state_path=None, force=False, tags=()):
    """Upload once, or finish metadata on a verified owned uploaded draft."""
    state_path = (Path(state_path).expanduser().resolve() if state_path is not None
                  else Path(video).expanduser().resolve().with_suffix('.videa.json'))
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_path.with_name(state_path.name + '.lock')
    try:
        lock = lock_path.open('x')
    except FileExistsError:
        raise RuntimeError(f'Másik vagy megszakadt feltöltő zárolása: {lock_path}. '
                           'Csak a korábbi folyamat leállásának ellenőrzése után töröld a zárfájlt.') from None
    try:
        with lock:
            return _upload_video(video, title=title, description=description, headless=headless,
                                 timeout_seconds=timeout_seconds, session_path=session_path,
                                 email=email, password=password, category=category,
                                 state_path=state_path, force=force, tags=tags)
    finally:
        lock_path.unlink(missing_ok=True)


def _upload_video(video, *, title, description='', headless=False,
                 timeout_seconds=7200, session_path=SESSION, email=None, password=None, category='film/animáció', state_path=None, force=False, tags=()):
    """Az eredeti MP4-et küldi fel; nem éget rá és nem csatol külön feliratot.

    A force=True archiválja a korábbi állapotot és új feltöltést indít.
    Az uploaded állapot saját piszkozatának adatlapját fájlátvitel nélkül folytatja.
    Más bizonytalan korábbi kísérletet nem ismétel meg. A .videa.json fájlt csak a
    saját Videa-videólistád ellenőrzése után szabad kézzel törölni vagy javítani.
    """
    video = Path(video).expanduser().resolve()
    if not video.is_file() or not video.stat().st_size:
        raise ValueError(f'A feltöltendő videó hiányzik vagy üres: {video}')
    if not title.strip() or timeout_seconds <= 0:
        raise ValueError('Nem üres cím és pozitív feltöltési időkorlát szükséges.')
    tags = normalize_tags(tags)
    stat = video.stat()
    identity = {'path': str(video), 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}
    state_path = Path(state_path).expanduser().resolve() if state_path is not None else video.with_suffix('.videa.json')
    state_path.parent.mkdir(parents=True, exist_ok=True)
    if force and state_path.exists():
        backup = state_path.with_name(f'{state_path.stem}.backup-{uuid4().hex}{state_path.suffix}')
        state_path.rename(backup)
        print(f'Videa: kényszerített új feltöltés; a korábbi állapot mentése: {backup}', flush=True)
    resuming = False
    confirming = False
    if state_path.exists():
        state = json.loads(state_path.read_text())
        if state.get('file') != identity:
            raise RuntimeError(f'A videó megváltozott a feltöltési mentéshez képest: {state_path}')
        if state.get('status') == 'complete' and state.get('url'):
            print(f'A videó már fel lett töltve, kihagyva: {state["url"]}\n'
                  'Az új cím és leírás ilyenkor nem módosítja a meglévő videót. '
                  'Ezeket a Videa webes felületén szerkesztheted.', flush=True)
            return state['url']
        if (state.get('status') in ('uploaded', 'publishing') and isinstance(state.get('vcode'), str)
                and re.fullmatch(r'[A-Za-z0-9]{16}', state['vcode'])):
            confirming = state['status'] == 'publishing'
            resuming = not confirming
        else:
            raise RuntimeError(f'Korábbi Videa-feltöltés eredménye bizonytalan ({state.get("status")}). '
                               f'Ellenőrizd a saját videóidat és ezt a mentést: {state_path}')

    session_path = Path(session_path).expanduser()
    # Az x mód a párhuzamos feltöltés véletlen elindítását is megakadályozza.
    if not resuming and not confirming:
        state = {'file': identity, 'status': 'preparing'}
        with state_path.open('x', encoding='utf-8') as file:
            json.dump(state, file)
    try:
        print('Videa: böngésző indítása' + (' háttérben...' if headless else '...'), flush=True)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=headless)
            try:
                context = browser.new_context(locale='hu-HU', storage_state=str(session_path) if session_path.exists() else None)
                page = context.new_page()
                page.set_default_timeout(30000)
                if confirming:
                    confirmed = verified_saved_metadata(context, state['vcode'], title, description, tags, category)
                    if not confirmed:
                        raise RuntimeError('A korábbi adatlapmentés még nem igazolható minden kért adattal. '
                                           'Nem mentek újra és nem töltök fel fájlt; később újraellenőrizhető. '
                                           f'Bizonylat: {state_path}')
                    state.update(status='complete', url=confirmed)
                    atomic_json(state_path, state)
                    print('Videa: a korábban elmentett adatlap visszaellenőrizve, fájlátvitel és új mentés nélkül.', flush=True)
                    return confirmed
                print('Videa: feltöltőoldal megnyitása és bejelentkezés ellenőrzése...', flush=True)
                if resuming:
                    print('Videa: már feltöltött piszkozat folytatása, új fájlátvitel nélkül...', flush=True)
                    open_upload(page, email=email, password=password, vcode=state['vcode'])
                    params = upload_parameters(page.locator('script:not([src])').all_text_contents())
                    listing = context.request.get(HOME + '/videoim', timeout=30000)
                    if (params.get('vcode') != state['vcode'] or params.get('is_draft') is not True
                            or not listing.ok or not owns_draft_link(listing.text(), state['vcode'])):
                        raise RuntimeError('A mentett videó nem igazolható saját szerkeszthető piszkozatként; '
                                           'nem töltök fel új fájlt és nem mentek adatlapot.')
                    vcode = state['vcode']
                    state['url'] = HOME + '/player?v=' + vcode
                else:
                    open_upload(page, email=email, password=password)
                atomic_json(session_path, context.storage_state())
                if not resuming:
                    params = upload_parameters(page.locator('script:not([src])').all_text_contents())
                    check_upload_limits(video, params)
                    upload_url = urljoin(page.url, params['upload_url'])
                    state['status'] = 'transferring'
                    atomic_json(state_path, state)
                    print(f'Videa: fájl feltöltése ({stat.st_size / 1_000_000_000:.2f} GB)...', flush=True)
                    def report_transfer(snapshot):
                        state['transfer'] = snapshot
                        atomic_json(state_path, state)

                    uploaded = checked_data(transfer_video(
                        page, video, upload_url, timeout_seconds=timeout_seconds,
                        report=report_transfer), 'fájlfeltöltés')
                    vcode = uploaded.get('vcode', '')
                    if not isinstance(vcode, str) or not re.fullmatch(r'[A-Za-z0-9]{16}', vcode):
                        raise RuntimeError('A Videa nem adott érvényes videóazonosítót.')
                    state.update(status='uploaded', vcode=vcode, url=HOME + '/player?v=' + vcode)
                    atomic_json(state_path, state)
                print('Videa: a fájlátvitel kész, a videóadatok kitöltése...', flush=True)
                fill_metadata(page, title, description, category=category, tags=tags)
                state['status'] = 'publishing'
                atomic_json(state_path, state)
                print('Videa: a fájlátvitel kész, az adatlap mentése következik...', flush=True)
                # A piszkozat már a fájlátvitel után is megjelenhet a listában:
                # önmagában a link jelenléte nem igazolja az adatlap mentését.
                try:
                    with page.expect_response(is_save_response, timeout=60000) as pending:
                        page.locator('#form-upload-video input[type="submit"]').click(no_wait_after=True)
                    checked_response(pending.value, 'adatlapmentés')
                except PlaywrightError:
                    # Navigation can discard a response body even after the save succeeded.
                    confirmed = verified_saved_metadata(context, vcode, title, description, tags, category)
                    if not confirmed:
                        raise
                    state['url'] = confirmed
                state['status'] = 'complete'
                atomic_json(state_path, state)
                return state['url']
            finally:
                browser.close()
    except PlaywrightError as error:
        raise RuntimeError('A Videa böngészős lépése sikertelen vagy túllépte az időkorlátot. '
                           f'Lépés: {state["status"]}; hibatípus: {type(error).__name__}. '
                           f'A kísérlet állapota: {state_path}') from None
    finally:
        if state['status'] == 'preparing':
            state_path.unlink(missing_ok=True)  # Eddig még nem küldtünk fel fájlt.
