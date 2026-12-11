# anetbbs/winsvc/client.py
"""Talk to the running supervisor's control port.

Programs the supervisor starts (the web admin among them) find the port
and token in their environment. Anything else (the command line, the
tray app) reads data/run/supervisor.json, which only administrators and
the service account can open.
"""
import json
import os
import socket

from . import programs as P


class SupervisorUnavailable(Exception):
    pass


def _endpoint(install_dir=None):
    port = os.environ.get('ANETBBS_SUPERVISOR_PORT')
    token = os.environ.get('ANETBBS_SUPERVISOR_TOKEN')
    if port and token:
        return int(port), token
    path = P.run_dir(install_dir) / 'supervisor.json'
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        return int(data['port']), str(data['token'])
    except FileNotFoundError:
        raise SupervisorUnavailable('the ANetBBS service is not running')
    except PermissionError:
        raise SupervisorUnavailable('run this as an administrator to control the ANetBBS service')
    except (OSError, ValueError, KeyError) as exc:
        raise SupervisorUnavailable(f'cannot read {path}: {exc}')


def call(cmd, name=None, timeout=10.0, install_dir=None, **extra):
    port, token = _endpoint(install_dir)
    req = {'token': token, 'cmd': cmd}
    if name is not None:
        req['name'] = name
    req.update(extra)
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=timeout) as s:
            s.sendall(json.dumps(req).encode('utf-8') + b'\n')
            line = s.makefile('rb').readline(4 * 1024 * 1024)
    except OSError as exc:
        raise SupervisorUnavailable(f'the ANetBBS service is not answering ({exc})')
    try:
        return json.loads(line.decode('utf-8'))
    except ValueError:
        raise SupervisorUnavailable('the ANetBBS service sent an unreadable reply')
