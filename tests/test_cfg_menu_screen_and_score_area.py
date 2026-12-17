"""anetbbs-cfg: a menu's ANSI screen loads from a .ans file the way the
menu engine reads art files, and a game's InterBBS score area is entered
by echo tag rather than a raw id."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class CfgMenuScreenAndScoreAreaTests(unittest.TestCase):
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
        self.ctx.pop()

    def test_menu_screen_from_file_matches_disk_art(self):
        from anetbbs.cfg.sections import menu
        from anetbbs.features.menu_engine import _load_menu_art_from_disk
        from anetbbs.models import BbsMenu
        m = BbsMenu.query.filter_by(name="zzscreen").first() or menu.create_menu(
            dict(menu.MENU_NEW_DEFAULTS, name="zzscreen", title="ZZ"))
        art = b"\x1b[1;36m\xdb\xdb\xb0 hi \xc4\xcd\r\n"
        record = b"SAUCE00" + b"T" * 35 + b"A" * 20 + b"G" * 20 + b"20261217"
        sauce = b"\x1a" + record + b"\x00" * (128 - len(record))     # a SAUCE record is 128 bytes
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "zzscreen.ans")
            Path(p).write_bytes(art + sauce)
            n = menu.load_screen_file(m, p)
            from_disk, _ = _load_menu_art_from_disk(d, "zzscreen", "ansi")
        self.assertEqual(n, len(art))
        self.assertEqual(m.ansi_screen, from_disk)             # same as a dropped-in file
        self.assertEqual(m.ansi_screen.encode("latin-1"), art)  # every byte kept
        with self.assertRaises(ValueError):
            menu.load_screen_file(m, "/no/such/file.ans")
        menu.clear_screen(m)
        self.assertEqual(m.ansi_screen, "")

    def test_score_area_by_tag(self):
        from anetbbs.cfg.sections import games
        from anetbbs.models import EchoArea, EchomailNetwork
        nets = []
        for name in ("zzNetA", "zzNetB"):
            n = EchomailNetwork.query.filter_by(name=name).first()
            if n is None:
                n = EchomailNetwork(name=name, network_type="binkp")
                self.db.session.add(n)
                self.db.session.flush()
            nets.append(n)
        a1 = EchoArea(network_id=nets[0].id, tag="ZZ_SCORES", name="ZZ scores")
        uniq = EchoArea(network_id=nets[0].id, tag="ZZ_ONLY", name="ZZ only")
        self.db.session.add_all([a1, uniq])
        self.db.session.commit()
        g = games.create_game(dict(games.GAME_NEW_DEFAULTS, name="ZZ Score Door",
                                   slug="zz-score-door", msgbase_area_id="zz_only"))
        self.assertEqual(g.msgbase_area_id, uniq.id)
        self.assertEqual(games.values_from_game(g)["msgbase_area_id"], "ZZ_ONLY")
        a2 = EchoArea(network_id=nets[1].id, tag="ZZ_SCORES", name="ZZ scores B")
        self.db.session.add(a2)
        self.db.session.commit()
        with self.assertRaises(games.GameFormError):
            games.update_game(g, {"msgbase_area_id": "ZZ_SCORES"})   # two networks have it
        games.update_game(g, {"msgbase_area_id": "zznetb/ZZ_SCORES"})
        self.assertEqual(g.msgbase_area_id, a2.id)
        self.assertEqual(games.values_from_game(g)["msgbase_area_id"], "zzNetB/ZZ_SCORES")
        with self.assertRaises(games.GameFormError):
            games.update_game(g, {"msgbase_area_id": "NOPE"})
        self.assertEqual(g.msgbase_area_id, a2.id)                 # unchanged on error
        games.update_game(g, {"msgbase_area_id": ""})
        self.assertIsNone(g.msgbase_area_id)


if __name__ == "__main__":
    unittest.main()
