"""Which service manager runs this install.

ANETBBS_RUNTIME names it when set: the Docker images and the Windows
service set it. Otherwise it's systemd on Linux and rc.d (daemon(8)
under rc.subr) on FreeBSD.
"""
import os
import sys


def detect(environ=None, platform=None):
    environ = os.environ if environ is None else environ
    platform = sys.platform if platform is None else platform
    value = environ.get('ANETBBS_RUNTIME')
    if value:
        return value
    return 'rcd' if platform.startswith('freebsd') else 'systemd'


RUNTIME = detect()


def restart_command(unit='anetbbs', runtime=None):
    """The command a sysop types to restart a service, for messages."""
    runtime = RUNTIME if runtime is None else runtime
    unit = unit[:-len('.service')] if unit.endswith('.service') else unit
    if runtime == 'rcd':
        return f"service {unit.replace('-', '_')} restart (as root)"
    if runtime == 'windows':
        return 'Restart BBS in the ANetBBS Control Center'
    if runtime.startswith('docker'):
        return 'docker compose restart (or restart the container)'

    return f'sudo systemctl restart {unit}.service'
