#!/usr/bin/env python
"""Fill Jalali columns on unfilled DimDate rows using jdatetime.

Idempotent: only rows whose ``JalaliYear`` is 0/NULL are updated, and the
script prints ``filled N rows``.

Usage:
    python scripts/seed_dimdate.py
"""

from __future__ import annotations

import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / '.env')


def _parse_gregorian(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text_value = str(value).strip()
    if not text_value:
        return None
    try:
        return datetime.fromisoformat(text_value[:10]).date()
    except ValueError:
        return None


def seed_dimdate():
    import jdatetime
    from sqlalchemy import text
    from app import create_app
    from app.core import database

    app = create_app()
    filled = 0
    with app.app_context():
        db_session = database.get_db()
        try:
            rows = db_session.execute(
                text(
                    "SELECT DateKey, GregorianDate FROM DimDate "
                    "WHERE JalaliYear = 0 OR JalaliYear IS NULL "
                    "ORDER BY DateKey"
                )
            ).fetchall()
            updates = []
            for row in rows:
                data = row._mapping if hasattr(row, '_mapping') else row
                date_key = data['DateKey']
                gd = _parse_gregorian(data['GregorianDate'])
                if gd is None:
                    try:
                        gd = datetime.strptime(str(date_key), '%Y%m%d').date()
                    except (TypeError, ValueError):
                        continue
                jalali = jdatetime.date.fromgregorian(date=gd)
                updates.append({
                    'dk': int(date_key),
                    'jy': int(jalali.year),
                    'jm': int(jalali.month),
                    'jd': int(jalali.day),
                    'jstr': jalali.strftime('%Y/%m/%d'),
                    'gstr': gd.strftime('%Y-%m-%d'),
                })
            batch_size = 500
            for start in range(0, len(updates), batch_size):
                batch = updates[start:start + batch_size]
                db_session.execute(
                    text(
                        "UPDATE DimDate SET "
                        "JalaliYear = :jy, JalaliMonth = :jm, "
                        "JalaliDay = :jd, JalaliDateStr = :jstr, "
                        "GregorianStr = :gstr "
                        "WHERE DateKey = :dk "
                        "AND (JalaliYear = 0 OR JalaliYear IS NULL)"
                    ),
                    batch,
                )
                filled += len(batch)
            db_session.commit()
            print(f"filled {filled} rows")
            return 0
        except Exception as exc:
            try:
                db_session.rollback()
            except Exception:
                pass
            print(f"ERROR filling DimDate: {exc}", file=sys.stderr)
            return 1


if __name__ == '__main__':
    raise SystemExit(seed_dimdate())
