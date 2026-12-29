"""
Admin Blueprint: protected dashboard, movie CRUD, analytics, legacy booking
management, user listing, showtime refresh, and catalog automation endpoints.
"""
from __future__ import annotations

from datetime import date, datetime

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, url_for

from db import (
    format_duration,
    get_db_connection,
    get_db_path,
    parse_duration_mins,
    to_youtube_embed,
    utc_now,
)
from routes.auth import admin_required, get_current_user
from services.movie_sync import (
    archive_expired_shows,
    generate_initial_showtimes_for_movie,
    refresh_upcoming_showtimes,
    sync_tmdb_catalog,
)

admin_bp = Blueprint('admin', __name__)


@admin_bp.route('/admin')
def admin_page():
    user = get_current_user()
    if not user:
        return redirect(url_for('auth.login_page', next='/admin'))
    if user['role'] != 'admin':
        return render_template('admin_forbidden.html', user=user), 403
    return render_template('admin_dashboard.html')


@admin_bp.route('/api/movies', methods=['POST'])
@admin_required
def admin_create_movie():
    data = request.get_json(silent=True) or {}
    title = str(data.get('title', '')).strip()
    genre = str(data.get('genre', '')).strip()
    desc = str(data.get('description', '')).strip()
    poster_url = str(data.get('poster_url', '')).strip()
    trailer_url = to_youtube_embed(str(data.get('trailer_url', '')).strip())
    status = str(data.get('status', 'NOW_SHOWING')).strip().upper()
    if status not in ('NOW_SHOWING', 'UPCOMING', 'ARCHIVED'):
        status = 'NOW_SHOWING'

    if not title:
        return jsonify({'error': 'Movie title is required.'}), 400
    try:
        rating = float(data.get('rating', 0))
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid rating value.'}), 400
    if not (0 <= rating <= 10):
        return jsonify({'error': 'Rating must be between 0 and 10.'}), 400

    dur_mins = parse_duration_mins(data.get('duration_mins') or data.get('duration'))
    dur_str = format_duration(dur_mins)

    conn = get_db_connection()
    try:
        cur = conn.execute('''
            INSERT INTO movies (title, genre, duration, duration_mins, rating, description, poster_url, trailer_url, status, release_date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (title, genre, dur_str, dur_mins, rating, desc, poster_url, trailer_url, status, date.today().isoformat()))
        movie_id = cur.lastrowid
        shows_created = 0
        if status == 'NOW_SHOWING':
            shows_created = generate_initial_showtimes_for_movie(conn, movie_id)
        conn.commit()
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': 'Failed to create movie.', 'detail': str(exc)}), 500
    finally:
        conn.close()

    return jsonify({
        'success': True,
        'movie_id': movie_id,
        'showtimes_created': shows_created,
        'duration': dur_str,
        'duration_mins': dur_mins,
    }), 201


@admin_bp.route('/api/movies/<int:movie_id>', methods=['PUT', 'PATCH'])
@admin_required
def admin_update_movie(movie_id: int):
    data = request.get_json(silent=True) or {}
    conn = get_db_connection()
    movie = conn.execute('SELECT * FROM movies WHERE movie_id = ?', (movie_id,)).fetchone()
    if not movie:
        conn.close()
        return jsonify({'error': 'Movie not found.'}), 404

    title = str(data.get('title', movie['title'])).strip()
    genre = str(data.get('genre', movie['genre'] or '')).strip()
    desc = str(data.get('description', movie['description'] or '')).strip()
    poster_url = str(data.get('poster_url', movie['poster_url'] or '')).strip()
    trailer_raw = data.get('trailer_url', movie['trailer_url'] or '')
    trailer_url = to_youtube_embed(str(trailer_raw).strip())
    status = str(data.get('status', movie['status'] or 'NOW_SHOWING')).strip().upper()
    if status not in ('NOW_SHOWING', 'UPCOMING', 'ARCHIVED'):
        status = 'NOW_SHOWING'

    try:
        rating = float(data.get('rating', movie['rating'] or 0))
    except (TypeError, ValueError):
        conn.close()
        return jsonify({'error': 'Invalid rating value.'}), 400

    dur_in = data.get('duration_mins') or data.get('duration') or movie['duration_mins'] or movie['duration']
    dur_mins = parse_duration_mins(dur_in)
    dur_str = format_duration(dur_mins)

    conn.execute('''
        UPDATE movies
        SET title = ?, genre = ?, duration = ?, duration_mins = ?, rating = ?,
            description = ?, poster_url = ?, trailer_url = ?, status = ?,
            manual_archive = CASE WHEN ? = 'ARCHIVED' THEN 1 ELSE 0 END
        WHERE movie_id = ?
    ''', (title, genre, dur_str, dur_mins, rating, desc, poster_url, trailer_url, status, status, movie_id))
    conn.commit()
    updated = dict(conn.execute('SELECT * FROM movies WHERE movie_id = ?', (movie_id,)).fetchone())
    conn.close()
    return jsonify({'success': True, 'movie': updated})


@admin_bp.route('/api/movies/<int:movie_id>', methods=['DELETE'])
@admin_required
def admin_delete_movie(movie_id: int):
    conn = get_db_connection()
    movie = conn.execute('SELECT movie_id, title FROM movies WHERE movie_id = ?', (movie_id,)).fetchone()
    if not movie:
        conn.close()
        return jsonify({'error': 'Movie not found.'}), 404

    booking_cnt = conn.execute('SELECT COUNT(*) FROM bookings WHERE movie_id = ?', (movie_id,)).fetchone()[0]
    if booking_cnt > 0:
        conn.execute("UPDATE movies SET status = 'ARCHIVED', manual_archive = 1 WHERE movie_id = ?", (movie_id,))
        conn.commit()
        conn.close()
        return jsonify({
            'success': True,
            'action': 'archived',
            'message': f'"{movie["title"]}" has {booking_cnt} booking(s) and was archived to preserve history.',
        })

    conn.execute('DELETE FROM showtimes WHERE movie_id = ?', (movie_id,))
    conn.execute('DELETE FROM movies WHERE movie_id = ?', (movie_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'action': 'deleted', 'message': f'"{movie["title"]}" deleted.'})


@admin_bp.route('/api/admin/rewards-stats', methods=['GET'])
@admin_required
def admin_rewards_stats():
    conn = get_db_connection()
    issued = conn.execute(
        "SELECT COALESCE(SUM(points), 0) FROM reward_transactions WHERE transaction_type = 'EARN'"
    ).fetchone()[0]
    redeemed = conn.execute(
        "SELECT COALESCE(SUM(ABS(points)), 0) FROM reward_transactions WHERE transaction_type = 'REDEEM'"
    ).fetchone()[0]
    active_rewards = conn.execute('SELECT COUNT(*) FROM rewards WHERE active = 1').fetchone()[0]
    users_rows = conn.execute('SELECT user_id, reward_points FROM users').fetchall()
    platinum_members = 0
    for u in users_rows:
        earned = conn.execute(
            "SELECT COALESCE(SUM(points), 0) FROM reward_transactions WHERE user_id = ? AND transaction_type = 'EARN'",
            (u['user_id'],),
        ).fetchone()[0]
        if max(int(earned or 0), int(u['reward_points'] or 0)) >= 2500:
            platinum_members += 1
    conn.close()
    return jsonify({
        'total_issued': int(issued or 0),
        'total_redeemed': int(redeemed or 0),
        'active_rewards': int(active_rewards or 0),
        'platinum_members': platinum_members,
    })


@admin_bp.route('/api/admin/overview', methods=['GET'])
@admin_required
def admin_overview():
    conn = get_db_connection()
    revenue = conn.execute(
        "SELECT COALESCE(SUM(total_amount), 0) FROM bookings WHERE UPPER(COALESCE(status, '')) = 'CONFIRMED'"
    ).fetchone()[0]
    confirmed_bookings = conn.execute(
        "SELECT COUNT(*) FROM bookings WHERE UPPER(COALESCE(status, '')) = 'CONFIRMED'"
    ).fetchone()[0]
    cancelled_bookings = conn.execute(
        "SELECT COUNT(*) FROM bookings WHERE UPPER(COALESCE(status, '')) = 'CANCELLED'"
    ).fetchone()[0]
    total_users = conn.execute('SELECT COUNT(*) FROM users').fetchone()[0]
    conn.close()
    return jsonify({
        'total_revenue': round(float(revenue or 0), 2),
        'confirmed_bookings': int(confirmed_bookings or 0),
        'cancelled_bookings': int(cancelled_bookings or 0),
        'total_users': int(total_users or 0),
    })


@admin_bp.route('/api/admin/bookings', methods=['GET'])
@admin_required
def admin_recent_bookings():
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT b.booking_id, b.seats_booked, b.total_amount, b.status, b.payment_status, b.created_at,
               m.title as movie_title,
               COALESCE(u.full_name, 'Legacy Guest') as customer_name,
               COALESCE(u.email, '-') as customer_email,
               COALESCE(s.theater_name, 'CineHub IMAX') as theater_name
        FROM bookings b
        LEFT JOIN movies m ON b.movie_id = m.movie_id
        LEFT JOIN users u ON b.user_id = u.user_id
        LEFT JOIN showtimes s ON b.showtime_id = s.showtime_id
        ORDER BY b.booking_id DESC
        LIMIT 30
    ''').fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@admin_bp.route('/api/admin/sync-movies', methods=['POST'])
@admin_required
def trigger_movie_sync():
    api_key = request.headers.get('X-TMDB-KEY') or (request.get_json(silent=True) or {}).get('api_key')
    result = sync_tmdb_catalog(api_key=api_key)
    return jsonify(result)


@admin_bp.route('/api/admin/refresh-showtimes', methods=['POST'])
@admin_required
def trigger_refresh_showtimes():
    payload = request.get_json(silent=True) or {}
    try:
        days_ahead = int(payload.get('days_ahead', 3))
    except (TypeError, ValueError):
        return jsonify({'error': 'days_ahead must be an integer between 1 and 7.'}), 400
    days_ahead = max(1, min(days_ahead, 7))
    result = refresh_upcoming_showtimes(db_path=get_db_path(), days_ahead=days_ahead)
    code = 200 if result.get('status') == 'success' else 500
    return jsonify(result), code


@admin_bp.route('/api/admin/archive-shows', methods=['POST'])
@admin_required
def trigger_archive_cleanup():
    result = archive_expired_shows(db_path=get_db_path())
    code = 200 if result.get('status') != 'error' else 500
    return jsonify(result), code


@admin_bp.route('/api/admin/legacy-bookings', methods=['GET'])
@admin_required
def admin_legacy_bookings():
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT b.booking_id, b.user_id, b.movie_id, b.showtime_id, b.seats_booked,
               b.total_amount, b.status, b.payment_status, b.created_at,
               COALESCE(m.title, 'Unknown Movie') as movie_title,
               COALESCE(s.theater_name, 'Legacy Theater') as theater_name,
               COALESCE(s.show_date, '') as show_date,
               COALESCE(s.show_time, 'N/A') as show_time
        FROM bookings b
        LEFT JOIN movies m ON b.movie_id = m.movie_id
        LEFT JOIN showtimes s ON b.showtime_id = s.showtime_id
        WHERE b.user_id IS NULL
        ORDER BY b.booking_id DESC
    ''').fetchall()
    conn.close()
    items = []
    for r in rows:
        d = dict(r)
        d['is_legacy'] = True
        d['user_label'] = 'Legacy Booking'
        items.append(d)
    return jsonify({'count': len(items), 'bookings': items})


@admin_bp.route('/api/admin/users', methods=['GET'])
@admin_required
def admin_list_users():
    conn = get_db_connection()
    rows = conn.execute('SELECT user_id, full_name, email, role FROM users ORDER BY user_id ASC').fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@admin_bp.route('/api/admin/legacy-bookings/assign', methods=['POST'])
@admin_required
def admin_assign_legacy_bookings():
    data = request.get_json(silent=True) or {}
    try:
        target_user_id = int(data.get('target_user_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'A valid target_user_id is required.'}), 400

    assign_all = bool(data.get('assign_all', False))
    booking_id = data.get('booking_id')
    if not assign_all and booking_id is None:
        return jsonify({'error': 'Specify booking_id or set assign_all=true.'}), 400

    conn = get_db_connection()
    try:
        conn.execute('BEGIN EXCLUSIVE')
        target = conn.execute('SELECT user_id, full_name, email FROM users WHERE user_id = ?', (target_user_id,)).fetchone()
        if not target:
            conn.rollback()
            return jsonify({'error': 'Target user account not found.'}), 404

        if assign_all:
            cur = conn.execute(
                'UPDATE bookings SET user_id = ?, updated_at = ? WHERE user_id IS NULL',
                (target_user_id, utc_now().isoformat()),
            )
            migrated = cur.rowcount
        else:
            try:
                bid = int(booking_id)
            except (TypeError, ValueError):
                conn.rollback()
                return jsonify({'error': 'booking_id must be an integer.'}), 400
            existing = conn.execute('SELECT user_id FROM bookings WHERE booking_id = ?', (bid,)).fetchone()
            if not existing:
                conn.rollback()
                return jsonify({'error': f'Booking CP-{bid} not found.'}), 404
            if existing['user_id'] is not None:
                conn.rollback()
                return jsonify({'error': f'Booking CP-{bid} already belongs to a user account.'}), 409
            cur = conn.execute(
                'UPDATE bookings SET user_id = ?, updated_at = ? WHERE booking_id = ? AND user_id IS NULL',
                (target_user_id, utc_now().isoformat(), bid),
            )
            migrated = cur.rowcount

        conn.commit()
    except Exception as exc:
        conn.rollback()
        current_app.logger.error(f'[LegacyMigration] Error assigning legacy bookings: {exc}')
        return jsonify({'error': 'Failed to assign legacy bookings.', 'detail': str(exc)}), 500
    finally:
        conn.close()

    current_app.logger.info(
        f'[LegacyMigration] Admin assigned {migrated} legacy booking(s) to user #{target_user_id} ({target["email"]}).'
    )
    return jsonify({
        'success': True,
        'migrated_count': migrated,
        'target_user': dict(target),
        'message': f'Assigned {migrated} legacy booking(s) to {target["full_name"]} ({target["email"]}).',
    })


@admin_bp.route('/api/admin/catalog-status', methods=['GET'])
@admin_bp.route('/api/admin/catalog-stats', methods=['GET'])
@admin_required
def get_catalog_status():
    now_local = datetime.now().strftime('%Y-%m-%d %H:%M')
    conn = get_db_connection()
    now_showing = conn.execute("SELECT COUNT(*) FROM movies WHERE COALESCE(status, 'NOW_SHOWING') = 'NOW_SHOWING'").fetchone()[0]
    archived = conn.execute("SELECT COUNT(*) FROM movies WHERE status = 'ARCHIVED'").fetchone()[0]
    upcoming_movies = conn.execute("SELECT COUNT(*) FROM movies WHERE status = 'UPCOMING'").fetchone()[0]
    total_movies = conn.execute('SELECT COUNT(*) FROM movies').fetchone()[0]

    active_shows = conn.execute("SELECT COUNT(*) FROM showtimes WHERE COALESCE(status, 'ACTIVE') = 'ACTIVE'").fetchone()[0]
    upcoming_shows = conn.execute("""
        SELECT COUNT(*) FROM showtimes
        WHERE COALESCE(status, 'ACTIVE') = 'ACTIVE'
          AND show_date IS NOT NULL
          AND show_time_24 IS NOT NULL
          AND datetime(show_date || ' ' || show_time_24) >= datetime(?)
    """, (now_local,)).fetchone()[0]
    expired_shows = conn.execute("SELECT COUNT(*) FROM showtimes WHERE status = 'EXPIRED'").fetchone()[0]
    total_shows = conn.execute('SELECT COUNT(*) FROM showtimes').fetchone()[0]
    legacy_bookings = conn.execute('SELECT COUNT(*) FROM bookings WHERE user_id IS NULL').fetchone()[0]
    conn.close()

    scheduler = current_app.extensions.get('scheduler')
    return jsonify({
        'movies': {
            'now_showing': now_showing,
            'upcoming': upcoming_movies,
            'archived': archived,
            'total': total_movies,
        },
        'showtimes': {
            'active': active_shows,
            'upcoming': upcoming_shows,
            'expired': expired_shows,
            'total': total_shows,
        },
        'legacy_bookings_count': legacy_bookings,
        'scheduler_running': bool(scheduler and scheduler.running),
        'server_time_local': now_local,
    })
