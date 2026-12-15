"""A page that extends a layout can only fill blocks the layout defines.

Ten admin and download pages put their <style> in a ``head`` block that
base.html never had, so Jinja dropped it without an error and the pages
showed unstyled (on the Backups page, file names ran together)."""
import os

from jinja2 import Environment, FileSystemLoader, nodes

TEMPLATES = os.path.join(os.path.dirname(__file__), '..', 'anetbbs', 'templates')


def _env():
    return Environment(loader=FileSystemLoader(TEMPLATES),
                       extensions=['jinja2.ext.do', 'jinja2.ext.loopcontrols'])


def _all_blocks(env, name, seen=None):
    """Every block a layout renders, following its own extends chain."""
    seen = seen or set()
    if name in seen:
        return set()
    seen.add(name)
    tree = env.parse(env.loader.get_source(env, name)[0])
    blocks = {b.name for b in tree.find_all(nodes.Block)}
    for ext in tree.find_all(nodes.Extends):
        if isinstance(ext.template, nodes.Const):
            blocks |= _all_blocks(env, ext.template.value, seen)
    return blocks


def test_every_filled_block_exists_in_the_layout():
    env = _env()
    problems = []
    for root, _dirs, files in os.walk(TEMPLATES):
        for fn in files:
            if not fn.endswith('.html'):
                continue
            rel = os.path.relpath(os.path.join(root, fn), TEMPLATES).replace(os.sep, '/')
            tree = env.parse(env.loader.get_source(env, rel)[0])
            parents = [e.template.value for e in tree.find_all(nodes.Extends)
                       if isinstance(e.template, nodes.Const)]
            if not parents:
                continue
            available = _all_blocks(env, parents[0])
            # Only the page's top-level blocks fill the layout; a block
            # nested inside another is the page's own.
            top = [n for n in tree.body if isinstance(n, nodes.Block)]
            problems += [f'{rel}: block {b.name!r} is not in {parents[0]}'
                         for b in top if b.name not in available]
    assert problems == []
