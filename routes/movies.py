"""
Public catalog Blueprint: homepage, movie details, search, cinema explorer,
and movie reviews & ratings APIs.
"""
from __future__ import annotations

import json

from flask import Blueprint, jsonify, render_template, request

from db import format_duration, get_db_connection, parse_duration_mins, utc_now
from routes.auth import get_current_user, login_required
from services.rewards import credit_points, evaluate_achievements

movies_bp = Blueprint('movies', __name__)


@movies_bp.route('/')
def home():
    return render_template('index.html')


@movies_bp.route('/movie/<int:movie_id>')
def movie_detail_by_id(movie_id: int):
    return render_template('movie_detail.html', movie_id=movie_id)


@movies_bp.route('/movie-detail')
def movie_detail_page():
    mid = request.args.get('movie_id', type=int) or 1
    return render_template('movie_detail.html', movie_id=mid)


@movies_bp.route('/cinema-explorer')
@movies_bp.route('/cinemas')
def cinema_explorer_page():
    return render_template('cinema_explorer.html')


@movies_bp.route('/search')
def search():
    query = request.args.get('q', '').strip()
    conn = get_db_connection()
    movies = conn.execute('''
        SELECT * FROM movies
        WHERE COALESCE(status, 'NOW_SHOWING') = 'NOW_SHOWING'
          AND (LOWER(title) LIKE ? OR LOWER(COALESCE(genre, '')) LIKE ?)
        ORDER BY rating DESC
    ''', (f'%{query.lower()}%', f'%{query.lower()}%')).fetchall()
    conn.close()
    return render_template('search_results.html', movies=[dict(m) for m in movies], query=query)


@movies_bp.route('/api/cinemas', methods=['GET'])
def get_cinemas():
    city = request.args.get('city', '').strip()
    conn = get_db_connection()
    if city:
        cinemas = conn.execute(
            'SELECT * FROM cinemas WHERE LOWER(city) = LOWER(?) OR LOWER(area) LIKE LOWER(?) ORDER BY distance_km ASC',
            (city, f'%{city}%'),
        ).fetchall()
    else:
        cinemas = conn.execute('SELECT * FROM cinemas ORDER BY city, distance_km ASC').fetchall()
    conn.close()
    result = []
    for c in cinemas:
        item = dict(c)
        try:
            item['formats'] = json.loads(item['formats'])
            item['facilities'] = json.loads(item['facilities'])
        except Exception:
            item['formats'] = ['2D', '3D']
            item['facilities'] = ['Standard']
        result.append(item)
    return jsonify(result)


@movies_bp.route('/api/cities', methods=['GET'])
def get_cities():
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT city, COUNT(*) as cinema_count, AVG(latitude) as lat, AVG(longitude) as lng
        FROM cinemas
        GROUP BY city
        ORDER BY cinema_count DESC, city ASC
    ''').fetchall()
    thane_area_extra = conn.execute(
        "SELECT COUNT(*) FROM cinemas WHERE LOWER(city) != 'thane' AND LOWER(area) LIKE '%thane%'"
    ).fetchone()[0]
    conn.close()
    result = []
    for r in rows:
        cnt = int(r['cinema_count'])
        if r['city'].lower() == 'thane':
            cnt += int(thane_area_extra or 0)
        result.append({
            'city': r['city'],
            'cinema_count': cnt,
            'lat': round(float(r['lat']), 4),
            'lng': round(float(r['lng']), 4),
        })
    return jsonify(result)


@movies_bp.route('/api/cinemas/<int:cinema_id>/showtimes', methods=['GET'])
def get_cinema_showtimes(cinema_id: int):
    conn = get_db_connection()
    cinema = conn.execute('SELECT * FROM cinemas WHERE cinema_id = ?', (cinema_id,)).fetchone()
    if not cinema:
        conn.close()
        return jsonify({'error': 'Cinema not found'}), 404

    shows = conn.execute('''
        SELECT s.showtime_id, s.show_time, s.screen_type, s.price, s.show_date,
               m.movie_id, m.title as movie_title, m.poster_url, m.genre, m.duration, m.rating
        FROM showtimes s
        JOIN movies m ON s.movie_id = m.movie_id
        WHERE s.cinema_id = ?
          AND COALESCE(s.status, 'ACTIVE') != 'EXPIRED'
          AND COALESCE(m.status, 'NOW_SHOWING') = 'NOW_SHOWING'
        ORDER BY m.title, s.show_date, s.show_time_24, s.show_time
    ''', (cinema_id,)).fetchall()

    grouped_movies: dict[int, dict] = {}
    for s in shows:
        mid = s['movie_id']
        if mid not in grouped_movies:
            grouped_movies[mid] = {
                'movie_id': mid,
                'title': s['movie_title'],
                'poster_url': s['poster_url'],
                'genre': s['genre'],
                'duration': s['duration'],
                'rating': s['rating'],
                'showtimes': [],
            }
        grouped_movies[mid]['showtimes'].append({
            'showtime_id': s['showtime_id'],
            'time': s['show_time'],
            'type': s['screen_type'],
            'price': s['price'],
            'date': s['show_date'],
        })

    cinema_data = dict(cinema)
    try:
        cinema_data['formats'] = json.loads(cinema_data['formats'])
        cinema_data['facilities'] = json.loads(cinema_data['facilities'])
    except Exception:
        cinema_data['formats'] = ['2D']
        cinema_data['facilities'] = []
    cinema_data['movies'] = list(grouped_movies.values())
    conn.close()
    return jsonify(cinema_data)


@movies_bp.route('/api/movies', methods=['GET'])
def get_movies():
    status_filter = request.args.get('status', 'NOW_SHOWING').upper()
    q = request.args.get('q', '').strip().lower()
    conn = get_db_connection()
    params: list = []
    clauses: list[str] = []
    if status_filter != 'ALL':
        clauses.append("COALESCE(status, 'NOW_SHOWING') = ?")
        params.append(status_filter)
    if q:
        clauses.append("(LOWER(title) LIKE ? OR LOWER(COALESCE(genre, '')) LIKE ?)")
        params.extend([f'%{q}%', f'%{q}%'])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ''
    movies = conn.execute(f'SELECT * FROM movies {where_sql} ORDER BY movie_id DESC', params).fetchall()
    conn.close()
    return jsonify([dict(m) for m in movies])


@movies_bp.route('/api/movies/<int:movie_id>', methods=['GET'])
def get_movie_detail(movie_id: int):
    conn = get_db_connection()
    movie = conn.execute('SELECT * FROM movies WHERE movie_id = ?', (movie_id,)).fetchone()
    if not movie:
        conn.close()
        return jsonify({'error': 'Movie not found'}), 404
    rev = conn.execute(
        'SELECT COUNT(*) as cnt, COALESCE(AVG(rating), 0) as avg_r FROM reviews WHERE movie_id = ?',
        (movie_id,),
    ).fetchone()
    conn.close()
    d = dict(movie)
    d['duration'] = d.get('duration') or format_duration(d.get('duration_mins'))
    d['duration_mins'] = d.get('duration_mins') or parse_duration_mins(d.get('duration'))
    d['review_count'] = int(rev['cnt'] or 0)
    d['user_rating_avg'] = round(float(rev['avg_r'] or 0), 1)
    return jsonify(d)


@movies_bp.route('/api/movies/<int:movie_id>/rating-summary', methods=['GET'])
def movie_rating_summary(movie_id: int):
    conn = get_db_connection()
    rows = conn.execute('SELECT rating FROM reviews WHERE movie_id = ?', (movie_id,)).fetchall()
    conn.close()
    total = len(rows)
    dist = {str(i): 0 for i in range(1, 6)}
    for r in rows:
        k = str(max(1, min(5, int(r['rating']))))
        dist[k] += 1
    avg = round(sum(int(r['rating']) for r in rows) / total, 1) if total else 0.0
    rec = int(round((sum(1 for r in rows if int(r['rating']) >= 4) / total) * 100)) if total else 0
    return jsonify({
        'average_rating': avg,
        'total_reviews': total,
        'recommendation_percentage': rec,
        'distribution': dist,
    })


@movies_bp.route('/api/movies/<int:movie_id>/reviews', methods=['GET'])
def list_movie_reviews(movie_id: int):
    page = max(1, request.args.get('page', 1, type=int))
    limit = min(50, max(1, request.args.get('limit', 5, type=int)))
    sort = request.args.get('sort', 'helpful')
    star = request.args.get('star', 'all')
    q = request.args.get('q', '').strip().lower()
    offset = (page - 1) * limit

    conn = get_db_connection()
    rows = conn.execute('''
        SELECT r.review_id, r.user_id, r.movie_id, r.rating, r.review_text,
               COALESCE(r.is_spoiler, 0) as is_spoiler,
               COALESCE(r.created_at, r.updated_at) as created_at,
               u.full_name,
               (SELECT COUNT(*) FROM review_helpful_votes v WHERE v.review_id = r.review_id) as helpful_count,
               (SELECT COUNT(*) FROM bookings b WHERE b.user_id = r.user_id AND b.movie_id = r.movie_id AND UPPER(COALESCE(b.status, '')) = 'CONFIRMED') as verified_cnt
        FROM reviews r
        JOIN users u ON u.user_id = r.user_id
        WHERE r.movie_id = ?
    ''', (movie_id,)).fetchall()
    conn.close()

    items = []
    for r in rows:
        d = dict(r)
        d['is_verified'] = int(d.pop('verified_cnt', 0)) > 0
        if star in ('1', '2', '3', '4', '5') and int(d['rating']) != int(star):
            continue
        if star == 'verified' and not d['is_verified']:
            continue
        if q and q not in (d['review_text'] or '').lower() and q not in (d['full_name'] or '').lower():
            continue
        items.append(d)

    if sort == 'newest':
        items.sort(key=lambda x: str(x['created_at'] or ''), reverse=True)
    elif sort == 'oldest':
        items.sort(key=lambda x: str(x['created_at'] or ''))
    elif sort == 'highest':
        items.sort(key=lambda x: x['rating'], reverse=True)
    elif sort == 'lowest':
        items.sort(key=lambda x: x['rating'])
    else:
        items.sort(key=lambda x: (x['helpful_count'], str(x['created_at'] or '')), reverse=True)

    sliced = items[offset:offset + limit]
    return jsonify({
        'reviews': sliced,
        'total': len(items),
        'has_more': offset + limit < len(items),
    })


@movies_bp.route('/api/movies/<int:movie_id>/reviews', methods=['POST'])
@login_required
def create_movie_review(movie_id: int):
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    text = str(data.get('review_text', '')).strip()
    is_spoiler = 1 if data.get('is_spoiler') else 0
    try:
        rating = int(data.get('rating', 5))
    except (TypeError, ValueError):
        return jsonify({'error': 'Rating must be between 1 and 5.'}), 400

    if not (1 <= rating <= 5):
        return jsonify({'error': 'Rating must be between 1 and 5.'}), 400
    if len(text) < 5 or len(text) > 1000:
        return jsonify({'error': 'Review must be between 5 and 1000 characters.'}), 400

    conn = get_db_connection()
    if not conn.execute('SELECT 1 FROM movies WHERE movie_id = ?', (movie_id,)).fetchone():
        conn.close()
        return jsonify({'error': 'Movie not found.'}), 404

    now_iso = utc_now().isoformat()
    already_reviewed = conn.execute(
        'SELECT review_id FROM reviews WHERE user_id = ? AND movie_id = ?',
        (user['user_id'], movie_id),
    ).fetchone()
    if already_reviewed:
        conn.close()
        return jsonify({'error': 'You have already reviewed this movie.'}), 409

    cur = conn.execute('''
        INSERT INTO reviews (user_id, movie_id, rating, review_text, is_spoiler, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'PUBLISHED', ?, ?)
    ''', (user['user_id'], movie_id, rating, text, is_spoiler, now_iso, now_iso))
    review_id = cur.lastrowid
    credit_points(conn, user['user_id'], 25, f'Movie Review Bonus (Movie #{movie_id})', 'REVIEW', review_id)
    evaluate_achievements(conn, user['user_id'])
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'review_id': review_id, 'points_awarded': 25}), 201


@movies_bp.route('/api/reviews/<int:review_id>/helpful', methods=['POST'])
@login_required
def mark_review_helpful(review_id: int):
    user = get_current_user()
    conn = get_db_connection()
    if not conn.execute('SELECT 1 FROM reviews WHERE review_id = ?', (review_id,)).fetchone():
        conn.close()
        return jsonify({'error': 'Review not found.'}), 404
    conn.execute(
        'INSERT OR IGNORE INTO review_helpful_votes (review_id, user_id) VALUES (?, ?)',
        (review_id, user['user_id']),
    )
    cnt = conn.execute('SELECT COUNT(*) FROM review_helpful_votes WHERE review_id = ?', (review_id,)).fetchone()[0]
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'helpful_count': cnt})


@movies_bp.route('/api/reviews/<int:review_id>/report', methods=['POST'])
@login_required
def report_review(review_id: int):
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    reason = str(data.get('reason', 'Inappropriate')).strip()[:200]
    conn = get_db_connection()
    if not conn.execute('SELECT 1 FROM reviews WHERE review_id = ?', (review_id,)).fetchone():
        conn.close()
        return jsonify({'error': 'Review not found.'}), 404
    conn.execute(
        "INSERT INTO review_reports (review_id, user_id, reason, status) VALUES (?, ?, ?, 'OPEN')",
        (review_id, user['user_id'], reason),
    )
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'message': 'Review reported.'}), 201
