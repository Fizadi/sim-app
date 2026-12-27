#!/usr/bin/env python
"""Seed/update the classic_36 Beer Game scenario in t_Scenarios.

The script is idempotent: an existing ``classic_36`` row is updated in place
with the MIT-aligned two-delay configuration, otherwise a global (TenantID 0)
row is inserted.

Usage:
    python scripts/seed_beer_data.py
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / '.env')

from sqlalchemy import text  # noqa: E402

CLASSIC_36_CONFIG = {
    'rounds': 36,
    'roles': ['Retailer', 'Wholesaler', 'Distributor', 'Factory'],
    'orderLeadTime': 2,
    'shipLeadTime': 2,
    'holdingCost': 0.5,
    'backlogCost': 1.0,
    'demand': {'base': 4, 'shockRound': 5, 'shockUnits': 8},
    'requireAllTeams': True,
    'roleRotation': False,
}


def seed_beer_data():
    """Upsert the classic_36 scenario row. Returns a process exit code."""
    from app import create_app
    from app.core import database

    app = create_app()
    config_json = json.dumps(CLASSIC_36_CONFIG, ensure_ascii=False)
    with app.app_context():
        db_session = database.get_db()
        try:
            rows = db_session.execute(
                text(
                    "SELECT ScenarioID, TenantID FROM t_Scenarios "
                    "WHERE Code = :code"
                ),
                {'code': 'classic_36'},
            ).fetchall()
            if rows:
                for row in rows:
                    data = row._mapping if hasattr(row, '_mapping') else row
                    scenario_id = data['ScenarioID']
                    db_session.execute(
                        text(
                            "UPDATE t_Scenarios SET ConfigJson = :config "
                            "WHERE ScenarioID = :scenario_id"
                        ),
                        {
                            'config': config_json,
                            'scenario_id': scenario_id,
                        },
                    )
                db_session.commit()
                print(
                    f"Updated {len(rows)} existing classic_36 scenario row(s)."
                )
                return 0

            game_def_id = None
            try:
                game_def_row = db_session.execute(
                    text(
                        "SELECT GameDefID FROM t_GameDefinitions "
                        "WHERE Code = :code "
                        "ORDER BY CASE WHEN TenantID IS NULL THEN 0 ELSE 1 END"
                    ),
                    {'code': 'beer_game'},
                ).first()
                if game_def_row is not None:
                    game_def_id = game_def_row[0]
            except Exception:
                game_def_id = None
            if game_def_id is None:
                game_def_id = '10000000-0000-0000-0000-000000000001'

            scenario_id = str(uuid.uuid4())
            db_session.execute(
                text(
                    "INSERT INTO t_Scenarios "
                    "(ScenarioID, GameDefID, TenantID, Code, NameEn, NameFa, "
                    "DescriptionEn, DescriptionFa, Language, ConfigJson, "
                    "IsActive) VALUES "
                    "(:scenario_id, :game_def_id, 0, :code, :name_en, :name_fa, "
                    ":desc_en, :desc_fa, 'en', :config, 1)"
                ),
                {
                    'scenario_id': scenario_id,
                    'game_def_id': game_def_id,
                    'code': 'classic_36',
                    'name_en': 'Classic Beer Game (36 rounds)',
                    'name_fa': 'بازی کلاسیک آبجو (۳۶ دور)',
                    'desc_en': (
                        'MIT Sloan classic two-delay Beer Game with a demand '
                        'step from 4 to 8 units at round 5.'
                    ),
                    'desc_fa': (
                        'بازی کلاسیک آبجو با دو تاخیر و افزایش تقاضا از ۴ به '
                        '۸ واحد در دور ۵.'
                    ),
                    'config': config_json,
                },
            )
            db_session.commit()
            print(f"Inserted classic_36 scenario row ({scenario_id}).")
            return 0
        except Exception as exc:
            try:
                db_session.rollback()
            except Exception:
                pass
            print(f'ERROR seeding Beer Game scenario: {exc}', file=sys.stderr)
            return 1


if __name__ == '__main__':
    raise SystemExit(seed_beer_data())
