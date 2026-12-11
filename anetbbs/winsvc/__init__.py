# anetbbs/winsvc/__init__.py
"""Running ANetBBS as a Windows service.

On Linux every BBS program is its own systemd unit. On Windows one
service ("ANetBBS") runs a small supervisor that keeps the same programs
going, the way the single-container Docker image uses supervisord:

    programs.py   the program table and which ones this install enables
    supervisor.py starts, restarts and stops the programs; local control port
    client.py     talks to the control port (web admin, tray app, CLI)
    scm.py        the Windows Service Control Manager glue (ctypes, no pywin32)
    __main__.py   `python -m anetbbs.winsvc ...` commands
"""
