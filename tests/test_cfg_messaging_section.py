"""anetbbs-cfg Messaging & Announcements section (anetbbs/cfg/sections/
messaging.py): the same rules as the web admin's Taglines, MOTD, IRC
Presets, Chat Bans, Newsletter and Broadcast pages, tested on the plain
functions the screens and the anetbbs-admin command share."""
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class MessagingSectionTests(unittest.TestCase):
    def setUp(self):
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User
        self.app = create_app("testing")
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.db = db
        db.create_all()

        def mk(name, admin=False, active=True, verified=True):
            u = User.query.filter_by(username=name).first()
            if u is None:
                u = User(username=name, email=f"{name}@example.com")
                u.set_password("x")
                db.session.add(u)
            u.is_admin, u.is_active, u.is_verified = admin, active, verified
            db.session.commit()
            return u
        self.mk = mk
        self.admin = mk("zzmsgadmin", admin=True)
        self.caller = mk("zzmsgcaller")

    def tearDown(self):
        self.db.session.rollback()
        self.db.session.remove()
        self.ctx.pop()

    def test_taglines_and_motd(self):
        from anetbbs.cfg.sections import messaging as m
        with self.assertRaises(m.OpError):
            m.add_tagline("   ")
        t = m.add_tagline("x" * 250)
        self.assertEqual(len(t.text), 200)            # trimmed like the web
        m.toggle_active(t)
        self.assertFalse(t.is_active)
        m.delete_row(t)
        mo = m.add_motd("Line one\nLine two", weight=0)
        self.assertEqual(mo.weight, 1)                 # 0 -> default 1, as on the web
        self.assertIn(mo.id, [x.id for x in m.list_motds()])
        with self.assertRaises(m.OpError):
            m.add_motd("")

    def test_irc_preset_rules(self):
        from anetbbs.cfg.sections import messaging as m
        with self.assertRaises(m.OpError):
            m.save_irc_preset(dict(m.IRC_DEFAULTS, name="x", server=""))
        p = m.save_irc_preset(dict(m.IRC_DEFAULTS, name=" ZZ Net ", server="irc.example", port=0,
                                   default_nick="  ", channels=" #a,#b "))
        self.assertEqual((p.name, p.port, p.default_nick, p.channels), ("ZZ Net", 6667, None, "#a,#b"))
        m.save_irc_preset(dict(m.irc_values(p), port=6697, use_ssl=True), p)
        self.assertEqual((p.port, p.use_ssl), (6697, True))
        m.delete_row(p)

    def test_acting_admin(self):
        from anetbbs.cfg.sections import messaging as m
        self.assertTrue(m.acting_admin().is_admin)
        self.assertEqual(m.acting_admin("ZZMSGADMIN").id, self.admin.id)
        with self.assertRaises(m.OpError):
            m.acting_admin("zzmsgcaller")             # not an admin

    def test_chat_bans_expire_on_listing(self):
        from anetbbs.cfg.sections import messaging as m
        from anetbbs.models import ChatBan
        perm = m.add_chat_ban("zzmsgcaller", room=" lobby ", reason="spam", hours=0, issued_by="zzmsgadmin")
        self.assertEqual((perm.room, perm.expires_at, perm.issued_by_id), ("lobby", None, self.admin.id))
        timed = m.add_chat_ban(self.caller.id, hours=2)
        self.assertGreater(timed.expires_at, datetime.utcnow() + timedelta(minutes=110))
        old = ChatBan(user_id=self.caller.id, issued_by_id=self.admin.id,
                      expires_at=datetime.utcnow() - timedelta(minutes=1))
        self.db.session.add(old)
        self.db.session.commit()
        old_id = old.id
        ids = [b.id for b in m.list_chat_bans()]
        self.assertIn(perm.id, ids)
        self.assertNotIn(old_id, ids)
        with self.assertRaises(m.OpError):
            m.add_chat_ban("no-such-user-zz")
        with self.assertRaises(m.OpError):
            m.add_chat_ban("zzmsgcaller", hours=-1)
        m.delete_row(perm)
        m.delete_row(timed)

    def test_newsletter_goes_to_active_verified_users_as_pms(self):
        from anetbbs.cfg.sections import messaging as m
        from anetbbs.models import PrivateMessage
        inactive = self.mk("zzmsginactive", active=False)
        unverified = self.mk("zzmsgunverified", verified=False)
        with self.assertRaises(m.OpError):
            m.send_newsletter("subj", "   ")
        expected = {u.id for u in m.newsletter_recipients()}
        self.assertIn(self.caller.id, expected)
        self.assertNotIn(inactive.id, expected)
        self.assertNotIn(unverified.id, expected)
        n = m.send_newsletter("ZZ News", "Hello\nworld")
        self.assertEqual(n, len(expected))
        got = PrivateMessage.query.filter_by(subject="[Newsletter] ZZ News").all()
        self.assertEqual({p.recipient_id for p in got}, expected)
        self.assertTrue(all(p.sender_id == m.acting_admin().id for p in got))
        nl = m.list_newsletters()[0]
        self.assertEqual((nl.subject, nl.recipients_count), ("ZZ News", n))
        self.assertIsNotNone(nl.sent_at)

    def test_broadcast(self):
        from anetbbs.cfg.sections import messaging as m
        with self.assertRaises(m.OpError):
            m.send_broadcast("  ")
        with self.assertRaises(m.OpError):
            m.send_broadcast("x", minutes=-5)
        b = m.send_broadcast("Rebooting at noon", minutes=30, sender="zzmsgadmin")
        self.assertEqual(b.sender_id, self.admin.id)
        self.assertGreater(b.expires_at, datetime.utcnow() + timedelta(minutes=25))
        self.assertIsNone(m.send_broadcast("Forever").expires_at)
        self.assertEqual(m.list_broadcasts()[0].text, "Forever")

    def test_section_is_on_the_main_menu(self):
        from anetbbs.cfg import app
        from anetbbs.cfg.sections import messaging
        self.assertIn(("messaging", "Messaging & Announcements", messaging.run), app.SECTIONS)


class TextBlockTests(unittest.TestCase):
    def test_normalize_block(self):
        from anetbbs.cfg.ui import normalize_block
        self.assertEqual(normalize_block("Hello   \nworld  \n   \n  \n"), "Hello\nworld")
        self.assertEqual(normalize_block(""), "")


if __name__ == "__main__":
    unittest.main()
