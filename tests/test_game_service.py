"""Tests for the Beer Game service layer and JSON API (SQLite in-memory)."""

import json
import uuid

import pytest
from sqlalchemy import text

from app import create_app
from app.core.database import db
from app.modules.beer_game import engine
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
        StartedAt TEXT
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


def _scenario_config(rounds=3):
    return {
        'rounds': rounds,
        'lead_time': 2,
        'base_demand': 4,
        'holding_cost': 0.5,
        'backlog_cost': 1.0,
        'initial_inventory': 12,
        'initial_pipeline': [4, 4],
    }


@pytest.fixture()
def app():
    application = create_app('testing')
    with application.app_context():
        for statement in SCHEMA_SQL:
            db.session.execute(text(statement))

        # Tenant-scoped and global lookup rows.
        db.session.execute(text(
            "INSERT INTO t_GameDefinitions (GameDefID, TenantID, Code) "
            "VALUES ('gd-t1', 1, 'BEER'), ('gd-t2', 2, 'BEER')"
        ))
        db.session.execute(
            text(
                "INSERT INTO t_Scenarios (ScenarioID, TenantID, Code, ConfigJson) "
                "VALUES (:sid, :tid, 'standard', :cfg)"
            ),
            {
                'sid': 'sc-t1',
                'tid': 1,
                'cfg': json.dumps(_scenario_config(3)),
            },
        )
        db.session.execute(
            text(
                "INSERT INTO t_Scenarios (ScenarioID, TenantID, Code, ConfigJson) "
                "VALUES (:sid, :tid, 'standard', :cfg)"
            ),
            {
                'sid': 'sc-t2',
                'tid': 2,
                'cfg': json.dumps(_scenario_config(3)),
            },
        )
        db.session.commit()
    yield application
    with application.app_context():
        db.session.remove()
        db.engine.dispose()


def _create_started_session(tenant_id=1, facilitator_id=10):
    session = game_service.create_session(
        tenant_id, facilitator_id, 'BEER', 'standard', 'Beer Game', 'بازی آبجو'
    )
    team_a = game_service.add_team(
        session['session_id'], 'Team Alpha', '#e74c3c', tenant_id=tenant_id
    )
    team_b = game_service.add_team(
        session['session_id'], 'Team Beta', '#3498db', tenant_id=tenant_id
    )
    started = game_service.start_session(session['session_id'], tenant_id=tenant_id)
    return started, team_a, team_b


def test_create_session_and_teams(app):
    with app.app_context():
        session = game_service.create_session(
            1, 10, 'BEER', 'standard', 'Classic', 'کلاسیک'
        )
        assert session['status'] == 'Draft'
        assert session['current_round'] == 0
        assert session['tenant_id'] == 1
        assert session['game_def_id'] == 'gd-t1'
        assert session['scenario_id'] == 'sc-t1'
        # SessionID is a GUID generated with uuid.uuid4().
        uuid.UUID(session['session_id'])

        team = game_service.add_team(
            session['session_id'], 'Alpha', '#112233', tenant_id=1
        )
        assert team['name'] == 'Alpha'
        assert team['tenant_id'] == 1
        uuid.UUID(team['team_id'])

        member = game_service.add_team_member(
            team['team_id'], 42, 'Retailer', tenant_id=1
        )
        assert member['user_id'] == 42
        assert member['role_in_team'] == 'Retailer'
        # TenantID inherited from the parent team row.
        assert member['tenant_id'] == 1

        # Tenant 2 resolves its own definition/scenario rows.
        session2 = game_service.create_session(
            2, 20, 'BEER', 'standard', 'Classic', 'کلاسیک'
        )
        assert session2['game_def_id'] == 'gd-t2'
        assert session2['scenario_id'] == 'sc-t2'


def test_start_session_creates_round_one_and_initial_states(app):
    with app.app_context():
        session = game_service.create_session(
            1, 10, 'BEER', 'standard', 'Beer Game', 'بازی'
        )
        team = game_service.add_team(
            session['session_id'], 'Alpha', '#e74c3c', tenant_id=1
        )
        started = game_service.start_session(session['session_id'], tenant_id=1)
        assert started['status'] == 'Running'
        assert started['current_round'] == 1
        assert started['started_at'] is not None

        rounds = db.session.execute(
            text(
                "SELECT RoundNo, Status FROM t_Rounds WHERE SessionID = :sid"
            ),
            {'sid': session['session_id']},
        ).fetchall()
        assert len(rounds) == 1
        assert rounds[0][0] == 1

        state_rows = db.session.execute(
            text(
                "SELECT RoundNo, StateJson FROM t_RoundStates "
                "WHERE SessionID = :sid AND TeamID = :tid"
            ),
            {'sid': session['session_id'], 'tid': team['team_id']},
        ).fetchall()
        assert len(state_rows) == 1
        assert state_rows[0][0] == 0
        state = json.loads(state_rows[0][1])
        expected = engine.init_state(_scenario_config(3))
        assert state['scenario']['rounds'] == expected['scenario']['rounds']
        assert set(state['roles']) == set(engine.ROLES)


def test_submit_decision_is_idempotent_per_tenant_and_key(app):
    with app.app_context():
        started, team_a, _ = _create_started_session()
        session_id = started['session_id']

        first = game_service.submit_decision(
            session_id, 1, team_a['team_id'], 'Retailer', 4, 42, 'key-1',
            tenant_id=1,
        )
        replay = game_service.submit_decision(
            session_id, 1, team_a['team_id'], 'Retailer', 9, 42, 'key-1',
            tenant_id=1,
        )
        assert replay['decision_id'] == first['decision_id']
        assert first['payload'] == {'order_qty': 4, 'role': 'Retailer'}
        assert first['payload_json'] is not None
        assert json.loads(first['payload_json']) == {
            'order_qty': 4, 'role': 'Retailer'
        }
        count = db.session.execute(
            text("SELECT COUNT(*) FROM t_Decisions WHERE IdempotencyKey = 'key-1'")
        ).scalar()
        assert count == 1

        # A second key inserts a new decision row.
        second = game_service.submit_decision(
            session_id, 1, team_a['team_id'], 'Wholesaler', 3, 43, 'key-2',
            tenant_id=1,
        )
        assert second['decision_id'] != first['decision_id']
        assert second['order_qty'] == 3

        # The same key in another tenant is independent.
        started2, team_a2, _ = _create_started_session(tenant_id=2, facilitator_id=20)
        other = game_service.submit_decision(
            started2['session_id'], 1, team_a2['team_id'], 'Retailer', 5, 52,
            'key-1', tenant_id=2,
        )
        assert other['decision_id'] != first['decision_id']
        assert other['tenant_id'] == 2
        count = db.session.execute(
            text("SELECT COUNT(*) FROM t_Decisions WHERE IdempotencyKey = 'key-1'")
        ).scalar()
        assert count == 2


def test_compute_round_persists_states_costs_and_scores(app):
    with app.app_context():
        started, team_a, team_b = _create_started_session()
        session_id = started['session_id']

        for team in (team_a, team_b):
            game_service.submit_decision(
                session_id, 1, team['team_id'], 'Retailer', 4, 42, 'r1-ret',
                tenant_id=1,
            )
            game_service.submit_decision(
                session_id, 1, team['team_id'], 'Wholesaler', 4, 42, 'r1-whl',
                tenant_id=1,
            )

        results = game_service.compute_round(session_id, 1, tenant_id=1)
        assert len(results) == 2
        for entry in results:
            assert {'team_id', 'team_name', 'holding_cost', 'backlog_cost',
                    'total_cost', 'service_level'} <= set(entry)
            assert entry['total_cost'] == pytest.approx(
                entry['holding_cost'] + entry['backlog_cost']
            )

        # New states and costs persisted for round 1.
        states = db.session.execute(
            text(
                "SELECT COUNT(*) FROM t_RoundStates "
                "WHERE SessionID = :sid AND RoundNo = 1"
            ),
            {'sid': session_id},
        ).scalar()
        assert states == 2
        costs = db.session.execute(
            text(
                "SELECT COUNT(*) FROM t_RoundCosts "
                "WHERE SessionID = :sid AND RoundNo = 1"
            ),
            {'sid': session_id},
        ).scalar()
        assert costs == 2

        # Cumulative team scores/rank persisted.
        scores = db.session.execute(
            text(
                "SELECT TeamID, TotalCost, ServiceLevel, Rank "
                "FROM t_TeamScores WHERE SessionID = :sid "
                "ORDER BY TotalCost ASC"
            ),
            {'sid': session_id},
        ).fetchall()
        assert len(scores) == 2
        assert [row[3] for row in scores] == [1, 2]
        assert scores[0][1] <= scores[1][1]
        result_by_team = {item['team_id']: item for item in results}
        for team_id, total_cost, service_level, _rank in scores:
            assert total_cost == pytest.approx(
                result_by_team[str(team_id)]['total_cost']
            )
            assert service_level == pytest.approx(
                result_by_team[str(team_id)]['service_level']
            )

        # Session advanced to round 2, and round 2 was opened.
        session_row = db.session.execute(
            text(
                "SELECT Status, CurrentRound FROM t_GameSessions "
                "WHERE SessionID = :sid"
            ),
            {'sid': session_id},
        ).fetchone()
        assert session_row[0] == 'Running'
        assert session_row[1] == 2
        round_two = db.session.execute(
            text(
                "SELECT Status FROM t_Rounds "
                "WHERE SessionID = :sid AND RoundNo = 2"
            ),
            {'sid': session_id},
        ).fetchone()
        assert round_two is not None
        round_one_status = db.session.execute(
            text(
                "SELECT Status FROM t_Rounds "
                "WHERE SessionID = :sid AND RoundNo = 1"
            ),
            {'sid': session_id},
        ).scalar()
        assert round_one_status == 'Completed'


def test_leaderboard_orders_by_total_cost_ascending(app):
    with app.app_context():
        started, team_a, team_b = _create_started_session()
        session_id = started['session_id']
        team_c = game_service.add_team(
            session_id, 'Team Gamma', '#2ecc71', tenant_id=1
        )
        rows = [
            (team_a['team_id'], 300.0, 0.9, 3),
            (team_b['team_id'], 120.0, 0.8, 1),
            (team_c['team_id'], 210.0, 0.95, 2),
        ]
        for team_id, total_cost, service_level, rank in rows:
            db.session.execute(
                text(
                    "INSERT INTO t_TeamScores "
                    "(TeamScoreID, TenantID, SessionID, TeamID, TotalCost, "
                    "ServiceLevel, Rank) VALUES (:id, 1, :sid, :tid, :cost, "
                    ":sl, :rank)"
                ),
                {
                    'id': str(uuid.uuid4()),
                    'sid': session_id,
                    'tid': team_id,
                    'cost': total_cost,
                    'sl': service_level,
                    'rank': rank,
                },
            )
        db.session.commit()

        leaderboard = game_service.get_leaderboard(session_id, tenant_id=1)
        assert [row['team_id'] for row in leaderboard] == [
            team_b['team_id'], team_c['team_id'], team_a['team_id']
        ]
        assert [row['total_cost'] for row in leaderboard] == [120.0, 210.0, 300.0]
        assert [row['team_name'] for row in leaderboard] == [
            'Team Beta', 'Team Gamma', 'Team Alpha'
        ]


def test_tenant_scoping_hides_sessions_from_other_tenants(app):
    with app.app_context():
        started1, team_a1, _ = _create_started_session(
            tenant_id=1, facilitator_id=10
        )
        started2, team_a2, _ = _create_started_session(
            tenant_id=2, facilitator_id=20
        )

        with pytest.raises(LookupError):
            game_service.get_session(started1['session_id'], tenant_id=2)
        with pytest.raises(LookupError):
            game_service.start_session(started1['session_id'], tenant_id=2)
        with pytest.raises(LookupError):
            game_service.compute_round(started1['session_id'], 1, tenant_id=2)
        with pytest.raises(LookupError):
            game_service.get_leaderboard(started1['session_id'], tenant_id=2)
        with pytest.raises(LookupError):
            game_service.submit_decision(
                started1['session_id'], 1, team_a1['team_id'], 'Retailer',
                4, 42, 'cross-tenant', tenant_id=2,
            )

        # Request-context session tenant is used when no explicit scope is given.
        with app.test_request_context('/'):
            from flask import session as flask_session
            flask_session['tenant_id'] = 2
            assert game_service.get_session(started2['session_id'])[
                'session_id'
            ] == started2['session_id']
            with pytest.raises(LookupError):
                game_service.get_session(started1['session_id'])

        # Super Admin scope 0 can read all tenants and still gets correct data.
        assert game_service.get_session(
            started1['session_id'], tenant_id=0
        )['tenant_id'] == 1
        assert game_service.get_session(
            started2['session_id'], tenant_id=0
        )['tenant_id'] == 2
        assert game_service.get_session(
            started2['session_id'], tenant_id=2
        )['teams'][0]['team_id'] == team_a2['team_id']


def test_chart_data_series_shape(app):
    with app.app_context():
        started, team_a, team_b = _create_started_session()
        session_id = started['session_id']
        game_service.compute_round(session_id, 1, tenant_id=1)

        chart = game_service.get_round_chart_data(session_id, tenant_id=1)
        assert chart['rounds'] == [1]
        assert len(chart['labels']) == 1
        assert len(chart['datasets']) == 2
        for dataset in chart['datasets']:
            assert len(dataset['data']) == 1
            assert len(dataset['total_cost']) == 1
            assert dataset['label'] in ('Team Alpha', 'Team Beta')


def test_api_end_to_end(app):
    client = app.test_client()

    # Unauthenticated requests are rejected with JSON 401.
    response = client.get('/api/beer/sessions/does-not-exist')
    assert response.status_code == 401
    assert response.get_json() == {
        'ok': False, 'error': 'authentication_required'
    }

    with client.session_transaction() as flask_session:
        flask_session['user_id'] = 10
        flask_session['tenant_id'] = 1

    response = client.post('/api/beer/sessions', json={
        'game_def_code': 'BEER',
        'scenario_code': 'standard',
        'name_en': 'API Game',
        'name_fa': 'بازی',
        'teams': [
            {'name': 'Alpha', 'color_hex': '#e74c3c'},
            {'name': 'Beta', 'color_hex': '#3498db'},
        ],
    })
    assert response.status_code == 201
    body = response.get_json()
    assert body['ok'] is True
    session_id = body['session_id']
    assert len(body['teams']) == 2
    team_id = body['teams'][0]['team_id']

    response = client.post(f'/api/beer/sessions/{session_id}/start')
    assert response.status_code == 200
    assert response.get_json()['status'] == 'Running'
    assert response.get_json()['current_round'] == 1

    # Idempotency-Key header is required.
    response = client.post(
        f'/api/beer/sessions/{session_id}/rounds/1/decisions',
        json={'team_id': team_id, 'role': 'Retailer', 'order_qty': 4},
    )
    assert response.status_code == 400
    assert response.get_json()['ok'] is False

    response = client.post(
        f'/api/beer/sessions/{session_id}/rounds/1/decisions',
        headers={'Idempotency-Key': 'api-key-1'},
        json={'team_id': team_id, 'role': 'Retailer', 'order_qty': 4},
    )
    assert response.status_code == 200
    decision_id = response.get_json()['decision_id']
    replay = client.post(
        f'/api/beer/sessions/{session_id}/rounds/1/decisions',
        headers={'Idempotency-Key': 'api-key-1'},
        json={'team_id': team_id, 'role': 'Retailer', 'order_qty': 4},
    )
    assert replay.status_code == 200
    assert replay.get_json()['decision_id'] == decision_id

    # A different authenticated user is not the facilitator.
    with client.session_transaction() as flask_session:
        flask_session['user_id'] = 99
    response = client.post(
        f'/api/beer/sessions/{session_id}/rounds/1/compute'
    )
    assert response.status_code == 403
    assert response.get_json() == {'ok': False, 'error': 'facilitator_only'}

    with client.session_transaction() as flask_session:
        flask_session['user_id'] = 10
    response = client.post(
        f'/api/beer/sessions/{session_id}/rounds/1/compute'
    )
    assert response.status_code == 200
    compute_body = response.get_json()
    assert compute_body['ok'] is True
    assert len(compute_body['costs']) == 2
    assert compute_body['current_round'] == 2

    response = client.get(f'/api/beer/sessions/{session_id}/leaderboard')
    assert response.status_code == 200
    leaderboard = response.get_json()['leaderboard']
    costs = [row['total_cost'] for row in leaderboard]
    assert costs == sorted(costs)

    response = client.get(f'/api/beer/sessions/{session_id}/chart-data')
    assert response.status_code == 200
    chart = response.get_json()
    assert chart['ok'] is True
    assert chart['rounds'] == [1]
    assert len(chart['datasets']) == 2

    response = client.get(f'/api/beer/sessions/{session_id}')
    assert response.status_code == 200
    assert response.get_json()['session_id'] == session_id
