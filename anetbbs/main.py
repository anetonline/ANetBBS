# anetbbs/main.py
"""Telnet/SSH/rlogin entry point for ANetBBS.

Console script: `anetbbs` -> anetbbs.main:main
"""
import asyncio
import logging
import signal
import sys
import os

# Pin DATABASE_URL to an absolute path derived from this file's own location
# before any anetbbs imports — mirroring what deploy/serve.py does for the
# web process. Without this, the telnet/SSH service falls back to whatever
# DATABASE_URL is in the environment. If it's absent (e.g. wizard install
# wrote SQLALCHEMY_DATABASE_URI instead) or wrong, anetbbs.config resolves
# DATA_DIR from config.py's location in the venv site-packages, which doesn't
# exist, causing "unable to open database file" on every DB query.
_INSTALL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ['DATABASE_URL'] = (
    os.environ.get('ANETBBS_DB_URL')          # explicit operator override
    or os.environ.get('DATABASE_URL')         # from .env / systemd EnvironmentFile
    or f'sqlite:///{_INSTALL_DIR}/data/anetbbs.db'
)

from anetbbs.core.session import BBSSession
from anetbbs.core.service_locator import ServiceLocator
from anetbbs.features.chat import ChatManager
from anetbbs.config import get_config

# Set up logging once. We do this at import time so a fresh
# `anetbbs --version` or `anetbbs --help` doesn't crash on a missing
# logger — but the FileHandler is the tricky bit. Past versions hard-
# coded `FileHandler('bbs.log')`, which resolves relative to the
# CWD at process start. Running the CLI from /tmp left
# `/tmp/bbs.log` lingering owned by the wrong user, and every later
# CLI invocation from /tmp blew up with PermissionError before the
# argparse even saw the args. We now:
#   1. Resolve the log path to an absolute location next to the
#      installed package (or honour an explicit ANETBBS_LOG_FILE env
#      override, useful for journald-only setups).
#   2. Treat the FileHandler as best-effort — if we can't open the
#      file, log only to stdout. The service's logs still hit the
#      systemd journal regardless.
def _build_log_handlers():
    handlers = [logging.StreamHandler(sys.stdout)]
    log_path = os.environ.get('ANETBBS_LOG_FILE') or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        'bbs.log')
    try:
        handlers.append(logging.FileHandler(log_path))
    except (OSError, PermissionError):
        # Common cases: read-only filesystem, leftover root-owned
        # /tmp/bbs.log, install dir mounted noexec. Falling back to
        # stdout-only is harmless — systemd captures it.
        sys.stderr.write(
            f'anetbbs: warning: cannot open log file {log_path!r}; '
            f'logging to stdout only.\n')
    return handlers

# Written from a background thread (anetbbs/log_queue.py): a stalled
# disk or journald must never freeze every caller's session.
from anetbbs import log_queue as _log_queue
_log_queue.install(_build_log_handlers(), level=logging.INFO,
                   fmt='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


class BBSServer:
    def __init__(self, config=None):
        self.config = config or {
            'server': {'host': '0.0.0.0', 'port': 2233}
        }
        self.server = None
        self.running = True
        self.active_connections = set()
        self._shutdown_event = asyncio.Event()

    async def handle_connection(self, reader, writer):
        addr = writer.get_extra_info('peername')
        logger.info(f'New connection from {addr}')

        self.active_connections.add(writer)

        session = BBSSession(reader, writer, self.config)
        # This listener speaks telnet: door bridges must decode its IAC
        # traffic (see games/telnet_input.py). Other transports leave it off.
        session.telnet_input = True
        chat_manager = ChatManager(session)
        ServiceLocator.register('chat_manager', chat_manager)

        try:
            await session.start()
        except Exception as e:
            logger.error(f"Unhandled exception in client_connected_cb\n{writer.transport}")
            logger.exception(e)
        finally:
            if not writer.is_closing():
                writer.close()
                try:
                    await writer.wait_closed()
                except ConnectionError as e:
                    # The caller already hung up. Windows reports this as
                    # WinError 10053 (ConnectionAbortedError) on every
                    # normal disconnect, so it is not an error.
                    logger.debug(f"Connection for {addr} already closed by peer: {e}")
                except Exception as e:
                    logger.error(f"Error closing connection for {addr}: {e}")

            self.active_connections.discard(writer)
            ServiceLocator.clear()
            logger.info(f'Connection closed for {addr}')

    async def close_all_connections(self):
        if self.active_connections:
            logger.info(f"Closing {len(self.active_connections)} active connections...")
            close_tasks = []
            for writer in self.active_connections:
                if not writer.is_closing():
                    writer.close()
                    close_tasks.append(writer.wait_closed())
            if close_tasks:
                await asyncio.gather(*close_tasks, return_exceptions=True)
            self.active_connections.clear()

    def stop(self):
        if not self._shutdown_event.is_set():
            logger.info("Shutting down server...")
            self._shutdown_event.set()
            self.running = False
            if self.server:
                self.server.close()

    async def shutdown(self):
        self.stop()
        await self.close_all_connections()
        if self.server:
            await self.server.wait_closed()
        logger.info("Server shutdown complete")

    async def start(self):
        try:
            self.server = await asyncio.start_server(
                self.handle_connection,
                self.config['server']['host'],
                self.config['server']['port']
            )

            addr = self.server.sockets[0].getsockname()
            logger.info(f'BBS server started on {addr}')

            async with self.server:
                await self._shutdown_event.wait()

        except Exception as e:
            logger.error(f"Server error: {e}")
        finally:
            await self.shutdown()


def server_configs(config_class):
    """The per-protocol config dicts BBSSession and the servers take.
    Shared with terminal workers (core/terminal_worker.py)."""
    return {
        'bbs': {'server': {'host': config_class.TELNET_HOST,
                           'port': config_class.TELNET_PORT}},
        'rlogin': {'rlogin': {'host': config_class.RLOGIN_HOST,
                              'port': config_class.RLOGIN_PORT}},
        'petscii40': {'petscii': {'host': config_class.PETSCII40_HOST,
                                  'port': config_class.PETSCII40_PORT}},
        'petscii80': {'petscii': {'host': config_class.PETSCII80_HOST,
                                  'port': config_class.PETSCII80_PORT}},
        'enhanced': {'enhanced': {'host': config_class.ENHANCED_HOST,
                                  'port': config_class.ENHANCED_PORT}},
    }


async def _run_worker_pool(config_class, workers, stop_event, enabled,
                           forkserver=None):
    """TERMINAL_WORKERS > 1: listen here, run sessions in workers."""
    from anetbbs.core.terminal_workers import WorkerPool
    pool = WorkerPool(workers, forkserver=forkserver)
    listen = (
        ('telnet', config_class.TELNET_HOST, config_class.TELNET_PORT),
        ('ssh', config_class.SSH_HOST, config_class.SSH_PORT),
        ('rlogin', config_class.RLOGIN_HOST, config_class.RLOGIN_PORT),
        ('petscii40', config_class.PETSCII40_HOST, config_class.PETSCII40_PORT),
        ('petscii80', config_class.PETSCII80_HOST, config_class.PETSCII80_PORT),
    )
    for kind, host, port in listen:
        if not enabled.get(kind):
            continue
        try:
            pool.add_listener(kind, host, port)
        except Exception as exc:
            logger.error('Failed to listen for %s on %s:%s: %s',
                         kind, host, port, exc)
    def prepare():
        # One-off start-up work, off the event loop.
        if enabled.get('ssh'):
            # Create the host keys once, before workers race to.
            from anetbbs.core.ssh_server import ssh_server_options
            ssh_server_options(config_class.SSH_HOST_KEY_FILE, {})
        try:
            from anetbbs.features import node_registry
            with node_registry._app().app_context():
                node_registry.ensure_slot_index()
        except Exception as exc:
            logger.warning('Node number index not checked: %s', exc)
    await asyncio.to_thread(prepare)
    if enabled.get('rlogin'):
        from anetbbs.core.rlogin_server import _RLOGIN_WARNING
        logger.warning(_RLOGIN_WARNING)
    logger.info('Starting %d terminal workers', workers)
    await pool.run(stop_event)


def main():
    """Main entry point — starts telnet, SSH, and optionally rlogin servers."""
    # --version / -V: print the running version and exit. Available so
    # sysops can confirm what's deployed without grepping config.
    if any(a in ('--version', '-V') for a in sys.argv[1:]):
        from anetbbs.version import VERSION
        print(f'ANetBBS {VERSION}')
        return

    env = os.environ.get('FLASK_ENV', 'development')
    config_class = get_config(env)

    telnet_enabled = config_class.TELNET_ENABLED
    ssh_enabled = config_class.SSH_ENABLED
    rlogin_enabled = config_class.RLOGIN_ENABLED
    ftp_enabled = getattr(config_class, 'FTP_ENABLED', False)
    petscii40_enabled = getattr(config_class, 'PETSCII40_ENABLED', False)
    petscii80_enabled = getattr(config_class, 'PETSCII80_ENABLED', False)
    # ENHANCED_ENABLED, or the switch in Admin -> Add-ons (a setting in
    # DATA_DIR; see anetbbs/enhanced_addon.py).
    try:
        from anetbbs.enhanced_addon import listener_wanted as _enhanced_wanted
        enhanced_enabled = _enhanced_wanted(config_class)
    except Exception:
        logger.exception("Could not read the Enhanced Client setting")
        enhanced_enabled = getattr(config_class, 'ENHANCED_ENABLED', False)

    if not telnet_enabled and not ssh_enabled and not rlogin_enabled \
            and not ftp_enabled and not petscii40_enabled and not petscii80_enabled \
            and not enhanced_enabled:
        logger.info("All BBS servers are disabled. Use 'anetbbs-web' to run the web interface.")
        return

    # Terminal workers (TERMINAL_WORKERS). Decided here because the fork
    # server they are forked from must be forked before this process
    # starts any thread of its own (FTP just below, the stall monitor,
    # asyncio's thread pool): forking is only safe from a single thread.
    workers = 1
    forkserver = None
    if telnet_enabled or ssh_enabled or rlogin_enabled \
            or petscii40_enabled or petscii80_enabled:
        try:
            from anetbbs.core.terminal_workers import workers_wanted
            workers = workers_wanted()
        except Exception:
            logger.exception('TERMINAL_WORKERS not usable; using one process')
        if workers > 1:
            try:
                from anetbbs.core.terminal_forkserver import ForkServer
                forkserver = ForkServer.start()
            except Exception:
                logger.exception('Terminal worker fork server not started; '
                                 'workers will be started as new processes')

    # FTP server runs in a daemon thread alongside the asyncio servers.
    # pyftpdlib has its own selectors-based loop and doesn't natively mix
    # with asyncio; a thread is the cleanest integration. CRITICAL: we
    # build a MINIMAL Flask app here (just SQLAlchemy bound to the same
    # DB), NOT the full web_app.create_app() — that one registers 50
    # blueprints and starts the echomail/RSS pollers, all of which use
    # threading primitives. Pulling them in turns this pure-asyncio
    # process into a mixed-concurrency mess and the telnet/SSH login
    # flow's threading.Condition breaks with "cannot notify on
    # un-acquired lock".
    if ftp_enabled:
        try:
            import threading
            from anetbbs.ftp.server import run as _ftp_run, build_minimal_app
            flask_app = build_minimal_app()

            def _ftp_thread_wrapper():
                """Wrap the FTP entry point so a crash inside it actually
                lands in the journal. Without this wrapper the thread
                dies silently — every traceback inside ftp.server.run
                (TLS init failure, port-bind failure, anything) was lost,
                which is what masked the cert-permission bug for a week.
                """
                try:
                    _ftp_run(flask_app)
                except Exception:
                    logger.exception(
                        "FTP server thread crashed — listener will NOT "
                        "be available until the BBS is restarted. "
                        "Common causes: TLS cert unreadable by the "
                        "service user, port 21 already bound, missing "
                        "CAP_NET_BIND_SERVICE on the unit.")

            ftp_thread = threading.Thread(
                target=_ftp_thread_wrapper,
                name='ftp-server', daemon=True)
            ftp_thread.start()
            logger.info("Starting ANetBBS FTP Server on %s:%d",
                        config_class.FTP_HOST, config_class.FTP_PORT)
        except ImportError as exc:
            logger.warning("pyftpdlib not installed — FTP server disabled. "
                           "Install with: pip install pyftpdlib>=2.0.0 (%s)", exc)
        except Exception:
            logger.exception("Failed to start FTP server")

    cfgs = server_configs(config_class)
    bbs_config = cfgs['bbs']
    rlogin_cfg = {'rlogin': cfgs['rlogin']['rlogin']}
    petscii40_cfg = cfgs['petscii40']
    petscii80_cfg = cfgs['petscii80']
    enhanced_cfg = cfgs['enhanced']

    # pyftpdlib uses asyncore; suppress its "socket.send() raised exception"
    # warnings that fire on every SCC health-check probe (connect-and-close).
    logging.getLogger('asyncore').setLevel(logging.ERROR)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    servers_to_stop = []
    _ssh_stop = []  # holds the asyncio.Event used to shut down the SSH keepalive

    def signal_handler(sig, frame):
        logger.info("Received shutdown signal")
        if not loop.is_closed():
            for s in servers_to_stop:
                loop.call_soon_threadsafe(s.stop)
            for ev in _ssh_stop:
                loop.call_soon_threadsafe(ev.set)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    async def run_all():
        tasks = []

        if workers > 1:
            pool_stop = asyncio.Event()
            _ssh_stop.append(pool_stop)
            tasks.append(asyncio.ensure_future(_run_worker_pool(
                config_class, workers, pool_stop, {
                    'telnet': telnet_enabled, 'ssh': ssh_enabled,
                    'rlogin': rlogin_enabled, 'petscii40': petscii40_enabled,
                    'petscii80': petscii80_enabled}, forkserver)))
            # The sessions run in the workers; only the listeners below
            # that aren't terminal callers stay in this process.
            telnet_on, ssh_on, rlogin_on = False, False, False
            petscii40_on, petscii80_on = False, False
        else:
            telnet_on, ssh_on, rlogin_on = telnet_enabled, ssh_enabled, rlogin_enabled
            petscii40_on, petscii80_on = petscii40_enabled, petscii80_enabled

        if telnet_on:
            telnet_server = BBSServer(bbs_config)
            servers_to_stop.append(telnet_server)
            logger.info("Starting ANetBBS Telnet Server on %s:%d",
                        config_class.TELNET_HOST, config_class.TELNET_PORT)
            tasks.append(asyncio.ensure_future(telnet_server.start()))

        if ssh_on:
            try:
                from anetbbs.core.ssh_server import start_ssh_server
                logger.info("Starting ANetBBS SSH Server on %s:%d",
                            config_class.SSH_HOST, config_class.SSH_PORT)
                ssh_srv = await start_ssh_server(
                    config_class.SSH_HOST,
                    config_class.SSH_PORT,
                    config_class.SSH_HOST_KEY_FILE,
                    bbs_config,
                )
                _stop = asyncio.Event()
                _ssh_stop.append(_stop)
                async def _ssh_keepalive():
                    async with ssh_srv:
                        await _stop.wait()
                tasks.append(asyncio.ensure_future(_ssh_keepalive()))
            except ImportError:
                logger.warning("asyncssh not installed — SSH server disabled. "
                               "Install with: pip install asyncssh>=2.14.0")
            except Exception as exc:
                logger.error("Failed to start SSH server: %s", exc)

        if rlogin_on:
            from anetbbs.core.rlogin_server import RloginServer
            rlogin_cfg_merged = {**bbs_config, **rlogin_cfg}
            rlogin_server = RloginServer(rlogin_cfg_merged)
            servers_to_stop.append(rlogin_server)
            logger.info("Starting ANetBBS rlogin Server on %s:%d",
                        config_class.RLOGIN_HOST, config_class.RLOGIN_PORT)
            tasks.append(asyncio.ensure_future(rlogin_server.start()))

        if petscii40_on:
            from anetbbs.core.petscii_server import PetsciiServer
            petscii40_cfg_merged = {**bbs_config, **petscii40_cfg}
            petscii40_server = PetsciiServer(petscii40_cfg_merged, width=40)
            servers_to_stop.append(petscii40_server)
            logger.info("Starting ANetBBS PETSCII (40-col) Server on %s:%d",
                        config_class.PETSCII40_HOST, config_class.PETSCII40_PORT)
            tasks.append(asyncio.ensure_future(petscii40_server.start()))

        if petscii80_on:
            from anetbbs.core.petscii_server import PetsciiServer
            petscii80_cfg_merged = {**bbs_config, **petscii80_cfg}
            petscii80_server = PetsciiServer(petscii80_cfg_merged, width=80)
            servers_to_stop.append(petscii80_server)
            logger.info("Starting ANetBBS PETSCII (80-col) Server on %s:%d",
                        config_class.PETSCII80_HOST, config_class.PETSCII80_PORT)
            tasks.append(asyncio.ensure_future(petscii80_server.start()))

        if enhanced_enabled:
            # The Enhanced Client ships as a separate, optional add-on
            # package (not bundled into the stock ANetBBS release --
            # see tools/build_enhanced_client_addon.sh and
            # anetbbs/enhanced_client/README.md), same reasoning as
            # keeping RDQ3/ANetCHESS as their own separate projects
            # rather than bundled door-game archives. A sysop can flip
            # ENHANCED_ENABLED=true without having fetched/applied that
            # add-on yet (easy to do -- it's right next to every other
            # protocol's own *_ENABLED flag in config.py); without this
            # guard, the bare ModuleNotFoundError for enhanced_server.py
            # would propagate out of this whole startup function and
            # take down EVERY other protocol (telnet/SSH/rlogin/
            # PETSCII/FTP), not just this one optional feature -- a
            # config typo turning into a total outage. Logged as a
            # warning and skipped instead, exactly like a mis-typed/
            # missing optional dependency anywhere else in this file.
            try:
                # Admin -> Add-ons installs it under DATA_DIR; put that
                # copy first on the package paths before importing.
                from anetbbs.enhanced_addon import activate as _enhanced_activate
                _enhanced_activate(config_class)
                from anetbbs.core.enhanced_server import EnhancedServer
            except ModuleNotFoundError:
                logger.warning(
                    "The Enhanced Client is switched on but its add-on "
                    "isn't installed -- install it from Admin -> Add-ons "
                    "(or switch it off there / set ENHANCED_ENABLED="
                    "false). Skipping this listener; every other "
                    "protocol starts normally.")
            else:
                enhanced_cfg_merged = {**bbs_config, **enhanced_cfg}
                enhanced_server = EnhancedServer(
                    enhanced_cfg_merged, config_class.ENHANCED_HOST,
                    config_class.ENHANCED_PORT)
                servers_to_stop.append(enhanced_server)
                logger.info("Starting ANetBBS Enhanced Client server on %s:%d",
                            config_class.ENHANCED_HOST, config_class.ENHANCED_PORT)
                tasks.append(asyncio.ensure_future(enhanced_server.start()))

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    try:
        from anetbbs.core.loop_monitor import LoopStallMonitor
        LoopStallMonitor(loop).start()
    except Exception as e:
        logger.warning(f"Event-loop stall monitor not started: {e}")

    try:
        loop.run_until_complete(run_all())
    except KeyboardInterrupt:
        logger.info("Keyboard interrupt received")
    except Exception as e:
        logger.error(f"Fatal error: {e}")
    finally:
        try:
            tasks = asyncio.all_tasks(loop)
            for task in tasks:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()
        except Exception as e:
            logger.error(f"Error during shutdown: {e}")
        logger.info("Server shutdown complete")


if __name__ == '__main__':
    main()
