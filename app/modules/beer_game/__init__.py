# app/modules/beer_game/__init__.py
from .routes import beer_game_bp
from .api import beer_game_api_bp

__all__ = ['beer_game_bp', 'beer_game_api_bp']
