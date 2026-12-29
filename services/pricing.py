"""
Ticket pricing, concession validation, promo code & voucher discount service.
All amounts are computed strictly server-side from trusted DB records.
"""
from __future__ import annotations

import sqlite3

from db import SEAT_TIERS, is_valid_seat, normalize_food_row

LOCK_TTL_MINUTES = 7
CONVENIENCE_FEE_PER_SEAT = 20.0
TOTAL_SEATS_PER_SHOW = 62  # Rows A(8)+B(10)+C(10)+D(12)+E(12)+F(10)

PROMO_CODES = {
    'CINE100': {'type': 'flat',      'value': 100.0, 'min_subtotal': 300.0, 'label': '₹100 off tickets & snacks'},
    'FIRST50': {'type': 'percent',   'value': 50.0,  'max_discount': 150.0, 'min_subtotal': 200.0, 'label': '50% off up to ₹150'},
    'SNACK50': {'type': 'food_flat', 'value': 50.0,  'min_food': 150.0,     'label': '₹50 off snacks order'},
}


def seat_price(seat_label: str) -> float:
    return SEAT_TIERS[seat_label[0].upper()]['price']


def seat_tier_info(seat_label: str) -> dict:
    row = seat_label[0].upper()
    return {'seat': seat_label, 'tier': SEAT_TIERS[row]['type'], 'price': SEAT_TIERS[row]['price']}


def resolve_food_items(conn: sqlite3.Connection, food_payload: list) -> tuple[list[dict], float, str | None]:
    """Validate requested food items against DB prices. Never trusts client prices."""
    if not food_payload:
        return [], 0.0, None
    if not isinstance(food_payload, list):
        return [], 0.0, 'food_items must be an array.'

    resolved: list[dict] = []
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
        norm = normalize_food_row(row)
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


def resolve_discount(
    conn: sqlite3.Connection,
    user_id: int | None,
    promo_code: str,
    ticket_subtotal: float,
    food_subtotal: float,
) -> tuple[float, str | None, int | None, str | None]:
    """Support built-in promo codes and user-owned ACTIVE redeemed vouchers."""
    if not promo_code or not str(promo_code).strip():
        return 0.0, None, None, None
    norm = str(promo_code).strip().upper()
    combined = ticket_subtotal + food_subtotal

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


def calculate_order_pricing(
    conn: sqlite3.Connection,
    user_id: int | None,
    seats: list[str],
    food_payload: list,
    promo_code: str = '',
) -> tuple[dict | None, str | None]:
    """Compute complete pricing breakdown for seats, snacks, convenience fee, and discount."""
    invalid = [s for s in seats if not is_valid_seat(s)]
    if invalid:
        return None, f'Invalid seat labels: {", ".join(invalid)}'

    food_items, food_subtotal, food_err = resolve_food_items(conn, food_payload)
    if food_err:
        return None, food_err

    ticket_subtotal = round(sum(seat_price(s) for s in seats), 2)
    convenience_fee = round(len(seats) * CONVENIENCE_FEE_PER_SEAT, 2)
    discount_amount, applied_code, user_reward_id, promo_err = resolve_discount(
        conn, user_id, promo_code, ticket_subtotal, food_subtotal
    )
    if promo_err:
        return None, promo_err

    grand_total = round(max(0.0, ticket_subtotal + convenience_fee + food_subtotal - discount_amount), 2)
    return {
        'seats': [seat_tier_info(s) for s in seats],
        'food_items': food_items,
        'ticket_subtotal': ticket_subtotal,
        'convenience_fee': convenience_fee,
        'food_subtotal': food_subtotal,
        'discount_amount': discount_amount,
        'promo_code': applied_code,
        'user_reward_id': user_reward_id,
        'grand_total': grand_total,
    }, None
