# anetbbs/winsvc/freshclam.py
"""Keep the bundled ClamAV's virus signatures up to date (Windows).

The Windows service runs this as its `clamav` program when Setup installed
ClamAV (<install>\\clamav). It runs ClamAV's freshclam at start and every
two hours after (ClamAV's own default is 12 checks a day), into
data\\clamav\\db, where anetbbs/features/virus_scan.py looks for them. Until
the first download finishes, uploads are scanned with Microsoft Defender.

On Linux the distribution's clamav-freshclam service does this job.
"""
import logging
import subprocess
import sys
import time
from pathlib import Path

INSTALL_DIR = Path(__file__).resolve().parent.parent.parent
CHECK_EVERY = 2 * 3600
RETRY_AFTER = 3600

logger = logging.getLogger('anetbbs.freshclam')


def paths(install_dir=None):
    root = Path(install_dir or INSTALL_DIR)
    return {
        'freshclam': root / 'clamav' / 'freshclam.exe',
        'conf': root / 'data' / 'clamav' / 'freshclam.conf',
        'db': root / 'data' / 'clamav' / 'db',
    }


def write_config(p):
    """freshclam needs a config file; ours only says where the signatures go."""
    p['db'].mkdir(parents=True, exist_ok=True)
    p['conf'].write_text(
        '# Written by ANetBBS (anetbbs/winsvc/freshclam.py) at every start.\n'
        f'DatabaseDirectory {p["db"]}\n'
        'DatabaseMirror database.clamav.net\n',
        encoding='utf-8')


def update_once(p):
    write_config(p)
    proc = subprocess.run(
        [str(p['freshclam']), f'--config-file={p["conf"]}', '--stdout'],
        stdin=subprocess.DEVNULL, check=False, cwd=str(p['freshclam'].parent))
    return proc.returncode


def main(install_dir=None, sleep=time.sleep, once=False):
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s',
                        stream=sys.stdout)
    p = paths(install_dir)
    if not p['freshclam'].is_file():
        # Not installed: idle rather than exit, so the service doesn't
        # restart this over and over. Run Setup and tick ClamAV to add it.
        logger.warning('ClamAV is not installed (%s); nothing to update', p['freshclam'])
        while not once:
            sleep(24 * 3600)
        return 1
    while True:
        code = update_once(p)
        # freshclam: 0 updated, 1 already up to date; anything else failed.
        if code in (0, 1):
            logger.info('Virus signatures are up to date')
            wait = CHECK_EVERY
        else:
            logger.warning('freshclam failed (exit %s); trying again in an hour', code)
            wait = RETRY_AFTER
        if once:
            return 0 if code in (0, 1) else code
        sleep(wait)


if __name__ == '__main__':
    sys.exit(main())
