# app/modules/auth/routes.py
import os

from flask import Blueprint, render_template, session

auth_bp = Blueprint('auth', __name__)

DEFAULT_TENANT_ID = 1
SUPER_ADMIN_TENANT_ID = 0


def resolve_tenant_id(value=None):
    """
    Resolve a tenant id following the MRP v57 tenant contract:

    - Explicit 0 means Super Admin and is preserved.
    - Missing, invalid or negative values fall back to 1 (never 0).
    """
    if value is None:
        value = os.environ.get('DEFAULT_TENANT_ID', DEFAULT_TENANT_ID)
    try:
        tenant_id = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TENANT_ID
    if tenant_id < 0:
        return DEFAULT_TENANT_ID
    return tenant_id


def set_session_tenant(tenant_id=None):
    """Set session['tenant_id'] on login using the tenant contract."""
    resolved = resolve_tenant_id(tenant_id)
    session['tenant_id'] = resolved
    return resolved


@auth_bp.route('/login', methods=['GET'])
def login():
    """Placeholder login page until real authentication is implemented."""
    return render_template('auth/login.html')
