"""Regression test for GET /beer/sessions/<id> on the normalized schema."""

import json
import secrets

import pytest
from sqlalchemy import text
from werkzeug.security import generate_password_hash

from app import create_app
from app.core.context_processors import clear_tenant_cache
from app.core.database import db
from app.core.translation import clear_translation_cache


SEED_SESSION_ID = 'bca14646-3521-471b-9383-bf329716ed58'
ADMIN_USER_ID = '0809642E-861C-469B-B875-C49DFEAFBF76'
ROUND_ID = '11111111-1111-1111-1111-111111111111'
TEAM_ID = '22222222-2222-2222-2222-222222222222'

# Mirrors Sim_database's normalized schema: t_Rounds uses RoundNumber and
# child tables link via RoundID instead of carrying SessionID/RoundNo.
SCHEMA_SQL = [
    """
    CREATE TABLE t_Tenants (
        TenantID INTEGER PRIMARY KEY,
        Code TEXT,
        Name TEXT,
        CountryCode TEXT,
        DefaultLanguage TEXT,
        IsActive INTEGER,
        CreatedAt TEXT,
        CompanyName TEXT,
        CompanyNameLocal TEXT,
        LogoURL TEXT,
        PrimaryColor TEXT,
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
    CREATE TABLE t_Users (
        UserID TEXT PRIMARY KEY,
        TenantID INTEGER,
        Email TEXT,
        PasswordHash TEXT,
        LanguagePref TEXT,
        FullName TEXT,
        IsActive INTEGER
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
        GameDefID TEXT,
        TenantID INTEGER,
        Code TEXT,
        NameEn TEXT,
        NameFa TEXT,
        Language TEXT,
        ConfigJson TEXT,
        IsActive INTEGER,
        CreatedAt TEXT
    )
    """,
    """
    CREATE TABLE t_GameSessions (
        SessionID TEXT PRIMARY KEY,
        TenantID INTEGER NOT NULL,
        GameDefID TEXT,
        ScenarioID TEXT,
        FacilitatorID TEXT,
        NameEn TEXT,
        NameFa TEXT,
        Status TEXT,
        Language TEXT,
        CurrentRound INTEGER DEFAULT 0,
        StartedAt TEXT,
        EndedAt TEXT,
        ConfigJson TEXT,
        CreatedAt TEXT
    )
    """,
    """
    CREATE TABLE t_Teams (
        TeamID TEXT PRIMARY KEY,
        TenantID INTEGER,
        SessionID TEXT,
        Name TEXT,
        ColorHex TEXT,
        CreatedAt TEXT
    )
    """,
    """
    CREATE TABLE t_TeamMembers (
        TeamID TEXT,
        UserID TEXT,
        TenantID INTEGER,
        RoleInTeam TEXT,
        JoinedAt TEXT
    )
    """,
    """
    CREATE TABLE t_Rounds (
        RoundID TEXT PRIMARY KEY,
        TenantID INTEGER,
        SessionID TEXT,
        RoundNumber INTEGER,
        Status TEXT,
        OpenedAt TEXT,
        ClosedAt TEXT,
        ComputedAt TEXT
    )
    """,
    """
    CREATE TABLE t_RoundStates (
        StateID TEXT PRIMARY KEY,
        TenantID INTEGER,
        RoundID TEXT,
        TeamID TEXT,
        RoleCode TEXT,
        StateJson TEXT,
        ComputedAt TEXT
    )
    """,
    """
    CREATE TABLE t_RoundCosts (
        CostID TEXT PRIMARY KEY,
        TenantID INTEGER,
        RoundID TEXT,
        TeamID TEXT,
        HoldingCost REAL,
        BacklogCost REAL,
        TransportCost REAL,
        TariffCost REAL,
        PenaltyCost REAL,
        TotalCost REAL
    )
    """,
    """
    CREATE TABLE t_TeamScores (
        ScoreID TEXT PRIMARY KEY,
        TenantID INTEGER,
        SessionID TEXT,
        TeamID TEXT,
        RoundID TEXT,
        TotalCost REAL,
        ServiceLevel REAL,
        Rank INTEGER,
        ScoreJson TEXT,
        ComputedAt TEXT
    )
    """,
    """
    CREATE TABLE t_Decisions (
        DecisionID TEXT PRIMARY KEY,
        TenantID INTEGER,
        RoundID TEXT,
        TeamID TEXT,
        MemberID TEXT,
        ActionType TEXT,
        PayloadJson TEXT,
        IdempotencyKey TEXT,
        SubmittedAt TEXT
    )
    """,
]


@pytest.fixture()
def app():
    clear_translation_cache()
    clear_tenant_cache()
    application = create_app('testing')
    email = f'admin-{secrets.token_hex(4)}@example.com'
    password = secrets.token_urlsafe(18)
    scenario_config = {
        'rounds': 5,
        'lead_time': 2,
        'base_demand': 4,
        'holding_cost': 0.5,
        'backlog_cost': 1.0,
        'initial_inventory': 12,
        'initial_pipeline': [4, 4],
    }

    with application.app_context():
        for statement in SCHEMA_SQL:
            db.session.execute(text(statement))

        db.session.execute(text(
            "INSERT INTO t_Tenants "
            "(TenantID, Code, Name, CountryCode, DefaultLanguage, IsActive, "
            "CreatedAt, CompanyName, CompanyNameLocal, LogoURL, PrimaryColor, "
            "WebsiteURL) "
            "VALUES (0, 'platform', 'Platform', 'IR', 'fa', 1, "
            "'2026-01-01', 'Platform', 'پلتفرم', NULL, '#0d6efd', NULL)"
        ))
        db.session.execute(text(
            "INSERT INTO t_Users "
            "(UserID, TenantID, Email, PasswordHash, LanguagePref, FullName, "
            "IsActive) VALUES (:uid, 0, :email, :pw_hash, 'en', 'Super Admin', 1)"
        ), {
            'uid': ADMIN_USER_ID,
            'email': email,
            'pw_hash': generate_password_hash(password),
        })
        db.session.execute(text(
            "INSERT INTO t_GameDefinitions (GameDefID, TenantID, Code) "
            "VALUES ('10000000-0000-0000-0000-000000000001', 0, 'BEER')"
        ))
        db.session.execute(
            text(
                "INSERT INTO t_Scenarios "
                "(ScenarioID, GameDefID, TenantID, Code, NameEn, NameFa, "
                "Language, ConfigJson, IsActive, CreatedAt) "
                "VALUES ('20000000-0000-0000-0000-000000000001', "
                "'10000000-0000-0000-0000-000000000001', 0, 'standard', "
                "'Standard', 'استاندارد', 'en', :cfg, 1, '2026-01-01')"
            ),
            {'cfg': json.dumps(scenario_config)},
        )
        db.session.execute(
            text(
                "INSERT INTO t_GameSessions "
                "(SessionID, TenantID, GameDefID, ScenarioID, FacilitatorID, "
                "NameEn, NameFa, Status, Language, CurrentRound, StartedAt, "
                "CreatedAt) "
                "VALUES (:sid, 0, '10000000-0000-0000-0000-000000000001', "
                "'20000000-0000-0000-0000-000000000001', :uid, "
                "'Meeting 1', 'جلسه ۱', 'Running', 'en', 1, "
                "'2026-01-01', '2026-01-01')"
            ),
            {'sid': SEED_SESSION_ID, 'uid': ADMIN_USER_ID},
        )
        db.session.execute(
            text(
                "INSERT INTO t_Teams "
                "(TeamID, TenantID, SessionID, Name, ColorHex, CreatedAt) "
                "VALUES (:tid, 0, :sid, 'Team Alpha', '#e74c3c', '2026-01-01')"
            ),
            {'tid': TEAM_ID, 'sid': SEED_SESSION_ID},
        )
        db.session.execute(
            text(
                "INSERT INTO t_Rounds "
                "(RoundID, TenantID, SessionID, RoundNumber, Status, OpenedAt) "
                "VALUES (:rid, 0, :sid, 1, 'Completed', '2026-01-01')"
            ),
            {'rid': ROUND_ID, 'sid': SEED_SESSION_ID},
        )
        db.session.execute(
            text(
                "INSERT INTO t_RoundStates "
                "(StateID, TenantID, RoundID, TeamID, RoleCode, StateJson, "
                "ComputedAt) VALUES ('state-1', 0, :rid, :tid, 'Retailer', "
                ":state_json, '2026-01-01')"
            ),
            {
                'rid': ROUND_ID,
                'tid': TEAM_ID,
                'state_json': json.dumps({
                    'roles': {'Retailer': {'inventory': 8, 'backlog': 0}},
                    'history': [{
                        'round': 1,
                        'orders_placed': {'Retailer': 4},
                        'customer_demand': 4,
                    }],
                }),
            },
        )
        db.session.execute(
            text(
                "INSERT INTO t_RoundCosts "
                "(CostID, TenantID, RoundID, TeamID, HoldingCost, BacklogCost, "
                "TransportCost, TariffCost, PenaltyCost, TotalCost) "
                "VALUES ('cost-1', 0, :rid, :tid, 2.0, 1.5, 0, 0, 0, 3.5)"
            ),
            {'rid': ROUND_ID, 'tid': TEAM_ID},
        )
        db.session.execute(
            text(
                "INSERT INTO t_TeamScores "
                "(ScoreID, TenantID, SessionID, TeamID, RoundID, TotalCost, "
                "ServiceLevel, Rank, ComputedAt) "
                "VALUES ('score-1', 0, :sid, :tid, :rid, 3.5, 1.0, 1, "
                "'2026-01-01')"
            ),
            {'sid': SEED_SESSION_ID, 'tid': TEAM_ID, 'rid': ROUND_ID},
        )
        db.session.commit()

    application.test_admin_email = email
    application.test_admin_password = password

    yield application

    with application.app_context():
        db.session.remove()
        db.engine.dispose()
    clear_translation_cache()
    clear_tenant_cache()


def test_seed_session_dashboard_returns_200_after_admin_login(app):
    client = app.test_client()
    login_response = client.post(
        '/auth/login',
        data={
            'email': app.test_admin_email,
            'password': app.test_admin_password,
        },
        follow_redirects=False,
    )
    assert login_response.status_code == 302

    response = client.get(f'/beer/sessions/{SEED_SESSION_ID}')
    assert response.status_code == 200

    html = response.get_data(as_text=True)
    assert 'Meeting 1' in html
    assert 'Team Alpha' in html
    assert 'Internal Server Error' not in html
