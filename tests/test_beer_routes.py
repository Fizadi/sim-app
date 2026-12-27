"""Tests for the Beer Game facilitator/participant HTML routes."""

import json

import pytest
from sqlalchemy import text

from app import create_app
from app.core.context_processors import clear_tenant_cache
from app.core.database import db
from app.core.translation import clear_translation_cache
from app.services import game_service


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
        NameEN TEXT,
        NameFA TEXT,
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
        db.session.execute(
            text(
                "INSERT INTO t_Translations "
                "(Language, translation_key, Value) "
                "VALUES ('fa', 'sim.beer.actions.add_team', 'افزودن تیم')"
            )
        )
        db.session.execute(text(
            "INSERT INTO t_GameDefinitions (GameDefID, TenantID, Code) "
            "VALUES ('gd-t1', 1, 'BEER')"
        ))
        db.session.execute(
            text(
                "INSERT INTO t_Scenarios "
                "(ScenarioID, TenantID, Code, NameEN, NameFA, ConfigJson) "
                "VALUES (:sid, 1, 'standard', 'Standard', 'استاندارد', :cfg)"
            ),
            {'sid': 'sc-t1', 'cfg': json.dumps(_scenario_config(3))},
        )
        db.session.commit()
    yield application
    with application.app_context():
        db.session.remove()
        db.engine.dispose()
    clear_translation_cache()
    clear_tenant_cache()


@pytest.fixture()
def game(app):
    with app.app_context():
        session = game_service.create_session(
            1, 10, 'BEER', 'standard', 'Classic Beer Game', 'بازی کلاسیک'
        )
        team_a = game_service.add_team(
            session['session_id'], 'Team Alpha', '#e74c3c', tenant_id=1
        )
        team_b = game_service.add_team(
            session['session_id'], 'Team Beta', '#3498db', tenant_id=1
        )
        game_service.add_team_member(
            team_a['team_id'], 20, 'Retailer', tenant_id=1
        )
        game_service.add_team_member(
            team_b['team_id'], 21, 'Wholesaler', tenant_id=1
        )
        game_service.start_session(session['session_id'], tenant_id=1)
        game_service.submit_decision(
            session['session_id'], 1, team_a['team_id'], 'Retailer',
            4, 20, 'route-key-1', tenant_id=1,
        )
        game_service.compute_round(session['session_id'], 1, tenant_id=1)
        return {
            'session_id': session['session_id'],
            'team_a_id': team_a['team_id'],
            'team_b_id': team_b['team_id'],
        }


def _login(client, user_id, tenant_id=1, lang='fa'):
    with client.session_transaction() as flask_session:
        flask_session['user_id'] = user_id
        flask_session['tenant_id'] = tenant_id
        flask_session['lang'] = lang


def test_sessions_list_returns_200_for_facilitator(app, game):
    client = app.test_client()
    _login(client, 10, tenant_id=1, lang='fa')
    response = client.get('/beer/')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'dir="rtl"' in html
    assert 'vendor/bootstrap/bootstrap.rtl.min.css' in html
    assert 'vendor/chartjs' not in html
    assert 'https://' not in html
    assert 'http://' not in html
    assert 'Classic Beer Game' in html or 'بازی کلاسیک' in html
    assert game['session_id'] in html


def test_session_new_form_returns_200(app, game):
    client = app.test_client()
    _login(client, 10)
    response = client.get('/beer/sessions/new')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'name="scenario_code"' in html
    assert 'standard' in html
    assert 'name="teams_count"' in html
    assert 'min="1"' in html
    assert 'max="5"' in html


def test_facilitator_dashboard_returns_200(app, game):
    client = app.test_client()
    _login(client, 10, tenant_id=1, lang='en')
    response = client.get(f"/beer/sessions/{game['session_id']}")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'dir="ltr"' in html
    assert 'id="leaderboard-table"' in html
    assert 'id="chart-round-cost"' in html
    assert 'id="chart-cumulative"' in html
    assert 'id="chart-order-demand"' in html
    assert 'id="bullwhip-team"' in html
    assert 'id="btn-start-session"' in html
    assert 'id="btn-compute-round"' in html
    assert 'id="addTeamModal"' in html
    assert 'new bootstrap.Modal' in html
    assert 'jquery' not in html.lower()
    assert 'vendor/chartjs/chart.umd.min.js' in html
    assert "credentials: 'same-origin'" in html
    assert 'Team Alpha' in html


def test_dashboard_allows_super_admin(app, game):
    client = app.test_client()
    _login(client, 999, tenant_id=0, lang='en')
    response = client.get(f"/beer/sessions/{game['session_id']}")
    assert response.status_code == 200


def test_unauthenticated_requests_redirect_to_login(app, game):
    client = app.test_client()
    for path in (
        '/beer/',
        '/beer/sessions/new',
        f"/beer/sessions/{game['session_id']}",
        f"/beer/sessions/{game['session_id']}/play",
    ):
        response = client.get(path)
        assert response.status_code == 302
        assert '/auth/login' in response.headers['Location']


def test_participant_cannot_access_facilitator_dashboard(app, game):
    client = app.test_client()
    _login(client, 20, tenant_id=1)
    response = client.get(f"/beer/sessions/{game['session_id']}")
    assert response.status_code == 403

    # The facilitator list only includes sessions they facilitate.
    list_response = client.get('/beer/')
    assert list_response.status_code == 200
    assert game['session_id'] not in list_response.get_data(as_text=True)


def test_participant_can_access_own_play_view(app, game):
    client = app.test_client()
    _login(client, 20, tenant_id=1, lang='en')
    response = client.get(f"/beer/sessions/{game['session_id']}/play")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'Team Alpha' in html
    assert 'id="order-qty"' in html
    assert 'id="play-history-table"' in html
    assert 'leaderboard' not in html.lower()
    assert 'crypto.randomUUID()' in html
    assert "credentials: 'same-origin'" in html
    assert 'Round 1' not in html or 'data-status' in html


def test_participant_cannot_access_other_session_play(app, game):
    client = app.test_client()
    _login(client, 30, tenant_id=1)
    response = client.get(f"/beer/sessions/{game['session_id']}/play")
    assert response.status_code == 403
