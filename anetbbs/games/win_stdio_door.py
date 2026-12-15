# anetbbs/games/win_stdio_door.py
"""Windows: run a door that talks over stdin/stdout, relayed to the caller.

On Linux, Synchronet JS doors (Node.js and the compat shim, or jsexec) and
built-in Python games run on a pseudo-terminal. On Windows they run with
plain pipes instead, as Synchronet's own Windows build does for programs
whose I/O it intercepts (xtrn.cpp: CreatePipe for stdin/stdout). Pipes pass
the door's bytes through untouched; a Windows pseudo-console (ConPTY) would
re-render the screen and garble CP437 art.

The BBS starts this relay as an ordinary DOOR32 door (win_door.py): it gets
the caller's socket handle, which the BBS side already knows how to read,
write, time out and hang up. The relay starts the real door with pipes and
copies bytes both ways, in real OS threads of its own process. The door
inherits the relay's Job Object, so ending the session ends both.

    python -m anetbbs.games.win_stdio_door --socket HANDLE [--onlcr] -- door args...

--onlcr turns each "\\n" the door writes into "\\r\\n", which a Linux
terminal's output processing does for these doors there.
"""
import argparse
import os
import socket
import subprocess
import sys
import threading


def _relay_output(proc, sock, onlcr):
    """Door stdout -> caller, until the door closes it."""
    fd = proc.stdout.fileno()
    while True:
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        if onlcr:
            data = data.replace(b'\n', b'\r\n')
        try:
            sock.sendall(data)
        except OSError:
            break


def _relay_input(proc, sock):
    """Caller -> door stdin, until the caller hangs up or the door exits."""
    while True:
        try:
            data = sock.recv(4096)
        except OSError:
            data = b''
        if not data:
            break
        try:
            proc.stdin.write(data)
            proc.stdin.flush()
        except (OSError, ValueError):
            break
    # The caller is gone: end the door, as a hang-up does on Linux.
    if proc.poll() is None:
        proc.kill()


def main(argv=None):
    parser = argparse.ArgumentParser(prog='win_stdio_door')
    parser.add_argument('--socket', type=int, required=True,
                        help='the caller socket handle this process inherited')
    parser.add_argument('--onlcr', action='store_true')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    cmd = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not cmd:
        parser.error('no door command given')

    sock = socket.socket(fileno=args.socket)
    sock.setblocking(True)
    env = dict(os.environ)
    env.setdefault('PYTHONUNBUFFERED', '1')
    try:
        proc = subprocess.Popen(  # nosec B603 -- the sysop-configured door command, no shell
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0, env=env)
    except OSError as exc:
        try:
            sock.sendall(f'\r\nThis game could not start: {exc}\r\n'.encode('ascii', 'replace'))
        except OSError:
            pass
        sock.close()
        return 1

    out = threading.Thread(target=_relay_output, args=(proc, sock, args.onlcr), daemon=True)
    inp = threading.Thread(target=_relay_input, args=(proc, sock), daemon=True)
    out.start()
    inp.start()
    code = proc.wait()
    out.join(5)  # the door's last screen
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()
    return code


if __name__ == '__main__':
    sys.exit(main())
