# anetbbs/web/docs.py
"""In-app documentation viewer.

Reads markdown files from the docs/ directory at the project root,
renders them with the existing markdown filter, and exposes:
  /docs/                - index (table of contents)
  /docs/<slug>          - single doc page
  /tutorial             - slideshow walkthrough for new sysops
"""
from pathlib import Path
from flask import Blueprint, render_template, abort, url_for, request, current_app
from flask_login import current_user


docs_bp = Blueprint('docs', __name__, url_prefix='/docs')


@docs_bp.before_request
def _gate_docs():
    """DOCS_PUBLIC_ENABLED (default on, unchanged existing behavior) --
    real gap reported live: this blueprint had zero access control at
    all, reachable by anyone with no login. When off, sysop/developer
    docs (SECURITY.md, CHANGELOG.md, etc.) require an admin account."""
    if current_app.config.get('DOCS_PUBLIC_ENABLED', True):
        return
    if not (current_user.is_authenticated and current_user.is_admin):
        abort(403)

# CHANGELOG.md grows by a handful of entries every release and never
# shrinks — rendering the whole file as one markdown pass got slow to
# load as it grew. Paginate it by version-entry count instead of
# treating it like the other (static, bounded-size) docs pages.
CHANGELOG_ENTRIES_PER_PAGE = 15


class _ListPagination:
    """Minimal Pagination-like object for paginating a plain Python list,
    matching the subset of Flask-SQLAlchemy's Pagination interface the
    existing pagination markup (see echomail/area.html) already expects:
    page, pages, has_prev, has_next, prev_num, next_num, iter_pages()."""

    def __init__(self, page, per_page, total):
        self.per_page = per_page
        self.total = total
        self.pages = max(1, (total + per_page - 1) // per_page)
        self.page = max(1, min(page, self.pages))
        self.has_prev = self.page > 1
        self.has_next = self.page < self.pages
        self.prev_num = self.page - 1
        self.next_num = self.page + 1

    def iter_pages(self):
        # CHANGELOG won't realistically grow into the hundreds of pages —
        # no need for the ellipsis-truncation a huge DB-backed result set
        # would want.
        return range(1, self.pages + 1)


def _split_changelog(text):
    """Split CHANGELOG.md into (header, [entry_markdown, ...]).
    header is everything before the first '## ' version heading (the
    title + the "Versions are internal build numbers..." blurb); each
    entry is one '## v...' section including its heading, in the file's
    existing newest-first order."""
    header_lines = []
    entries = []
    current = []
    in_entry = False
    for line in text.splitlines(keepends=True):
        if line.startswith('## '):
            if current:
                entries.append(''.join(current))
            current = [line]
            in_entry = True
        elif in_entry:
            current.append(line)
        else:
            header_lines.append(line)
    if current:
        entries.append(''.join(current))
    return ''.join(header_lines), entries


def _docs_dir():
    """Return Path to the project's docs/ directory.
    Falls back gracefully if it doesn't exist."""
    here = Path(__file__).resolve().parent.parent.parent
    return here / 'docs'


# Files that used to ship in docs/ but no longer do. Updates copy new
# files over an install without deleting old ones, so an upgraded install
# can still have them on disk; never list or serve them.
RETIRED_DOCS = frozenset({'DEVELOPMENT-WORKFLOW'})


def _list_docs():
    """Return list of {slug, title, order} dicts, sorted by order."""
    out = []
    base = _docs_dir()
    if not base.is_dir():
        return out
    for p in sorted(base.glob('*.md')):
        slug = p.stem
        if slug in RETIRED_DOCS:
            continue
        title = slug.replace('-', ' ').replace('_', ' ').title()
        order = 100
        try:
            first_line = p.read_text(encoding='utf-8',
                                      errors='replace').splitlines()[0]
            if first_line.startswith('# '):
                title = first_line[2:].strip()
        except Exception:
            pass
        # Filename prefixes like "01-foo.md" control sort order.
        if '-' in slug and slug.split('-', 1)[0].isdigit():
            order = int(slug.split('-', 1)[0])
        out.append({'slug': slug, 'title': title, 'order': order, 'path': p})
    out.sort(key=lambda d: (d['order'], d['title'].lower()))
    return out


# Shared category order for the documentation index and page sidebar.
# Add every new guide here; test_docs_categories.py checks that all shipped
# guides have a home. Unlisted local/custom guides remain visible in Other.
DOC_CATEGORIES = [
    ('Getting Started', 'bi-rocket-takeoff', [
        '00-overview', '01-installing', 'INSTALL', '01b-no-root-install',
        'INSTALL-PI', 'INSTALL-WINDOWS', 'INSTALL-FREEBSD',
        'INSTALL-FREEBSD-MANUAL', 'INSTALL-MACOS', 'INSTALL-MACOS-MANUAL',
        '22-containers',
    ]),
    ('Daily Operations', 'bi-gear', [
        '02-sysop-daily-ops', '03-menus',
        '09-multinode-nodespy', '11-spam-control',
        '12-upgrading', '31-social-posting', '32-node-monitor',
        '21-scheduled-events', '28-anetbbs-cfg', '33-presence-alerts',
        '23-webhooks', '38-addons', '42-anetbbs-console',
        '44-graceful-shutdown', '46-terminal-workers',
    ]),
    ('Messaging & Networks', 'bi-envelope', [
        '06-echomail', '19-email', '34-jam-export',
        '20-federation', '39-fsxnet-interbbs', '27-mrc-chat',
        'MSP_LOOPBACK_TEST', 'tagline-localization',
    ]),
    ('Files & Transfers', 'bi-folder2-open', [
        '07-file-areas', 'FILEBASE-MIGRATION',
        '45-file-upload-moderation',
    ]),
    ('Look & Feel', 'bi-palette', [
        '04-ansi-screens', '08-themes', '36-ansi-editor', '35-mods-directory',
    ]),
    ('Doors & Games', 'bi-controller', [
        '05-external-programs', '14-door-games', '15-synchronet-compat',
        '26-synchronet-json-rpc-doors', '24-game-center', '40-mud',
        '41-lightbar-door-menus',
    ]),
    ('Terminals & Clients', 'bi-terminal', [
        '25-petscii', '37-enhanced-client', '43-web-terminal',
    ]),
    ('Web Features', 'bi-globe2', [
        '10-personal-pages', '13-image-galleries', '16-rss-reader',
        '18-wiki', '29-watch-live', '30-postcards',
    ]),
    ('Development', 'bi-code-slash', [
        '17-development',
    ]),
    ('Reference', 'bi-book', [
        'CHANGELOG', 'CHANGELOG-beta', 'PORTS', 'SECURITY',
    ]),
]


def _categorize(docs):
    """Group flat docs list into the DOC_CATEGORIES buckets.

    Anything not explicitly listed falls into a final 'Other' bucket so
    new doc files don't disappear if someone forgets to update the
    category map."""
    by_slug = {d['slug']: d for d in docs}
    out = []
    placed = set()
    for cat_name, icon, slugs in DOC_CATEGORIES:
        bucket = []
        for s in slugs:
            d = by_slug.get(s)
            if d is None:
                continue
            bucket.append(d)
            placed.add(s)
        if bucket:
            out.append({'name': cat_name, 'icon': icon, 'docs': bucket})
    leftovers = [d for d in docs if d['slug'] not in placed]
    if leftovers:
        out.append({'name': 'Other', 'icon': 'bi-three-dots', 'docs': leftovers})
    return out


@docs_bp.route('/')
def index():
    docs = _list_docs()
    categories = _categorize(docs)
    return render_template('docs/index.html',
                           docs=docs, categories=categories)


@docs_bp.route('/<slug>')
def view(slug):
    base = _docs_dir()
    target = base / f'{slug}.md'
    if slug in RETIRED_DOCS or not target.is_file():
        abort(404)
    body = target.read_text(encoding='utf-8', errors='replace')
    # Rewrite relative .md links to point at our /docs/<slug> route so
    # cross-references between docs pages work in the browser.
    import re as _re
    body = _re.sub(
        r'\]\((\d{0,3}-?[A-Za-z0-9_-]+)\.md\)',
        lambda m: ']({})'.format(url_for('docs.view',
                                          slug=m.group(1))),
        body)

    pagination = None
    if slug in ('CHANGELOG', 'CHANGELOG-beta'):
        header, entries = _split_changelog(body)
        page = request.args.get('page', 1, type=int)
        pagination = _ListPagination(page, CHANGELOG_ENTRIES_PER_PAGE, len(entries))
        start = (pagination.page - 1) * CHANGELOG_ENTRIES_PER_PAGE
        chunk = entries[start:start + CHANGELOG_ENTRIES_PER_PAGE]
        body = header + ''.join(chunk)

    docs = _list_docs()
    categories = _categorize(docs)
    return render_template('docs/view.html',
                           body=body, slug=slug, docs=docs,
                           categories=categories, pagination=pagination)
