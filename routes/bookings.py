"""
Bookings Blueprint: showtime lookup, food catalog, real-time seat locking,
server-side pricing, booking lifecycle, payment verification, and QR checks.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

from flask import Blueprint, jsonify, render_template, request

from db import (
    SEAT_TIERS,
    generate_ticket_code,
    get_db_connection,
    is_valid_seat,
    normalize_food_row,
    parse_booked_seats,
    utc_now,
)
from routes.auth import get_current_user, login_required
from services.pricing import (
    CONVENIENCE_FEE_PER_SEAT,
    LOCK_TTL_MINUTES,
    TOTAL_SEATS_PER_SHOW,
    calculate_order_pricing,
    resolve_discount,
    resolve_food_items,
    seat_price,
)
from services.rewards import compute_user_rewards_summary, credit_points, evaluate_achievements

bookings_bp = Blueprint('bookings', __name__)

SUPPORTED_PAYMENT_METHODS = {'UPI', 'CARD', 'WALLET', 'NETBANKING'}


# ---------------------------------------------------------------------------
# Booking Workflow Page Routes
# ---------------------------------------------------------------------------
@bookings_bp.route('/pick-showtime')
def pick_showtime():
    return render_template('pick_showtime.html')


@bookings_bp.route('/select-seats')
def select_seats():
    return render_template('select_seats.html')


@bookings_bp.route('/food-snacks')
def food_snacks_page():
    return render_template('food_snacks.html')


@bookings_bp.route('/payment')
def payment_page():
    return render_template('payment.html')


@bookings_bp.route('/booking-history')
def booking_history():
    return render_template('booking_history.html')


@bookings_bp.route('/digital-ticket')
def digital_ticket():
    return render_template('digital_ticket.html')


# ---------------------------------------------------------------------------
# Showtimes & Concessions APIs
# ---------------------------------------------------------------------------
@bookings_bp.route('/api/movies/<int:movie_id>/showtimes', methods=['GET'])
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
        booked_map.setdefault(br['showtime_id'], set()).update(parse_booked_seats(br['seats_booked']))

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


@bookings_bp.route('/api/showtimes/<int:showtime_id>', methods=['GET'])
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
        (showtime_id,),
    ).fetchall()
    booked_set: set[str] = set()
    for br in b_rows:
        booked_set.update(parse_booked_seats(br['seats_booked']))
    conn.close()

    data = dict(row)
    data['booked_count'] = len(booked_set)
    data['total_seats'] = TOTAL_SEATS_PER_SHOW
    data['available_count'] = max(0, TOTAL_SEATS_PER_SHOW - len(booked_set))
    return jsonify(data)


@bookings_bp.route('/api/food-items', methods=['GET'])
def get_food_items():
    conn = get_db_connection()
    items = conn.execute('SELECT * FROM food_items ORDER BY is_combo DESC, category, price').fetchall()
    conn.close()
    return jsonify([normalize_food_row(i) for i in items])


# ---------------------------------------------------------------------------
# Seat Availability & Temporary Locking APIs
# ---------------------------------------------------------------------------
@bookings_bp.route('/api/showtimes/<int:showtime_id>/seats', methods=['GET'])
def get_seat_availability(showtime_id: int):
    conn = get_db_connection()
    show = conn.execute('SELECT showtime_id FROM showtimes WHERE showtime_id = ?', (showtime_id,)).fetchone()
    if not show:
        conn.close()
        return jsonify({'error': 'Showtime not found'}), 404

    now_iso = utc_now().isoformat()
    conn.execute('DELETE FROM seat_locks WHERE showtime_id = ? AND expires_at <= ?', (showtime_id, now_iso))
    conn.commit()

    rows = conn.execute(
        "SELECT seats_booked FROM bookings WHERE showtime_id = ? AND UPPER(COALESCE(status, '')) = 'CONFIRMED'",
        (showtime_id,),
    ).fetchall()
    booked_seats: set[str] = set()
    for row in rows:
        booked_seats.update(parse_booked_seats(row['seats_booked']))

    current_user = get_current_user()
    uid = current_user['user_id'] if current_user else request.args.get('user_id', type=int)

    all_locks = conn.execute(
        'SELECT seat_number, user_id, expires_at FROM seat_locks WHERE showtime_id = ? AND expires_at > ?',
        (showtime_id, now_iso),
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


@bookings_bp.route('/api/seats/lock', methods=['POST'])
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

    invalid = [s for s in requested_seats if not is_valid_seat(s)]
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
            (showtime_id,),
        ).fetchall()
        booked_seats: set[str] = set()
        for r in booked_rows:
            booked_seats.update(parse_booked_seats(r['seats_booked']))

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

        placeholders = ','.join('?' for _ in requested_seats)
        conn.execute(
            f'DELETE FROM seat_locks WHERE showtime_id = ? AND user_id = ? AND seat_number NOT IN ({placeholders})',
            [showtime_id, user_id, *requested_seats],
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


@bookings_bp.route('/api/seats/lock', methods=['DELETE'])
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
            [int(showtime_id), user['user_id'], *clean],
        )
    else:
        cur = conn.execute(
            'DELETE FROM seat_locks WHERE showtime_id = ? AND user_id = ?',
            (int(showtime_id), user['user_id']),
        )
    conn.commit()
    released = cur.rowcount
    conn.close()
    return jsonify({'success': True, 'released': released})


# ---------------------------------------------------------------------------
# Server-Side Pricing, Booking Creation, Payments & Ticket Verification
# ---------------------------------------------------------------------------
@bookings_bp.route('/api/pricing/calculate', methods=['POST'])
def calculate_pricing():
    data = request.get_json(silent=True) or {}
    seats_raw = data.get('seats', [])
    if isinstance(seats_raw, str):
        seats = parse_booked_seats(seats_raw)
    else:
        seats = sorted({str(s).strip().upper() for s in (seats_raw or []) if str(s).strip()})

    current_user = get_current_user()
    conn = get_db_connection()
    breakdown, err = calculate_order_pricing(
        conn,
        current_user['user_id'] if current_user else None,
        seats,
        data.get('food_items', []),
        str(data.get('promo_code', '') or '').strip(),
    )
    conn.close()
    if err:
        return jsonify({'error': err}), 400
    breakdown.pop('user_reward_id', None)
    return jsonify(breakdown)


@bookings_bp.route('/api/bookings', methods=['POST'])
@login_required
def create_booking():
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
        requested_seats = sorted(set(parse_booked_seats(str(raw_seats))))

    if not requested_seats:
        return jsonify({'error': 'Please select at least one seat.'}), 400
    if len(requested_seats) > 8:
        return jsonify({'error': 'Maximum 8 seats per booking.'}), 400
    invalid_seats = [s for s in requested_seats if not is_valid_seat(s)]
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
            (showtime_id,),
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

        conn.execute('DELETE FROM seat_locks WHERE showtime_id = ? AND expires_at <= ?', (showtime_id, now.isoformat()))

        rows = conn.execute(
            "SELECT seats_booked FROM bookings WHERE showtime_id = ? AND UPPER(COALESCE(status, '')) = 'CONFIRMED'",
            (showtime_id,),
        ).fetchall()
        booked_seats: set[str] = set()
        for row in rows:
            booked_seats.update(parse_booked_seats(row['seats_booked']))
        booked_conflicts = [s for s in requested_seats if s in booked_seats]
        if booked_conflicts:
            conn.rollback()
            return jsonify({
                'error': f'Seats already booked: {", ".join(booked_conflicts)}',
                'conflicts': booked_conflicts,
            }), 409

        lock_rows = conn.execute(
            'SELECT seat_number, user_id FROM seat_locks WHERE showtime_id = ? AND expires_at > ?',
            (showtime_id, now.isoformat()),
        ).fetchall()
        active_locks = {r['seat_number'].upper(): int(r['user_id']) for r in lock_rows}
        foreign_conflicts = [s for s in requested_seats if s in active_locks and active_locks[s] != user_id]
        if foreign_conflicts:
            conn.rollback()
            return jsonify({
                'error': f'Seats temporarily held by another user: {", ".join(foreign_conflicts)}',
                'conflicts': foreign_conflicts,
            }), 409

        resolved_food, food_subtotal, food_err = resolve_food_items(conn, food_payload)
        if food_err:
            conn.rollback()
            return jsonify({'error': food_err}), 400

        ticket_subtotal = round(sum(seat_price(s) for s in requested_seats), 2)
        convenience_fee = round(len(requested_seats) * CONVENIENCE_FEE_PER_SEAT, 2)
        discount_amount, applied_code, _, promo_err = resolve_discount(
            conn, user_id, promo_code, ticket_subtotal, food_subtotal
        )
        if promo_err:
            conn.rollback()
            return jsonify({'error': promo_err}), 400

        grand_total = round(max(0.0, ticket_subtotal + convenience_fee + food_subtotal - discount_amount), 2)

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


@bookings_bp.route('/api/payments/verify', methods=['POST'])
@login_required
def verify_payment():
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

        prior = conn.execute(
            'SELECT * FROM payments WHERE idempotency_key = ? OR (booking_id = ? AND UPPER(payment_status) = ?)',
            (idempotency_key, booking_id, 'SUCCESS'),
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

        requested_seats = parse_booked_seats(booking['seats_booked'])
        showtime_id = int(booking['showtime_id'])

        other_confirmed = conn.execute('''
            SELECT seats_booked FROM bookings
            WHERE showtime_id = ? AND booking_id != ? AND UPPER(COALESCE(status, '')) = 'CONFIRMED'
        ''', (showtime_id, booking_id)).fetchall()
        taken: set[str] = set()
        for row in other_confirmed:
            taken.update(parse_booked_seats(row['seats_booked']))
        conflicts = [s for s in requested_seats if s in taken]
        if conflicts:
            conn.rollback()
            return jsonify({'error': f'Seats were just booked by someone else: {", ".join(conflicts)}', 'conflicts': conflicts}), 409

        conn.execute('DELETE FROM seat_locks WHERE showtime_id = ? AND expires_at <= ?', (showtime_id, now.isoformat()))
        foreign = conn.execute('''
            SELECT seat_number FROM seat_locks
            WHERE showtime_id = ? AND user_id != ? AND expires_at > ?
        ''', (showtime_id, int(booking['user_id']), now.isoformat())).fetchall()
        foreign_conflicts = [s for s in requested_seats if s in {r['seat_number'].upper() for r in foreign}]
        if foreign_conflicts:
            conn.rollback()
            return jsonify({'error': f'Lock expired and seats are now held by another user: {", ".join(foreign_conflicts)}'}), 409

        if booking['promo_code']:
            voucher = conn.execute(
                'SELECT user_reward_id, user_id, status FROM user_rewards WHERE UPPER(redemption_code) = ?',
                (booking['promo_code'].upper(),),
            ).fetchone()
            if voucher:
                if int(voucher['user_id']) != int(booking['user_id']) or voucher['status'] != 'ACTIVE':
                    conn.rollback()
                    return jsonify({'error': 'Reward voucher is no longer valid or already used.'}), 409
                conn.execute(
                    "UPDATE user_rewards SET status = 'USED', used_at = ? WHERE user_reward_id = ?",
                    (now.isoformat(), voucher['user_reward_id']),
                )

        ticket_code = booking['ticket_code'] or generate_ticket_code(booking_id)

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

        owner_id = int(booking['user_id'])
        summary_before = compute_user_rewards_summary(conn, owner_id)
        multiplier = summary_before['multiplier'] if summary_before else 1.0
        base_pts = max(10, int(amount // 10))
        points_earned = int(round(base_pts * multiplier))
        credit_points(conn, owner_id, points_earned, f'Movie Booking #{booking_id} ({multiplier}x tier)', 'BOOKING', booking_id)

        confirmed_count = conn.execute(
            "SELECT COUNT(*) FROM bookings WHERE user_id = ? AND UPPER(COALESCE(status, '')) = 'CONFIRMED'",
            (owner_id,),
        ).fetchone()[0]
        if confirmed_count == 1:
            pending_ref = conn.execute(
                "SELECT referral_id, referrer_id FROM referrals WHERE referee_user_id = ? AND status = 'PENDING' LIMIT 1",
                (owner_id,),
            ).fetchone()
            if pending_ref:
                conn.execute(
                    "UPDATE referrals SET status = 'COMPLETED', reward_awarded = 1 WHERE referral_id = ?",
                    (pending_ref['referral_id'],),
                )
                credit_points(
                    conn, int(pending_ref['referrer_id']), 100,
                    f'Referral Completed Bonus (Booking #{booking_id})', 'REFERRAL', pending_ref['referral_id'],
                )

        evaluate_achievements(conn, owner_id)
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


@bookings_bp.route('/api/bookings/<int:booking_id>', methods=['GET'])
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

    if (row['user_id'] is None or int(row['user_id']) != user['user_id']) and user['role'] != 'admin':
        conn.close()
        return jsonify({'error': 'You are not authorized to view this ticket.'}), 403

    food_rows = conn.execute(
        'SELECT * FROM booking_food WHERE booking_id = ? ORDER BY order_id',
        (booking_id,),
    ).fetchall()
    conn.close()

    data = dict(row)
    data['food_orders'] = [dict(f) for f in food_rows]
    data['ticket_code'] = data.get('ticket_code') or generate_ticket_code(booking_id)
    return jsonify(data)


@bookings_bp.route('/api/bookings/<int:booking_id>/cancel', methods=['POST'])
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
            (now_iso, booking_id),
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


@bookings_bp.route('/api/tickets/verify/<string:ticket_code>', methods=['GET'])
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
        (booking['booking_id'],),
    ).fetchall()
    conn.close()
    is_valid = (booking['status'] or '').upper() == 'CONFIRMED'
    return jsonify({
        'valid': is_valid,
        'ticket': dict(booking),
        'food_orders': [dict(f) for f in food_rows],
    })


@bookings_bp.route('/api/users/<int:user_id>/bookings', methods=['GET'])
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
