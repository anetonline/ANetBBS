"""The ANotherNetwork file areas seeded at first start had no folders until
a file arrived, so every listing refresh logged "cannot find the path"
and the areas showed nothing. Seeding now creates each folder, inside
data/files only: an area a sysop points elsewhere is never touched."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class SeededFileAreaFolderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import anetbbs.config as cfg_mod
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI

    @classmethod
    def tearDownClass(cls):
        import anetbbs.config as cfg_mod
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri

    def setUp(self):
        import anetbbs.config as cfg_mod
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.data = os.path.join(self._tmp.name, 'data')
        os.makedirs(self.data)
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = (
            f"sqlite:///{os.path.join(self._tmp.name, 't.db')}")
        from anetbbs.web_app import create_app
        self.app = create_app('testing')
        self.app.config['TESTING'] = True
        self.app.config['DATA_DIR'] = self.data
        # Runs before the temp folder goes: Windows can't delete an open
        # database file.
        self.addCleanup(self._close_db)
        # create_app() already seeded with the test runtime's own data
        # folder; start these areas over under this test's DATA_DIR.
        from anetbbs.models import db, FileArea
        with self.app.app_context():
            db.create_all()
            FileArea.query.filter(FileArea.tag.like('ANN.FILES.%')).delete(
                synchronize_session=False)
            db.session.commit()

    def _close_db(self):
        from anetbbs.models import db
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()

    def _seed(self):
        from anetbbs.models import db
        from anetbbs.web_app import _create_default_data
        db.create_all()
        _create_default_data()

    def _areas(self):
        from anetbbs.models import FileArea
        return FileArea.query.filter(FileArea.tag.like('ANN.FILES.%')).all()

    def test_new_install_gets_every_folder(self):
        with self.app.app_context():
            self._seed()
            areas = self._areas()
            self.assertEqual(len(areas), 9)
            for area in areas:
                self.assertTrue(os.path.isdir(area.storage_path), area.tag)
                self.assertEqual(os.path.dirname(area.storage_path),
                                 os.path.join(self.data, 'files'))

    def test_missing_folder_on_an_existing_install_is_made_again(self):
        from anetbbs.models import FileArea
        with self.app.app_context():
            self._seed()
            area = FileArea.query.filter_by(tag='ANN.FILES.DOORS').first()
            os.rmdir(area.storage_path)
            self._seed()
            self.assertTrue(os.path.isdir(area.storage_path))

    def test_area_pointed_elsewhere_is_left_alone(self):
        from anetbbs.models import db, FileArea
        nas = os.path.join(self._tmp.name, 'nas', 'retro')
        with self.app.app_context():
            self._seed()
            area = FileArea.query.filter_by(tag='ANN.FILES.RETRO').first()
            area.storage_path = nas
            db.session.commit()
            self._seed()
            self.assertFalse(os.path.exists(os.path.dirname(nas)))


if __name__ == '__main__':
    unittest.main()
