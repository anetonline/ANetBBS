"""Platform skips shared by the test suite.

ANetBBS runs on Linux, Windows and FreeBSD from one codebase, but each
OS installs, upgrades and supervises it with its own scripts:
install.sh / update.sh, the root-owned helpers in deploy/ and the
release build tools (build-release.sh, tools/build_*.sh) are Linux only; FreeBSD has its own install
and update scripts with their own tests. Tests that exist to check one
of those Linux-only scripts are decorated @linux_only, so they still run
on every Linux and Docker CI run and are skipped, not failed, on FreeBSD.

Shared application code is never skipped this way: when a shared test
fails on FreeBSD, the code (or the test) gets fixed.
"""
import sys
import unittest

IS_LINUX = sys.platform.startswith('linux')

linux_only = unittest.skipUnless(
    IS_LINUX, 'checks a Linux-only install, upgrade or release-build script')
