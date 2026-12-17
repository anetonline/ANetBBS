"""anetbbs/core/echomail_ops.py: the echomail admin rules the web admin and
anetbbs-cfg share, plus anetbbs-cfg's network form checks and area
matching."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class EchomailOpsTests(unittest.TestCase):
    def setUp(self):
        from anetbbs.web_app import create_app
        from anetbbs.models import db, EchomailNetwork, User
        self.app = create_app("testing")
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.db = db
        db.create_all()

        def net(name, ntype="binkp", **kw):
            n = EchomailNetwork.query.filter_by(name=name).first()
            if n is None:
                n = EchomailNetwork(name=name, network_type=ntype, is_active=True, **kw)
                db.session.add(n)
                db.session.commit()
            return n
        self.net = net
        self.binkp = net("ZZEO BinkP", our_address="21:1/999", hub_address="21:1/100",
                         binkp_password="pw")
        self.bare = net("ZZEO NoHub")
        self.qwk = net("ZZEO QWK", "qwk")

        def user(name):
            u = User.query.filter_by(username=name).first()
            if u is None:
                u = User(username=name, email=f"{name}@example.invalid")
                u.set_password("x" * 12)
                db.session.add(u)
                db.session.commit()
            return u
        self.user = user

    def tearDown(self):
        self.db.session.rollback()
        self.db.session.remove()
        self.ctx.pop()

    def _areas(self, n):
        from anetbbs.models import EchoArea
        return {a.tag: a for a in EchoArea.query.filter_by(network_id=n.id)}

    def test_import_and_bulk(self):
        from anetbbs.core import echomail_ops as eo
        text = "; comment\nZZEO_ONE  - First Area\nzzeo_two Second\n\n#x\n!!! junk\n"
        self.assertEqual(eo.import_echolist(self.binkp, text), (2, 0))
        self.assertEqual(eo.import_echolist(self.binkp, text), (0, 2))
        areas = self._areas(self.binkp)
        self.assertEqual(areas["ZZEO_ONE"].name, "First Area")
        self.assertFalse(areas["ZZEO_TWO"].is_subscribed)
        with self.assertRaises(eo.EchomailOpError):
            eo.import_echolist(self.binkp, ";only comments")
        self.assertEqual(eo.decode_backbone(b"\xb3 bar"), "│ bar")

        both = [areas["ZZEO_ONE"], areas["ZZEO_TWO"]]
        eo.bulk_update_areas(both, "set_active_subscribed")
        self.assertTrue(all(a.is_subscribed and a.is_active for a in both))
        eo.bulk_update_areas(both, "set_access_level", 50)
        self.assertEqual({a.min_access_level for a in both}, {50})
        with self.assertRaises(eo.EchomailOpError):
            eo.bulk_update_areas(both, "set_access_level")   # no level given
        with self.assertRaises(eo.EchomailOpError):
            eo.bulk_update_areas(both, "bogus")

        from anetbbs.cfg.sections import echomail as cfg
        self.assertEqual([a.tag for a in cfg.areas_matching(self.binkp, "zzeo_t*")], ["ZZEO_TWO"])
        self.assertEqual(len(cfg.areas_matching(self.binkp, "")), 2)
        eo.bulk_update_areas(cfg.areas_matching(self.binkp, "*"), "delete")
        self.assertEqual(self._areas(self.binkp), {})

    def test_qwk_quick_add(self):
        from anetbbs.core import echomail_ops as eo
        from anetbbs.models import EchoArea
        self.db.session.add(EchoArea(network_id=self.qwk.id, tag="QWK_7", name="old"))
        self.db.session.commit()
        self.assertEqual(eo.qwk_quick_add(self.qwk, "7 General\n2001,Chat\nbad line\n#c"),
                         (1, 1, 1))
        areas = self._areas(self.qwk)
        self.assertEqual(areas["7"].name, "General")     # QWK_7 renamed to 7
        self.assertNotIn("QWK_7", areas)
        with self.assertRaises(eo.EchomailOpError):
            eo.qwk_quick_add(self.binkp, "1 x")

    def test_areafix_requests(self):
        from anetbbs.core import echomail_ops as eo
        from anetbbs.models import NetmailMessage
        nm_id = eo.areafix_request(self.binkp, "zzeo_new, zzeo_b", "")
        self.assertTrue(nm_id)
        body = self.db.session.get(NetmailMessage, nm_id).body
        self.assertIn("+zzeo_new", body.lower().replace("+ZZEO_NEW".lower(), "+zzeo_new"))
        self.assertTrue(self._areas(self.binkp)["ZZEO_NEW"].is_subscribed)
        eo.areafix_request(self.binkp, [], ["zzeo_new"])
        self.assertFalse(self._areas(self.binkp)["ZZEO_NEW"].is_subscribed)

        # A network with no hub: nothing queued, nothing changed locally.
        self.assertIsNone(eo.areafix_request(self.bare, "zzeo_x"))
        self.assertNotIn("ZZEO_X", self._areas(self.bare))
        for bad in (lambda: eo.areafix_request(self.binkp, "", ""),
                    lambda: eo.areafix_request(self.qwk, "x"),
                    lambda: eo.rescan(self.bare),
                    lambda: eo.custom_areafix(self.binkp, "  "),
                    lambda: eo.custom_areafix(self.bare, "%LIST")):
            with self.assertRaises(eo.EchomailOpError):
                bad()

        n, nm = eo.subscribe_all(self.binkp)
        self.assertEqual(n, 2)
        self.assertTrue(nm)
        n, nm = eo.rescan(self.binkp)
        self.assertEqual(n, 2)
        self.assertIn("%RESCAN", self.db.session.get(NetmailMessage, nm).body)
        n, nm = eo.unsubscribe_all(self.binkp)
        self.assertEqual(n, 2)
        self.assertFalse(any(a.is_subscribed for a in self._areas(self.binkp).values()))

        msg = eo.custom_areafix(self.binkp, "%LIST\n%QUERY", "FileFix")
        self.assertEqual((msg.to_name, msg.subject, msg.status), ("FileFix", "pw", "queued"))

    def test_bad_area_and_unclaimed_netmail(self):
        from anetbbs.core import echomail_ops as eo
        from anetbbs.models import BadAreaLog, NetmailMessage
        row = BadAreaLog(network_id=self.binkp.id, tag="ZZEO_BAD")
        self.db.session.add(row)
        self.db.session.commit()
        tag, nm_id = eo.subscribe_bad_area(row)
        self.assertEqual(tag, "ZZEO_BAD")
        self.assertTrue(nm_id)
        self.assertTrue(self._areas(self.binkp)["ZZEO_BAD"].is_subscribed)
        self.assertEqual(BadAreaLog.query.filter_by(tag="ZZEO_BAD").count(), 0)

        def nm(to, frm="Someone"):
            m = NetmailMessage(network_id=self.binkp.id, from_name=frm, to_name=to,
                               from_address="21:1/5", to_address="21:1/999",
                               subject="hi", body="b", direction="inbound")
            self.db.session.add(m)
            self.db.session.commit()
            return m
        keep, robot, reply = nm("Nobody Here"), nm("AreaFix"), nm("Sysop", "AREAFIX")
        ids = {m.id for m in eo.unclaimed_netmail()}
        self.assertIn(keep.id, ids)
        self.assertFalse({robot.id, reply.id} & ids)
        eo.assign_netmail(keep, self.user("zzeo_rcpt"), "sysop (terminal)")
        self.assertNotIn(keep.id, {m.id for m in eo.unclaimed_netmail()})
        other_id = nm("Nobody Else").id
        self.assertGreaterEqual(eo.clear_unclaimed_netmail(), 1)
        self.assertIsNone(self.db.session.get(NetmailMessage, other_id))
        self.assertIsNotNone(self.db.session.get(NetmailMessage, robot.id))

    def test_ownership_review(self):
        from anetbbs.core import echomail_ops as eo
        from anetbbs.models import NetmailMessage, PrivateOwnershipReview
        m = NetmailMessage(network_id=self.binkp.id, from_name="A", to_name="B",
                           from_address="21:1/5", to_address="21:1/999",
                           subject="s", body="b", direction="inbound")
        self.db.session.add(m)
        self.db.session.commit()
        r = PrivateOwnershipReview(message_kind="netmail", message_id=m.id, party="to",
                                   reason="ambiguous")
        self.db.session.add(r)
        self.db.session.commit()
        self.assertIn(r.id, [x["review"].id for x in eo.ownership_reviews()])
        with self.assertRaises(eo.EchomailOpError):
            eo.set_message_owner("netmail", m.id, "to", "assign", "t", "no-such-user")
        with self.assertRaises(eo.EchomailOpError):
            eo.set_message_owner("bogus", m.id, "to", "clear", "t")
        u = self.user("zzeo_owner")
        self.assertEqual(eo.set_message_owner("netmail", m.id, "to", "assign", "sysop (terminal)",
                                              "ZZEO_OWNER").id, u.id)
        self.assertEqual(m.to_user_id, u.id)
        self.db.session.refresh(r)
        self.assertEqual((r.status, r.resolved_by), ("assigned", "sysop (terminal)"))

    def test_akas_and_freq(self):
        from anetbbs.core import echomail_ops as eo
        u = self.user("zzeo_aka")
        first = eo.add_aka(u, "21:1/999", "FSXNET")
        self.assertTrue(first.is_primary)
        self.assertEqual(first.domain, "fsxnet")
        second = eo.add_aka(u, "1:2/3.4")
        self.assertFalse(second.is_primary)
        for bad in ("21:1", "x", ""):
            with self.assertRaises(eo.EchomailOpError):
                eo.add_aka(u, bad)
        with self.assertRaises(eo.EchomailOpError):
            eo.add_aka(u, "21:1/999")
        eo.set_primary_aka(second)
        self.db.session.refresh(first)
        self.assertEqual((first.is_primary, eo.list_akas(u)[0].address), (False, "1:2/3.4"))

        req = eo.add_freq(" 21:1/100 ", "NODELIST.*", "", u)
        self.assertEqual((req.target_address, req.password, req.requested_by_id),
                         ("21:1/100", None, u.id))
        self.assertIn(req.id, [r.id for r in eo.list_freqs()])
        for bad in (("", "x"), ("21:1/100", ""), ("21:1/100", "x", "p" * 81)):
            with self.assertRaises(eo.EchomailOpError):
                eo.add_freq(*bad)

    def test_cfg_network_form(self):
        from anetbbs.cfg.sections import echomail as cfg
        data = dict(cfg.NETWORK_NEW_DEFAULTS, name="ZZEO Form", ftn_domain="FsxNet")
        self.assertIsNone(cfg.check_network(data))
        self.assertEqual(data["ftn_domain"], "fsxnet")
        n = cfg.create_network(data)
        self.assertEqual((n.binkp_port, n.require_cram, n.qwk_host), (24554, False, None))
        for bad in ({"name": " "}, {"ftn_domain": "toolongdomain"}, {"packet_password": "p" * 21},
                    {"qwk_port": 0}, {"poll_interval_minutes": 20000}):
            self.assertIsNotNone(cfg.check_network({**cfg.NETWORK_NEW_DEFAULTS,
                                                    "name": "x", **bad}), bad)
        # Every web-form network setting is in the terminal form too.
        web = {"description", "ftn_domain", "require_cram", "binkp_tls", "packet_password",
               "default_crash", "default_hold", "default_direct", "compress_outbound",
               "default_recipient", "qwk_host", "qwk_port", "qwk_username", "qwk_password",
               "qwk_packet_id", "qwk_hub_id", "qwk_download_url", "qwk_upload_url",
               "require_real_name_netmail"}
        self.assertTrue(web <= {f["key"] for f in cfg.NETWORK_FIELDS})


if __name__ == "__main__":
    unittest.main()
