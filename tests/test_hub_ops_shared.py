"""anetbbs/core/hub_ops.py: the Echomail Hub rules the web admin and
anetbbs-cfg share (identities, downstream BinkP/QWK nodes, subscriptions,
join requests), plus anetbbs-cfg's form mapping and hub-mode gate."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class HubOpsTests(unittest.TestCase):
    def setUp(self):
        from anetbbs.web_app import create_app
        from anetbbs.models import db, HubIdentity, EchomailNetwork, EchoArea
        self.app = create_app("testing")
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.db = db
        db.create_all()

        def ident(slug, default=False):
            i = HubIdentity.query.filter_by(slug=slug).first()
            if i is None:
                i = HubIdentity(name=slug.upper(), slug=slug, is_active=True, is_default=False)
                db.session.add(i)
                db.session.commit()
            return i
        self.ident = ident
        self.one = ident("zzho-one")
        self.two = ident("zzho-two")

        def net(name, identity, ntype="binkp"):
            n = EchomailNetwork.query.filter_by(name=name).first()
            if n is None:
                n = EchomailNetwork(name=name, network_type=ntype, is_active=True,
                                    hub_identity_id=identity.id)
                db.session.add(n)
                db.session.commit()
            return n

        def area(tag, network):
            a = EchoArea.query.filter_by(tag=tag, network_id=network.id).first()
            if a is None:
                a = EchoArea(tag=tag, name=tag, network_id=network.id, is_active=True)
                db.session.add(a)
                db.session.commit()
            return a
        self.net, self.area = net, area

    def tearDown(self):
        self.db.session.rollback()
        self.db.session.remove()
        self.ctx.pop()

    def test_binkp_node_rules(self):
        from anetbbs.core import hub_ops as ho
        base = {"name": "ZZ Node", "ftn_address": "21:9/301", "password": "s3cret"}
        node = ho.save_binkp_node(dict(base))
        self.assertEqual(node.binkp_port, 24554)
        with self.assertRaises(ho.HubOpError):          # same address with a point suffix
            ho.save_binkp_node(dict(base, ftn_address="21:9/301.0"))
        with self.assertRaises(ho.HubOpError):          # create needs a password
            ho.save_binkp_node(dict(base, ftn_address="21:9/302", password=""))
        for bad in ({"binkp_port": 70000}, {"poll_interval_minutes": 2}, {"baud": 100},
                    {"name": ""}, {"ftn_address": ""}):
            with self.assertRaises(ho.HubOpError, msg=bad):
                ho.save_binkp_node({**base, "ftn_address": "21:9/303", **bad})
        old_pw = node.password
        ho.save_binkp_node(dict(base, password="", name="Renamed"), node)   # blank keeps it
        self.assertEqual((node.name, node.password), ("Renamed", old_pw))
        ho.save_binkp_node(dict(base, name="Renamed"), node)               # editing itself is fine

    def test_identity_rules(self):
        from anetbbs.core import hub_ops as ho
        from anetbbs.models import HubIdentity
        for bad in ({"slug": "Bad Slug"}, {"slug": "zzho-one"}, {"name": ""}, {"binkp_zone": 0}):
            with self.assertRaises(ho.HubOpError, msg=bad):
                ho.save_identity(dict({"name": "X", "slug": "zzho-new"}, **bad))
        i = ho.save_identity({"name": "Three", "slug": "ZZHO-Three", "qwk_hub_id": "abc",
                              "binkp_domain": "ANET", "is_default": True, "is_active": True})
        self.assertEqual((i.slug, i.qwk_hub_id, i.binkp_domain), ("zzho-three", "ABC", "anet"))
        self.assertEqual(HubIdentity.query.filter_by(is_default=True).all(), [i])
        with self.assertRaises(ho.HubOpError):
            ho.delete_identity(i)                       # the default
        ho.set_default_identity(self.one)
        self.net("zzho-net3", i)
        with self.assertRaises(ho.HubOpError):
            ho.delete_identity(i)                       # still has a network

    def test_cross_identity_subscription_refused(self):
        from anetbbs.core import hub_ops as ho
        node = ho.save_binkp_node({"name": "N", "ftn_address": "21:9/310", "password": "p",
                                   "hub_identity_id": self.one.id})
        mine = self.area("ZZHO.MINE", self.net("zzho-net1", self.one))
        theirs = self.area("ZZHO.THEIRS", self.net("zzho-net2", self.two))
        self.assertTrue(ho.subscribe_echo(node, mine))
        self.assertFalse(ho.subscribe_echo(node, mine))         # already
        with self.assertRaises(ho.HubOpError):
            ho.subscribe_echo(node, theirs)
        added = ho.subscribe_all_echo(node, [mine.network_id, theirs.network_id])
        self.assertEqual(added, 0)                              # other identity's skipped
        self.assertEqual(ho.node_echo_areas(node), [mine])
        self.assertTrue(ho.unsubscribe_echo(node, mine))
        with self.assertRaises(ho.HubOpError):
            ho.subscribe_all_echo(node, [])

    def test_qwk_rules(self):
        from anetbbs.core import hub_ops as ho
        for pid in ("../../", "A", "TOOLONGID", "AB-C"):
            with self.assertRaises(ho.HubOpError, msg=pid):
                ho.save_qwk_node({"packet_id": pid, "name": "x", "password": "p"})
        q = ho.save_qwk_node({"packet_id": "zzqa", "name": "Q", "password": "p",
                              "hub_identity_id": self.one.id})
        self.assertEqual(q.packet_id, "ZZQA")
        with self.assertRaises(ho.HubOpError):
            ho.save_qwk_node({"packet_id": "ZZQA", "name": "Q2", "password": "p"})
        conf_area = self.area("207", self.net("zzho-qwk", self.one, "qwk"))
        self.assertEqual(ho.qwk_subscribe(q, conf_area), 207)   # tag is the conference number
        self.assertIsNone(ho.qwk_subscribe(q, conf_area))
        self.assertTrue(ho.qwk_reset_high_water(q, conf_area))

    def test_join_approval_creates_node_with_generated_password(self):
        from anetbbs.core import hub_ops as ho
        from anetbbs.models import NetworkJoinRequest, BinkPNode
        self.one.binkp_zone, self.one.binkp_net = 777, 3
        self.db.session.commit()
        req = NetworkJoinRequest(name="Ann", email="ann@example.com", bbs_name="ZZ BBS",
                                 binkp_ftn_address="1:2/3", hub_identity_id=self.one.id,
                                 status="pending")
        self.db.session.add(req)
        self.db.session.commit()
        with mock.patch("anetbbs.mailer.smtp_enabled", return_value=False):
            ok, msg = ho.approve_join_request(req, "sysop (terminal)")
        self.assertFalse(ok)
        self.assertIn("SMTP", msg)
        node = self.db.session.get(BinkPNode, req.binkp_node_id)
        self.assertTrue(node.ftn_address.startswith("777:3/"))   # numbered in the hub's net
        self.assertEqual(len(req.generated_binkp_password), 16)
        self.assertEqual(req.reviewed_by, "sysop (terminal)")
        with self.assertRaises(ho.HubOpError):
            ho.approve_join_request(req, "x")                     # no longer pending
        with self.assertRaises(ho.HubOpError):
            ho.deny_join_request(req, "", "x")

    def test_web_uses_the_shared_helpers(self):
        from anetbbs.core import hub_ops as ho
        from anetbbs.web import hub_admin
        self.assertIs(hub_admin._next_binkp_node_address, ho.next_binkp_node_address)
        self.assertIs(hub_admin._send_join_approval_email, ho.send_join_approval_email)

    def test_cfg_form_mapping_and_hub_gate(self):
        from anetbbs.cfg.sections import hub_nodes
        n = self.net("zzho-net1", self.one)
        data = hub_nodes.binkp_from_form(dict(hub_nodes.binkp_values(), identity=self.one.name,
                                              network=n.name))
        self.assertEqual((data["hub_identity_id"], data["network_id"]), (self.one.id, n.id))
        self.assertNotIn("identity", data)
        none = hub_nodes.binkp_from_form(dict(hub_nodes.binkp_values(), identity=hub_nodes.NONE,
                                              network=hub_nodes.NONE))
        self.assertEqual((none["hub_identity_id"], none["network_id"]), (None, None))
        with mock.patch.dict(self.app.config, {"REGISTRY_MODE_ENABLED": False}):
            self.assertFalse(hub_nodes.hub_mode())
        with mock.patch.dict(self.app.config, {"REGISTRY_MODE_ENABLED": True}):
            self.assertTrue(hub_nodes.hub_mode())


if __name__ == "__main__":
    unittest.main()
