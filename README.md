# CineHub — Movie Ticket Booking Platform

A modular full-stack movie ticket booking application built with **Flask Blueprints**, **SQLite**, **Tailwind CSS**, **Leaflet.js**, and **Flask-APScheduler**.

---

## Architecture Overview

CineHub uses a layered Flask architecture separating HTTP routing, business logic, and SQLite persistence:

- **`app.py`**: Slim application factory (`create_app()`), Blueprint registration, APScheduler background jobs, JSON error handlers, and dynamic cache headers.
- **`db.py`**: SQLite connection management (WAL mode, foreign keys enabled), idempotent schema creation, safe migrations, seed routines, and shared parsing/formatting utilities.
- **`routes/`**: Five cohesive Flask Blueprints preserving all web pages and REST API routes.
- **`services/`**: Domain logic isolated from route handlers (`pricing.py`, `rewards.py`, `movie_sync.py`).
- **`templates/base.html`**: Shared Jinja2 base layout inherited by all 14 page templates (`Plus Jakarta Sans`, Tailwind CSS CDN, Font Awesome 6 CDN, `static/style.css`, `static/app_common.js`, shared navbar, footer, and mobile drawer/bottom navigation hooks).
- **`tests/test_api.py`**: Automated `pytest` API and security suite running against an isolated temporary SQLite database.

---

## Project Structure

```text
CineHub/
├── app.py                      # Application factory, Blueprints, scheduler, error handlers
├── db.py                       # SQLite helpers, schema, safe migrations, CLI runner
├── requirements.txt            # Runtime Python dependencies
├── requirements-dev.txt        # Development/test dependencies (pytest)
├── README.md                   # Documentation
├── cinematic_pulse.db          # SQLite database (auto-initialized on startup)
│
├── routes/
│   ├── __init__.py             # Blueprint exports
│   ├── auth.py                 # Auth pages, session APIs, login/admin decorators
│   ├── movies.py               # Catalog, search, cinemas map, reviews & ratings
│   ├── bookings.py             # Showtimes, food items, seat locking, bookings, payments, QR verify
│   ├── rewards.py              # Loyalty dashboard, catalog, history, badges, referrals
│   └── admin.py                # Protected admin dashboard, movie CRUD, legacy bookings, automation
│
├── services/
│   ├── __init__.py
│   ├── pricing.py              # Server-side seat tiers, food validation, promo & voucher discounts
│   ├── rewards.py              # Dynamic tier rules, achievements, points ledger, redemption
│   └── movie_sync.py           # TMDb ingestion, rolling showtime refresh, safe expiration
│
├── static/
│   ├── app_common.js           # Shared API client, auth nav, toasts, modals, trailer player, mobile nav
│   └── style.css               # Shared CineHub design system (typography, skeletons, modal animations)
│
├── templates/
│   ├── base.html               # Shared Jinja2 base layout
│   ├── index.html              # Home page with dynamic hero carousel & live search
│   ├── search_results.html     # Movie & genre search results
│   ├── movie_detail.html       # Movie details, trailer modal, ratings & reviews
│   ├── cinema_explorer.html    # Interactive Leaflet map, city modal & showtimes
│   ├── pick_showtime.html      # Dynamic date/theater/format showtime picker
│   ├── select_seats.html       # Live seat map with temporary 7-minute seat locks
│   ├── food_snacks.html        # Concession catalog & cart
│   ├── payment.html            # Server-verified checkout, promo codes & demo gateway
│   ├── digital_ticket.html     # Digital boarding pass with QR code & print view
│   ├── booking_history.html    # Private user booking history & cancellation
│   ├── rewards.html            # Loyalty points, vouchers, achievements & referrals
│   ├── login.html              # Sign in & registration tabs
│   ├── admin_dashboard.html    # Protected admin panel & legacy booking management
│   └── admin_forbidden.html    # 403 page for non-admin users
│
└── tests/
    └── test_api.py             # Automated pytest suite (uses isolated temporary DB)
```

---

## Tech Stack

| Layer | Technology | Purpose |
|---|---|---|
| **Backend** | Python 3.x, Flask 3.x | Web framework & Blueprints |
| **Database** | SQLite 3 (WAL mode, FK ON) | Persistent relational storage |
| **Auth & Security** | Werkzeug password hashing, HttpOnly SameSite cookies | Session authentication & RBAC |
| **Scheduling** | Flask-APScheduler | Hourly showtime expiration & daily 04:00 AM TMDb sync |
| **External API** | Requests → TMDb `/movie/now_playing` | Catalog ingestion (with curated fallback) |
| **Frontend** | Jinja2, Tailwind CSS (CDN), Font Awesome 6 (CDN), Leaflet.js 1.9.4 (CDN), Vanilla JS | Responsive dark cinematic UI & interactive map |
| **Typography** | Plus Jakarta Sans (Google Fonts) | Consistent site-wide typography |
| **Testing** | pytest | Automated API & security verification |

---

## Installation & Local Setup

### 1. Create and Activate a Virtual Environment

```bash
python -m venv venv

# Windows (PowerShell)
venv\Scripts\activate

# macOS / Linux
source venv/bin/activate
```

### 2. Install Dependencies

```bash
pip install -r requirements.txt
pip install -r requirements-dev.txt
```

### 3. Optional Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `FLASK_SECRET_KEY` | `dev-cinehub-secret-change-in-production` | Flask session signing key |
| `ADMIN_DEFAULT_EMAIL` | `admin@cinehub.com` | Default admin seeded if no admin exists |
| `ADMIN_DEFAULT_PASSWORD` | `admin123` | Password for seeded default admin |
| `TMDB_API_KEY` | *(unset — uses curated fallback)* | Live TMDb API key for `/movie/now_playing` |
| `FLASK_ENV` | `development` | Set to `production` to skip dev auto-refresh |
| `CINEHUB_AUTO_REFRESH_SHOWS` | `1` | Set to `0` to disable dev rolling showtime check |
| `CINEHUB_DISABLE_SCHEDULER` | `0` | Set to `1` to disable APScheduler startup |
| `CINEHUB_DB_PATH` | `cinematic_pulse.db` | Override SQLite path (used by tests) |

### 4. Initialize or Migrate the Database *(Optional)*

`app.py` automatically runs `db.init_all_dbs()` safely at startup without deleting existing records. You can also run migrations manually:

```bash
python db.py
```

### 5. Run CineHub Locally

```bash
python app.py
```

Open **[http://localhost:5000](http://localhost:5000)** in your browser.

---

## Implemented Features

1. **User Authentication & Sessions**: Registration (with +50 welcome points and optional referral code), hashed passwords (with transparent upgrade of legacy plaintext rows), login/logout, session checks, and role-based access control (`user` / `admin`).
2. **Dynamic Movie Catalog & Hero Carousel**: Homepage carousel powered by `GET /api/movies`, horizontal movie card grid, shimmer skeleton loaders, and embedded YouTube trailer modal (`CineHub.openTrailerModal`).
3. **Movie Search & Filtering**: Live auto-suggest dropdown in the navbar plus server-rendered `/search?q=` results by title and genre.
4. **Movie Details, Ratings & Reviews**: Full synopsis, rating summary & distribution bars, spoiler-blurred reviews, star/verified filters, sorting, helpful votes, reporting, and +25 review bonus points.
5. **Cinema Explorer & Interactive Map**: Dark-styled OpenStreetMap/Leaflet map covering 26 seeded cinemas across 8 Indian cities (Mumbai, Delhi, Pune, Bengaluru, Hyderabad, Chennai, Kolkata, Thane) with city selector modal, distance/price/format/facility filters, smart matcher, and cinema showtime modal.
6. **Dynamic Showtime Selection**: Date chips, theater grouping, format filters, and real-time remaining seat counts via `GET /api/movies/<id>/showtimes`.
7. **Interactive Seat Selection & Locking**: Curved multi-tier seat map (Standard ₹300, Executive ₹380, Premium ₹450; 62 seats total), live polling, 7-minute temporary locks (`POST`/`DELETE /api/seats/lock`), expiration cleanup, and `409 Conflict` protection.
8. **Food & Snacks Ordering**: Concession menu with categories/combos, quantity controls, server-side subtotal calculation, and persisted `booking_food` records.
9. **Server-Side Checkout & Demo Payment Verification**: Strict backend price calculation (`POST /api/pricing/calculate`, `POST /api/bookings`), built-in promo codes (`CINE100`, `FIRST50`, `SNACK50`), redeemed reward voucher support, and idempotent demo gateway verification (`POST /api/payments/verify`). *No real money is charged.*
10. **Booking History & Cancellation**: Private account history (`GET /api/users/<id>/bookings`) with ownership checks and cancellation that releases locks and marks food/payment status.
11. **Digital Ticket & QR Verification**: Printable boarding pass displaying booking ID, seats, snack orders, QR codes, and public verification endpoint (`GET /api/tickets/verify/<ticket_code>`).
12. **CineHub Rewards, Badges & Referrals**: Dynamic tier progression (`BRONZE` 1.0x → `SILVER` 1.1x → `GOLD` 1.25x → `PLATINUM` 1.5x), points ledger, active vouchers, automated achievement unlocking (5 badges), duplicate-redemption protection, and referral bonus flow.
13. **Protected Admin Dashboard**: Restricted to `role = 'admin'` (redirects unauthenticated users to `/login?next=/admin` and renders HTTP `403` for non-admin accounts). Includes revenue/user/rewards analytics, movie CRUD, catalog automation controls, and **Legacy Bookings** management (`user_id IS NULL`) with explicit admin-confirmed assignment.
14. **Showtime Refresh & Safe Expiration**: Rolling 3-day `refresh_upcoming_showtimes()` with duplicate-slot unique index, dev-only startup gap fill, and safe `archive_expired_shows()` that expires only past `YYYY-MM-DD HH:MM` screenings without auto-archiving movies.

> **Note:** A `wishlist` table (plus legacy `group_members`, `recommendation_logs`, `search_history`, and `user_preferences` tables) may exist in SQLite from earlier iterations, but no active UI or API endpoints currently expose them.

---

## Routes & API Reference

### Page Routes

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/` | Public | Homepage & dynamic featured hero |
| `GET` | `/login`, `/register` | Public | Sign-in / registration page |
| `GET` | `/movie/<id>`, `/movie-detail` | Public | Movie details, trailer & reviews |
| `GET` | `/cinema-explorer`, `/cinemas` | Public | Interactive map & theater browser |
| `GET` | `/search?q=` | Public | Search results by title or genre |
| `GET` | `/pick-showtime` | Public | Showtime picker |
| `GET` | `/select-seats` | Public | Seat map & temporary locking |
| `GET` | `/food-snacks` | Public | Concession ordering |
| `GET` | `/payment` | Session (UI redirect) | Checkout & promo/voucher application |
| `GET` | `/digital-ticket` | Session (API check) | Printable QR ticket pass |
| `GET` | `/booking-history` | Session (UI gate) | Private user booking history |
| `GET` | `/rewards` | Session (UI gate) | Loyalty dashboard & redemption |
| `GET` | `/admin` | Admin | Protected admin dashboard (`403` for non-admins) |

### Authentication APIs (`routes/auth.py`)

| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `POST` | `/api/auth/register` | Public | Create user account, credit +50 pts, apply optional referral |
| `POST` | `/api/auth/login` | Public | Sign in and establish session cookie |
| `POST` | `/api/auth/logout` | Public | Clear active session |
| `GET` | `/api/auth/me` | Session | Return authenticated user profile (`401` if guest) |

### Catalog, Cinemas & Reviews APIs (`routes/movies.py`)

| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `GET` | `/api/movies` | Public | List movies (`?status=NOW_SHOWING\|UPCOMING\|ARCHIVED\|ALL&q=`) |
| `GET` | `/api/movies/<id>` | Public | Movie details with review count & average |
| `GET` | `/api/cinemas` | Public | List cinemas (`?city=` filter) |
| `GET` | `/api/cities` | Public | Distinct cities with cinema counts & coordinates |
| `GET` | `/api/cinemas/<id>/showtimes` | Public | Cinema metadata and active grouped showtimes |
| `GET` | `/api/movies/<id>/rating-summary` | Public | Star distribution, average rating, recommendation % |
| `GET` | `/api/movies/<id>/reviews` | Public | Paginated, filterable, sortable reviews |
| `POST` | `/api/movies/<id>/reviews` | Login | Create review (+25 pts, once per user per movie) |
| `POST` | `/api/reviews/<id>/helpful` | Login | Upvote a review (idempotent per user) |
| `POST` | `/api/reviews/<id>/report` | Login | Submit moderation report for a review |

### Bookings, Seats, Pricing, Payments & QR APIs (`routes/bookings.py`)

| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `GET` | `/api/movies/<id>/showtimes` | Public | Active showtimes (`?date=`) with seat availability counts |
| `GET` | `/api/showtimes/<id>` | Public | Showtime details joined with movie & cinema |
| `GET` | `/api/food-items` | Public | Concession catalog |
| `GET` | `/api/showtimes/<id>/seats` | Public | Booked seats, active foreign locks, caller locks & tiers |
| `POST` | `/api/seats/lock` | Login | Atomically hold 1–8 seats for 7 minutes (`409` on conflict) |
| `DELETE` | `/api/seats/lock` | Login | Release caller's active seat locks |
| `POST` | `/api/pricing/calculate` | Public/Login | Server-side ticket, fee, food & promo/voucher breakdown |
| `POST` | `/api/bookings` | Login | Create `PENDING` booking using server-computed totals |
| `POST` | `/api/payments/verify` | Login | Idempotent payment verification, confirmation, points & referrals |
| `GET` | `/api/bookings/<id>` | Owner/Admin | Booking detail with food orders & payment ref |
| `POST` | `/api/bookings/<id>/cancel` | Owner/Admin | Cancel booking, release locks, mark refund status |
| `GET` | `/api/tickets/verify/<code>` | Public | Verify QR ticket code validity & snacks |
| `GET` | `/api/users/<id>/bookings` | Owner/Admin | Private booking history for `user_id` |

### Rewards & Referrals APIs (`routes/rewards.py`)

| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `GET` | `/api/rewards` | Public/Login | Active rewards catalog with affordability & tier flags |
| `GET` | `/api/users/<id>/rewards` | Owner/Admin | Live points balance, tier, multiplier & active vouchers |
| `GET` | `/api/users/<id>/reward-history` | Owner/Admin | Last 100 earn/redeem ledger transactions |
| `GET` | `/api/users/<id>/achievements` | Owner/Admin | Evaluate and return all 5 achievement badges |
| `POST` | `/api/rewards/<id>/redeem` | Login | Redeem reward voucher by path ID |
| `POST` | `/api/rewards/redeem` | Login | Redeem reward voucher by JSON `reward_id` |
| `POST` | `/api/referrals` | Login | Apply another user's referral code (+50 pts; +100 to referrer on first booking) |

### Admin & Automation APIs (`routes/admin.py`)

All endpoints below require `role = 'admin'` (`401` if unauthenticated, `403` if non-admin).

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/api/movies` | Create movie & auto-generate initial showtimes if `NOW_SHOWING` |
| `PUT` / `PATCH` | `/api/movies/<id>` | Update movie details (`manual_archive` set when `ARCHIVED`) |
| `DELETE` | `/api/movies/<id>` | Delete unused movie or safely archive if bookings exist |
| `GET` | `/api/admin/overview` | Confirmed revenue, confirmed/cancelled counts, total users |
| `GET` | `/api/admin/rewards-stats` | Issued/redeemed points, active rewards, Platinum member count |
| `GET` | `/api/admin/bookings` | Latest 30 bookings across all accounts |
| `GET` | `/api/admin/users` | List registered user accounts |
| `GET` | `/api/admin/legacy-bookings` | List preserved bookings where `user_id IS NULL` |
| `POST` | `/api/admin/legacy-bookings/assign` | Explicitly assign one or all legacy bookings to a user |
| `POST` | `/api/admin/refresh-showtimes` | Generate missing rolling upcoming showtimes (`days_ahead` 1–7) |
| `POST` | `/api/admin/sync-movies` | Trigger TMDb catalog sync (or curated fallback) |
| `POST` | `/api/admin/archive-shows` | Expire strictly past active showtimes (never archives movies) |
| `GET` | `/api/admin/catalog-status`, `/api/admin/catalog-stats` | Movie/showtime counts, legacy booking count & scheduler status |

---

## Database Schema (`cinematic_pulse.db`)

Core tables managed by `db.py` (with WAL mode and `PRAGMA foreign_keys = ON`):

- **`users`**: `user_id`, `full_name`, `email` (UNIQUE), `password`, `reward_points`, `referral_code` (partial UNIQUE index), `role`, `birthday`, `last_login_date`, `created_at`
- **`movies`**: `movie_id`, `title`, `genre`, `duration`, `duration_mins`, `rating`, `description`, `poster_url`, `trailer_url`, `status`, `tmdb_id`, `release_date`, `manual_archive`
- **`cinemas`**: `cinema_id`, `cinema_name`, `city`, `area`, `latitude`, `longitude`, `address`, `rating`, `distance_km`, `formats` (JSON), `facilities` (JSON), `premium_seating`, `parking`, `starting_price`, `badge`, `screens_count`, `image_url`
- **`showtimes`**: `showtime_id`, `cinema_id`, `movie_id`, `theater_name`, `show_date`, `show_time`, `show_time_24`, `screen_type`, `price`, `status` — unique partial index `idx_showtimes_unique_slot (cinema_id, movie_id, show_date, show_time_24)` prevents duplicate screenings
- **`bookings`**: `booking_id`, `user_id` (nullable for preserved legacy records), `movie_id`, `showtime_id`, `seats_booked`, `total_amount`, `discount_applied`, `promo_code`, `status`, `payment_status`, `ticket_code`, `group_code`, `created_at`, `updated_at`
- **`food_items`**: `food_id`, `category`, `title`, `description`, `price`, `image_url`, `is_combo`, `badge`
- **`booking_food`**: `order_id`, `booking_id`, `food_id`, `item_name`, `quantity`, `unit_price`, `total_price`, `pickup_counter`, `order_status`, `created_at`
- **`payments`**: `payment_id`, `booking_id`, `payment_gateway`, `payment_method`, `transaction_ref` (UNIQUE), `idempotency_key` (partial UNIQUE index), `amount`, `payment_status`, `created_at`
- **`seat_locks`**: `lock_id`, `showtime_id`, `seat_number`, `user_id`, `expires_at` — `UNIQUE (showtime_id, seat_number)`
- **`rewards`**: `reward_id`, `title`, `description`, `points_required`, `reward_type`, `reward_value`, `minimum_tier`, `active`
- **`user_rewards`**: `user_reward_id`, `user_id`, `reward_id`, `points_spent`, `redemption_code` (UNIQUE), `status`, `claimed_at`, `used_at`
- **`reward_transactions`**: `transaction_id`, `user_id`, `points`, `transaction_type`, `reason`, `reference_type`, `reference_id`, `created_at`
- **`user_achievements`**: `achievement_id`, `user_id`, `badge_key`, `unlocked_at` — `UNIQUE (user_id, badge_key)`
- **`referrals`**: `referral_id`, `referrer_id`, `referee_email`, `referee_user_id`, `referral_code_used`, `reward_awarded`, `status`, `created_at`
- **`reviews`**: `review_id`, `user_id`, `movie_id`, `rating`, `review_text`, `is_spoiler`, `status`, `created_at`, `updated_at`
- **`review_helpful_votes`**: `vote_id`, `review_id`, `user_id`, `created_at` — `UNIQUE (review_id, user_id)`
- **`review_reports`**: `report_id`, `review_id`, `user_id`, `reason`, `status`, `created_at`
- **`wishlist`**: `wishlist_id`, `user_id`, `movie_id`, `added_at` — schema-only (`UNIQUE (user_id, movie_id)`)

*(Some existing databases may also retain earlier unused tables: `group_members`, `recommendation_logs`, `search_history`, and `user_preferences`.)*

---

## Automated Testing

Run the `pytest` API and security suite (configured to use an isolated temporary SQLite database — never modifies `cinematic_pulse.db`):

```bash
pip install pytest
pytest -v
```
