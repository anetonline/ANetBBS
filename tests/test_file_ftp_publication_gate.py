"""Exercise real FTP command overrides without opening a network listener."""
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask
from pyftpdlib.handlers import FTPHandler
import pytest

from anetbbs.ftp.server import AnetbbsFTPHandler


def handler(admin=False):
    value = object.__new__(AnetbbsFTPHandler)
    value.app = Flask(__name__)
    # Explicit old false values must not bypass the common clean-publication
    # invariant through FTP's post-write callback.
    value.app.config.update(FILE_UPLOADS_ENABLED=True, FILE_MOD_QUEUE_ENABLED=False,
                            FILE_SCAN_REQUIRE_CLEAN=False)
    value._qwk_node_id = None
    value._bbs_user_id = 1
    value.username = 'synthetic-human'
    value._restart_position = 0
    value.respond = Mock()
    value._session_user = Mock(return_value=Mock(is_admin=admin))
    return value


def dispatch(value, command, path):
    def write(_handler, file, mode='w'):
        Path(file).write_bytes(b'synthetic FTP write')
        return file
    def unique(_handler, line):
        path.write_bytes(b'synthetic unique FTP write')
        return str(path)
    with patch.object(FTPHandler, 'ftp_STOR', autospec=True, side_effect=write) as stor, \
            patch.object(FTPHandler, 'ftp_STOU', autospec=True, side_effect=unique) as stou:
        getattr(value, 'ftp_' + command)(str(path))
        return stor.call_count + stou.call_count


@pytest.mark.parametrize('command', ['STOR', 'APPE', 'STOU'])
@pytest.mark.parametrize('admin', [False, True])
def test_human_ftp_cannot_write_or_truncate_before_publication_checks(tmp_path, command, admin):
    value = handler(admin)
    path = tmp_path / 'trusted.txt'
    path.write_bytes(b'trusted published bytes')
    assert dispatch(value, command, path) == 0
    assert path.read_bytes() == b'trusted published bytes'
    value.respond.assert_called_once()
    assert value.respond.call_args.args[0].startswith('550 ')


@pytest.mark.parametrize('command', ['STOR', 'APPE', 'STOU'])
def test_qwk_packet_accounts_retain_separate_write_protocol(tmp_path, command):
    value = handler()
    value._qwk_node_id = 42
    value.app.config.update(FILE_UPLOADS_ENABLED=False, FILE_MOD_QUEUE_ENABLED=True)
    path = tmp_path / 'synthetic.rep'
    assert dispatch(value, command, path) == 1
    assert path.is_file()


@pytest.mark.parametrize('command', ['STOR', 'APPE', 'STOU'])
def test_missing_application_keeps_human_ftp_closed(tmp_path, command):
    value = handler()
    value.app = None
    path = tmp_path / 'unreviewed.txt'
    with patch.dict('os.environ', {'FILE_UPLOADS_ENABLED': 'true', 'FILE_MOD_QUEUE_ENABLED': 'false',
                                  'FILE_SCAN_REQUIRE_CLEAN': 'false'}):
        assert dispatch(value, command, path) == 0
    assert not path.exists()
