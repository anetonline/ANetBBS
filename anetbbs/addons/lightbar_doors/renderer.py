"""Adaptive door picker: ANSI/wide/enhanced, ASCII and native PETSCII.

Every row stops at cols-1. Painting is row-diffed for cursor-capable
terminals; plain ASCII uses bounded pages with a visible selection marker.
"""
from dataclasses import dataclass
import textwrap

from ...core.text_safety import strip_untrusted_escapes

STYLES = dict(border='0;34', title='1;36', accent='1;33', normal='0;37',
              muted='0;37', selected='0;44;1;37')


@dataclass(frozen=True)
class Line:
    parts: tuple

    @property
    def text(self):
        return ''.join(text for _, text in self.parts)


def clean(value, plain=False):
    text = ' '.join(strip_untrusted_escapes(str(value or '')).split())
    encoding = 'ascii' if plain else 'cp437'
    return ''.join(c for c in text.encode(encoding, 'replace').decode(encoding)
                   if ord(c) >= 32 and not 127 <= ord(c) <= 159)


def fit(text, width):
    if width <= 0:
        return ''
    if len(text) > width:
        return text[:max(0, width - 3)] + ('.' * min(3, width))
    return text.ljust(width)


def geometry(session):
    mode = getattr(session, 'term_mode', 'ansi')
    size = getattr(session, 'window_size', (80, 24))
    cols = getattr(session, 'petscii_width', 40) if mode == 'petscii' else size[0]
    rows = size[1] or (25 if mode == 'petscii' else 24)
    # Leave the final physical column and final row free. Respect even
    # small negotiated dimensions rather than imposing an 80-col minimum.
    return max(1, min(511, int(cols) - 1)), max(1, min(199, int(rows) - 1))


def frame(session, title, path, entries, selected, top, number=''):
    width, height = geometry(session)
    plain = getattr(session, 'term_mode', 'ansi') in ('ascii', 'petscii')
    chars = ('+', '+', '+', '+', '-', '|') if plain else ('┌', '┐', '└', '┘', '─', '│')
    tl, tr, bl, br, hz, vr = chars
    inner = max(0, width - 2)
    visible = max(1, height - 10)
    if height < 12 or width < 30:
        # Compact mode still has a selection, status and usable controls.
        visible = max(1, height - 4)
        lines = [Line((('title', fit(clean(title, plain), width)),))]
        for offset in range(visible):
            idx = top + offset
            text = ('> ' if idx == selected else '  ')
            text += clean(entries[idx]['name'], plain) if idx < len(entries) else ''
            lines.append(Line(((('selected' if idx == selected else 'normal'), fit(text, width)),)))
        lines.append(Line((('accent', fit('Enter: select  Q: back', width)),)))
        lines.append(Line((('muted', fit(f'{selected + 1 if entries else 0}/{len(entries)}', width)),)))
        return lines[:height], visible

    def box(text='', style='normal'):
        return Line((('border', vr), (style, fit(text, inner)), ('border', vr)))

    def divider(left=tl, right=tr):
        return Line((('border', left + hz * inner + right),))

    lines = [divider(), box(' A-NET / PLAY', 'accent'),
             box(' ' + clean(title, plain), 'title'),
             box(' ' + clean(path, plain), 'muted'), divider('+' if plain else '├', '+' if plain else '┤')]
    sidebar = width >= 105
    list_width = (inner * 3 // 5) if sidebar else inner
    detail_width = max(1, inner - list_width - 1)
    item = entries[selected] if entries else {}
    details = []
    if sidebar:
        details = [' SELECTED', '', *textwrap.wrap(clean(item.get('name', 'No games yet'), plain),
                                                   max(1, detail_width - 3)), '',
                   *textwrap.wrap(clean(item.get('hint', ''), plain), max(1, detail_width - 3)), '',
                   clean(item.get('group', ''), plain)]
    for offset in range(visible):
        idx = top + offset
        if idx < len(entries):
            entry = entries[idx]
            marker = '> ' if idx == selected else '  '
            number_label = str(entry.get('number', idx + 1))
            suffix = ' /' if entry.get('kind') == 'category' else ''
            text = marker + number_label.rjust(3) + (' + ' if suffix else '   ') + clean(entry['name'], plain)
        else:
            text = '  No games available' if not entries and offset == 0 else ''
        left_style = 'selected' if idx == selected and idx < len(entries) else 'normal'
        parts = [('border', vr), (left_style, fit(text, list_width))]
        if sidebar:
            parts += [('border', vr), ('accent' if offset == 0 else 'normal',
                                       fit((' ' + details[offset].lstrip()) if offset < len(details) and details[offset] else '', detail_width))]
        parts += [('border', vr)]
        lines.append(Line(tuple(parts)))
    lines.append(divider('+' if plain else '├', '+' if plain else '┤'))
    lines.append(box(' ' + clean(item.get('hint', 'There are no games available here.'), plain), 'muted'))
    status = (f' Number: {number} [Enter]' if number else
              f' {selected + 1 if entries else 0} / {len(entries)}'
              + f'   Showing {top + 1 if entries else 0}-{min(len(entries), top + visible)}')
    lines.append(box(status, 'accent'))
    hints = (' U/D Move  RET Select  Q Back' if getattr(session, 'term_mode', '') == 'petscii'
             else ' J/K Move  N/P Page  Enter  Q Back' if plain or width < 65
             else ' Up/Down Move  PgUp/PgDn Page  Enter Select  Esc Back')
    lines.append(box(hints, 'muted'))
    lines.append(divider(bl, br))
    return lines, visible


async def paint(session, lines, previous, full=False):
    mode = getattr(session, 'term_mode', 'ansi')
    if mode == 'ascii':
        await session.write('\r\n'.join(line.text.rstrip() for line in lines) + '\r\n')
        return
    if mode == 'petscii':
        from ...features import petscii_codec as p
        if full:
            await session.write(p.CLR_HOME)
        colors = dict(border=p.COLOR_LIGHT_BLUE, title=p.COLOR_CYAN,
                      accent=p.COLOR_YELLOW, normal=p.COLOR_WHITE,
                      muted=p.COLOR_LIGHT_GREY, selected=p.COLOR_WHITE)
        for idx, line in enumerate(lines):
            if not full and idx < len(previous) and line == previous[idx]:
                continue
            text = p.HOME + p.CURSOR_DOWN * idx
            for style, part in line.parts:
                text += colors[style] + (p.REVERSE_ON if style == 'selected' else p.REVERSE_OFF) + part
            await session.write(text + p.REVERSE_OFF + p.COLOR_WHITE)
        return
    if full:
        await session.write('\x1b[2J\x1b[H\x1b[?25l')
    out = []
    for idx, line in enumerate(lines):
        if not full and idx < len(previous) and line == previous[idx]:
            continue
        out.append(f'\x1b[{idx + 1};1H')
        for style, part in line.parts:
            out.append(f'\x1b[{STYLES[style]}m' + part)
        out.append('\x1b[0m')
    out.append(f'\x1b[{len(lines) + 1};1H')
    await session.write(''.join(out))


async def choose(session, title, path, entries, initial=0):
    selected = min(max(0, initial), max(0, len(entries) - 1))
    top, previous, size, number = 0, [], None, ''
    try:
        while True:
            new_size = geometry(session)
            _, visible = frame(session, title, path, entries, selected, top)
            top = min(top, max(0, len(entries) - visible))
            if selected < top:
                top = selected
            elif selected >= top + visible:
                top = selected - visible + 1
            lines, visible = frame(session, title, path, entries, selected, top, number)
            await paint(session, lines, previous, full=size != new_size)
            previous, size = lines, new_size
            if hasattr(session, '_heartbeat_node'):
                try:
                    session._heartbeat_node(page='games' if path == 'Games' else 'games:doors',
                                            action='menu: ' + clean(title))
                except Exception:
                    pass

            async def redraw():
                # NAWS may have changed while the user was away. Rebuild
                # rather than repainting the previous terminal's width.
                _, current_visible = frame(session, title, path, entries, selected, top)
                current_top = min(top, max(0, len(entries) - current_visible))
                current_top = max(0, min(current_top, selected))
                if selected >= current_top + current_visible:
                    current_top = selected - current_visible + 1
                fresh, _ = frame(session, title, path, entries, selected, current_top, number)
                await paint(session, fresh, [], full=True)

            key = await session.read_key_arrow(on_afk_redraw=redraw)
            if key in ('Q', 'B', 'ESC', 'LEFT', 'CTRL_C'):
                return None
            if key in ('UP', 'K'):
                selected = max(0, selected - 1)
            elif key in ('DOWN', 'J'):
                selected = min(max(0, len(entries) - 1), selected + 1)
            elif key in ('PGUP', 'P'):
                selected = max(0, selected - visible)
            elif key in ('PGDN', 'N'):
                selected = min(max(0, len(entries) - 1), selected + visible)
            elif key in ('HOME', 'G'):
                selected = 0
            elif key in ('END', 'E'):
                selected = max(0, len(entries) - 1)
            elif key in ('ENTER', 'RIGHT'):
                if number:
                    found = next((i for i, item in enumerate(entries)
                                  if str(item.get('number')) == number), None)
                    number = ''
                    if found is not None:
                        return found
                    continue
                return selected if entries else None
            elif isinstance(key, str) and key.isascii() and key.isdigit():
                number = (number + key)[-6:]
                continue
            number = ''
    finally:
        mode = getattr(session, 'term_mode', 'ansi')
        if mode not in ('ascii', 'petscii'):
            await session.write('\x1b[0m\x1b[?25h')
