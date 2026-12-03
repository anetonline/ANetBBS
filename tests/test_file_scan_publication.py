"""Scanner exit/error classification; subprocess results are simulated, not AV."""
import subprocess
from unittest.mock import patch

import pytest


@pytest.mark.parametrize('code,stdout,status', [
    (0, '', 'clean'),
    (1, '/synthetic/file.txt: Synthetic.Signature FOUND\n', 'infected'),
    (2, 'synthetic scanner failure', 'unchecked'),
])
def test_scanner_exit_requires_completed_clean_result(tmp_path, code, stdout, status):
    from anetbbs.features.virus_scan import scan_path, scan_result_allows_publish
    path = tmp_path / 'synthetic.txt'
    path.write_bytes(b'harmless synthetic file')
    with patch('anetbbs.features.virus_scan.subprocess.run', return_value=subprocess.CompletedProcess(
            ['synthetic-scanner'], code, stdout=stdout, stderr='')) as run:
        result = scan_path(str(path))
    run.assert_called_once()
    assert result.status == status
    assert scan_result_allows_publish(result) is (status == 'clean')


@pytest.mark.parametrize('error', [FileNotFoundError('synthetic missing scanner'),
                                        subprocess.TimeoutExpired('synthetic-scanner', 1),
                                        OSError('synthetic scanner failure')])
def test_unavailable_error_or_timeout_never_means_clean(tmp_path, error):
    from anetbbs.features.virus_scan import scan_path, scan_result_allows_publish
    path = tmp_path / 'synthetic.txt'
    path.write_bytes(b'harmless synthetic file')
    with patch('anetbbs.features.virus_scan.subprocess.run', side_effect=error):
        result = scan_path(str(path))
    assert result.status == 'unchecked'
    assert not scan_result_allows_publish(result)


def test_clean_compatibility_result_preserves_original_four_fields():
    from anetbbs.features.virus_scan import ScanResult, scan_result_allows_publish
    result = ScanResult(False, '', 'clean', True)
    assert tuple(result) == (False, '', 'clean', True)
    assert result.checked and result.clean and scan_result_allows_publish(result)
    assert not scan_result_allows_publish(None)
    assert not scan_result_allows_publish(result._replace(message='scanner disabled'))
