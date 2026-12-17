"""Which ports below 1024 this BBS listens on, for FreeBSD's mac_portacl.

FreeBSD lets only root bind ports below 1024. install-freebsd.sh gives
the BBS's own user exactly the low ports its .env turns on, through the
anetbbs_portacl rc.d script; preflight compares that grant with .env.

Standard library only, and never imports the anetbbs package: the
installer runs this file by path as root (python3 -I portacl.py ...),
from the release files, before the app is installed.
"""
import sys

LOW = 1024

# (enable key, default, port key, default port, protocol). An enable key
# of None means the listener always runs with its service. Defaults match
# anetbbs/config.py and the services that read os.environ themselves.
# FINGER_ENABLED and MAIL_ENABLED only record the installer's choice: the
# finger and mail listeners run when their own service is enabled, which
# SERVICE_GATED maps to the rc.d name low_ports() is told about.
LISTENERS = (
    ('TELNET_ENABLED', 'true', 'TELNET_PORT', 2233, 'tcp'),
    ('SSH_ENABLED', 'true', 'SSH_PORT', 2234, 'tcp'),
    ('RLOGIN_ENABLED', 'false', 'RLOGIN_PORT', 513, 'tcp'),
    ('PETSCII40_ENABLED', 'false', 'PETSCII40_PORT', 6400, 'tcp'),
    ('PETSCII80_ENABLED', 'false', 'PETSCII80_PORT', 6401, 'tcp'),
    ('ENHANCED_ENABLED', 'false', 'ENHANCED_PORT', 6402, 'tcp'),
    ('FTP_ENABLED', 'false', 'FTP_PORT', 21, 'tcp'),
    (None, None, 'WEB_PORT', 5000, 'tcp'),
    ('FINGER_ENABLED', 'true', 'FINGER_LISTEN_PORT', 79, 'tcp'),
    ('MAIL_ENABLED', 'false', 'SMTP_LISTEN_PORT', 25, 'tcp'),
    ('MSP_ENABLED', 'true', 'MSP_PORT', 18, 'tcp'),
    ('SYSTAT_ENABLED', 'true', 'SYSTAT_PORT', 11, 'udp'),
)


def read_env(path):
    """KEY=VALUE lines of a .env file. Only the simple values this
    module needs (numbers, true/false): quotes are stripped, nothing is
    expanded or executed."""
    env = {}
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, _, value = line.partition('=')
            key = key.strip()
            if key.startswith('export '):
                key = key[len('export '):].strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
                value = value[1:-1]
            else:
                value = value.split(' #', 1)[0].strip()
            env[key] = value
    return env


SERVICE_GATED = {'FINGER_ENABLED': 'anetbbs_finger', 'MAIL_ENABLED': 'anetbbs_mail'}


def low_ports(env, services=None):
    """Sorted [(protocol, port)] below 1024 that the enabled listeners use.
    services: the enabled rc.d services, if known; they then decide finger
    and mail instead of .env."""
    out = set()
    for enable_key, enable_default, port_key, port_default, proto in LISTENERS:
        if services is not None and enable_key in SERVICE_GATED:
            if SERVICE_GATED[enable_key] not in services:
                continue
        elif enable_key and env.get(enable_key, enable_default).strip().lower() != 'true':
            continue
        try:
            port = int(env.get(port_key, port_default))
        except ValueError:
            continue
        if 0 < port < LOW:
            out.add((proto, port))
    return sorted(out)


def spec(ports):
    """'tcp:21 udp:11' (the anetbbs_portacl_ports rc.conf value)."""
    return ' '.join(f'{proto}:{port}' for proto, port in ports)


def parse_spec(text):
    out = set()
    for item in (text or '').split():
        proto, _, port = item.partition(':')
        if proto in ('tcp', 'udp') and port.isdigit():
            out.add((proto, int(port)))
    return sorted(out)


def granted(rules, uid):
    """{(protocol, port)} security.mac.portacl.rules grants to uid."""
    out = set()
    for rule in (rules or '').split(','):
        parts = rule.strip().split(':')
        if len(parts) == 4 and parts[0] == 'uid' and parts[1] == str(uid) \
                and parts[2] in ('tcp', 'udp') and parts[3].isdigit():
            out.add((parts[2], int(parts[3])))
    return sorted(out)


def main(argv):
    # ports ENV_FILE [ENABLED_SERVICE...]  (a lone '-' means none enabled)
    if len(argv) >= 2 and argv[0] == 'ports':
        services = None
        if len(argv) > 2:
            services = {s for s in argv[2:] if s != '-'}
        print(spec(low_ports(read_env(argv[1]), services)))
        return 0
    print('usage: portacl.py ports ENV_FILE [ENABLED_SERVICE...]', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
