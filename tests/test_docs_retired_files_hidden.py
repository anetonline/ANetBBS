"""A doc removed from docs/ stays on disk after an upgrade (updates never
delete old files). The docs pages must neither list nor serve it."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from werkzeug.exceptions import NotFound

from anetbbs.web import docs as docs_mod


class RetiredDocsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        (self.base / '01-guide.md').write_text('# Guide\n')
        (self.base / 'DEVELOPMENT-WORKFLOW.md').write_text('# Internal notes\n')
        patcher = patch.object(docs_mod, '_docs_dir', return_value=self.base)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_leftover_file_is_not_listed(self):
        self.assertEqual([d['slug'] for d in docs_mod._list_docs()], ['01-guide'])

    def test_leftover_file_is_not_served(self):
        with self.assertRaises(NotFound):
            docs_mod.view('DEVELOPMENT-WORKFLOW')

    def test_not_shipped_in_the_repository(self):
        root = Path(__file__).resolve().parents[1]
        for name in docs_mod.RETIRED_DOCS:
            self.assertFalse((root / 'docs' / f'{name}.md').exists())


if __name__ == '__main__':
    unittest.main()
