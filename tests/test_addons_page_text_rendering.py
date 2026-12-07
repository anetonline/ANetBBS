"""Add-on install results (error text, restart hint) must be shown with
textContent, not concatenated into innerHTML (audit after v1.1.95)."""
import re
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parents[1] / 'anetbbs/templates/admin/addons.html'


class AddonsPageTextRenderingTests(unittest.TestCase):
    def test_server_values_never_reach_innerhtml(self):
        src = PAGE.read_text()
        for line in src.splitlines():
            if 'innerHTML' in line:
                self.assertIsNone(re.search(r'innerHTML\s*\+?=.*\b(j|json|msg)\b', line), line)
        self.assertIn('el.textContent', src)


if __name__ == '__main__':
    unittest.main()


class ExtractReplacingRollbackTests(unittest.TestCase):
    def test_failed_swap_keeps_previous_install(self):
        import os
        import tempfile
        from unittest.mock import patch
        from anetbbs.web import addons

        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, 'addon')
            os.makedirs(dest)
            Path(dest, 'old.txt').write_text('previous')

            def fake_extract(entries, staging, prefixes):
                os.makedirs(staging)
                Path(staging, 'new.txt').write_text('new')
                return 1, 0

            real_rename = os.rename

            def flaky_rename(src, dst):
                if '.new-' in src:
                    raise OSError('disk full')
                return real_rename(src, dst)

            with patch.object(addons, '_extract_preserve_paths', fake_extract), \
                    patch.object(addons.os, 'rename', flaky_rename):
                with self.assertRaises(OSError):
                    addons._extract_replacing([], dest, ())
            self.assertEqual(Path(dest, 'old.txt').read_text(), 'previous')
            self.assertEqual(sorted(os.listdir(tmp)), ['addon'])
