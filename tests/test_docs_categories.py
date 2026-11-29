"""Keep new guides out of the catch-all while preserving custom documentation."""
import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.web.docs import _categorize, _list_docs


class DocsCategoryTests(unittest.TestCase):
    def test_every_shipped_guide_has_exactly_one_named_category(self):
        docs = _list_docs()
        self.assertTrue(docs, 'expected the repository documentation directory')
        categories = _categorize(docs)
        other = next((c['docs'] for c in categories if c['name'] == 'Other'), [])
        self.assertEqual([d['slug'] for d in other], [],
                         'add new guides to DOC_CATEGORIES instead of leaving them in Other')
        self.assertEqual(Counter(d['slug'] for d in docs),
                         Counter(d['slug'] for c in categories for d in c['docs']),
                         'each guide must appear exactly once in the navigation')

    def test_unlisted_custom_guide_stays_visible(self):
        docs = _list_docs()
        custom = {'slug': 'custom-sysop-guide', 'title': 'Custom SysOp Guide', 'order': 999}
        categories = _categorize(docs + [custom])
        self.assertEqual(categories[-1]['name'], 'Other')
        self.assertEqual(categories[-1]['docs'], [custom])
        self.assertEqual(Counter(d['slug'] for d in docs + [custom]),
                         Counter(d['slug'] for c in categories for d in c['docs']))


if __name__ == '__main__':
    unittest.main()
