"""Tests for tenant timezone resolution and local DateKey conversion."""

from datetime import datetime, timezone

from sqlalchemy import text

from app import create_app
from app.core import tz as tz_module
from app.core.date_helpers import local_date_key, now_utc, today_datekey
from app.core.database import db


TENANT_SQL = """
CREATE TABLE t_Tenants (
    TenantID INTEGER PRIMARY KEY,
    Code TEXT,
    Name TEXT,
    TimeZoneIANA TEXT
)
"""


def _make_app():
    application = create_app('testing')
    with application.app_context():
        db.session.execute(text(TENANT_SQL))
        db.session.execute(
            text(
                "INSERT INTO t_Tenants (TenantID, Code, Name, TimeZoneIANA) "
                "VALUES (0, 'platform', 'Platform', 'Asia/Tehran'), "
                "(1, 'demo', 'Demo', 'Asia/Tehran'), "
                "(2, 'dubai', 'Dubai', 'Asia/Dubai')"
            )
        )
        db.session.commit()
    return application


def test_get_tenant_timezone_defaults_to_asia_tehran():
    application = _make_app()
    with application.app_context():
        assert tz_module.get_tenant_timezone(0) == 'Asia/Tehran'
        assert tz_module.get_tenant_timezone(1) == 'Asia/Tehran'
        assert tz_module.get_tenant_timezone(999) == 'Asia/Tehran'
        assert tz_module.get_tenant_timezone(None) == 'Asia/Tehran'
    with application.app_context():
        db.session.remove()
        db.engine.dispose()


def test_dubai_tenant_uses_plus_four_offset_for_local_date_key():
    application = _make_app()
    with application.app_context():
        assert tz_module.get_tenant_timezone(2) == 'Asia/Dubai'
        # 20:15 UTC on Jan 1 is 00:15 on Jan 2 in Dubai (+04:00),
        # while Tehran (+03:30) is still 23:45 on Jan 1.
        utc_dt = datetime(2026, 1, 1, 20, 15, tzinfo=timezone.utc)
        assert local_date_key(utc_dt, 'Asia/Dubai') == 20260102
        assert local_date_key(utc_dt, 'Asia/Tehran') == 20260101
        # Naive UTC inputs are treated as UTC.
        naive_utc = datetime(2026, 1, 1, 20, 15)
        assert local_date_key(naive_utc, 'Asia/Dubai') == 20260102
        assert local_date_key(naive_utc, 'Asia/Tehran') == 20260101
        assert tz_module.safe_zoneinfo('Asia/Dubai').key == 'Asia/Dubai'
        assert tz_module.safe_zoneinfo('Not/AZone').key == 'Asia/Tehran'
    with application.app_context():
        db.session.remove()
        db.engine.dispose()


def test_now_utc_is_naive_utc_and_today_datekey_matches_local():
    application = _make_app()
    with application.app_context():
        now = now_utc()
        assert now.tzinfo is None
        expected = local_date_key(now, 'Asia/Tehran')
        assert today_datekey(tz_name='Asia/Tehran') == expected
        assert today_datekey(tenant_id=2) == local_date_key(now, 'Asia/Dubai')
    with application.app_context():
        db.session.remove()
        db.engine.dispose()
