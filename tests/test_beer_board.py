"""Tests for the Beer Game physical board data and endpoints."""

import json

import pytest
from sqlalchemy import text

from app import create_app
from app.core.context_processors import clear_tenant_cache
from app.core.database import db
from app.core.translation import clear_translation_cache
from app.services import game_service

ROLES = ('Retailer', 'Wholesaler', 'Distributor', 'Factory')


SCHEMA_SQL = [
    """
    CREATE TABLE t_Tenants (
        TenantID INTEGER PRIMARY KEY,
        CompanyName TEXT,
        LogoURL TEXT,
        PrimaryColor TEXT,
        IsActive INTEGER,
        CompanyNameLocal TEXT,
        WebsiteURL TEXT
    )
    """,
    """
    CREATE TABLE t_TenantModules (
        TenantID INTEGER,
        ModuleCode TEXT,
        IsEnabled INTEGER
    )
    """,
    """
    CREATE TABLE t_Translations (
        Language TEXT,
        translation_key TEXT,
        Value TEXT
    )
    """,
    """
    CREATE TABLE t_GameDefinitions (
        GameDefID TEXT PRIMARY KEY,
        TenantID INTEGER,
        Code TEXT
    )
    """,
    """
    CREATE TABLE t_Scenarios (
        ScenarioID TEXT PRIMARY KEY,
        TenantID INTEGER,
        Code TEXT,
        ConfigJson TEXT
    )
    """,
    """
    CREATE TABLE t_GameSessions (
        SessionID TEXT PRIMARY KEY,
        TenantID INTEGER NOT NULL,
        FacilitatorID INTEGER,
        GameDefID TEXT,
        ScenarioID TEXT,
        NameEN TEXT,
        NameFA TEXT,
        Status TEXT,
        CurrentRound INTEGER DEFAULT 0,
        StartedAt TEXT,
        ConfigJson TEXT
    )
    """,
    """
    CREATE TABLE t_Teams (
        TeamID TEXT PRIMARY KEY,
        SessionID TEXT,
        TenantID INTEGER,
        Name TEXT,
        ColorHex TEXT
    )
    """,
    """
    CREATE TABLE t_TeamMembers (
        TeamMemberID TEXT PRIMARY KEY,
        TeamID TEXT,
        TenantID INTEGER,
        UserID INTEGER,
        RoleInTeam TEXT
    )
    """,
    """
    CREATE TABLE t_Rounds (
        RoundID TEXT PRIMARY KEY,
        SessionID TEXT,
        TenantID INTEGER,
        RoundNo INTEGER,
        Status TEXT
    )
    """,
    """
    CREATE TABLE t_RoundStates (
        StateID TEXT PRIMARY KEY,
        TenantID INTEGER,
        SessionID TEXT,
        TeamID TEXT,
        RoundNo INTEGER,
        StateJson TEXT
    )
    """,
    """
    CREATE TABLE t_RoundCosts (
        RoundCostID TEXT PRIMARY KEY,
        TenantID INTEGER,
        SessionID TEXT,
        TeamID TEXT,
        RoundNo INTEGER,
        HoldingCost REAL,
        BacklogCost REAL,
        TotalCost REAL,
        ServiceLevel REAL,
        CostJson TEXT
    )
    """,
    """
    CREATE TABLE t_TeamScores (
        TeamScoreID TEXT PRIMARY KEY,
        TenantID INTEGER,
        SessionID TEXT,
        TeamID TEXT,
        TotalCost REAL,
        ServiceLevel REAL,
        Rank INTEGER
    )
    """,
    """
    CREATE TABLE t_Decisions (
        DecisionID TEXT PRIMARY KEY,
        TenantID INTEGER,
        SessionID TEXT,
        RoundNo INTEGER,
        TeamID TEXT,
        MemberID INTEGER,
        IdempotencyKey TEXT,
        PayloadJson TEXT
    )
    """,
]


def _scenario_config(**overrides):
    config = {
        'rounds': 8,
        'orderLeadTime': 2,
        'shipLeadTime': 2,
        'base_demand': 4,
        'holding_cost': 0.5,
        'backlog_cost': 1.0,
        'initial_inventory': 12,
        'initial_pipeline': [0, 0],
        'requireAllTeams': True,
    }
    config.update(overrides)
    return config


@pytest.fixture()
def app():
    clear_translation_cache()
    clear_tenant_cache()
    application = create_app('testing')
    with application.app_context():
        for statement in SCHEMA_SQL:
            db.session.execute(text(statement))
        db.session.execute(text(
            "INSERT INTO t_Tenants "
            "(TenantID, CompanyName, LogoURL, PrimaryColor, IsActive, "
            "CompanyNameLocal, WebsiteURL) "
            "VALUES (1, 'Demo Co', NULL, '#2c3e50', 1, 'شرکت نمونه', NULL)"
        ))
        db.session.execute(text(
            "INSERT INTO t_TenantModules (TenantID, ModuleCode, IsEnabled) "
            "VALUES (1, 'supply_chain', 1)"
        ))
        db.session.execute(text(
            "INSERT INTO t_GameDefinitions (GameDefID, TenantID, Code) "
            "VALUES ('gd-t1', 1, 'BEER')"
        ))
        db.session.execute(
            text(
                "INSERT INTO t_Scenarios (ScenarioID, TenantID, Code, ConfigJson) "
                "VALUES (:sid, 1, 'classic', :cfg)"
            ),
            {'sid': 'sc-classic', 'cfg': json.dumps(_scenario_config())},
        )
        db.session.execute(
            text(
                "INSERT INTO t_Scenarios (ScenarioID, TenantID, Code, ConfigJson) "
                "VALUES (:sid, 1, 'open', :cfg)"
            ),
            {
                'sid': 'sc-open',
                'cfg': json.dumps(_scenario_config(requireAllTeams=False)),
            },
        )
        db.session.commit()
    yield application
    with application.app_context():
        db.session.remove()
        db.engine.dispose()
    clear_translation_cache()
    clear_tenant_cache()


def _setup_game(scenario_code='classic'):
    game = game_service.create_session(
        1, 10, 'BEER', scenario_code, 'Board Game', 'بازی تخته'
    )
    session_id = game['session_id']
    alpha = game_service.add_team(
        session_id, 'Alpha', '#e74c3c', tenant_id=1
    )
    beta = game_service.add_team(
        session_id, 'Beta', '#3498db', tenant_id=1
    )
    members = [
        (alpha, 20, 'Retailer'),
        (alpha, 21, 'Wholesaler'),
        (alpha, 22, 'Distributor'),
        (alpha, 23, 'Factory'),
        (beta, 30, 'Retailer'),
        (beta, 31, 'Wholesaler'),
        (beta, 32, 'Distributor'),
        (beta, 33, 'Factory'),
    ]
    for team, user_id, role in members:
        game_service.add_team_member(
            team['team_id'], user_id, role, tenant_id=1
        )
    game_service.start_session(session_id, tenant_id=1)
    return session_id, alpha, beta


def _submit_round(
    session_id,
    teams,
    round_no,
    alpha_orders=None,
    beta_orders=None,
):
    alpha_orders = alpha_orders or {}
    beta_orders = beta_orders or {}
    for team, orders in ((teams[0], alpha_orders), (teams[1], beta_orders)):
        for role in ROLES:
            game_service.submit_decision(
                session_id,
                round_no,
                team['team_id'],
                role,
                orders.get(role, 0),
                20,
                f'r{round_no}-{team["team_id"]}-{role}',
                tenant_id=1,
            )


def _login_as(client, user_id, tenant_id=1, lang='en'):
    with client.session_transaction() as flask_session:
        flask_session['user_id'] = user_id
        flask_session['tenant_id'] = tenant_id
        flask_session['lang'] = lang


def _find_gap(board, left, right):
    for team in board['teams']:
        for gap in team['pipes']:
            if gap.get('left') == left and gap.get('right') == right:
                return gap
    raise AssertionError(f'gap {left}-{right} not found')


def _find_role(board, team_index, role):
    return board['teams'][team_index]['roles'][role]


def test_participant_board_hides_other_roles_and_teams(app):
    with app.app_context():
        session_id, alpha, beta = _setup_game()
        _submit_round(
            session_id,
            (alpha, beta),
            1,
            alpha_orders={'Retailer': 7, 'Wholesaler': 4,
                          'Distributor': 4, 'Factory': 4},
            beta_orders={'Retailer': 3, 'Wholesaler': 3,
                         'Distributor': 3, 'Factory': 3},
        )
        game_service.compute_round(session_id, 1, tenant_id=1)

    client = app.test_client()
    _login_as(client, 20)  # Alpha Retailer

    response = client.get(
        f'/api/beer/sessions/{session_id}/board?role=Retailer'
    )
    assert response.status_code == 200
    body = response.get_json()
    board = body['board']
    assert board['viewer_role'] == 'Retailer'
    assert [team['team_id'] for team in board['teams']] == [
        alpha['team_id']
    ]
    assert 'Beta' not in response.get_data(as_text=True)

    roles = board['teams'][0]['roles']
    assert roles['Retailer']['is_own'] is True
    assert roles['Retailer']['hidden'] is False
    assert roles['Retailer']['inventory'] == 8
    assert roles['Retailer']['inventory_known'] is True
    assert roles['Retailer']['cumulative_cost'] is not None

    for role in ('Wholesaler', 'Distributor', 'Factory'):
        hidden = roles[role]
        assert hidden['is_own'] is False
        assert hidden['hidden'] is True
        assert hidden['inventory_known'] is False
        assert hidden['inventory'] is None
        assert hidden['backlog'] is None
        assert hidden['last_order'] is None
        assert hidden['order'] is None
        assert hidden['cumulative_cost'] is None
        assert hidden['in_transit_to_next']['total'] is None
        assert hidden['in_transit_from_prev']['total'] is None

    # Only pipes adjacent to the caller's role expose quantities.
    gaps = {(
        gap['left'], gap['right']
    ): gap for gap in board['teams'][0]['pipes']}
    adjacent = gaps[('Retailer', 'Wholesaler')]
    assert adjacent['visible'] is True
    assert adjacent['orders']['total'] == 7
    assert adjacent['shipments']['total'] is not None
    for key in (('Wholesaler', 'Distributor'),
                ('Distributor', 'Factory')):
        assert gaps[key]['visible'] is False
        assert gaps[key]['orders']['total'] is None
        assert gaps[key]['shipments']['total'] is None

    # History is the caller's own role only and capped at five rounds.
    assert len(board['teams'][0]['history']) == 1
    assert board['teams'][0]['my_cumulative_cost'] == pytest.approx(
        roles['Retailer']['cumulative_cost']
    )

    # Role/team mismatches, non-members and missing sessions are rejected.
    role_resp = client.get(
        f'/api/beer/sessions/{session_id}/board?role=Wholesaler'
    )
    assert role_resp.status_code == 403
    assert role_resp.get_json()['error'] == 'role_mismatch'

    team_resp = client.get(
        f'/api/beer/sessions/{session_id}/board'
        f'?role=Retailer&team_id={beta["team_id"]}'
    )
    assert team_resp.status_code == 403
    assert team_resp.get_json()['error'] == 'team_mismatch'

    facilitator_board = client.get(
        f'/api/beer/sessions/{session_id}/board/facilitator'
    )
    assert facilitator_board.status_code == 403
    assert facilitator_board.get_json()['error'] == 'facilitator_only'

    outsider = app.test_client()
    _login_as(outsider, 99)
    outsider_resp = outsider.get(
        f'/api/beer/sessions/{session_id}/board?role=Retailer'
    )
    assert outsider_resp.status_code == 403

    missing = outsider.get(
        '/api/beer/sessions/does-not-exist/board?role=Retailer'
    )
    assert missing.status_code == 404


def test_facilitator_board_returns_all_roles_and_teams(app):
    with app.app_context():
        session_id, alpha, beta = _setup_game()
        _submit_round(
            session_id,
            (alpha, beta),
            1,
            alpha_orders={'Retailer': 7, 'Wholesaler': 4,
                          'Distributor': 4, 'Factory': 4},
            beta_orders={'Retailer': 3, 'Wholesaler': 3,
                         'Distributor': 3, 'Factory': 3},
        )
        game_service.compute_round(session_id, 1, tenant_id=1)

    client = app.test_client()
    _login_as(client, 10)  # facilitator

    response = client.get(
        f'/api/beer/sessions/{session_id}/board/facilitator'
    )
    assert response.status_code == 200
    board = response.get_json()['board']
    assert {team['team_id'] for team in board['teams']} == {
        alpha['team_id'], beta['team_id']
    }
    assert board['participant'] is False
    assert board['require_all_teams'] is True
    assert board['readiness']['require_all_teams'] is True

    for team in board['teams']:
        assert set(team['roles'].keys()) == set(ROLES)
        for role in ROLES:
            role_data = team['roles'][role]
            assert role_data['is_own'] is False
            assert role_data['hidden'] is False
            assert role_data['inventory_known'] is True
            assert role_data['inventory'] is not None
            assert role_data['backlog'] is not None
            assert role_data['in_transit_to_next']['visible'] is True
            assert role_data['in_transit_from_prev']['visible'] is True

    alpha_board = next(
        team for team in board['teams']
        if team['team_id'] == alpha['team_id']
    )
    # Retailer shipped 4 of 12 opening units; Wholesaler saw no demand yet.
    assert alpha_board['roles']['Retailer']['inventory'] == 8
    assert alpha_board['roles']['Wholesaler']['inventory'] == 12

    gap = _find_gap(board, 'Retailer', 'Wholesaler')
    assert gap['visible'] is True
    assert gap['orders']['total'] == 7
    assert gap['orders']['arrivals'] == [
        {'rounds': 1, 'qty': 0},
        {'rounds': 2, 'qty': 7},
    ]

    participant = app.test_client()
    _login_as(participant, 20)
    denied = participant.get(
        f'/api/beer/sessions/{session_id}/board/facilitator'
    )
    assert denied.status_code == 403


def test_transit_matches_lead_time_logic(app):
    with app.app_context():
        session_id, alpha, beta = _setup_game()
        teams = (alpha, beta)
        _submit_round(
            session_id,
            teams,
            1,
            alpha_orders={'Retailer': 7},
        )
        game_service.compute_round(session_id, 1, tenant_id=1)

    client = app.test_client()
    _login_as(client, 10)

    def board():
        resp = client.get(
            f'/api/beer/sessions/{session_id}/board/facilitator'
        )
        assert resp.status_code == 200
        return resp.get_json()['board']

    # Round N=1 order: visible at N+1 with two rounds of order delay left.
    after_one = board()
    assert after_one['current_round'] == 2
    assert after_one['last_computed_round'] == 1
    gap_one = _find_gap(after_one, 'Retailer', 'Wholesaler')
    assert gap_one['orders']['total'] == 7
    assert gap_one['orders']['eta_rounds'] == 2
    retailer_one = _find_role(after_one, 0, 'Retailer')
    assert retailer_one['in_transit_to_next']['total'] == 7

    # Still visible at N+2, now one round of delay left.
    with app.app_context():
        _submit_round(session_id, teams, 2)
        game_service.compute_round(session_id, 2, tenant_id=1)
    after_two = board()
    assert after_two['current_round'] == 3
    gap_two = _find_gap(after_two, 'Retailer', 'Wholesaler')
    assert gap_two['orders']['total'] == 7
    assert gap_two['orders']['eta_rounds'] == 1
    assert gap_two['orders']['arrivals'] == [
        {'rounds': 1, 'qty': 7},
        {'rounds': 2, 'qty': 0},
    ]

    # At N+3 the order has left the order pipeline and becomes demand.
    with app.app_context():
        _submit_round(session_id, teams, 3)
        game_service.compute_round(session_id, 3, tenant_id=1)
    after_three = board()
    assert after_three['current_round'] == 4
    gap_three = _find_gap(after_three, 'Retailer', 'Wholesaler')
    assert gap_three['orders']['total'] == 0
    # Wholesaler shipped the 7 units in round 3; shipment delay = 2.
    assert gap_three['shipments']['total'] == 7
    assert gap_three['shipments']['eta_rounds'] == 2
    retailer_three = _find_role(after_three, 0, 'Retailer')
    assert retailer_three['in_transit_from_prev']['total'] == 7

    with app.app_context():
        _submit_round(session_id, teams, 4)
        game_service.compute_round(session_id, 4, tenant_id=1)
    after_four = board()
    gap_four = _find_gap(after_four, 'Retailer', 'Wholesaler')
    assert gap_four['shipments']['total'] == 7
    assert gap_four['shipments']['eta_rounds'] == 1

    with app.app_context():
        _submit_round(session_id, teams, 5)
        game_service.compute_round(session_id, 5, tenant_id=1)
    after_five = board()
    gap_five = _find_gap(after_five, 'Retailer', 'Wholesaler')
    assert gap_five['shipments']['total'] == 0


def test_board_views_render_and_compute_gating(app):
    with app.app_context():
        session_id, alpha, beta = _setup_game()
        open_session_id, open_alpha, open_beta = _setup_game('open')

    facilitator = app.test_client()
    _login_as(facilitator, 10, lang='fa')

    dashboard = facilitator.get(f'/beer/sessions/{session_id}')
    assert dashboard.status_code == 200
    html = dashboard.get_data(as_text=True)
    assert 'dir="rtl"' in html
    assert 'id="facilitator-control-bar"' in html
    assert 'id="facilitator-board"' in html
    assert 'id="chart-inventory-backlog"' in html
    assert 'id="chart-cumulative"' in html
    assert 'id="chart-variance"' in html
    assert 'id="bullwhip-team"' in html
    assert 'vendor/chartjs/chart.umd.min.js' in html
    assert 'https://' not in html
    assert 'jquery' not in html.lower()
    assert "credentials: 'same-origin'" in html
    compute_tag = html.split('id="btn-compute-round"', 1)[1][:160]
    assert 'disabled' in compute_tag

    open_dashboard = facilitator.get(f'/beer/sessions/{open_session_id}')
    assert open_dashboard.status_code == 200
    open_html = open_dashboard.get_data(as_text=True)
    open_compute_tag = open_html.split(
        'id="btn-compute-round"', 1
    )[1][:160]
    assert 'disabled' not in open_compute_tag

    with app.app_context():
        _submit_round(
            session_id,
            (alpha, beta),
            1,
            alpha_orders={'Retailer': 7},
        )
    ready_dashboard = facilitator.get(f'/beer/sessions/{session_id}')
    ready_html = ready_dashboard.get_data(as_text=True)
    ready_compute_tag = ready_html.split(
        'id="btn-compute-round"', 1
    )[1][:160]
    assert 'disabled' not in ready_compute_tag

    participant = app.test_client()
    _login_as(participant, 20, lang='fa')
    play = participant.get(f'/beer/sessions/{session_id}/play')
    assert play.status_code == 200
    play_html = play.get_data(as_text=True)
    assert 'dir="rtl"' in play_html
    assert 'id="participant-board"' in play_html
    assert 'id="play-history-table"' in play_html
    assert 'id="order-qty"' in play_html
    assert 'beer-arrow-rtl' in play_html
    assert 'https://' not in play_html
    assert "credentials: 'same-origin'" in play_html
