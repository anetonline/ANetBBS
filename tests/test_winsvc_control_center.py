"""The Windows Control Center: the token-protected live feed in the web
app, the tray app's local server, and the installer's setup helpers.

All of it runs on Linux too: nothing here touches the Windows service
manager, the firewall or the tray icon itself.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod

TOKEN = 'k' * 43


class LocalLiveFeedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp_dir = tempfile.mkdtemp(prefix='winsvc_cc_')
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{os.path.join(cls._tmp_dir, "t.db")}'
        os.environ['FLASK_ENV'] = 'testing'
        from datetime import datetime, timedelta
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User, NodeActivity, CallerLog, UserTimeBudget
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        with cls.app.app_context():
            db.create_all()
            u = User(username='ccnodeuser', email='ccn@example.com', password_hash='x')
            db.session.add(u)
            db.session.commit()
            now = datetime.utcnow()
            db.session.add(NodeActivity(slot=3, user_id=u.id, username='ccnodeuser', protocol='ssh',
                                        peer='10.0.0.9', page='Main', action='menu',
                                        last_screen='<span>HELLO NODE</span>',
                                        started_at=now - timedelta(minutes=4), last_seen=now))
            db.session.add(UserTimeBudget(user_id=u.id, time_limit_min=60, daily_limit_min=90,
                                          used_today_min=30, bank_minutes=5))
            db.session.add(CallerLog(user_id=u.id, username='ccnodeuser', service='ssh',
                                     started_at=now - timedelta(hours=2), duration_seconds=120))
            db.session.add(CallerLog(username='old', service='telnet',
                                     started_at=now - timedelta(days=3)))
            db.session.commit()

    @classmethod
    def tearDownClass(cls):
        from anetbbs.models import db
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        shutil.rmtree(cls._tmp_dir, ignore_errors=True)

    def _get(self, runtime='windows', token=TOKEN, sent=TOKEN, addr='127.0.0.1'):
        from anetbbs.web import control
        headers = {'Authorization': f'Bearer {sent}'} if sent is not None else {}
        with mock.patch.object(control, '_RUNTIME', runtime), \
                mock.patch.dict(os.environ, {'ANETBBS_SUPERVISOR_TOKEN': token}):
            return self.app.test_client().get('/admin/control/local/live.json', headers=headers,
                                              environ_base={'REMOTE_ADDR': addr})

    def test_feed_with_token(self):
        resp = self._get()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get('Cache-Control'), 'no-store')
        data = resp.get_json()
        self.assertEqual(len(data['calls_by_hour']), 24)
        self.assertEqual(sum(data['calls_by_hour']), 1)   # the 3-day-old call is left out
        node = data['nodes'][0]
        self.assertEqual(node['slot'], 3)
        self.assertIn('HELLO NODE', node['html'])
        self.assertEqual(node['bank'], {'unlimited': False, 'used': 30, 'limit': 90, 'bank': 5})
        self.assertIn('services', data)

    def test_refused_without_the_right_token(self):
        self.assertEqual(self._get(sent='wrong' * 9).status_code, 404)
        self.assertEqual(self._get(sent=None).status_code, 404)

    def test_refused_off_windows_or_with_a_short_token(self):
        self.assertEqual(self._get(runtime='systemd').status_code, 404)
        self.assertEqual(self._get(token='short', sent='short').status_code, 404)
        self.assertEqual(self._get(token='', sent='').status_code, 404)

    def test_refused_from_another_machine(self):
        self.assertEqual(self._get(addr='192.168.1.50').status_code, 404)


# The tray's server runs in a child Python, as in real use: the tray never
# imports the web app, while this test process has eventlet's monkey patch
# (from anetbbs.web_app) for the rest of the session.
_TRAY_CHILD = r"""
import json, sys, time
sys.path.insert(0, sys.argv[1])
from anetbbs.winsvc import tray

class FakeBackend:
    def __init__(self):
        self.actions = []
        self.last = {'board': {'web_port': 5000}}
    def state(self, screens=False):
        return {'service': 'RUNNING', 'programs': [], 'board': None, 'live': None,
                'actions': self.actions, 'screens': screens}
    def action(self, name, program=None):
        self.actions.append([name, program])
        return True, 'Done'
    def log(self, program, lines=200):
        return f'log of {program} ({lines})'

server = tray.ControlServer(FakeBackend())
print(json.dumps({'port': server.port, 'token': server.token}), flush=True)
sys.stdin.read()
"""


class TrayServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import subprocess
        root = str(Path(__file__).resolve().parents[1])
        cls.child = subprocess.Popen([sys.executable, '-c', _TRAY_CHILD, root],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        info = json.loads(cls.child.stdout.readline())
        cls.token = info['token']
        cls.base = f"http://127.0.0.1:{info['port']}"
        cls.cookie = f'cc={cls.token}'

    @classmethod
    def tearDownClass(cls):
        cls.child.stdin.close()
        try:
            cls.child.wait(timeout=10)
        except Exception:
            cls.child.kill()
            cls.child.wait()
        cls.child.stdout.close()

    def _req(self, path, cookie=True, data=None, headers=None):
        h = dict(headers or {})
        if cookie:
            h['Cookie'] = self.cookie
        req = urllib.request.Request(self.base + path, data=data, headers=h)
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def _actions(self):
        return json.loads(self._req('/api/state')[2])['actions']

    def test_open_sets_cookie_only_with_the_key(self):
        code, headers, _ = self._req(f'/open?k={self.token}', cookie=False)
        self.assertEqual(code, 302)
        self.assertIn(f'cc={self.token}', headers['Set-Cookie'])
        self.assertIn('HttpOnly', headers['Set-Cookie'])
        self.assertIn('SameSite=Strict', headers['Set-Cookie'])
        self.assertEqual(self._req('/open?k=nope', cookie=False)[0], 403)

    def test_everything_needs_the_cookie(self):
        for path in ('/', '/app.js', '/api/state', '/api/log?name=web'):
            self.assertEqual(self._req(path, cookie=False)[0], 403, path)
        code, headers, body = self._req('/')
        self.assertEqual(code, 200)
        self.assertIn(b'Control Center', body)
        self.assertIn("default-src 'self'", headers['Content-Security-Policy'])
        state = json.loads(self._req('/api/state')[2])
        self.assertEqual(state['service'], 'RUNNING')
        # The open Control Center shows node screens, so it asks the BBS
        # to mirror them; the tray's own background refresh does not.
        self.assertIs(state['screens'], True)
        self.assertEqual(json.loads(self._req('/api/log?name=web&lines=99999')[2])['text'], 'log of web (2000)')

    def test_post_needs_cookie_and_header(self):
        body = json.dumps({'action': 'restart_services'}).encode()
        before = len(self._actions())
        self.assertEqual(self._req('/api/action', data=body)[0], 403)
        self.assertEqual(self._req('/api/action', cookie=False, data=body,
                                   headers={'X-Control-Center': '1'})[0], 403)
        self.assertEqual(len(self._actions()), before)
        code, _, out = self._req('/api/action', data=body, headers={'X-Control-Center': '1'})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(out), {'ok': True, 'message': 'Done'})
        self.assertEqual(self._actions()[-1], ['restart_services', None])

    def test_no_files_outside_the_window_folder(self):
        for path in ('/../tray.py', '/..%2ftray.py', '/%2e%2e/programs.py', '/nothere.js'):
            self.assertEqual(self._req(path)[0], 404, path)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class BackendActionTests(unittest.TestCase):
    def test_unknown_program_and_action_refused(self):
        from anetbbs.winsvc import tray
        b = tray.Backend()
        self.assertEqual(b.action('program_stop', 'notaprogram'), (False, 'Unknown service'))
        self.assertEqual(b.action('format_disk'), (False, 'Unknown action'))
        self.assertEqual(b.log('../../secret'), '')


class SetupHelperTests(unittest.TestCase):
    def _answers(self, **over):
        from anetbbs.winsvc import setup
        a = dict(setup.DEFAULTS)
        a.update({'bbs_name': 'Test BBS', 'bbs_description': 'desc', 'domain': 'bbs.example',
                  'sysop_name': 'Sysop', 'programs': ['web', 'terminal', 'binkp']})
        a.update(over)
        return a

    def test_env_text_keeps_every_value_on_one_line(self):
        from anetbbs.winsvc import setup
        text = setup.env_text('C:\\ANetBBS', self._answers(
            bbs_name='Evil\nSECRET_KEY=x', sysop_name='Bob\r\nFLASK_ENV=development',
            domain='a.example\nX=1'))
        keys = [ln.split('=', 1)[0] for ln in text.splitlines() if ln and not ln.startswith('#')]
        self.assertEqual(len(keys), len(set(keys)), 'a value added a setting')
        self.assertNotIn('X', keys)
        self.assertIn('FLASK_ENV=production', text.splitlines())
        self.assertIn('DATABASE_URL=sqlite:///C:/ANetBBS/data/anetbbs.db', text)
        self.assertIn('ANETBBS_RUNTIME=windows', text)
        self.assertIn('BINKP_ENABLED=true', text)
        self.assertIn('MAIL_ENABLED=false', text)

    def test_load_answers_deletes_the_file_and_keeps_web(self):
        from anetbbs.winsvc import setup
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, 'answers.json')
            with open(path, 'w', encoding='utf-8-sig') as f:
                json.dump({'sysop_password': 'hunter22hunter', 'sysop_user': 'Zoë',
                           'programs': ['terminal', 'nonsense']}, f)
            a = setup.load_answers(path)
            self.assertFalse(os.path.exists(path))
            self.assertEqual(a['programs'], ['web', 'terminal'])
            self.assertEqual(a['sysop_user'], 'Zoë')
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_acls_never_reset_the_root_or_put_folder_flags_on_files(self):
        # Two real bugs found on Windows: /reset /T on the root put back the
        # Modify-for-every-user ACL C:\\ hands down, and (OI)(CI) grants
        # pushed onto files left them with an empty ACL (the database could
        # not be opened, so the web server crash-looped).
        from anetbbs.winsvc import setup
        root = Path(tempfile.mkdtemp())
        try:
            for d in ('data/files', 'logs', 'anetbbs/logs', 'anetbbs/web'):
                (root / d).mkdir(parents=True)
            for f in ('.env', 'bbs.log', 'data/anetbbs.db', 'data/files/a.txt', 'anetbbs/web/x.py'):
                (root / f).write_text('x')
            calls = []
            with mock.patch.object(setup, '_icacls', lambda *a: calls.append([str(x) for x in a])):
                setup.secure_acls(root, account='NT SERVICE\\ANetBBS')
            for c in calls:
                target, args = Path(c[0]), c[1:]
                if '/reset' in args:
                    self.assertEqual(target.name, '*', f'reset on a real path: {c}')
                if target.name != '*' and target.is_file():
                    self.assertFalse(any('(OI)' in a or '(CI)' in a for a in args), f'folder flags on a file: {c}')
                    self.assertNotIn('/T', args, c)
                if any('(OI)' in a for a in args):
                    self.assertNotIn('/T', args, f'folder grant pushed down with /T: {c}')
            first = calls[0]
            self.assertEqual(Path(first[0]), root)
            self.assertIn('/inheritance:r', first)
            self.assertFalse(any('S-1-5-11' in a or 'Authenticated' in a for c in calls for a in c))
            private = {Path(c[0]) for c in calls if '*S-1-5-32-545:(OI)(CI)RX' not in c and c[0] != str(root / '*')}
            for rel in ('.env', 'bbs.log', 'data', 'logs', 'anetbbs/logs'):
                self.assertIn(root / rel, private, rel)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_uninstall_removes_caches_but_keeps_board_data(self):
        from anetbbs.winsvc import setup
        root = Path(tempfile.mkdtemp())
        try:
            for d in ('anetbbs/core/__pycache__', 'mrc/__pycache__', 'data/__pycache__',
                      'logs', 'doors', 'python/Lib/__pycache__'):
                (root / d).mkdir(parents=True)
            (root / 'anetbbs/core/__pycache__/x.pyc').write_bytes(b'x')
            (root / 'anetbbs/core/x.py').write_text('x')
            (root / 'data/__pycache__/keep.pyc').write_bytes(b'x')
            setup.remove_caches(root)
            self.assertFalse((root / 'anetbbs/core/__pycache__').exists())
            self.assertFalse((root / 'mrc/__pycache__').exists())
            self.assertFalse((root / 'doors').exists())
            self.assertTrue((root / 'anetbbs/core/x.py').exists())
            self.assertTrue((root / 'data/__pycache__/keep.pyc').exists())
            self.assertTrue((root / 'python/Lib/__pycache__').exists())
            (root / 'doors').mkdir()
            (root / 'doors/game.exe').write_bytes(b'x')
            setup.remove_caches(root)
            self.assertTrue((root / 'doors/game.exe').exists())
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_firewall_rules_follow_enabled_programs(self):
        from anetbbs.winsvc import setup
        env = {'WEB_PORT': '8080', 'TELNET_PORT': '23', 'SSH_ENABLED': 'false',
               'MSP_ENABLED': 'false', 'SYSTAT_ENABLED': 'false'}
        self.assertEqual(setup.firewall_rules(env, ['web']), [('Web', 'TCP', '8080')])
        self.assertEqual(setup.firewall_rules(env, ['web', 'terminal', 'finger']),
                         [('Web', 'TCP', '8080'), ('Telnet', 'TCP', '23'), ('Finger', 'TCP', '79')])

    def test_firewall_rules_cover_every_listener_with_the_real_setting_names(self):
        from anetbbs.winsvc import setup
        env = {'RLOGIN_ENABLED': 'true', 'PETSCII40_ENABLED': 'true', 'PETSCII80_ENABLED': 'true',
               'ENHANCED_ENABLED': 'true', 'FTP_ENABLED': 'true', 'FTP_PASV_PORTS': '41000 - 41010',
               'FINGER_LISTEN_PORT': '7979', 'SMTP_LISTEN_PORT': '2525', 'BINKP_LISTEN_PORT': '24555',
               'MRC_BRIDGE_PORT': '8181'}
        rules = setup.firewall_rules(env, list(setup.P.PROGRAMS))
        self.assertEqual(rules, [
            ('Web', 'TCP', '5000'), ('MSP', 'TCP', '18'), ('SYSTAT', 'UDP', '11'),
            ('Telnet', 'TCP', '2233'), ('SSH', 'TCP', '2234'), ('Rlogin', 'TCP', '513'),
            ('PETSCII 40', 'TCP', '6400'), ('PETSCII 80', 'TCP', '6401'), ('Enhanced', 'TCP', '6402'),
            ('FTP', 'TCP', '21'), ('FTP passive', 'TCP', '41000-41010'),
            ('MRC web chat', 'TCP', '8181'),
            ('BinkP', 'TCP', '24555'), ('Finger', 'TCP', '7979'), ('Mail', 'TCP', '2525')])
        # A bad value opens nothing rather than something unexpected.
        bad = setup.firewall_rules({'WEB_PORT': '99999', 'MSP_ENABLED': 'false', 'SYSTAT_ENABLED': 'false',
                                    'FTP_ENABLED': 'true', 'FTP_PASV_PORTS': '1-2;3'}, ['web', 'terminal'])
        self.assertEqual([r[0] for r in bad], ['Telnet', 'SSH', 'FTP'])

    def test_the_env_the_installer_writes_opens_only_what_was_chosen(self):
        from anetbbs.winsvc import setup
        env = {}
        for line in setup.env_text('C:\\ANetBBS', self._answers(programs=['web', 'terminal'])).splitlines():
            if '=' in line and not line.startswith('#'):
                k, v = line.split('=', 1)
                env[k] = v
        self.assertEqual(setup.firewall_rules(env, ['web', 'terminal']),
                         [('Web', 'TCP', '5000'), ('Telnet', 'TCP', '2233'), ('SSH', 'TCP', '2234')])

    def test_msp_box_turns_on_msp_and_systat_and_opens_their_ports(self):
        from anetbbs.winsvc import setup

        def env_for(**kw):
            env = {}
            for line in setup.env_text('C:\\ANetBBS', self._answers(programs=['web'], **kw)).splitlines():
                if '=' in line and not line.startswith('#'):
                    k, v = line.split('=', 1)
                    env[k] = v
            return env
        on = env_for(msp=True)
        self.assertEqual((on['MSP_ENABLED'], on['SYSTAT_ENABLED']), ('true', 'true'))
        self.assertEqual(setup.firewall_rules(on, ['web']),
                         [('Web', 'TCP', '5000'), ('MSP', 'TCP', '18'), ('SYSTAT', 'UDP', '11')])
        for off in ({}, {'msp': False}, {'msp': 'false'}):
            env = env_for(**off)
            self.assertEqual((env['MSP_ENABLED'], env['SYSTAT_ENABLED']), ('false', 'false'), off)
        self.assertEqual(env_for(msp='true')['MSP_ENABLED'], 'true')

    def test_installer_asks_about_msp_unticked(self):
        iss = (Path(__file__).resolve().parents[1] / 'tools/windows/installer.iss').read_text(encoding='utf-8')
        self.assertIn("ServicesPage.Add('Inter-BBS instant messages (MSP, port 18, and SYSTAT, port 11)');", iss)
        self.assertIn("'\"msp\":' + JsonBool(ServicesPage.Values[4])", iss)
        # CreateInputOptionPage boxes start unticked; nothing ticks this one.
        self.assertNotIn('ServicesPage.Values[4] := True', iss)

    def test_reach_is_saved_and_kept_by_upgrades(self):
        from anetbbs.winsvc import setup
        d = tempfile.mkdtemp()
        try:
            calls = []
            with mock.patch.object(setup, '_netsh', lambda *a, **k: calls.append(a)), \
                    mock.patch.object(setup, 'remove_firewall_rules', lambda: None):
                setup.apply_firewall(d, 'internet')
                self.assertEqual(setup.P.load_reach(d), 'internet')
                calls.clear()
                setup.apply_firewall(d, None)          # an upgrade: no choice given
            self.assertTrue(calls and all('remoteip=any' in c for c in calls), calls)
            self.assertEqual(setup.wanted_firewall(d)['reach'], 'internet')
            self.assertNotIn('reach', setup.DEFAULTS)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class FirewallCompareTests(unittest.TestCase):
    WANTED = {'reach': 'lan', 'rules': [['ANetBBS Web', 'TCP', '5000'], ['ANetBBS SYSTAT', 'UDP', '11']]}

    def _cmp(self, have, wanted=None):
        from anetbbs.winsvc.tray import compare_firewall
        return compare_firewall(wanted or self.WANTED, have)

    def test_matching_rules_are_ok(self):
        r = self._cmp({'ANetBBS Web': ('TCP', '5000', 'localsubnet', True),
                       'ANetBBS SYSTAT': ('UDP', '11', 'localsubnet', True)})
        self.assertEqual(r, {'ok': True, 'reach': 'lan', 'missing': [], 'extra': []})

    def test_missing_wrong_disabled_and_extra_rules_are_reported(self):
        r = self._cmp({'ANetBBS Web': ('TCP', '8080', 'localsubnet', True),
                       'ANetBBS SYSTAT': ('UDP', '11', 'localsubnet', False),
                       'ANetBBS Finger': ('TCP', '79', 'localsubnet', True)})
        self.assertFalse(r['ok'])
        self.assertEqual(r['missing'], ['Web (TCP 5000)', 'SYSTAT (UDP 11)'])
        self.assertEqual(r['extra'], ['Finger'])
        self.assertFalse(self._cmp({})['ok'])

    def test_reach_change_counts_as_a_mismatch(self):
        have = {'ANetBBS Web': ('TCP', '5000', 'localsubnet', True),
                'ANetBBS SYSTAT': ('UDP', '11', 'localsubnet', True)}
        r = self._cmp(have, dict(self.WANTED, reach='internet'))
        self.assertEqual(len(r['missing']), 2)

if __name__ == '__main__':
    unittest.main()
