# app/modules/auth/__init__.py
from .routes import auth_bp
from .api import auth_api_bp

__all__ = ['auth_bp', 'auth_api_bp']
