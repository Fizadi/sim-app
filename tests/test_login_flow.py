"""End-to-end HTTP login flow tests using an in-memory SQLite database."""

import secrets

import pytest
from sqlalchemy import text
from werkzeug.security import generate_password_hash

from app import create_app
from app.core.context_processors import clear_tenant_cache
from app.core.database import db
from app.core.translation import clear_translation_cache
from app.modules.auth import service


SCHEMA_SQL = [
    """
    CREATE TABLE t_Tenants (
        TenantID INTEGER PRIMARY KEY,
        CompanyName TEXT,
        LogoURL TEXT,
        PrimaryColor TEXT,
        IsActive INTEGER,
        CompanyNameLocal TEXT,
        WebsiteURL TEXT
    )
    """,
    """
    CREATE TABLE t_TenantModules (
        TenantID INTEGER,
        ModuleCode TEXT,
        IsEnabled INTEGER
    )
    """,
    """
    CREATE TABLE t_Translations (
        Language TEXT,
        translation_key TEXT,
        Value TEXT
    )
    """,
    """
    CREATE TABLE t_Users (
        UserID TEXT PRIMARY KEY,
        TenantID INTEGER,
        Email TEXT,
        PasswordHash TEXT,
        LanguagePref TEXT,
        FullName TEXT,
        IsActive INTEGER
    )
    """,
]


@pytest.fixture()
def app():
    clear_translation_cache()
    clear_tenant_cache()
    application = create_app('testing')
    email = f'flow-{secrets.token_hex(4)}@example.com'
    password = secrets.token_urlsafe(18)

    with application.app_context():
        for statement in SCHEMA_SQL:
            db.session.execute(text(statement))
        db.session.execute(text(
            "INSERT INTO t_Tenants "
            "(TenantID, CompanyName, LogoURL, PrimaryColor, IsActive, "
            "CompanyNameLocal, WebsiteURL) "
            "VALUES (1, 'Demo Co', NULL, '#2c3e50', 1, NULL, NULL)"
        ))
        db.session.execute(text(
            "INSERT INTO t_Users "
            "(UserID, TenantID, Email, PasswordHash, LanguagePref, "
            "FullName, IsActive) "
            "VALUES (:uid, 1, :email, :pw_hash, 'en', 'Test User', 1)"
        ), {
            'uid': secrets.token_hex(8),
            'email': email,
            'pw_hash': generate_password_hash(password),
        })
        db.session.commit()

    application.test_login_email = email
    application.test_login_password = password

    yield application

    with application.app_context():
        db.session.remove()
        db.engine.dispose()
    clear_translation_cache()
    clear_tenant_cache()


def _set_lang(client, lang='en'):
    with client.session_transaction() as flask_session:
        flask_session['lang'] = lang


def _login(client, application, password=None):
    return client.post(
        '/auth/login',
        data={
            'email': application.test_login_email,
            'password': (
                application.test_login_password
                if password is None
                else password
            ),
        },
        follow_redirects=False,
    )


def test_get_login_page_returns_200(app):
    client = app.test_client()
    response = client.get('/auth/login')
    assert response.status_code == 200
    assert 'name="email"' in response.get_data(as_text=True)
    assert 'name="password"' in response.get_data(as_text=True)


def test_post_valid_credentials_redirects_to_index(app):
    client = app.test_client()
    response = _login(client, app)
    assert response.status_code == 302
    assert response.headers['Location'].endswith('/')
    assert 'session=' in ';'.join(response.headers.getlist('Set-Cookie'))

    with client.session_transaction() as flask_session:
        assert flask_session.get('user_id')
        assert flask_session.get('_user_id')
        assert flask_session.get('tenant_id') == 1


def test_post_invalid_credentials_shows_message(app):
    client = app.test_client()
    _set_lang(client, 'en')
    response = _login(client, app, password='wrong-' + secrets.token_hex(4))
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'Invalid email or password.' in html
    assert 'name="password"' in html


def test_authenticated_index_returns_200(app):
    client = app.test_client()
    login_response = _login(client, app)
    assert login_response.status_code == 302

    response = client.get('/', follow_redirects=False)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '/beer/' in html
    assert '/auth/logout' in html


def test_logout_redirects_to_login_and_clears_access(app):
    client = app.test_client()
    assert _login(client, app).status_code == 302

    logout_response = client.get('/auth/logout', follow_redirects=False)
    assert logout_response.status_code == 302
    assert '/auth/login' in logout_response.headers['Location']

    protected_response = client.get('/', follow_redirects=False)
    assert protected_response.status_code == 302
    assert '/auth/login' in protected_response.headers['Location']

    beer_response = client.get('/beer/', follow_redirects=False)
    assert beer_response.status_code == 302
    assert '/auth/login' in beer_response.headers['Location']


def test_db_unavailable_returns_503_message(app, monkeypatch):
    client = app.test_client()
    _set_lang(client, 'en')

    def _raise_unavailable(email, password):
        raise service.LoginDBAUnavailable('database down')

    monkeypatch.setattr(service, 'authenticate_user', _raise_unavailable)
    response = client.post(
        '/auth/login',
        data={'email': app.test_login_email, 'password': 'anything'},
        follow_redirects=False,
    )
    assert response.status_code == 503
    html = response.get_data(as_text=True)
    assert 'database is currently unavailable' in html.lower()
