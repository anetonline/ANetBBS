"""Regression test for a real architectural bug found while investigating
a second peer sysop's report of multi-minute stalls on BRAND NEW BinkP
connections -- including a tiny (2236-byte) push that got no M_GOT
before the peer gave up and disconnected, logging it as failed and
re-queuing the same bundle for retry.

anetbbs/echomail/binkp_server.py runs ONE asyncio event loop
(asyncio.start_server in _serve()) shared by EVERY inbound connection.
The prior fix (see test_binkp_finish_before_import_ordering.py) moved
import to run after THIS session's own socket close, which protects
THAT session's own protocol timing -- but the import itself (DB writes,
ZIP extraction, regex parsing, potentially thousands of messages during
a large catch-up) was still running as SYNCHRONOUS code directly on the
shared event loop, monopolizing it and starving every OTHER concurrent
connection -- including one that hadn't even finished its handshake yet.

Fix: _handle_connection() now runs the whole import+poll-log step via
asyncio.to_thread(), so a slow import can't block the event loop from
servicing other sessions.

This test proves the non-blocking property directly: while one
connection's import is held open (a real blocking wait, not a mock),
a concurrently-scheduled lightweight watchdog coroutine must still get
to run while it does -- if the fix regressed back to inline synchronous
execution, the watchdog would be frozen out until the "import"
finished, and the assertion below would fail. It checks the order of
events, not elapsed time, so machine speed can't change the result.
"""
import asyncio
import threading
import struct
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _frame(is_command, payload):
    word = (0x8000 if is_command else 0) | (len(payload) & 0x7FFF)
    return struct.pack('>H', word) + payload


def _cmd_payload(cmd, text=''):
    return bytes([cmd]) + text.encode('latin-1', errors='replace')


class _FakeWriter:
    def __init__(self):
        self.sent = []
        self.closed = False

    def get_extra_info(self, key):
        return ('127.0.0.1', 12345) if key == 'peername' else None

    def write(self, data):
        self.sent.append(data)

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


class _ScriptedReader:
    def __init__(self, frames):
        self._buf = b''.join(_frame(is_cmd, payload) for is_cmd, payload in frames)
        self._pos = 0

    async def readexactly(self, n):
        if self._pos + n > len(self._buf):
            raise asyncio.IncompleteReadError(
                partial=self._buf[self._pos:], expected=n)
        data = self._buf[self._pos:self._pos + n]
        self._pos += n
        return data

    async def read(self, n):
        return b''


class _FakeColumn:
    def __init__(self, name):
        self.name = name

    def in_(self, values):
        return ('in', self.name, set(values))

    def isnot(self, value):
        return ('isnot_none', self.name, None)


class _FakeQuery:
    def __init__(self, rows, predicates=None):
        self._rows = list(rows)
        self._predicates = list(predicates or [])

    def filter(self, *criteria):
        return _FakeQuery(self._rows, self._predicates + list(criteria))

    def filter_by(self, **kwargs):
        extra = [('eq', k, v) for k, v in kwargs.items()]
        return _FakeQuery(self._rows, self._predicates + extra)

    def order_by(self, *args, **kwargs):
        return self

    def get(self, _id):
        return self._rows[0] if self._rows else None

    def _matches(self, row):
        for kind, name, value in self._predicates:
            attr = getattr(row, name, None)
            if kind == 'in' and attr not in value:
                return False
            if kind == 'isnot_none' and attr is None:
                return False
            if kind == 'eq' and attr != value:
                return False
        return True

    def first(self):
        for row in self._rows:
            if self._matches(row):
                return row
        return None

    def all(self):
        return [row for row in self._rows if self._matches(row)]


class _FakeEchomailNetwork:
    def __init__(self, id, hub_address=None, network_type='binkp',
                binkp_password=None, our_address=None,
                hub_identity_id=None, name='Net'):
        self.id = id
        self.hub_address = hub_address
        self.network_type = network_type
        self.binkp_password = binkp_password
        self.our_address = our_address
        self.hub_identity_id = hub_identity_id
        self.name = name


class _NoOpSession:
    def add(self, *a, **k):
        pass

    def commit(self, *a, **k):
        pass

    def rollback(self, *a, **k):
        pass

    def flush(self, *a, **k):
        pass


def _minimal_fts_packet():
    hdr = bytearray(58)
    struct.pack_into('<H', hdr, 18, 2)
    return bytes(hdr)


class ImportOffEventLoopTests(unittest.TestCase):
    def test_slow_import_does_not_block_a_concurrent_watchdog(self):
        from anetbbs.echomail import binkp_server as mod
        from anetbbs.models import EchomailNetwork, EchomailMessage, HatchQueue, FreqRequest, db

        import_started = threading.Event()
        loop_proved_alive = threading.Event()
        import_finished = threading.Event()

        def _slow_import_pkt_payload(pkt_bytes, network_id, filename, peer_address=None, origin_ip=None, **_kw):
            # A REAL blocking wait: the "import" holds on until the event
            # loop has ticked several times while it runs (or 10 s pass).
            # Run inline on the loop (the regression), no tick can happen
            # during it at all. This proves the point by order of events,
            # not wall-clock gaps, so a briefly paused CI machine can't
            # fail it and a fast one can't hide the regression.
            import_started.set()
            loop_proved_alive.wait(10)
            import_finished.set()
            return 0

        network = _FakeEchomailNetwork(
            id=1, hub_address='1:200/100', network_type='binkp',
            binkp_password='secret', our_address='1:1/1')

        pkt_bytes = _minimal_fts_packet()
        frames = [
            (True,  _cmd_payload(mod.CMD_ADR, '1:200/100')),
            (True,  _cmd_payload(mod.CMD_PWD, 'secret')),
            (True,  _cmd_payload(mod.CMD_FILE, f'test.pkt {len(pkt_bytes)} 0 0')),
            (False, pkt_bytes),
            (True,  _cmd_payload(mod.CMD_EOB)),
        ]

        EchomailNetwork.query = _FakeQuery([network])
        EchomailMessage.query = _FakeQuery([])
        HatchQueue.query = _FakeQuery([])
        FreqRequest.query = _FakeQuery([])

        ticks_during_import = []

        async def _watchdog():
            # Ticks every 20 ms until the import has finished, counting the
            # ticks that happen while it is running.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 30
            while not import_finished.is_set() and loop.time() < deadline:
                if import_started.is_set():
                    ticks_during_import.append(loop.time())
                    if len(ticks_during_import) >= 3:
                        loop_proved_alive.set()
                await asyncio.sleep(0.02)

        async def _run_both():
            writer = _FakeWriter()
            reader = _ScriptedReader(frames)
            await asyncio.gather(
                mod._handle_connection(reader, writer, '1:1/1', 'ANetBBS'),
                _watchdog(),
            )

        try:
            with patch.object(EchomailNetwork, 'hub_address', _FakeColumn('hub_address')), \
                 patch.object(EchomailMessage, 'network_id', _FakeColumn('network_id')), \
                 patch.object(EchomailMessage, 'direction', _FakeColumn('direction')), \
                 patch.object(EchomailMessage, 'sent_at', _FakeColumn('sent_at')), \
                 patch.object(db, 'init_app', lambda app: None), \
                 patch.object(db, 'session', _NoOpSession()), \
                 patch('anetbbs.echomail.tosser.get_pending_netmail_for_network', lambda network_id, include_hold=False: []), \
                 patch.object(mod, '_import_pkt_payload', _slow_import_pkt_payload):
                asyncio.run(_run_both())
        finally:
            del EchomailNetwork.query
            del EchomailMessage.query
            del HatchQueue.query
            del FreqRequest.query

        self.assertTrue(import_started.is_set(),
                        'the received packet was never handed to the importer')
        # The decisive check. If _handle_connection's import ever runs
        # inline again instead of via asyncio.to_thread(), the event loop
        # can't schedule anything -- the watchdog included -- until the
        # import returns, so no tick lands while it runs.
        self.assertGreaterEqual(
            len(ticks_during_import), 3,
            'the event loop did not run while the import was in progress -- '
            'the import is blocking the shared event loop instead of running '
            'in a background thread (see _handle_connection\'s '
            'asyncio.to_thread(_import_and_log) call)')

if __name__ == '__main__':
    unittest.main()
