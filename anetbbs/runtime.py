"""Which service manager runs this install.

ANETBBS_RUNTIME names it when set: the Docker images and the Windows
service set it. Otherwise it's systemd on Linux, rc.d (daemon(8)
under rc.subr) on FreeBSD and launchd on macOS.
"""
import os
import sys


def detect(environ=None, platform=None):
    environ = os.environ if environ is None else environ
    platform = sys.platform if platform is None else platform
    value = environ.get('ANETBBS_RUNTIME')
    if value:
        return value
    if platform.startswith('freebsd'):
        return 'rcd'
    if platform == 'darwin':
        return 'launchd'
    return 'systemd'


RUNTIME = detect()


# systemd unit -> docker/compose/docker-compose.yml service
_COMPOSE_SERVICE = {
    'anetbbs': 'terminal', 'anetbbs-web': 'web', 'anetbbs-mrc-bridge': 'mrc-bridge',
    'anetbbs-finger': 'finger', 'anetbbs-binkp': 'binkp',
}


def restart_command(unit='anetbbs', runtime=None, *, translate=None):
    """The command a sysop types to restart a service, for messages."""
    runtime = RUNTIME if runtime is None else runtime
    unit = unit[:-len('.service')] if unit.endswith('.service') else unit
    if runtime == 'rcd':
        command = f"service {unit.replace('-', '_')} restart"
        if translate is not None:
            return translate('admin.settings.restart.rcd', '{command} (as root)', command=command)
        return f'{command} (as root)'
    if runtime == 'launchd':
        from .launchd import service_target
        return f'sudo launchctl kickstart -k {service_target(unit)}'
    if runtime == 'windows':
        instruction = 'Restart BBS in the ANetBBS Control Center'
        return translate('admin.settings.restart.windows', instruction) if translate else instruction
    if runtime == 'docker-compose':
        return f'docker compose restart {_COMPOSE_SERVICE.get(unit, unit)}'
    if runtime.startswith('docker'):
        command = 'docker restart <container>'
        if translate is not None:
            return translate('admin.settings.restart.docker',
                             '{command} (the whole BBS restarts)', command=command)
        return f'{command} (the whole BBS restarts)'

    return f'sudo systemctl restart {unit}.service'
