"""
Dynamic loyalty rewards, tier calculation, achievements, points ledger,
and voucher redemption service for CineHub.
"""
from __future__ import annotations

import secrets
import sqlite3

from db import get_db_connection

TIER_ORDER = ['BRONZE', 'SILVER', 'GOLD', 'PLATINUM']
TIER_RULES = [
    {'name': 'PLATINUM', 'min_points': 2500, 'multiplier': 1.50, 'next_tier': None},
    {'name': 'GOLD',     'min_points': 1200, 'multiplier': 1.25, 'next_tier': 'PLATINUM', 'next_min': 2500},
    {'name': 'SILVER',   'min_points': 500,  'multiplier': 1.10, 'next_tier': 'GOLD',     'next_min': 1200},
    {'name': 'BRONZE',   'min_points': 0,    'multiplier': 1.00, 'next_tier': 'SILVER',   'next_min': 500},
]

ACHIEVEMENT_DEFS = [
    {'badge_key': 'FIRST_BOOKING',  'title': 'First Ticket',   'desc': 'Complete your first confirmed movie booking', 'target': 1},
    {'badge_key': 'SNACK_LOVER',    'title': 'Snack Lover',    'desc': 'Order cinema snacks with your tickets',       'target': 1},
    {'badge_key': 'MOVIE_BUFF',     'title': 'Movie Buff',     'desc': 'Book 3 or more confirmed screenings',         'target': 3},
    {'badge_key': 'CRITIC',         'title': 'Cinema Critic',  'desc': 'Post your first verified or public review',   'target': 1},
    {'badge_key': 'REFERRAL_STAR',  'title': 'Social Star',    'desc': 'Invite a friend who signs up with your code', 'target': 1},
]


def compute_tier(lifetime_earned: int) -> dict:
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


def tier_meets_minimum(user_tier: str, min_tier: str) -> bool:
    u_idx = TIER_ORDER.index(user_tier.upper()) if user_tier.upper() in TIER_ORDER else 0
    m_idx = TIER_ORDER.index((min_tier or 'BRONZE').upper()) if (min_tier or 'BRONZE').upper() in TIER_ORDER else 0
    return u_idx >= m_idx


def compute_user_rewards_summary(conn: sqlite3.Connection, user_id: int) -> dict | None:
    user = conn.execute('SELECT * FROM users WHERE user_id = ?', (user_id,)).fetchone()
    if not user:
        return None
    balance = int(user['reward_points'] or 0)
    earned_row = conn.execute(
        "SELECT COALESCE(SUM(points), 0) AS s FROM reward_transactions WHERE user_id = ? AND transaction_type = 'EARN'",
        (user_id,),
    ).fetchone()
    redeemed_row = conn.execute(
        "SELECT COALESCE(SUM(ABS(points)), 0) AS s FROM reward_transactions WHERE user_id = ? AND transaction_type = 'REDEEM'",
        (user_id,),
    ).fetchone()
    txn_earned = int(earned_row['s'] or 0)
    lifetime_earned = max(txn_earned, balance)
    lifetime_redeemed = int(redeemed_row['s'] or 0)
    tier = compute_tier(lifetime_earned)

    next_reward_row = conn.execute(
        'SELECT reward_id, title, points_required FROM rewards WHERE active = 1 AND points_required > ? ORDER BY points_required ASC LIMIT 1',
        (balance,),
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


def evaluate_achievements(conn: sqlite3.Connection, user_id: int) -> list[dict]:
    bookings_cnt = conn.execute(
        "SELECT COUNT(*) FROM bookings WHERE user_id = ? AND UPPER(COALESCE(status, '')) = 'CONFIRMED'",
        (user_id,),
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
                (user_id, adef['badge_key']),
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


def credit_points(
    conn: sqlite3.Connection,
    user_id: int,
    points: int,
    reason: str,
    ref_type: str | None = None,
    ref_id: int | None = None,
) -> None:
    if points <= 0:
        return
    conn.execute('UPDATE users SET reward_points = COALESCE(reward_points, 0) + ? WHERE user_id = ?', (points, user_id))
    conn.execute('''
        INSERT INTO reward_transactions (user_id, points, transaction_type, reason, reference_type, reference_id)
        VALUES (?, ?, 'EARN', ?, ?, ?)
    ''', (user_id, points, reason, ref_type, ref_id))


def redeem_reward(user_id: int, reward_id: int) -> tuple[dict, int]:
    """Atomically redeem a reward voucher and return (payload, http_status)."""
    conn = get_db_connection()
    try:
        conn.execute('BEGIN EXCLUSIVE')
        reward = conn.execute('SELECT * FROM rewards WHERE reward_id = ? AND active = 1', (reward_id,)).fetchone()
        if not reward:
            conn.rollback()
            return {'error': 'Reward not found or inactive.'}, 404

        summary = compute_user_rewards_summary(conn, user_id)
        if not summary:
            conn.rollback()
            return {'error': 'User not found.'}, 404

        if not tier_meets_minimum(summary['tier_name'], reward['minimum_tier']):
            conn.rollback()
            return {'error': f'Requires {reward["minimum_tier"]} tier (you are {summary["tier_name"]}).'}, 403

        pts_req = int(reward['points_required'])
        if summary['points'] < pts_req:
            conn.rollback()
            return {'error': f'Not enough points. Need {pts_req}, you have {summary["points"]}.'}, 400

        dup = conn.execute(
            "SELECT redemption_code FROM user_rewards WHERE user_id = ? AND reward_id = ? AND status = 'ACTIVE'",
            (user_id, reward_id),
        ).fetchone()
        if dup:
            conn.rollback()
            return {
                'error': f'You already have an unused voucher for this reward ({dup["redemption_code"]}). Use it at checkout first.'
            }, 409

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
        return {'error': 'Redemption failed.', 'detail': str(exc)}, 500
    finally:
        conn.close()

    return {
        'success': True,
        'redemption_code': code,
        'reward_title': reward['title'],
        'points_spent': pts_req,
        'remaining_points': int(new_balance),
    }, 201
