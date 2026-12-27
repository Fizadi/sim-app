# config.py
import os
from urllib.parse import quote_plus

try:
    from dotenv import load_dotenv
    load_dotenv(os.environ.get('DOTENV_FILE', '.env'))
except ImportError:
    pass


def _env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ('1', 'true', 'yes', 'on')


class Config:
    # Secrets are read from the environment (loaded from .env). Never hardcode them.
    SECRET_KEY = os.environ.get('SECRET_KEY') or ''

    _db_server   = os.environ.get('DB_SERVER', r'.\SQLEXPRESS')
    _db_port     = os.environ.get('DB_PORT', '').strip()
    _db_name     = os.environ.get('DB_NAME', 'Sim_database')
    _db_user     = os.environ.get('DB_USER', 'sim_user')
    _db_pass     = os.environ.get('DB_PASSWORD', '')
    _db_driver   = os.environ.get('DB_DRIVER', 'ODBC Driver 17 for SQL Server')

    # SQLAlchemy host syntax: 'host' for named instance, 'host:port' for TCP.
    _host_part = f'{_db_server}:{_db_port}' if _db_port else _db_server

    # URL-encode user + password so @ : / ? # etc. don't break the URI.
    SQLALCHEMY_DATABASE_URI = (
        f'mssql+pyodbc://{quote_plus(_db_user)}:{quote_plus(_db_pass)}@{_host_part}/{_db_name}'
        f'?driver={quote_plus(_db_driver)}'
        '&TrustServerCertificate=yes'
        '&Encrypt=no'
    )

    DB_PATH = SQLALCHEMY_DATABASE_URI
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ECHO = False

    # Connection-pool settings — reuse warm SQL Server sessions instead of
    # paying a fresh login on every request (logins stall under memory pressure).
    SQLALCHEMY_ENGINE_OPTIONS = {
        'pool_size': 10,
        'max_overflow': 10,
        'pool_timeout': 30,
        'pool_recycle': 1800,
        'pool_pre_ping': True,
        'connect_args': {
            'timeout': 15,
        },
    }

    # Session hardening
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'

    # Tenant contract (MRP v57): fallback tenant is 1, Super Admin is 0.
    DEFAULT_TENANT_ID = int(os.environ.get('DEFAULT_TENANT_ID', '1') or '1')
    SUPER_ADMIN_TENANT_ID = 0

    DEFAULT_LANGUAGE = os.environ.get('DEFAULT_LANGUAGE', 'fa') or 'fa'

    AI_PROVIDER = os.environ.get('AI_PROVIDER', 'avalai')
    AI_API_KEY  = os.environ.get('AI_API_KEY', '')
    AI_BASE_URL = os.environ.get('AI_BASE_URL', 'https://api.avalai.ir/v1')
    AI_MODEL    = os.environ.get('AI_MODEL', 'gemini-3.5-flash-lite')
    AI_TIMEOUT  = int(os.environ.get('AI_TIMEOUT', '60'))


class DevelopmentConfig(Config):
    DEBUG = True
    TEMPLATES_AUTO_RELOAD = True
    SESSION_COOKIE_SECURE = False


class ProductionConfig(Config):
    DEBUG = False
    TEMPLATES_AUTO_RELOAD = False
    SESSION_COOKIE_SECURE = _env_bool('SESSION_COOKIE_SECURE', True)


class TestingConfig(Config):
    TESTING = True
    DEBUG = False
    TEMPLATES_AUTO_RELOAD = False
    SESSION_COOKIE_SECURE = False
    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
    DB_PATH = SQLALCHEMY_DATABASE_URI
    SQLALCHEMY_ENGINE_OPTIONS = {
        'pool_pre_ping': True,
    }
