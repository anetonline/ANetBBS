"""The shared localized pool on PM, FTN mail, echo and QWK mail forms.

Synthetic normal accounts, SQLite and real CSRF/login/language forms only.
Testing mode starts no listeners or pollers. The echo tosser is stubbed at
the distribution boundary; composition, permissions and persistence are real.
"""
import unittest
from unittest.mock import patch

from tests.test_taglines_i18n import _Forms


class TaglineMailSurfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Reuse the isolated DATA_DIR/engine fixture without inheriting and
        # running its board tests a second time in this module.
        from tests.test_taglines_i18n import TaglineLocalizationTests
        cls._fixture = TaglineLocalizationTests
        cls._fixture.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        cls._fixture.tearDownClass.__func__(cls)

    def setUp(self):
        self._fixture.setUp(self)
        from anetbbs.models import db, User, UserAka, EchomailNetwork, EchoArea
        with self.app.app_context():
            recipient = User(username='normal_recipient', email='recipient@example.invalid',
                             is_admin=False, is_active=True, is_locked=False,
                             is_verified=True, access_level=10, language='en')
            recipient.set_password('Synthetic-recipient-password')
            ftn = EchomailNetwork(name='Synthetic FTN', network_type='binkp',
                                  our_address='1:123/1', hub_address='1:123/2',
                                  is_active=True, require_real_name_netmail=False)
            qwk = EchomailNetwork(name='Synthetic QWK', network_type='qwk',
                                  is_active=True, require_real_name_netmail=False)
            db.session.add_all([recipient, ftn, qwk])
            db.session.flush()
            area = EchoArea(network_id=ftn.id, tag='SYNTHETIC.TEST',
                            name='Synthetic normal echo', is_active=True,
                            is_subscribed=True, is_sysop_only=False,
                            min_access_level=10, require_real_name=False)
            aka = UserAka(user_id=self.user_id, address='1:123/1.1',
                          domain='fidonet', is_primary=True)
            db.session.add_all([area, aka])
            db.session.commit()
            self.area_id, self.ftn_id, self.qwk_id = area.id, ftn.id, qwk.id
        self._login()

    def tearDown(self):
        self._fixture.tearDown(self)

    def _html(self, path):
        return self._fixture._html(self, path)

    def _token(self, path, action):
        return self._fixture._token(self, path, action)

    def _login(self):
        return self._fixture._login(self)

    def _language(self, language):
        return self._fixture._language(self, language)

    def _surfaces(self):
        return (
            ('pm', '/messages/compose'),
            ('ftn', '/netmail/compose'),
            ('echo', f'/echomail/{self.area_id}/compose'),
            ('qwk', '/echomail/netmail/compose'),
        )

    def _fields(self, surface, subject, tagline_id):
        fields = {'subject': subject, 'tagline_id': str(tagline_id)}
        if surface == 'pm':
            fields.update(recipient='normal_recipient', content='Synthetic message body.')
        else:
            fields.update(body='Synthetic message body.', to_name='Synthetic recipient')
        if surface == 'ftn':
            # A normal user owns this AKA. No crash/immediate delivery.
            fields.update(to_address='1:123/2', from_aka='1:123/1.1')
        elif surface == 'echo':
            fields.update(area_id=str(self.area_id))
        elif surface == 'qwk':
            fields.update(network_id=str(self.qwk_id), to_address='')
        return fields

    def _stored_message(self, surface, subject):
        from anetbbs.models import PrivateMessage, NetmailMessage, EchomailMessage
        model = {'pm': PrivateMessage, 'ftn': NetmailMessage,
                 'echo': EchomailMessage, 'qwk': EchomailMessage}[surface]
        result = model.query.filter_by(subject=subject).one()
        self.assertEqual(result.sender_id if surface == 'pm' else result.from_user_id,
                         self.user_id)
        if surface == 'ftn':
            self.assertEqual(result.status, 'queued')
            self.assertFalse(result.is_crash)
        elif surface == 'echo':
            self.assertEqual(result.direction, 'outbound')
            self.assertEqual(result.area_id, self.area_id)
        elif surface == 'qwk':
            self.assertEqual(result.direction, 'netmail')
            self.assertEqual(result.network_id, self.qwk_id)
        return result

    def test_selectors_show_spanish_english_and_unchanged_custom_text(self):
        for language in ('es', 'en'):
            self._language(language)
            for surface, path in self._surfaces():
                with self.subTest(language=language, surface=surface):
                    page = _Forms(self._html(path))
                    choices = dict(page.options['tagline_id'])
                    self.assertEqual(choices[str(self.stock_id)],
                                     self.spanish if language == 'es' else self.stock)
                    self.assertEqual(choices[str(self.custom_id)], self.custom)
                    self.assertIn('', choices)
                    self.assertNotIn(str(self.disabled_id), choices)
                    self.assertTrue(page.forms[None].get('csrf_token'))

    def test_composers_store_selected_language_custom_or_no_pool_tagline(self):
        from anetbbs.models import db, Tagline
        for language in ('es', 'en'):
            self._language(language)
            cases = ((self.stock_id, self.spanish if language == 'es' else self.stock),
                     (self.custom_id, self.custom), ('', None))
            for surface, path in self._surfaces():
                for index, (tagline_id, selected_text) in enumerate(cases):
                    with self.subTest(language=language, surface=surface,
                                      selection=index):
                        subject = f'Synthetic {surface} {language} {index}'
                        fields = self._fields(surface, subject, tagline_id)
                        fields['csrf_token'] = self._token(path, None)
                        with patch('anetbbs.echomail.tosser.toss_message') as distribute:
                            response = self.client.post(path, data=fields)
                            self.assertEqual(response.status_code, 302,
                                             response.get_data(as_text=True)[:500])
                            response.close()
                            with self.app.app_context():
                                msg = self._stored_message(surface, subject)
                                expected = 'Synthetic message body.'
                                if selected_text is not None:
                                    expected += '\n\n-- \n' + selected_text + '\n'
                                self.assertEqual(msg.body, expected)
                                if surface == 'echo':
                                    distribute.assert_called_once_with(msg.id)
                                else:
                                    distribute.assert_not_called()
                                self.assertEqual(db.session.get(Tagline, self.stock_id).text,
                                                 self.stock)
                                self.assertEqual(db.session.get(Tagline, self.custom_id).text,
                                                 self.custom)

    def test_each_composer_rejects_missing_csrf_without_persisting(self):
        from anetbbs.models import db, PrivateMessage, NetmailMessage, EchomailMessage
        for surface, path in self._surfaces():
            with self.subTest(surface=surface):
                subject = f'Synthetic missing csrf {surface}'
                with patch('anetbbs.echomail.tosser.toss_message') as distribute:
                    response = self.client.post(path, data=self._fields(
                        surface, subject, self.stock_id))
                    self.assertEqual(response.status_code, 400)
                    response.close()
                    distribute.assert_not_called()
                with self.app.app_context():
                    for model in (PrivateMessage, NetmailMessage, EchomailMessage):
                        self.assertEqual(model.query.filter_by(subject=subject).count(), 0)
                    db.session.remove()


if __name__ == '__main__':
    unittest.main()
