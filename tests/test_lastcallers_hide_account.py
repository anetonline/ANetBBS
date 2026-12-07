"""Tests for the per-account "Hide from Last Callers" sysop flag.

A sysop can flag an account (typically a bot or service account that
logs in and out all day) with User.hide_from_last_callers. Its logins
must stay out of every Last Callers list and relay:

  - the user-facing lists built by recent_callers_query() (terminal
    screen, terminal inline block, web one-liners page),
  - the admin dashboard and Pulse "recent callers" widgets,
  - the ANET_LASTCALLERS InterBBS relay,
  - fsxNet IBLC, both the outbound broadcast and this BBS's own rows
    already in the local fsxNet Last Callers list.

The login itself is still written to CallerLog and still shows in the
sysop's caller-log/audit view (/admin/lastcallers/).
"""
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _make_app(db_path):
    import anetbbs.config as cfg_mod
    if os.path.exists(db_path):
        os.remove(db_path)
    cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{db_path}'
    os.environ['FLASK_ENV'] = 'testing'
    from anetbbs.web_app import create_app
    app = create_app('testing')
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False
    return app


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import anetbbs.config as cfg_mod
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI

    @classmethod
    def tearDownClass(cls):
        import anetbbs.config as cfg_mod
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = str(Path(self._tmp.name) / 'lc_hide_acct.db')
        self.app = _make_app(self.db_path)
        with self.app.app_context():
            from anetbbs.models import db
            db.create_all()

    def _users(self):
        """Create a flagged bot, a regular user and a sysop; return ids."""
        from anetbbs.models import db, User
        bot = User(username='loginbot', email='bot@example.com',
                   password_hash='x', hide_from_last_callers=True)
        regular = User(username='realuser', email='real@example.com',
                       password_hash='x')
        sysop = User(username='sysop', email='sysop@example.com',
                     password_hash='x', is_admin=True)
        db.session.add_all([bot, regular, sysop])
        db.session.commit()
        return bot, regular, sysop

    def _binkp_network(self, name='TestNet', address='1:2/3.4'):
        from anetbbs.models import db, EchomailNetwork
        net = EchomailNetwork(name=name, network_type='binkp',
                              our_address=address)
        db.session.add(net)
        db.session.commit()
        return net


class LocalDisplayTests(_Base):
    def _seed_callers(self):
        from anetbbs.models import db, CallerLog
        bot, regular, sysop = self._users()
        db.session.add_all([
            CallerLog(user_id=bot.id, username='loginbot', service='telnet'),
            CallerLog(user_id=bot.id, username='loginbot', service='ssh'),
            CallerLog(user_id=regular.id, username='realuser', service='web'),
            CallerLog(user_id=sysop.id, username='sysop', service='telnet'),
            CallerLog(username='RemoteUser', service='ssh',
                      origin_bbs='OtherBBS', remote_msg_id='LC-REMOTE-1'),
        ])
        db.session.commit()

    def test_flagged_account_is_excluded_from_recent_callers(self):
        from anetbbs.features.lastcallers import recent_callers_query
        with self.app.app_context():
            self._seed_callers()
            self.app.config['LASTCALLERS_HIDE_SYSOP'] = False
            names = [r.username for r in recent_callers_query(50).all()]
            self.assertNotIn('loginbot', names)
            self.assertEqual(sorted(names), ['RemoteUser', 'realuser', 'sysop'])

    def test_flag_combines_with_hide_sysop(self):
        from anetbbs.features.lastcallers import recent_callers_query
        with self.app.app_context():
            self._seed_callers()
            self.app.config['LASTCALLERS_HIDE_SYSOP'] = True
            names = sorted(r.username for r in recent_callers_query(50).all())
            self.assertEqual(names, ['RemoteUser', 'realuser'])

    def test_unflagging_restores_past_logins(self):
        """The filter is applied at read time, so clearing the flag puts
        the account's earlier logins back in the list."""
        from anetbbs.models import db, User
        from anetbbs.features.lastcallers import recent_callers_query
        with self.app.app_context():
            self._seed_callers()
            bot = User.query.filter_by(username='loginbot').one()
            bot.hide_from_last_callers = False
            db.session.commit()
            names = [r.username for r in recent_callers_query(50).all()]
            self.assertEqual(names.count('loginbot'), 2)

    def test_admin_dashboard_and_pulse_widgets_exclude_flagged_account(self):
        from anetbbs.models import CallerLog
        from anetbbs.features.lastcallers import exclude_hidden_accounts
        from anetbbs.web.pulse import _activity_snapshot
        with self.app.app_context():
            self._seed_callers()
            names = {r.username for r in exclude_hidden_accounts(CallerLog.query).all()}
            self.assertNotIn('loginbot', names)
            self.assertIn('RemoteUser', names)
            snap = _activity_snapshot(datetime.utcnow())
            pulse_names = {c['username'] for c in snap['recent_callers']}
            self.assertNotIn('loginbot', pulse_names)
            self.assertIn('realuser', pulse_names)


class RelayTests(_Base):
    def test_interbbs_relay_skips_flagged_account(self):
        from anetbbs.echomail.interbbs_sync import post_lastcaller_to_interbbs
        from anetbbs.models import db, CallerLog, EchomailMessage
        with self.app.app_context():
            bot, regular, _ = self._users()
            self.app.config['LASTCALLERS_INTERBBS_ENABLED'] = True
            self.app.config['LASTCALLERS_HIDE_SYSOP'] = False
            self.app.config['LASTCALLERS_INTERBBS_NETWORK_ID'] = self._binkp_network().id

            bot_row = CallerLog(user_id=bot.id, username='loginbot', service='telnet')
            real_row = CallerLog(user_id=regular.id, username='realuser', service='telnet')
            db.session.add_all([bot_row, real_row])
            db.session.commit()
            post_lastcaller_to_interbbs(bot_row)
            self.assertEqual(
                EchomailMessage.query.filter_by(direction='outbound').count(), 0)
            post_lastcaller_to_interbbs(real_row)
            self.assertEqual(
                EchomailMessage.query.filter_by(direction='outbound').count(), 1)

    def test_fsxnet_iblc_skips_flagged_account(self):
        from anetbbs.echomail.fsxnet_sync import post_lastcall_to_fsxnet
        from anetbbs.models import EchomailMessage, FsxnetLastCaller
        with self.app.app_context():
            bot, regular, _ = self._users()
            self.app.config['FSXNET_IBLC_ENABLED'] = True
            self.app.config['FSXNET_HIDE_SYSOP'] = False
            self.app.config['FSXNET_NETWORK_ID'] = self._binkp_network(
                'fsxNet', '21:4/999').id

            post_lastcall_to_fsxnet(bot, 'telnet')
            self.assertEqual(EchomailMessage.query.count(), 0)
            self.assertEqual(FsxnetLastCaller.query.count(), 0)

            post_lastcall_to_fsxnet(regular, 'telnet')
            self.assertEqual(EchomailMessage.query.count(), 1)
            self.assertEqual(FsxnetLastCaller.query.count(), 1)

    def test_fsxnet_local_list_hides_old_rows_for_our_flagged_account_only(self):
        """Rows this BBS posted before the flag was set are hidden from
        its own fsxNet list; another BBS's caller with the same alias is
        not touched."""
        from anetbbs.models import db, FsxnetLastCaller
        from anetbbs.echomail.fsxnet_sync import _bbs_name
        from anetbbs.features.fsxnet_iblc import _without_hidden_local_accounts
        with self.app.app_context():
            self._users()
            ours = _bbs_name(self.app)
            db.session.add_all([
                FsxnetLastCaller(alias='loginbot', bbs_name=ours),
                FsxnetLastCaller(alias='loginbot', bbs_name='Some Other BBS'),
                FsxnetLastCaller(alias='realuser', bbs_name=ours),
            ])
            db.session.commit()
            rows = _without_hidden_local_accounts(FsxnetLastCaller.query).all()
            self.assertEqual(
                sorted((r.alias, r.bbs_name) for r in rows),
                sorted([('loginbot', 'Some Other BBS'), ('realuser', ours)]))


class AdminTests(_Base):
    def setUp(self):
        super().setUp()
        scratch_env = str(Path(self._tmp.name) / 'scratch.env')
        patcher = patch('anetbbs.web.lastcallers_admin._env_path',
                        return_value=scratch_env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _login_as_admin(self, client):
        from anetbbs.models import db, User
        with self.app.app_context():
            # create_app() may seed its own 'admin' row; use a distinct name.
            admin = User(username='lcadmin', email='lcadmin@example.com', is_admin=True)
            admin.set_password('password123')
            db.session.add(admin)
            db.session.commit()
            admin_id = admin.get_id()
        with client.session_transaction() as sess:
            sess['_user_id'] = admin_id
            sess['_fresh'] = True

    def test_manage_user_form_sets_and_clears_flag(self):
        from anetbbs.models import db, User
        with self.app.app_context():
            target = User(username='newbot', email='newbot@example.com',
                          password_hash='x')
            db.session.add(target)
            db.session.commit()
            target_id = target.id
        client = self.app.test_client()
        self._login_as_admin(client)

        page = client.get(f'/admin/users/{target_id}/manage')
        self.assertIn(b'name="hide_from_last_callers"', page.data)

        base = {'action': 'save', 'email': 'newbot@example.com',
                'is_active': 'on', 'is_verified': 'on', 'access_level': '10'}
        client.post(f'/admin/users/{target_id}/manage',
                    data=dict(base, hide_from_last_callers='on'))
        with self.app.app_context():
            u = db.session.get(User, target_id)
            self.assertTrue(u.hide_from_last_callers)
            self.assertTrue(u.is_active)

        client.post(f'/admin/users/{target_id}/manage', data=base)
        with self.app.app_context():
            self.assertFalse(db.session.get(User, target_id).hide_from_last_callers)

    def test_caller_log_admin_view_still_shows_flagged_account(self):
        from anetbbs.models import db, CallerLog
        with self.app.app_context():
            bot, _, _ = self._users()
            db.session.add(CallerLog(user_id=bot.id, username='loginbot',
                                     service='telnet'))
            db.session.commit()
        client = self.app.test_client()
        self._login_as_admin(client)
        resp = client.get('/admin/lastcallers/')
        self.assertEqual(resp.status_code, 200)
        # In the log table and in the "hidden accounts" summary.
        self.assertGreaterEqual(resp.data.count(b'loginbot'), 2)
        self.assertIn(b'Accounts hidden from Last Callers', resp.data)


class UpgradeMigrationTests(_Base):
    def test_existing_database_gains_the_column(self):
        """An install upgrading from before this flag has a users table
        without the column; create_app() must add it with a False
        default for existing rows."""
        import sqlalchemy as sa
        from anetbbs.models import db
        with self.app.app_context():
            self._users()
            db.session.execute(sa.text(
                'ALTER TABLE users DROP COLUMN hide_from_last_callers'))
            db.session.commit()
            db.engine.dispose()

        import anetbbs.config as cfg_mod
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{self.db_path}'
        from anetbbs.web_app import create_app
        app2 = create_app('testing')
        with app2.app_context():
            cols = {c['name'] for c in sa.inspect(db.engine).get_columns('users')}
            self.assertIn('hide_from_last_callers', cols)
            vals = db.session.execute(sa.text(
                'SELECT hide_from_last_callers FROM users')).scalars().all()
            # Our 3 rows (+ any row create_app() seeds); all default False.
            self.assertGreaterEqual(len(vals), 3)
            self.assertTrue(all(v in (0, False) for v in vals))


if __name__ == '__main__':
    unittest.main()
