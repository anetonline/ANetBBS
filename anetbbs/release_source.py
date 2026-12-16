"""Where the updaters look for the newest release.

Both updaters (the Linux web upgrader in anetbbs/web/upgrades.py and the
Windows Control Center's anetbbs/winsvc/updater.py) ask the same question:
what is the newest stable release, and where are its files? They can ask
two kinds of source:

* GitHub: the project's Releases page (UPDATE_GITHUB_REPO, default
  anetonline/ANetBBS), read through the public releases API.
* A registry: any ANetBBS's own /api/releases/latest (REGISTRY_URL, by
  default the public hub, bbs.a-net.fyi).

With the default hub, GitHub is asked first and the hub is the fallback,
so updates keep working while either one is down. A sysop who points
REGISTRY_URL at their own server runs their own release line: then only
that server is asked. A blank UPDATE_GITHUB_REPO turns GitHub off.

The source only says what exists. Every download is still checked
against its published SHA-256 and, where a trusted key is installed, its
OpenSSH signature; an unsigned download is still accepted only from the
registry host, never from GitHub.

Standard library only: the Windows tray imports this without Flask.
"""
import re

DEFAULT_HUB = 'https://bbs.a-net.fyi'
DEFAULT_GITHUB_REPO = 'anetonline/ANetBBS'

_REPO = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')
_STABLE_TAG = re.compile(r'^v\d+\.\d+\.\d+$')
_HEX64 = re.compile(r'^[0-9a-fA-F]{64}$')


class SourceProblem(ValueError):
    """A source answered, but not with a release that can be offered."""


def github_repo_ok(repo):
    return isinstance(repo, str) and bool(_REPO.match(repo.strip()))


def sources(registry_url, github_repo):
    """The sources to ask, in order: a list of dicts with
    kind ('github' or 'registry'), label (for the sysop) and url."""
    reg = (registry_url or '').strip().rstrip('/')
    repo = (github_repo or '').strip()
    custom = bool(reg) and reg.lower() != DEFAULT_HUB
    out = []
    if repo and not custom and github_repo_ok(repo):
        out.append({'kind': 'github', 'label': f'GitHub ({repo})',
                    'url': f'https://api.github.com/repos/{repo}/releases/latest'})
    if reg:
        out.append({'kind': 'registry', 'label': reg,
                    'url': reg + '/api/releases/latest'})
    return out


def _sha_from_asset(asset, assets, fetch_text):
    """The asset's SHA-256: GitHub's own digest, else the published
    <name>.sha256 file beside it."""
    digest = str(asset.get('digest') or '')
    if digest.lower().startswith('sha256:') and _HEX64.match(digest[7:]):
        return digest[7:].lower()
    side = assets.get(asset['name'] + '.sha256')
    if side and fetch_text is not None:
        try:
            words = fetch_text(side['browser_download_url']).split()
        except (OSError, ValueError):
            return None
        if words and _HEX64.match(words[0]):
            return words[0].lower()
    return None


def _file(asset, assets, fetch_text):
    """{name, url, sha256, sig_url, size} for one asset, or None."""
    if not asset:
        return None
    url = asset.get('browser_download_url')
    size = asset.get('size')
    if not (isinstance(url, str) and url.startswith('https://')):
        return None
    if not isinstance(size, int) or size <= 0:
        return None
    sha = _sha_from_asset(asset, assets, fetch_text)
    if not sha:
        return None
    sig = assets.get(asset['name'] + '.sig')
    sig_url = sig.get('browser_download_url') if sig else None
    if sig_url is not None and not (isinstance(sig_url, str) and sig_url.startswith('https://')):
        sig_url = None
    return {'name': asset['name'], 'url': url, 'sha256': sha,
            'sig_url': sig_url, 'size': size}


def github_payload(release, fetch_text=None):
    """Turn a GitHub releases/latest answer into the same shape as a
    registry's /api/releases/latest. fetch_text(url) -> str reads a small
    .sha256 file, for assets GitHub has no digest for. Raises SourceProblem."""
    if not isinstance(release, dict):
        raise SourceProblem('not a JSON object')
    if release.get('draft') or release.get('prerelease'):
        raise SourceProblem('the latest release is a draft or pre-release')
    tag = str(release.get('tag_name') or '')
    if not _STABLE_TAG.match(tag):
        raise SourceProblem(f'unexpected release tag {tag!r}')
    raw = release.get('assets')
    if not isinstance(raw, list):
        raise SourceProblem('no release files')
    assets = {a['name']: a for a in raw
              if isinstance(a, dict) and isinstance(a.get('name'), str)}
    tar = _file(assets.get(f'ANetBBS-{tag}.tar.gz'), assets, fetch_text)
    if tar is None:
        raise SourceProblem(f'release {tag} has no usable ANetBBS-{tag}.tar.gz')
    payload = dict(tar, version=tag, docker_tag=tag,
                   published_at=release.get('published_at'),
                   windows=_file(assets.get(f'ANetBBS-{tag}-win64-setup.exe'),
                                 assets, fetch_text))
    return payload
