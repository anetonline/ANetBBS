"""Optional renderer behavior; stock archives can run core tests without it."""
import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

r = pytest.importorskip('anetbbs.addons.lightbar_doors.renderer')


class Session:
    def __init__(self, keys=(), mode='ansi', size=(80, 24), petscii_width=40):
        self.term_mode, self.window_size = mode, size
        self.petscii_width = petscii_width
        self.keys, self.output = list(keys), []
        self.user = {'id': None, 'access_level': 10}

    async def write(self, text):
        self.output.append(text)

    async def read_key_arrow(self, **kwargs):
        if not self.keys:
            return 'Q'
        key = self.keys.pop(0)
        if callable(key):
            return key(self)
        return key


def entries(count=200):
    return [dict(name=f'Game {n:03d}', hint='An adventure waiting to be played. ' * 10,
                 number=n + 1, group='Adventures') for n in range(count)]


@pytest.mark.parametrize('size', [(80, 24), (132, 37), (160, 50), (80, 25), (40, 25), (24, 12), (10, 6)])
@pytest.mark.parametrize('mode', ['ansi', 'wide', 'ascii', 'enhanced'])
def test_every_row_fits_reserved_column_and_reported_height(size, mode):
    session = Session(mode=mode, size=size)
    rows, _ = r.frame(session, 'Door Games ' * 25, 'Games / ' * 30, entries(), 0, 0)
    assert len(rows) <= size[1] - 1
    assert all(len(row.text) <= size[0] - 1 for row in rows)
    if mode == 'ascii':
        assert all(row.text.isascii() for row in rows)
    for row in rows:
        row.text.encode('cp437')


@pytest.mark.parametrize('cols', [40, 80])
def test_petscii_uses_native_width_instead_of_naws(cols):
    session = Session(mode='petscii', size=(132, 25), petscii_width=cols)
    rows, _ = r.frame(session, 'Games', 'Games', entries(), 0, 0)
    assert all(len(row.text) <= cols - 1 and row.text.isascii() for row in rows)
    asyncio.run(r.paint(session, rows, [], full=True))
    wire = ''.join(session.output)
    assert '\x1b' not in wire
    assert '\x93' in wire and '\x12' in wire and '\x92' in wire


def test_navigation_reaches_last_item_and_does_not_clear_each_key():
    session = Session(['END', 'ENTER'])
    assert asyncio.run(r.choose(session, 'Doors', 'Games / Doors', entries(345))) == 344
    wire = ''.join(session.output)
    assert 'Game 344' in wire
    assert wire.count('\x1b[2J') == 1
    assert wire.endswith('\x1b[0m\x1b[?25h')
    assert all(int(n) < 80 for n in re.findall(r'\x1b\[\d+;(\d+)H', wire))
    assert all(int(n) <= 24 for n in re.findall(r'\x1b\[(\d+);\d+H', wire))


def test_paging_and_plain_ascii_navigation():
    session = Session(['N', 'J', 'ENTER'], mode='ascii')
    rows, visible = r.frame(session, 'Doors', 'Doors', entries(), 0, 0)
    assert asyncio.run(r.choose(session, 'Doors', 'Doors', entries())) == visible + 1
    wire = ''.join(session.output)
    assert '\x1b' not in wire and wire.isascii()
    assert '> ' in wire
    assert all(len(line) <= 79 for line in wire.splitlines())


def test_numeric_selection_uses_configured_number_and_invalid_number_does_not_launch():
    items = entries(2)
    items[0]['number'], items[1]['number'] = 7, 42
    session = Session(['9', 'ENTER', '4', '2', 'ENTER'])
    assert asyncio.run(r.choose(session, 'Doors', 'Doors', items)) == 1


def test_resize_recomputes_viewport_and_keeps_selection():
    def resize(session):
        session.window_size = (132, 37)
        return 'DOWN'
    session = Session(['END', resize, 'ENTER'])
    assert asyncio.run(r.choose(session, 'Doors', 'Doors', entries(100))) == 99
    assert ''.join(session.output).count('\x1b[2J') == 2


def test_untrusted_labels_cannot_move_cursor_or_change_colors():
    items = [dict(name='Game\x1b[2J\x1b]0;bad\x07\r\nNAME', hint='\x1b[31mfoo\x07', number=1)]
    rows, _ = r.frame(Session(), 'Doors', 'Doors', items, 0, 0)
    assert all('\x1b' not in row.text and '\x07' not in row.text and '\n' not in row.text for row in rows)


def test_submenus_restore_parent_selection_and_use_existing_launcher():
    from anetbbs.addons.lightbar_doors import doors
    session = Session(['DOWN', 'ENTER', 'ENTER', 'Q', 'ENTER', 'Q', 'Q'])
    launch = AsyncMock()
    games = [dict(id=1, name='LORD', category='rpg', sort_order=1),
             dict(id=2, name='TradeWars', category='space', sort_order=1)]
    data = dict(games=games, names={'rpg':'Role Playing','space':'Space'},
                order=[('submenu','rpg'), ('submenu','space')], numbers={'rpg':1,'space':2})
    asyncio.run(doors(session, SimpleNamespace(_launch=launch), data))
    assert launch.await_count == 1
    assert launch.await_args.args[0]['id'] == 2


def test_petscii_center_preserves_existing_game_availability():
    from anetbbs.addons.lightbar_doors import center
    session = Session(['ENTER', 'Q'], mode='petscii')
    manager = SimpleNamespace(show_door_menu=AsyncMock(), play_number_guess=AsyncMock())
    asyncio.run(center(session, manager))
    manager.show_door_menu.assert_not_awaited()
    manager.play_number_guess.assert_awaited_once()


def test_carrier_loss_propagates_and_restores_cursor():
    from anetbbs.core.session import CarrierLost
    session = Session()
    session.read_key_arrow = AsyncMock(side_effect=CarrierLost('gone'))
    with pytest.raises(CarrierLost):
        asyncio.run(r.choose(session, 'Doors', 'Doors', entries(2)))
    assert ''.join(session.output).endswith('\x1b[0m\x1b[?25h')


@pytest.mark.parametrize('size',[(80,24),(132,37),(40,25)])
def test_ansi_wire_never_prints_into_last_physical_column_or_scrolls(size):
    session=Session(['DOWN','PGDN','END','HOME','Q'],size=size)
    asyncio.run(r.choose(session,'Doors','Doors',entries(150)))
    x=y=0
    for token in re.split(r'(\x1b\[[0-9;?]*[A-Za-z])',''.join(session.output)):
        if token.startswith('\x1b['):
            if token.endswith('H'):
                row,col=token[2:-1].split(';') if ';' in token else ('1','1')
                y,x=int(row)-1,int(col)-1
            elif token=='\x1b[2J':
                x=y=0
            continue
        for char in token:
            assert 0<=x<size[0]-1, (size,x,char)
            assert 0<=y<size[1]
            x+=1


from tests.platform_skips import linux_only  # noqa: E402


@linux_only   # tools/build_lightbar_doors_addon.sh: GNU tar --sort, sha256sum; releases build on Linux
def test_addon_archive_is_separate_reproducible_and_contains_only_renderer_files(tmp_path):
    from pathlib import Path
    import hashlib,os,subprocess,tarfile
    root=Path(__file__).resolve().parents[1]
    env=dict(os.environ,ANETBBS_ADDON_OUT_DIR=str(tmp_path))
    subprocess.run(['bash',str(root/'tools/build_lightbar_doors_addon.sh')],env=env,check=True,capture_output=True)
    archive=next(tmp_path.glob('*.tar.gz'))
    with tarfile.open(archive) as tar:
        names=[m.name.split('/',1)[1] for m in tar.getmembers()]
    assert set(names)=={'anetbbs/addons/lightbar_doors/__init__.py',
                        'anetbbs/addons/lightbar_doors/renderer.py',
                        'anetbbs/addons/lightbar_doors/README.txt'}
    digest=hashlib.sha256(archive.read_bytes()).hexdigest()
    subprocess.run(['bash',str(root/'tools/build_lightbar_doors_addon.sh')],env=env,check=True,capture_output=True)
    assert hashlib.sha256(archive.read_bytes()).hexdigest()==digest
    assert Path(str(archive)+'.sha256').read_text().startswith(digest)


def test_afk_restore_uses_new_dimensions_after_a_resize():
    session=Session(mode='wide',size=(132,37))
    restored=[]
    async def read(**kwargs):
        session.window_size=(80,24)
        before=len(session.output)
        await kwargs['on_afk_redraw']()
        restored.extend(session.output[before:])
        return 'Q'
    session.read_key_arrow=read
    assert asyncio.run(r.choose(session,'Doors','Doors',entries())) is None
    text=''.join(restored)
    for row in re.split(r'\x1b\[\d+;1H',text):
        plain=re.sub(r'\x1b\[[0-9;?]*[A-Za-z]','',row)
        assert len(plain)<=79
