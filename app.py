from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import uuid
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from urllib.parse import parse_qs, urlparse

from flask import Flask, jsonify, redirect, render_template, request, session, url_for
from flask_apscheduler import APScheduler
from flask_cors import CORS
from werkzeug.security import check_password_hash, generate_password_hash

from services.movie_sync import (
    archive_expired_shows,
    generate_initial_showtimes_for_movie,
    refresh_upcoming_showtimes,
    sync_tmdb_catalog,
)

# ---------------------------------------------------------------------------
# Configuration & Constants
# ---------------------------------------------------------------------------
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cinematic_pulse.db')

LOCK_TTL_MINUTES = 7
CONVENIENCE_FEE_PER_SEAT = 20.0
TOTAL_SEATS_PER_SHOW = 62  # Rows A(8)+B(10)+C(10)+D(12)+E(12)+F(10)

SEAT_TIERS = {
    'A': {'type': 'Standard', 'price': 300.0, 'count': 8},
    'B': {'type': 'Standard', 'price': 300.0, 'count': 10},
    'C': {'type': 'Executive', 'price': 380.0, 'count': 10},
    'D': {'type': 'Executive', 'price': 380.0, 'count': 12},
    'E': {'type': 'Premium', 'price': 450.0, 'count': 12},
    'F': {'type': 'Premium', 'price': 450.0, 'count': 10},
}

TIER_ORDER = ['BRONZE', 'SILVER', 'GOLD', 'PLATINUM']
TIER_RULES = [
    {'name': 'PLATINUM', 'min_points': 2500, 'multiplier': 1.50, 'next_tier': None},
    {'name': 'GOLD',     'min_points': 1200, 'multiplier': 1.25, 'next_tier': 'PLATINUM', 'next_min': 2500},
    {'name': 'SILVER',   'min_points': 500,  'multiplier': 1.10, 'next_tier': 'GOLD',     'next_min': 1200},
    {'name': 'BRONZE',   'min_points': 0,    'multiplier': 1.00, 'next_tier': 'SILVER',   'next_min': 500},
]

PROMO_CODES = {
    'CINE100': {'type': 'flat',      'value': 100.0, 'min_subtotal': 300.0, 'label': '₹100 off tickets & snacks'},
    'FIRST50': {'type': 'percent',   'value': 50.0,  'max_discount': 150.0, 'min_subtotal': 200.0, 'label': '50% off up to ₹150'},
    'SNACK50': {'type': 'food_flat', 'value': 50.0,  'min_food': 150.0,     'label': '₹50 off snacks order'},
}

ACHIEVEMENT_DEFS = [
    {'badge_key': 'FIRST_BOOKING',  'title': 'First Ticket',   'desc': 'Complete your first confirmed movie booking', 'target': 1},
    {'badge_key': 'SNACK_LOVER',    'title': 'Snack Lover',    'desc': 'Order cinema snacks with your tickets',       'target': 1},
    {'badge_key': 'MOVIE_BUFF',     'title': 'Movie Buff',     'desc': 'Book 3 or more confirmed screenings',         'target': 3},
    {'badge_key': 'CRITIC',         'title': 'Cinema Critic',  'desc': 'Post your first verified or public review',   'target': 1},
    {'badge_key': 'REFERRAL_STAR',  'title': 'Social Star',    'desc': 'Invite a friend who signs up with your code', 'target': 1},
]

SUPPORTED_PAYMENT_METHODS = {'UPI', 'CARD', 'WALLET', 'NETBANKING'}

app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY') or 'dev-cinehub-secret-change-in-production'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
CORS(app, supports_credentials=True)


class SchedulerConfig:
    SCHEDULER_API_ENABLED = False


app.config.from_object(SchedulerConfig())
scheduler = APScheduler()
scheduler.init_app(app)


# ---------------------------------------------------------------------------
# Database Helpers & Safe Schema Migrations
# ---------------------------------------------------------------------------
def get_db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    conn.execute('PRAGMA journal_mode = WAL')
    return conn


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {r[1] for r in conn.execute(f'PRAGMA table_info({table_name})').fetchall()}


def _safe_add_column(conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
    cols = _table_columns(conn, table)
    if cols and col not in cols:
        conn.execute(f'ALTER TABLE {table} ADD COLUMN {col} {ddl}')


def _parse_booked_seats(seats_booked_str: str) -> list[str]:
    if not seats_booked_str:
        return []
    raw = str(seats_booked_str).strip()
    if raw.startswith('['):
        try:
            return [str(s).strip().upper() for s in json.loads(raw) if str(s).strip()]
        except (json.JSONDecodeError, ValueError):
            pass
    return [s.strip().upper() for s in raw.split(',') if s.strip()]


def _is_valid_seat(seat_label: str) -> bool:
    if not seat_label or len(seat_label) < 2:
        return False
    row = seat_label[0].upper()
    cfg = SEAT_TIERS.get(row)
    if not cfg:
        return False
    num_part = seat_label[1:]
    if not num_part.isdigit():
        return False
    num = int(num_part)
    return 1 <= num <= cfg['count']


def _seat_price(seat_label: str) -> float:
    return SEAT_TIERS[seat_label[0].upper()]['price']


def _format_duration(minutes: int | None) -> str:
    if not minutes or minutes <= 0:
        return '2h 20m'
    return f'{minutes // 60}h {minutes % 60:02d}m'


def _parse_duration_mins(duration_val) -> int:
    if isinstance(duration_val, int):
        return max(1, duration_val)
    s = str(duration_val or '').strip()
    if s.isdigit():
        return max(1, int(s))
    m_hr = re.search(r'(\d+)\s*h', s, re.I)
    m_min = re.search(r'(\d+)\s*m', s, re.I)
    total = (int(m_hr.group(1)) * 60 if m_hr else 0) + (int(m_min.group(1)) if m_min else 0)
    return total if total > 0 else 140


def _to_youtube_embed(url: str) -> str:
    if not url:
        return ''
    url = url.strip()
    if 'youtube.com/embed/' in url:
        return url
    parsed = urlparse(url)
    if 'youtu.be' in parsed.netloc:
        vid = parsed.path.strip('/')
        if vid:
            return f'https://www.youtube.com/embed/{vid}'
    if 'youtube.com' in parsed.netloc:
        qs = parse_qs(parsed.query)
        vid = qs.get('v', [None])[0]
        if vid:
            return f'https://www.youtube.com/embed/{vid}'
    return url


def _is_hashed_password(pw: str) -> bool:
    return bool(pw) and (pw.startswith('scrypt:') or pw.startswith('pbkdf2:') or pw.startswith('argon2:'))


def _generate_referral_code(full_name: str, user_id: int | None = None) -> str:
    clean = re.sub(r'[^A-Za-z]', '', full_name or 'USER').upper()[:4] or 'USER'
    suffix = str(user_id) if user_id else secrets.token_hex(2).upper()
    return f'CINE{clean}{suffix}'


def _generate_ticket_code(booking_id: int) -> str:
    return f'CH-{booking_id}-{secrets.token_hex(3).upper()}'


def _normalize_food_row(row) -> dict:
    d = dict(row)
    food_id = d.get('food_id', d.get('item_id'))
    title = d.get('title') or d.get('name') or 'Snack Item'
    return {
        'food_id': food_id,
        'item_id': food_id,
        'title': title,
        'name': title,
        'category': d.get('category') or 'Snacks',
        'description': d.get('description') or 'Freshly prepared at the CineHub concession counter.',
        'price': float(d.get('price') or 0),
        'image_url': d.get('image_url') or 'https://images.unsplash.com/photo-1578849278619-e73505e9610f?w=500',
        'is_combo': bool(d.get('is_combo', 0)),
        'badge': d.get('badge') or '',
    }


def init_all_dbs() -> None:
    conn = get_db_connection()

    # Core tables (safe CREATE IF NOT EXISTS — never destroys existing data)
    conn.execute('''
        CREATE TABLE IF NOT EXISTS users (
            user_id         INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name       TEXT NOT NULL,
            email           TEXT UNIQUE NOT NULL,
            password        TEXT NOT NULL,
            reward_points   INTEGER DEFAULT 0,
            referral_code   TEXT,
            role            TEXT DEFAULT 'user',
            birthday        TEXT,
            last_login_date TEXT,
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS movies (
            movie_id      INTEGER PRIMARY KEY AUTOINCREMENT,
            title         TEXT NOT NULL,
            poster_url    TEXT,
            genre         TEXT,
            duration      TEXT,
            duration_mins INTEGER,
            rating        REAL,
            trailer_url   TEXT,
            description   TEXT,
            status        TEXT DEFAULT 'NOW_SHOWING',
            tmdb_id       INTEGER,
            release_date  TEXT
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS cinemas (
            cinema_id       INTEGER PRIMARY KEY AUTOINCREMENT,
            cinema_name     TEXT NOT NULL,
            city            TEXT NOT NULL,
            area            TEXT NOT NULL,
            latitude        REAL NOT NULL,
            longitude       REAL NOT NULL,
            address         TEXT NOT NULL,
            rating          REAL NOT NULL,
            distance_km     REAL NOT NULL,
            formats         TEXT NOT NULL,
            facilities      TEXT NOT NULL,
            premium_seating INTEGER DEFAULT 1,
            parking         INTEGER DEFAULT 1,
            starting_price  REAL NOT NULL,
            badge           TEXT,
            screens_count   INTEGER NOT NULL,
            image_url       TEXT NOT NULL
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS showtimes (
            showtime_id  INTEGER PRIMARY KEY AUTOINCREMENT,
            cinema_id    INTEGER,
            movie_id     INTEGER,
            theater_name TEXT,
            show_date    TEXT,
            show_time    TEXT,
            show_time_24 TEXT,
            screen_type  TEXT DEFAULT 'Standard 2D',
            price        REAL,
            status       TEXT DEFAULT 'ACTIVE'
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS bookings (
            booking_id       INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id          INTEGER,
            movie_id         INTEGER,
            showtime_id      INTEGER,
            seats_booked     TEXT,
            total_amount     REAL,
            discount_applied REAL DEFAULT 0,
            promo_code       TEXT,
            status           TEXT DEFAULT 'PENDING',
            payment_status   TEXT DEFAULT 'PENDING',
            ticket_code      TEXT,
            group_code       TEXT,
            created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at       TIMESTAMP
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS food_items (
            food_id     INTEGER PRIMARY KEY AUTOINCREMENT,
            category    TEXT NOT NULL,
            title       TEXT NOT NULL,
            description TEXT,
            price       REAL NOT NULL,
            image_url   TEXT,
            is_combo    INTEGER DEFAULT 0,
            badge       TEXT DEFAULT ''
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS booking_food (
            order_id       INTEGER PRIMARY KEY AUTOINCREMENT,
            booking_id     INTEGER NOT NULL,
            food_id        INTEGER,
            item_name      TEXT NOT NULL,
            quantity       INTEGER NOT NULL,
            unit_price     REAL NOT NULL,
            total_price    REAL NOT NULL,
            pickup_counter TEXT DEFAULT 'Counter C-03',
            order_status   TEXT DEFAULT 'CONFIRMED',
            created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS payments (
            payment_id      INTEGER PRIMARY KEY AUTOINCREMENT,
            booking_id      INTEGER NOT NULL,
            payment_gateway TEXT NOT NULL,
            payment_method  TEXT,
            transaction_ref TEXT UNIQUE NOT NULL,
            idempotency_key TEXT,
            amount          REAL NOT NULL,
            payment_status  TEXT DEFAULT 'SUCCESS',
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS seat_locks (
            lock_id     INTEGER PRIMARY KEY AUTOINCREMENT,
            showtime_id INTEGER NOT NULL,
            seat_number TEXT NOT NULL,
            user_id     INTEGER NOT NULL,
            expires_at  TIMESTAMP NOT NULL,
            UNIQUE (showtime_id, seat_number)
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS rewards (
            reward_id       INTEGER PRIMARY KEY AUTOINCREMENT,
            title           TEXT NOT NULL,
            description     TEXT,
            points_required INTEGER NOT NULL,
            reward_type     TEXT NOT NULL,
            reward_value    REAL NOT NULL,
            minimum_tier    TEXT DEFAULT 'BRONZE',
            active          INTEGER DEFAULT 1
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS user_rewards (
            user_reward_id  INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id         INTEGER NOT NULL,
            reward_id       INTEGER NOT NULL,
            points_spent    INTEGER NOT NULL,
            redemption_code TEXT UNIQUE NOT NULL,
            status          TEXT DEFAULT 'ACTIVE',
            claimed_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            used_at         TIMESTAMP
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS reward_transactions (
            transaction_id   INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id          INTEGER NOT NULL,
            points           INTEGER NOT NULL,
            transaction_type TEXT NOT NULL,
            reason           TEXT NOT NULL,
            reference_type   TEXT,
            reference_id     INTEGER,
            created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS user_achievements (
            achievement_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id        INTEGER NOT NULL,
            badge_key      TEXT NOT NULL,
            unlocked_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (user_id, badge_key)
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS referrals (
            referral_id        INTEGER PRIMARY KEY AUTOINCREMENT,
            referrer_id        INTEGER NOT NULL,
            referee_email      TEXT NOT NULL,
            referee_user_id    INTEGER,
            referral_code_used TEXT,
            reward_awarded     INTEGER DEFAULT 0,
            status             TEXT DEFAULT 'PENDING',
            created_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS reviews (
            review_id        INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id          INTEGER NOT NULL,
            movie_id         INTEGER NOT NULL,
            rating           INTEGER NOT NULL,
            review_text      TEXT NOT NULL,
            is_spoiler       INTEGER DEFAULT 0,
            status           TEXT DEFAULT 'PUBLISHED',
            created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS review_helpful_votes (
            vote_id    INTEGER PRIMARY KEY AUTOINCREMENT,
            review_id  INTEGER NOT NULL,
            user_id    INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (review_id, user_id)
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS review_reports (
            report_id  INTEGER PRIMARY KEY AUTOINCREMENT,
            review_id  INTEGER NOT NULL,
            user_id    INTEGER NOT NULL,
            reason     TEXT NOT NULL,
            status     TEXT DEFAULT 'OPEN',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    conn.execute('''
        CREATE TABLE IF NOT EXISTS wishlist (
            wishlist_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL,
            movie_id    INTEGER NOT NULL,
            added_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (user_id, movie_id)
        )
    ''')

    # Safe column additions for existing databases
    _safe_add_column(conn, 'users', 'role', "TEXT DEFAULT 'user'")
    _safe_add_column(conn, 'users', 'referral_code', 'TEXT')
    _safe_add_column(conn, 'users', 'birthday', 'TEXT')
    _safe_add_column(conn, 'users', 'last_login_date', 'TEXT')
    _safe_add_column(conn, 'users', 'created_at', 'TIMESTAMP')

    _safe_add_column(conn, 'movies', 'duration', "TEXT DEFAULT '2h 30m'")
    _safe_add_column(conn, 'movies', 'duration_mins', 'INTEGER')
    _safe_add_column(conn, 'movies', 'status', "TEXT DEFAULT 'NOW_SHOWING'")
    _safe_add_column(conn, 'movies', 'tmdb_id', 'INTEGER')
    _safe_add_column(conn, 'movies', 'description', 'TEXT')
    _safe_add_column(conn, 'movies', 'release_date', 'TEXT')
    _safe_add_column(conn, 'movies', 'manual_archive', 'INTEGER DEFAULT 0')

    _safe_add_column(conn, 'showtimes', 'cinema_id', 'INTEGER')
    _safe_add_column(conn, 'showtimes', 'screen_type', "TEXT DEFAULT 'Standard 2D'")
    _safe_add_column(conn, 'showtimes', 'show_date', 'TEXT')
    _safe_add_column(conn, 'showtimes', 'show_time_24', 'TEXT')
    _safe_add_column(conn, 'showtimes', 'status', "TEXT DEFAULT 'ACTIVE'")

    _safe_add_column(conn, 'bookings', 'user_id', 'INTEGER')
    _safe_add_column(conn, 'bookings', 'discount_applied', 'REAL DEFAULT 0')
    _safe_add_column(conn, 'bookings', 'promo_code', 'TEXT')
    _safe_add_column(conn, 'bookings', 'payment_status', "TEXT DEFAULT 'PENDING'")
    _safe_add_column(conn, 'bookings', 'ticket_code', 'TEXT')
    _safe_add_column(conn, 'bookings', 'updated_at', 'TIMESTAMP')

    _safe_add_column(conn, 'payments', 'payment_method', 'TEXT')
    _safe_add_column(conn, 'payments', 'idempotency_key', 'TEXT')
    _safe_add_column(conn, 'payments', 'created_at', 'TIMESTAMP')

    _safe_add_column(conn, 'referrals', 'referee_user_id', 'INTEGER')
    _safe_add_column(conn, 'referrals', 'referral_code_used', 'TEXT')
    _safe_add_column(conn, 'referrals', 'reward_awarded', 'INTEGER DEFAULT 0')

    _safe_add_column(conn, 'reviews', 'created_at', 'TIMESTAMP')
    _safe_add_column(conn, 'reviews', 'is_spoiler', 'INTEGER DEFAULT 0')
    _safe_add_column(conn, 'reviews', 'status', "TEXT DEFAULT 'PUBLISHED'")

    # Indexes for fast queries & integrity
    conn.execute('CREATE INDEX IF NOT EXISTS idx_seat_locks_showtime ON seat_locks (showtime_id, expires_at)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_bookings_showtime_status ON bookings (showtime_id, status)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_bookings_user ON bookings (user_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_showtimes_movie_date ON showtimes (movie_id, show_date)')
    conn.execute('''
        CREATE UNIQUE INDEX IF NOT EXISTS idx_showtimes_unique_slot
        ON showtimes (cinema_id, movie_id, show_date, show_time_24)
        WHERE cinema_id IS NOT NULL AND show_date IS NOT NULL AND show_time_24 IS NOT NULL
    ''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_reward_txns_user ON reward_transactions (user_id)')

    # One-time safe recovery of real theatrical releases that the old
    # archive_expired_shows() job auto-archived when November slots expired.
    # Never overrides movies manually archived by an admin (manual_archive = 1).
    auto_archived_titles = (
        'Avatar: The Way of Water',
        'Kalki 2898 AD',
        'Stree 2: Sarkate Ka Aatank',
        'Singham Again',
        'Devara: Part 1',
        'Deadpool & Wolverine',
        'Gladiator II',
    )
    ph_t = ','.join('?' for _ in auto_archived_titles)
    conn.execute(
        f"""UPDATE movies SET status = 'NOW_SHOWING'
            WHERE status = 'ARCHIVED'
              AND COALESCE(manual_archive, 0) = 0
              AND title IN ({ph_t})""",
        auto_archived_titles,
    )
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_users_referral_code ON users (referral_code) WHERE referral_code IS NOT NULL')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_idempotency ON payments (idempotency_key) WHERE idempotency_key IS NOT NULL')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_user_ach_unique ON user_achievements (user_id, badge_key)')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_review_votes_unique ON review_helpful_votes (review_id, user_id)')

    # Backfill ticket codes & payment_status for existing confirmed bookings (no data deleted!)
    unassigned = conn.execute("SELECT booking_id, status FROM bookings WHERE ticket_code IS NULL OR ticket_code = ''").fetchall()
    for b in unassigned:
        st = (b['status'] or '').upper()
        pstat = 'PAID' if st == 'CONFIRMED' else ('REFUNDED' if st == 'CANCELLED' else 'PENDING')
        conn.execute(
            'UPDATE bookings SET ticket_code = ?, payment_status = ? WHERE booking_id = ?',
            (_generate_ticket_code(b['booking_id']), pstat, b['booking_id'])
        )

    # Backfill referral codes for existing users
    users_missing_ref = conn.execute("SELECT user_id, full_name FROM users WHERE referral_code IS NULL OR referral_code = ''").fetchall()
    for u in users_missing_ref:
        conn.execute(
            "UPDATE users SET referral_code = ?, role = COALESCE(NULLIF(role, ''), 'user') WHERE user_id = ?",
            (_generate_referral_code(u['full_name'], u['user_id']), u['user_id'])
        )

    # Ensure movies have consistent duration text if duration_mins exists
    conn.execute("UPDATE movies SET status = 'NOW_SHOWING' WHERE status IS NULL OR status = ''")
    for m in conn.execute("SELECT movie_id, duration, duration_mins FROM movies").fetchall():
        if not m['duration'] and m['duration_mins']:
            conn.execute('UPDATE movies SET duration = ? WHERE movie_id = ?', (_format_duration(m['duration_mins']), m['movie_id']))
        elif m['duration'] and not m['duration_mins']:
            conn.execute('UPDATE movies SET duration_mins = ? WHERE movie_id = ?', (_parse_duration_mins(m['duration']), m['movie_id']))

    # Seed minimal defaults ONLY when tables are completely empty
    if conn.execute('SELECT COUNT(*) FROM movies').fetchone()[0] == 0:
        conn.executemany('''
            INSERT INTO movies (title, poster_url, genre, duration, duration_mins, rating, trailer_url, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'NOW_SHOWING')
        ''', [
            ('Dune: Part Two', 'https://image.tmdb.org/t/p/w500/1pdfLvkbY9ohJlCjQH2CZjjYVvJ.jpg', 'Sci-Fi / Adventure', '2h 46m', 166, 8.9, 'https://www.youtube.com/embed/Way9Dexny3w'),
            ('Interstellar', 'https://image.tmdb.org/t/p/w500/gEU2QniE6E77NI6lCU6MxlNBvIx.jpg', 'Sci-Fi / Drama', '2h 49m', 169, 8.7, 'https://www.youtube.com/embed/zSWdZVtXT7E'),
            ('Oppenheimer', 'https://image.tmdb.org/t/p/w500/8Gxv8gSFCU0XGDykEGv7zR1n2ua.jpg', 'Biography / Drama', '3h 00m', 180, 8.9, 'https://www.youtube.com/embed/uYPbbksJxIg'),
        ])

    if conn.execute('SELECT COUNT(*) FROM cinemas').fetchone()[0] == 0:
        conn.executemany('''
            INSERT INTO cinemas (cinema_name, city, area, latitude, longitude, address, rating, distance_km, formats, facilities, premium_seating, parking, starting_price, badge, screens_count, image_url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', [
            ('CineMax IMAX Luxe', 'Mumbai', 'Lower Parel', 18.9950, 72.8258, 'High Street Phoenix, Lower Parel, Mumbai', 4.9, 1.8, '["IMAX","4DX","Dolby Atmos","3D"]', '["Premium Seating","Recliner Seats","Dolby Atmos","Parking","Food Court"]', 1, 1, 280, '✦ PREMIUM EXPERIENCE', 6, 'https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?w=700'),
            ('PVR ICON Gold', 'Mumbai', 'Andheri West', 19.1363, 72.8311, 'Infinity Mall, Andheri West, Mumbai', 4.8, 3.4, '["Dolby Atmos","4DX","3D","2D"]', '["Recliner Seats","Dolby Atmos","Parking","Food Court"]', 1, 1, 320, '🏆 TOP RATED', 8, 'https://images.unsplash.com/photo-1517604931442-7e0c8ed2963c?w=700'),
        ])

    if conn.execute('SELECT COUNT(*) FROM showtimes').fetchone()[0] == 0:
        today_str = date.today().isoformat()
        conn.executemany('''
            INSERT INTO showtimes (cinema_id, movie_id, theater_name, show_date, show_time, show_time_24, screen_type, price, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE')
        ''', [
            (1, 1, 'CineMax IMAX Luxe', today_str, '01:30 PM', '13:30', 'IMAX 3D', 400),
            (1, 1, 'CineMax IMAX Luxe', today_str, '07:00 PM', '19:00', 'IMAX 3D (Prime)', 450),
            (2, 1, 'PVR ICON Gold',     today_str, '04:30 PM', '16:30', '4DX 3D', 420),
        ])

    if conn.execute('SELECT COUNT(*) FROM food_items').fetchone()[0] == 0:
        conn.executemany('''
            INSERT INTO food_items (category, title, description, price, image_url, is_combo, badge)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', [
            ('Popcorn', 'Large Butter Popcorn', 'Freshly popped golden butter popcorn.', 250, 'https://images.unsplash.com/photo-1578849278619-e73505e9610f?w=500', 0, 'Popular'),
            ('Drinks', 'Chilled Cola (Large)', 'Ice-cold fountain beverage.', 150, 'https://images.unsplash.com/photo-1622483767028-3f66f32aef97?w=500', 0, ''),
            ('Snacks', 'Cheese Nachos Supreme', 'Crispy nachos with warm jalapeno cheese dip.', 220, 'https://images.unsplash.com/photo-1582169226686-4f4c2e5b88c3?w=500', 0, 'Bestseller'),
        ])

    if conn.execute('SELECT COUNT(*) FROM rewards').fetchone()[0] == 0:
        conn.executemany('''
            INSERT INTO rewards (title, description, points_required, reward_type, reward_value, minimum_tier, active)
            VALUES (?, ?, ?, ?, ?, ?, 1)
        ''', [
            ('₹50 OFF',     'Get ₹50 flat discount on your next booking.',    500,  'DISCOUNT',    50.0,  'BRONZE'),
            ('₹100 OFF',    'Save ₹100 on any prime-time screening.',         900,  'DISCOUNT',    100.0, 'SILVER'),
            ('₹150 OFF',    'Exclusive ₹150 discount for loyal fans.',        1250, 'DISCOUNT',    150.0, 'GOLD'),
            ('₹300 OFF',    '₹300 off IMAX and Recliner tickets.',            2000, 'DISCOUNT',    300.0, 'GOLD'),
            ('FREE TICKET', 'Complimentary pass valid on standard shows.',    3000, 'FREE_TICKET', 350.0, 'PLATINUM'),
        ])

    # Seed multi-city cinemas idempotently (preserves all existing Mumbai rows)
    extra_city_cinemas = [
        # Delhi
        ("PVR Director's Cut", 'Delhi', 'Vasant Kunj', 28.5403, 77.1558, 'Ambience Mall, Nelson Mandela Marg, Vasant Kunj, New Delhi', 4.9, 2.3, '["IMAX","Dolby Atmos","4DX","3D"]', '["Premium Seating","Recliner Seats","Dolby Atmos","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 350, '✦ LUXURY LOUNGE', 9, 'https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?w=700'),
        ('INOX Insignia Epicuria', 'Delhi', 'Nehru Place', 28.5504, 77.2512, 'Epicuria Mall, Nehru Place Metro, New Delhi', 4.8, 3.8, '["Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Dolby Atmos","Parking","Food Court"]', 1, 1, 300, '🏆 TOP RATED', 6, 'https://images.unsplash.com/photo-1517604931442-7e0c8ed2963c?w=700'),
        ('Cinepolis DLF Avenue', 'Delhi', 'Saket', 28.5284, 77.2169, 'DLF Avenue Mall, Press Enclave Rd, Saket, New Delhi', 4.7, 4.9, '["IMAX","4DX","Dolby Atmos","3D","2D"]', '["Premium Seating","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 240, '🔥 MOST POPULAR', 8, 'https://images.unsplash.com/photo-1595769816263-9b910be24d5f?w=700'),
        ('PVR Priya IMAX', 'Delhi', 'Vasant Vihar', 28.5579, 77.1636, 'Basant Lok Community Centre, Vasant Vihar, New Delhi', 4.6, 5.6, '["IMAX","Dolby Atmos","2D"]', '["Premium Seating","Food Court","Wheelchair Accessible"]', 1, 1, 220, '✦ ICONIC IMAX', 4, 'https://images.unsplash.com/photo-1524712245354-2c4e5e7121c0?w=700'),
        # Pune
        ('Cinepolis Seasons Mall', 'Pune', 'Magarpatta', 18.5196, 73.9314, 'Seasons Mall, Magarpatta City, Hadapsar, Pune', 4.7, 2.5, '["IMAX","4DX","Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 240, '🔥 MOST POPULAR', 12, 'https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?w=700'),
        ('PVR Pavilion Mall', 'Pune', 'Shivajinagar', 18.5332, 73.8297, 'The Pavilion Mall, Senapati Bapat Rd, Pune', 4.8, 3.2, '["Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Dolby Atmos","Parking","Food Court"]', 1, 1, 280, '🏆 TOP RATED', 6, 'https://images.unsplash.com/photo-1517604931442-7e0c8ed2963c?w=700'),
        ('INOX Bund Garden', 'Pune', 'Bund Garden', 18.5382, 73.8768, 'Bund Garden Road, Sangamvadi, Pune', 4.5, 4.4, '["3D","2D","Dolby Atmos"]', '["Parking","Food Court","Wheelchair Accessible"]', 0, 1, 190, 'VALUE PICK', 5, 'https://images.unsplash.com/photo-1507676184212-d03ab07a01bf?w=700'),
        # Bengaluru
        ('PVR IMAX Orion Mall', 'Bengaluru', 'Rajajinagar', 13.0110, 77.5549, 'Orion Mall, Brigade Gateway, Rajajinagar, Bengaluru', 4.9, 2.1, '["IMAX","4DX","Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Dolby Atmos","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 300, '✦ PREMIUM IMAX', 11, 'https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?w=700'),
        ('INOX Megaplex Mall of Asia', 'Bengaluru', 'Hebbal', 13.0706, 77.5906, 'Phoenix Mall of Asia, Bellary Rd, Hebbal, Bengaluru', 4.8, 4.5, '["IMAX","Dolby Atmos","4DX","3D"]', '["Premium Seating","Recliner Seats","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 280, '🏆 TOP RATED', 14, 'https://images.unsplash.com/photo-1595769816263-9b910be24d5f?w=700'),
        ('Cinepolis Nexus Shantiniketan', 'Bengaluru', 'Whitefield', 12.9896, 77.7282, 'Nexus Shantiniketan Mall, Whitefield, Bengaluru', 4.6, 6.2, '["Dolby Atmos","3D","2D"]', '["Premium Seating","Parking","Food Court"]', 1, 1, 210, '🔥 MOST POPULAR', 6, 'https://images.unsplash.com/photo-1524712245354-2c4e5e7121c0?w=700'),
        # Hyderabad
        ('AMB Cinemas Gachibowli', 'Hyderabad', 'Gachibowli', 17.4582, 78.3638, 'Sarath City Capital Mall, Kondapur, Gachibowli, Hyderabad', 4.9, 2.0, '["Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Dolby Atmos","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 250, '🏆 TOP RATED', 7, 'https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?w=700'),
        ('Prasads Multiplex IMAX', 'Hyderabad', 'Necklace Road', 17.4126, 78.4659, 'NTR Gardens, Necklace Road, Hyderabad', 4.7, 3.6, '["IMAX","Dolby Atmos","3D","2D"]', '["Parking","Food Court","Wheelchair Accessible"]', 1, 1, 200, '✦ ICONIC SCREEN', 6, 'https://images.unsplash.com/photo-1517604931442-7e0c8ed2963c?w=700'),
        ('PVR Next Galleria', 'Hyderabad', 'Panjagutta', 17.4275, 78.4508, 'Next Galleria Mall, Panjagutta, Hyderabad', 4.6, 4.8, '["4DX","Dolby Atmos","3D","2D"]', '["Premium Seating","Parking","Food Court"]', 1, 1, 220, '🔥 MOST POPULAR', 8, 'https://images.unsplash.com/photo-1595769816263-9b910be24d5f?w=700'),
        # Chennai
        ('Sathyam Cinemas', 'Chennai', 'Royapettah', 13.0554, 80.2584, '8 Thiruvika Rd, Royapettah, Chennai', 4.9, 1.9, '["Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Dolby Atmos","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 190, '🏆 LEGENDARY', 6, 'https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?w=700'),
        ('Palazzo Nexus Vijaya', 'Chennai', 'Vadapalani', 13.0507, 80.2102, 'Nexus Vijaya Mall, Arcot Rd, Vadapalani, Chennai', 4.8, 3.7, '["IMAX","Dolby Atmos","3D","2D"]', '["Premium Seating","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 240, '✦ IMAX EXPERIENCE', 9, 'https://images.unsplash.com/photo-1517604931442-7e0c8ed2963c?w=700'),
        ('PVR Grand Galada', 'Chennai', 'Pallavaram', 12.9675, 80.1492, 'Grand Galada Centre Mall, GST Rd, Pallavaram, Chennai', 4.5, 6.0, '["Dolby Atmos","2D","3D"]', '["Parking","Food Court"]', 0, 1, 160, 'VALUE PICK', 5, 'https://images.unsplash.com/photo-1507676184212-d03ab07a01bf?w=700'),
        # Kolkata
        ('INOX South City Mall', 'Kolkata', 'Jadavpur', 22.5015, 88.3614, 'South City Mall, Prince Anwar Shah Rd, Kolkata', 4.8, 2.4, '["IMAX","Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 250, '🏆 TOP RATED', 6, 'https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?w=700'),
        ('PVR Mani Square', 'Kolkata', 'Kankurgachi', 22.5771, 88.4017, 'Mani Square Mall, EM Bypass, Kankurgachi, Kolkata', 4.6, 3.9, '["4DX","Dolby Atmos","3D","2D"]', '["Premium Seating","Parking","Food Court"]', 1, 1, 220, '🔥 MOST POPULAR', 4, 'https://images.unsplash.com/photo-1595769816263-9b910be24d5f?w=700'),
        ('Cinepolis Acropolis', 'Kolkata', 'Kasba', 22.5150, 88.3935, 'Acropolis Mall, Rajdanga Main Rd, Kasba, Kolkata', 4.5, 4.7, '["Dolby Atmos","3D","2D"]', '["Parking","Food Court","Wheelchair Accessible"]', 0, 1, 180, 'VALUE PICK', 4, 'https://images.unsplash.com/photo-1524712245354-2c4e5e7121c0?w=700'),
        # Thane
        ('INOX Korum Mall', 'Thane', 'Eastern Express Hwy', 19.2059, 72.9652, 'Korum Mall, Mangal Pandey Rd, Thane West', 4.7, 2.1, '["Dolby Atmos","4DX","3D","2D"]', '["Premium Seating","Recliner Seats","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 230, '🔥 MOST POPULAR', 6, 'https://images.unsplash.com/photo-1517604931442-7e0c8ed2963c?w=700'),
        ('PVR R Mall Thane', 'Thane', 'Ghodbunder Rd', 19.2392, 72.9765, 'R Mall, Ghodbunder Road, Thane West', 4.6, 3.5, '["Dolby Atmos","3D","2D"]', '["Premium Seating","Parking","Food Court"]', 1, 1, 210, '✦ COMFORT LUXE', 5, 'https://images.unsplash.com/photo-1524712245354-2c4e5e7121c0?w=700'),
    ]

    active_movies_for_seed = conn.execute(
        "SELECT movie_id FROM movies WHERE COALESCE(status, 'NOW_SHOWING') = 'NOW_SHOWING' ORDER BY rating DESC LIMIT 5"
    ).fetchall()
    slot_templates = [
        ('10:30 AM', '10:30', 'Dolby Atmos', 280.0),
        ('01:45 PM', '13:45', 'IMAX 3D', 380.0),
        ('05:30 PM', '17:30', '4DX 3D', 420.0),
        ('09:00 PM', '21:00', 'Dolby Atmos', 340.0),
    ]
    today_dt = date.today()
    for c_row in extra_city_cinemas:
        c_name, c_city = c_row[0], c_row[1]
        exists = conn.execute(
            'SELECT cinema_id FROM cinemas WHERE LOWER(cinema_name) = LOWER(?) AND LOWER(city) = LOWER(?)',
            (c_name, c_city)
        ).fetchone()
        if exists:
            continue
        cur = conn.execute('''
            INSERT INTO cinemas (cinema_name, city, area, latitude, longitude, address, rating, distance_km, formats, facilities, premium_seating, parking, starting_price, badge, screens_count, image_url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', c_row)
        new_cid = cur.lastrowid
        # Seed bookable active showtimes for the next 3 days
        for d_off in range(3):
            s_date = (today_dt + timedelta(days=d_off)).isoformat()
            for m_idx, m_row in enumerate(active_movies_for_seed):
                s_time, s_24, s_type, s_price = slot_templates[(m_idx + d_off) % len(slot_templates)]
                conn.execute('''
                    INSERT INTO showtimes (cinema_id, movie_id, theater_name, show_date, show_time, show_time_24, screen_type, price, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE')
                ''', (new_cid, m_row['movie_id'], c_name, s_date, s_time, s_24, s_type, s_price))

    # Ensure at least one admin user exists (uses env ADMIN_DEFAULT_PASSWORD or 'admin123')
    admin_exists = conn.execute("SELECT 1 FROM users WHERE LOWER(role) = 'admin' LIMIT 1").fetchone()
    if not admin_exists:
        admin_email = os.environ.get('ADMIN_DEFAULT_EMAIL', 'admin@cinehub.com').strip().lower()
        admin_pw = os.environ.get('ADMIN_DEFAULT_PASSWORD', 'admin123')
        existing_by_email = conn.execute('SELECT user_id FROM users WHERE LOWER(email) = ?', (admin_email,)).fetchone()
        if existing_by_email:
            conn.execute("UPDATE users SET role = 'admin' WHERE user_id = ?", (existing_by_email['user_id'],))
        else:
            conn.execute(
                '''INSERT INTO users (full_name, email, password, reward_points, referral_code, role)
                   VALUES (?, ?, ?, 0, ?, 'admin')''',
                ('CineHub Admin', admin_email, generate_password_hash(admin_pw), 'CINEADMIN1')
            )

    conn.commit()
    conn.close()


init_all_dbs()


# ---------------------------------------------------------------------------
# Auth & Authorization Helpers
# ---------------------------------------------------------------------------
def _safe_user_dict(row) -> dict:
    return {
        'user_id': row['user_id'],
        'full_name': row['full_name'],
        'email': row['email'],
        'role': (row['role'] or 'user').lower(),
        'reward_points': int(row['reward_points'] or 0),
        'referral_code': row['referral_code'],
    }


def get_current_user():
    uid = session.get('user_id')
    if not uid:
        return None
    conn = get_db_connection()
    user = conn.execute('SELECT * FROM users WHERE user_id = ?', (uid,)).fetchone()
    conn.close()
    if not user:
        session.clear()
        return None
    return _safe_user_dict(user)


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({'error': 'Authentication required. Please sign in.'}), 401
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({'error': 'Authentication required.'}), 401
        if user['role'] != 'admin':
            return jsonify({'error': 'Admin privileges required.'}), 403
        return fn(*args, **kwargs)
    return wrapper


# ---------------------------------------------------------------------------
# Rewards & Achievements Domain Helpers
# ---------------------------------------------------------------------------
def _compute_tier(lifetime_earned: int) -> dict:
    for rule in TIER_RULES:
        if lifetime_earned >= rule['min_points']:
            if rule['next_tier'] is None:
                return {
                    'tier_name': rule['name'],
                    'multiplier': rule['multiplier'],
                    'next_tier_name': 'MAX TIER',
                    'points_needed': 0,
                    'progress_pct': 100,
                }
            span = rule['next_min'] - rule['min_points']
            pct = max(0, min(100, int(((lifetime_earned - rule['min_points']) / span) * 100)))
            return {
                'tier_name': rule['name'],
                'multiplier': rule['multiplier'],
                'next_tier_name': rule['next_tier'],
                'points_needed': max(0, rule['next_min'] - lifetime_earned),
                'progress_pct': pct,
            }
    return {'tier_name': 'BRONZE', 'multiplier': 1.0, 'next_tier_name': 'SILVER', 'points_needed': 500, 'progress_pct': 0}


def _tier_meets_minimum(user_tier: str, min_tier: str) -> bool:
    u_idx = TIER_ORDER.index(user_tier.upper()) if user_tier.upper() in TIER_ORDER else 0
    m_idx = TIER_ORDER.index((min_tier or 'BRONZE').upper()) if (min_tier or 'BRONZE').upper() in TIER_ORDER else 0
    return u_idx >= m_idx


def _compute_user_rewards_summary(conn: sqlite3.Connection, user_id: int) -> dict | None:
    user = conn.execute('SELECT * FROM users WHERE user_id = ?', (user_id,)).fetchone()
    if not user:
        return None
    balance = int(user['reward_points'] or 0)
    earned_row = conn.execute(
        "SELECT COALESCE(SUM(points), 0) AS s FROM reward_transactions WHERE user_id = ? AND transaction_type = 'EARN'",
        (user_id,)
    ).fetchone()
    redeemed_row = conn.execute(
        "SELECT COALESCE(SUM(ABS(points)), 0) AS s FROM reward_transactions WHERE user_id = ? AND transaction_type = 'REDEEM'",
        (user_id,)
    ).fetchone()
    txn_earned = int(earned_row['s'] or 0)
    lifetime_earned = max(txn_earned, balance)
    lifetime_redeemed = int(redeemed_row['s'] or 0)
    tier = _compute_tier(lifetime_earned)

    next_reward_row = conn.execute(
        'SELECT reward_id, title, points_required FROM rewards WHERE active = 1 AND points_required > ? ORDER BY points_required ASC LIMIT 1',
        (balance,)
    ).fetchone()
    if not next_reward_row:
        next_reward_row = conn.execute(
            'SELECT reward_id, title, points_required FROM rewards WHERE active = 1 ORDER BY points_required DESC LIMIT 1'
        ).fetchone()

    active_vouchers = conn.execute('''
        SELECT ur.user_reward_id, ur.redemption_code, ur.points_spent, ur.status, ur.claimed_at,
               r.title, r.reward_value, r.reward_type
        FROM user_rewards ur
        JOIN rewards r ON r.reward_id = ur.reward_id
        WHERE ur.user_id = ? AND ur.status = 'ACTIVE'
        ORDER BY ur.user_reward_id DESC
    ''', (user_id,)).fetchall()

    return {
        'user_id': user_id,
        'full_name': user['full_name'],
        'points': balance,
        'lifetime_earned': lifetime_earned,
        'lifetime_redeemed': lifetime_redeemed,
        'referral_code': user['referral_code'],
        'tier_name': tier['tier_name'],
        'multiplier': tier['multiplier'],
        'next_tier_name': tier['next_tier_name'],
        'points_needed': tier['points_needed'],
        'progress_pct': tier['progress_pct'],
        'next_reward': dict(next_reward_row) if next_reward_row else {'title': 'All Unlocked!', 'points_required': 0},
        'active_vouchers': [dict(v) for v in active_vouchers],
    }


def _evaluate_achievements(conn: sqlite3.Connection, user_id: int) -> list[dict]:
    bookings_cnt = conn.execute(
        "SELECT COUNT(*) FROM bookings WHERE user_id = ? AND UPPER(COALESCE(status, '')) = 'CONFIRMED'",
        (user_id,)
    ).fetchone()[0]
    snacks_cnt = conn.execute('''
        SELECT COUNT(*) FROM booking_food bf
        JOIN bookings b ON b.booking_id = bf.booking_id
        WHERE b.user_id = ? AND UPPER(COALESCE(b.status, '')) = 'CONFIRMED'
    ''', (user_id,)).fetchone()[0]
    reviews_cnt = conn.execute('SELECT COUNT(*) FROM reviews WHERE user_id = ?', (user_id,)).fetchone()[0]
    referrals_cnt = conn.execute('SELECT COUNT(*) FROM referrals WHERE referrer_id = ?', (user_id,)).fetchone()[0]

    metric_map = {
        'FIRST_BOOKING': bookings_cnt,
        'SNACK_LOVER': snacks_cnt,
        'MOVIE_BUFF': bookings_cnt,
        'CRITIC': reviews_cnt,
        'REFERRAL_STAR': referrals_cnt,
    }

    existing = {
        r['badge_key'] for r in conn.execute(
            'SELECT badge_key FROM user_achievements WHERE user_id = ?', (user_id,)
        ).fetchall()
    }

    result = []
    for adef in ACHIEVEMENT_DEFS:
        val = metric_map.get(adef['badge_key'], 0)
        unlocked = val >= adef['target'] or adef['badge_key'] in existing
        if unlocked and adef['badge_key'] not in existing:
            conn.execute(
                'INSERT OR IGNORE INTO user_achievements (user_id, badge_key) VALUES (?, ?)',
                (user_id, adef['badge_key'])
            )
            existing.add(adef['badge_key'])
        result.append({
            'badge_key': adef['badge_key'],
            'title': adef['title'],
            'desc': adef['desc'],
            'unlocked': unlocked,
            'current': val,
            'target': adef['target'],
            'progress': f'{min(val, adef["target"])}/{adef["target"]}',
        })
    return result


def _credit_points(conn: sqlite3.Connection, user_id: int, points: int, reason: str,
                   ref_type: str | None = None, ref_id: int | None = None) -> None:
    if points <= 0:
        return
    conn.execute('UPDATE users SET reward_points = COALESCE(reward_points, 0) + ? WHERE user_id = ?', (points, user_id))
    conn.execute('''
        INSERT INTO reward_transactions (user_id, points, transaction_type, reason, reference_type, reference_id)
        VALUES (?, ?, 'EARN', ?, ?, ?)
    ''', (user_id, points, reason, ref_type, ref_id))


def _resolve_food_items(conn: sqlite3.Connection, food_payload: list) -> tuple[list[dict], float, str | None]:
    """Validate requested food items against DB prices. Never trusts client prices."""
    if not food_payload:
        return [], 0.0, None
    if not isinstance(food_payload, list):
        return [], 0.0, 'food_items must be an array.'

    resolved = []
    subtotal = 0.0
    for entry in food_payload:
        if not isinstance(entry, dict):
            return [], 0.0, 'Invalid food item entry.'
        fid = entry.get('food_id', entry.get('item_id'))
        qty = entry.get('quantity', 0)
        try:
            fid = int(fid)
            qty = int(qty)
        except (TypeError, ValueError):
            return [], 0.0, 'Food ID and quantity must be integers.'
        if qty <= 0 or qty > 20:
            return [], 0.0, 'Each food item quantity must be between 1 and 20.'

        row = conn.execute('SELECT * FROM food_items WHERE food_id = ?', (fid,)).fetchone()
        if not row:
            return [], 0.0, f'Food item {fid} not found.'
        norm = _normalize_food_row(row)
        line_total = round(norm['price'] * qty, 2)
        subtotal = round(subtotal + line_total, 2)
        resolved.append({
            'food_id': norm['food_id'],
            'item_name': norm['title'],
            'quantity': qty,
            'unit_price': norm['price'],
            'total_price': line_total,
        })
    return resolved, subtotal, None


def _resolve_discount(conn: sqlite3.Connection, user_id: int | None, promo_code: str,
                      ticket_subtotal: float, food_subtotal: float) -> tuple[float, str | None, int | None, str | None]:
    """
    Supports both built-in promo codes (CINE100, FIRST50, SNACK50)
    and user-owned ACTIVE redeemed voucher codes from `user_rewards`.
    Returns (discount_amount, normalized_code, user_reward_id, error_msg).
    """
    if not promo_code or not str(promo_code).strip():
        return 0.0, None, None, None
    norm = str(promo_code).strip().upper()
    combined = ticket_subtotal + food_subtotal

    # 1. Built-in promo code
    if norm in PROMO_CODES:
        rule = PROMO_CODES[norm]
        if rule['type'] == 'flat':
            if combined < rule['min_subtotal']:
                return 0.0, None, None, f'{norm} requires a minimum order of ₹{int(rule["min_subtotal"])}.'
            return round(min(rule['value'], combined), 2), norm, None, None
        if rule['type'] == 'percent':
            if combined < rule['min_subtotal']:
                return 0.0, None, None, f'{norm} requires a minimum order of ₹{int(rule["min_subtotal"])}.'
            disc = round(combined * rule['value'] / 100.0, 2)
            return round(min(disc, rule['max_discount'], combined), 2), norm, None, None
        if rule['type'] == 'food_flat':
            if food_subtotal < rule['min_food']:
                return 0.0, None, None, f'{norm} requires at least ₹{int(rule["min_food"])} in snacks.'
            return round(min(rule['value'], food_subtotal), 2), norm, None, None

    # 2. Redeemed reward voucher owned by current user
    if user_id:
        voucher = conn.execute('''
            SELECT ur.user_reward_id, ur.user_id, ur.status, r.reward_value, r.title
            FROM user_rewards ur
            JOIN rewards r ON r.reward_id = ur.reward_id
            WHERE UPPER(ur.redemption_code) = ?
        ''', (norm,)).fetchone()
        if voucher:
            if voucher['user_id'] != user_id:
                return 0.0, None, None, 'This voucher belongs to another account.'
            if voucher['status'] != 'ACTIVE':
                return 0.0, None, None, 'This voucher has already been used.'
            disc = round(min(float(voucher['reward_value']), combined), 2)
            return disc, norm, voucher['user_reward_id'], None

    return 0.0, None, None, f'Invalid promo or voucher code "{norm}".'


# ---------------------------------------------------------------------------
# Scheduled Background Jobs & Dev-Only Rolling Showtime Check
# ---------------------------------------------------------------------------
def _ensure_dev_upcoming_showtimes() -> None:
    """
    Development-mode helper ONLY (skipped when FLASK_ENV=production or
    CINEHUB_AUTO_REFRESH_SHOWS=0). Checks if any active movie lacks an
    upcoming active screening in today..today+3 and safely fills gaps.
    """
    is_prod = os.environ.get('FLASK_ENV', 'development').strip().lower() == 'production'
    auto_opt = os.environ.get('CINEHUB_AUTO_REFRESH_SHOWS', '1').strip()
    if is_prod or auto_opt != '1':
        return
    try:
        now_local = datetime.now().strftime('%Y-%m-%d %H:%M')
        conn = get_db_connection()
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
            app.logger.info(
                f'[DevSeed] {missing_movie_shows} active movie(s) missing upcoming showtimes — refreshing rolling schedule...'
            )
            res = refresh_upcoming_showtimes(db_path=DB_PATH, days_ahead=3)
            app.logger.info(f'[DevSeed] Result: {res}')
    except Exception as exc:
        app.logger.warning(f'[DevSeed] Rolling showtime check skipped: {exc}')


@scheduler.task('interval', id='archive_expired_shows_job', hours=1)
def scheduled_archive_job():
    with app.app_context():
        app.logger.info('[Scheduler] Running hourly archive_expired_shows()...')
        res = archive_expired_shows(db_path=DB_PATH)
        app.logger.info(f'[Scheduler] Archive result: {res}')


@scheduler.task('cron', id='sync_tmdb_catalog_job', hour=4, minute=0)
def scheduled_sync_job():
    with app.app_context():
        app.logger.info('[Scheduler] Running daily 04:00 AM sync_tmdb_catalog()...')
        res = sync_tmdb_catalog()
        app.logger.info(f'[Scheduler] Sync result: {res}')


if (os.environ.get('CINEHUB_DISABLE_SCHEDULER') != '1'
        and (not app.debug or os.environ.get('WERKZEUG_RUN_MAIN') == 'true')):
    _ensure_dev_upcoming_showtimes()
    try:
        scheduler.start()
        app.logger.info('[Scheduler] Flask-APScheduler started successfully.')
    except Exception as exc:
        app.logger.warning(f'[Scheduler] Start warning: {exc}')


# ---------------------------------------------------------------------------
# Page Routes
# ---------------------------------------------------------------------------
@app.route('/')
def home():
    return render_template('index.html')


@app.route('/login')
def login_page():
    return render_template('login.html')


@app.route('/register')
def register_page():
    return render_template('login.html')


@app.route('/movie/<int:movie_id>')
def movie_detail_by_id(movie_id: int):
    return render_template('movie_detail.html', movie_id=movie_id)


@app.route('/movie-detail')
def movie_detail_page():
    mid = request.args.get('movie_id', type=int) or 1
    return render_template('movie_detail.html', movie_id=mid)


@app.route('/cinema-explorer')
@app.route('/cinemas')
def cinema_explorer_page():
    return render_template('cinema_explorer.html')


@app.route('/pick-showtime')
def pick_showtime():
    return render_template('pick_showtime.html')


@app.route('/select-seats')
def select_seats():
    return render_template('select_seats.html')


@app.route('/food-snacks')
def food_snacks_page():
    return render_template('food_snacks.html')


@app.route('/payment')
def payment_page():
    return render_template('payment.html')


@app.route('/booking-history')
def booking_history():
    return render_template('booking_history.html')


@app.route('/digital-ticket')
def digital_ticket():
    return render_template('digital_ticket.html')


@app.route('/rewards')
def rewards_page():
    return render_template('rewards.html')


@app.route('/admin')
def admin_page():
    user = get_current_user()
    if not user:
        return redirect(url_for('login_page', next='/admin'))
    if user['role'] != 'admin':
        return render_template('admin_forbidden.html', user=user), 403
    return render_template('admin_dashboard.html')


@app.route('/search')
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


# ---------------------------------------------------------------------------
# Auth API Routes
# ---------------------------------------------------------------------------
@app.route('/api/auth/register', methods=['POST'])
def auth_register():
    data = request.get_json(silent=True) or {}
    full_name = str(data.get('full_name', '')).strip()
    email = str(data.get('email', '')).strip().lower()
    password = str(data.get('password', ''))
    referral_input = str(data.get('referral_code', '')).strip().upper()

    if len(full_name) < 2:
        return jsonify({'error': 'Full name must be at least 2 characters.'}), 400
    if not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
        return jsonify({'error': 'Please provide a valid email address.'}), 400
    if len(password) < 6:
        return jsonify({'error': 'Password must be at least 6 characters.'}), 400

    conn = get_db_connection()
    try:
        conn.execute('BEGIN EXCLUSIVE')
        if conn.execute('SELECT 1 FROM users WHERE LOWER(email) = ?', (email,)).fetchone():
            conn.rollback()
            return jsonify({'error': 'An account with this email already exists.'}), 409

        pw_hash = generate_password_hash(password)
        cur = conn.execute(
            '''INSERT INTO users (full_name, email, password, reward_points, role, last_login_date)
               VALUES (?, ?, ?, 0, 'user', ?)''',
            (full_name, email, pw_hash, date.today().isoformat())
        )
        new_uid = cur.lastrowid
        ref_code = _generate_referral_code(full_name, new_uid)
        conn.execute('UPDATE users SET referral_code = ? WHERE user_id = ?', (ref_code, new_uid))

        # Welcome bonus
        _credit_points(conn, new_uid, 50, 'Welcome Bonus on Sign Up', 'SIGNUP', new_uid)

        # Optional referral code applied on signup
        referral_msg = None
        if referral_input:
            referrer = conn.execute(
                'SELECT user_id FROM users WHERE UPPER(referral_code) = ? AND user_id != ?',
                (referral_input, new_uid)
            ).fetchone()
            if referrer:
                conn.execute('''
                    INSERT INTO referrals (referrer_id, referee_email, referee_user_id, referral_code_used, status, reward_awarded)
                    VALUES (?, ?, ?, ?, 'PENDING', 0)
                ''', (referrer['user_id'], email, new_uid, referral_input))
                _credit_points(conn, new_uid, 50, f'Referral Welcome Bonus ({referral_input})', 'REFERRAL', referrer['user_id'])
                referral_msg = 'Referral applied! +50 bonus points added.'

        conn.commit()
        user_row = conn.execute('SELECT * FROM users WHERE user_id = ?', (new_uid,)).fetchone()
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': 'Registration failed.', 'detail': str(exc)}), 500
    finally:
        conn.close()

    session['user_id'] = user_row['user_id']
    session['role'] = (user_row['role'] or 'user').lower()
    resp = {'success': True, 'user': _safe_user_dict(user_row)}
    if referral_msg:
        resp['message'] = referral_msg
    return jsonify(resp), 201


@app.route('/api/auth/login', methods=['POST'])
def auth_login():
    data = request.get_json(silent=True) or {}
    email = str(data.get('email', '')).strip().lower()
    password = str(data.get('password', ''))

    if not email or not password:
        return jsonify({'error': 'Email and password are required.'}), 400

    conn = get_db_connection()
    user = conn.execute('SELECT * FROM users WHERE LOWER(email) = ?', (email,)).fetchone()
    if not user:
        conn.close()
        return jsonify({'error': 'Invalid email or password.'}), 401

    stored_pw = user['password'] or ''
    valid = False
    if _is_hashed_password(stored_pw):
        valid = check_password_hash(stored_pw, password)
    elif stored_pw == password:
        # Transparently upgrade legacy plaintext password to a secure hash
        valid = True
        conn.execute('UPDATE users SET password = ? WHERE user_id = ?', (generate_password_hash(password), user['user_id']))

    if not valid:
        conn.close()
        return jsonify({'error': 'Invalid email or password.'}), 401

    conn.execute('UPDATE users SET last_login_date = ? WHERE user_id = ?', (date.today().isoformat(), user['user_id']))
    conn.commit()
    user = conn.execute('SELECT * FROM users WHERE user_id = ?', (user['user_id'],)).fetchone()
    conn.close()

    session['user_id'] = user['user_id']
    session['role'] = (user['role'] or 'user').lower()
    return jsonify({'success': True, 'user': _safe_user_dict(user)})


@app.route('/api/auth/logout', methods=['POST'])
def auth_logout():
    session.clear()
    return jsonify({'success': True, 'message': 'Logged out successfully.'})


@app.route('/api/auth/me', methods=['GET'])
def auth_me():
    user = get_current_user()
    if not user:
        return jsonify({'authenticated': False, 'user': None}), 401
    return jsonify({'authenticated': True, 'user': user})


# ---------------------------------------------------------------------------
# Public Catalog, Cinemas, Showtimes & Food APIs
# ---------------------------------------------------------------------------
@app.route('/api/cinemas', methods=['GET'])
def get_cinemas():
    city = request.args.get('city', '').strip()
    conn = get_db_connection()
    if city:
        cinemas = conn.execute(
            'SELECT * FROM cinemas WHERE LOWER(city) = LOWER(?) OR LOWER(area) LIKE LOWER(?) ORDER BY distance_km ASC',
            (city, f'%{city}%')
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


@app.route('/api/cities', methods=['GET'])
def get_cities():
    conn = get_db_connection()
    rows = conn.execute('''
        SELECT city, COUNT(*) as cinema_count, AVG(latitude) as lat, AVG(longitude) as lng
        FROM cinemas
        GROUP BY city
        ORDER BY cinema_count DESC, city ASC
    ''').fetchall()
    # Include Thane area cinemas count accurately when Cinepolis Thane West is stored under Mumbai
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


@app.route('/api/cinemas/<int:cinema_id>/showtimes', methods=['GET'])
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

    grouped_movies = {}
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
                'showtimes': []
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


@app.route('/api/movies', methods=['GET'])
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


@app.route('/api/movies/<int:movie_id>', methods=['GET'])
def get_movie_detail(movie_id: int):
    conn = get_db_connection()
    movie = conn.execute('SELECT * FROM movies WHERE movie_id = ?', (movie_id,)).fetchone()
    if not movie:
        conn.close()
        return jsonify({'error': 'Movie not found'}), 404
    rev = conn.execute(
        'SELECT COUNT(*) as cnt, COALESCE(AVG(rating), 0) as avg_r FROM reviews WHERE movie_id = ?',
        (movie_id,)
    ).fetchone()
    conn.close()
    d = dict(movie)
    d['duration'] = d.get('duration') or _format_duration(d.get('duration_mins'))
    d['duration_mins'] = d.get('duration_mins') or _parse_duration_mins(d.get('duration'))
    d['review_count'] = int(rev['cnt'] or 0)
    d['user_rating_avg'] = round(float(rev['avg_r'] or 0), 1)
    return jsonify(d)


@app.route('/api/movies/<int:movie_id>/showtimes', methods=['GET'])
def get_movie_showtimes(movie_id: int):
    date_filter = request.args.get('date', '').strip()
    conn = get_db_connection()
    movie = conn.execute('SELECT movie_id FROM movies WHERE movie_id = ?', (movie_id,)).fetchone()
    if not movie:
        conn.close()
        return jsonify({'error': 'Movie not found'}), 404

    params: list = [movie_id]
    date_clause = ''
    if date_filter:
        date_clause = ' AND s.show_date = ?'
        params.append(date_filter)

    showtimes = conn.execute(f'''
        SELECT s.*,
               c.area, c.city, c.address, c.rating as cinema_rating,
               c.distance_km, c.formats as cinema_formats, c.parking, c.premium_seating
        FROM showtimes s
        LEFT JOIN cinemas c ON s.cinema_id = c.cinema_id
        WHERE s.movie_id = ?
          AND COALESCE(s.status, 'ACTIVE') != 'EXPIRED'
          {date_clause}
        ORDER BY s.show_date, s.show_time_24, s.show_time
    ''', params).fetchall()

    if not showtimes:
        conn.close()
        return jsonify([])

    sids = [s['showtime_id'] for s in showtimes]
    ph = ','.join('?' for _ in sids)
    booking_rows = conn.execute(f'''
        SELECT showtime_id, seats_booked FROM bookings
        WHERE showtime_id IN ({ph}) AND UPPER(COALESCE(status, '')) = 'CONFIRMED'
    ''', sids).fetchall()

    booked_map: dict[int, set[str]] = {}
    for br in booking_rows:
        booked_map.setdefault(br['showtime_id'], set()).update(_parse_booked_seats(br['seats_booked']))

    result = []
    for s in showtimes:
        item = dict(s)
        booked = len(booked_map.get(s['showtime_id'], set()))
        item['booked_count'] = booked
        item['total_seats'] = TOTAL_SEATS_PER_SHOW
        item['available_count'] = max(0, TOTAL_SEATS_PER_SHOW - booked)
        item['occupancy_pct'] = int(round((booked / TOTAL_SEATS_PER_SHOW) * 100))
        result.append(item)

    conn.close()
    return jsonify(result)


@app.route('/api/showtimes/<int:showtime_id>', methods=['GET'])
def get_showtime_detail(showtime_id: int):
    conn = get_db_connection()
    row = conn.execute('''
        SELECT s.*,
               m.title as movie_title, m.poster_url, m.genre, m.duration, m.rating,
               c.cinema_name, c.area, c.city, c.address
        FROM showtimes s
        LEFT JOIN movies m ON s.movie_id = m.movie_id
        LEFT JOIN cinemas c ON s.cinema_id = c.cinema_id
        WHERE s.showtime_id = ?
    ''', (showtime_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'error': 'Showtime not found'}), 404

    b_rows = conn.execute(
        "SELECT seats_booked FROM bookings WHERE showtime_id = ? AND UPPER(COALESCE(status, '')) = 'CONFIRMED'",
        (showtime_id,)
    ).fetchall()
    booked_set: set[str] = set()
    for br in b_rows:
        booked_set.update(_parse_booked_seats(br['seats_booked']))
    conn.close()

    data = dict(row)
    data['booked_count'] = len(booked_set)
    data['total_seats'] = TOTAL_SEATS_PER_SHOW
    data['available_count'] = max(0, TOTAL_SEATS_PER_SHOW - len(booked_set))
    return jsonify(data)


@app.route('/api/food-items', methods=['GET'])
def get_food_items():
    conn = get_db_connection()
    items = conn.execute('SELECT * FROM food_items ORDER BY is_combo DESC, category, price').fetchall()
    conn.close()
    return jsonify([_normalize_food_row(i) for i in items])


# ---------------------------------------------------------------------------
# Seat Availability & Temporary Locking APIs
# ---------------------------------------------------------------------------
@app.route('/api/showtimes/<int:showtime_id>/seats', methods=['GET'])
def get_seat_availability(showtime_id: int):
    conn = get_db_connection()
    show = conn.execute('SELECT showtime_id FROM showtimes WHERE showtime_id = ?', (showtime_id,)).fetchone()
    if not show:
        conn.close()
        return jsonify({'error': 'Showtime not found'}), 404

    now_iso = utc_now().isoformat()
    # Prune expired locks cleanly on read
    conn.execute('DELETE FROM seat_locks WHERE showtime_id = ? AND expires_at <= ?', (showtime_id, now_iso))
    conn.commit()

    rows = conn.execute(
        "SELECT seats_booked FROM bookings WHERE showtime_id = ? AND UPPER(COALESCE(status, '')) = 'CONFIRMED'",
        (showtime_id,)
    ).fetchall()
    booked_seats: set[str] = set()
    for row in rows:
        booked_seats.update(_parse_booked_seats(row['seats_booked']))

    current_user = get_current_user()
    uid = current_user['user_id'] if current_user else request.args.get('user_id', type=int)

    all_locks = conn.execute(
        'SELECT seat_number, user_id, expires_at FROM seat_locks WHERE showtime_id = ? AND expires_at > ?',
        (showtime_id, now_iso)
    ).fetchall()
    conn.close()

    locked_by_others: list[str] = []
    my_locked: list[str] = []
    my_expires_at: str | None = None
    for lr in all_locks:
        seat = lr['seat_number'].upper()
        if uid is not None and int(lr['user_id']) == int(uid):
            my_locked.append(seat)
            if not my_expires_at or str(lr['expires_at']) < my_expires_at:
                my_expires_at = str(lr['expires_at'])
        else:
            locked_by_others.append(seat)

    return jsonify({
        'showtime_id': showtime_id,
        'booked_seats': sorted(booked_seats),
        'locked_seats': sorted(locked_by_others),
        'my_locked_seats': sorted(my_locked),
        'my_lock_expires_at': my_expires_at,
        'seat_tiers': SEAT_TIERS,
        'convenience_fee_per_seat': CONVENIENCE_FEE_PER_SEAT,
        'lock_ttl_minutes': LOCK_TTL_MINUTES,
        'total_seats': TOTAL_SEATS_PER_SHOW,
    })


@app.route('/api/seats/lock', methods=['POST'])
@login_required
def lock_seats():
    user = get_current_user()
    user_id = user['user_id']
    data = request.get_json(silent=True) or {}

    showtime_id = data.get('showtime_id')
    seats_raw = data.get('seats', [])

    try:
        showtime_id = int(showtime_id)
    except (TypeError, ValueError):
        return jsonify({'error': 'A valid showtime_id is required.'}), 400

    if not isinstance(seats_raw, list) or len(seats_raw) == 0:
        return jsonify({'error': 'seats must be a non-empty array.'}), 400

    requested_seats = sorted({str(s).strip().upper() for s in seats_raw if str(s).strip()})
    if not requested_seats:
        return jsonify({'error': 'No valid seats provided.'}), 400
    if len(requested_seats) > 8:
        return jsonify({'error': 'You can lock at most 8 seats per booking.'}), 400

    invalid = [s for s in requested_seats if not _is_valid_seat(s)]
    if invalid:
        return jsonify({'error': f'Invalid seat labels: {", ".join(invalid)}'}), 400

    now = utc_now()
    expires_at = now + timedelta(minutes=LOCK_TTL_MINUTES)

    conn = get_db_connection()
    try:
        conn.execute('BEGIN EXCLUSIVE')

        show = conn.execute('SELECT showtime_id FROM showtimes WHERE showtime_id = ?', (showtime_id,)).fetchone()
        if not show:
            conn.rollback()
            return jsonify({'error': 'Showtime not found.'}), 404

        conn.execute('DELETE FROM seat_locks WHERE showtime_id = ? AND expires_at <= ?', (showtime_id, now.isoformat()))

        booked_rows = conn.execute(
            "SELECT seats_booked FROM bookings WHERE showtime_id = ? AND UPPER(COALESCE(status, '')) = 'CONFIRMED'",
            (showtime_id,)
        ).fetchall()
        booked_seats: set[str] = set()
        for r in booked_rows:
            booked_seats.update(_parse_booked_seats(r['seats_booked']))

        foreign_rows = conn.execute('''
            SELECT seat_number FROM seat_locks
            WHERE showtime_id = ? AND user_id != ? AND expires_at > ?
        ''', (showtime_id, user_id, now.isoformat())).fetchall()
        foreign_locks = {r['seat_number'].upper() for r in foreign_rows}

        booked_conflicts = [s for s in requested_seats if s in booked_seats]
        locked_conflicts = [s for s in requested_seats if s in foreign_locks]
        if booked_conflicts or locked_conflicts:
            conn.rollback()
            return jsonify({
                'error': 'One or more selected seats are no longer available.',
                'booked_conflicts': booked_conflicts,
                'locked_conflicts': locked_conflicts,
            }), 409

        # Release any older seats this user held for the same showtime that aren't in the new list
        placeholders = ','.join('?' for _ in requested_seats)
        conn.execute(
            f'DELETE FROM seat_locks WHERE showtime_id = ? AND user_id = ? AND seat_number NOT IN ({placeholders})',
            [showtime_id, user_id, *requested_seats]
        )

        for seat in requested_seats:
            conn.execute('''
                INSERT INTO seat_locks (showtime_id, seat_number, user_id, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(showtime_id, seat_number)
                DO UPDATE SET user_id = excluded.user_id, expires_at = excluded.expires_at
            ''', (showtime_id, seat, user_id, expires_at.isoformat()))

        conn.commit()
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': 'Failed to acquire seat locks.', 'detail': str(exc)}), 500
    finally:
        conn.close()

    return jsonify({
        'locked': requested_seats,
        'expires_at': expires_at.isoformat(),
        'lock_ttl_minutes': LOCK_TTL_MINUTES,
    })


@app.route('/api/seats/lock', methods=['DELETE'])
@login_required
def release_seat_locks():
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    showtime_id = data.get('showtime_id') or request.args.get('showtime_id', type=int)
    if not showtime_id:
        return jsonify({'error': 'showtime_id is required.'}), 400
    seats = data.get('seats')
    conn = get_db_connection()
    if isinstance(seats, list) and seats:
        clean = [str(s).strip().upper() for s in seats]
        ph = ','.join('?' for _ in clean)
        cur = conn.execute(
            f'DELETE FROM seat_locks WHERE showtime_id = ? AND user_id = ? AND seat_number IN ({ph})',
            [int(showtime_id), user['user_id'], *clean]
        )
    else:
        cur = conn.execute(
            'DELETE FROM seat_locks WHERE showtime_id = ? AND user_id = ?',
            (int(showtime_id), user['user_id'])
        )
    conn.commit()
    released = cur.rowcount
    conn.close()
    return jsonify({'success': True, 'released': released})


# ---------------------------------------------------------------------------
# Server-Side Pricing, Bookings & Payment Verification APIs
# ---------------------------------------------------------------------------
@app.route('/api/pricing/calculate', methods=['POST'])
def calculate_pricing():
    data = request.get_json(silent=True) or {}
    seats_raw = data.get('seats', [])
    if isinstance(seats_raw, str):
        seats = _parse_booked_seats(seats_raw)
    else:
        seats = sorted({str(s).strip().upper() for s in (seats_raw or []) if str(s).strip()})

    invalid = [s for s in seats if not _is_valid_seat(s)]
    if invalid:
        return jsonify({'error': f'Invalid seat labels: {", ".join(invalid)}'}), 400

    ticket_subtotal = round(sum(_seat_price(s) for s in seats), 2)
    convenience_fee = round(len(seats) * CONVENIENCE_FEE_PER_SEAT, 2)

    current_user = get_current_user()
    conn = get_db_connection()
    food_items, food_subtotal, food_err = _resolve_food_items(conn, data.get('food_items', []))
    if food_err:
        conn.close()
        return jsonify({'error': food_err}), 400

    promo_code = str(data.get('promo_code', '') or '').strip()
    discount_amount, applied_code, _, promo_err = _resolve_discount(
        conn, current_user['user_id'] if current_user else None, promo_code, ticket_subtotal, food_subtotal
    )
    conn.close()

    if promo_err:
        return jsonify({'error': promo_err}), 400

    grand_total = round(max(0.0, ticket_subtotal + convenience_fee + food_subtotal - discount_amount), 2)
    return jsonify({
        'seats': [{'seat': s, 'tier': SEAT_TIERS[s[0]]['type'], 'price': _seat_price(s)} for s in seats],
        'food_items': food_items,
        'ticket_subtotal': ticket_subtotal,
        'convenience_fee': convenience_fee,
        'food_subtotal': food_subtotal,
        'discount_amount': discount_amount,
        'promo_code': applied_code,
        'grand_total': grand_total,
    })


@app.route('/api/bookings', methods=['POST'])
@login_required
def create_booking():
    """
    Creates a PENDING booking with strict server-side pricing & lock checks.
    Booking is flipped to CONFIRMED only after POST /api/payments/verify succeeds.
    """
    user = get_current_user()
    user_id = user['user_id']
    data = request.get_json(silent=True) or {}

    try:
        movie_id = int(data.get('movie_id'))
        showtime_id = int(data.get('showtime_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Valid movie_id and showtime_id are required.'}), 400

    raw_seats = data.get('seats', [])
    if isinstance(raw_seats, list):
        requested_seats = sorted({str(s).strip().upper() for s in raw_seats if str(s).strip()})
    else:
        requested_seats = sorted(set(_parse_booked_seats(str(raw_seats))))

    if not requested_seats:
        return jsonify({'error': 'Please select at least one seat.'}), 400
    if len(requested_seats) > 8:
        return jsonify({'error': 'Maximum 8 seats per booking.'}), 400
    invalid_seats = [s for s in requested_seats if not _is_valid_seat(s)]
    if invalid_seats:
        return jsonify({'error': f'Invalid seat labels: {", ".join(invalid_seats)}'}), 400

    promo_code = str(data.get('promo_code', '') or '').strip()
    food_payload = data.get('food_items', [])

    now = utc_now()
    seats_str = ', '.join(requested_seats)

    conn = get_db_connection()
    try:
        conn.execute('BEGIN EXCLUSIVE')

        movie = conn.execute('SELECT movie_id, title FROM movies WHERE movie_id = ?', (movie_id,)).fetchone()
        if not movie:
            conn.rollback()
            return jsonify({'error': 'Movie not found.'}), 404

        show = conn.execute(
            'SELECT showtime_id, movie_id, status FROM showtimes WHERE showtime_id = ?',
            (showtime_id,)
        ).fetchone()
        if not show:
            conn.rollback()
            return jsonify({'error': 'Showtime not found.'}), 404
        if int(show['movie_id']) != movie_id:
            conn.rollback()
            return jsonify({'error': 'Showtime does not belong to the selected movie.'}), 400
        if (show['status'] or 'ACTIVE').upper() == 'EXPIRED':
            conn.rollback()
            return jsonify({'error': 'This showtime has expired.'}), 400

        # Prune expired locks
        conn.execute('DELETE FROM seat_locks WHERE showtime_id = ? AND expires_at <= ?', (showtime_id, now.isoformat()))

        # Check confirmed seats (case-insensitive)
        rows = conn.execute(
            "SELECT seats_booked FROM bookings WHERE showtime_id = ? AND UPPER(COALESCE(status, '')) = 'CONFIRMED'",
            (showtime_id,)
        ).fetchall()
        booked_seats: set[str] = set()
        for row in rows:
            booked_seats.update(_parse_booked_seats(row['seats_booked']))
        booked_conflicts = [s for s in requested_seats if s in booked_seats]
        if booked_conflicts:
            conn.rollback()
            return jsonify({
                'error': f'Seats already booked: {", ".join(booked_conflicts)}',
                'conflicts': booked_conflicts,
            }), 409

        # Check foreign locks
        lock_rows = conn.execute(
            'SELECT seat_number, user_id FROM seat_locks WHERE showtime_id = ? AND expires_at > ?',
            (showtime_id, now.isoformat())
        ).fetchall()
        active_locks = {r['seat_number'].upper(): int(r['user_id']) for r in lock_rows}
        foreign_conflicts = [s for s in requested_seats if s in active_locks and active_locks[s] != user_id]
        if foreign_conflicts:
            conn.rollback()
            return jsonify({
                'error': f'Seats temporarily held by another user: {", ".join(foreign_conflicts)}',
                'conflicts': foreign_conflicts,
            }), 409

        # Validate food items & prices strictly from DB
        resolved_food, food_subtotal, food_err = _resolve_food_items(conn, food_payload)
        if food_err:
            conn.rollback()
            return jsonify({'error': food_err}), 400

        # Server-side pricing (NEVER trusts client total_amount)
        ticket_subtotal = round(sum(_seat_price(s) for s in requested_seats), 2)
        convenience_fee = round(len(requested_seats) * CONVENIENCE_FEE_PER_SEAT, 2)
        discount_amount, applied_code, _, promo_err = _resolve_discount(
            conn, user_id, promo_code, ticket_subtotal, food_subtotal
        )
        if promo_err:
            conn.rollback()
            return jsonify({'error': promo_err}), 400

        grand_total = round(max(0.0, ticket_subtotal + convenience_fee + food_subtotal - discount_amount), 2)

        # Prevent duplicate identical PENDING booking from rapid double clicks
        existing_pending = conn.execute('''
            SELECT booking_id FROM bookings
            WHERE user_id = ? AND showtime_id = ? AND seats_booked = ?
              AND UPPER(status) = 'PENDING'
            ORDER BY booking_id DESC LIMIT 1
        ''', (user_id, showtime_id, seats_str)).fetchone()

        if existing_pending:
            booking_id = existing_pending['booking_id']
            conn.execute('''
                UPDATE bookings
                SET total_amount = ?, discount_applied = ?, promo_code = ?, updated_at = ?
                WHERE booking_id = ?
            ''', (grand_total, discount_amount, applied_code, now.isoformat(), booking_id))
            conn.execute('DELETE FROM booking_food WHERE booking_id = ?', (booking_id,))
        else:
            cur = conn.execute('''
                INSERT INTO bookings (
                    user_id, movie_id, showtime_id, seats_booked, total_amount,
                    discount_applied, promo_code, status, payment_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', 'PENDING', ?)
            ''', (user_id, movie_id, showtime_id, seats_str, grand_total, discount_amount, applied_code, now.isoformat()))
            booking_id = cur.lastrowid

        for fi in resolved_food:
            conn.execute('''
                INSERT INTO booking_food (
                    booking_id, food_id, item_name, quantity, unit_price, total_price, pickup_counter, order_status
                ) VALUES (?, ?, ?, ?, ?, ?, 'Counter C-03', 'PENDING')
            ''', (booking_id, fi['food_id'], fi['item_name'], fi['quantity'], fi['unit_price'], fi['total_price']))

        # Refresh seat locks for this user while they complete payment
        new_exp = now + timedelta(minutes=LOCK_TTL_MINUTES)
        for seat in requested_seats:
            conn.execute('''
                INSERT INTO seat_locks (showtime_id, seat_number, user_id, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(showtime_id, seat_number)
                DO UPDATE SET user_id = excluded.user_id, expires_at = excluded.expires_at
            ''', (showtime_id, seat, user_id, new_exp.isoformat()))

        conn.commit()
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': 'Failed to create booking.', 'detail': str(exc)}), 500
    finally:
        conn.close()

    return jsonify({
        'success': True,
        'booking_id': booking_id,
        'status': 'PENDING',
        'payment_status': 'PENDING',
        'seats': requested_seats,
        'food_orders': resolved_food,
        'ticket_subtotal': ticket_subtotal,
        'convenience_fee': convenience_fee,
        'food_subtotal': food_subtotal,
        'discount_applied': discount_amount,
        'promo_code': applied_code,
        'total_amount': grand_total,
        'lock_expires_at': new_exp.isoformat(),
    }), 201


@app.route('/api/payments/verify', methods=['POST'])
@login_required
def verify_payment():
    """
    Verifies payment and atomically confirms the booking, purges seat locks,
    marks vouchers as USED, credits reward points, unlocks achievements,
    and completes pending referrals. Guards against duplicate callbacks via idempotency_key.
    """
    user = get_current_user()
    user_id = user['user_id']
    data = request.get_json(silent=True) or {}

    try:
        booking_id = int(data.get('booking_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'A valid booking_id is required.'}), 400

    method = str(data.get('payment_method', 'UPI')).strip().upper()
    if method not in SUPPORTED_PAYMENT_METHODS:
        return jsonify({'error': f'Unsupported payment method: {method}'}), 400

    idempotency_key = str(data.get('idempotency_key') or '').strip() or f'pay-{booking_id}-{user_id}'
    simulate_failure = bool(data.get('simulate_failure', False))
    now = utc_now()

    conn = get_db_connection()
    try:
        conn.execute('BEGIN EXCLUSIVE')

        # 1. Duplicate idempotency callback check
        prior = conn.execute(
            'SELECT * FROM payments WHERE idempotency_key = ? OR (booking_id = ? AND UPPER(payment_status) = ?)',
            (idempotency_key, booking_id, 'SUCCESS')
        ).fetchone()
        if prior and str(prior['payment_status']).upper() == 'SUCCESS':
            b = conn.execute('SELECT * FROM bookings WHERE booking_id = ?', (booking_id,)).fetchone()
            if b and int(b['user_id'] or 0) != user_id and user['role'] != 'admin':
                conn.rollback()
                return jsonify({'error': 'Access denied.'}), 403
            conn.commit()
            return jsonify({
                'success': True,
                'already_processed': True,
                'booking_id': booking_id,
                'transaction_ref': prior['transaction_ref'],
                'ticket_code': b['ticket_code'] if b else None,
                'status': b['status'] if b else 'CONFIRMED',
                'points_earned': 0,
            })

        booking = conn.execute('SELECT * FROM bookings WHERE booking_id = ?', (booking_id,)).fetchone()
        if not booking:
            conn.rollback()
            return jsonify({'error': 'Booking not found.'}), 404
        if int(booking['user_id'] or 0) != user_id and user['role'] != 'admin':
            conn.rollback()
            return jsonify({'error': 'You are not authorized to pay for this booking.'}), 403
        if (booking['status'] or '').upper() == 'CANCELLED':
            conn.rollback()
            return jsonify({'error': 'This booking has been cancelled.'}), 409

        amount = float(booking['total_amount'] or 0)
        txn_ref = f'TXN_CINEHUB_{uuid.uuid4().hex[:10].upper()}'

        if simulate_failure:
            conn.execute('''
                INSERT INTO payments (booking_id, payment_gateway, payment_method, transaction_ref, idempotency_key, amount, payment_status, created_at)
                VALUES (?, 'CINEHUB_PAY', ?, ?, ?, ?, 'FAILED', ?)
            ''', (booking_id, method, txn_ref, f'{idempotency_key}-fail-{uuid.uuid4().hex[:4]}', amount, now.isoformat()))
            conn.execute("UPDATE bookings SET payment_status = 'FAILED', updated_at = ? WHERE booking_id = ?", (now.isoformat(), booking_id))
            conn.commit()
            return jsonify({'success': False, 'error': 'Payment declined by gateway. Your seats remain briefly held—please retry.'}), 402

        requested_seats = _parse_booked_seats(booking['seats_booked'])
        showtime_id = int(booking['showtime_id'])

        # 2. Re-verify no OTHER confirmed booking grabbed these seats
        other_confirmed = conn.execute('''
            SELECT seats_booked FROM bookings
            WHERE showtime_id = ? AND booking_id != ? AND UPPER(COALESCE(status, '')) = 'CONFIRMED'
        ''', (showtime_id, booking_id)).fetchall()
        taken: set[str] = set()
        for row in other_confirmed:
            taken.update(_parse_booked_seats(row['seats_booked']))
        conflicts = [s for s in requested_seats if s in taken]
        if conflicts:
            conn.rollback()
            return jsonify({'error': f'Seats were just booked by someone else: {", ".join(conflicts)}', 'conflicts': conflicts}), 409

        # 3. Re-verify seat lock isn't held by another user (and lock expired check)
        conn.execute('DELETE FROM seat_locks WHERE showtime_id = ? AND expires_at <= ?', (showtime_id, now.isoformat()))
        foreign = conn.execute('''
            SELECT seat_number FROM seat_locks
            WHERE showtime_id = ? AND user_id != ? AND expires_at > ?
        ''', (showtime_id, int(booking['user_id']), now.isoformat())).fetchall()
        foreign_conflicts = [s for s in requested_seats if s in {r['seat_number'].upper() for r in foreign}]
        if foreign_conflicts:
            conn.rollback()
            return jsonify({'error': f'Lock expired and seats are now held by another user: {", ".join(foreign_conflicts)}'}), 409

        # 4. If booking used a user_rewards voucher, verify & mark it USED atomically
        if booking['promo_code']:
            voucher = conn.execute(
                'SELECT user_reward_id, user_id, status FROM user_rewards WHERE UPPER(redemption_code) = ?',
                (booking['promo_code'].upper(),)
            ).fetchone()
            if voucher:
                if int(voucher['user_id']) != int(booking['user_id']) or voucher['status'] != 'ACTIVE':
                    conn.rollback()
                    return jsonify({'error': 'Reward voucher is no longer valid or already used.'}), 409
                conn.execute(
                    "UPDATE user_rewards SET status = 'USED', used_at = ? WHERE user_reward_id = ?",
                    (now.isoformat(), voucher['user_reward_id'])
                )

        ticket_code = booking['ticket_code'] or _generate_ticket_code(booking_id)

        conn.execute('''
            INSERT INTO payments (booking_id, payment_gateway, payment_method, transaction_ref, idempotency_key, amount, payment_status, created_at)
            VALUES (?, 'CINEHUB_PAY', ?, ?, ?, ?, 'SUCCESS', ?)
        ''', (booking_id, method, txn_ref, idempotency_key, amount, now.isoformat()))

        conn.execute('''
            UPDATE bookings
            SET status = 'CONFIRMED', payment_status = 'PAID', ticket_code = ?, updated_at = ?
            WHERE booking_id = ?
        ''', (ticket_code, now.isoformat(), booking_id))

        conn.execute("UPDATE booking_food SET order_status = 'CONFIRMED' WHERE booking_id = ?", (booking_id,))
        conn.execute('DELETE FROM seat_locks WHERE showtime_id = ? AND user_id = ?', (showtime_id, int(booking['user_id'])))

        # 5. Credit loyalty points dynamically using user's live tier multiplier
        owner_id = int(booking['user_id'])
        summary_before = _compute_user_rewards_summary(conn, owner_id)
        multiplier = summary_before['multiplier'] if summary_before else 1.0
        base_pts = max(10, int(amount // 10))  # 10 pts per ₹100 spent (minimum 10)
        points_earned = int(round(base_pts * multiplier))
        _credit_points(conn, owner_id, points_earned, f'Movie Booking #{booking_id} ({multiplier}x tier)', 'BOOKING', booking_id)

        # 6. Complete pending referral on user's first confirmed booking
        confirmed_count = conn.execute(
            "SELECT COUNT(*) FROM bookings WHERE user_id = ? AND UPPER(COALESCE(status, '')) = 'CONFIRMED'",
            (owner_id,)
        ).fetchone()[0]
        if confirmed_count == 1:
            pending_ref = conn.execute(
                "SELECT referral_id, referrer_id FROM referrals WHERE referee_user_id = ? AND status = 'PENDING' LIMIT 1",
                (owner_id,)
            ).fetchone()
            if pending_ref:
                conn.execute(
                    "UPDATE referrals SET status = 'COMPLETED', reward_awarded = 1 WHERE referral_id = ?",
                    (pending_ref['referral_id'],)
                )
                _credit_points(
                    conn, int(pending_ref['referrer_id']), 100,
                    f'Referral Completed Bonus (Booking #{booking_id})', 'REFERRAL', pending_ref['referral_id']
                )

        # 7. Evaluate achievements
        _evaluate_achievements(conn, owner_id)

        conn.commit()
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': 'Payment verification failed.', 'detail': str(exc)}), 500
    finally:
        conn.close()

    return jsonify({
        'success': True,
        'already_processed': False,
        'booking_id': booking_id,
        'status': 'CONFIRMED',
        'payment_status': 'PAID',
        'transaction_ref': txn_ref,
        'ticket_code': ticket_code,
        'amount_paid': amount,
        'points_earned': points_earned,
    })


@app.route('/api/bookings/<int:booking_id>', methods=['GET'])
@login_required
def get_booking_detail(booking_id: int):
    user = get_current_user()
    conn = get_db_connection()
    row = conn.execute('''
        SELECT b.*,
               m.title as movie_title, m.poster_url, m.genre, m.duration,
               COALESCE(s.theater_name, c.cinema_name, 'CineHub IMAX') as theater_name,
               COALESCE(s.screen_type, 'Standard 2D') as screen_type,
               COALESCE(s.show_date, '') as show_date,
               COALESCE(s.show_time, '07:00 PM') as show_time,
               c.area as cinema_area, c.city as cinema_city,
               p.transaction_ref, p.payment_method, p.payment_status as gateway_status
        FROM bookings b
        LEFT JOIN movies m ON b.movie_id = m.movie_id
        LEFT JOIN showtimes s ON b.showtime_id = s.showtime_id
        LEFT JOIN cinemas c ON s.cinema_id = c.cinema_id
        LEFT JOIN payments p ON p.payment_id = (
            SELECT payment_id FROM payments WHERE booking_id = b.booking_id ORDER BY payment_id DESC LIMIT 1
        )
        WHERE b.booking_id = ?
    ''', (booking_id,)).fetchone()

    if not row:
        conn.close()
        return jsonify({'error': 'Booking not found.'}), 404

    if row['user_id'] is None or (int(row['user_id']) != user['user_id'] and user['role'] != 'admin'):
        if user['role'] != 'admin':
            conn.close()
            return jsonify({'error': 'You are not authorized to view this ticket.'}), 403

    food_rows = conn.execute(
        'SELECT * FROM booking_food WHERE booking_id = ? ORDER BY order_id',
        (booking_id,)
    ).fetchall()
    conn.close()

    data = dict(row)
    data['food_orders'] = [dict(f) for f in food_rows]
    data['ticket_code'] = data.get('ticket_code') or _generate_ticket_code(booking_id)
    return jsonify(data)


@app.route('/api/bookings/<int:booking_id>/cancel', methods=['POST'])
@login_required
def cancel_booking(booking_id: int):
    user = get_current_user()
    conn = get_db_connection()
    try:
        conn.execute('BEGIN EXCLUSIVE')
        booking = conn.execute('SELECT * FROM bookings WHERE booking_id = ?', (booking_id,)).fetchone()
        if not booking:
            conn.rollback()
            return jsonify({'error': 'Booking not found.'}), 404
        if (booking['user_id'] is None or int(booking['user_id']) != user['user_id']) and user['role'] != 'admin':
            conn.rollback()
            return jsonify({'error': 'Not authorized to cancel this booking.'}), 403
        if (booking['status'] or '').upper() == 'CANCELLED':
            conn.rollback()
            return jsonify({'error': 'Booking is already cancelled.'}), 409

        now_iso = utc_now().isoformat()
        conn.execute(
            "UPDATE bookings SET status = 'CANCELLED', payment_status = CASE WHEN payment_status='PAID' THEN 'REFUNDED' ELSE 'CANCELLED' END, updated_at = ? WHERE booking_id = ?",
            (now_iso, booking_id)
        )
        conn.execute("UPDATE booking_food SET order_status = 'CANCELLED' WHERE booking_id = ?", (booking_id,))
        conn.execute('DELETE FROM seat_locks WHERE showtime_id = ? AND user_id = ?', (booking['showtime_id'], booking['user_id'] or user['user_id']))
        conn.commit()
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': 'Failed to cancel booking.', 'detail': str(exc)}), 500
    finally:
        conn.close()
    return jsonify({'success': True, 'booking_id': booking_id, 'status': 'CANCELLED'})


@app.route('/api/tickets/verify/<string:ticket_code>', methods=['GET'])
def verify_ticket(ticket_code: str):
    code = ticket_code.strip().upper()
    conn = get_db_connection()
    booking = conn.execute('''
        SELECT b.booking_id, b.ticket_code, b.seats_booked, b.status, b.payment_status, b.total_amount,
               m.title as movie_title,
               COALESCE(s.theater_name, 'CineHub IMAX') as theater_name,
               COALESCE(s.screen_type, 'Standard 2D') as screen_type,
               COALESCE(s.show_date, '') as show_date,
               COALESCE(s.show_time, '') as show_time
        FROM bookings b
        LEFT JOIN movies m ON b.movie_id = m.movie_id
        LEFT JOIN showtimes s ON b.showtime_id = s.showtime_id
        WHERE UPPER(COALESCE(b.ticket_code, '')) = ?
    ''', (code,)).fetchone()
    if not booking:
        conn.close()
        return jsonify({'valid': False, 'error': 'Ticket code not found.'}), 404

    food_rows = conn.execute(
        'SELECT item_name, quantity, pickup_counter, order_status FROM booking_food WHERE booking_id = ?',
        (booking['booking_id'],)
    ).fetchall()
    conn.close()
    is_valid = (booking['status'] or '').upper() == 'CONFIRMED'
    return jsonify({
        'valid': is_valid,
        'ticket': dict(booking),
        'food_orders': [dict(f) for f in food_rows],
    })


@app.route('/api/users/<int:user_id>/bookings', methods=['GET'])
@login_required
def get_user_bookings(user_id: int):
    current = get_current_user()
    if current['user_id'] != user_id and current['role'] != 'admin':
        return jsonify({'error': 'You can only access your own booking history.'}), 403

    conn = get_db_connection()
    bookings = conn.execute('''
        SELECT b.booking_id, b.user_id, b.seats_booked, b.total_amount, b.discount_applied,
               b.promo_code, b.status, b.payment_status, b.ticket_code, b.created_at,
               m.title as movie_title, m.poster_url, m.genre,
               COALESCE(s.theater_name, 'CineHub IMAX') as theater_name,
               COALESCE(s.screen_type, 'Standard 2D') as screen_type,
               COALESCE(s.show_date, '') as show_date,
               COALESCE(s.show_time, '07:00 PM') as show_time
        FROM bookings b
        LEFT JOIN movies m ON b.movie_id = m.movie_id
        LEFT JOIN showtimes s ON b.showtime_id = s.showtime_id
        WHERE b.user_id = ?
        ORDER BY b.booking_id DESC
    ''', (user_id,)).fetchall()
    conn.close()
    return jsonify([dict(b) for b in bookings])


# ---------------------------------------------------------------------------
# Rewards, Achievements & Referral APIs (Fully Dynamic)
# ---------------------------------------------------------------------------
@app.route('/api/rewards', methods=['GET'])
def list_rewards():
    current = get_current_user()
    conn = get_db_connection()
    rows = conn.execute('SELECT * FROM rewards WHERE active = 1 ORDER BY points_required ASC').fetchall()
    summary = _compute_user_rewards_summary(conn, current['user_id']) if current else None
    conn.close()

    result = []
    for r in rows:
        item = dict(r)
        if summary:
            item['can_afford'] = summary['points'] >= item['points_required']
            item['tier_eligible'] = _tier_meets_minimum(summary['tier_name'], item['minimum_tier'])
        result.append(item)
    return jsonify(result)


@app.route('/api/users/<int:user_id>/rewards', methods=['GET'])
@login_required
def get_user_rewards(user_id: int):
    current = get_current_user()
    if current['user_id'] != user_id and current['role'] != 'admin':
        return jsonify({'error': 'Access denied.'}), 403
    conn = get_db_connection()
    summary = _compute_user_rewards_summary(conn, user_id)
    conn.close()
    if not summary:
        return jsonify({'error': 'User not found.'}), 404
    return jsonify(summary)


@app.route('/api/users/<int:user_id>/reward-history', methods=['GET'])
@login_required
def get_user_reward_history(user_id: int):
    current = get_current_user()
    if current['user_id'] != user_id and current['role'] != 'admin':
        return jsonify({'error': 'Access denied.'}), 403
    conn = get_db_connection()
    rows = conn.execute(
        'SELECT * FROM reward_transactions WHERE user_id = ? ORDER BY transaction_id DESC LIMIT 100',
        (user_id,)
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.route('/api/users/<int:user_id>/achievements', methods=['GET'])
@login_required
def get_user_achievements(user_id: int):
    current = get_current_user()
    if current['user_id'] != user_id and current['role'] != 'admin':
        return jsonify({'error': 'Access denied.'}), 403
    conn = get_db_connection()
    badges = _evaluate_achievements(conn, user_id)
    conn.commit()
    conn.close()
    return jsonify(badges)


def _redeem_reward_impl(user_id: int, reward_id: int):
    conn = get_db_connection()
    try:
        conn.execute('BEGIN EXCLUSIVE')
        reward = conn.execute('SELECT * FROM rewards WHERE reward_id = ? AND active = 1', (reward_id,)).fetchone()
        if not reward:
            conn.rollback()
            return jsonify({'error': 'Reward not found or inactive.'}), 404

        summary = _compute_user_rewards_summary(conn, user_id)
        if not summary:
            conn.rollback()
            return jsonify({'error': 'User not found.'}), 404

        if not _tier_meets_minimum(summary['tier_name'], reward['minimum_tier']):
            conn.rollback()
            return jsonify({'error': f'Requires {reward["minimum_tier"]} tier (you are {summary["tier_name"]}).'}), 403

        pts_req = int(reward['points_required'])
        if summary['points'] < pts_req:
            conn.rollback()
            return jsonify({'error': f'Not enough points. Need {pts_req}, you have {summary["points"]}.'}), 400

        # Prevent duplicate active redemption of the exact same reward
        dup = conn.execute(
            "SELECT redemption_code FROM user_rewards WHERE user_id = ? AND reward_id = ? AND status = 'ACTIVE'",
            (user_id, reward_id)
        ).fetchone()
        if dup:
            conn.rollback()
            return jsonify({
                'error': f'You already have an unused voucher for this reward ({dup["redemption_code"]}). Use it at checkout first.'
            }), 409

        code = f'CINE-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}'
        conn.execute('UPDATE users SET reward_points = reward_points - ? WHERE user_id = ?', (pts_req, user_id))
        conn.execute('''
            INSERT INTO user_rewards (user_id, reward_id, points_spent, redemption_code, status)
            VALUES (?, ?, ?, ?, 'ACTIVE')
        ''', (user_id, reward_id, pts_req, code))
        conn.execute('''
            INSERT INTO reward_transactions (user_id, points, transaction_type, reason, reference_type, reference_id)
            VALUES (?, ?, 'REDEEM', ?, 'REWARD', ?)
        ''', (user_id, -pts_req, f'Redeemed {reward["title"]}', reward_id))

        new_balance = conn.execute('SELECT reward_points FROM users WHERE user_id = ?', (user_id,)).fetchone()[0]
        conn.commit()
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': 'Redemption failed.', 'detail': str(exc)}), 500
    finally:
        conn.close()

    return jsonify({
        'success': True,
        'redemption_code': code,
        'reward_title': reward['title'],
        'points_spent': pts_req,
        'remaining_points': int(new_balance),
    }), 201


@app.route('/api/rewards/<int:reward_id>/redeem', methods=['POST'])
@login_required
def redeem_reward_by_id(reward_id: int):
    return _redeem_reward_impl(get_current_user()['user_id'], reward_id)


@app.route('/api/rewards/redeem', methods=['POST'])
@login_required
def redeem_reward_body():
    data = request.get_json(silent=True) or {}
    try:
        reward_id = int(data.get('reward_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'A valid reward_id is required.'}), 400
    return _redeem_reward_impl(get_current_user()['user_id'], reward_id)


@app.route('/api/referrals', methods=['POST'])
@login_required
def apply_referral():
    user = get_current_user()
    user_id = user['user_id']
    data = request.get_json(silent=True) or {}
    code = str(data.get('referral_code', '')).strip().upper()
    if not code:
        return jsonify({'error': 'Referral code is required.'}), 400

    conn = get_db_connection()
    try:
        conn.execute('BEGIN EXCLUSIVE')
        referrer = conn.execute(
            'SELECT user_id, full_name, referral_code FROM users WHERE UPPER(referral_code) = ?',
            (code,)
        ).fetchone()
        if not referrer:
            conn.rollback()
            return jsonify({'error': 'Referral code not found.'}), 404
        if int(referrer['user_id']) == user_id:
            conn.rollback()
            return jsonify({'error': 'You cannot apply your own referral code.'}), 400

        already = conn.execute(
            'SELECT 1 FROM referrals WHERE referee_user_id = ? OR LOWER(referee_email) = ?',
            (user_id, user['email'].lower())
        ).fetchone()
        if already:
            conn.rollback()
            return jsonify({'error': 'You have already used a referral code.'}), 409

        conn.execute('''
            INSERT INTO referrals (referrer_id, referee_email, referee_user_id, referral_code_used, status, reward_awarded)
            VALUES (?, ?, ?, ?, 'PENDING', 0)
        ''', (referrer['user_id'], user['email'].lower(), user_id, code))

        _credit_points(conn, user_id, 50, f'Referral Welcome Bonus ({code})', 'REFERRAL', referrer['user_id'])
        _evaluate_achievements(conn, int(referrer['user_id']))
        conn.commit()
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': 'Failed to apply referral code.', 'detail': str(exc)}), 500
    finally:
        conn.close()

    return jsonify({
        'success': True,
        'message': f'Referral code applied! You earned +50 bonus points. {referrer["full_name"]} gets +100 pts after your first booking.',
    }), 201


# ---------------------------------------------------------------------------
# Movie Reviews & Ratings APIs (wires existing movie_detail.html)
# ---------------------------------------------------------------------------
@app.route('/api/movies/<int:movie_id>/rating-summary', methods=['GET'])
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


@app.route('/api/movies/<int:movie_id>/reviews', methods=['GET'])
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


@app.route('/api/movies/<int:movie_id>/reviews', methods=['POST'])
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
        (user['user_id'], movie_id)
    ).fetchone()
    if already_reviewed:
        conn.close()
        return jsonify({'error': 'You have already reviewed this movie.'}), 409

    cur = conn.execute('''
        INSERT INTO reviews (user_id, movie_id, rating, review_text, is_spoiler, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'PUBLISHED', ?, ?)
    ''', (user['user_id'], movie_id, rating, text, is_spoiler, now_iso, now_iso))
    review_id = cur.lastrowid
    _credit_points(conn, user['user_id'], 25, f'Movie Review Bonus (Movie #{movie_id})', 'REVIEW', review_id)
    _evaluate_achievements(conn, user['user_id'])
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'review_id': review_id, 'points_awarded': 25}), 201


@app.route('/api/reviews/<int:review_id>/helpful', methods=['POST'])
@login_required
def mark_review_helpful(review_id: int):
    user = get_current_user()
    conn = get_db_connection()
    if not conn.execute('SELECT 1 FROM reviews WHERE review_id = ?', (review_id,)).fetchone():
        conn.close()
        return jsonify({'error': 'Review not found.'}), 404
    conn.execute(
        'INSERT OR IGNORE INTO review_helpful_votes (review_id, user_id) VALUES (?, ?)',
        (review_id, user['user_id'])
    )
    cnt = conn.execute('SELECT COUNT(*) FROM review_helpful_votes WHERE review_id = ?', (review_id,)).fetchone()[0]
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'helpful_count': cnt})


@app.route('/api/reviews/<int:review_id>/report', methods=['POST'])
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
        (review_id, user['user_id'], reason)
    )
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'message': 'Review reported.'}), 201


# ---------------------------------------------------------------------------
# Protected Admin APIs & Automation Routes
# ---------------------------------------------------------------------------
@app.route('/api/movies', methods=['POST'])
@admin_required
def admin_create_movie():
    data = request.get_json(silent=True) or {}
    title = str(data.get('title', '')).strip()
    genre = str(data.get('genre', '')).strip()
    desc = str(data.get('description', '')).strip()
    poster_url = str(data.get('poster_url', '')).strip()
    trailer_url = _to_youtube_embed(str(data.get('trailer_url', '')).strip())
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

    dur_mins = _parse_duration_mins(data.get('duration_mins') or data.get('duration'))
    dur_str = _format_duration(dur_mins)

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


@app.route('/api/movies/<int:movie_id>', methods=['PUT', 'PATCH'])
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
    trailer_url = _to_youtube_embed(str(trailer_raw).strip())
    status = str(data.get('status', movie['status'] or 'NOW_SHOWING')).strip().upper()
    if status not in ('NOW_SHOWING', 'UPCOMING', 'ARCHIVED'):
        status = 'NOW_SHOWING'

    try:
        rating = float(data.get('rating', movie['rating'] or 0))
    except (TypeError, ValueError):
        conn.close()
        return jsonify({'error': 'Invalid rating value.'}), 400

    dur_in = data.get('duration_mins') or data.get('duration') or movie['duration_mins'] or movie['duration']
    dur_mins = _parse_duration_mins(dur_in)
    dur_str = _format_duration(dur_mins)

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


@app.route('/api/movies/<int:movie_id>', methods=['DELETE'])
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
            'message': f'"{movie["title"]}" has {booking_cnt} booking(s) and was archived to preserve history.'
        })

    conn.execute('DELETE FROM showtimes WHERE movie_id = ?', (movie_id,))
    conn.execute('DELETE FROM movies WHERE movie_id = ?', (movie_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'action': 'deleted', 'message': f'"{movie["title"]}" deleted.'})


@app.route('/api/admin/rewards-stats', methods=['GET'])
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
            (u['user_id'],)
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


@app.route('/api/admin/overview', methods=['GET'])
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


@app.route('/api/admin/bookings', methods=['GET'])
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


@app.route('/api/admin/sync-movies', methods=['POST'])
@admin_required
def trigger_movie_sync():
    api_key = request.headers.get('X-TMDB-KEY') or (request.get_json(silent=True) or {}).get('api_key')
    result = sync_tmdb_catalog(api_key=api_key)
    return jsonify(result)


@app.route('/api/admin/refresh-showtimes', methods=['POST'])
@admin_required
def trigger_refresh_showtimes():
    payload = request.get_json(silent=True) or {}
    try:
        days_ahead = int(payload.get('days_ahead', 3))
    except (TypeError, ValueError):
        return jsonify({'error': 'days_ahead must be an integer between 1 and 7.'}), 400
    days_ahead = max(1, min(days_ahead, 7))
    result = refresh_upcoming_showtimes(db_path=DB_PATH, days_ahead=days_ahead)
    code = 200 if result.get('status') == 'success' else 500
    return jsonify(result), code


@app.route('/api/admin/archive-shows', methods=['POST'])
@admin_required
def trigger_archive_cleanup():
    result = archive_expired_shows(db_path=DB_PATH)
    code = 200 if result.get('status') != 'error' else 500
    return jsonify(result), code


@app.route('/api/admin/legacy-bookings', methods=['GET'])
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


@app.route('/api/admin/users', methods=['GET'])
@admin_required
def admin_list_users():
    conn = get_db_connection()
    rows = conn.execute('SELECT user_id, full_name, email, role FROM users ORDER BY user_id ASC').fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.route('/api/admin/legacy-bookings/assign', methods=['POST'])
@admin_required
def admin_assign_legacy_bookings():
    """
    Explicit, admin-confirmed migration tool to attach legacy (user_id IS NULL)
    bookings to a chosen existing user account (never automatic or random).
    """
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
                (target_user_id, utc_now().isoformat())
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
                (target_user_id, utc_now().isoformat(), bid)
            )
            migrated = cur.rowcount

        conn.commit()
    except Exception as exc:
        conn.rollback()
        app.logger.error(f'[LegacyMigration] Error assigning legacy bookings: {exc}')
        return jsonify({'error': 'Failed to assign legacy bookings.', 'detail': str(exc)}), 500
    finally:
        conn.close()

    app.logger.info(
        f'[LegacyMigration] Admin assigned {migrated} legacy booking(s) to user #{target_user_id} ({target["email"]}).'
    )
    return jsonify({
        'success': True,
        'migrated_count': migrated,
        'target_user': dict(target),
        'message': f'Assigned {migrated} legacy booking(s) to {target["full_name"]} ({target["email"]}).',
    })


@app.route('/api/admin/catalog-status', methods=['GET'])
@app.route('/api/admin/catalog-stats', methods=['GET'])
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
        'scheduler_running': bool(scheduler.running),
        'server_time_local': now_local,
    })


# ---------------------------------------------------------------------------
# Centralized Error Handlers (consistent JSON for API routes)
# ---------------------------------------------------------------------------
@app.errorhandler(404)
def handle_404(err):
    if request.path.startswith('/api/'):
        return jsonify({'error': 'API endpoint not found.'}), 404
    return err


@app.errorhandler(500)
def handle_500(err):
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Internal server error.'}), 500
    return err


@app.after_request
def add_no_cache_for_dynamic_responses(response):
    if request.path.startswith('/api/cinemas') or request.path.startswith('/api/cities') or request.path in ('/cinema-explorer', '/cinemas'):
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
    return response


if __name__ == '__main__':
    app.run(debug=True, port=5000)
