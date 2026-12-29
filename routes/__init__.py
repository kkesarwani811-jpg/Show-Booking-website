"""CineHub Flask Blueprints package."""
from routes.admin import admin_bp
from routes.auth import auth_bp
from routes.bookings import bookings_bp
from routes.movies import movies_bp
from routes.rewards import rewards_bp

__all__ = ['auth_bp', 'movies_bp', 'bookings_bp', 'rewards_bp', 'admin_bp']
