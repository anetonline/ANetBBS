"""anetbbs-cfg System settings: a setting missing from .env is shown (and
saved back) as the value the BBS really uses, not as 0 / false / blank."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class EnvGroupDefaultsTests(unittest.TestCase):
    def test_unchanged_save_keeps_real_defaults(self):
        from flask import Flask
        from anetbbs.cfg.sections import system
        app = Flask(__name__)
        app.config.update(BINKP_LISTEN_PORT=24554, BINKP_LISTEN_HOST="0.0.0.0",
                          BINKP_OUR_ADDRESS="", BINKP_SYSTEM_NAME="ZZ BBS")
        group = next(g for g in system.GROUPS if g["key"] == "binkp")
        with tempfile.TemporaryDirectory() as d, app.app_context():
            env = Path(d) / ".env"
            with open(env, "w") as f:
                f.write("# test\nBINKP_SYSTEM_NAME=Mine\n")
            shown = {}

            def form(_s, _t, _fields, values, **_k):
                shown.update(values)
                return dict(values)        # the sysop saves without changing anything
            with mock.patch.object(system, "ENV_PATH", env), \
                    mock.patch.object(system.ui, "run_form", form), \
                    mock.patch.object(system.ui, "show_message"):
                system._edit_group(None, group)
            saved = system.env_dict(system.load_env_lines(env))
        self.assertEqual(shown["BINKP_LISTEN_PORT"], 24554)
        self.assertEqual(saved["BINKP_SYSTEM_NAME"], "Mine")   # .env value wins
        # Absent and unchanged: left out, so each reader keeps its default.
        for k in ("BINKP_LISTEN_PORT", "BINKP_LISTEN_HOST", "BINKP_OUR_ADDRESS"):
            self.assertNotIn(k, saved)

    def _save(self, group_key, env_text, change=None, config=None):
        from flask import Flask
        from anetbbs.cfg.sections import system
        app = Flask(__name__)
        app.config.update(config or {})
        group = next(g for g in system.GROUPS if g["key"] == group_key)
        shown = {}
        with tempfile.TemporaryDirectory() as d, app.app_context():
            env = Path(d) / ".env"
            env.write_text(env_text)

            def form(_s, _t, _fields, values, **_k):
                shown.update(values)
                return dict(values, **(change or {}))
            with mock.patch.object(system, "ENV_PATH", env), \
                    mock.patch.object(system.ui, "run_form", form), \
                    mock.patch.object(system.ui, "show_message"):
                system._edit_group(None, group)
            return shown, system.env_dict(system.load_env_lines(env))

    def test_env_only_keys_show_their_readers_defaults(self):
        shown, saved = self._save("binkp", "", change={"BINKP_SYSTEM_NAME": "ZZ"})
        self.assertEqual((shown["BINKP_LISTEN_PORT"], shown["BINKP_LISTEN_HOST"]), (24554, "0.0.0.0"))
        self.assertEqual(saved, {"BINKP_SYSTEM_NAME": "ZZ"})   # only the change is written
        shown, saved = self._save("binkp", "", change={"BINKP_LISTEN_PORT": 24555})
        self.assertEqual(saved, {"BINKP_LISTEN_PORT": "24555"})

    def test_fractional_ratio_survives(self):
        shown, saved = self._save("files", "RATIO_MIN=0.05\n")
        self.assertEqual(shown["RATIO_MIN"], "0.05")
        self.assertEqual(saved["RATIO_MIN"], "0.05")

    def test_casino_change_turns_off_score_sharing(self):
        env = "GAMES_INTERBBS_ENABLED=true\nCASINO_SLOTS_START=200\n"
        _shown, saved = self._save("games", env, change={"CASINO_SLOTS_START": 5000})
        self.assertEqual((saved["CASINO_SLOTS_START"], saved["GAMES_INTERBBS_ENABLED"]),
                         ("5000", "false"))
        _shown, saved = self._save("games", env, change={"GAMES_MAX_NODES": 7})
        self.assertEqual(saved["GAMES_INTERBBS_ENABLED"], "true")   # casino untouched
        _shown, saved = self._save("games", "CASINO_SLOTS_START=200\n",
                                   change={"CASINO_SLOTS_START": 5000})
        self.assertNotIn("GAMES_INTERBBS_ENABLED", saved)            # sharing was off


if __name__ == "__main__":
    unittest.main()
