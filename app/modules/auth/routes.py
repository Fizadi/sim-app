# app/modules/auth/routes.py
from urllib.parse import urlparse

from flask import Blueprint, redirect, render_template, request, session, url_for
from flask_login import login_user, logout_user

from app.modules.auth import service

auth_bp = Blueprint('auth', __name__)

DEFAULT_TENANT_ID = service.DEFAULT_TENANT_ID
SUPER_ADMIN_TENANT_ID = service.SUPER_ADMIN_TENANT_ID


def resolve_tenant_id(value=None):
    """Resolve tenant id with MRP v57 contract (fallback 1, Super Admin 0)."""
    return service.resolve_tenant_id(value)


def set_session_tenant(tenant_id=None):
    """Set session['tenant_id'] using the tenant contract."""
    return service.set_session_tenant(tenant_id)


def _safe_next_url(target):
    """Return a safe local redirect target or None."""
    if not target:
        return None
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        return None
    if not target.startswith('/') or target.startswith('//'):
        return None
    return target


@auth_bp.route('/login', methods=['GET', 'POST'])
def login():
    """Display the login form (GET) and authenticate a user (POST)."""
    lang = session.get('lang') or 'fa'
    translations = service.get_auth_translations(lang)
    error = None
    email = ''
    status_code = 200

    if request.method == 'POST':
        email = (request.form.get('email') or '').strip()
        password = request.form.get('password') or ''

        if not email:
            error = translations.get(
                'sim.auth.email_required',
                'Please enter your email.',
            )
        elif not password:
            error = translations.get(
                'sim.auth.password_required',
                'Please enter your password.',
            )
        else:
            try:
                user = service.authenticate_user(email, password)
            except service.LoginDBAUnavailable:
                error = translations.get(
                    'sim.auth.db_unavailable',
                    'The database is currently unavailable.',
                )
                status_code = 503
            else:
                if user is None:
                    error = translations.get(
                        'sim.auth.invalid_credentials',
                        'Invalid email or password.',
                    )
                else:
                    login_user(user)
                    service.apply_user_session(user)
                    next_url = _safe_next_url(
                        request.form.get('next') or request.args.get('next')
                    )
                    return redirect(next_url or url_for('index'))

    return render_template(
        'auth/login.html',
        lang=lang,
        direction='rtl' if lang == 'fa' else 'ltr',
        translations=translations,
        error=error,
        email=email,
    ), status_code


@auth_bp.route('/logout', methods=['GET'])
def logout():
    """Clear the session and redirect to the login page."""
    logout_user()
    session.clear()
    return redirect(url_for('auth.login'))
