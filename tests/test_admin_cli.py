"""anetbbs-admin (anetbbs/admin_cli.py) and the root-to-data-owner switch
the command-line tools share (anetbbs/core/run_as.py)."""
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class AdminCliTests(unittest.TestCase):
    def setUp(self):
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User
        self.app = create_app("testing")
        self.db = db
        with self.app.app_context():
            db.create_all()
            if not User.query.filter_by(username="zzcli_admin").first():
                u = User(username="zzcli_admin", email="zzcli_admin@example.invalid",
                         is_admin=True, is_active=True)
                u.set_password("x" * 12)
                db.session.add(u)
                db.session.commit()

    def run_cli(self, *argv, stdin=None):
        from anetbbs import admin_cli
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin or "")):
            code = admin_cli.main(list(argv), app=self.app)
        return code, out.getvalue(), err.getvalue()

    def test_user_lifecycle(self):
        code, out, _ = self.run_cli("user", "create", "zzcli_bob", "zzcli_bob@zzmail.net",
                                    "--password-stdin", stdin="hunter22\n")
        self.assertEqual(code, 0)
        self.assertNotIn("hunter22", out)                    # never echoed
        with self.app.app_context():
            from anetbbs.models import User
            self.assertTrue(User.query.filter_by(username="zzcli_bob").first().check_password("hunter22"))
        code, out, _ = self.run_cli("user", "passwd", "zzcli_bob")
        self.assertIn("New password:", out)                  # random one shown once
        code, out, _ = self.run_cli("--json", "user", "show", "zzcli_bob")
        self.assertEqual(json.loads(out)["username"], "zzcli_bob")
        self.assertEqual(self.run_cli("user", "set", "zzcli_bob", "level=50", "locked=yes")[0], 0)
        code, out, _ = self.run_cli("--json", "user", "show", "zzcli_bob")
        self.assertEqual((json.loads(out)["access_level"], json.loads(out)["is_locked"]), (50, True))
        code, _, err = self.run_cli("user", "set", "zzcli_bob", "admin=maybe")
        self.assertEqual(code, 1)
        self.assertIn("yes or no", err)
        code, _, err = self.run_cli("user", "set", "zzcli_bob", "bogus=1")
        self.assertEqual(code, 1)
        self.assertEqual(self.run_cli("user", "rename", "zzcli_bob", "zzcli_robert")[0], 0)
        code, out, _ = self.run_cli("user", "list", "--search", "zzcli_rob")
        self.assertIn("zzcli_robert", out)
        code, _, err = self.run_cli("user", "delete", "zzcli_robert", "--purge")
        self.assertIn("--confirm zzcli_robert", err)
        self.assertEqual(self.run_cli("user", "delete", "zzcli_robert")[0], 0)
        code, _, err = self.run_cli("user", "show", "zzcli_robert")
        self.assertEqual(code, 1)

    def test_last_admin_and_broadcast(self):
        with self.app.app_context():
            from anetbbs.models import User
            others = User.query.filter(User.is_admin.is_(True), User.username != "zzcli_admin").all()
            for o in others:
                o.is_admin = False
            self.db.session.commit()
        code, _, err = self.run_cli("user", "set", "zzcli_admin", "admin=no")
        self.assertEqual(code, 1)
        self.assertIn("admin", err.lower())
        code, out, _ = self.run_cli("broadcast", "ZZ maintenance at noon", "--minutes", "30")
        self.assertEqual(code, 0)
        self.assertIn("expires in 30", out)
        self.assertEqual(self.run_cli("broadcast", "  ")[0], 1)

    def test_backup_db_and_env(self):
        from anetbbs import admin_cli
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "live.db")
            con = sqlite3.connect(src)
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("create table t (x)")
            con.execute("insert into t values (42)")
            con.commit()                           # left open: a live, WAL-mode database
            out = os.path.join(d, "copy.db")
            admin_cli.backup_database(src, out)
            self.assertEqual(sqlite3.connect(out).execute("select x from t").fetchall(), [(42,)])
            self.assertEqual(os.stat(out).st_mode & 0o777, 0o600)
            with self.assertRaises(admin_cli.CommandError):
                admin_cli.backup_database(src, out)          # never overwrites
            with self.assertRaises(admin_cli.CommandError):
                admin_cli.backup_database(os.path.join(d, "missing.db"), os.path.join(d, "x.db"))
            con.close()
            env = os.path.join(d, ".env")
            Path(env).write_text("SECRET_KEY=zz\n")
            with mock.patch("anetbbs.web.env_file.env_path", return_value=env):
                code, text, _ = self.run_cli("backup", "env", "--out", os.path.join(d, "e.bak"))
            self.assertEqual(code, 0)
            self.assertEqual(Path(d, "e.bak").read_text(), "SECRET_KEY=zz\n")
            self.assertEqual(os.stat(os.path.join(d, "e.bak")).st_mode & 0o777, 0o600)
        code, _, err = self.run_cli("backup", "db")            # the test app is in-memory
        self.assertIn("only handles SQLite", err)

    def test_restore_needs_yes_and_a_real_snapshot(self):
        code, _, err = self.run_cli("restore", "db", "../../etc", "--yes")
        self.assertIn("No backup named", err)
        with tempfile.TemporaryDirectory() as d:
            snap = os.path.join(d, "anetbbs-backup-20261217000000")
            os.makedirs(snap)
            Path(snap, "anetbbs.db.bak").write_bytes(b"x")
            with mock.patch("anetbbs.web.backups_admin._safe_backup_dir", return_value=snap), \
                    mock.patch("anetbbs.web.backups_admin._run_restore", return_value=(True, "")) as run:
                code, _, err = self.run_cli("restore", "db", "anetbbs-backup-20261217000000")
                self.assertIn("--yes", err)
                run.assert_not_called()
                code, _, err = self.run_cli("restore", "env", "anetbbs-backup-20261217000000", "--yes")
                self.assertIn("has no .env.bak", err)            # not in this snapshot
                run.assert_not_called()
                code, out, _ = self.run_cli("restore", "db", "anetbbs-backup-20261217000000", "--yes")
                run.assert_called_once_with("db", snap)
                self.assertEqual(code, 0)

    def test_preflight_exit_codes(self):
        fail = [{"name": "disk", "status": "fail", "detail": "full", "fix": "free space"}]
        warn = [{"name": "disk", "status": "warn", "detail": "", "fix": ""}]
        with mock.patch("anetbbs.web.preflight._run_all", return_value=fail):
            code, out, _ = self.run_cli("preflight")
        self.assertEqual(code, 1)
        self.assertIn("fix: free space", out)
        with mock.patch("anetbbs.web.preflight._run_all", return_value=warn):
            self.assertEqual(self.run_cli("preflight")[0], 0)

    def test_unknown_network_and_door_errors(self):
        code, _, err = self.run_cli("poll", "no-such-net")
        self.assertEqual(code, 1)
        with tempfile.TemporaryDirectory() as d:
            self.app.config["INSTALL_DIR"] = d
            self.assertIn("no door errors", self.run_cli("door-errors")[1])

    def test_addon_install_enable_and_errors(self):
        import tarfile
        with tempfile.TemporaryDirectory() as d:
            self.app.config["DATA_DIR"] = os.path.join(d, "data")
            self.app.config["INSTALL_DIR"] = d
            self.app.config["LIGHTBAR_DOORS_ADDON_URL"] = ""
            code, _, err = self.run_cli("addon", "install", "lightbar_doors")
            self.assertEqual(code, 1)
            self.assertIn("LIGHTBAR_DOORS_ADDON_URL is not configured", err)
            code, _, err = self.run_cli("addon", "enable", "lightbar_doors")
            self.assertIn("Install Lightbar Door Menus before enabling it", err)
            self.assertIn("No add-on", self.run_cli("addon", "install", "nope")[2])
            archive = os.path.join(d, "pack.tar.gz")
            with tarfile.open(archive, "w:gz") as t:
                for name, body in (("anetbbs/addons/lightbar_doors/__init__.py", b""),
                                   ("anetbbs/addons/lightbar_doors/renderer.py", b"# r"),
                                   ("anetbbs/addons/lightbar_doors/evil.py", b"# not allowed")):
                    info = tarfile.TarInfo("ANetBBS-LightbarDoors-addon-9.9.9/" + name)   # versioned top folder, as releases have
                    info.size = len(body)
                    t.addfile(info, io.BytesIO(body))
            self.app.config["LIGHTBAR_DOORS_ADDON_URL"] = "https://example.com/pack.tar.gz"
            with mock.patch("anetbbs.web.addons.pinned_download", return_value=archive):
                code, out, err = self.run_cli("addon", "install", "lightbar_doors")
            self.assertEqual(code, 0, err)
            self.assertIn("2 file(s) installed, 1 skipped", out)
            dest = os.path.join(d, "data", "addons", "lightbar_doors")
            self.assertTrue(os.path.isfile(os.path.join(dest, "renderer.py")))
            self.assertFalse(os.path.exists(os.path.join(dest, "evil.py")))
            self.assertEqual(self.run_cli("addon", "enable", "lightbar_doors")[0], 0)
            code, out, _ = self.run_cli("--json", "addon", "list")
            row = next(r for r in json.loads(out) if r["id"] == "lightbar_doors")
            self.assertEqual((row["installed"], row["enabled"]), (True, True))
            self.run_cli("addon", "disable", "lightbar_doors")
            code, out, _ = self.run_cli("--json", "addon", "list")
            self.assertFalse(next(r for r in json.loads(out) if r["id"] == "lightbar_doors")["enabled"])
            self.assertIn("no on/off switch", self.run_cli("addon", "enable", "tdf_fonts")[2])


class RunAsTests(unittest.TestCase):
    def test_sqlite_path(self):
        from anetbbs.core.run_as import sqlite_path
        self.assertEqual(sqlite_path("sqlite:////var/db/anetbbs/anetbbs.db"), "/var/db/anetbbs/anetbbs.db")
        for uri in ("sqlite:///:memory:", "postgresql://x/y", None, ""):
            self.assertIsNone(sqlite_path(uri))

    @unittest.skipUnless(hasattr(os, "geteuid"), "POSIX only")
    def test_switches_only_when_root_and_data_not_root_owned(self):
        from anetbbs.core import run_as
        with tempfile.NamedTemporaryFile() as f:
            calls = []
            fake = mock.MagicMock(st_uid=1001, st_gid=1002)
            with mock.patch.object(run_as.os, "geteuid", return_value=0), \
                    mock.patch.object(run_as.os, "stat", return_value=fake), \
                    mock.patch.object(run_as.os, "initgroups", side_effect=lambda n, g: calls.append(("groups", n, g))), \
                    mock.patch.object(run_as.os, "setgid", side_effect=lambda g: calls.append(("gid", g))), \
                    mock.patch.object(run_as.os, "setuid", side_effect=lambda u: calls.append(("uid", u))), \
                    mock.patch("pwd.getpwuid", return_value=mock.MagicMock(pw_name="anetbbs", pw_dir="/nonexistent")), \
                    mock.patch.dict(os.environ, {}, clear=False):
                self.assertEqual(run_as.drop_to_data_owner(f.name), "anetbbs")
                self.assertEqual(os.environ["USER"], "anetbbs")
            # groups, then gid, then uid -- after setuid the others are refused
            self.assertEqual(calls, [("groups", "anetbbs", 1002), ("gid", 1002), ("uid", 1001)])
            with mock.patch.object(run_as.os, "geteuid", return_value=1000), \
                    mock.patch.object(run_as.os, "setuid") as su:
                self.assertIsNone(run_as.drop_to_data_owner(f.name))
                su.assert_not_called()
            root_owned = mock.MagicMock(st_uid=0, st_gid=0)
            with mock.patch.object(run_as.os, "geteuid", return_value=0), \
                    mock.patch.object(run_as.os, "stat", return_value=root_owned), \
                    mock.patch.object(run_as.os, "setuid") as su:
                self.assertIsNone(run_as.drop_to_data_owner(f.name))
                su.assert_not_called()
        with mock.patch.object(run_as.os, "geteuid", return_value=0), \
                mock.patch.object(run_as.os, "setuid") as su:
            self.assertIsNone(run_as.drop_to_data_owner("/no/such.db", "/no/such/dir"))
            su.assert_not_called()


if __name__ == "__main__":
    unittest.main()
