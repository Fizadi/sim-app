"""Tests for DimDate population and DateKey formatting helpers."""

from datetime import datetime

import jdatetime
import pytest
from sqlalchemy import text

from app import create_app
from app.core.database import db
from app.core.date_helpers import (
    clear_dimdate_cache,
    datekey_to_datetime_start,
    format_datekey,
    get_dimdate_row,
    today_datekey,
)


DIMDATE_SQL = """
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
"""


def _seed_dimdate_day(day):
    jalali = jdatetime.date.fromgregorian(date=day)
    return {
        'DateKey': day.year * 10000 + day.month * 100 + day.day,
        'GregorianDate': day.strftime('%Y-%m-%d'),
        'Year': day.year,
        'Month': day.month,
        'Day': day.day,
        'DayOfWeek': (day.weekday() + 1) % 7 + 1,
        'WeekOfYear': int(day.strftime('%W')) + 1,
        'Quarter': (day.month - 1) // 3 + 1,
        'JalaliYear': int(jalali.year),
        'JalaliMonth': int(jalali.month),
        'JalaliDay': int(jalali.day),
        'JalaliDateStr': jalali.strftime('%Y/%m/%d'),
        'GregorianStr': day.strftime('%Y-%m-%d'),
        'IsWeekend': 1 if day.weekday() in (3, 4) else 0,
    }


@pytest.fixture()
def app():
    clear_dimdate_cache()
    application = create_app('testing')
    with application.app_context():
        db.session.execute(text(DIMDATE_SQL))
        today_key = today_datekey(tz_name='Asia/Tehran')
        today = datekey_to_datetime_start(today_key).date()
        row = _seed_dimdate_day(today)
        db.session.execute(
            text(
                "INSERT INTO DimDate (DateKey, GregorianDate, Year, Month, Day, "
                "DayOfWeek, WeekOfYear, Quarter, JalaliYear, JalaliMonth, "
                "JalaliDay, JalaliDateStr, GregorianStr, IsWeekend) VALUES "
                "(:DateKey, :GregorianDate, :Year, :Month, :Day, :DayOfWeek, "
                ":WeekOfYear, :Quarter, :JalaliYear, :JalaliMonth, :JalaliDay, "
                ":JalaliDateStr, :GregorianStr, :IsWeekend)"
            ),
            row,
        )
        db.session.commit()
    yield application
    with application.app_context():
        clear_dimdate_cache()
        db.session.remove()
        db.engine.dispose()


def test_dimdate_has_today_rows_and_jalali_populated(app):
    with app.app_context():
        today_key = today_datekey(tz_name='Asia/Tehran')
        row = db.session.execute(
            text("SELECT * FROM DimDate WHERE DateKey = :dk"),
            {'dk': today_key},
        ).mappings().first()
        assert row is not None
        assert row['JalaliYear'] and int(row['JalaliYear']) > 1300
        assert row['JalaliMonth'] and 1 <= int(row['JalaliMonth']) <= 12
        assert row['JalaliDay'] and 1 <= int(row['JalaliDay']) <= 31
        assert str(row['JalaliDateStr'] or '').strip() != ''
        expected = jdatetime.date.fromgregorian(
            date=datekey_to_datetime_start(today_key).date()
        )
        assert int(row['JalaliYear']) == expected.year
        assert int(row['JalaliMonth']) == expected.month
        assert int(row['JalaliDay']) == expected.day
        cached = get_dimdate_row(today_key)
        assert cached is not None
        assert str(cached.get('JalaliDateStr') or '').strip() != ''


def test_format_datekey_fa_and_en(app):
    with app.app_context():
        today_key = today_datekey(tz_name='Asia/Tehran')
        fa = format_datekey(today_key, 'fa')
        assert fa
        assert fa == get_dimdate_row(today_key)['JalaliDateStr']

        en = format_datekey(today_key, 'en')
        assert len(en) == 10
        assert en[4] == '-' and en[7] == '-'
        assert en[:4].isdigit() and en[5:7].isdigit() and en[8:10].isdigit()
        today_dt = datekey_to_datetime_start(today_key)
        assert en == today_dt.strftime('%Y-%m-%d')
        assert format_datekey(None, 'en') == ''
