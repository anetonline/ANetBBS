"""BBSDEV.DRP text fields, and usernames with edge spaces (door audit B7).

The BBSDEV.DRP spec forbids control characters and Unicode whitespace
at either end of a field, and OpenDoors rejects the whole file
otherwise. Checked with upstream OpenDoors 6.4.0's sample door: a
username of "Bob Smith " stopped it with "Unable to read or validate
BBSDEV.DRP". Lines 4, 14, 15 and 16 are now cleaned; line 5, the key
doors file saved games under, is untouched. New usernames and renames
can't start or end with a space any more; existing accounts keep theirs.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import anetbbs.config as cfg_mod
from anetbbs.games.dropfile import generate_bbsdev_drp, _bbsdev_text

_SPACES = ' \u00a0\u1680\u2000\u200a\u2028\u2029\u202f\u205f\u3000'


def _valid_field(text):
    """The spec/OpenDoors rule for one field."""
    if any(ord(c) < 0x20 or 0x7f <= ord(c) <= 0x9f for c in text):
        return False
    return not text or (text[0] not in _SPACES and text[-1] not in _SPACES)


class BbsdevTextTests(unittest.TestCase):
    def _lines(self, username, bbs='Test BBS', sysop='Sys Op'):
        user = {'id': 42, 'username': username, 'is_admin': False}
        text = generate_bbsdev_drp(user, 3, 45, bbs, sysop_name=sysop)
        lines = text.split('\r\n')
        self.assertEqual(lines[-1], '')
        self.assertEqual(len(lines) - 1, 19)
        return lines[:-1]

    def test_edges_and_controls_are_cleaned_and_line_5_kept(self):
        lines = self._lines(' Bob Smith\u00a0', bbs='\u3000My BBS\t',
                            sysop='Sys\x7fOp \u2028')
        self.assertEqual(lines[3], 'Bob Smith')
        self.assertEqual(lines[4], '42')
        self.assertEqual(lines[14], 'My BBS')
        self.assertEqual(lines[15], 'SysOp')
        for n, line in enumerate(lines, 1):
            self.assertTrue(_valid_field(line), f'line {n}: {line!r}')

    def test_empty_after_cleaning_falls_back(self):
        lines = self._lines('  ', bbs='\x01', sysop='')
        self.assertEqual(lines[3], 'User')
        self.assertEqual(lines[14], 'ANetBBS')
        self.assertEqual(lines[15], 'Sysop')

    def test_ordinary_values_unchanged(self):
        lines = self._lines('Dr Test', bbs='A-Net Online', sysop='StingRay')
        self.assertEqual((lines[3], lines[14], lines[15]),
                         ('Dr Test', 'A-Net Online', 'StingRay'))

    def test_helper_drops_lone_surrogates(self):
        self.assertEqual(_bbsdev_text('Bob\udc80', 'x'), 'Bob')


class UsernameEdgeSpaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls.tmp = tempfile.mkdtemp()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = \
            f'sqlite:///{os.path.join(cls.tmp, "b7.db")}'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        from anetbbs.models import db, User
        with cls.app.app_context():
            admin = User(username='b7admin', email='b7admin@example.com',
                         is_admin=True, is_active=True)
            admin.set_password('b7adminpass123')
            old = User(username='Old Timer ', email='old@example.com',
                       is_active=True)
            old.set_password('oldtimerpass123')
            db.session.add_all([admin, old])
            db.session.commit()
            cls.admin_id, cls.old_id = admin.id, old.id

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        __import__('shutil').rmtree(cls.tmp, True)

    def _client(self):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(self.admin_id)
            sess['_fresh'] = True
        return client

    def test_signup_rule_refuses_a_trailing_space(self):
        from wtforms.validators import Regexp
        from anetbbs.web.auth import RegisterForm
        rx = [v for v in RegisterForm.username.kwargs['validators']
              if isinstance(v, Regexp)][0].regex
        for ok in ('Bob', 'Dr Test', "O'Neil", 'a-b', 'x' * 80):
            self.assertTrue(rx.match(ok), ok)
        for bad in ('Bob ', ' Bob', 'Bob\t', 'x' * 81):
            self.assertFalse(rx.match(bad), repr(bad))

    def test_admin_add_refuses_edge_spaces(self):
        from anetbbs.models import User
        resp = self._client().post('/admin/users/add', data={
            'username': 'New Guy ', 'email': 'newguy@example.com',
            'password': 'newguypass123'}, follow_redirects=True)
        self.assertIn(b'cannot start or end with a space', resp.data)
        with self.app.app_context():
            self.assertIsNone(User.query.filter_by(email='newguy@example.com').first())

    def _edit(self, username):
        return self._client().post(f'/admin/users/{self.old_id}/edit', data={
            'username': username, 'email': 'old@example.com',
            'is_admin': '', 'is_active': 'y', 'new_password': ''},
            follow_redirects=True)

    def test_existing_name_with_a_space_can_still_be_saved(self):
        from anetbbs.models import User, db
        self._edit('Old Timer ')
        with self.app.app_context():
            self.assertEqual(db.session.get(User, self.old_id).username, 'Old Timer ')

    def test_rename_to_an_edge_space_is_refused(self):
        from anetbbs.models import User, db
        resp = self._edit('Renamed ')
        self.assertIn(b'cannot start or end with a space', resp.data)
        with self.app.app_context():
            self.assertEqual(db.session.get(User, self.old_id).username, 'Old Timer ')


if __name__ == '__main__':
    unittest.main()
