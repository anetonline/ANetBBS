"""With nginx in front, the web service must be reachable only through it:
TRUST_PROXY_HEADERS believes the visitor address the proxy passes on."""
import os
import re
import socket
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from tests.platform_skips import linux_only

ROOT = Path(__file__).resolve().parents[1]
INSTALLERS = (('install.sh', 'bash'), ('install-freebsd.sh', 'sh'))
UPDATERS = (('update.sh', 'bash'), ('update-freebsd.sh', 'sh'))


def _cut(text, start, end):
    """The lines of text from the first one matching start through the
    next one matching end."""
    m = re.search(rf'^{start}.*?^{end}[^\n]*\n', text, re.M | re.S)
    assert m, (start, end)
    return m.group()


def _run(shell, script):
    r = subprocess.run([shell, '-c', script], capture_output=True, text=True,
                       env={'PATH': os.defpath})
    if r.returncode:
        raise AssertionError(r.stderr)
    return r.stdout


@linux_only
class InstallerTests(unittest.TestCase):
    def _written(self, name, shell, mode, nginx, nginx_installs=True):
        """(WEB_BIND, TRUST_PROXY_HEADERS, SESSION_COOKIE_SECURE) as the
        installer's own lines would write them to .env."""
        path = ROOT / name
        if not path.exists():
            self.skipTest(f'{name} is not in this image')
        text = path.read_text(encoding='utf-8')
        modes = _cut(text, r'case "\$(?:\{)?INSTALL_MODE', 'esac')
        ssl = _cut(text, r'(?:MODE_WEB_BIND=|ENABLE_SSL="?n"?$)', 'fi')
        pkg = _cut(text, r'if \[\[? "\$ENABLE_NGINX" ==? "?y"? \]\]?; then\n    (?:if pkg_install|actual=)', 'fi')
        bind, trust, cookie = (re.search(rf'^{k}=.*$', text, re.M).group() for k in
                               ('WEB_BIND', 'TRUST_PROXY_HEADERS', 'SESSION_COOKIE_SECURE'))
        ok = 'return 0' if nginx_installs else 'return 1'
        arrays = 'declare -A STATUS\n' if shell == 'bash' else ''
        out = _run(shell, f'''{arrays}
warn() {{ :; }}; ok() {{ :; }}; set_status() {{ :; }}
tf() {{ [ "$1" = y ] && echo true || echo false; }}
ask_yn() {{ eval "$1=\\$3"; }}
pkg_name() {{ echo "$1"; }}
install_one_pkg() {{ {ok}; }}
pkg_install() {{ {ok}; }}
INSTALL_MODE={mode}; DOMAIN=bbs.example.com
{modes}
ENABLE_NGINX={nginx}
{ssl}
{pkg}
cat <<EOF
{bind}
{trust}
{cookie}
EOF
''')
        values = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
        return (values['WEB_BIND'], values['TRUST_PROXY_HEADERS'], values['SESSION_COOKIE_SECURE'])

    def test_nginx_means_this_machine_only(self):
        for name, shell in INSTALLERS:
            with self.subTest(name):
                self.assertEqual(self._written(name, shell, 'production', 'y'),
                                 ('127.0.0.1', 'true', 'true'))

    def test_without_nginx_the_mode_decides(self):
        for name, shell in INSTALLERS:
            for mode, bind in (('production', '0.0.0.0'), ('behind', '0.0.0.0'), ('test', '127.0.0.1')):
                with self.subTest(name, mode=mode):
                    self.assertEqual(self._written(name, shell, mode, 'n'), (bind, 'false', 'false'))

    def test_nginx_that_fails_to_install_leaves_a_reachable_site(self):
        for name, shell in INSTALLERS:
            with self.subTest(name):
                self.assertEqual(self._written(name, shell, 'production', 'y', nginx_installs=False),
                                 ('0.0.0.0', 'false', 'false'))


@linux_only
class UpdaterTests(unittest.TestCase):
    def _warns(self, name, shell, trust, bind, exec_start=''):
        path = ROOT / name
        if not path.exists():
            self.skipTest(f'{name} is not in this image')
        text = path.read_text(encoding='utf-8')
        if shell == 'bash':
            block = _cut(text, r'_trust=', r'if \[\[ "\$_trust" == "true" && "\$_bind".*?^fi')
            setup = 'declare -A EXISTING_ENV\n' + ''.join(
                f"EXISTING_ENV[{k}]='{v}'\n" for k, v in (('TRUST_PROXY_HEADERS', trust), ('WEB_BIND', bind))
                if v is not None)
        else:
            block = _cut(text, r'if \[ "\$\(lower "\$\(env_get TRUST_PROXY_HEADERS\)"\)"', 'fi')
            setup = (f"env_get() {{ case $1 in TRUST_PROXY_HEADERS) echo '{trust or ''}';; "
                     f"WEB_BIND) echo '{bind or ''}';; esac; }}\n"
                     "lower() { printf '%s' \"$1\" | tr '[:upper:]' '[:lower:]'; }\n")
        # strict mode as in update.sh: the lookup must not end the update
        strict = 'set -euo pipefail\n' if shell == 'bash' else ''
        out = _run(shell, f'{strict}warn() {{ echo WARNED; }}\n'
                          f"systemctl() {{ echo '{exec_start}'; }}\n{setup}{block}")
        self.assertLess(out.count('WARNED'), 2)
        return 'WARNED' in out

    def test_points_out_an_open_web_port_behind_a_proxy(self):
        for name, shell in UPDATERS:
            for trust, bind, want in (('true', '0.0.0.0', True), ('True', None, True),
                                      ('true', '127.0.0.1', False), ('true', 'localhost', False),
                                      ('false', '0.0.0.0', False), (None, None, False)):
                with self.subTest(name, trust=trust, bind=bind):
                    self.assertEqual(self._warns(name, shell, trust, bind), want)


class OldUnitTests(UpdaterTests):
    """A unit that still runs gunicorn with its own -b address."""
    def test_points_out_an_open_web_port_behind_a_proxy(self):
        start = '{ path=/x/gunicorn ; argv[]=/x/gunicorn -w 1 %s wsgi:app ; ignore_errors=no }'
        for arg, trust, want in (('-b 0.0.0.0:5000', 'true', True), ('--bind=0.0.0.0:5000', 'true', True),
                                 ('-b :5000', 'false', False), ('-b 127.0.0.1:5000', 'true', False)):
            for bind in ('127.0.0.1', '0.0.0.0'):
                with self.subTest(arg=arg, trust=trust, bind=bind):
                    self.assertEqual(self._warns('update.sh', 'bash', trust, bind, start % arg), want)


class PreflightTests(unittest.TestCase):
    """What answers on the port decides, not what .env says."""
    def _status(self, web_bind, listen_on):
        from anetbbs.web import preflight
        with socket.socket() as srv:
            srv.bind((listen_on, 0))
            srv.listen()
            # 127.0.0.2 stands in for the machine's network address
            with mock.patch.object(preflight, '_own_address', return_value='127.0.0.2'), \
                    mock.patch.dict(os.environ, {'WEB_BIND': web_bind}):
                return preflight._check_web_bind({'WEB_PORT': srv.getsockname()[1]})

    @linux_only
    def test_open_port_is_reported_whatever_env_says(self):
        self.assertEqual(self._status('0.0.0.0', '0.0.0.0')['status'], 'warn')
        r = self._status('127.0.0.1', '0.0.0.0')
        self.assertEqual(r['status'], 'warn')
        self.assertIn('service file', r['fix'])

    @linux_only
    def test_this_machine_only_is_ok(self):
        self.assertEqual(self._status('127.0.0.1', '127.0.0.1')['status'], 'ok')

    def test_without_a_network_address_env_decides(self):
        from anetbbs.web import preflight
        for bind, want in (('', 'warn'), ('0.0.0.0', 'warn'), ('127.0.0.1', 'ok'), ('localhost', 'ok')):
            with self.subTest(bind=bind), mock.patch.object(preflight, '_own_address', return_value=None), \
                    mock.patch.dict(os.environ, {'WEB_BIND': bind}):
                self.assertEqual(preflight._check_web_bind({})['status'], want)


if __name__ == '__main__':
    unittest.main()
