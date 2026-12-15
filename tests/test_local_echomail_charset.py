"""Local echomail and the CHRS kludge.

Real bug found testing two BBSes over BinkP: a web-composed echomail
message holds real Unicode text but was labelled 'CP437 2'. On the wire
an accented letter went out as its Latin-1 byte (e-acute -> 0xE9, which
is Theta in CP437) while a box line in the same message went out as the
right CP437 byte, so the far side showed 'CafTheta'. This BBS's own web
page showed the same, because it decoded the stored text as CP437 bytes.

Fix, following web netmail compose and Synchronet's sbbsecho
(ftn_charset()/copy_hfield()): a local message with any non-ASCII text is
labelled 'UTF-8 4' and goes out as UTF-8, header fields included.

Also covered: an inbound UTF-8 message stored as real text showed as
'caf' + U+FFFD on the web; the terminal reader ignored the label; QWK
export of a UTF-8 message wrote Latin-1 bytes.
"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import anetbbs.config as cfg_mod

TEXT = 'Café ─── niño über'


class _Msg:
    def __init__(self, body, chrs, subject='Café', from_name='José',
                 to_name='All'):
        self.area = None
        self.from_name = from_name
        self.to_name = to_name
        self.subject = subject
        self.body = body
        self.tear_line = None
        self.origin_line = None
        self.kludges = None
        self.seenby = None
        self.path = None
        self.chrs = chrs
        self.msg_id = None
        self.reply_id = ''
        self.to_address = '1:2/3'
        self.from_address = '1:2/4'


class HelperTests(unittest.TestCase):
    def test_local_chrs_picks_utf8_only_for_non_ascii(self):
        from anetbbs.features.wire_encoding import local_chrs
        self.assertEqual(local_chrs('plain text', 'Subject', 'Bob'), 'CP437 2')
        self.assertEqual(local_chrs('plain', 'Café'), 'UTF-8 4')
        self.assertEqual(local_chrs('─── line'), 'UTF-8 4')

    def test_header_field_is_cut_on_a_character_boundary(self):
        from anetbbs.features.wire_encoding import encode_field
        raw = encode_field('aé', 'UTF-8 4', 2)
        self.assertEqual(raw, b'a')
        self.assertEqual(encode_field('Café', 'UTF-8 4', 35), 'Café'.encode())
        self.assertEqual(encode_field('Café', 'CP437 2', 35), b'Caf\xe9')

    def test_qwk_encoding_of_a_utf8_message_is_real_cp437(self):
        from anetbbs.features.wire_encoding import encode_body_cp437
        self.assertEqual(encode_body_cp437('é─', 'UTF-8 4'), b'\x82\xc4')
        # Raw UTF-8 bytes stored one per character decode the same way.
        stored_bytes = 'é─'.encode('utf-8').decode('latin-1')
        self.assertEqual(encode_body_cp437(stored_bytes, 'UTF-8 4'), b'\x82\xc4')
        # CP437 messages keep the byte-for-byte convention.
        self.assertEqual(encode_body_cp437('\xc4', 'CP437 2'), b'\xc4')


class DisplayTests(unittest.TestCase):
    def test_web_shows_stored_utf8_text(self):
        from anetbbs.web.render_msg import _decode_charset
        self.assertEqual(_decode_charset(TEXT, 'UTF-8 4'), TEXT)
        self.assertEqual(_decode_charset('café', 'UTF-8 4'), 'café')
        stored_bytes = TEXT.encode('utf-8').decode('latin-1')
        self.assertEqual(_decode_charset(stored_bytes, 'UTF-8 4'), TEXT)
        # CP437 bytes still decode as before.
        self.assertEqual(_decode_charset('\xc4\x82', 'CP437 2'), '─é')

    def test_terminal_reader_follows_the_label(self):
        from anetbbs.features.anedit import render_message_body_lines
        utf8 = ''.join(render_message_body_lines(TEXT, chrs='UTF-8 4'))
        self.assertIn('Café', utf8)
        self.assertIn('niño', utf8)
        pm = ''.join(render_message_body_lines('Conexión', chrs='LATIN-1'))
        self.assertIn('Conexión', pm)
        cp437 = ''.join(render_message_body_lines('\xc4\xc4', chrs='CP437 2'))
        self.assertIn('──', cp437)


class WireTests(unittest.TestCase):
    def test_local_message_reaches_the_far_side_intact(self):
        from anetbbs.echomail.binkp import _build_ftn_packet, _parse_ftn_packet
        from anetbbs.web.render_msg import _decode_charset
        from anetbbs.features.wire_encoding import local_chrs
        msg = _Msg(TEXT, local_chrs(TEXT, 'Café', 'José'))
        pkt = _build_ftn_packet([msg], '1:2/4', '1:2/3')
        self.assertIn(TEXT.encode('utf-8'), pkt)
        self.assertIn(b'\x00Jos\xc3\xa9\x00', pkt)
        parsed = _parse_ftn_packet(pkt)[0]
        self.assertTrue(parsed['chrs'].upper().startswith('UTF-8'))
        self.assertEqual(_decode_charset(parsed['body'], parsed['chrs']).strip(),
                         TEXT)


class WebComposeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp_db = str(Path(__file__).resolve().parent / '.local_echomail_charset_test.db')
        if os.path.exists(cls._tmp_db):
            os.remove(cls._tmp_db)
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls._tmp_db}'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User, EchomailNetwork, EchoArea
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        with cls.app.app_context():
            db.create_all()
            user = User(username='charsetposter', email='cp@example.com',
                        password_hash='x', access_level=100)
            db.session.add(user)
            net = EchomailNetwork(name='CharsetNet', network_type='qwk')
            db.session.add(net)
            db.session.flush()
            area = EchoArea(network_id=net.id, tag='CHARSET_TEST', name='Charset',
                            is_active=True, is_subscribed=True, min_access_level=10)
            db.session.add(area)
            db.session.commit()
            cls.user_id, cls.area_id, cls.net_id = user.id, area.id, net.id

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        for suffix in ('', '-wal', '-shm'):
            path = cls._tmp_db + suffix
            try:
                if os.path.exists(path):
                    os.remove(path)
            except PermissionError:
                if os.name != 'nt':
                    raise

    def _client(self):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(self.user_id)
            sess['_fresh'] = True
        return client

    def _post(self, subject, body):
        resp = self._client().post(f'/echomail/{self.area_id}/compose', data={
            'area_id': str(self.area_id), 'to_name': 'All',
            'subject': subject, 'body': body}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        from anetbbs.models import EchomailMessage
        with self.app.app_context():
            return EchomailMessage.query.filter_by(subject=subject).first()

    def test_accented_post_is_labelled_utf8_and_reads_back(self):
        msg = self._post('Accents', TEXT)
        self.assertEqual(msg.chrs, 'UTF-8 4')
        page = self._client().get(f'/echomail/{self.area_id}/{msg.id}').get_data(as_text=True)
        self.assertIn('Café', page)
        self.assertNotIn('CafΘ', page)

    def test_plain_ascii_post_stays_cp437(self):
        msg = self._post('Plain', 'just ascii')
        self.assertEqual(msg.chrs, 'CP437 2')

    def test_reply_quotes_a_cp437_message_as_it_reads(self):
        from anetbbs.models import db, EchomailMessage
        with self.app.app_context():
            orig = EchomailMessage(area_id=self.area_id, network_id=self.net_id,
                                   from_name='Far', to_name='All',
                                   subject='Box', body='\xc4\xc4\xc4 line',
                                   chrs='CP437 2', direction='inbound')
            db.session.add(orig)
            db.session.commit()
            oid = orig.id
        page = self._client().get(
            f'/echomail/{self.area_id}/reply/{oid}').get_data(as_text=True)
        self.assertIn('&gt; ─── line', page)


if __name__ == '__main__':
    unittest.main()
