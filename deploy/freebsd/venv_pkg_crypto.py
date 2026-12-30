"""Let an existing venv use pkg's cryptography and bcrypt (FreeBSD).

    venv/bin/python venv_pkg_crypto.py VENV_DIR REQUIREMENTS_TXT

PyPI has no FreeBSD wheels, so pip builds these two with Rust, which needs
more memory than a 1 GB board has. install-freebsd.sh makes venvs that see
pkg's copies; this gives older venvs the same setting. A venv's own copy
hides pkg's, so the names of those that are too old for REQUIREMENTS_TXT
while pkg's is new enough are printed, for the caller to pip uninstall.
Run by update-freebsd.sh as the service user, before pip install.
"""
import glob
import os
import re
import sys
from importlib import metadata

NAMES = ('cryptography', 'bcrypt')


def _parsers():
    try:
        from packaging.requirements import Requirement
    except ImportError:
        from pip._vendor.packaging.requirements import Requirement
    return Requirement


def enable_system_site(cfg):
    """include-system-site-packages = true in pyvenv.cfg; True if changed."""
    with open(cfg, encoding='utf-8') as f:
        old = f.read()
    new, n = re.subn(r'(?mi)^(include-system-site-packages\s*=\s*).*$', r'\1true', old)
    if not n:
        new = old.rstrip('\n') + '\ninclude-system-site-packages = true\n'
    if new == old:
        return False
    tmp = cfg + '.new'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(new)
    os.replace(tmp, cfg)
    return True


def version_in(name, folders):
    for d in metadata.distributions(name=name, path=folders):
        return d.version
    return None


def outdated(requirements, venv_site, system_site):
    """Names whose venv copy is too old and whose pkg copy is not."""
    Requirement = _parsers()
    specs = {}
    with open(requirements, encoding='utf-8') as f:
        for line in f:
            line = line.split('#', 1)[0].strip()
            if re.match(r'(cryptography|bcrypt)\b(?!-)', line, re.I):
                r = Requirement(line)
                specs[r.name.lower()] = r.specifier
    out = []
    for name in NAMES:
        own, system = version_in(name, venv_site), version_in(name, system_site)
        spec = specs.get(name)
        if (own and system and spec is not None
                and not spec.contains(own) and spec.contains(system)):
            out.append(name)
    return out


def main(venv, requirements):
    if enable_system_site(os.path.join(venv, 'pyvenv.cfg')):
        print('pkg copies enabled', file=sys.stderr)
    venv_site = glob.glob(os.path.join(venv, 'lib', 'python3*', 'site-packages'))
    system_site = [os.path.join(sys.base_prefix, 'lib',
                                'python%d.%d' % sys.version_info[:2], 'site-packages')]
    print(' '.join(outdated(requirements, venv_site, system_site)))


if __name__ == '__main__':
    main(*sys.argv[1:3])
