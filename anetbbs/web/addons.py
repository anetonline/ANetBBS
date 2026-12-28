"""Admin -> Add-ons -- one install mechanism for optional, not-in-the-
stock-release pieces that previously each needed their own manual scp
+ extract (the Enhanced Client overlay, see
tools/build_enhanced_client_addon.sh) or already had their own
one-off button (the TheDraw font pack, see
anetbbs/web/ansi_editor.py's install_fonts()).

Deliberately does NOT use the sudo/systemd-run machinery
anetbbs/web/upgrades.py's full self-upgrade relies on. That machinery
exists because a self-upgrade replaces every file in the install and
must swap atomically out from under the running service -- an add-on
only ever ADDS a handful of new files under well-known subdirectories,
and both add-ons here are already designed to be inert until present/
enabled (main.py's own try/except ModuleNotFoundError guard around
EnhancedServer; tdf_fonts.scan_fonts() just sees an empty directory
until fonts exist), so a plain file write under the install root --
the same permission level the web process already writes
TDF_FONTS_DIR, the database, and the log file with -- is enough. The
Enhanced Client needs a restart afterward only because Python imports
enhanced_server.py once at process startup, not because of any file
permission gap; that case gets the same plain instructional message
anetbbs/web/admin.py already shows for other restart-requiring
settings changes, never a triggered restart.
"""
import os
import importlib
import shutil
import tarfile
import uuid
import zipfile

from flask import Blueprint, current_app, jsonify, render_template, request
from flask_login import login_required

from .access_control import require_admin_or_403
from ._addon_download import AddonRefused, DownloadError, pinned_download
from ..echomail.zip_safety import (
    MAX_ARCHIVE_UNCOMPRESSED, MAX_MEMBER_UNCOMPRESSED, ZipBombError,
    iter_safe_members,
)


addons_bp = Blueprint('addons', __name__, url_prefix='/admin/addons')



def _os_text(text):
    """Windows: the BBS is one service, restarted from the Control Center,
    and a newly switched-on listener also needs its firewall rule.
    FreeBSD: rc.d services, restarted with service(8). macOS: launchd
    services, restarted with launchctl kickstart."""
    if not text:
        return text
    from ..runtime import RUNTIME, restart_command
    if RUNTIME in ('rcd', 'launchd'):
        text = text.replace('sudo systemctl restart anetbbs.service', restart_command('anetbbs'))
        return text.replace('anetbbs.service', 'the anetbbs service')
    if os.name != 'nt':
        return text
    text = text.replace('sudo systemctl restart anetbbs.service',
                        'Restart BBS in the Control Center, then Update firewall there '
                        'if it asks')
    return text.replace('anetbbs.service', 'the ANetBBS service')


def _install_root(cfg):
    """Resolve the ANetBBS install root. INSTALL_DIR config wins;
    otherwise derive from this file's location -- same fallback
    anetbbs/web/upgrades.py's own _wrapper_path() uses."""
    install_dir = cfg.get('INSTALL_DIR') or ''
    if not install_dir:
        # anetbbs/web/addons.py -> install root is two parents up
        install_dir = os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))))
    return install_dir


def _enhanced_client_installed(app):
    # Admin-installed copy in DATA_DIR, or the older manual overlay
    # extracted into the install tree.
    from ..enhanced_addon import installed
    return installed(app.config)


def _tdf_fonts_installed(app):
    from ..features import tdf_fonts
    fonts_dir = app.config.get('TDF_FONTS_DIR', '')
    return bool(fonts_dir and tdf_fonts.scan_fonts(fonts_dir))


def _lightbar_doors_installed(app):
    from ..features.door_menu_addon import installed
    return installed(app.config)


def _console_installed(app):
    from ..console_launcher import installed
    return installed(app.config)


# Fixed, in-code registry -- these are deploy-time options (which
# GitHub Release a sysop pointed each URL config key at), not database
# rows, same spirit as TDF_FONTS_PACK_URL itself being a config var.
ADDONS = [
    {
        'id': 'lightbar_doors',
        'name': 'Lightbar Door Menus',
        'description': ('Scrollable game and door menus with category submenus, '
                        'keyboard navigation and layouts that fit your terminal. '
                        'When enabled, replaces game-menu artwork.'),
        'url_config_key': 'LIGHTBAR_DOORS_ADDON_URL',
        'archive_format': 'tar.gz',
        'extract_mode': 'addon_data',
        'archive_prefix': 'anetbbs/addons/lightbar_doors/',
        'data_subdir': 'addons/lightbar_doors',
        'allowed_prefixes': ('__init__.py', 'renderer.py', 'README.txt'),
        'needs_restart': None,
        'installed_check': _lightbar_doors_installed,
        'toggleable': True,
        'toggle_label': 'Use Lightbar Door Menus',
        'toggle_note': ('Off uses your current menus. Changes apply the next time '
                        'a caller opens Games; no restart needed.'),
        'toggle_on_msg': 'Lightbar menus enabled for the next Games visit.',
        'toggle_off_msg': 'Your usual game menus are restored for the next Games visit.',
        'docs_slug': '41-lightbar-door-menus',
        'docs_label': 'Setup and terminal controls',
    },
    {
        'id': 'console',
        'name': 'ANetBBS Console',
        'description': ('Full-screen sysop console for SSH: live dashboard, '
                        'node spy and kick, log viewer, service status and '
                        'configuration editors. Brings its own copy of the '
                        'Textual library, so nothing else needs installing.'),
        'usage': 'Run anetbbs-console from a shell on the BBS host.',
        'url_config_key': 'CONSOLE_ADDON_URL',
        'archive_format': 'tar.gz',
        'extract_mode': 'addon_data',
        'archive_prefix': 'anetbbs/addons/console/',
        'data_subdir': 'addons/console',
        # Kept in sync with tools/build_console_addon.sh's manifest.
        'allowed_prefixes': ('__init__.py', 'app.py', 'data.py', 'dialogs.py',
                             'config_specs.py', 'console.tcss', 'README.txt',
                             '_vendor/'),
        # Reinstalling swaps in a fresh directory instead of writing over
        # the old one, so files a newer bundled Textual no longer ships
        # can't linger and get imported alongside the new version.
        'replace_existing': True,
        'needs_restart': None,
        'installed_check': _console_installed,
    },
    {
        'id': 'enhanced_client',
        'name': 'Enhanced Client',
        'description': ('Browser-based Canvas+WebSocket terminal with clickable '
                        'menus and its own listener (port 6402 by default). '
                        'Installed into the data directory, so core upgrades '
                        'keep it.'),
        'usage': ('Switch it on below, restart anetbbs.service, then open '
                  'http://<this host>:6402/ (ENHANCED_PORT) in a browser.'),
        'url_config_key': 'ENHANCED_CLIENT_ADDON_URL',
        'archive_format': 'tar.gz',
        'extract_mode': 'addon_data',
        # The archive keeps the files' install-tree layout (anetbbs/core/
        # ..., anetbbs/enhanced_client/...); it is unpacked as-is under
        # DATA_DIR/addons/enhanced_client, where anetbbs/enhanced_addon.py
        # puts it on the package paths at startup.
        'archive_prefix': '',
        'data_subdir': 'addons/enhanced_client',
        # Kept in sync with tools/build_enhanced_client_addon.sh's own
        # FILES allowlist + its anetbbs/enhanced_client/ directory walk
        # -- anything in the downloaded archive outside this list is
        # skipped, never written, regardless of what the archive claims.
        'allowed_prefixes': (
            'anetbbs/core/enhanced_server.py',
            'anetbbs/features/enhanced_protocol.py',
            'anetbbs/static/fonts/Flexi_IBM_VGA_False.ttf',
            'anetbbs/static/fonts/Flexi_IBM_VGA_False.woff',
            'anetbbs/enhanced_client/',
        ),
        'replace_existing': True,
        'needs_restart': 'anetbbs.service',
        'installed_check': _enhanced_client_installed,
        'toggleable': True,
        'toggle_label': 'Run the Enhanced Client listener',
        'toggle_note': ('Takes effect when anetbbs.service restarts. '
                        'ENHANCED_ENABLED=true in the environment also turns it on.'),
        'toggle_on_msg': ('Switched on. Restart to start the listener: '
                          'sudo systemctl restart anetbbs.service'),
        'toggle_off_msg': ('Switched off. Restart to stop the listener: '
                           'sudo systemctl restart anetbbs.service'),
        'docs_slug': '37-enhanced-client',
        'docs_label': 'Enhanced Client guide',
    },
    {
        'id': 'tdf_fonts',
        'name': 'TheDraw Font Pack',
        'description': ('TheDraw .TDF fonts for the web ANSI editor\'s '
                         'font picker. Also installable from that '
                         'editor\'s own panel -- listed here too since '
                         'it is fetched the same way.'),
        'url_config_key': 'TDF_FONTS_PACK_URL',
        'archive_format': 'zip',
        'extract_mode': 'flatten',
        'dest_dir_config_key': 'TDF_FONTS_DIR',
        'suffix': '.tdf',
        'needs_restart': None,
        'installed_check': _tdf_fonts_installed,
    },
]


def _iter_archive_entries(tmp_path, archive_format):
    """Yields (relpath, data) for every real file in the downloaded
    archive -- abstracts over zip (the font pack's real format) vs
    tar.gz (build_enhanced_client_addon.sh's real output format) so
    the extraction helpers below don't care which one a given add-on's
    Release asset actually is. For tar.gz, strips the archive's own
    top-level versioned directory (ANetBBS-EnhancedClient-addon-X.Y.Z/)
    the same way that script's own install instructions already tell a
    sysop to do by hand with `tar --strip-components=1`."""
    if archive_format == 'zip':
        with zipfile.ZipFile(tmp_path) as z:
            for info, data in iter_safe_members(z):
                yield info.filename, data
    elif archive_format == 'tar.gz':
        # Same zip-bomb risk as the zip branch above (a small,
        # highly-compressed tar.gz can declare a tiny member whose
        # actual decompressed size is enormous) -- member.size is the
        # declared uncompressed size, free to read before extractfile()
        # ever decompresses anything, same discipline as
        # zip_safety.iter_safe_members() applies to zip members.
        total = 0
        with tarfile.open(tmp_path, 'r:gz') as t:
            for member in t.getmembers():
                if not member.isfile():
                    continue
                if member.size > MAX_MEMBER_UNCOMPRESSED:
                    raise ZipBombError(
                        f'{member.name!r} declares {member.size} bytes '
                        f'uncompressed (per-member cap '
                        f'{MAX_MEMBER_UNCOMPRESSED}) -- refusing to extract')
                total += member.size
                if total > MAX_ARCHIVE_UNCOMPRESSED:
                    raise ZipBombError(
                        f'cumulative declared uncompressed size '
                        f'({total} bytes) exceeds archive cap '
                        f'({MAX_ARCHIVE_UNCOMPRESSED}) at member '
                        f'{member.name!r} -- refusing to extract remaining '
                        'members')
                name = member.name.split('/', 1)[1] if '/' in member.name else member.name
                f = t.extractfile(member)
                yield name, (f.read() if f else b'')
    else:
        raise ValueError(f'unknown archive_format: {archive_format!r}')


def _extract_flatten(entries, dest_dir, suffix):
    """Writes every entry whose basename ends with `suffix` directly
    into dest_dir, discarding whatever folder structure the archive
    itself used -- same flattening ansi_editor.install_fonts() already
    does and for the same reason (tdf_fonts.scan_fonts() only scans
    dest_dir itself, not subfolders)."""
    os.makedirs(dest_dir, exist_ok=True)
    root = os.path.realpath(dest_dir)
    installed = skipped = 0
    for relpath, data in entries:
        name = os.path.basename(relpath)
        if suffix and not name.lower().endswith(suffix):
            continue
        dest = os.path.realpath(os.path.join(dest_dir, name))
        if dest != root and not dest.startswith(root + os.sep):
            skipped += 1
            continue
        with open(dest, 'wb') as out:
            out.write(data)
        installed += 1
    return installed, skipped


def _extract_preserve_paths(entries, install_root, allowed_prefixes):
    """Writes each entry to its real relative path under install_root,
    but only when that path matches one of allowed_prefixes (an exact
    file path, or a directory prefix ending in '/') -- anything else in
    the archive is silently skipped, never written. Real zip-slip
    containment check applies on top, same discipline as the font
    installer's own flatten path."""
    root = os.path.realpath(install_root)
    installed = skipped = 0
    for relpath, data in entries:
        rel = relpath.lstrip('/')
        # An exact-file entry (no trailing '/') must match exactly --
        # `rel.startswith(p)` alone would also let
        # 'anetbbs/core/enhanced_server.py.evil' or a similarly-named
        # sibling through, since startswith() has no path-boundary
        # check. A directory-prefix entry (ends in '/') legitimately
        # matches anything under it via startswith(). Real containment
        # (the realpath check just below) already prevents actual
        # traversal outside install_root either way -- this tightens
        # the allowlist itself to mean what its own docstring says.
        if not any(rel == p or (p.endswith('/') and rel.startswith(p))
                   for p in allowed_prefixes):
            skipped += 1
            continue
        dest = os.path.realpath(os.path.join(install_root, rel))
        if dest != root and not dest.startswith(root + os.sep):
            skipped += 1
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, 'wb') as out:
            out.write(data)
        installed += 1
    return installed, skipped


def _extract_replacing(entries, dest, allowed_prefixes):
    """Extracts into a fresh sibling directory, then swaps it in for
    dest. If the archive holds no matching files, dest is left exactly
    as it was. The swap is two renames on the same filesystem; a crash
    between them leaves the previous copy at dest + '.old-*', never a
    half-written mix of two versions."""
    parent = os.path.dirname(dest.rstrip(os.sep))
    os.makedirs(parent, exist_ok=True)
    tag = uuid.uuid4().hex[:8]
    staging = f'{dest}.new-{tag}'
    retired = f'{dest}.old-{tag}'
    moved_old = False
    try:
        installed, skipped = _extract_preserve_paths(entries, staging, allowed_prefixes)
        if installed == 0:
            return installed, skipped
        if os.path.exists(dest):
            os.rename(dest, retired)
            moved_old = True
        try:
            os.rename(staging, dest)
        except OSError:
            # Put the previous install back rather than deleting it below.
            if moved_old and not os.path.exists(dest):
                os.rename(retired, dest)
                moved_old = False
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if moved_old:
            shutil.rmtree(retired, ignore_errors=True)
    return installed, skipped


@addons_bp.route('/')
@login_required
def index():
    require_admin_or_403()
    items = []
    for entry in ADDONS:
        url = current_app.config.get(entry['url_config_key'], '')
        try:
            installed = bool(entry['installed_check'](current_app))
        except Exception:
            installed = False
        items.append({
            'id': entry['id'],
            'name': entry['name'],
            'description': entry['description'],
            'configured': bool(url),
            'installed': installed,
            'url_config_key': entry['url_config_key'],
            'needs_restart': _os_text(entry.get('needs_restart')),
            'usage': _os_text(entry.get('usage')),
            'toggleable': entry.get('toggleable', False),
            'enabled': _toggle_get(entry['id']) if entry.get('toggleable') else False,
            'toggle_label': entry.get('toggle_label'),
            'toggle_note': _os_text(entry.get('toggle_note')),
            'toggle_on_msg': _os_text(entry.get('toggle_on_msg')),
            'toggle_off_msg': _os_text(entry.get('toggle_off_msg')),
            'docs_slug': entry.get('docs_slug'),
            'docs_label': entry.get('docs_label'),
        })
    return render_template('admin/addons.html', items=items)


def _toggle_module(addon_id):
    """The setting module behind each add-on's on/off switch; both keep
    a small JSON file in DATA_DIR that the web and terminal services
    share."""
    if addon_id == 'lightbar_doors':
        from ..features import door_menu_addon
        return door_menu_addon
    if addon_id == 'enhanced_client':
        from .. import enhanced_addon
        return enhanced_addon
    return None


def _toggle_get(addon_id):
    mod = _toggle_module(addon_id)
    return bool(mod and mod.enabled(current_app.config))


@addons_bp.route('/<addon_id>/toggle', methods=['POST'])
@login_required
def toggle_addon(addon_id):
    require_admin_or_403()
    entry = next((a for a in ADDONS if a['id'] == addon_id and a.get('toggleable')), None)
    mod = _toggle_module(addon_id) if entry else None
    if mod is None:
        return jsonify({'error': 'unknown add-on'}), 404
    payload = request.get_json(silent=True) or {}
    value = payload.get('enabled') if isinstance(payload, dict) else None
    if not isinstance(value, bool):
        return jsonify({'error': 'enabled must be true or false'}), 400
    if value and not entry['installed_check'](current_app):
        return jsonify({'error': f"Install {entry['name']} before enabling it."}), 409
    try:
        mod.set_enabled(current_app.config, value)
    except OSError:
        current_app.logger.exception('Could not save the %s setting', entry['name'])
        return jsonify({'error': 'Could not save the setting.'}), 500
    return jsonify({'enabled': value})


class AddonInstallError(Exception):
    """An install that was refused or failed; .status is the HTTP status
    the web route answers with."""
    def __init__(self, message, status=500):
        super().__init__(message)
        self.status = status


def find_addon(addon_id):
    return next((a for a in ADDONS if a['id'] == addon_id), None)


def install_addon_files(app, entry):
    """Download the add-on from its configured URL and unpack it.
    Shared by the web admin and `anetbbs-admin addon install`. Returns
    (files installed, files skipped)."""
    url = app.config.get(entry['url_config_key'], '')
    if not url:
        raise AddonInstallError(f"{entry['url_config_key']} is not configured — "
                                "set it in your environment/config first", 400)
    try:
        tmp_path = pinned_download(url, entry['url_config_key'], app.config,
                                   user_agent='ANetBBS/addons')
    except AddonRefused as exc:
        raise AddonInstallError(str(exc), exc.status) from None
    except DownloadError as exc:
        raise AddonInstallError(str(exc), 502) from None

    try:
        entries = list(_iter_archive_entries(tmp_path, entry['archive_format']))

        if entry['extract_mode'] == 'addon_data':
            prefix = entry['archive_prefix']
            selected = ((name[len(prefix):], data) for name, data in entries
                        if name.startswith(prefix))
            dest = os.path.join(app.config['DATA_DIR'], entry['data_subdir'])
            if entry.get('replace_existing'):
                installed, skipped = _extract_replacing(
                    selected, dest, entry['allowed_prefixes'])
            else:
                installed, skipped = _extract_preserve_paths(
                    selected, dest, entry['allowed_prefixes'])
        elif entry['extract_mode'] == 'flatten':
            dest_dir = app.config.get(entry['dest_dir_config_key'], '')
            if not dest_dir:
                raise AddonInstallError(f"{entry['dest_dir_config_key']} is not configured", 400)
            installed, skipped = _extract_flatten(entries, dest_dir, entry.get('suffix', ''))
        else:
            install_root = _install_root(app.config)
            installed, skipped = _extract_preserve_paths(
                entries, install_root, entry['allowed_prefixes'])
    except (zipfile.BadZipFile, tarfile.TarError, ZipBombError, ValueError, OSError) as exc:
        raise AddonInstallError(f'install failed: {exc}') from None
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

    if installed == 0:
        raise AddonInstallError('downloaded archive contained no matching files')
    importlib.invalidate_caches()
    return installed, skipped


def restart_hint(entry):
    if not entry.get('needs_restart'):
        return None
    return _os_text('Installed. Some changes require a service '
                    f"restart: sudo systemctl restart {entry['needs_restart']}")


@addons_bp.route('/<addon_id>/install', methods=['POST'])
@login_required
def install_addon(addon_id):
    require_admin_or_403()
    entry = find_addon(addon_id)
    if entry is None:
        return jsonify({'error': 'unknown add-on'}), 404
    try:
        installed, skipped = install_addon_files(current_app, entry)
    except AddonInstallError as exc:
        return jsonify({'error': str(exc)}), exc.status
    result = {'installed': installed, 'skipped': skipped}
    hint = restart_hint(entry)
    if hint:
        result['restart_hint'] = hint
    return jsonify(result)
