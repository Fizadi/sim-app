#!/usr/bin/env python
"""Seed Beer Game UI translations into t_Translations (EN + FA).

Rows are upserted with a composite-key MERGE on
``(Language, translation_key)`` so the script is safe to run repeatedly.

Usage:
    python scripts/seed_beer_translations.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / '.env')

from sqlalchemy import text  # noqa: E402

from app.modules.beer_game.translations import BEER_TRANSLATIONS  # noqa: E402

MERGE_SQL = text("""
MERGE INTO t_Translations AS target
USING (VALUES (:language, :translation_key, :value)) AS source
    (Language, translation_key, Value)
ON target.Language = source.Language
   AND target.translation_key = source.translation_key
WHEN MATCHED THEN
    UPDATE SET target.Value = source.Value
WHEN NOT MATCHED THEN
    INSERT (Language, translation_key, Value)
    VALUES (source.Language, source.translation_key, source.Value);
""")


def _upsert_fallback(conn, language, key, value):
    result = conn.execute(
        text(
            "UPDATE t_Translations SET Value = :value "
            "WHERE Language = :language AND translation_key = :key"
        ),
        {'value': value, 'language': language, 'key': key},
    )
    if result.rowcount == 0:
        conn.execute(
            text(
                "INSERT INTO t_Translations "
                "(Language, translation_key, Value) "
                "VALUES (:language, :key, :value)"
            ),
            {'language': language, 'key': key, 'value': value},
        )


def seed_beer_translations():
    """Upsert all Beer Game EN + FA translation rows. Returns exit code."""
    from app import create_app
    from app.core import database

    app = create_app()
    with app.app_context():
        engine = database.db.engine
        dialect = engine.dialect.name.lower()
        rows = []
        for language in ('en', 'fa'):
            for key, value in BEER_TRANSLATIONS.get(language, {}).items():
                rows.append({
                    'language': language,
                    'translation_key': key,
                    'value': value,
                })

        try:
            with engine.begin() as conn:
                if dialect in ('mssql', 'sqlserver'):
                    for row in rows:
                        conn.execute(MERGE_SQL, row)
                else:
                    for row in rows:
                        _upsert_fallback(
                            conn,
                            row['language'],
                            row['translation_key'],
                            row['value'],
                        )
            print(
                f"Seeded {len(rows)} Beer Game translation rows "
                "(EN + FA) via composite-key upsert."
            )
            return 0
        except Exception as exc:
            print(
                f'ERROR seeding Beer Game translations: {exc}',
                file=sys.stderr,
            )
            return 1


if __name__ == '__main__':
    raise SystemExit(seed_beer_translations())
