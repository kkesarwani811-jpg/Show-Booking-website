"""
Automated API, workflow, and security test suite for CineHub.

Guarantees complete isolation from the live `cinematic_pulse.db` database:
every test runs against a fresh temporary SQLite file via `tmp_path` and
CINEHUB_DB_PATH / create_app(db_path=..., start_scheduler=False).
"""
from __future__ import annotations

import os
from datetime import date, timedelta

import pytest

# Prevent app.py's module-level app initialization from running the scheduler
# during test collection.
os.environ['CINEHUB_DISABLE_SCHEDULER'] = '1'
os.environ['CINEHUB_AUTO_REFRESH_SHOWS'] = '0'

import db  # noqa: E402
from app import create_app  # noqa: E402


@pytest.fixture()
def app_ctx(tmp_path, monkeypatch):
    """Create a fresh Flask app wired to an isolated temporary SQLite DB."""
    temp_db = tmp_path / 'test_cinehub.db'
    monkeypatch.setenv('CINEHUB_DB_PATH', str(temp_db))
    monkeypatch.setenv('CINEHUB_DISABLE_SCHEDULER', '1')
    monkeypatch.setenv('CINEHUB_AUTO_REFRESH_SHOWS', '0')
    monkeypatch.setattr(db, 'DB_PATH', str(temp_db))

    flask_app = create_app(db_path=str(temp_db), start_scheduler=False)
    flask_app.config['TESTING'] = True
    yield flask_app, temp_db


@pytest.fixture()
def client(app_ctx):
    flask_app, _ = app_ctx
    return flask_app.test_client()


def register_user(client, name='Alice Viewer', email='alice@example.com', password='password123', referral_code=''):
    return client.post('/api/auth/register', json={
        'full_name': name,
        'email': email,
        'password': password,
        'referral_code': referral_code,
    })


def login_user(client, email, password):
    return client.post('/api/auth/login', json={'email': email, 'password': password})


def get_first_active_showtime(client):
    movies = client.get('/api/movies').get_json()
    assert movies, 'Expected seeded movies in temp DB'
    movie_id = movies[0]['movie_id']
    # Find any movie with an active showtime
    for m in movies:
        shows = client.get(f'/api/movies/{m["movie_id"]}/showtimes').get_json()
        if shows:
            return m['movie_id'], shows[0]['showtime_id']
    raise AssertionError('No active showtimes found in seeded temp DB')


# ---------------------------------------------------------------------------
# Page Rendering (Base Template Inheritance)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize('path', [
    '/',
    '/login',
    '/register',
    '/movie/1',
    '/movie-detail?movie_id=1',
    '/cinema-explorer',
    '/cinemas',
    '/search?q=Dune',
    '/pick-showtime?movie_id=1',
    '/select-seats?movie_id=1&showtime_id=1',
    '/food-snacks?movie_id=1&showtime_id=1&seats=A1',
    '/payment?movie_id=1&showtime_id=1&seats=A1',
    '/booking-history',
    '/digital-ticket',
    '/rewards',
])
def test_pages_render_with_base_template(client, path):
    res = client.get(path)
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert 'Plus+Jakarta+Sans' in html
    assert 'style.css' in html
    assert 'app_common.js' in html


# ---------------------------------------------------------------------------
# A. Authentication Tests
# ---------------------------------------------------------------------------
def test_register_login_me_logout_flow(client):
    # Guest /me returns 401
    assert client.get('/api/auth/me').status_code == 401

    # Register new user
    reg = register_user(client)
    assert reg.status_code == 201
    data = reg.get_json()
    assert data['success'] is True
    assert data['user']['email'] == 'alice@example.com'
    assert data['user']['reward_points'] == 50  # Welcome bonus

    # Duplicate email returns 409
    dup = register_user(client)
    assert dup.status_code == 409

    # /me works while logged in
    me = client.get('/api/auth/me')
    assert me.status_code == 200
    assert me.get_json()['authenticated'] is True

    # Logout clears session
    out = client.post('/api/auth/logout')
    assert out.status_code == 200
    assert client.get('/api/auth/me').status_code == 401

    # Wrong password rejected
    bad = login_user(client, 'alice@example.com', 'wrongpass')
    assert bad.status_code == 401

    # Valid login succeeds
    ok = login_user(client, 'alice@example.com', 'password123')
    assert ok.status_code == 200
    assert ok.get_json()['user']['email'] == 'alice@example.com'


def test_register_validation(client):
    assert register_user(client, name='A', email='bad', password='123').status_code == 400
    assert register_user(client, name='Valid Name', email='not-an-email', password='password123').status_code == 400
    assert register_user(client, name='Valid Name', email='ok@example.com', password='123').status_code == 400


# ---------------------------------------------------------------------------
# B. Movie, Cinema & Review Tests
# ---------------------------------------------------------------------------
def test_movies_listing_detail_and_search(client):
    res = client.get('/api/movies')
    assert res.status_code == 200
    movies = res.get_json()
    assert len(movies) >= 3

    first_id = movies[0]['movie_id']
    detail = client.get(f'/api/movies/{first_id}')
    assert detail.status_code == 200
    assert detail.get_json()['movie_id'] == first_id

    # Invalid movie ID returns 404
    assert client.get('/api/movies/999999').status_code == 404

    # Search filter works
    filtered = client.get('/api/movies?q=Dune').get_json()
    assert any('Dune' in m['title'] for m in filtered)

    # Cities & cinemas endpoints return seeded multi-city data
    cities = client.get('/api/cities').get_json()
    city_names = {c['city'] for c in cities}
    assert 'Mumbai' in city_names and 'Delhi' in city_names
    delhi_cinemas = client.get('/api/cinemas?city=Delhi').get_json()
    assert len(delhi_cinemas) >= 1
    assert all(c['city'].lower() == 'delhi' for c in delhi_cinemas)


def test_movie_reviews_and_rating_summary(client):
    movie_id = client.get('/api/movies').get_json()[0]['movie_id']
    # Unauthenticated review blocked
    assert client.post(f'/api/movies/{movie_id}/reviews', json={'rating': 5, 'review_text': 'Great film!'}).status_code == 401

    register_user(client, email='critic@example.com')
    post = client.post(f'/api/movies/{movie_id}/reviews', json={'rating': 5, 'review_text': 'Amazing cinematography!'})
    assert post.status_code == 201
    review_id = post.get_json()['review_id']

    # Duplicate review rejected
    dup = client.post(f'/api/movies/{movie_id}/reviews', json={'rating': 4, 'review_text': 'Second attempt'})
    assert dup.status_code == 409

    summary = client.get(f'/api/movies/{movie_id}/rating-summary').get_json()
    assert summary['total_reviews'] == 1
    assert summary['average_rating'] == 5.0

    helpful = client.post(f'/api/reviews/{review_id}/helpful')
    assert helpful.status_code == 200
    assert helpful.get_json()['helpful_count'] == 1

    report = client.post(f'/api/reviews/{review_id}/report', json={'reason': 'Test report'})
    assert report.status_code == 201


# ---------------------------------------------------------------------------
# C. Booking, Seat Locking & QR Verification Tests
# ---------------------------------------------------------------------------
def test_booking_lifecycle_and_duplicate_seat_prevention(app_ctx):
    flask_app, _ = app_ctx
    c1 = flask_app.test_client()
    c2 = flask_app.test_client()

    movie_id, showtime_id = get_first_active_showtime(c1)
    assert register_user(c1, name='User One', email='u1@example.com').status_code == 201
    assert register_user(c2, name='User Two', email='u2@example.com').status_code == 201

    # User 1 locks A1, A2
    lock1 = c1.post('/api/seats/lock', json={'showtime_id': showtime_id, 'seats': ['A1', 'A2']})
    assert lock1.status_code == 200
    assert lock1.get_json()['locked'] == ['A1', 'A2']

    # User 2 cannot lock A2 (409 Conflict)
    lock2 = c2.post('/api/seats/lock', json={'showtime_id': showtime_id, 'seats': ['A2', 'A3']})
    assert lock2.status_code == 409
    assert 'A2' in lock2.get_json()['locked_conflicts']

    # Invalid seat label rejected
    assert c1.post('/api/seats/lock', json={'showtime_id': showtime_id, 'seats': ['Z99']}).status_code == 400

    # Food catalog item
    food = c1.get('/api/food-items').get_json()
    food_id = food[0]['food_id']
    food_price = float(food[0]['price'])

    # Server ignores tampered client total_amount=1!
    booking_res = c1.post('/api/bookings', json={
        'movie_id': movie_id,
        'showtime_id': showtime_id,
        'seats': ['A1', 'A2'],
        'food_items': [{'food_id': food_id, 'quantity': 1}],
        'total_amount': 1.0,
    })
    assert booking_res.status_code == 201
    bdata = booking_res.get_json()
    expected_total = round(300.0 * 2 + 20.0 * 2 + food_price, 2)
    assert bdata['total_amount'] == expected_total
    booking_id = bdata['booking_id']

    # Payment failure leaves booking unpaid and returns 402
    fail_pay = c1.post('/api/payments/verify', json={
        'booking_id': booking_id,
        'payment_method': 'UPI',
        'simulate_failure': True,
    })
    assert fail_pay.status_code == 402

    # Valid payment confirms booking
    pay = c1.post('/api/payments/verify', json={
        'booking_id': booking_id,
        'payment_method': 'UPI',
        'idempotency_key': 'idem-key-1',
    })
    assert pay.status_code == 200
    pdata = pay.get_json()
    assert pdata['status'] == 'CONFIRMED'
    assert pdata['already_processed'] is False
    ticket_code = pdata['ticket_code']

    # Duplicate payment callback is idempotent (no double-charge, 0 extra points)
    pay_dup = c1.post('/api/payments/verify', json={
        'booking_id': booking_id,
        'payment_method': 'UPI',
        'idempotency_key': 'idem-key-1',
    })
    assert pay_dup.status_code == 200
    assert pay_dup.get_json()['already_processed'] is True
    assert pay_dup.get_json()['points_earned'] == 0

    # User 2 cannot book already-confirmed seat A1 (409 Conflict)
    conflict_book = c2.post('/api/bookings', json={
        'movie_id': movie_id,
        'showtime_id': showtime_id,
        'seats': ['A1'],
    })
    assert conflict_book.status_code == 409

    # QR ticket verification reports valid
    qr = c2.get(f'/api/tickets/verify/{ticket_code}')
    assert qr.status_code == 200
    assert qr.get_json()['valid'] is True

    # Invalid ticket code returns 404
    assert c2.get('/api/tickets/verify/NO-SUCH-CODE').status_code == 404

    # Cancel booking updates status & invalidates QR
    cancel = c1.post(f'/api/bookings/{booking_id}/cancel')
    assert cancel.status_code == 200
    assert cancel.get_json()['status'] == 'CANCELLED'
    assert c2.get(f'/api/tickets/verify/{ticket_code}').get_json()['valid'] is False

    # Re-cancelling returns 409
    assert c1.post(f'/api/bookings/{booking_id}/cancel').status_code == 409


def test_invalid_booking_and_payment_requests(client):
    assert client.post('/api/bookings', json={'movie_id': 1, 'showtime_id': 1, 'seats': ['A1']}).status_code == 401
    register_user(client, email='val@example.com')
    assert client.post('/api/bookings', json={'movie_id': 'bad', 'showtime_id': 1, 'seats': ['A1']}).status_code == 400
    assert client.post('/api/bookings', json={'movie_id': 9999, 'showtime_id': 1, 'seats': ['A1']}).status_code == 404
    assert client.post('/api/payments/verify', json={'booking_id': 1, 'payment_method': 'BITCOIN'}).status_code == 400


# ---------------------------------------------------------------------------
# D. Rewards, Redemption & Referrals Tests
# ---------------------------------------------------------------------------
def test_rewards_redemption_and_referrals(app_ctx):
    flask_app, temp_db = app_ctx
    c1 = flask_app.test_client()
    c2 = flask_app.test_client()

    r1 = register_user(c1, name='Referrer', email='ref@example.com').get_json()['user']
    r2 = register_user(c2, name='Referee', email='newbie@example.com').get_json()['user']

    # Cannot apply own referral code
    assert c1.post('/api/referrals', json={'referral_code': r1['referral_code']}).status_code == 400

    # Valid referral credits +50 pts to referee
    app_ref = c2.post('/api/referrals', json={'referral_code': r1['referral_code']})
    assert app_ref.status_code == 201
    assert c2.get(f'/api/users/{r2["user_id"]}/rewards').get_json()['points'] == 100

    # Cannot redeem twice
    assert c2.post('/api/referrals', json={'referral_code': r1['referral_code']}).status_code == 409

    # Insufficient points blocks redemption
    rewards = c2.get('/api/rewards').get_json()
    bronze_reward = next(r for r in rewards if r['minimum_tier'] == 'BRONZE')
    assert c2.post('/api/rewards/redeem', json={'reward_id': bronze_reward['reward_id']}).status_code == 400

    # Credit enough points in temp DB and verify redemption + duplicate guard
    conn = db.get_db_connection(str(temp_db))
    conn.execute('UPDATE users SET reward_points = 1000 WHERE user_id = ?', (r2['user_id'],))
    conn.commit()
    conn.close()

    redeem_ok = c2.post('/api/rewards/redeem', json={'reward_id': bronze_reward['reward_id']})
    assert redeem_ok.status_code == 201
    assert redeem_ok.get_json()['remaining_points'] == 1000 - bronze_reward['points_required']

    # Duplicate active redemption blocked (409)
    redeem_dup = c2.post(f'/api/rewards/{bronze_reward["reward_id"]}/redeem')
    assert redeem_dup.status_code == 409

    # Achievements & reward history respond cleanly
    assert c2.get(f'/api/users/{r2["user_id"]}/reward-history').status_code == 200
    badges = c2.get(f'/api/users/{r2["user_id"]}/achievements').get_json()
    assert len(badges) == 5


# ---------------------------------------------------------------------------
# E. Admin Dashboard, Showtimes & Legacy Bookings Tests
# ---------------------------------------------------------------------------
def test_admin_auth_crud_and_legacy_bookings(app_ctx):
    flask_app, temp_db = app_ctx
    guest = flask_app.test_client()
    user_c = flask_app.test_client()
    admin_c = flask_app.test_client()

    # Guest redirected to /login from /admin and gets 401 on admin APIs
    assert guest.get('/admin').status_code == 302
    assert guest.get('/api/admin/overview').status_code == 401

    # Normal user gets 403 on /admin and admin APIs
    u_data = register_user(user_c, name='Normal User', email='norm@example.com').get_json()['user']
    assert user_c.get('/admin').status_code == 403
    assert user_c.get('/api/admin/overview').status_code == 403
    assert user_c.post('/api/movies', json={'title': 'Blocked'}).status_code == 403

    # Admin logs in
    assert login_user(admin_c, 'admin@cinehub.com', 'admin123').status_code == 200
    assert admin_c.get('/admin').status_code == 200
    assert admin_c.get('/api/admin/overview').status_code == 200
    assert admin_c.get('/api/admin/rewards-stats').status_code == 200
    assert admin_c.get('/api/admin/catalog-stats').status_code == 200
    assert admin_c.get('/api/admin/catalog-status').status_code == 200

    # Create, update, delete movie
    created = admin_c.post('/api/movies', json={
        'title': 'Pytest Odyssey',
        'genre': 'Sci-Fi',
        'duration_mins': 135,
        'rating': 8.4,
        'description': 'Test movie entry.',
        'poster_url': 'https://example.com/poster.jpg',
        'trailer_url': 'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
        'status': 'NOW_SHOWING',
    })
    assert created.status_code == 201
    mid = created.get_json()['movie_id']
    assert created.get_json()['showtimes_created'] > 0

    upd = admin_c.put(f'/api/movies/{mid}', json={'rating': 9.1, 'status': 'NOW_SHOWING'})
    assert upd.status_code == 200
    assert upd.get_json()['movie']['rating'] == 9.1

    deleted = admin_c.delete(f'/api/movies/{mid}')
    assert deleted.status_code == 200
    assert deleted.get_json()['action'] == 'deleted'

    # Refresh upcoming showtimes is idempotent
    r1 = admin_c.post('/api/admin/refresh-showtimes', json={'days_ahead': 3})
    assert r1.status_code == 200
    assert r1.get_json()['status'] == 'success'
    r2 = admin_c.post('/api/admin/refresh-showtimes', json={'days_ahead': 3})
    assert r2.status_code == 200
    assert r2.get_json()['created'] == 0

    # Seed one legacy booking (user_id IS NULL) and one past showtime in temp DB
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    conn = db.get_db_connection(str(temp_db))
    conn.execute(
        "INSERT INTO showtimes (cinema_id, movie_id, theater_name, show_date, show_time, show_time_24, screen_type, price, status) "
        "VALUES (1, 1, 'CineMax IMAX Luxe', ?, '10:00 AM', '10:00', '2D', 250, 'ACTIVE')",
        (yesterday,),
    )
    cur = conn.execute(
        "INSERT INTO bookings (user_id, movie_id, showtime_id, seats_booked, total_amount, status, payment_status) "
        "VALUES (NULL, 1, 1, 'B1', 320.0, 'CONFIRMED', 'PAID')"
    )
    legacy_bid = cur.lastrowid
    conn.commit()
    conn.close()

    # Archive expires ONLY past screening and NEVER archives movies
    arch = admin_c.post('/api/admin/archive-shows')
    assert arch.status_code == 200
    assert arch.get_json()['expired_showtimes'] >= 1
    assert arch.get_json()['archived_movies'] == 0

    # Legacy booking hidden from normal user, visible to admin, assignable explicitly
    assert user_c.get(f'/api/users/{u_data["user_id"]}/bookings').get_json() == []
    assert user_c.get(f'/api/bookings/{legacy_bid}').status_code == 403

    legacy_list = admin_c.get('/api/admin/legacy-bookings').get_json()
    assert legacy_list['count'] == 1
    assert legacy_list['bookings'][0]['booking_id'] == legacy_bid

    assign = admin_c.post('/api/admin/legacy-bookings/assign', json={
        'booking_id': legacy_bid,
        'target_user_id': u_data['user_id'],
    })
    assert assign.status_code == 200
    assert assign.get_json()['migrated_count'] == 1
    assert len(user_c.get(f'/api/users/{u_data["user_id"]}/bookings').get_json()) == 1


# ---------------------------------------------------------------------------
# F. Security & Privacy Tests
# ---------------------------------------------------------------------------
def test_cross_user_privacy_and_sqli_safety(app_ctx):
    flask_app, _ = app_ctx
    c1 = flask_app.test_client()
    c2 = flask_app.test_client()

    u1 = register_user(c1, name='Private One', email='p1@example.com').get_json()['user']
    register_user(c2, name='Private Two', email='p2@example.com')

    movie_id, showtime_id = get_first_active_showtime(c1)
    b_res = c1.post('/api/bookings', json={'movie_id': movie_id, 'showtime_id': showtime_id, 'seats': ['C1']})
    assert b_res.status_code == 201
    bid = b_res.get_json()['booking_id']

    # User 2 cannot access User 1's booking detail, history, cancel, or rewards
    assert c2.get(f'/api/bookings/{bid}').status_code == 403
    assert c2.post(f'/api/bookings/{bid}/cancel').status_code == 403
    assert c2.get(f'/api/users/{u1["user_id"]}/bookings').status_code == 403
    assert c2.get(f'/api/users/{u1["user_id"]}/rewards').status_code == 403
    assert c2.get(f'/api/users/{u1["user_id"]}/reward-history').status_code == 403
    assert c2.get(f'/api/users/{u1["user_id"]}/achievements').status_code == 403

    # SQL injection payload safely treated as literal string
    sqli = c1.get("/api/movies?q=' OR '1'='1")
    assert sqli.status_code == 200
    assert sqli.get_json() == []

    # Unknown API endpoint returns clean JSON 404
    nf = c1.get('/api/does-not-exist')
    assert nf.status_code == 404
    assert nf.is_json
