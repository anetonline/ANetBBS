"""Exercise the shared Echomail index used by the menu and homepage."""

from anetbbs.config import TestingConfig
from anetbbs.models import db, EchoArea, EchomailMessage, EchomailNetwork, User
from anetbbs.web_app import create_app


def test_index_lists_readable_areas_with_polling_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv('FLASK_ENV', 'testing')
    monkeypatch.setattr(TestingConfig, 'SQLALCHEMY_DATABASE_URI',
                        f'sqlite:///{tmp_path / "echo-index.sqlite3"}')
    app = create_app('testing')

    with app.app_context():
        member = User(username='EchoMember', email='echo@example.test',
                      password_hash='unused', access_level=10, is_admin=False)
        db.session.add(member)
        area_settings = dict(tag='TEST', name='Test Messages', is_active=True,
                             is_subscribed=True, min_access_level=10,
                             is_sysop_only=False)
        cases = (
            ('Manual Network', False, {}),
            ('Scheduled Network', True, {}),
            ('SysOp Network', False, {'is_sysop_only': True}),
            ('High Level Network', False, {'min_access_level': 20}),
            ('Disabled Area Network', False, {'is_active': False}),
            ('Unsubscribed Network', False, {'is_subscribed': False}),
        )
        network_ids = {}
        for name, network_active, overrides in cases:
            network = EchomailNetwork(name=name, network_type='binkp',
                                      is_active=network_active)
            db.session.add(network)
            db.session.flush()
            network_ids[name] = network.id
            area = EchoArea(network_id=network.id,
                            **(area_settings | overrides))
            db.session.add(area)
            db.session.flush()
            if name == 'Manual Network':
                db.session.add(EchomailMessage(
                    area_id=area.id, network_id=network.id, msg_id='pilot-message',
                    from_name='Remote SysOp', to_name='All', subject='Hello',
                    body='Hello from the hub.', direction='inbound'))
        db.session.commit()
        member_id = member.id

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(member_id)
        session['_fresh'] = True

    response = client.get('/echomail/')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    for name in ('Manual Network', 'Scheduled Network'):
        assert name in html
        assert f'/echomail/network/{network_ids[name]}"' in html
    assert '1 unread' in html
    for name, _, _ in cases[2:]:
        assert name not in html
        assert f'/echomail/network/{network_ids[name]}"' not in html

    manual_network_id = network_ids['Manual Network']
    area_response = client.get(f'/echomail/network/{manual_network_id}')
    assert area_response.status_code == 200
    assert 'Test Messages' in area_response.get_data(as_text=True)
    with app.app_context():
        assert not db.session.get(EchomailNetwork, manual_network_id).is_active
