#!/usr/bin/env python
"""Seed a tenant 0 Super Admin user in t_Users if one is missing.

Required environment variable:
    SEED_ADMIN_PASSWORD   Password for the seeded Super Admin (never hardcoded).

Optional environment variables:
    SEED_ADMIN_EMAIL      Admin email (default: admin@sim.local)
    SEED_ADMIN_NAME       Display name (default: Super Admin)
    SEED_ADMIN_LANGUAGE   Language preference (default: fa)

Usage:
    python scripts/seed_admin.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / '.env')

from sqlalchemy import inspect, text  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

SUPER_ADMIN_TENANT_ID = 0


def _q(identifier):
    """Quote an SQL identifier safely for SQL Server and SQLite."""
    return '[' + str(identifier).replace(']', ']]') + ']'


def _find_column(columns, candidates):
    """Case-insensitive alias lookup returning the actual column name."""
    lowered = {name.lower(): name for name in columns}
    for candidate in candidates:
        match = lowered.get(candidate.lower())
        if match:
            return match
    return None


def _is_auto_user_id(column_info):
    if column_info.get('identity') is not None:
        return True
    auto = column_info.get('autoincrement')
    return auto is True or auto == 'auto'


def seed_admin():
    """Create the tenant 0 admin if missing. Returns a process exit code."""
    password = os.environ.get('SEED_ADMIN_PASSWORD')
    if not password or not password.strip():
        print(
            'ERROR: SEED_ADMIN_PASSWORD environment variable is required.',
            file=sys.stderr,
        )
        return 1

    email = (os.environ.get('SEED_ADMIN_EMAIL') or 'admin@sim.local').strip()
    full_name = (os.environ.get('SEED_ADMIN_NAME') or 'Super Admin').strip()
    language = (os.environ.get('SEED_ADMIN_LANGUAGE') or 'fa').strip() or 'fa'

    from app import create_app
    from app.core import database

    app = create_app()
    with app.app_context():
        db_session = database.get_db()
        try:
            inspector = inspect(db_session.get_bind())
            if not inspector.has_table('t_Users'):
                print(
                    'ERROR: table t_Users not found. Run the database migration first.',
                    file=sys.stderr,
                )
                return 1

            columns = {
                col['name']: col
                for col in inspector.get_columns('t_Users')
            }
            column_names = list(columns)

            email_col = _find_column(
                column_names,
                ('Email', 'email', 'EmailAddress', 'Username'),
            )
            password_col = _find_column(
                column_names,
                (
                    'PasswordHash',
                    'password_hash',
                    'Password',
                    'password',
                    'HashedPassword',
                    'hashed_password',
                ),
            )
            tenant_col = _find_column(
                column_names,
                ('TenantID', 'tenant_id', 'TenantId'),
            )
            userid_col = _find_column(
                column_names,
                ('UserID', 'user_id', 'id'),
            )

            if not email_col or not password_col:
                print(
                    'ERROR: t_Users is missing an Email or PasswordHash column.',
                    file=sys.stderr,
                )
                return 1

            select_expr = _q(userid_col) if userid_col else '1'
            if tenant_col:
                existing = db_session.execute(
                    text(
                        f"SELECT {select_expr} FROM {_q('t_Users')} "
                        f"WHERE {_q(tenant_col)} = :tid"
                    ),
                    {'tid': SUPER_ADMIN_TENANT_ID},
                ).first()
            else:
                existing = db_session.execute(
                    text(
                        f"SELECT {select_expr} FROM {_q('t_Users')} "
                        f"WHERE LOWER({_q(email_col)}) = LOWER(:email)"
                    ),
                    {'email': email},
                ).first()

            if existing is not None:
                print('Super Admin (tenant 0) already exists; nothing to do.')
                return 0

            values = {}
            if userid_col and not _is_auto_user_id(columns[userid_col]):
                max_id = db_session.execute(
                    text(
                        f"SELECT COALESCE(MAX({_q(userid_col)}), 0) "
                        f"FROM {_q('t_Users')}"
                    )
                ).scalar()
                values[userid_col] = int(max_id or 0) + 1

            values[email_col] = email
            values[password_col] = generate_password_hash(password)
            if tenant_col:
                values[tenant_col] = SUPER_ADMIN_TENANT_ID

            lang_col = _find_column(
                column_names,
                ('LanguagePref', 'language_pref', 'LanguageCode', 'language', 'lang'),
            )
            if lang_col:
                values[lang_col] = language

            name_col = _find_column(
                column_names,
                ('FullName', 'full_name', 'Name', 'DisplayName'),
            )
            if name_col:
                values[name_col] = full_name

            username_col = _find_column(column_names, ('Username', 'username'))
            if username_col and username_col not in values:
                values[username_col] = email.split('@')[0]

            active_col = _find_column(
                column_names,
                ('IsActive', 'is_active', 'Active', 'active'),
            )
            if active_col and active_col not in values:
                values[active_col] = True

            column_sql = ', '.join(_q(col) for col in values)
            param_sql = ', '.join(f':p{idx}' for idx in range(len(values)))
            params = {
                f'p{idx}': value
                for idx, value in enumerate(values.values())
            }
            db_session.execute(
                text(
                    f"INSERT INTO {_q('t_Users')} ({column_sql}) "
                    f"VALUES ({param_sql})"
                ),
                params,
            )
            db_session.commit()
            print(f"Created tenant 0 Super Admin '{email}'.")
            return 0
        except Exception as exc:
            try:
                db_session.rollback()
            except Exception:
                pass
            print(f'ERROR seeding Super Admin: {exc}', file=sys.stderr)
            return 1


if __name__ == '__main__':
    raise SystemExit(seed_admin())
