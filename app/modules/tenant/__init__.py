# app/modules/tenant/__init__.py
from .routes import tenant_bp
from .api import tenant_api_bp

__all__ = ['tenant_bp', 'tenant_api_bp']
