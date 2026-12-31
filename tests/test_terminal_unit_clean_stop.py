"""anetbbs.service: a stop signals only the BBS, not the doors.

systemd's default (KillMode=control-group) sends SIGTERM to every process
of the service, so a door was ended in the middle of the save the BBS was
giving it time for. New installs get the setting in the unit, existing
ones in a drop-in, and a sysop's own value is never overridden.
"""
import re
from pathlib import Path

import pytest

from anetbbs.core.stopping import STOP_GRACE
from tests.test_update_sh_mail_unit_hardening_upgrade import _run

ROOT = Path(__file__).resolve().parents[1]
DROPIN = Path('anetbbs.service.d', '15-clean-stop.conf')
OLD_UNIT = """[Service]
ProtectHome=read-only
ExecStart=/opt/anetbbs/venv/bin/anetbbs
"""


def _unit(name):
    text = (ROOT / name).read_text()
    if name.endswith('.sh'):
        text = re.search(r'cat > /etc/systemd/system/anetbbs\.service << SVCEOF\n'
                         r'(.*?)\nSVCEOF', text, re.S).group(1)
    return text


@pytest.fixture
def root(tmp_path):
    return tmp_path


@pytest.mark.parametrize('name', ['install.sh', 'update.sh', 'deploy/anetbbs.service',
                                  'deploy/user/anetbbs.service'])
def test_every_unit_leaves_doors_time_to_save(name):
    unit = _unit(name)
    assert re.findall(r'^KillMode=(.*)$', unit, re.M) == ['mixed']
    limit = int(re.search(r'^TimeoutStopSec=(\d+)$', unit, re.M).group(1))
    assert limit > STOP_GRACE + 5       # the supervisor's own limit for workers


def test_an_existing_install_gets_a_dropin(root):
    (root / 'anetbbs.service').write_text(OLD_UNIT)
    _run(root)
    lines = (root / DROPIN).read_text().splitlines()
    assert lines[-3:] == ['[Service]', 'KillMode=mixed', 'TimeoutStopSec=45']
    assert (root / 'anetbbs.service').read_text() == OLD_UNIT


def test_a_sysops_own_setting_wins(root):
    (root / 'anetbbs.service').write_text(OLD_UNIT)
    own = root / 'anetbbs.service.d' / 'zz-stop-timeout.conf'
    own.parent.mkdir()
    own.write_text('[Service]\nTimeoutStopSec=90\n')
    _run(root)
    assert 'TimeoutStopSec' not in (root / DROPIN).read_text()
    assert 'KillMode=mixed' in (root / DROPIN).read_text()


def test_a_new_install_needs_no_dropin(root):
    (root / 'anetbbs.service').write_text(_unit('update.sh'))
    _run(root)
    assert not (root / DROPIN).exists()
