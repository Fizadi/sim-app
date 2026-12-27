#!/usr/bin/env python
"""One-shot HTTP diagnostic for the Sim App login flow.

Uses Flask's ``test_client`` only (no running server, no external HTTP library).
Credentials are supplied via environment variables so nothing is hardcoded:

    DIAG_LOGIN_EMAIL     (default: admin@sim.local)
    DIAG_LOGIN_PASSWORD  (required; prompted interactively if omitted)

Exit code: 0 when end-to-end login works, 1 otherwise.
"""

from __future__ import annotations

import getpass
import os
import sys
from http.cookies import SimpleCookie
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, ValueError):
        pass

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / '.env')

from app import create_app, login_manager  # noqa: E402
from app.modules.auth import service  # noqa: E402


EMAIL = (os.environ.get('DIAG_LOGIN_EMAIL') or 'admin@sim.local').strip()


def _get_password():
    password = os.environ.get('DIAG_LOGIN_PASSWORD')
    if password:
        return password
    if sys.stdin is not None and sys.stdin.isatty():
        return getpass.getpass('Login password for diagnostic: ')
    print(
        'ERROR: DIAG_LOGIN_PASSWORD is not set (required for non-interactive run).',
        file=sys.stderr,
    )
    return None


def _mask(key, value):
    if 'secret' in str(key).lower():
        return '***masked***'
    return value


def _is_login_page(body):
    lowered = (body or '').lower()
    return (
        'name="password"' in lowered
        or 'action="/auth/login"' in lowered
        or 'name="email"' in lowered
    )


def _cookie_header_from_set_cookies(set_cookies):
    pairs = []
    for header in set_cookies:
        jar = SimpleCookie()
        try:
            jar.load(header)
        except Exception:
            continue
        for name, morsel in jar.items():
            pairs.append(f'{name}={morsel.value}')
    return '; '.join(pairs)


def main():
    password = _get_password()
    if password is None:
        return 1

    app = create_app()
    client = app.test_client()

    print('=== CONFIG ===')
    print(f"SECRET_KEY length: {len(str(app.config.get('SECRET_KEY') or ''))}")
    for key in (
        'SESSION_COOKIE_SECURE',
        'SESSION_COOKIE_SAMESITE',
        'SESSION_COOKIE_HTTPONLY',
        'SESSION_COOKIE_NAME',
        'PERMANENT_SESSION_LIFETIME',
        'LOGIN_DISABLED',
        'FLASK_ENV',
        'DEBUG',
    ):
        print(f'{key}: {app.config.get(key)!r}')
    print(
        "'login_manager' in app.extensions: "
        f"{'login_manager' in app.extensions}"
    )
    print(f"app.login_manager present: {hasattr(app, 'login_manager')}")

    print('\n=== ROUTES ===')
    rules = sorted(
        app.url_map.iter_rules(),
        key=lambda rule: (str(rule), rule.endpoint),
    )
    for rule in rules:
        methods = ','.join(sorted(rule.methods - {'HEAD', 'OPTIONS'}))
        print(f'{rule} -> endpoint={rule.endpoint} methods=[{methods}]')

    print('\n=== USER LOADER ===')
    loader = getattr(login_manager, '_user_callback', None)
    print(f'login_manager._user_callback is not None: {loader is not None}')
    if loader is not None:
        print(f'callback __name__: {getattr(loader, "__name__", repr(loader))}')

    print('\n=== TEST 1: GET /auth/login ===')
    response = client.get('/auth/login')
    print(f'status: {response.status_code}')
    print(f'-> expected 200: {response.status_code == 200}')

    print('\n=== TEST 2: POST /auth/login (valid creds) ===')
    response = client.post(
        '/auth/login',
        data={'email': EMAIL, 'password': password},
        follow_redirects=False,
    )
    status2 = response.status_code
    location2 = response.headers.get('Location')
    set_cookies = response.headers.getlist('Set-Cookie')
    body2 = response.get_data(as_text=True)
    print(f'status: {status2}')
    print(f'Location: {location2!r}')
    print(f'Set-Cookie count: {len(set_cookies)}')
    for header in set_cookies:
        print(f'Set-Cookie: {header}')
    with app.app_context():
        invalid_messages = []
        for lang in ('fa', 'en'):
            translations = service.get_auth_translations(lang)
            invalid_messages.append(
                translations.get('sim.auth.invalid_credentials', '')
            )
    invalid_in_body = any(msg and msg in body2 for msg in invalid_messages)
    print(
        'body contains invalid_credentials translation (fa/en): '
        f'{invalid_in_body}'
    )
    has_session_cookie = any(
        'session=' in header for header in set_cookies
    )
    print(f'has session= cookie: {has_session_cookie}')

    print('\n=== TEST 3: follow redirect ===')
    if location2:
        response3 = client.get(location2, follow_redirects=True)
    else:
        response3 = client.get('/', follow_redirects=True)
    body3 = response3.get_data(as_text=True)
    final_url = response3.request.path if response3.request else None
    print(f'status: {response3.status_code}')
    print(f'final request path: {final_url!r}')
    print(f'redirect chain: {[r.status_code for r in response3.history]}')
    print(f'Location header: {response3.headers.get("Location")!r}')
    login_page_again = _is_login_page(body3)
    print(f'body contains login page again (bounce-back): {login_page_again}')

    print('\n=== TEST 4: session contents after login ===')
    with client.session_transaction() as flask_session:
        session_contents = {
            key: _mask(key, value) for key, value in flask_session.items()
        }
    print(f'session keys: {sorted(session_contents.keys())}')
    for key, value in sorted(session_contents.items()):
        print(f'  {key} = {value!r}')
    has_user_id = 'user_id' in session_contents
    has_flask_user_id = '_user_id' in session_contents
    print(f'session has user_id: {has_user_id}')
    print(f'session has _user_id: {has_flask_user_id}')

    print('\n=== TEST 5: user_loader in request context ===')
    cookie_header = _cookie_header_from_set_cookies(set_cookies)
    if not cookie_header:
        cookie_header = _cookie_header_from_set_cookies(
            client._cookies.values() if hasattr(client, '_cookies') else []
        )
    with app.test_request_context('/', headers={'Cookie': cookie_header}):
        from flask_login import current_user

        user_obj = current_user._get_current_object()
        print(f'current_user type: {type(user_obj).__name__}')
        print(f'current_user repr: {user_obj!r}')
        print(
            'current_user.is_authenticated: '
            f'{bool(getattr(current_user, "is_authenticated", False))}'
        )
        print(
            'current_user.is_anonymous: '
            f'{bool(getattr(current_user, "is_anonymous", True))}'
        )
        user_loader_authenticated = bool(
            getattr(current_user, 'is_authenticated', False)
        )

    print('\n=== VERDICT ===')
    if status2 == 200 and invalid_in_body:
        verdict = 'FAIL: authenticate_user returns None in request context'
    elif not has_session_cookie:
        verdict = 'FAIL: session cookie not set'
    elif status2 == 302 and location2 == '/' and not login_page_again \
            and has_user_id and has_flask_user_id:
        verdict = 'PASS — login works end-to-end'
    elif status2 == 302 and location2 == '/' and login_page_again:
        if not user_loader_authenticated:
            verdict = 'FAIL: user_loader returns anonymous'
        else:
            verdict = 'FAIL: session cookie set but not sent'
    elif status2 == 302 and location2 == '/' and (
        has_user_id and has_flask_user_id
    ) and not login_page_again:
        verdict = 'PASS — login works end-to-end'
    elif status2 == 302 and login_page_again:
        verdict = 'FAIL: session cookie set but not sent'
    elif login_page_again:
        verdict = 'FAIL: user_loader returns anonymous'
    else:
        verdict = (
            f'FAIL: unexpected login response (status={status2}, '
            f'location={location2!r})'
        )
    print(verdict)
    return 0 if verdict.startswith('PASS') else 1


if __name__ == '__main__':
    raise SystemExit(main())
