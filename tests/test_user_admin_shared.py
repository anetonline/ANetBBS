"""anetbbs/core/user_admin.py: the user-administration rules the web admin,
anetbbs-cfg's Users & Security section and the anetbbs-admin command
share. Each test pins one web-admin rule, plus the command line's own
guard against leaving the board without an active admin."""
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class UserAdminTests(unittest.TestCase):
    def setUp(self):
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User
        self.app = create_app("testing")
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.db = db
        db.create_all()
        # Only our accounts are admins, so the last-admin rule is testable.
        for u in User.query.filter(User.is_admin.is_(True)).all():
            if not u.username.startswith("zzua"):
                u.is_admin = False
        db.session.commit()

        def mk(name, admin=False, active=True, verified=True):
            u = User.query.filter_by(username=name).first()
            if u is None:
                u = User(username=name, email=f"{name}@example.com")
                u.set_password("x")
                db.session.add(u)
            u.is_admin, u.is_active, u.is_verified, u.is_locked = admin, active, verified, False
            db.session.commit()
            return u
        self.mk = mk
        self.admin = mk("zzuaadmin", admin=True)
        self.caller = mk("zzuacaller")

    def tearDown(self):
        self.db.session.rollback()
        self.db.session.remove()
        self.ctx.pop()

    def test_find_user_by_name_or_id(self):
        from anetbbs.core import user_admin as ua
        self.assertIs(ua.find_user("ZZUACALLER"), self.caller)
        self.assertIs(ua.find_user(str(self.caller.id)), self.caller)
        with self.assertRaises(ua.UserAdminError):
            ua.find_user("zzua-nobody")

    def test_create_user_rules(self):
        from anetbbs.core import user_admin as ua
        u, pw = ua.create_user("zzuanew", "zzuanew@example.com")
        self.assertTrue(u.check_password(pw))           # random one returned
        self.assertTrue(u.auth_version)                 # revocable sessions
        for args in [("ZZUANEW", "other@example.com"),  # name taken (any case)
                     ("zzuanew2", "zzuanew@example.com"),  # email taken
                     ("zz", "a@example.com"),            # too short
                     ("zzuanew3", "not-an-email"),
                     ("zzuanew4", "b@example.com", "short")]:
            with self.assertRaises(ua.UserAdminError, msg=args):
                ua.create_user(*args)

    def test_last_active_admin_is_kept(self):
        from anetbbs.core import user_admin as ua
        for change in ({"is_admin": False}, {"is_active": False}, {"is_locked": True}):
            with self.assertRaises(ua.LastAdminError, msg=change):
                ua.set_status(self.admin, **change)
        with self.assertRaises(ua.LastAdminError):
            ua.delete_user(self.admin)
        second = self.mk("zzuaadmin2", admin=True)
        ua.set_status(self.admin, is_admin=False)       # fine: another admin remains
        self.assertFalse(self.admin.is_admin)
        with self.assertRaises(ua.LastAdminError):
            ua.set_status(second, is_active=False)
        with self.assertRaises(ua.UserAdminError):
            ua.set_status(second, bogus=True)

    def test_cfg_users_form_keeps_the_last_admin(self):
        """The terminal tool's existing Users form used to set any flag."""
        from anetbbs.cfg.sections import users
        from anetbbs.core import user_admin as ua
        with self.assertRaises(ua.LastAdminError):
            users.update_user(self.admin, {"is_admin": False})
        self.db.session.refresh(self.admin)
        self.assertTrue(self.admin.is_admin)

    def test_identity_change_cancels_emailed_links(self):
        from anetbbs.core import user_admin as ua
        from anetbbs.models import PasswordResetToken
        t = PasswordResetToken(user_id=self.caller.id, token="zzua-" + "b" * 40,
                               expires_at=datetime.utcnow() + timedelta(hours=1))
        self.db.session.add(t)
        self.db.session.commit()
        ua.set_identity(self.caller, email="zzuamoved@example.com")
        self.assertEqual(self.caller.email, "zzuamoved@example.com")
        self.db.session.refresh(t)
        self.assertIsNotNone(t.used_at)                  # link sent to the old address voided
        with self.assertRaises(ua.UserAdminError):
            ua.set_identity(self.caller, username=self.admin.username.upper())

    def test_delete_safe_and_purge(self):
        from anetbbs.core import user_admin as ua
        from anetbbs.models import User, UserNote
        gone = self.mk("zzuagone")
        self.assertEqual(ua.delete_user(gone), 0)
        self.assertIsNone(User.query.filter_by(username="zzuagone").first())

        busy = self.mk("zzuabusy")
        ua.add_note(busy, "watch this one", self.admin)
        with self.assertRaises(ua.UserAdminError):
            ua.delete_user(busy, purge=True, confirm_username="zzuaBUSY")
        n = ua.delete_user(busy, purge=True, confirm_username="zzuabusy")
        self.assertGreaterEqual(n, 1)
        self.assertIsNone(User.query.filter_by(username="zzuabusy").first())
        self.assertEqual(UserNote.query.filter_by(note="watch this one").count(), 0)

    def test_web_admin_still_uses_the_same_delete(self):
        from anetbbs.core import user_admin as ua
        from anetbbs.web import admin
        self.assertIs(admin._try_delete_user, ua.try_delete_user)
        self.assertIs(admin._purge_user_and_related_rows, ua.purge_user_and_related_rows)

    def test_access_flags_and_time_budget(self):
        from anetbbs.core import user_admin as ua
        self.assertEqual(ua.get_access_flags(self.caller), dict.fromkeys(ua.ACCESS_FLAGS, False))
        ua.set_access_flags(self.caller, {"no_mrc": True})
        self.assertTrue(ua.get_access_flags(self.caller)["no_mrc"])
        with self.assertRaises(ua.UserAdminError):
            ua.set_access_flags(self.caller, {"no_everything": True})
        ua.set_time_budget(self.caller, 30, 120, 5)
        self.assertEqual(ua.get_time_budget(self.caller),
                         {"time_limit_min": 30, "daily_limit_min": 120, "bank_minutes": 5})
        with self.assertRaises(ua.UserAdminError):
            ua.set_time_budget(self.caller, "lots")

    def test_notes_and_custom_values(self):
        from anetbbs.core import user_admin as ua
        from anetbbs.models import UserField
        n = ua.add_note(self.caller, "x" * 2100, self.admin)
        self.assertEqual(len(n.note), 2000)
        other = self.mk("zzuaother")
        with self.assertRaises(ua.UserAdminError):
            ua.delete_note(other, n)
        ua.delete_note(self.caller, n)
        with self.assertRaises(ua.UserAdminError):
            ua.add_note(self.caller, "  ")

        f = UserField.query.filter_by(name="zzua_city").first() or ua.save_custom_field(
            {"name": "ZZUA City", "label": "City", "field_type": "text"})
        self.assertEqual(f.name, "zzua_city")            # slugified like the web
        ua.set_custom_value(self.caller, f, "Springfield")
        self.assertIn((f, "Springfield"), ua.get_custom_values(self.caller))
        ua.set_custom_value(self.caller, f, "")            # blank removes it
        self.assertIn((f, ""), ua.get_custom_values(self.caller))

    def test_custom_field_rules(self):
        from anetbbs.core import user_admin as ua
        f = ua.save_custom_field({"name": "zzua_color", "label": "Colour", "field_type": "select",
                                  "choices": "red, green\nblue", "sort_order": "3"})
        self.assertEqual(ua.field_choices_text(f), "red, green, blue")
        self.assertEqual(f.sort_order, 3)
        with self.assertRaises(ua.UserAdminError):
            ua.save_custom_field({"name": "zzua_color", "label": "Again", "field_type": "text"})
        ua.save_custom_field({"label": "Colour", "field_type": "text", "choices": "a"}, f)
        self.assertIsNone(f.choices)                     # choices only for select
        name = ua.builtin_fields()[0][0]
        on = ua.builtin_fields()[0][2]
        ua.toggle_builtin_field(name)
        self.assertEqual(ua.builtin_fields()[0][2], not on)
        ua.toggle_builtin_field(name)
        with self.assertRaises(ua.UserAdminError):
            ua.toggle_builtin_field("nonsense")

    def test_pending_approval_sends_welcome_pm(self):
        from anetbbs.core import user_admin as ua
        from anetbbs.models import PrivateMessage
        newbie = self.mk("zzuanewbie", verified=False)
        self.assertIn(newbie, ua.pending_users())
        ua.approve_user(newbie, self.admin)
        self.assertTrue(newbie.is_verified)
        self.assertEqual(PrivateMessage.query.filter_by(recipient_id=newbie.id).count(), 1)
        late = self.mk("zzualate", verified=False)
        ua.reject_user(late)
        self.assertFalse(late.is_active)

    def test_inactive_users_and_message(self):
        from anetbbs.core import user_admin as ua
        from anetbbs.models import PrivateMessage
        self.caller.last_login = datetime.utcnow() - timedelta(days=200)
        self.admin.last_login = None
        self.db.session.commit()
        rows = ua.inactive_users(90)
        self.assertIn(self.caller, rows)
        self.assertNotIn(self.admin, rows)               # admins never listed
        with self.assertRaises(ua.UserAdminError):
            ua.message_users([self.caller], "hi", " ", self.admin)
        self.assertEqual(ua.message_users([self.caller], "", "Come back", self.admin), 1)
        pm = PrivateMessage.query.filter_by(recipient_id=self.caller.id).first()
        self.assertEqual(pm.subject, "We miss you!")

    def test_whitelist_and_questions(self):
        from anetbbs.core import user_admin as ua
        ua.add_whitelist("198.51.100.0/24", "office", self.admin)
        with self.assertRaises(ua.UserAdminError):
            ua.add_whitelist("198.51.100.0/24")
        with self.assertRaises(ua.UserAdminError):
            ua.add_whitelist("not-an-ip")
        q = ua.add_newuser_question("y" * 300, is_required=True, sort_order="2")
        self.assertEqual(len(q.prompt), 280)
        self.assertTrue(q.is_active)
        with self.assertRaises(ua.UserAdminError):
            ua.add_newuser_question("")

    def test_kick_only_web_sessions(self):
        from anetbbs.core import user_admin as ua
        from anetbbs.models import UserSession, UserActivity
        web = UserSession(user_id=self.caller.id, page="/messages",
                          last_seen=datetime.utcnow())
        term = UserSession(user_id=self.caller.id, page="[telnet]Main Menu",
                           last_seen=datetime.utcnow())
        self.db.session.add_all([web, term])
        self.db.session.commit()
        online = dict((r.id, p) for r, p in ua.online_sessions())
        self.assertEqual(online[web.id], "web")
        self.assertNotEqual(online[term.id], "web")
        with self.assertRaises(ua.UserAdminError):
            ua.kick_web_session(term)
        ua.kick_web_session(web, "", self.admin)
        self.assertTrue(web.kick_requested)
        self.assertEqual(web.kick_reason, "Disconnected by sysop")
        self.assertEqual(UserActivity.query.filter_by(activity_type="kick_web_session",
                                                      user_id=self.admin.id).count() >= 1, True)

    def test_reset_tokens(self):
        from anetbbs.core import user_admin as ua
        from anetbbs.models import PasswordResetToken
        self.caller.ensure_auth_version()
        t = PasswordResetToken(user_id=self.caller.id, token="zzua-" + "a" * 40,
                               auth_version=self.caller.auth_version,
                               expires_at=datetime.utcnow() + timedelta(hours=1))
        self.db.session.add(t)
        self.db.session.commit()
        self.assertIn(t, ua.pending_reset_tokens())
        ua.revoke_reset_token(t)
        self.assertNotIn(t, ua.pending_reset_tokens())

    def test_users_menu_lists_every_screen(self):
        from anetbbs.cfg.sections import users
        keys = [k for k, _l, _f in users.SCREENS]
        for k in ("users", "pending", "inactive", "sessions", "activity", "whitelist",
                  "customfields", "builtinfields", "nuquestions", "resetlinks"):
            self.assertIn(k, keys)


if __name__ == "__main__":
    unittest.main()
