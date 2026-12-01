"""Lightbar Door Menus, optional add-on v1.0.0."""
from .renderer import choose

__version__ = '1.0.0'


async def center(session, manager, data=None):
    petscii = getattr(session, 'term_mode', 'ansi') == 'petscii'
    entries = [] if petscii else [dict(name='Door Games', hint='Browse your door library',
                                       kind='category', value='doors', number=1)]
    entries += [dict(name='Number Guessing', hint='A quick built-in guessing game',
                     value='guess', number=1 if petscii else 2),
                dict(name='Return to Main Menu', hint='Back to the BBS',
                     value='back', number=2 if petscii else 3)]
    selected = 0
    while True:
        selected = await choose(session, 'GAME CENTER', 'Games', entries, selected)
        if selected is None or entries[selected]['value'] == 'back':
            return
        if entries[selected]['value'] == 'doors':
            await manager.show_door_menu()
        else:
            await manager.play_number_guess()


async def doors(session, manager, data):
    games, names, order = data['games'], data['names'], data['order']
    grouped = {}
    for game in games:
        grouped.setdefault(game['category'], []).append(game)
    entries = []
    for kind, value in order:
        if kind == 'submenu':
            members = grouped[value]
            entries.append(dict(name=names.get(value, value), kind='category',
                                hint=f'{len(members)} games in this collection',
                                value=value, number=data['numbers'].get(value, 0)))
        else:
            entries.append(_game_entry(value, names))
    positions = {'root': 0}
    while True:
        selected = await choose(session, 'DOOR GAMES', 'Games / Door Games',
                                entries, positions['root'])
        if selected is None:
            return
        positions['root'] = selected
        entry = entries[selected]
        if entry.get('kind') != 'category':
            await manager._launch(entry['game'])
            continue
        slug = entry['value']
        members = [_game_entry(game, names) for game in grouped[slug]]
        while True:
            selected = await choose(session, entry['name'],
                                    'Doors / ' + entry['name'], members,
                                    positions.get(slug, 0))
            if selected is None:
                break
            positions[slug] = selected
            await manager._launch(members[selected]['game'])


def _game_entry(game, names):
    return dict(name=game['name'], hint=game.get('description') or 'Ready to play',
                group=names.get(game['category'], game['category']), game=game,
                number=game.get('sort_order', 0), value=game['id'])
