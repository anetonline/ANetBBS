"""Every release entry in docs/CHANGELOG.md must start with a `## `
heading: web/docs.py paginates on those, and v1.1.81-v1.1.95 used `# `,
so all of them were shown as one header repeated on every page."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ChangelogHeadingTests(unittest.TestCase):
    def test_only_the_title_uses_a_level_one_heading(self):
        text = (ROOT / 'docs/CHANGELOG.md').read_text(encoding='utf-8')
        level_one = [l for l in text.splitlines() if re.match(r'# \S', l)]
        self.assertEqual(level_one, ['# ANetBBS Changelog'])

    def test_newest_release_is_its_own_page(self):
        from anetbbs.web.docs import _split_changelog
        version = (ROOT / 'VERSION').read_text().strip().lstrip('v')
        header, entries = _split_changelog((ROOT / 'docs/CHANGELOG.md').read_text(encoding='utf-8'))
        self.assertNotIn('## ', header)
        self.assertTrue(entries[0].startswith(f'## v{version} '), entries[0][:60])
        # The header names the current version too.
        self.assertIn(f'`v{version}`', header)


if __name__ == '__main__':
    unittest.main()
