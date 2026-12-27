"""Tests for session deadline timing, lazy expiry, round timers and late decisions."""

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import jdatetime
import pytest
from sqlalchemy import text

from app import create_app
from app.core.database import db
from app.core.date_helpers import (
    clear_dimdate_cache,
    datekey_to_datetime_start,
    now_utc,
    today_datekey,
)
from app.core.tz import get_tenant_timezone
from app.services import game_service


SCHEMA_SQL = [
    """
    CREATE TABLE t_Tenants (
        TenantID INTEGER PRIMARY KEY,
        Code TEXT,
        Name TEXT,
        TimeZoneIANA TEXT
    )
    """,
    """
    CREATE TABLE DimDate (
        DateKey INTEGER PRIMARY KEY,
        GregorianDate TEXT,
        Year INTEGER,
        Month INTEGER,
        Day INTEGER,
        DayOfWeek INTEGER,
        WeekOfYear INTEGER,
        Quarter INTEGER,
        JalaliYear INTEGER,
        JalaliMonth INTEGER,
        JalaliDay INTEGER,
        JalaliDateStr TEXT,
        GregorianStr TEXT,
        IsWeekend INTEGER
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
        NameEn TEXT,
        NameFa TEXT,
        Status TEXT,
        CurrentRound INTEGER DEFAULT 0,
        StartedAt TEXT,
        EndedAt TEXT,
        ConfigJson TEXT,
        SessionDateKey INTEGER,
        ScheduledEndUtc TEXT,
        TimeZoneIANA TEXT,
        CreatedAt TEXT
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
        RoundNumber INTEGER,
        Status TEXT,
        OpenedAt TEXT,
        ClosedAt TEXT,
        ComputedAt TEXT,
        DurationSeconds INTEGER DEFAULT 0,
        DeadlineUtc TEXT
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
        RoundID TEXT,
        TeamID TEXT,
        MemberID TEXT,
        ActionType TEXT,
        PayloadJson TEXT,
        IdempotencyKey TEXT,
        SubmittedAt TEXT,
        SubmittedDateKey INTEGER
    )
    """,
    """
    CREATE TABLE t_SessionEvents (
        EventID TEXT PRIMARY KEY,
        TenantID INTEGER,
        SessionID TEXT,
        RoundNumber INTEGER,
        EventType TEXT,
        PayloadJson TEXT,
        CreatedAt TEXT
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


def _parse_dt(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if raw.endswith('Z'):
            raw = raw[:-1] + '+00:00'
        dt = datetime.fromisoformat(raw.replace(' ', 'T'))
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


@pytest.fixture()
def app():
    clear_dimdate_cache()
    application = create_app('testing')
    with application.app_context():
        for statement in SCHEMA_SQL:
            db.session.execute(text(statement))

        today_key = today_datekey(tz_name='Asia/Tehran')
        today = datekey_to_datetime_start(today_key).date()
        jalali = jdatetime.date.fromgregorian(date=today)
        db.session.execute(
            text(
                "INSERT INTO DimDate (DateKey, GregorianDate, Year, Month, Day, "
                "DayOfWeek, WeekOfYear, Quarter, JalaliYear, JalaliMonth, "
                "JalaliDay, JalaliDateStr, GregorianStr, IsWeekend) VALUES "
                "(:dk, :gd, :y, :m, :d, 1, 1, 1, :jy, :jm, :jd, :jstr, :gstr, 0)"
            ),
            {
                'dk': today_key,
                'gd': today.strftime('%Y-%m-%d'),
                'y': today.year,
                'm': today.month,
                'd': today.day,
                'jy': int(jalali.year),
                'jm': int(jalali.month),
                'jd': int(jalali.day),
                'jstr': jalali.strftime('%Y/%m/%d'),
                'gstr': today.strftime('%Y-%m-%d'),
            },
        )
        db.session.execute(
            text(
                "INSERT INTO t_Tenants (TenantID, Code, Name, TimeZoneIANA) "
                "VALUES (0, 'platform', 'Platform', 'Asia/Tehran'), "
                "(1, 'demo', 'Demo', 'Asia/Tehran'), "
                "(2, 'dubai', 'Dubai', 'Asia/Dubai')"
            )
        )
        db.session.execute(
            text(
                "INSERT INTO t_GameDefinitions (GameDefID, TenantID, Code) "
                "VALUES ('gd-t1', 1, 'BEER')"
            )
        )
        db.session.execute(
            text(
                "INSERT INTO t_Scenarios (ScenarioID, TenantID, Code, ConfigJson) "
                "VALUES (:sid, 1, 'standard', :cfg)"
            ),
            {'sid': 'sc-t1', 'cfg': json.dumps(_scenario_config(3))},
        )
        db.session.commit()
    yield application
    with application.app_context():
        clear_dimdate_cache()
        db.session.remove()
        db.engine.dispose()


def _create_session(
    app,
    duration_minutes=60,
    start_time_local='10:00',
    per_round_seconds=0,
    session_date_key=None,
):
    with app.app_context():
        date_key = session_date_key or today_datekey(tz_name='Asia/Tehran')
        return game_service.create_session(
            tenant_id=1,
            facilitator_id=10,
            game_def_code='BEER',
            scenario_code='standard',
            name_en='Timed Game',
            name_fa='بازی زمان‌دار',
            session_date_key=date_key,
            start_time_local=start_time_local,
            duration_minutes=duration_minutes,
            per_round_seconds=per_round_seconds,
        )


def test_create_session_computes_scheduled_end_utc(app):
    with app.app_context():
        timezone_name = get_tenant_timezone(1)
        assert timezone_name == 'Asia/Tehran'
        date_key = today_datekey(tz_name=timezone_name)
        created = _create_session(
            app,
            duration_minutes=60,
            start_time_local='10:00',
            session_date_key=date_key,
        )
        assert created['session_date_key'] == date_key
        assert created['start_time_local'] == '10:00'
        assert created['duration_minutes'] == 60
        assert created['per_round_seconds'] == 0
        assert created['time_zone_iana'] == 'Asia/Tehran'

        local_start = datekey_to_datetime_start(date_key).replace(
            hour=10, minute=0
        )
        expected_utc = (
            local_start.replace(tzinfo=ZoneInfo('Asia/Tehran'))
            .astimezone(timezone.utc)
            .replace(tzinfo=None)
            + timedelta(minutes=60)
        )
        actual_end = _parse_dt(created['scheduled_end_utc'])
        assert actual_end is not None
        assert abs((actual_end - expected_utc).total_seconds()) < 1

        row = db.session.execute(
            text(
                "SELECT SessionDateKey, ScheduledEndUtc, TimeZoneIANA "
                "FROM t_GameSessions WHERE SessionID = :sid"
            ),
            {'sid': created['session_id']},
        ).mappings().first()
        assert int(row['SessionDateKey']) == int(date_key)
        assert row['TimeZoneIANA'] == 'Asia/Tehran'
        assert abs((_parse_dt(row['ScheduledEndUtc']) - expected_utc).total_seconds()) < 1

        # DurationMinutes=0 means no deadline (ScheduledEndUtc NULL).
        no_deadline = _create_session(
            app,
            duration_minutes=0,
            start_time_local='10:00',
            session_date_key=date_key,
        )
        assert no_deadline['scheduled_end_utc'] is None
        row = db.session.execute(
            text(
                "SELECT ScheduledEndUtc FROM t_GameSessions "
                "WHERE SessionID = :sid"
            ),
            {'sid': no_deadline['session_id']},
        ).first()
        assert row[0] is None

        # SessionDateKey must exist in DimDate.
        with pytest.raises(ValueError):
            _create_session(
                app,
                session_date_key=20990101,
            )


def test_lazy_expiry_logs_event_compute_still_allowed_and_extend_revives(app):
    with app.app_context():
        created = _create_session(
            app,
            duration_minutes=120,
            start_time_local='00:00',
            per_round_seconds=0,
        )
        session_id = created['session_id']
        team = game_service.add_team(
            session_id, 'Team Alpha', '#e74c3c', tenant_id=1
        )
        game_service.start_session(session_id, tenant_id=1)
        db.session.execute(
            text(
                "UPDATE t_GameSessions SET ScheduledEndUtc = :end "
                "WHERE SessionID = :sid"
            ),
            {
                'end': now_utc() - timedelta(minutes=1),
                'sid': session_id,
            },
        )
        db.session.commit()

        summary = game_service.get_session(session_id, tenant_id=1)
        assert summary['status'] == 'Expired'
        assert summary['is_expired'] is True
        # Reading again does not fail and keeps reporting Expired.
        assert game_service.get_session(session_id, tenant_id=1)['status'] == 'Expired'

        expired_events = db.session.execute(
            text(
                "SELECT EventType, PayloadJson FROM t_SessionEvents "
                "WHERE SessionID = :sid AND EventType = 'SessionExpired'"
            ),
            {'sid': session_id},
        ).fetchall()
        assert len(expired_events) >= 1

        # Facilitator can still compute/debrief after expiry.
        costs = game_service.compute_round(
            session_id, 1, tenant_id=1, force=True
        )
        assert isinstance(costs, list)
        assert len(costs) == 1
        assert game_service.get_session(session_id, tenant_id=1)['status'] == 'Expired'

        old_end = _parse_dt(summary['scheduled_end_utc'])

    with app.test_client() as client:
        with client.session_transaction() as flask_session:
            flask_session['user_id'] = 10
            flask_session['tenant_id'] = 1
        response = client.post(
            f'/api/beer/sessions/{session_id}/extend',
            json={'minutes': 15},
        )
        assert response.status_code == 200
        body = response.get_json()
        assert body['ok'] is True
        assert body['status'] == 'Running'
        assert body['session']['status'] == 'Running'
        new_end = _parse_dt(body['scheduled_end_utc'])
        assert new_end is not None
        assert abs((new_end - old_end) - timedelta(minutes=15)).total_seconds() < 1

        with app.app_context():
            event = db.session.execute(
                text(
                    "SELECT PayloadJson FROM t_SessionEvents "
                    "WHERE SessionID = :sid AND EventType = 'SessionExtended' "
                    "ORDER BY CreatedAt DESC"
                ),
                {'sid': session_id},
            ).first()
            assert event is not None
            payload = json.loads(event[0])
            assert payload['minutes'] == 15
            refreshed = game_service.get_session(session_id, tenant_id=1)
            assert refreshed['status'] == 'Running'
            assert refreshed['is_expired'] is False

        # Unknown/unauthorized extension still maps to standard errors.
        with client.session_transaction() as flask_session:
            flask_session['user_id'] = 99
        forbidden = client.post(
            f'/api/beer/sessions/{session_id}/extend',
            json={'minutes': 15},
        )
        assert forbidden.status_code == 403


def test_per_round_timer_and_late_decision(app):
    with app.app_context():
        created = _create_session(
            app,
            duration_minutes=2880,
            start_time_local='00:00',
            per_round_seconds=90,
        )
        session_id = created['session_id']
        assert created['per_round_seconds'] == 90
        team = game_service.add_team(
            session_id, 'Team Alpha', '#e74c3c', tenant_id=1
        )
        game_service.start_session(session_id, tenant_id=1)

        round_row = db.session.execute(
            text(
                "SELECT * FROM t_Rounds "
                "WHERE SessionID = :sid AND RoundNumber = 1"
            ),
            {'sid': session_id},
        ).mappings().first()
        assert round_row is not None
        opened_at = _parse_dt(round_row['OpenedAt'])
        deadline = _parse_dt(round_row['DeadlineUtc'])
        assert opened_at is not None and deadline is not None
        assert int(round_row['DurationSeconds']) == 90
        assert abs((deadline - opened_at).total_seconds() - 90) < 1

        # Decision after DeadlineUtc is accepted and marked late.
        db.session.execute(
            text(
                "UPDATE t_Rounds SET DeadlineUtc = :deadline "
                "WHERE SessionID = :sid AND RoundNumber = 1"
            ),
            {
                'deadline': now_utc() - timedelta(minutes=1),
                'sid': session_id,
            },
        )
        db.session.commit()

        late_decision = game_service.submit_decision(
            session_id,
            1,
            team['team_id'],
            'Retailer',
            5,
            42,
            'late-key-1',
            tenant_id=1,
        )
        assert late_decision['late'] is True
        assert late_decision['is_late'] is True
        assert late_decision['payload']['late'] is True
        assert late_decision['order_qty'] == 5
        assert late_decision['submitted_at'] is not None
        stored = db.session.execute(
            text(
                "SELECT PayloadJson FROM t_Decisions "
                "WHERE IdempotencyKey = 'late-key-1'"
            )
        ).scalar()
        assert json.loads(stored)['late'] is True

        # compute_round records OpenedAt/DeadlineUtc/DurationSeconds/ComputedAt.
        results = game_service.compute_round(
            session_id, 1, tenant_id=1, force=True
        )
        assert len(results) == 1
        computed_round = db.session.execute(
            text(
                "SELECT * FROM t_Rounds "
                "WHERE SessionID = :sid AND RoundNumber = 1"
            ),
            {'sid': session_id},
        ).mappings().first()
        assert computed_round['ComputedAt'] is not None
        opened_at = _parse_dt(computed_round['OpenedAt'])
        deadline = _parse_dt(computed_round['DeadlineUtc'])
        assert int(computed_round['DurationSeconds']) == 90
        assert abs((deadline - opened_at).total_seconds() - 90) < 1
