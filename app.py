"""
CineHub Application Entry Point.
Initializes Flask, SQLite schema/migrations, Blueprints, background scheduler,
error handlers, and dynamic cache headers.
"""
from __future__ import annotations

import os
from datetime import datetime

from flask import Flask, jsonify, request
from flask_apscheduler import APScheduler
from flask_cors import CORS

import db
from routes import admin_bp, auth_bp, bookings_bp, movies_bp, rewards_bp
from services.movie_sync import (
    archive_expired_shows,
    refresh_upcoming_showtimes,
    sync_tmdb_catalog,
)


class SchedulerConfig:
    SCHEDULER_API_ENABLED = False


def _ensure_dev_upcoming_showtimes(flask_app: Flask) -> None:
    """Development-mode helper ONLY (skipped in production or when disabled)."""
    is_prod = os.environ.get('FLASK_ENV', 'development').strip().lower() == 'production'
    auto_opt = os.environ.get('CINEHUB_AUTO_REFRESH_SHOWS', '1').strip()
    if is_prod or auto_opt != '1':
        return
    try:
        now_local = datetime.now().strftime('%Y-%m-%d %H:%M')
        conn = db.get_db_connection()
        missing_movie_shows = conn.execute("""
            SELECT COUNT(*) FROM movies m
            WHERE COALESCE(m.status, 'NOW_SHOWING') = 'NOW_SHOWING'
              AND NOT EXISTS (
                  SELECT 1 FROM showtimes s
                  WHERE s.movie_id = m.movie_id
                    AND COALESCE(s.status, 'ACTIVE') = 'ACTIVE'
                    AND s.show_date IS NOT NULL
                    AND s.show_time_24 IS NOT NULL
                    AND datetime(s.show_date || ' ' || s.show_time_24) >= datetime(?)
              )
        """, (now_local,)).fetchone()[0]
        conn.close()
        if missing_movie_shows > 0:
            flask_app.logger.info(
                f'[DevSeed] {missing_movie_shows} active movie(s) missing upcoming showtimes — refreshing rolling schedule...'
            )
            res = refresh_upcoming_showtimes(db_path=db.get_db_path(), days_ahead=3)
            flask_app.logger.info(f'[DevSeed] Result: {res}')
    except Exception as exc:
        flask_app.logger.warning(f'[DevSeed] Rolling showtime check skipped: {exc}')


def create_app(db_path: str | None = None, start_scheduler: bool | None = None) -> Flask:
    """Application factory supporting isolated database paths for testing."""
    flask_app = Flask(__name__)
    flask_app.secret_key = os.environ.get('FLASK_SECRET_KEY') or 'dev-cinehub-secret-change-in-production'
    flask_app.config['SESSION_COOKIE_HTTPONLY'] = True
    flask_app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    flask_app.config.from_object(SchedulerConfig())
    CORS(flask_app, supports_credentials=True)

    if db_path:
        db.DB_PATH = db_path
    db.init_all_dbs(db.get_db_path())

    # Register Blueprints
    flask_app.register_blueprint(auth_bp)
    flask_app.register_blueprint(movies_bp)
    flask_app.register_blueprint(bookings_bp)
    flask_app.register_blueprint(rewards_bp)
    flask_app.register_blueprint(admin_bp)

    # Configure APScheduler (stored on app.extensions to avoid circular imports)
    sched = APScheduler()
    sched.init_app(flask_app)
    flask_app.extensions['scheduler'] = sched

    @sched.task('interval', id='archive_expired_shows_job', hours=1)
    def scheduled_archive_job():
        with flask_app.app_context():
            flask_app.logger.info('[Scheduler] Running hourly archive_expired_shows()...')
            res = archive_expired_shows(db_path=db.get_db_path())
            flask_app.logger.info(f'[Scheduler] Archive result: {res}')

    @sched.task('cron', id='sync_tmdb_catalog_job', hour=4, minute=0)
    def scheduled_sync_job():
        with flask_app.app_context():
            flask_app.logger.info('[Scheduler] Running daily 04:00 AM sync_tmdb_catalog()...')
            res = sync_tmdb_catalog()
            flask_app.logger.info(f'[Scheduler] Sync result: {res}')

    should_start = (
        start_scheduler
        if start_scheduler is not None
        else (
            os.environ.get('CINEHUB_DISABLE_SCHEDULER') != '1'
            and (not flask_app.debug or os.environ.get('WERKZEUG_RUN_MAIN') == 'true')
        )
    )
    if should_start:
        _ensure_dev_upcoming_showtimes(flask_app)
        try:
            sched.start()
            flask_app.logger.info('[Scheduler] Flask-APScheduler started successfully.')
        except Exception as exc:
            flask_app.logger.warning(f'[Scheduler] Start warning: {exc}')

    @flask_app.errorhandler(404)
    def handle_404(err):
        if request.path.startswith('/api/'):
            return jsonify({'error': 'API endpoint not found.'}), 404
        return err

    @flask_app.errorhandler(500)
    def handle_500(err):
        if request.path.startswith('/api/'):
            return jsonify({'error': 'Internal server error.'}), 500
        return err

    @flask_app.after_request
    def add_no_cache_for_dynamic_responses(response):
        if (
            request.path.startswith('/api/cinemas')
            or request.path.startswith('/api/cities')
            or request.path in ('/cinema-explorer', '/cinemas')
        ):
            response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
            response.headers['Pragma'] = 'no-cache'
        return response

    return flask_app


app = create_app()


if __name__ == '__main__':
    app.run(debug=True, port=5000)
