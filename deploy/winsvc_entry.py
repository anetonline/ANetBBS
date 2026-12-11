# deploy/winsvc_entry.py
"""The program Windows runs for the ANetBBS service.

Windows starts services in C:\\Windows\\System32, where `python -m
anetbbs...` can't find the package, so the service runs this file
instead: it puts the install folder on sys.path and hands over to
anetbbs/winsvc/scm.py.
"""
import os
import sys

INSTALL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, INSTALL_DIR)
os.chdir(INSTALL_DIR)

from anetbbs.winsvc.scm import run_service  # noqa: E402

run_service()
