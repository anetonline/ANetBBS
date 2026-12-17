"""anetbbs/core/site_admin.py: the site rules the web admin and anetbbs-cfg
share (themes, webhooks, RSS, social queue, BBS directory, registry,
dial-out, connection test)."""
import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class SiteAdminTests(unittest.TestCase):
    def setUp(self):
        from anetbbs.web_app import create_app
        from anetbbs.models import db
        self.app = create_app("testing")
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.db = db
        db.create_all()

    def tearDown(self):
        self.db.session.rollback()
        self.db.session.remove()
        self.ctx.pop()

    def test_themes(self):
        from anetbbs.core import site_admin as sa
        from anetbbs.models import Theme, User
        base = {"name": "zzsa-a", "display_name": "A", "css_variables": '{"--bg": "#000"}',
                "is_active": True}
        a = sa.save_theme(None, dict(base, is_default=True))
        b = sa.save_theme(None, dict(base, name="zzsa-b", is_default=True))
        self.db.session.refresh(a)
        self.assertEqual((a.is_default, b.is_default), (False, True))
        self.assertEqual(Theme.query.filter_by(is_default=True).count(), 1)
        for bad in ({"css_variables": "{nope"}, {"name": ""}, {"name": "zzsa-b"},
                    {"display_name": "x" * 101}):
            with self.assertRaises(sa.SiteAdminError, msg=bad):
                sa.save_theme(a, dict(base, **bad))
        self.db.session.rollback()
        with self.assertRaises(sa.SiteAdminError):
            sa.delete_theme(b)
        u = User.query.filter_by(username="zzsa_user").first()
        if u is None:
            u = User(username="zzsa_user", email="zzsa@example.invalid")
            u.set_password("x" * 12)
            self.db.session.add(u)
        u.theme_id = a.id
        self.db.session.commit()
        sa.delete_theme(a)
        self.db.session.refresh(u)
        self.assertIsNone(u.theme_id)

    def test_webhooks_feeds_dialout_peers(self):
        from anetbbs.core import site_admin as sa
        h = sa.save_webhook(None, {"name": "ZZ hook", "url": "https://example.invalid/h",
                                   "event": "shout", "board_id": 5})
        self.assertEqual((h.method, h.board_id, h.is_active), ("POST", None, True))
        h = sa.save_webhook(h, {"name": "ZZ hook", "url": "https://example.invalid/h",
                                "event": "post", "board_id": None})
        self.assertIsNone(h.board_id)
        for bad in ({"url": "ftp://x"}, {"event": "nope"}, {"name": ""}):
            with self.assertRaises(sa.SiteAdminError, msg=bad):
                sa.save_webhook(None, dict({"name": "n", "url": "https://x.invalid", "event": "shout"}, **bad))

        f = sa.save_feed(None, {"name": "ZZ feed", "url": "https://example.invalid/zz.xml"})
        self.assertEqual((f.category, f.min_access_level, f.is_active), ("general", 0, True))
        for url in ("webcal://example.invalid/x", "https://", "example.invalid/x"):
            with self.assertRaises(sa.SiteAdminError):
                sa.save_feed(None, {"name": "n", "url": url})
        with self.assertRaises(sa.SiteAdminError):
            sa.save_feed(None, {"name": "dup", "url": "https://example.invalid/zz.xml"})

        d = sa.save_dialout(None, {"name": "ZZ BBS", "hostname": "bbs.example.invalid"})
        self.assertEqual((d.port, d.protocol, d.sort_order), (23, "telnet", 100))
        for bad in ({"protocol": "gopher"}, {"port": 70000}, {"hostname": ""}):
            with self.assertRaises(sa.SiteAdminError, msg=bad):
                sa.save_dialout(None, dict({"name": "n", "hostname": "h"}, **bad))

        with self.assertRaises(sa.SiteAdminError):
            sa.save_peer(None, {"name": "", "hostname": "h"})
        p = sa.save_peer(None, {"name": "ZZ Peer", "hostname": "peer.example.invalid",
                                "telnet_port": "2323", "web_url": " "})
        self.assertEqual((p.is_approved, p.telnet_port, p.web_url), (True, 2323, None))

    def test_registry(self):
        from anetbbs.core import site_admin as sa
        from anetbbs.models import RegistryEntry
        e = RegistryEntry.query.filter_by(host="zzsa.example.invalid").first()
        if e is None:
            e = RegistryEntry(host="zzsa.example.invalid", name="ZZ", contact_email="z@example.invalid",
                              registration_token="t" * 32, rekey_token="r" * 32, is_verified=False)
            self.db.session.add(e)
            self.db.session.commit()
        with self.assertRaises(sa.SiteAdminError):
            sa.approve_registry_entry(e)
        e.is_verified = True
        sa.approve_registry_entry(e)
        self.assertTrue(e.is_listed and e.is_approved)
        sa.reject_registry_entry(e)
        self.assertFalse(e.is_listed or e.is_approved)
        with self.assertRaises(sa.SiteAdminError):
            sa.edit_registry_entry(e, {"msp_port": "x"})
        sa.edit_registry_entry(e, {"name": "New", "msp_port": "18", "systat_port": "11"})
        self.assertEqual((e.name, e.msp_port, e.software), ("New", 18, "ANetBBS"))
        with mock.patch("anetbbs.web.peer_health._systat_probe", return_value=(False, 3.0, "refused")):
            sa.probe_registry_entry(e)
            sa.probe_registry_entry(e)
        self.assertEqual((e.last_probe_ok, e.consecutive_probe_failures), (False, 2))

    def test_social_queue(self):
        from anetbbs.core import site_admin as sa
        with self.assertRaises(sa.SiteAdminError):
            sa.queue_social_post("  ")
        post = sa.queue_social_post("ZZ hello world")
        self.assertIn(post.id, [p.id for p in sa.social_queue()])
        sa.set_social_text(post, "ZZ edited")
        with self.assertRaises(sa.SiteAdminError):
            sa.publish_social_post(post, {})          # nothing configured
        cfg = {"MASTODON_INSTANCE_URL": "https://m.example.invalid", "MASTODON_ACCESS_TOKEN": "t"}
        with mock.patch("anetbbs.features.social_mastodon.post", return_value=(True, "https://m/1")):
            ok, results = sa.publish_social_post(post, cfg)
        self.assertEqual((ok, results, post.status), (True, {"mastodon": "https://m/1"}, "posted"))
        with self.assertRaises(sa.SiteAdminError):
            sa.set_social_text(post, "again")
        with self.assertRaises(sa.SiteAdminError):
            sa.image_to_png(b"not an image")

    def test_connection_test(self):
        from anetbbs.core import site_admin as sa
        self.assertEqual(len(sa.parse_probe_ports("")), len(sa.DEFAULT_PROBES))
        self.assertEqual(sa.parse_probe_ports("Telnet:23, 22,bad,IRC:x"),
                         [("Telnet", 23, None), ("TCP", 22, None)])
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        dead = closed.getsockname()[1]
        closed.close()
        try:
            r = sa.connection_test("127.0.0.1", [("Open", port, None), ("Closed", dead, None)], timeout=2)
        finally:
            srv.close()
        self.assertEqual([x["ok"] for x in r], [True, False])
        self.assertIsNotNone(r[0]["ms"])


if __name__ == "__main__":
    unittest.main()
