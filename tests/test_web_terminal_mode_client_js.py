"""Client reconnection state after a web restart, using the real inline JS."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest


def test_terminal_can_connect_again_after_process_loss_without_reload():
    node = shutil.which('node') or shutil.which('nodejs')
    if not node:
        pytest.skip('node not installed')
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run([node, str(root / 'tests/js/terminal_disconnect_spec.js')],
                            capture_output=True, text=True, timeout=15, cwd=root)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'passed': ['external', 'local'], 'network_connections': 0}
