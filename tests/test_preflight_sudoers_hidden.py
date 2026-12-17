"""Preflight's sudoers check when the service account can't look inside
sudoers.d. FreeBSD's sudo package makes /usr/local/etc/sudoers.d
root:wheel 0750, so the file looked missing on every FreeBSD install
even though it was there; the check now asks `sudo -n -l` instead."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from anetbbs.web import preflight as pf  # noqa: E402

RCD_RULES = ("User anetbbs may run the following commands:\n"
             "    (root) NOPASSWD: /usr/sbin/service anetbbs onestart, "
             "/usr/local/libexec/anetbbs/run_restore.sh *\n")


class HiddenSudoersTests(unittest.TestCase):
    def _run(self, exists, searchable, rules):
        with mock.patch.object(pf, "_RUNTIME", "rcd"), \
                mock.patch.object(pf.os.path, "exists", return_value=exists), \
                mock.patch.object(pf.os, "access", return_value=searchable), \
                mock.patch.object(pf, "_sudo_rules", return_value=rules) as sudo:
            return pf._check_sudoers(), sudo

    def test_hidden_file_confirmed_by_sudo(self):
        result, _ = self._run(exists=False, searchable=False, rules=RCD_RULES)
        self.assertEqual(result["status"], "ok")
        self.assertIn("sudo -n -l", result["detail"])

    def test_hidden_file_and_no_rule_still_warns(self):
        for rules in (None, "User anetbbs is not allowed to run sudo\n"):
            result, _ = self._run(exists=False, searchable=False, rules=rules)
            self.assertEqual(result["status"], "warn")
            self.assertIn("not found", result["detail"])

    def test_readable_folder_without_the_file_does_not_ask_sudo(self):
        result, sudo = self._run(exists=False, searchable=True, rules=RCD_RULES)
        self.assertEqual(result["status"], "warn")
        sudo.assert_not_called()


if __name__ == "__main__":
    unittest.main()
