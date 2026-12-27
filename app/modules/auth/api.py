# app/modules/auth/api.py
from functools import wraps

from flask import Blueprint, jsonify, request, session

from app.modules.auth import service

auth_api_bp = Blueprint('auth_api', __name__)


def super_admin_write_blocked():
    """True when write/import operations must be rejected (tenant 0)."""
    return service.get_session_tenant_id() == service.SUPER_ADMIN_TENANT_ID


def reject_write_import_if_super_admin():
    """Return a 403 JSON response for write/import while tenant is 0."""
    if super_admin_write_blocked():
        return jsonify({
            'ok': False,
            'error': 'tenant_required_for_write',
            'message': 'Select a tenant before writing or importing data.',
        }), 403
    return None


def require_tenant_for_write(view):
    """Decorator: block write/import endpoints while session tenant is 0."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        blocked = reject_write_import_if_super_admin()
        if blocked is not None:
            return blocked
        return view(*args, **kwargs)
    return wrapped


@auth_api_bp.route('/switch-tenant', methods=['POST'])
def switch_tenant():
    """Switch the active tenant (Super Admin only, TenantID 0)."""
    if not service.is_super_admin_session():
        return jsonify({
            'ok': False,
            'error': 'super_admin_required',
        }), 403

    payload = request.get_json(silent=True)
    if payload is None:
        payload = request.form.to_dict() if request.form else {}
    if not isinstance(payload, dict):
        return jsonify({'ok': False, 'error': 'invalid_payload'}), 400

    raw_tenant = payload.get('tenant_id')
    if raw_tenant is None or isinstance(raw_tenant, bool):
        return jsonify({'ok': False, 'error': 'tenant_id_required'}), 400
    try:
        tenant_id = int(raw_tenant)
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'invalid_tenant_id'}), 400
    if tenant_id < 0:
        return jsonify({'ok': False, 'error': 'invalid_tenant_id'}), 400

    session['tenant_id'] = tenant_id
    session['current_project_id'] = None
    return jsonify({'ok': True, 'tenant_id': tenant_id})
