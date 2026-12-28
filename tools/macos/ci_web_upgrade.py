#!/usr/bin/env python3
"""Press the web admin's Upgrade button, as a browser would.

    ci_web_upgrade.py BASE_URL USERNAME VERSION   (password on stdin)

Logs in through /auth/login (with the form's CSRF token), reads the
Upgrades page's CSRF token, and posts /admin/upgrades/install with the
version, exactly like the page's own script. Prints the JSON answer and
exits 0 only if it says ok. Used by the macOS CI job; standard library
only.
"""
import http.cookiejar
import json
import re
import sys
import urllib.parse
import urllib.request


def main():
    base, user, version = sys.argv[1].rstrip('/'), sys.argv[2], sys.argv[3]
    password = sys.stdin.readline().rstrip('\r\n')
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def get(path):
        with opener.open(base + path, timeout=30) as r:
            return r.geturl(), r.read().decode('utf-8', 'replace')

    def post(path, fields, headers=None):
        req = urllib.request.Request(base + path, data=urllib.parse.urlencode(fields).encode(),
                                     headers=headers or {}, method='POST')
        try:
            with opener.open(req, timeout=60) as r:
                return r.status, r.geturl(), r.read().decode('utf-8', 'replace')
        except urllib.error.HTTPError as e:
            return e.code, base + path, e.read().decode('utf-8', 'replace')

    _, page = get('/auth/login')
    m = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page)
    if not m:
        sys.exit('no CSRF token on the login page')
    status, where, _ = post('/auth/login', {'csrf_token': m.group(1), 'username': user,
                                            'password': password, 'submit': 'Login'})
    if '/auth/login' in where:
        sys.exit(f'login failed (status {status}, ended at {where})')
    print(f'logged in as {user}')

    where, page = get('/admin/upgrades/')
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', page)
    if not m:
        sys.exit(f'no CSRF token on the Upgrades page ({where})')
    status, _, body = post('/admin/upgrades/install', {'version': version},
                           {'X-CSRFToken': m.group(1), 'X-Requested-With': 'XMLHttpRequest'})
    print(f'install: HTTP {status}: {body[:500]}')
    try:
        ok = json.loads(body).get('ok') is True
    except ValueError:
        ok = False
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
