# app/modules/auth/service.py
"""Authentication and authorization helpers for the auth module.

The functions here read users from ``t_Users`` through the shared SQLAlchemy
session and verify password hashes with Werkzeug (with optional bcrypt support
if the ``bcrypt`` package happens to be installed).
"""

from __future__ import annotations

import logging
import numbers
import os
from types import MappingProxyType

from flask import session
from sqlalchemy import text

logger = logging.getLogger(__name__)

DEFAULT_TENANT_ID = 1
SUPER_ADMIN_TENANT_ID = 0


class LoginDBAUnavailable(Exception):
    """Raised when t_Users cannot be queried because the DB is unavailable."""


# Longer alias for callers preferring the explicit name.
LoginDatabaseUnavailable = LoginDBAUnavailable

# Built-in bilingual fallbacks used when t_Translations has no row yet.
_AUTH_FALLBACK_TRANSLATIONS = MappingProxyType({
    'fa': MappingProxyType({
        'sim.auth.title': 'ورود به سیم‌اپ',
        'sim.auth.subtitle': 'برای ادامه وارد حساب کاربری خود شوید.',
        'sim.auth.email': 'ایمیل',
        'sim.auth.email_placeholder': 'name@example.com',
        'sim.auth.password': 'رمز عبور',
        'sim.auth.password_placeholder': 'رمز عبور خود را وارد کنید',
        'sim.auth.submit': 'ورود',
        'sim.auth.invalid_credentials': 'ایمیل یا رمز عبور نادرست است.',
        'sim.auth.email_required': 'لطفاً ایمیل را وارد کنید.',
        'sim.auth.password_required': 'لطفاً رمز عبور را وارد کنید.',
        'sim.auth.db_unavailable': 'اتصال به پایگاه داده در دسترس نیست.',
    }),
    'en': MappingProxyType({
        'sim.auth.title': 'Sign in to Sim App',
        'sim.auth.subtitle': 'Enter your account details to continue.',
        'sim.auth.email': 'Email',
        'sim.auth.email_placeholder': 'name@example.com',
        'sim.auth.password': 'Password',
        'sim.auth.password_placeholder': 'Enter your password',
        'sim.auth.submit': 'Sign in',
        'sim.auth.invalid_credentials': 'Invalid email or password.',
        'sim.auth.email_required': 'Please enter your email.',
        'sim.auth.password_required': 'Please enter your password.',
        'sim.auth.db_unavailable': 'The database is currently unavailable.',
    }),
})


def resolve_tenant_id(value=None):
    """Resolve a tenant id following the MRP v57 tenant contract.

    - Explicit ``0`` means Super Admin and is preserved.
    - Missing, invalid or negative values fall back to ``1`` (never ``0``).
    """
    if value is None:
        raw_default = os.environ.get('DEFAULT_TENANT_ID', DEFAULT_TENANT_ID)
        try:
            default_tenant = int(raw_default)
        except (TypeError, ValueError):
            return DEFAULT_TENANT_ID
        return default_tenant if default_tenant > 0 else DEFAULT_TENANT_ID

    if isinstance(value, bool):
        return DEFAULT_TENANT_ID
    try:
        tenant_id = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TENANT_ID
    if tenant_id < 0:
        return DEFAULT_TENANT_ID
    return tenant_id


def get_session_tenant_id():
    """Return the integer tenant id currently stored in session (or None)."""
    raw = session.get('tenant_id')
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def set_session_tenant(tenant_id=None):
    """Set ``session['tenant_id']`` using the tenant contract."""
    resolved = resolve_tenant_id(tenant_id)
    session['tenant_id'] = resolved
    return resolved


def is_super_admin_session():
    """True when the session represents a Super Admin (tenant 0).

    ``session['tenant_id'] == 0`` is the canonical check. The
    ``is_super_admin`` flag lets a Super Admin who switched into a tenant
    switch again without logging out.
    """
    if session.get('is_super_admin') is True:
        return True
    return get_session_tenant_id() == SUPER_ADMIN_TENANT_ID


class User:
    """Minimal Flask-Login compatible user wrapper around a t_Users row."""

    def __init__(
        self,
        user_id,
        tenant_id=DEFAULT_TENANT_ID,
        email='',
        language_pref='fa',
        full_name=None,
        is_active=True,
        is_super_admin=False,
    ):
        self.id = user_id
        self.user_id = user_id
        self.tenant_id = resolve_tenant_id(
            tenant_id if tenant_id is not None else DEFAULT_TENANT_ID
        )
        self.email = email or ''
        self.language_pref = language_pref or 'fa'
        self.full_name = full_name
        self._is_active = bool(is_active)
        self.is_super_admin = bool(is_super_admin)

    @property
    def is_authenticated(self):
        return True

    @property
    def is_active(self):
        return self._is_active

    @property
    def is_anonymous(self):
        return False

    def get_id(self):
        return str(self.id)

    def __repr__(self):
        return f'<User id={self.id!r} tenant_id={self.tenant_id!r}>'


def _row_to_dict(row):
    """Convert SQLAlchemy / pyodbc / dict row to a plain, case-safe dict."""
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    mapping = getattr(row, '_mapping', None)
    if mapping is not None:
        return dict(mapping)
    if hasattr(row, 'keys'):
        try:
            return {key: row[key] for key in row.keys()}
        except Exception:
            return None
    return None


def _field(data, names, default=None):
    """Case-insensitive lookup for the first present non-None alias."""
    if not data:
        return default
    lowered = {str(key).lower(): value for key, value in data.items()}
    for name in names:
        key = name.lower()
        if key in lowered and lowered[key] is not None:
            return lowered[key]
    return default


def _truthy(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, numbers.Real):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ('1', 'true', 'yes', 'y', 'on')
    return bool(value)


def _user_from_row(row):
    data = _row_to_dict(row)
    if not data:
        return None

    user_id = _field(data, ('UserID', 'user_id', 'id'))
    if user_id is None:
        return None

    active_raw = _field(data, ('IsActive', 'is_active', 'Active', 'active'))
    if active_raw is not None and not _truthy(active_raw):
        return None

    tenant_raw = _field(data, ('TenantID', 'tenant_id', 'TenantId'))
    tenant_id = (
        resolve_tenant_id(tenant_raw)
        if tenant_raw is not None
        else DEFAULT_TENANT_ID
    )

    language_pref = (
        _field(
            data,
            ('LanguagePref', 'language_pref', 'LanguageCode', 'language', 'lang'),
            'fa',
        )
        or 'fa'
    )
    language_pref = str(language_pref).strip() or 'fa'

    return User(
        user_id=user_id,
        tenant_id=tenant_id,
        email=_field(data, ('Email', 'email', 'EmailAddress', 'Username'), '') or '',
        language_pref=language_pref,
        full_name=_field(data, ('FullName', 'full_name', 'Name', 'DisplayName')),
        is_active=True,
        is_super_admin=(tenant_id == SUPER_ADMIN_TENANT_ID),
    )


def _rollback_quietly(db_session):
    try:
        db_session.rollback()
    except Exception:
        pass


def verify_password(password_hash, password):
    """Verify *password* against a Werkzeug or bcrypt password hash."""
    if not password_hash or password is None:
        return False
    password_hash = str(password_hash)
    if not password_hash:
        return False

    try:
        from werkzeug.security import check_password_hash
        if check_password_hash(password_hash, str(password)):
            return True
    except (ValueError, TypeError, ImportError):
        pass
    except Exception:
        pass

    # Optional bcrypt support when a bcrypt-formatted hash is present.
    if password_hash.startswith(('$2a$', '$2b$', '$2y$')):
        try:
            import bcrypt
            return bcrypt.checkpw(
                str(password).encode('utf-8'),
                password_hash.encode('utf-8'),
            )
        except Exception:
            return False
    return False


def _is_db_unavailable_error(exc):
    """True for pyodbc connectivity errors, including SQLAlchemy wrappers."""
    try:
        import pyodbc
        connectivity_errors = (
            pyodbc.InterfaceError,
            pyodbc.OperationalError,
        )
    except ImportError:
        connectivity_errors = ()

    if connectivity_errors and isinstance(exc, connectivity_errors):
        return True
    orig = getattr(exc, 'orig', None)
    if connectivity_errors and isinstance(orig, connectivity_errors):
        return True
    return isinstance(exc, (ConnectionError, TimeoutError))


def authenticate_user(email, password):
    """Look up a user by email in t_Users and verify the supplied password.

    Returns:
        A :class:`User` on success, otherwise ``None``.

    Raises:
        LoginDBAUnavailable: when the database connection fails.
    """
    if not email or password is None:
        return None

    from app.core import database
    db_session = database.get_db()
    try:
        result = db_session.execute(
            text(
                "SELECT * FROM t_Users "
                "WHERE LOWER(Email) = LOWER(:email)"
            ),
            {'email': str(email).strip()},
        )
        row = result.first()
        if row is None:
            return None
        data = _row_to_dict(row)
        password_hash = _field(
            data,
            (
                'PasswordHash',
                'password_hash',
                'Password',
                'password',
                'HashedPassword',
                'hashed_password',
            ),
        )
        if not verify_password(password_hash, password):
            return None
        return _user_from_row(row)
    except Exception as exc:
        _rollback_quietly(db_session)
        if _is_db_unavailable_error(exc):
            logger.exception("Authentication database unavailable")
            raise LoginDBAUnavailable(
                "Database unavailable during authentication"
            ) from exc
        logger.exception("Authentication lookup failed")
        return None


def load_user_by_id(user_id):
    """Load a Flask-Login user by primary key from t_Users."""
    if user_id is None:
        return None
    from app.core import database
    db_session = database.get_db()
    try:
        result = db_session.execute(
            text("SELECT * FROM t_Users WHERE UserID = :user_id"),
            {'user_id': user_id},
        )
        row = result.first()
        return _user_from_row(row) if row is not None else None
    except Exception as exc:
        logger.warning("User loader failed: %s", exc)
        _rollback_quietly(db_session)
        return None


def _translation_language(lang):
    code = str(lang or 'fa').strip().lower()
    return 'fa' if code.startswith('fa') else 'en'


def get_auth_translations(lang=None):
    """Return auth-page translations keyed by ``sim.auth.*`` keys.

    Values come from ``t_Translations`` for the current language, with
    built-in Persian/English fallbacks when the table is empty or unavailable.
    """
    language = _translation_language(lang)
    fallback = _AUTH_FALLBACK_TRANSLATIONS[language]
    translations = dict(fallback)

    from app.core import database
    db_session = database.get_db()
    try:
        rows = db_session.execute(
            text(
                "SELECT translation_key, Value FROM t_Translations "
                "WHERE Language = :lang"
            ),
            {'lang': language},
        ).fetchall()
        for row in rows:
            data = _row_to_dict(row)
            key = _field(data, ('translation_key', 'TranslationKey', 'key'))
            value = _field(data, ('Value', 'value', 'translation_value'))
            if key and value and str(value).strip():
                translations[str(key)] = str(value)
    except Exception as exc:
        logger.debug("Could not load auth translations: %s", exc)
        _rollback_quietly(db_session)

    return translations


def apply_user_session(user):
    """Populate the required session keys after a successful login."""
    lang = str(getattr(user, 'language_pref', None) or 'fa').strip() or 'fa'
    raw_tenant = getattr(user, 'tenant_id', None)
    tenant_id = resolve_tenant_id(
        raw_tenant if raw_tenant is not None else DEFAULT_TENANT_ID
    )

    session['user_id'] = getattr(user, 'id', None)
    session['tenant_id'] = tenant_id
    session['lang'] = lang
    session['calendar'] = 'persian' if lang == 'fa' else 'gregorian'
    session['current_project_id'] = None
    session['is_super_admin'] = (tenant_id == SUPER_ADMIN_TENANT_ID)
    if getattr(user, 'full_name', None):
        session['full_name'] = user.full_name
    if getattr(user, 'email', None):
        session['username'] = user.email
    return tenant_id
