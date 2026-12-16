# anetbbs/winsvc/setup.py
"""First-time setup and removal on Windows, run by the installer.

    python -m anetbbs.winsvc setup --answers FILE [--no-service]
    python -m anetbbs.winsvc remove

`setup` does what install.sh does on Linux, for a Windows install:
data folders, .env (kept if it already exists, so upgrades never lose
settings), the database and the sysop account, Windows Firewall rules,
which programs run, and the service itself.

The answers file is JSON written by the installer into its private temp
folder; it holds the sysop password, so setup deletes it once read and
the password never appears on a command line.
"""
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path

from . import programs as P

_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

DATA_DIRS = ['data', 'data/uploads', 'data/avatars', 'data/games', 'data/dos-games',
             'data/echomail', 'data/mrc', 'data/text', 'data/text/menus', 'data/mods',
             'data/mods/text', 'data/mods/text/menus', 'data/mods/core', 'data/files',
             'data/tools', 'data/run', 'doors', 'logs', 'anetbbs/logs']

DEFAULTS = {
    'bbs_name': 'My ANetBBS', 'bbs_description': 'An ANetBBS bulletin board',
    'bbs_location': '',
    'sysop_name': 'Sysop', 'sysop_user': 'sysop', 'sysop_password': '',
    'domain': 'localhost',
    'telnet_port': 2233, 'ssh_port': 2234, 'web_port': 5000,
    'telnet': True, 'ssh': True,
    'programs': ['web', 'terminal'],
    'msp': False,   # MSP (inter-BBS instant messages) and SYSTAT, in the web process
    # 'reach' ('lan' or 'internet') has no default here: without one,
    # apply_firewall keeps the saved choice (local network on a new install).
}

FIREWALL_PREFIX = 'ANetBBS '


def _bool(v):
    return 'true' if v else 'false'


def _flag(v):
    """An answers-file switch: true, or a string meaning true ("false" is off)."""
    return v is True or str(v).strip().lower() in ('true', '1', 'yes')


def _one_line(v):
    """A .env value must stay on one line, or it would add settings."""
    return ' '.join(str(v).splitlines()).strip()


def env_text(install_dir, a):
    d = str(Path(install_dir)).replace('\\', '/')
    progs = set(a['programs'])
    name = _one_line(a['bbs_name'])
    desc = _one_line(a['bbs_description'])
    return '\n'.join([
        '# ANetBBS settings, written by the Windows installer. Edit with care.',
        'FLASK_ENV=production',
        f'SECRET_KEY={secrets.token_hex(32)}',
        'SESSION_COOKIE_SECURE=false',
        f'DATABASE_URL=sqlite:///{d}/data/anetbbs.db',
        'ANETBBS_RUNTIME=windows',
        f'TELNET_ENABLED={_bool(a["telnet"])}',
        'TELNET_HOST=0.0.0.0',
        f'TELNET_PORT={int(a["telnet_port"])}',
        f'SSH_ENABLED={_bool(a["ssh"])}',
        'SSH_HOST=0.0.0.0',
        f'SSH_PORT={int(a["ssh_port"])}',
        f'SSH_HOST_KEY_FILE={d}/data/ssh_host_key',
        'RLOGIN_ENABLED=false',
        'RLOGIN_HOST=0.0.0.0',
        'RLOGIN_PORT=513',
        'WEB_HOST=0.0.0.0',
        f'WEB_PORT={int(a["web_port"])}',
        'TRUST_PROXY_HEADERS=false',
        f'BBS_NAME={name}',
        f'BBS_DESCRIPTION={desc}',
        f'BBS_LOCATION={_one_line(a.get("bbs_location", ""))}',
        f'BBS_DOMAIN={_one_line(a["domain"])}',
        f'SYSOP_NAME={_one_line(a["sysop_name"])}',
        f'MSP_ENABLED={_bool(_flag(a.get("msp")))}',
        f'SYSTAT_ENABLED={_bool(_flag(a.get("msp")))}',
        'LOG_LEVEL=INFO',
        'GAMES_ENABLED=true',
        'GAMES_MAX_NODES=10',
        'GAMES_SESSION_TIMEOUT=3600',
        'ECHOMAIL_ENABLED=true',
        'ECHOMAIL_POLL_ENABLED=true',
        f'ECHOMAIL_ORIGIN_LINE={name} - {desc}',
        f'ECHOMAIL_TEAR_LINE=--- {name}',
        'MRC_BRIDGE_HOST=localhost',
        'MRC_BRIDGE_USE_SSL=false',
        'MRC_BRIDGE_WS_PATH=/mrcws',
        f'BINKP_ENABLED={_bool("binkp" in progs)}',
        f'FINGER_ENABLED={_bool("finger" in progs)}',
        f'MAIL_ENABLED={_bool("mail" in progs)}',
        f'MRC_BRIDGE_ENABLED={_bool("mrc-bridge" in progs)}',
        '',
    ])


def read_env(install_dir):
    """The .env as a dict (only simple KEY=value lines)."""
    out = {}
    try:
        # utf-8-sig: Windows editors may save .env with a byte-order mark.
        with open(Path(install_dir) / '.env', encoding='utf-8-sig') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, v = line.split('=', 1)
                    out[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return out


def set_env_value(install_dir, key, value):
    """Set KEY=value in .env: replace the existing line, or add one."""
    path = Path(install_dir) / '.env'
    with open(path, encoding='utf-8-sig') as f:
        lines = f.read().splitlines()
    pattern = re.compile(r'\s*(export\s+)?' + re.escape(key) + r'\s*=')
    hits = [i for i, line in enumerate(lines) if pattern.match(line)]
    if hits:
        lines[hits[-1]] = f'{key}={value}'
        for i in reversed(hits[:-1]):     # a later line would win anyway
            del lines[i]
    else:
        lines.append(f'{key}={value}')
    tmp = path.with_name('.env.tmp')
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(lines) + '\n')
    os.replace(tmp, path)


def write_env_if_missing(install_dir, answers):
    path = Path(install_dir) / '.env'
    if path.exists():
        return False
    tmp = path.with_suffix('.new')
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        f.write(env_text(install_dir, answers))
    os.replace(tmp, path)
    return True


# The MRC protocol version this bridge speaks, as install.sh advertises it.
MRC_CLIENT_COMPAT_VERSION = '1.3.9'


def mrc_platform_info():
    """NAME/System.machine/version, built the way the reference MRC client
    (mrc_client.py) builds its own: ANETBBS/Windows.AMD64/1.3.9."""
    import platform
    return f'ANETBBS/{platform.system()}.{platform.machine()}/{MRC_CLIENT_COMPAT_VERSION}'


def mrc_config(install_dir):
    """The MRC bridge's config.json, with the same keys install.sh writes,
    filled from .env: on a new install setup has just written it from the
    installer's answers, and on an upgrade (which sends no answers) it
    holds the board's own name, domain and ports. Without this file the
    bridge falls back to config.example.json and joins the network as
    "My BBS MRC Bridge" on Linux."""
    env = read_env(install_dir)
    domain = env.get('BBS_DOMAIN', '').strip()
    public = bool(domain) and domain.lower() != 'localhost'

    def contact(enabled_key, port_key, default):
        port = _port(env, port_key, default)
        return f'{domain}:{port}' if public and port and _on(env, enabled_key, True) else ''

    web = ''
    web_port = _port(env, 'WEB_PORT', 5000)
    if public and web_port:
        web = f'http://{domain}' if web_port == '80' else f'http://{domain}:{web_port}'
    return {
        'mrc_backend': 'native',
        'mrc_host': 'mrc.bottomlessabyss.net',
        'mrc_port': 5001,
        'use_ssl': True,
        'bridge_bbs': env.get('BBS_NAME', '').strip() or DEFAULTS['bbs_name'],
        'platform_info': mrc_platform_info(),
        'bbs_website': web,
        'bbs_telnet': contact('TELNET_ENABLED', 'TELNET_PORT', 2233),
        'bbs_ssh': contact('SSH_ENABLED', 'SSH_PORT', 2234),
        'bbs_sysop': env.get('SYSOP_NAME', '').strip(),
        'bbs_description': env.get('BBS_DESCRIPTION', '').strip(),
        'capabilities': ['MCI', 'MSGEXT', 'CTCP'],
        'web_listen_host': '127.0.0.1',
        'web_listen_port': int(_port(env, 'MRC_BRIDGE_PORT', 8080) or 8080),
        'mrc_tcp_enabled': False,
        'mrc_tcp_listen_host': '127.0.0.1',
        'mrc_tcp_listen_port': 5010,
        'mrc_stats_file_path': '',
        'message_rate_seconds': 0.5,
        'iamhere_interval_seconds': 60,
        'log_level': 'INFO',
        'data_dir': str(Path(install_dir) / 'data' / 'mrc'),
    }


def write_mrc_config_if_missing(install_dir):
    """Kept if it exists, like .env: a sysop's edits survive upgrades."""
    path = Path(install_dir) / 'mrc' / 'bridge' / 'config.json'
    if path.exists() or not path.parent.is_dir():
        return False
    tmp = path.with_suffix('.new')
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(mrc_config(install_dir), f, indent=2)
        f.write('\n')
    os.replace(tmp, path)
    return True


def make_dirs(install_dir):
    for d in DATA_DIRS:
        (Path(install_dir) / d).mkdir(parents=True, exist_ok=True)


def create_sysop(install_dir, user, password, domain):
    """Create the database and the sysop account, like install.sh does.
    Returns 'CREATED', 'PRESERVED' or 'SKIPPED' (no password given)."""
    if not password:
        return 'SKIPPED'
    from dotenv import load_dotenv
    load_dotenv(Path(install_dir) / '.env', override=True)
    from anetbbs.web_app import create_app
    from anetbbs.models import db, User
    app = create_app('production')
    with app.app_context():
        db.create_all()
        result = 'PRESERVED'
        if User.query.filter_by(username=user).first() is None:
            u = User(username=user, email=f'{user}@{domain}', is_admin=True)
            u.set_password(password)
            db.session.add(u)
            db.session.commit()
            result = 'CREATED'
        # Same clean-up as install.sh: create_app() bootstraps a fallback
        # "admin" with a random password when no admin exists yet; drop it
        # if the sysop chose another name and it was never used.
        if user != 'admin':
            stray = User.query.filter_by(username='admin', is_admin=True).first()
            if stray is not None and stray.last_login is None:
                db.session.delete(stray)
                db.session.commit()
                try:
                    (Path(install_dir) / 'data' / 'admin_password.txt').unlink()
                except OSError:
                    pass
    return result


def _on(env, key, default):
    return str(env.get(key, 'true' if default else 'false')).strip().lower() == 'true'


def _port(env, key, default):
    try:
        port = int(str(env.get(key, default)).strip())
    except ValueError:
        return None
    return str(port) if 0 < port < 65536 else None


def _port_range(value):
    m = re.fullmatch(r'\s*(\d+)\s*-\s*(\d+)\s*', str(value or ''))
    if not m:
        return None
    lo, hi = int(m.group(1)), int(m.group(2))
    return f'{lo}-{hi}' if 0 < lo <= hi < 65536 else None


def _switched_on(install_dir, env):
    """Listeners the web admin switches on in a data-directory setting
    rather than in .env (Admin -> Add-ons -> Enhanced Client)."""
    from ..enhanced_addon import SETTING
    data = env.get('DATA_DIR') or str(P.data_dir(install_dir))
    try:
        with open(Path(data) / SETTING, encoding='utf-8') as f:
            value = json.load(f)
    except (OSError, ValueError):
        return set()
    return {'ENHANCED_ENABLED'} if isinstance(value, dict) and value.get('enabled') is True else set()


def firewall_rules(env, programs, switched_on=()):
    """(label, protocol, port) for every listener the enabled programs open,
    read from .env with the same names and defaults as anetbbs/config.py.
    switched_on: flags turned on outside .env (_switched_on)."""
    programs = set(programs)
    want = []

    def add(label, proto, port):
        if port:
            want.append((label, proto, port))

    if 'web' in programs:   # the web process also runs MSP and SYSTAT
        add('Web', 'TCP', _port(env, 'WEB_PORT', 5000))
        if _on(env, 'MSP_ENABLED', True):
            add('MSP', 'TCP', _port(env, 'MSP_PORT', 18))
        if _on(env, 'SYSTAT_ENABLED', True):
            add('SYSTAT', 'UDP', _port(env, 'SYSTAT_PORT', 11))
    if 'terminal' in programs:
        for label, flag, key, port, default in (
                ('Telnet', 'TELNET_ENABLED', 'TELNET_PORT', 2233, True),
                ('SSH', 'SSH_ENABLED', 'SSH_PORT', 2234, True),
                ('Rlogin', 'RLOGIN_ENABLED', 'RLOGIN_PORT', 513, False),
                ('PETSCII 40', 'PETSCII40_ENABLED', 'PETSCII40_PORT', 6400, False),
                ('PETSCII 80', 'PETSCII80_ENABLED', 'PETSCII80_PORT', 6401, False),
                ('Enhanced', 'ENHANCED_ENABLED', 'ENHANCED_PORT', 6402, False),
                ('FTP', 'FTP_ENABLED', 'FTP_PORT', 21, False)):
            if flag in switched_on or _on(env, flag, default):
                add(label, 'TCP', _port(env, key, port))
        if _on(env, 'FTP_ENABLED', False):
            add('FTP passive', 'TCP', _port_range(env.get('FTP_PASV_PORTS', '40000-40050')))
    if 'mrc-bridge' in programs:   # the web MRC client connects to it directly
        add('MRC web chat', 'TCP', _port(env, 'MRC_BRIDGE_PORT', 8080))
    if 'binkp' in programs:
        add('BinkP', 'TCP', _port(env, 'BINKP_LISTEN_PORT', 24554))
    if 'finger' in programs:
        add('Finger', 'TCP', _port(env, 'FINGER_LISTEN_PORT', 79))
    if 'mail' in programs:
        add('Mail', 'TCP', _port(env, 'SMTP_LISTEN_PORT', 25))
    return want


def _netsh(*args, check=True):
    return subprocess.run(['netsh', 'advfirewall', 'firewall'] + list(args),
                          capture_output=True, text=True, check=check, creationflags=_NO_WINDOW)


def remove_firewall_rules():
    r = _netsh('show', 'rule', 'name=all', check=False)
    names = set()
    for line in r.stdout.splitlines():
        if ':' in line:
            value = line.split(':', 1)[1].strip()
            if value.startswith(FIREWALL_PREFIX):
                names.add(value)
    for name in names:
        _netsh('delete', 'rule', f'name={name}', check=False)


def apply_firewall(install_dir, reach=None):
    """Open the BBS's ports for its own Python only, to the local network
    or to everyone. Replaces any rules an earlier run made. Without
    `reach`, keeps the choice saved by the last run."""
    reach = reach or P.load_reach(install_dir)
    P.save_reach(reach, install_dir)
    env = read_env(install_dir)
    programs = P.load_enabled(install_dir)
    python = str(Path(install_dir) / 'python' / 'python.exe')
    remote = 'any' if reach == 'internet' else 'localsubnet'
    remove_firewall_rules()
    for label, proto, port in firewall_rules(env, programs, _switched_on(install_dir, env)):
        _netsh('add', 'rule', f'name={FIREWALL_PREFIX}{label}', 'dir=in', 'action=allow',
               f'protocol={proto}', f'localport={port}', f'remoteip={remote}',
               f'program={python}', 'profile=any', 'enable=yes')


def wanted_firewall(install_dir):
    """What apply_firewall would set now: for the Control Center's check."""
    reach = P.load_reach(install_dir)
    env = read_env(install_dir)
    rules = firewall_rules(env, P.load_enabled(install_dir), _switched_on(install_dir, env))
    return {'reach': reach, 'rules': [[f'{FIREWALL_PREFIX}{l}', pr, po] for l, pr, po in rules]}


# Paths only SYSTEM, Administrators and the service may open at all:
# settings and secrets, the database, logs. Same idea as install.sh's
# chmod 600 on .env and the database.
PRIVATE_PATHS = ['.env', 'data', 'logs', 'anetbbs/logs', 'bbs.log']


def _icacls(*args):
    subprocess.run(['icacls'] + [str(a) for a in args], check=True, capture_output=True,
                   creationflags=_NO_WINDOW)


def _reset_children(path):
    """Make everything inside a folder (not the folder) inherit its ACL."""
    if any(Path(path).iterdir()):   # icacls fails on a pattern matching nothing
        _icacls(Path(path) / '*', '/reset', '/T', '/C', '/Q')


def secure_acls(install_dir, account=None):
    """A new folder under C:\\ lets every local user change it, and the
    service runs whatever code is there. Reset it: SYSTEM and
    Administrators full control, users read-only (the tray app runs from
    here), the service account may change files, and the private paths
    are closed to ordinary users altogether.

    Each folder's own ACL is set without /T, and then everything inside
    it is reset to inherit from it. Two things go wrong otherwise:
    /reset on the root itself puts back what C:\\ hands down (including
    Modify for every signed-in user), and (OI)(CI) grants pushed onto
    files with /T leave those files with an empty ACL that nobody, not
    even the service, can open."""
    from .scm import SERVICE_ACCOUNT
    account = account or SERVICE_ACCOUNT
    root = Path(install_dir)
    _icacls(root, '/inheritance:r', '/grant:r',
            '*S-1-5-18:(OI)(CI)F', '*S-1-5-32-544:(OI)(CI)F', '*S-1-5-32-545:(OI)(CI)RX',
            f'{account}:(OI)(CI)M', '/Q')
    _reset_children(root)
    for rel in PRIVATE_PATHS:
        p = root / rel
        if not p.exists():
            continue
        if p.is_dir():
            _icacls(p, '/inheritance:r', '/grant:r', '*S-1-5-18:(OI)(CI)F',
                    '*S-1-5-32-544:(OI)(CI)F', f'{account}:(OI)(CI)M', '/Q')
            _reset_children(p)
        else:
            _icacls(p, '/inheritance:r', '/grant:r', '*S-1-5-18:F',
                    '*S-1-5-32-544:F', f'{account}:M', '/Q')


def load_answers(path):
    a = dict(DEFAULTS)
    if path:
        p = Path(path)
        try:
            with open(p, encoding='utf-8-sig') as f:
                a.update(json.load(f))
        finally:
            try:
                p.unlink()  # it holds the sysop password
            except OSError:
                pass
    a['programs'] = [n for n in a.get('programs') or ['web', 'terminal'] if n in P.PROGRAMS]
    if 'web' not in a['programs']:
        a['programs'].insert(0, 'web')
    return a


def install_launchers(install_dir, log=print):
    """Make the sysop command launchers (anetbbs-cfg.exe, anetbbs-monitor.exe,
    anetbbs-console.exe, ...) in python\\Scripts, as pip does on Linux.

    An editable install of ANetBBS itself, offline: no dependencies are
    fetched (setup already downloaded them) and the code stays where it is.
    """
    import sys
    r = subprocess.run(  # nosec B603 -- our own Python and install folder
        [sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
         '--no-warn-script-location', '--no-deps', '--no-index',
         '--no-build-isolation', '--quiet', '-e', str(install_dir)],
        capture_output=True, text=True, check=False, creationflags=_NO_WINDOW)
    if r.returncode != 0:
        log('Could not create the sysop command launchers: '
            + (r.stderr or r.stdout).strip()[-500:])
        return False
    log('Sysop command launchers ready (python\\Scripts)')
    return True


def setup_logger(install_dir=None):
    """print, and also append to logs\\setup.log with the time and how long
    each step took: Setup runs this hidden and keeps none of its output."""
    path = Path(install_dir or P.INSTALL_DIR) / 'logs' / 'setup.log'
    last = [time.monotonic()]

    def log(msg):
        now = time.monotonic()
        line = f'{time.strftime("%Y-%m-%d %H:%M:%S")} {msg} ({now - last[0]:.1f} s)'
        last[0] = now
        print(line, flush=True)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, 'a', encoding='utf-8') as f:
                f.write(line + '\n')
        except OSError:
            pass
    log('Setup step started')
    return log


def setup(install_dir=None, answers_path=None, service=True, log=print, enable=()):
    """First install: everything, then start the service. Upgrade (an .env
    was there): only what must happen with the BBS stopped, then start it,
    then the slow steps that don't need it stopped (the sysop launchers,
    the folder permissions, the firewall rules), so it is back on the air
    sooner. A first install keeps the folder locked down before the BBS
    ever runs."""
    install_dir = str(install_dir or P.INSTALL_DIR)
    a = load_answers(answers_path)
    make_dirs(install_dir)
    first = write_env_if_missing(install_dir, a)
    log('Wrote .env' if first else 'Kept the existing .env')
    if write_mrc_config_if_missing(install_dir):
        log('Wrote the MRC bridge settings (mrc\\bridge\\config.json)')
    if not P.settings_path(install_dir).exists():
        P.save_enabled(a['programs'], install_dir)
    # A tool Setup installed this time (the ClamAV box): run its program.
    wanted = [n for n in enable if n in P.PROGRAMS]
    if wanted:
        P.save_enabled(sorted(set(P.load_enabled(install_dir)) | set(wanted)), install_dir)
        log('Switched on: ' + ', '.join(wanted))
    nt = os.name == 'nt'
    if nt and first:
        install_launchers(install_dir, log)
    result = create_sysop(install_dir, a['sysop_user'], a['sysop_password'], a['domain'])
    log(f'Sysop account {a["sysop_user"]}: {result.lower()}')
    if not nt:
        return 0
    from .supervisor import _current_user_sid
    sid = _current_user_sid()
    if sid:
        P.add_operator(sid, install_dir)
    reach = a.get('reach') if a.get('reach') in ('lan', 'internet') else None

    def permissions():
        secure_acls(install_dir)
        log('Folder permissions set')

    def firewall():
        apply_firewall(install_dir, reach)   # None on an upgrade: keep the saved choice
        log('Windows Firewall rules set')

    ok = True
    if service:
        from . import scm
        scm.stop()                      # an upgrade: let go of the files first
        scm.install(install_dir=install_dir)   # creates NT SERVICE\\ANetBBS
        scm.grant_operators(P.load_operators(install_dir))
        log('Service registered')
        if first:
            permissions()
            firewall()
        ok = scm.start()
        log('Service started' if ok else 'The service did not start; see logs\\service.log')
    elif first:
        firewall()
    if not first:
        # The BBS keeps its own access throughout: its account is in the
        # permissions being set, and new files already inherit them.
        install_launchers(install_dir, log)
        if service:
            permissions()
        firewall()
    return 0 if ok else 1


def remove(install_dir=None, log=print):
    if os.name != 'nt':
        return 0
    from . import scm
    scm.uninstall()
    remove_firewall_rules()
    log('Removed the service and firewall rules')
    remove_caches(install_dir or P.INSTALL_DIR)
    return 0


KEEP_ON_UNINSTALL = ('data', 'logs', 'python', 'node', 'dosbox-x')


def remove_caches(install_dir):
    """Delete the byte-code caches the BBS wrote while it ran (the
    uninstaller only removes files it installed), and doors\\ if it is
    empty. The board's own data, settings and logs are kept."""
    import shutil
    root = Path(install_dir)
    for top in root.iterdir():
        if not top.is_dir() or top.name in KEEP_ON_UNINSTALL:
            continue
        for cache in sorted(top.rglob('__pycache__'), reverse=True):
            shutil.rmtree(cache, ignore_errors=True)
    doors = root / 'doors'
    try:
        doors.rmdir()   # only if empty
    except OSError:
        pass

