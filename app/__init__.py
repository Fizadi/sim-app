# app/__init__.py
import logging
import os
import secrets

from dotenv import load_dotenv
from flask import Flask, redirect, render_template, session, url_for
from flask_cors import CORS
from flask_login import LoginManager, current_user

# Flask-Babel 2.0 imports Flask's old locked_cached_property helper, which was
# removed in Flask 3.1. Provide a compatible alias before importing Flask-Babel.
import flask.helpers as _flask_helpers
if not hasattr(_flask_helpers, 'locked_cached_property'):
    from werkzeug.utils import cached_property as _locked_cached_property
    _flask_helpers.locked_cached_property = _locked_cached_property

from flask_babel import Babel

BASE_DIR = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
# Reuse python-dotenv so secrets live in .env (never in source).
load_dotenv(os.path.join(BASE_DIR, '.env'))

from config import (  # noqa: E402  (import after .env is loaded)
    Config,
    DevelopmentConfig,
    ProductionConfig,
    TestingConfig,
)

logger = logging.getLogger(__name__)

CONFIG_CLASSES = {
    'development': DevelopmentConfig,
    'developmentconfig': DevelopmentConfig,
    'production': ProductionConfig,
    'productionconfig': ProductionConfig,
    'testing': TestingConfig,
    'testingconfig': TestingConfig,
}

login_manager = LoginManager()
babel = Babel()


def _select_locale():
    """Locale from session['lang'], defaulting to Persian ('fa')."""
    return session.get('lang') or 'fa'


def create_app(config_name=None) -> Flask:
    """Create and configure the Sim App Flask application."""
    if config_name is None:
        config_name = os.environ.get('FLASK_ENV') or 'development'

    if isinstance(config_name, str):
        config_cls = CONFIG_CLASSES.get(config_name.strip().lower())
        if config_cls is None:
            raise ValueError(
                f"Unknown config '{config_name}'. "
                "Use 'development', 'production', or 'testing'."
            )
    else:
        config_cls = config_name

    app = Flask(__name__, template_folder='templates', static_folder='static')
    app.config.from_object(config_cls)

    # No hardcoded secret: read from environment, or generate an ephemeral key
    # for local development when .env does not define SECRET_KEY.
    if not app.config.get('SECRET_KEY'):
        app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY') or secrets.token_hex(32)
        logger.warning("SECRET_KEY is not set; generated an ephemeral key for this process.")

    # Session cookie hardening
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

    # Tenant defaults (MRP v57 contract): fallback is 1, Super Admin is 0.
    try:
        default_tenant = int(app.config.get('DEFAULT_TENANT_ID', 1))
    except (TypeError, ValueError):
        default_tenant = 1
    app.config['DEFAULT_TENANT_ID'] = default_tenant if default_tenant > 0 else 1
    app.config['SUPER_ADMIN_TENANT_ID'] = 0

    # Development diagnostics: enable debug + template auto-reload.
    flask_env = (os.environ.get('FLASK_ENV') or '').strip().lower()
    if flask_env == 'development' or config_cls is DevelopmentConfig:
        app.debug = True
        app.config['DEBUG'] = True
        app.config['TEMPLATES_AUTO_RELOAD'] = True
        app.config['SESSION_COOKIE_SECURE'] = False
        app.jinja_env.auto_reload = True

    # Database engine (Flask-SQLAlchemy) with pool_pre_ping=True.
    from app.core.database import db, init_db, init_engine
    init_engine(app)
    init_db(app)

    # Flask-Login
    login_manager.init_app(app)
    login_manager.login_view = 'auth.login'
    login_manager.login_message = None

    @login_manager.user_loader
    def _load_user(user_id):
        try:
            from app.modules.auth.service import load_user_by_id
            return load_user_by_id(user_id)
        except Exception:
            return None

    # Flask-Babel: locale from session['lang'], default 'fa'.
    app.config.setdefault('BABEL_DEFAULT_LOCALE', 'fa')
    app.config.setdefault('BABEL_DEFAULT_TIMEZONE', 'UTC')
    babel.init_app(app)
    babel.localeselector(_select_locale)

    # Flask-CORS
    CORS(app)

    # Blueprints
    from app.modules.auth import auth_bp, auth_api_bp
    from app.modules.tenant import tenant_bp, tenant_api_bp
    from app.modules.beer_game import beer_game_bp, beer_game_api_bp

    app.register_blueprint(auth_bp, url_prefix='/auth')
    app.register_blueprint(auth_api_bp, url_prefix='/api/auth')
    app.register_blueprint(tenant_bp, url_prefix='/tenant')
    app.register_blueprint(tenant_api_bp, url_prefix='/api/tenant')
    app.register_blueprint(beer_game_bp, url_prefix='/beer')
    app.register_blueprint(beer_game_api_bp, url_prefix='/api/beer')

    # Context processors
    from app.core.context_processors import CONTEXT_PROCESSORS
    for processor in CONTEXT_PROCESSORS:
        app.context_processor(processor)

    # Clean up SQLAlchemy session at app-context teardown.
    @app.teardown_appcontext
    def _remove_db_session(exc=None):
        db.session.remove()

    @app.route('/')
    def index():
        if not getattr(current_user, 'is_authenticated', False):
            return redirect(url_for('auth.login'))
        from app.core.translation import get_translation
        lang = session.get('lang') or 'fa'
        direction = (
            'rtl' if str(lang).strip().lower().startswith('fa') else 'ltr'
        )
        fallback_title = 'بازی آبجو' if direction == 'rtl' else 'Beer Game'
        fallback_logout = 'خروج' if direction == 'rtl' else 'Logout'
        return render_template(
            'home.html',
            lang=lang,
            direction=direction,
            beer_title=get_translation('sim.beer.title', fallback_title),
            logout_label=get_translation(
                'sim.beer.actions.logout', fallback_logout
            ),
        )

    return app
