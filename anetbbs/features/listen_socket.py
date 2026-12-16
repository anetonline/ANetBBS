# anetbbs/features/listen_socket.py
"""Socket option for a listening socket that means the same on every OS.

On Linux, SO_REUSEADDR only lets a server restart without waiting for old
connections in TIME_WAIT. On Windows it means something else: it lets the
socket bind to a port another program is actively using, so both end up
sharing it and connections can reach the wrong one. Windows' equivalent
of a safe server bind is SO_EXCLUSIVEADDRUSE, which refuses a port that
is already taken on the same address.

It does not stop a bind to 127.0.0.1:N while another program listens on
0.0.0.0:N; Windows allows that whatever the options, and FreeBSD (BSD
SO_REUSEADDR) allows it too, where Linux refuses. A listener that just
needs some free port should bind port 0 off Linux (see DosBridge.start).
"""
import os
import socket


def set_server_reuse(sock):
    """Set the restart-friendly option for a server socket, safely on Windows."""
    if os.name == 'nt':
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
