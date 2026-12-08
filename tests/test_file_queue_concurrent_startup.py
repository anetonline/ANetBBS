"""Every ANetBBS service runs the file queue upgrade at startup. When two
start together, one finishes it and the other sees the database change
under it. That must not leave uploads disabled in the slower process."""
from unittest.mock import patch

from tests.test_file_queue_migration import legacy, startup_app  # noqa: F401
from tests.test_file_upload_moderation import app, lab  # noqa: F401


def test_losing_the_startup_race_is_not_a_failure(legacy):  # noqa: F811
    from anetbbs.features import file_queue_schema as schema
    real = schema._migrate_file_queue_sqlite

    def other_process_wins(path, **kwargs):
        real(path, **kwargs)  # the faster service commits the upgrade...
        raise schema.FileQueueMigrationError(  # ...and this one notices
            'Database changed since backup; stop all writers and retry')

    app = startup_app(legacy)
    with patch.object(schema, '_migrate_file_queue_sqlite', side_effect=other_process_wins):
        result = schema.migrate_file_queue_startup(app)
    assert result is not None and result['changed'] is False
    assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is False
    assert app.config['FILE_UPLOADS_ENABLED'] is True
    assert app.config['FILE_QUEUE_MIGRATION_WARNING'] is None


def test_real_failure_still_disables_uploads(legacy):  # noqa: F811
    from anetbbs.features import file_queue_schema as schema
    app = startup_app(legacy)
    with patch.object(schema, '_migrate_file_queue_sqlite',
                      side_effect=schema.FileQueueMigrationError('synthetic failure')):
        assert schema.migrate_file_queue_startup(app) is None
    assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is True
    assert app.config['FILE_UPLOADS_ENABLED'] is False


def test_process_left_disabled_recovers_on_next_upload(lab):  # noqa: F811
    # A process whose own attempt failed, after another process finished the
    # upgrade: the next upload must recheck and go through, without a restart.
    from anetbbs.features import file_queue_schema as schema
    from anetbbs.models import FileQueueEntry
    lab.app.config.update(FILE_UPLOADS_ENABLED=False, FILE_QUEUE_MIGRATION_FAILED=True,
                          FILE_QUEUE_MIGRATION_WARNING='synthetic warning')
    lab.app.extensions['file_queue_uploads_before_failure'] = True
    schema._READY_CACHE.clear()
    try:
        response = lab.upload(name='after-recovery.txt')
        assert response.status_code == 302
        with lab.app.app_context():
            assert FileQueueEntry.query.filter_by(filename='after-recovery.txt').count() == 1
        assert lab.app.config['FILE_UPLOADS_ENABLED'] is True
        assert lab.app.config['FILE_QUEUE_MIGRATION_FAILED'] is False
        assert lab.app.config['FILE_QUEUE_MIGRATION_WARNING'] is None
    finally:
        lab.app.config.update(FILE_UPLOADS_ENABLED=True, FILE_QUEUE_MIGRATION_FAILED=False,
                              FILE_QUEUE_MIGRATION_WARNING=None)
        lab.app.extensions.pop('file_queue_uploads_before_failure', None)
