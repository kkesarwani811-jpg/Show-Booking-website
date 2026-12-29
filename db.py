"""
Shared SQLite database helpers, schema initialization, safe migrations,
and common parsing/validation utilities for CineHub.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

from werkzeug.security import generate_password_hash

DEFAULT_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cinematic_pulse.db')
DB_PATH = os.environ.get('CINEHUB_DB_PATH') or DEFAULT_DB_PATH

SEAT_TIERS = {
    'A': {'type': 'Standard', 'price': 300.0, 'count': 8},
    'B': {'type': 'Standard', 'price': 300.0, 'count': 10},
    'C': {'type': 'Executive', 'price': 380.0, 'count': 10},
    'D': {'type': 'Executive', 'price': 380.0, 'count': 12},
    'E': {'type': 'Premium', 'price': 450.0, 'count': 12},
    'F': {'type': 'Premium', 'price': 450.0, 'count': 10},
}


def get_db_path(db_path: str | None = None) -> str:
    """Resolve the active SQLite database path."""
    if db_path:
        return db_path
    env_path = os.environ.get('CINEHUB_DB_PATH')
    if env_path and DB_PATH == DEFAULT_DB_PATH:
        return env_path
    return DB_PATH


def get_db_connection(db_path: str | None = None) -> sqlite3.Connection:
    """Open a WAL-mode SQLite connection with foreign keys enabled.

    Note: detect_types=sqlite3.PARSE_DECLTYPES is intentionally omitted to avoid
    Python 3.14 crashes on ISO-8601 timestamps containing 'T'.
    """
    conn = sqlite3.connect(get_db_path(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    conn.execute('PRAGMA journal_mode = WAL')
    return conn


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {r[1] for r in conn.execute(f'PRAGMA table_info({table_name})').fetchall()}


def safe_add_column(conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
    cols = table_columns(conn, table)
    if cols and col not in cols:
        conn.execute(f'ALTER TABLE {table} ADD COLUMN {col} {ddl}')


def parse_time_to_24h(time_str: str | None) -> str:
    """Convert '10:00 AM' or '07:00 PM (Prime)' to '10:00' or '19:00'."""
    if not time_str:
        return '18:00'
    parts = time_str.strip().split()
    if len(parts) >= 2:
        clean = f'{parts[0]} {parts[1].upper()}'
        for fmt in ('%I:%M %p', '%I:%M%p', '%H:%M'):
            try:
                return datetime.strptime(clean, fmt).strftime('%H:%M')
            except ValueError:
                pass
    try:
        return datetime.strptime(parts[0], '%H:%M').strftime('%H:%M')
    except ValueError:
        return '18:00'


def parse_booked_seats(seats_booked_str: str | None) -> list[str]:
    if not seats_booked_str:
        return []
    raw = str(seats_booked_str).strip()
    if raw.startswith('['):
        try:
            return [str(s).strip().upper() for s in json.loads(raw) if str(s).strip()]
        except (json.JSONDecodeError, ValueError):
            pass
    return [s.strip().upper() for s in raw.split(',') if s.strip()]


def is_valid_seat(seat_label: str) -> bool:
    if not seat_label or len(seat_label) < 2:
        return False
    row = seat_label[0].upper()
    cfg = SEAT_TIERS.get(row)
    if not cfg:
        return False
    num_part = seat_label[1:]
    if not num_part.isdigit():
        return False
    return 1 <= int(num_part) <= cfg['count']


def format_duration(minutes: int | None) -> str:
    if not minutes or minutes <= 0:
        return '2h 20m'
    return f'{minutes // 60}h {minutes % 60:02d}m'


def parse_duration_mins(duration_val) -> int:
    if isinstance(duration_val, int):
        return max(1, duration_val)
    s = str(duration_val or '').strip()
    if s.isdigit():
        return max(1, int(s))
    m_hr = re.search(r'(\d+)\s*h', s, re.I)
    m_min = re.search(r'(\d+)\s*m', s, re.I)
    total = (int(m_hr.group(1)) * 60 if m_hr else 0) + (int(m_min.group(1)) if m_min else 0)
    return total if total > 0 else 140


def to_youtube_embed(url: str) -> str:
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


def is_hashed_password(pw: str) -> bool:
    return bool(pw) and (pw.startswith('scrypt:') or pw.startswith('pbkdf2:') or pw.startswith('argon2:'))


def generate_referral_code(full_name: str, user_id: int | None = None) -> str:
    clean = re.sub(r'[^A-Za-z]', '', full_name or 'USER').upper()[:4] or 'USER'
    suffix = str(user_id) if user_id else secrets.token_hex(2).upper()
    return f'CINE{clean}{suffix}'


def generate_ticket_code(booking_id: int) -> str:
    return f'CH-{booking_id}-{secrets.token_hex(3).upper()}'


def normalize_food_row(row) -> dict:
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


def init_all_dbs(db_path: str | None = None) -> dict:
    """Safely initialize schema, run idempotent migrations, and seed empty tables.

    Never deletes or resets existing records.
    """
    conn = get_db_connection(db_path)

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
            release_date  TEXT,
            manual_archive INTEGER DEFAULT 0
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
    safe_add_column(conn, 'users', 'role', "TEXT DEFAULT 'user'")
    safe_add_column(conn, 'users', 'referral_code', 'TEXT')
    safe_add_column(conn, 'users', 'birthday', 'TEXT')
    safe_add_column(conn, 'users', 'last_login_date', 'TEXT')
    safe_add_column(conn, 'users', 'created_at', 'TIMESTAMP')

    safe_add_column(conn, 'movies', 'duration', "TEXT DEFAULT '2h 30m'")
    safe_add_column(conn, 'movies', 'duration_mins', 'INTEGER')
    safe_add_column(conn, 'movies', 'status', "TEXT DEFAULT 'NOW_SHOWING'")
    safe_add_column(conn, 'movies', 'tmdb_id', 'INTEGER')
    safe_add_column(conn, 'movies', 'description', 'TEXT')
    safe_add_column(conn, 'movies', 'release_date', 'TEXT')
    safe_add_column(conn, 'movies', 'manual_archive', 'INTEGER DEFAULT 0')

    safe_add_column(conn, 'showtimes', 'cinema_id', 'INTEGER')
    safe_add_column(conn, 'showtimes', 'screen_type', "TEXT DEFAULT 'Standard 2D'")
    safe_add_column(conn, 'showtimes', 'show_date', 'TEXT')
    safe_add_column(conn, 'showtimes', 'show_time_24', 'TEXT')
    safe_add_column(conn, 'showtimes', 'status', "TEXT DEFAULT 'ACTIVE'")

    safe_add_column(conn, 'bookings', 'user_id', 'INTEGER')
    safe_add_column(conn, 'bookings', 'discount_applied', 'REAL DEFAULT 0')
    safe_add_column(conn, 'bookings', 'promo_code', 'TEXT')
    safe_add_column(conn, 'bookings', 'payment_status', "TEXT DEFAULT 'PENDING'")
    safe_add_column(conn, 'bookings', 'ticket_code', 'TEXT')
    safe_add_column(conn, 'bookings', 'updated_at', 'TIMESTAMP')

    safe_add_column(conn, 'payments', 'payment_method', 'TEXT')
    safe_add_column(conn, 'payments', 'idempotency_key', 'TEXT')
    safe_add_column(conn, 'payments', 'created_at', 'TIMESTAMP')

    safe_add_column(conn, 'referrals', 'referee_user_id', 'INTEGER')
    safe_add_column(conn, 'referrals', 'referral_code_used', 'TEXT')
    safe_add_column(conn, 'referrals', 'reward_awarded', 'INTEGER DEFAULT 0')

    safe_add_column(conn, 'reviews', 'created_at', 'TIMESTAMP')
    safe_add_column(conn, 'reviews', 'is_spoiler', 'INTEGER DEFAULT 0')
    safe_add_column(conn, 'reviews', 'status', "TEXT DEFAULT 'PUBLISHED'")

    # Backfill missing show_date / show_time_24 on legacy showtime rows
    today_iso = date.today().isoformat()
    legacy_shows = conn.execute(
        "SELECT showtime_id, show_time, show_date, show_time_24 FROM showtimes "
        "WHERE show_date IS NULL OR show_date = '' OR show_time_24 IS NULL OR show_time_24 = ''"
    ).fetchall()
    backfilled_shows = 0
    for r in legacy_shows:
        s_date = r['show_date'] or today_iso
        s_time_24 = r['show_time_24'] or parse_time_to_24h(r['show_time'])
        conn.execute(
            "UPDATE showtimes SET show_date = ?, show_time_24 = ?, status = COALESCE(status, 'ACTIVE') WHERE showtime_id = ?",
            (s_date, s_time_24, r['showtime_id']),
        )
        backfilled_shows += 1

    # Indexes for fast queries & integrity
    conn.execute('CREATE INDEX IF NOT EXISTS idx_seat_locks_showtime ON seat_locks (showtime_id, expires_at)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_bookings_showtime_status ON bookings (showtime_id, status)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_bookings_user ON bookings (user_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_showtimes_movie_date ON showtimes (movie_id, show_date)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_showtimes_schedule ON showtimes (show_date, show_time_24, status)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_movies_status ON movies (status)')
    conn.execute('''
        CREATE UNIQUE INDEX IF NOT EXISTS idx_showtimes_unique_slot
        ON showtimes (cinema_id, movie_id, show_date, show_time_24)
        WHERE cinema_id IS NOT NULL AND show_date IS NOT NULL AND show_time_24 IS NOT NULL
    ''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_reward_txns_user ON reward_transactions (user_id)')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_users_referral_code ON users (referral_code) WHERE referral_code IS NOT NULL')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_idempotency ON payments (idempotency_key) WHERE idempotency_key IS NOT NULL')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_user_ach_unique ON user_achievements (user_id, badge_key)')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_review_votes_unique ON review_helpful_votes (review_id, user_id)')

    # One-time safe recovery of real theatrical releases that the old
    # archive_expired_shows() job auto-archived when November slots expired.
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

    # Backfill ticket codes & payment_status for existing confirmed bookings (no data deleted!)
    unassigned = conn.execute("SELECT booking_id, status FROM bookings WHERE ticket_code IS NULL OR ticket_code = ''").fetchall()
    for b in unassigned:
        st = (b['status'] or '').upper()
        pstat = 'PAID' if st == 'CONFIRMED' else ('REFUNDED' if st == 'CANCELLED' else 'PENDING')
        conn.execute(
            'UPDATE bookings SET ticket_code = ?, payment_status = ? WHERE booking_id = ?',
            (generate_ticket_code(b['booking_id']), pstat, b['booking_id']),
        )

    # Backfill referral codes for existing users
    users_missing_ref = conn.execute("SELECT user_id, full_name FROM users WHERE referral_code IS NULL OR referral_code = ''").fetchall()
    for u in users_missing_ref:
        conn.execute(
            "UPDATE users SET referral_code = ?, role = COALESCE(NULLIF(role, ''), 'user') WHERE user_id = ?",
            (generate_referral_code(u['full_name'], u['user_id']), u['user_id']),
        )

    # Ensure movies have consistent status and duration fields
    conn.execute("UPDATE movies SET status = 'NOW_SHOWING' WHERE status IS NULL OR status = ''")
    for m in conn.execute('SELECT movie_id, duration, duration_mins FROM movies').fetchall():
        if not m['duration'] and m['duration_mins']:
            conn.execute('UPDATE movies SET duration = ? WHERE movie_id = ?', (format_duration(m['duration_mins']), m['movie_id']))
        elif m['duration'] and not m['duration_mins']:
            conn.execute('UPDATE movies SET duration_mins = ? WHERE movie_id = ?', (parse_duration_mins(m['duration']), m['movie_id']))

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
        conn.executemany('''
            INSERT INTO showtimes (cinema_id, movie_id, theater_name, show_date, show_time, show_time_24, screen_type, price, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE')
        ''', [
            (1, 1, 'CineMax IMAX Luxe', today_iso, '01:30 PM', '13:30', 'IMAX 3D', 400),
            (1, 1, 'CineMax IMAX Luxe', today_iso, '07:00 PM', '19:00', 'IMAX 3D (Prime)', 450),
            (2, 1, 'PVR ICON Gold',     today_iso, '04:30 PM', '16:30', '4DX 3D', 420),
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
        ("PVR Director's Cut", 'Delhi', 'Vasant Kunj', 28.5403, 77.1558, 'Ambience Mall, Nelson Mandela Marg, Vasant Kunj, New Delhi', 4.9, 2.3, '["IMAX","Dolby Atmos","4DX","3D"]', '["Premium Seating","Recliner Seats","Dolby Atmos","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 350, '✦ LUXURY LOUNGE', 9, 'https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?w=700'),
        ('INOX Insignia Epicuria', 'Delhi', 'Nehru Place', 28.5504, 77.2512, 'Epicuria Mall, Nehru Place Metro, New Delhi', 4.8, 3.8, '["Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Dolby Atmos","Parking","Food Court"]', 1, 1, 300, '🏆 TOP RATED', 6, 'https://images.unsplash.com/photo-1517604931442-7e0c8ed2963c?w=700'),
        ('Cinepolis DLF Avenue', 'Delhi', 'Saket', 28.5284, 77.2169, 'DLF Avenue Mall, Press Enclave Rd, Saket, New Delhi', 4.7, 4.9, '["IMAX","4DX","Dolby Atmos","3D","2D"]', '["Premium Seating","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 240, '🔥 MOST POPULAR', 8, 'https://images.unsplash.com/photo-1595769816263-9b910be24d5f?w=700'),
        ('PVR Priya IMAX', 'Delhi', 'Vasant Vihar', 28.5579, 77.1636, 'Basant Lok Community Centre, Vasant Vihar, New Delhi', 4.6, 5.6, '["IMAX","Dolby Atmos","2D"]', '["Premium Seating","Food Court","Wheelchair Accessible"]', 1, 1, 220, '✦ ICONIC IMAX', 4, 'https://images.unsplash.com/photo-1524712245354-2c4e5e7121c0?w=700'),
        ('Cinepolis Seasons Mall', 'Pune', 'Magarpatta', 18.5196, 73.9314, 'Seasons Mall, Magarpatta City, Hadapsar, Pune', 4.7, 2.5, '["IMAX","4DX","Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 240, '🔥 MOST POPULAR', 12, 'https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?w=700'),
        ('PVR Pavilion Mall', 'Pune', 'Shivajinagar', 18.5332, 73.8297, 'The Pavilion Mall, Senapati Bapat Rd, Pune', 4.8, 3.2, '["Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Dolby Atmos","Parking","Food Court"]', 1, 1, 280, '🏆 TOP RATED', 6, 'https://images.unsplash.com/photo-1517604931442-7e0c8ed2963c?w=700'),
        ('INOX Bund Garden', 'Pune', 'Bund Garden', 18.5382, 73.8768, 'Bund Garden Road, Sangamvadi, Pune', 4.5, 4.4, '["3D","2D","Dolby Atmos"]', '["Parking","Food Court","Wheelchair Accessible"]', 0, 1, 190, 'VALUE PICK', 5, 'https://images.unsplash.com/photo-1507676184212-d03ab07a01bf?w=700'),
        ('PVR IMAX Orion Mall', 'Bengaluru', 'Rajajinagar', 13.0110, 77.5549, 'Orion Mall, Brigade Gateway, Rajajinagar, Bengaluru', 4.9, 2.1, '["IMAX","4DX","Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Dolby Atmos","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 300, '✦ PREMIUM IMAX', 11, 'https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?w=700'),
        ('INOX Megaplex Mall of Asia', 'Bengaluru', 'Hebbal', 13.0706, 77.5906, 'Phoenix Mall of Asia, Bellary Rd, Hebbal, Bengaluru', 4.8, 4.5, '["IMAX","Dolby Atmos","4DX","3D"]', '["Premium Seating","Recliner Seats","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 280, '🏆 TOP RATED', 14, 'https://images.unsplash.com/photo-1595769816263-9b910be24d5f?w=700'),
        ('Cinepolis Nexus Shantiniketan', 'Bengaluru', 'Whitefield', 12.9896, 77.7282, 'Nexus Shantiniketan Mall, Whitefield, Bengaluru', 4.6, 6.2, '["Dolby Atmos","3D","2D"]', '["Premium Seating","Parking","Food Court"]', 1, 1, 210, '🔥 MOST POPULAR', 6, 'https://images.unsplash.com/photo-1524712245354-2c4e5e7121c0?w=700'),
        ('AMB Cinemas Gachibowli', 'Hyderabad', 'Gachibowli', 17.4582, 78.3638, 'Sarath City Capital Mall, Kondapur, Gachibowli, Hyderabad', 4.9, 2.0, '["Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Dolby Atmos","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 250, '🏆 TOP RATED', 7, 'https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?w=700'),
        ('Prasads Multiplex IMAX', 'Hyderabad', 'Necklace Road', 17.4126, 78.4659, 'NTR Gardens, Necklace Road, Hyderabad', 4.7, 3.6, '["IMAX","Dolby Atmos","3D","2D"]', '["Parking","Food Court","Wheelchair Accessible"]', 1, 1, 200, '✦ ICONIC SCREEN', 6, 'https://images.unsplash.com/photo-1517604931442-7e0c8ed2963c?w=700'),
        ('PVR Next Galleria', 'Hyderabad', 'Panjagutta', 17.4275, 78.4508, 'Next Galleria Mall, Panjagutta, Hyderabad', 4.6, 4.8, '["4DX","Dolby Atmos","3D","2D"]', '["Premium Seating","Parking","Food Court"]', 1, 1, 220, '🔥 MOST POPULAR', 8, 'https://images.unsplash.com/photo-1595769816263-9b910be24d5f?w=700'),
        ('Sathyam Cinemas', 'Chennai', 'Royapettah', 13.0554, 80.2584, '8 Thiruvika Rd, Royapettah, Chennai', 4.9, 1.9, '["Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Dolby Atmos","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 190, '🏆 LEGENDARY', 6, 'https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?w=700'),
        ('Palazzo Nexus Vijaya', 'Chennai', 'Vadapalani', 13.0507, 80.2102, 'Nexus Vijaya Mall, Arcot Rd, Vadapalani, Chennai', 4.8, 3.7, '["IMAX","Dolby Atmos","3D","2D"]', '["Premium Seating","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 240, '✦ IMAX EXPERIENCE', 9, 'https://images.unsplash.com/photo-1517604931442-7e0c8ed2963c?w=700'),
        ('PVR Grand Galada', 'Chennai', 'Pallavaram', 12.9675, 80.1492, 'Grand Galada Centre Mall, GST Rd, Pallavaram, Chennai', 4.5, 6.0, '["Dolby Atmos","2D","3D"]', '["Parking","Food Court"]', 0, 1, 160, 'VALUE PICK', 5, 'https://images.unsplash.com/photo-1507676184212-d03ab07a01bf?w=700'),
        ('INOX South City Mall', 'Kolkata', 'Jadavpur', 22.5015, 88.3614, 'South City Mall, Prince Anwar Shah Rd, Kolkata', 4.8, 2.4, '["IMAX","Dolby Atmos","3D","2D"]', '["Premium Seating","Recliner Seats","Parking","Food Court","Wheelchair Accessible"]', 1, 1, 250, '🏆 TOP RATED', 6, 'https://images.unsplash.com/photo-1489599849927-2ee91cede3ba?w=700'),
        ('PVR Mani Square', 'Kolkata', 'Kankurgachi', 22.5771, 88.4017, 'Mani Square Mall, EM Bypass, Kankurgachi, Kolkata', 4.6, 3.9, '["4DX","Dolby Atmos","3D","2D"]', '["Premium Seating","Parking","Food Court"]', 1, 1, 220, '🔥 MOST POPULAR', 4, 'https://images.unsplash.com/photo-1595769816263-9b910be24d5f?w=700'),
        ('Cinepolis Acropolis', 'Kolkata', 'Kasba', 22.5150, 88.3935, 'Acropolis Mall, Rajdanga Main Rd, Kasba, Kolkata', 4.5, 4.7, '["Dolby Atmos","3D","2D"]', '["Parking","Food Court","Wheelchair Accessible"]', 0, 1, 180, 'VALUE PICK', 4, 'https://images.unsplash.com/photo-1524712245354-2c4e5e7121c0?w=700'),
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
            (c_name, c_city),
        ).fetchone()
        if exists:
            continue
        cur = conn.execute('''
            INSERT INTO cinemas (cinema_name, city, area, latitude, longitude, address, rating, distance_km, formats, facilities, premium_seating, parking, starting_price, badge, screens_count, image_url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', c_row)
        new_cid = cur.lastrowid
        for d_off in range(3):
            s_date = (today_dt + timedelta(days=d_off)).isoformat()
            for m_idx, m_row in enumerate(active_movies_for_seed):
                s_time, s_24, s_type, s_price = slot_templates[(m_idx + d_off) % len(slot_templates)]
                conn.execute('''
                    INSERT OR IGNORE INTO showtimes (cinema_id, movie_id, theater_name, show_date, show_time, show_time_24, screen_type, price, status)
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
                ('CineHub Admin', admin_email, generate_password_hash(admin_pw), 'CINEADMIN1'),
            )

    legacy_cnt = conn.execute('SELECT COUNT(*) FROM bookings WHERE user_id IS NULL').fetchone()[0]
    conn.commit()
    conn.close()
    return {
        'db_path': get_db_path(db_path),
        'backfilled_showtimes': backfilled_shows,
        'legacy_bookings': legacy_cnt,
    }


if __name__ == '__main__':
    summary = init_all_dbs()
    print(f"Database initialized & migrated safely at {summary['db_path']}")
    print(f"  * Backfilled showtimes: {summary['backfilled_showtimes']}")
    print(f"  * Legacy bookings preserved (user_id IS NULL): {summary['legacy_bookings']}")
