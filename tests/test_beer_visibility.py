"""Server-side role/team visibility and facilitator controls tests."""

import json

import pytest
from sqlalchemy import text

from app import create_app
from app.core.database import db
from app.services import game_service


SCHEMA_SQL = [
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
        'rounds': 4,
        'orderLeadTime': 2,
        'shipLeadTime': 2,
        'base_demand': 4,
        'holding_cost': 0.5,
        'backlog_cost': 1.0,
        'initial_inventory': 12,
        'initial_pipeline': [4, 4],
    }
    config.update(overrides)
    return config


@pytest.fixture()
def app():
    application = create_app('testing')
    with application.app_context():
        for statement in SCHEMA_SQL:
            db.session.execute(text(statement))
        db.session.execute(text(
            "INSERT INTO t_GameDefinitions (GameDefID, TenantID, Code) "
            "VALUES ('gd-t1', 1, 'BEER')"
        ))
        db.session.execute(
            text(
                "INSERT INTO t_Scenarios (ScenarioID, TenantID, Code, ConfigJson) "
                "VALUES (:sid, 1, 'standard', :cfg)"
            ),
            {'sid': 'sc-t1', 'cfg': json.dumps(_scenario_config())},
        )
        db.session.execute(
            text(
                "INSERT INTO t_Scenarios (ScenarioID, TenantID, Code, ConfigJson) "
                "VALUES (:sid, 1, 'strict', :cfg)"
            ),
            {
                'sid': 'sc-strict',
                'cfg': json.dumps(_scenario_config(requireAllTeams=True)),
            },
        )
        db.session.commit()
    yield application
    with application.app_context():
        db.session.remove()
        db.engine.dispose()


def _setup_game(scenario_code='standard', with_members=True):
    game = game_service.create_session(
        1, 10, 'BEER', scenario_code, 'Visibility Game', 'بازی'
    )
    session_id = game['session_id']
    alpha = game_service.add_team(
        session_id, 'Alpha', '#e74c3c', tenant_id=1
    )
    beta = game_service.add_team(
        session_id, 'Beta', '#3498db', tenant_id=1
    )
    if with_members:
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


def _submit_round_one(session_id, alpha, beta):
    orders = {
        alpha['team_id']: {
            'Retailer': 7,
            'Wholesaler': 4,
            'Distributor': 4,
            'Factory': 4,
        },
        beta['team_id']: {
            'Retailer': 3,
            'Wholesaler': 3,
            'Distributor': 3,
            'Factory': 3,
        },
    }
    for team_id, role_orders in orders.items():
        for role, qty in role_orders.items():
            game_service.submit_decision(
                session_id,
                1,
                team_id,
                role,
                qty,
                20,
                f'r1-{team_id}-{role}',
                tenant_id=1,
            )


def _login_as(client, user_id, tenant_id=1):
    with client.session_transaction() as flask_session:
        flask_session['user_id'] = user_id
        flask_session['tenant_id'] = tenant_id


def test_participant_api_hides_other_roles_and_other_teams(app):
    with app.app_context():
        session_id, alpha, beta = _setup_game()
        _submit_round_one(session_id, alpha, beta)
        game_service.compute_round(session_id, 1, tenant_id=1)

    client = app.test_client()
    _login_as(client, 20)  # Alpha Retailer

    session_resp = client.get(f'/api/beer/sessions/{session_id}')
    assert session_resp.status_code == 200
    session_body = session_resp.get_json()
    assert [team['team_id'] for team in session_body['teams']] == [
        alpha['team_id']
    ]
    assert session_body['participant']['role_in_team'] == 'Retailer'

    leaderboard_resp = client.get(
        f'/api/beer/sessions/{session_id}/leaderboard'
    )
    assert leaderboard_resp.status_code == 200
    leaderboard = leaderboard_resp.get_json()['leaderboard']
    assert [row['team_id'] for row in leaderboard] == [alpha['team_id']]
    assert 'Beta' not in json.dumps(leaderboard_resp.get_json())

    chart_resp = client.get(f'/api/beer/sessions/{session_id}/chart-data')
    assert chart_resp.status_code == 200
    chart = chart_resp.get_json()
    assert [dataset['team_id'] for dataset in chart['datasets']] == [
        alpha['team_id']
    ]
    assert list(chart['order_demand'].keys()) == [alpha['team_id']]
    order_demand = chart['order_demand'][alpha['team_id']]
    assert list(order_demand['orders_by_role'].keys()) == ['Retailer']
    assert 'Wholesaler' not in order_demand['orders_by_role']
    assert order_demand['orders_by_role']['Retailer'] == [7.0]
    assert list(chart['bullwhip']['teams'].keys()) == [alpha['team_id']]
    assert list(chart['bullwhip']['teams'][alpha['team_id']]['ratios'].keys()) == [
        'Retailer'
    ]
    assert beta['team_id'] not in chart_resp.get_data(as_text=True)

    # A participant cannot submit for another role or another team.
    role_resp = client.post(
        f'/api/beer/sessions/{session_id}/rounds/2/decisions',
        headers={'Idempotency-Key': 'role-mismatch'},
        json={
            'team_id': alpha['team_id'],
            'role': 'Wholesaler',
            'order_qty': 4,
        },
    )
    assert role_resp.status_code == 403
    assert role_resp.get_json()['error'] == 'role_mismatch'

    team_resp = client.post(
        f'/api/beer/sessions/{session_id}/rounds/2/decisions',
        headers={'Idempotency-Key': 'team-mismatch'},
        json={
            'team_id': beta['team_id'],
            'role': 'Retailer',
            'order_qty': 4,
        },
    )
    assert team_resp.status_code == 403
    assert team_resp.get_json()['error'] == 'team_mismatch'


def test_facilitator_api_returns_all_roles_and_teams(app):
    with app.app_context():
        session_id, alpha, beta = _setup_game()
        _submit_round_one(session_id, alpha, beta)
        game_service.compute_round(session_id, 1, tenant_id=1)

    client = app.test_client()
    _login_as(client, 10)  # facilitator

    session_body = client.get(
        f'/api/beer/sessions/{session_id}'
    ).get_json()
    assert len(session_body['teams']) == 2

    leaderboard = client.get(
        f'/api/beer/sessions/{session_id}/leaderboard'
    ).get_json()['leaderboard']
    assert {row['team_id'] for row in leaderboard} == {
        alpha['team_id'], beta['team_id']
    }

    chart = client.get(
        f'/api/beer/sessions/{session_id}/chart-data'
    ).get_json()
    assert len(chart['datasets']) == 2
    assert set(chart['bullwhip']['roles']) == {
        'Retailer', 'Wholesaler', 'Distributor', 'Factory'
    }
    for dataset in chart['datasets']:
        assert set(dataset['orders_by_role'].keys()) == {
            'Retailer', 'Wholesaler', 'Distributor', 'Factory'
        }
        assert len(dataset['bullwhip_ratio']) == 4


def test_facilitator_controls_pause_resume_shock_and_gating(app):
    with app.app_context():
        session_id, alpha, beta = _setup_game(scenario_code='strict')
        game_service.submit_decision(
            session_id, 1, alpha['team_id'], 'Retailer', 4, 20,
            'strict-r1-ret', tenant_id=1,
        )

    client = app.test_client()
    _login_as(client, 10)

    # Gating blocks compute when staffed teams have missing decisions.
    blocked = client.post(f'/api/beer/sessions/{session_id}/compute-round', json={})
    assert blocked.status_code == 409
    assert blocked.get_json()['error'] == 'not_all_teams_submitted'

    # force=true overrides the gate.
    forced = client.post(
        f'/api/beer/sessions/{session_id}/compute-round',
        json={'force': True},
    )
    assert forced.status_code == 200
    assert forced.get_json()['current_round'] == 2

    paused = client.post(f'/api/beer/sessions/{session_id}/pause')
    assert paused.status_code == 200
    assert paused.get_json()['status'] == 'Paused'
    paused_compute = client.post(
        f'/api/beer/sessions/{session_id}/compute-round',
        json={'force': True},
    )
    assert paused_compute.status_code == 400
    assert paused_compute.get_json()['error'] == 'session_paused'

    resumed = client.post(f'/api/beer/sessions/{session_id}/resume')
    assert resumed.status_code == 200
    assert resumed.get_json()['status'] == 'Running'

    shock = client.post(
        f'/api/beer/sessions/{session_id}/shock',
        json={'round': 2, 'units': 8},
    )
    assert shock.status_code == 200
    assert shock.get_json()['shock']['round'] == 2
    assert shock.get_json()['shock']['units'] == 8

    # Shock applies to the next computed round demand (4 -> 8 at round 2).
    after_shock = client.post(
        f'/api/beer/sessions/{session_id}/compute-round',
        json={'force': True},
    )
    assert after_shock.status_code == 200
    costs_by_round = after_shock.get_json()['costs']
    assert costs_by_round[0]['customer_demand'] == pytest.approx(8)
