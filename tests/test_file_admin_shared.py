"""anetbbs/core/file_admin.py (shared by the web admin and anetbbs-cfg's
File Areas section) and anetbbs-cfg's board moderators and file-area
network/nodelist fields: the web admin's rules, tested on the plain
functions."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class FileAdminTests(unittest.TestCase):
    def setUp(self):
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User, FileArea
        self.app = create_app("testing")
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.db = db
        db.create_all()
        self.tmp = tempfile.TemporaryDirectory()
        u = User.query.filter_by(username="zzfaadmin").first()
        if u is None:
            u = User(username="zzfaadmin", email="zzfaadmin@example.com")
            u.set_password("x")
            db.session.add(u)
        u.is_admin = u.is_active = True
        self.admin = u
        area = FileArea.query.filter_by(tag="ZZFA_AREA").first()
        if area is None:
            area = FileArea(tag="ZZFA_AREA", name="zz", is_active=True)
            db.session.add(area)
        area.storage_path = self.tmp.name
        self.area = area
        db.session.commit()

    def tearDown(self):
        self.db.session.rollback()
        self.db.session.remove()
        self.ctx.pop()
        self.tmp.cleanup()

    def test_quota_tiers(self):
        from anetbbs.core import file_admin as fa
        t = fa.add_quota_tier("7", "1.5")
        self.assertEqual(t.daily_quota_bytes, int(1.5 * 1024 * 1024))
        for args in (("7", "10"), ("x", "1"), ("8", "0"), ("8", "-1")):
            with self.assertRaises(fa.FileAdminError, msg=args):
                fa.add_quota_tier(*args)
        self.assertIn(t, fa.list_quota_tiers())

    def test_file_echo_subscriptions(self):
        from anetbbs.core import file_admin as fa
        sub = fa.add_file_echo_sub("zzfa_area", "21:1/100")        # tag any case
        self.assertEqual(sub.file_area_id, self.area.id)
        with self.assertRaises(fa.FileAdminError):
            fa.add_file_echo_sub(str(self.area.id), "21:1/100")    # duplicate, by id
        for area, peer in (("ZZFA_AREA", "not an address"), ("NOPE", "21:1/100"), ("", "21:1/100")):
            with self.assertRaises(fa.FileAdminError, msg=(area, peer)):
                fa.add_file_echo_sub(area, peer)
        self.assertIn(sub, fa.list_file_echo_subs("21:1/100"))

    def test_delete_queue_entry_rules(self):
        from anetbbs.core import file_admin as fa
        from anetbbs.models import FileQueueEntry
        e = FileQueueEntry(file_area_id=self.area.id, user_id=self.admin.id, filename="a.zip",
                           quarantine_path="nowhere", status="approved")
        self.db.session.add(e)
        self.db.session.commit()
        with self.assertRaises(fa.FileAdminError):
            fa.delete_queue_entry(e, self.admin)           # published: withdraw first
        e.status = "rejected"
        self.db.session.commit()
        fa.delete_queue_entry(e, self.admin)
        self.assertIsNone(self.db.session.get(FileQueueEntry, e.id))

    def test_review_needs_an_admin(self):
        from anetbbs.core import file_admin as fa
        from anetbbs.models import FileQueueEntry, User
        e = FileQueueEntry(file_area_id=self.area.id, user_id=self.admin.id, filename="b.zip",
                           quarantine_path="nowhere", status="pending")
        self.db.session.add(e)
        self.db.session.commit()
        plain = User.query.filter_by(username="zzfaplain").first()
        if plain is None:
            plain = User(username="zzfaplain", email="zzfaplain@example.com", is_active=True)
            plain.set_password("x")
            self.db.session.add(plain)
            self.db.session.commit()
        with self.assertRaises(fa.FileAdminError):
            fa.reject_upload(e, plain)
        self.assertEqual(e.status, "pending")

    def test_clear_processed_tics(self):
        from anetbbs.core import file_admin as fa
        processed = os.path.join(self.tmp.name, "processed")
        os.makedirs(processed)
        old, new = os.path.join(processed, "old.zip"), os.path.join(processed, "new.zip")
        for p in (old, new):
            with open(p, "wb") as f:
                f.write(b"x" * 10)
        week_ago = time.time() - 8 * 86400
        os.utime(old, (week_ago, week_ago))
        with mock.patch.dict(os.environ, {"BINKP_INBOUND_DIR": self.tmp.name}):
            d, n, freed = fa.clear_processed_tics("7")
            self.assertEqual((d, n, freed), (processed, 1, 10))
            self.assertTrue(os.path.exists(new))
            self.assertFalse(os.path.exists(old))
            d, n, _ = fa.clear_processed_tics(0)            # clamped to 1 day
            self.assertEqual(n, 0)
        with mock.patch.dict(os.environ, {"BINKP_INBOUND_DIR": os.path.join(self.tmp.name, "x")}):
            self.assertEqual(fa.clear_processed_tics(7), (None, 0, 0))
            with self.assertRaises(fa.FileAdminError):
                fa.rescan_tics()

    def test_virus_scan_quarantines_infected(self):
        from anetbbs.core import file_admin as fa
        from anetbbs.features.virus_scan import ScanResult
        for name in ("clean.zip", "bad.zip", ".hidden"):
            with open(os.path.join(self.tmp.name, name), "wb") as f:
                f.write(b"x")

        def fake(path, timeout=None):
            bad = path.endswith("bad.zip")
            return ScanResult(bad, "Eicar" if bad else "", "FOUND" if bad else "OK", True)
        with mock.patch("anetbbs.features.virus_scan.scan_path", fake):
            results, q = fa.virus_scan_all()
        mine = [r for r in results if r["area"] == "ZZFA_AREA"]
        self.assertEqual(sorted(r["file"] for r in mine), ["bad.zip", "clean.zip"])
        self.assertGreaterEqual(q, 1)
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "bad.zip.infected")))
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "clean.zip")))

    def test_board_moderators(self):
        from anetbbs.cfg.sections import boards
        from anetbbs.models import Board
        b = Board.query.filter_by(name="zzfa board").first()
        if b is None:
            b = Board(name="zzfa board")
            self.db.session.add(b)
            self.db.session.commit()
        row, msg = boards.add_moderator(b, "ZZFAADMIN")
        self.assertIsNotNone(row, msg)
        self.assertEqual(boards.add_moderator(b, "zzfaadmin")[1], "Already a moderator.")
        self.assertEqual(boards.add_moderator(b, "zzfa-nobody")[1], "User not found.")
        self.assertEqual(boards.add_moderator(b, "zzfa")[1], "User not found.")   # exact only
        boards.remove_moderator(row)
        self.assertEqual(boards.list_moderators(b), [])

    def test_file_area_network_and_nodelist_fields(self):
        from anetbbs.cfg.sections import files
        from anetbbs.models import EchomailNetwork
        net = EchomailNetwork.query.filter_by(name="zzfanet").first()
        if net is None:
            net = EchomailNetwork(name="zzfanet", network_type="binkp", is_active=True)
            self.db.session.add(net)
            self.db.session.commit()
        choices = [f for f in files.form_fields() if f["key"] == "network"][0]["choices"]
        self.assertEqual(choices[0], files.NO_NETWORK)
        self.assertIn("zzfanet", choices)
        vals = files.values_from_area(self.area)
        self.assertEqual(vals["network"], files.NO_NETWORK)
        vals.update(network="zzfanet", is_nodelist_source=True, nodelist_domain=" FidoNet ")
        files.update_file_area(self.area, vals)
        self.assertEqual(self.area.network_id, net.id)
        self.assertEqual(self.area.nodelist_domain, "fidonet")
        self.assertEqual(files.values_from_area(self.area)["network"], "zzfanet")
        vals["network"] = files.NO_NETWORK
        files.update_file_area(self.area, vals)
        self.assertIsNone(self.area.network_id)

    def test_storage_dir_problem(self):
        from anetbbs.cfg.sections import files
        self.assertIsNone(files.storage_dir_problem(""))
        self.assertIsNone(files.storage_dir_problem(self.tmp.name))
        self.assertEqual(files.storage_dir_problem(os.path.join(self.tmp.name, "nope")), "missing")
        f = os.path.join(self.tmp.name, "file")
        open(f, "w").close()
        self.assertIn("not a directory", files.storage_dir_problem(f))

    def test_files_menu_lists_every_screen(self):
        from anetbbs.cfg.sections import files
        self.assertEqual([k for k, _l, _f in files.SCREENS],
                         ["areas", "categories", "queue", "quotas", "fileecho", "tic", "hatch", "virus"])


if __name__ == "__main__":
    unittest.main()
