"""Opt-in Chromium acceptance; only synthetic accounts on a loopback Linux app.

Run: python tests/browser_language_menu.py --out /tmp/language-menu-evidence
Artifacts contain screenshots and non-secret results, never cookies or traces.
The app runs in a child because Eventlet must not patch Playwright's process.
"""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler


def serve(runtime, port):
    os.environ.update(FLASK_ENV='testing', ANETBBS_TEST_RUNTIME_DIR=str(runtime),
                      ANETBBS_SCHEMA_MIGRATE_ONLY='1')
    repo = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo))
    import anetbbs.web_app
    import anetbbs.config as cfg
    cfg.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{runtime / "bbs.sqlite"}'
    cfg.TestingConfig.WTF_CSRF_ENABLED = True
    cfg.TestingConfig.SECRET_KEY = secrets.token_hex(32)
    cfg.TestingConfig.REGISTRY_URL = ''
    cfg.TestingConfig.MRC_NETWORK_STATS_ENABLED = False
    cfg.TestingConfig.SBBSIMSG_AUTO_REFRESH = False
    for filename in ('VERSION', 'RELEASE.md', 'RELEASE.es.md'):
        if (repo / filename).is_file():
            shutil.copyfile(repo / filename, runtime / filename)
    app = anetbbs.web_app.create_app('testing')
    app.config.update(TESTING=False, DEBUG=False, BBS_NAME='ANetBBS · Language lab',
                      NUV_ENABLED=False, SESSION_COOKIE_SECURE=False,
                      REGISTRATION_OPEN=False, FILE_UPLOADS_ENABLED=False,
                      PASSWORD_RECOVERY_ENABLED=False, PUBLIC_BASE_URL=f'http://127.0.0.1:{port}')
    from anetbbs.models import Board, Post, Theme, User, db
    with app.app_context():
        if os.environ.get('LANGUAGE_LAB_THEME') == 'command-deck':
            Theme.query.update({'is_default': False})
            Theme.query.filter_by(name='command-deck').one().is_default = True
        for username, language in (('desktop_lab', 'es'), ('mobile_lab', 'es'), ('english_lab', 'en')):
            user = User(username=username, email=username + '@example.invalid',
                        is_admin=False, is_active=True, is_verified=True,
                        access_level=10, language=language)
            user.set_password(os.environ['LANGUAGE_LAB_PASSWORD'])
            db.session.add(user)
        db.session.flush()
        board = Board(name='Language menu lab', description='Synthetic local data only',
                      is_active=True, min_access_level=10, min_write_level=10)
        db.session.add(board)
        db.session.flush()
        post = Post(board_id=board.id,
                    author_id=User.query.filter_by(username='desktop_lab').one().id,
                    subject='Un menú de idiomas en la barra superior',
                    content='Ensayo local con una cuenta normal. Elige ES o EN en el globo de la barra superior.\n\nLa página y tu preferencia deben conservarse.')
        db.session.add(post)
        db.session.commit()
        (runtime / 'fixture.json').write_text(json.dumps({'post_id': post.id}), encoding='utf-8')
    from werkzeug.serving import make_server
    make_server('127.0.0.1', port, app, threaded=True).serve_forever()


def main(out, case):
    from playwright.sync_api import sync_playwright, expect
    assert platform.system() == 'Linux', 'This acceptance must run on native Linux'
    out.mkdir(parents=True, exist_ok=True)
    result = {'platform': platform.platform(), 'checks': [], 'mobile': 'Chromium viewport/touch emulation; no physical phone'}

    def checked(name):
        result['checks'].append({'name': name, 'pass': True})

    with tempfile.TemporaryDirectory(prefix='anetbbs-language-browser-') as scratch:
        runtime = Path(scratch)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        password = secrets.token_urlsafe(24)
        env = dict(os.environ, LANGUAGE_LAB_PASSWORD=password,
                   LANGUAGE_LAB_THEME='command-deck' if case == 'native' else '')
        with (runtime / 'server.log').open('w', encoding='utf-8') as log:
            proc = subprocess.Popen([sys.executable, __file__, '--serve', str(runtime), '--port', str(port)],
                                    env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                opener = build_opener(ProxyHandler({}))
                for _ in range(120):
                    if proc.poll() is not None:
                        raise RuntimeError('Isolated app exited: ' + (runtime / 'server.log').read_text()[-5000:])
                    try:
                        with opener.open(base + '/auth/login', timeout=1) as response:
                            if response.status == 200:
                                break
                    except OSError:
                        time.sleep(0.5)
                else:
                    raise RuntimeError('Isolated app was not ready')
                post_id = json.loads((runtime / 'fixture.json').read_text())['post_id']
                with sync_playwright() as pw:
                    browser = pw.chromium.launch()
                    result['chromium'] = browser.version

                    def activate(locator, mobile):
                        if mobile:
                            locator.tap()
                        else:
                            locator.click()

                    def loaded(page, language):
                        expect(page.locator('html')).to_have_attribute('lang', language)
                        page.wait_for_function('() => Boolean(window.bootstrap && window.bootstrap.Dropdown)')
                        expect(page.locator('#site-language')).to_contain_text(language.upper())
                        expect(page.locator('#site-language')).to_have_attribute('data-bs-display', 'static')
                        assert page.locator('#site-language').evaluate('(e) => !!e.closest("nav.navbar")')
                        assert page.locator('form[action="/language"]').count() == 1
                        assert page.locator('.bbs-search-form #site-language').count() == 0

                    def open_menu(page, mobile):
                        if mobile and page.locator('.navbar-toggler').get_attribute('aria-expanded') != 'true':
                            activate(page.locator('.navbar-toggler'), mobile)
                            expect(page.locator('#navbarNav')).to_be_visible()
                        activate(page.locator('#site-language'), mobile)
                        expect(page.locator('#site-language-menu')).to_be_visible()
                        for item in page.locator('#site-language-menu button').all():
                            colors = item.evaluate('''e => {
                                const s = getComputedStyle(e);
                                return [s.color, s.backgroundColor, getComputedStyle(e.closest('form')).backgroundColor];
                            }''')
                            def rgba(color):
                                values = [float(v) for v in re.findall(r'[0-9.]+', color)]
                                assert len(values) in (3, 4), color
                                return values[:3], values[3] if len(values) == 4 else 1
                            def composite(color, background):
                                channels, alpha = rgba(color)
                                return [value * alpha + base * (1 - alpha) for value, base in zip(channels, background)]
                            def luminance(rgb):
                                channels = [value / 255 for value in rgb]
                                linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in channels]
                                return sum(v * weight for v, weight in zip(linear, (.2126, .7152, .0722)))
                            menu, alpha = rgba(colors[2])
                            assert alpha == 1, colors
                            background = composite(colors[1], menu)
                            foreground = composite(colors[0], background)
                            light, dark = sorted((luminance(foreground), luminance(background)), reverse=True)
                            ratio = (light + .05) / (dark + .05)
                            assert ratio >= 4.5, (colors, ratio)
                            result['minimum_menu_contrast'] = min(result.get('minimum_menu_contrast', ratio), ratio)

                    def change(page, language, mobile):
                        previous = page.url
                        open_menu(page, mobile)
                        activate(page.locator(f'#site-language-menu button[value="{language}"]'), mobile)
                        loaded(page, language)
                        assert page.url == previous, (previous, page.url)

                    def login(page, username):
                        page.locator('input[name="username"]').fill(username)
                        page.locator('input[name="password"]').fill(password)
                        page.locator('form[action="/auth/login"] [type="submit"]').click()
                        expect(page).not_to_have_url(re.compile(r'/auth/login(?:[?#]|$)'))

                    for mobile in (False, True):
                        name = 'mobile' if mobile else 'desktop'
                        if case != name:
                            continue
                        viewport = {'width': 390, 'height': 844} if mobile else {'width': 1440, 'height': 1000}
                        context = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile,
                                                      device_scale_factor=1)
                        page = context.new_page()
                        page.goto(base + '/wiki/?menu=public&step=1#language-anchor')
                        loaded(page, 'en')
                        change(page, 'es', mobile)
                        checked(name + ': anonymous change preserves path, query and fragment')
                        preference = [cookie for cookie in context.cookies() if cookie['name'] == 'anetbbs_language']
                        assert len(preference) == 1 and preference[0]['value'] == 'es'
                        assert preference[0]['httpOnly'] and preference[0]['sameSite'] == 'Lax'
                        clean = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile)
                        clean.add_cookies(preference)
                        clean_page = clean.new_page()
                        clean_page.goto(base + '/wiki/')
                        loaded(clean_page, 'es')
                        clean.close()
                        checked(name + ': preference survives loss of authentication/session cookies')
                        page.reload()
                        loaded(page, 'es')

                        if not mobile:
                            page.locator('nav.navbar a[href="/auth/register"]').focus()
                            page.keyboard.press('Tab')
                            expect(page.locator('#site-language')).to_be_focused()
                            page.keyboard.press('Enter')
                            expect(page.locator('#site-language-menu')).to_be_visible()
                            page.keyboard.press('ArrowDown')
                            expect(page.locator('#site-language-menu button[value="es"]')).to_be_focused()
                            page.keyboard.press('ArrowDown')
                            expect(page.locator('#site-language-menu button[value="en"]')).to_be_focused()
                            page.keyboard.press('ArrowUp')
                            expect(page.locator('#site-language-menu button[value="es"]')).to_be_focused()
                            page.keyboard.press('Escape')
                            expect(page.locator('#site-language-menu')).not_to_be_visible()
                            expect(page.locator('#site-language')).to_be_focused()
                            page.keyboard.press('Space')
                            expect(page.locator('#site-language-menu')).to_be_visible()
                            page.keyboard.press('ArrowDown')
                            page.keyboard.press('ArrowDown')
                            before = page.url
                            page.keyboard.press('Enter')
                            loaded(page, 'en')
                            assert page.url == before
                            change(page, 'es', False)
                            checked('desktop: Tab, Enter, Space, arrows, Escape and focus return')

                        destination = '/profile/edit?menu=login&step=2'
                        page.goto(base + destination)
                        assert urlsplit(page.url).path == '/auth/login'
                        expect(page.locator('input[name="next"]')).to_have_value(destination)
                        change(page, 'en', mobile)
                        expect(page.locator('input[name="next"]')).to_have_value(destination)
                        change(page, 'es', mobile)
                        login(page, name + '_lab')
                        loaded(page, 'es')
                        assert page.url == base + destination
                        checked(name + ': login next survives both language changes and normal-account login')
                        change(page, 'en', mobile)
                        page.reload()
                        loaded(page, 'en')
                        assert context.request.get(base + '/admin/').status == 403
                        checked(name + ': authenticated selection persists across reload; account is not SysOp')
                        # The real CSRF-protected logout form remains in the account menu.
                        page.locator('nav.navbar form[action="/auth/logout"]').first.evaluate('(form) => form.requestSubmit()')
                        page.wait_for_url(base + '/')
                        loaded(page, 'en')
                        page.goto(base + '/auth/login?next=' + destination.replace('&', '%26'))
                        login(page, name + '_lab')
                        loaded(page, 'en')
                        checked(name + ': account preference persists through logout and fresh login')
                        page.goto(base + f'/boards/post/{post_id}?menu=thread#reply')
                        change(page, 'es', mobile)
                        open_menu(page, mobile)
                        assert page.evaluate('''async () => {
                            await document.fonts.ready;
                            return [...document.fonts].some(f => f.family.replaceAll('"', '') === 'bootstrap-icons' && f.status === 'loaded');
                        }''')
                        assert page.locator('#site-language .bi-globe2').evaluate('''e => {
                            const content = getComputedStyle(e, '::before').content;
                            return content !== 'none' && content !== 'normal' && e.getBoundingClientRect().width > 0;
                        }''')
                        assert page.evaluate('document.documentElement.scrollWidth') <= viewport['width']
                        assert page.evaluate('window.innerWidth') == viewport['width']
                        page.screenshot(path=str(out / f'language-menu-{name}-es.png'), full_page=not mobile)
                        checked(name + ': normal-account thread and Spanish menu screenshot; no horizontal overflow')
                        if mobile:
                            page.set_viewport_size({'width': 360, 'height': 800})
                            assert page.evaluate('document.documentElement.scrollWidth') <= 360
                            assert page.evaluate('window.innerWidth') == 360
                            expect(page.locator('#site-language-menu')).to_be_visible()
                            page.screenshot(path=str(out / 'language-menu-mobile-360-es.png'), full_page=True)
                            page.keyboard.press('Escape')
                            page.locator('.navbar-toggler').tap()
                            expect(page.locator('#navbarNav')).not_to_be_visible()
                            page.screenshot(path=str(out / 'language-menu-mobile-closed.png'))
                            checked('mobile: 360px menu, collapse and closed-menu screenshot')
                        context.close()

                    if case == 'native':
                        context = browser.new_context()
                        page = context.new_page()
                        page.goto(base + '/auth/login?next=/wiki/')
                        change(page, 'es', False)
                        login(page, 'english_lab')
                        loaded(page, 'en')
                        checked('account language wins over a conflicting anonymous preference, as before')
                        context.close()
                        themed = browser.new_context(viewport={'width': 390, 'height': 844},
                                                     is_mobile=True, has_touch=True)
                        themed_page = themed.new_page()
                        themed_page.goto(base + '/wiki/?menu=command-deck')
                        change(themed_page, 'es', True)
                        open_menu(themed_page, True)
                        box = themed_page.locator('#site-language-menu').bounding_box()
                        assert box and 0 <= box['x'] and box['x'] + box['width'] <= 390
                        themed_page.screenshot(path=str(out / 'language-menu-command-deck-mobile-es.png'))
                        checked('Command Deck mobile: static positioning, readable contrast, touch selection and viewport bounds')
                        themed.close()
                        for javascript in (False, True):
                            fallback = browser.new_context(java_script_enabled=javascript,
                                                           viewport={'width': 390, 'height': 844})
                            if javascript:
                                fallback.route('**/bootstrap.bundle.min.js', lambda route: route.abort())
                            fallback_page = fallback.new_page()
                            target = base + '/wiki/?menu=native-fallback'
                            fallback_page.goto(target)
                            native = fallback_page.locator('#site-language-menu button[value="es"]')
                            expect(native).to_be_visible()
                            bounds = native.bounding_box()
                            assert bounds and 0 <= bounds['x'] and bounds['x'] + bounds['width'] <= 390
                            assert fallback_page.locator('#navbarNav').evaluate('(e) => getComputedStyle(e).position') == 'static'
                            native.click()
                            expect(fallback_page.locator('html')).to_have_attribute('lang', 'es')
                            assert fallback_page.url == target
                            fallback_page.screenshot(path=str(out / ('native-bundle-blocked.png' if javascript else 'native-no-js.png')), full_page=True)
                            fallback.close()
                            checked('Command Deck mobile native fallback: ' + ('Bootstrap bundle blocked' if javascript else 'JavaScript disabled'))
                    browser.close()
            finally:
                proc.terminate()
                proc.wait(timeout=15)
                result['server_stopped'] = True
                (out / 'browser-results.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        with sqlite3.connect(runtime / 'bbs.sqlite') as connection:
            assert connection.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            assert not connection.execute('PRAGMA foreign_key_check').fetchall()
            rows = connection.execute("SELECT username, language, is_admin FROM users WHERE username LIKE '%_lab' ORDER BY username").fetchall()
            assert rows == [('desktop_lab', 'es', 0), ('english_lab', 'en', 0), ('mobile_lab', 'es', 0)], rows
            result['persisted_normal_accounts'] = rows
        checked('offline SQLite: account preferences persisted, integrity ok and no FK errors')
    result['all_passed'] = True
    (out / 'browser-results.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serve', type=Path)
    parser.add_argument('--port', type=int)
    parser.add_argument('--out', type=Path, default=Path('language-menu-evidence'))
    parser.add_argument('--case', choices=('desktop', 'mobile', 'native'))
    args = parser.parse_args()
    if args.serve:
        serve(args.serve, args.port)
    else:
        if args.case:
            main(args.out, args.case)
        else:
            # Each scenario gets its own app/database/rate-limit state. Limits
            # are left enabled, rather than relaxed for a burst of test logins.
            results = []
            for case in ('desktop', 'mobile', 'native'):
                target = args.out / case
                subprocess.run([sys.executable, __file__, '--case', case, '--out', str(target)], check=True)
                results.append(json.loads((target / 'browser-results.json').read_text(encoding='utf-8')))
            combined = {'all_passed': all(r['all_passed'] for r in results),
                        'platform': results[0]['platform'], 'chromium': results[0]['chromium'],
                        'checks': [check for r in results for check in r['checks']],
                        'mobile': results[0]['mobile'], 'isolated_scenarios': 3,
                        'minimum_menu_contrast': min(r['minimum_menu_contrast'] for r in results)}
            (args.out / 'browser-results.json').write_text(json.dumps(combined, ensure_ascii=False, indent=2), encoding='utf-8')
            print(json.dumps(combined, ensure_ascii=False))
