"""anetbbs/core/games_ops.py: the games rules the web admin and anetbbs-cfg
share (InterBBS sharing settings, DoorParty, MUD world, Trade Wars reset,
door error log)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class GamesOpsTests(unittest.TestCase):
    def setUp(self):
        from anetbbs.web_app import create_app
        from anetbbs.models import db, EchomailNetwork
        self.app = create_app("testing")
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.db = db
        db.create_all()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env = os.path.join(self._tmp.name, "scratch.env")
        self._saved_cfg = dict(self.app.config)

        def net(name, ntype):
            n = EchomailNetwork.query.filter_by(name=name).first()
            if n is None:
                n = EchomailNetwork(name=name, network_type=ntype, is_active=True)
                db.session.add(n)
                db.session.commit()
            return n
        self.binkp, self.qwk = net("ZZGO BinkP", "binkp"), net("ZZGO QWK", "qwk")

    def tearDown(self):
        self.db.session.rollback()
        self.db.session.remove()
        self.ctx.pop()

    def _env(self):
        with open(self.env) as f:
            return dict(line.strip().split("=", 1) for line in f if "=" in line)

    def test_sharing_settings(self):
        from anetbbs.core import games_ops as go
        from anetbbs.models import EchoArea, ScheduledEvent
        for bad in (lambda: go.save_wall_settings(self.app, "cyan", True, "", env_path=self.env),
                    lambda: go.save_wall_settings(self.app, "cyan", True, self.qwk.id, env_path=self.env),
                    lambda: go.save_fsxnet_settings(self.app, True, False, self.binkp.id, "", "", "70000",
                                                    False, env_path=self.env)):
            with self.assertRaises(go.GamesOpError):
                bad()
        self.assertFalse(os.path.exists(self.env))     # nothing written when refused
        with self.assertRaisesRegex(go.GamesOpError, "^fsxNet IBOL/IBLC only works"):
            go.save_fsxnet_settings(self.app, True, False, self.qwk.id, "", "", "", False,
                                    env_path=self.env)

        self.assertIsNone(go.save_wall_settings(self.app, "nope", True, self.binkp.id, env_path=self.env))
        env = self._env()
        self.assertEqual((env["WALL_COLOR_SCHEME"], env["WALL_INTERBBS_ENABLED"]), ("cyan", "true"))
        self.assertTrue(EchoArea.query.filter_by(network_id=self.binkp.id, tag="ANET_WALL").first())
        self.assertTrue(ScheduledEvent.query.filter_by(handler_key="sync_wall_inbound").first())
        go.save_wall_settings(self.app, "red", True, self.binkp.id, env_path=self.env)
        self.assertEqual(ScheduledEvent.query.filter_by(handler_key="sync_wall_inbound").count(), 1)

        go.save_lastcallers_settings(self.app, False, "", True, 23, env_path=self.env)
        self.assertEqual(self._env()["LASTCALLERS_DISPLAY_COUNT"], "25")   # nearest allowed

        go.save_scores_settings(self.app, True, self.binkp.id, env_path=self.env)
        env = self._env()
        self.assertEqual((env["GAMES_INTERBBS_ENABLED"], env["CASINO_SLOTS_START"]), ("true", "200"))
        self.assertTrue(go.casino_change_breaks_sharing(self.app.config, env, {"CASINO_SLOTS_START": "300"}))
        self.assertFalse(go.casino_change_breaks_sharing(self.app.config, env, {"CASINO_SLOTS_START": "200"}))
        self.assertFalse(go.casino_change_breaks_sharing({}, env, {"CASINO_SLOTS_START": "300"}))

        go.save_fsxnet_settings(self.app, True, True, self.binkp.id, " ", "ZZ", "23", True,
                                env_path=self.env)
        self.assertEqual(self._env()["FSXNET_AREA_TAG"], "FSX_DAT")
        self.assertTrue(EchoArea.query.filter_by(network_id=self.binkp.id, tag="FSX_DAT").first())

    def test_doorparty(self):
        from anetbbs.core import games_ops as go
        self.app.config.update(DOORPARTY_LOCAL_PORT="", DOORPARTY_BBS_TAG="", DOORPARTY_SHARED_SECRET="")
        with self.assertRaises(go.GamesOpError):
            go.add_doorparty_game(self.app, "ZZ Door")           # no connection yet
        with self.assertRaises(go.GamesOpError):
            go.save_doorparty_settings(self.app, "99999", "x", "y", env_path=self.env)
        go.save_doorparty_settings(self.app, "9999", "ZZT", "s3cret", env_path=self.env)
        g = go.add_doorparty_game(self.app, "ZZ Door", "")
        self.assertTrue(g.slug.startswith("doorparty-"))
        self.assertIn(g.id, [x.id for x in go.doorparty_games()])
        with self.assertRaises(go.GamesOpError):
            go.add_doorparty_game(self.app, "ZZ Door")           # same slug
        with self.assertRaises(go.GamesOpError):
            go.add_doorparty_game(self.app, "  ")

    def test_mud_world(self):
        from anetbbs.core import games_ops as go
        from anetbbs.models import MudExit
        a = go.save_room(None, {"slug": "zzgo-a", "name": "Square"})
        b = go.save_room(None, {"slug": "zzgo-b", "name": "Gate", "feature": "shop"})
        self.assertEqual((a.zone, b.feature), ("village", "shop"))
        with self.assertRaises(go.GamesOpError):
            go.save_room(None, {"slug": "zzgo-a", "name": "Dup"})
        with self.assertRaises(go.GamesOpError):
            go.save_room(a, {"name": ""})
        self.db.session.rollback()
        go.add_exit(a, " North ", b.id)
        with self.assertRaises(go.GamesOpError):
            go.add_exit(a, "north", b.id)
        go.add_exit(b, "south", a.id)
        mob = go.save_mob(None, {"slug": "zzgo-rat", "name": "Rat", "level": "2"})
        self.assertEqual((mob.level, mob.hp, mob.attack), (2, 10, 3))
        with self.assertRaises(go.GamesOpError):
            go.save_mob(mob, {"name": "Rat", "hp": "lots"})
        self.db.session.rollback()
        go.save_room(a, {"name": "Square", "mob_template_id": mob.id})
        with self.assertRaises(go.GamesOpError):
            go.delete_mob(mob)                                     # a room spawns it
        item = go.save_item(None, {"slug": "zzgo-sword", "name": "Sword", "item_type": "weapon",
                                   "attack_bonus": "3", "is_shop_stock": True})
        self.assertEqual((item.attack_bonus, item.is_shop_stock, item.required_class), (3, True, None))
        with self.assertRaises(go.GamesOpError):
            go.save_quest(None, {"slug": "zzgo-q", "name": "Rats"})  # no giver room
        q = go.save_quest(None, {"slug": "zzgo-q", "name": "Rats", "giver_room_id": a.id,
                                 "target_mob_slug": "zzgo-rat", "target_count": "3"})
        self.assertEqual((q.giver_room_id, q.target_count), (a.id, 3))
        go.delete_room(b)
        self.assertEqual(MudExit.query.filter((MudExit.room_id == b.id) |
                                              (MudExit.target_room_id == b.id)).count(), 0)

    def test_tw2_and_door_errors(self):
        from anetbbs.core import games_ops as go
        self.app.config["INSTALL_DIR"] = self._tmp.name
        db_dir = os.path.join(self._tmp.name, "data", "sbbs_doors", "tw2", "db")
        os.makedirs(db_dir)
        for name in ("a.json", "b.json.tmp", "keep.txt"):
            open(os.path.join(db_dir, name), "w").close()
        self.assertEqual(len(go.reset_tw2_universe(self.app)), 2)
        self.assertEqual(os.listdir(db_dir), ["keep.txt"])
        self.assertEqual(go.reset_tw2_universe(self.app), [])

        self.assertEqual(go.door_errors(self.app), ([], 0))
        self.assertFalse(go.clear_door_errors(self.app))
        os.makedirs(os.path.join(self._tmp.name, "logs"))
        entry = "[2026-12-17T10:00:00.000Z] door=zz user=bob\nTypeError: boom\n"
        with open(go.door_error_log_path(self.app), "w") as f:
            f.write("partial trace with no header\n" + entry
                    + entry.replace("10:00", "11:00").replace("bob", "amy"))
        entries, size = go.door_errors(self.app)
        self.assertEqual([e["user"] for e in entries], ["amy", "bob"])    # newest first
        self.assertEqual(entries[0]["trace"], "TypeError: boom")
        # Only the tail is read: a large log costs at most the cap.
        with open(go.door_error_log_path(self.app), "a") as f:
            f.write("x" * 4096 + "\n" + entry.replace("bob", "zed"))
        text, total = go.read_door_error_tail(go.door_error_log_path(self.app), max_bytes=200)
        self.assertLessEqual(len(text.encode()), 200)
        self.assertGreater(total, 4096)
        self.assertEqual([e["user"] for e in go.parse_door_errors(text)], ["zed"])
        self.assertTrue(go.clear_door_errors(self.app))
        self.assertEqual(os.path.getsize(go.door_error_log_path(self.app)), 0)


if __name__ == "__main__":
    unittest.main()
