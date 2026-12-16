# anetbbs/winsvc/__main__.py
"""python -m anetbbs.winsvc <command>

  run                     run every enabled program in this window (Ctrl+C stops)
  install | uninstall     add or remove the Windows service (as administrator)
  start | stop            start or stop the Windows service
  status                  service state and each program's state
  restart [PROGRAM|all]   restart one program, or all of them
  enable | disable PROGRAM  turn a program on or off for good
  logs PROGRAM [LINES]    show the end of a program's log
  setup [--answers FILE] [--no-service] [--enable PROGRAM]...
                          first-time setup (the installer runs this; --enable
                          switches on a program whose tool Setup just installed)
  remove                  remove the service and firewall rules (the uninstaller runs this)
  firewall [lan|internet] open the BBS's ports to the local network or to everyone
                          (no argument: update the rules, keeping the current choice)
"""
import sys

from . import programs as P


def _print_status():
    from .client import call, SupervisorUnavailable
    if sys.platform == 'win32':
        from . import scm
        print(f'Service: {scm.query_state() or "not installed"}')
    try:
        resp = call('status')
    except SupervisorUnavailable as exc:
        print(f'Programs: unavailable ({exc})')
        return 1
    for p in resp.get('programs', []):
        flag = 'on ' if p['enabled'] else 'off'
        pid = f"pid {p['pid']}" if p['pid'] else ''
        print(f"  {p['name']:<11} {flag} {p['state']:<9} {pid:<10} {p['description']}")
    return 0


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ('-h', '--help', 'help'):
        print(__doc__)
        return 0
    cmd, rest = args[0], args[1:]

    if cmd == 'run':
        import logging
        from .supervisor import Supervisor
        logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
        sup = Supervisor()
        sup.start()
        try:
            while not sup.wait(1):
                pass
        except KeyboardInterrupt:
            pass
        finally:
            sup.shutdown()
        return 0

    if cmd == 'status':
        return _print_status()

    if cmd == 'setup':
        from .setup import setup
        answers = rest[rest.index('--answers') + 1] if '--answers' in rest else None
        enable = [rest[i + 1] for i, v in enumerate(rest[:-1]) if v == '--enable']
        from .setup import setup_logger
        return setup(answers_path=answers, service='--no-service' not in rest, enable=enable,
                     log=setup_logger())

    if cmd in ('restart', 'enable', 'disable', 'logs'):
        from .client import call, SupervisorUnavailable
        name = rest[0] if rest else ('all' if cmd == 'restart' else None)
        if name is None or (name not in P.PROGRAMS and not (cmd == 'restart' and name == 'all')):
            print(f'Name a program: {", ".join(P.PROGRAMS)}')
            return 2
        try:
            if cmd == 'logs':
                resp = call('tail', name, lines=int(rest[1]) if len(rest) > 1 else 200)
                print(resp.get('text', resp.get('error', '')))
            elif name == 'all':
                resp = call('restart_all')
            else:
                resp = call(cmd, name)
        except SupervisorUnavailable as exc:
            print(exc)
            return 1
        if not resp.get('ok'):
            print(resp.get('error'))
            return 1
        return 0

    if sys.platform != 'win32':
        print('That command only works on Windows.')
        return 2
    from . import scm
    if cmd == 'install':
        scm.install()
        print('Installed the ANetBBS service.')
        return 0
    if cmd == 'remove':
        from .setup import remove
        return remove()
    if cmd == 'firewall':
        from .setup import apply_firewall
        if rest and rest[0] not in ('lan', 'internet'):
            print('Say who may connect: lan or internet (or nothing, to keep the current choice)')
            return 2
        apply_firewall(P.INSTALL_DIR, rest[0] if rest else None)
        print('Windows Firewall rules updated.')
        return 0
    if cmd == 'uninstall':
        scm.uninstall()
        print('Removed the ANetBBS service.')
        return 0
    if cmd == 'start':
        ok = scm.start()
        print('Started.' if ok else 'The service did not reach RUNNING; see logs\\service.log.')
        return 0 if ok else 1
    if cmd == 'stop':
        ok = scm.stop()
        print('Stopped.' if ok else 'The service did not stop in time.')
        return 0 if ok else 1
    print(__doc__)
    return 2


if __name__ == '__main__':
    sys.exit(main())
