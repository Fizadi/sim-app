#!/usr/bin/env python
"""Ensure DimDate has rows for the current year through 5 years ahead.

Idempotent: only missing DateKey rows are inserted. Jalali fields are filled on
insert using jdatetime.

Usage:
    python scripts/seed_dimdate_ensure.py
"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / '.env')


def _week_of_year(day):
    first = date(day.year, 1, 1)
    # Align with the existing rows: Sunday is the first day of the week.
    first_sunday_index = (first.weekday() + 1) % 7
    day_of_year = day.timetuple().tm_yday
    return (day_of_year - 1 + first_sunday_index) // 7 + 1


def _day_of_week(day):
    # SQL Server style: Sunday=1 ... Saturday=7 (matches existing DimDate).
    return (day.weekday() + 1) % 7 + 1


def ensure_dimdate_rows(start_year=None, years_ahead=5):
    import jdatetime
    from sqlalchemy import text
    from app import create_app
    from app.core import database

    today = date.today()
    start_year = int(start_year or today.year)
    end_year = start_year + int(years_ahead)
    start_date = date(start_year, 1, 1)
    end_date = date(end_year, 12, 31)

    app = create_app()
    inserted = 0
    with app.app_context():
        db_session = database.get_db()
        try:
            existing_rows = db_session.execute(
                text(
                    "SELECT DateKey FROM DimDate "
                    "WHERE DateKey BETWEEN :start_key AND :end_key"
                ),
                {
                    'start_key': start_date.year * 10000 + 101,
                    'end_key': end_date.year * 10000 + 1231,
                },
            ).fetchall()
            existing = {int(row[0]) for row in existing_rows}

            records = []
            current = start_date
            while current <= end_date:
                date_key = current.year * 10000 + current.month * 100 + current.day
                if date_key not in existing:
                    jalali = jdatetime.date.fromgregorian(date=current)
                    records.append({
                        'DateKey': date_key,
                        'GregorianDate': current,
                        'Year': current.year,
                        'Month': current.month,
                        'Day': current.day,
                        'DayOfWeek': _day_of_week(current),
                        'WeekOfYear': _week_of_year(current),
                        'Quarter': (current.month - 1) // 3 + 1,
                        'JalaliYear': int(jalali.year),
                        'JalaliMonth': int(jalali.month),
                        'JalaliDay': int(jalali.day),
                        'JalaliDateStr': jalali.strftime('%Y/%m/%d'),
                        'GregorianStr': current.strftime('%Y-%m-%d'),
                        'IsWeekend': 1 if current.weekday() in (3, 4) else 0,
                    })
                current += timedelta(days=1)

            batch_size = 500
            for offset in range(0, len(records), batch_size):
                batch = records[offset:offset + batch_size]
                db_session.execute(
                    text(
                        "INSERT INTO DimDate "
                        "(DateKey, GregorianDate, Year, Month, Day, "
                        "DayOfWeek, WeekOfYear, Quarter, JalaliYear, "
                        "JalaliMonth, JalaliDay, JalaliDateStr, "
                        "GregorianStr, IsWeekend) VALUES "
                        "(:DateKey, :GregorianDate, :Year, :Month, :Day, "
                        ":DayOfWeek, :WeekOfYear, :Quarter, :JalaliYear, "
                        ":JalaliMonth, :JalaliDay, :JalaliDateStr, "
                        ":GregorianStr, :IsWeekend)"
                    ),
                    batch,
                )
                inserted += len(batch)
            db_session.commit()
            print(f"inserted {inserted} rows")
            return 0
        except Exception as exc:
            try:
                db_session.rollback()
            except Exception:
                pass
            print(f"ERROR ensuring DimDate rows: {exc}", file=sys.stderr)
            return 1


if __name__ == '__main__':
    raise SystemExit(ensure_dimdate_rows())
