"""Observe the site's actual XHR upload without replacing its transport or token."""
import json
import re
from time import monotonic


READY = '''() => {
  const input = document.querySelector('#upFile');
  return input && (typeof input.onchange === 'function' ||
    !!window.jQuery?._data?.(input, 'events')?.change?.length);
}'''


INSTALL = r'''target => {
  const expected = new URL(target, location.href).href;
  const original = XMLHttpRequest.prototype.open;
  const state = {phase: 'not_started', loaded: 0, total: 0, status: 0};
  window.__videaUploaderTransfer = state;
  XMLHttpRequest.prototype.open = function(method, url, ...args) {
    const matches = String(method).toUpperCase() === 'POST' &&
                    new URL(url, location.href).href === expected;
    if (matches) {
      state.phase = 'started';
      this.upload.addEventListener('progress', e => {
        state.loaded = e.loaded;
        state.total = e.lengthComputable ? e.total : 0;
        state.phase = 'sending';
      });
      this.upload.addEventListener('load', () => { state.phase = 'waiting_response'; });
      for (const event of ['error', 'abort', 'timeout']) {
        this.addEventListener(event, () => { state.phase = event; });
      }
      this.addEventListener('load', () => {
        state.status = this.status;
        state.phase = 'finished';
        // Never put this body in diagnostics: it can contain server credentials.
        state.body = this.responseText.length <= 262144 ? this.responseText : '';
      });
    }
    return original.call(this, method, url, ...args);
  };
  window.__videaUploaderRestore = () => {
    XMLHttpRequest.prototype.open = original;
    delete window.__videaUploaderTransfer;
    delete window.__videaUploaderRestore;
  };
}'''


def transfer_video(page, video, upload_url, *, timeout_seconds, stall_timeout_seconds=180,
                   report=lambda snapshot: None):
    """Return the JSON response; fail promptly on network failure or idle upload.

    Snapshots contain only byte counts, HTTP status, safe network error codes and
    error counts. URLs, console text, cookies, tokens and response bodies stay out
    of logs and receipts. Unrelated advertising failures do not abort an upload.
    """
    errors = {'javascript_errors': 0, 'console_errors': 0}

    def page_error(error):
        errors['javascript_errors'] += 1

    def console_error(message):
        if message.type == 'error':
            errors['console_errors'] += 1

    def request_failed(request):
        original = request
        while original.redirected_from is not None:
            original = original.redirected_from
        if original.method == 'POST' and original.url == upload_url:
            failure = request.failure or ''
            match = re.fullmatch(r'net::ERR_[A-Z0-9_]+', failure)
            errors['network_error'] = match[0] if match else 'request_failed'

    handlers = [('pageerror', page_error), ('console', console_error),
                ('requestfailed', request_failed)]
    for event, handler in handlers:
        page.on(event, handler)
    installed = False
    try:
        # An attached file input can precede jQuery's deferred ready callback.
        # Selecting a file before change is bound silently loses the upload.
        page.wait_for_function(READY, timeout=30000)
        page.evaluate(INSTALL, upload_url)
        installed = True
        started = last_activity = last_report = monotonic()
        previous = None
        page.locator('#upFile').set_input_files(str(video))
        while True:
            current = page.evaluate('() => window.__videaUploaderTransfer')
            if not isinstance(current, dict):
                raise RuntimeError('Videa: a feltöltőoldal elnavigált; a fájlátvitel eredménye bizonytalan.')
            body = current.pop('body', None)
            now = monotonic()
            activity = (current['phase'], current['loaded'])
            if activity != previous:
                last_activity = now
            snapshot = dict(current, **errors, elapsed_seconds=round(now - started),
                            idle_seconds=round(now - last_activity))
            terminal = current['phase'] in ('finished', 'error', 'abort', 'timeout') or errors.get('network_error')
            if terminal or previous is None or now - last_report >= 30:
                report(snapshot)
                print(f'Videa adatátvitel: {current["phase"]}; '
                      f'{current["loaded"]}/{current["total"]} bájt; '
                      f'{snapshot["elapsed_seconds"]} s; HTTP {current["status"]}.', flush=True)
                last_report = now
            if current['phase'] == 'finished':
                if not 200 <= current['status'] < 300:
                    raise RuntimeError(f'Videa fájlfeltöltés: HTTP {current["status"]}.')
                try:
                    return json.loads(body)
                except (ValueError, TypeError):
                    raise RuntimeError('Videa fájlfeltöltés: ismeretlen szerverválasz.') from None
            if terminal:
                detail = errors.get('network_error', current['phase'])
                raise RuntimeError(f'Videa fájlfeltöltés megszakadt: {detail}; '
                                   f'elküldve: {current["loaded"]} bájt. Az eredmény bizonytalan.')
            if now - last_activity >= stall_timeout_seconds:
                report(snapshot)
                raise RuntimeError(f'Videa fájlfeltöltés elakadt: {current["phase"]}; '
                                   f'{stall_timeout_seconds} másodperce nincs előrehaladás; '
                                   f'elküldve: {current["loaded"]} bájt; '
                                   f'JavaScript-hibák: {errors["javascript_errors"]}. Az eredmény bizonytalan.')
            if now - started >= timeout_seconds:
                report(snapshot)
                raise RuntimeError(f'Videa fájlfeltöltés túllépte a teljes időkorlátot '
                                   f'({timeout_seconds} s); elküldve: {current["loaded"]} bájt. '
                                   'Az eredmény bizonytalan.')
            previous = activity
            page.wait_for_timeout(500)
    finally:
        for event, handler in handlers:
            page.remove_listener(event, handler)
        if installed and not page.is_closed():
            try:
                page.evaluate('() => window.__videaUploaderRestore?.()')
            except Exception:
                pass  # Preserve the actual transfer error if the page disappeared.
