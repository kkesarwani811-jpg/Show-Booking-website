"""
Rewards Blueprint: loyalty dashboard, rewards catalog, history, achievements,
voucher redemption, and referral code application.
"""
from __future__ import annotations

from flask import Blueprint, jsonify, render_template, request

from db import get_db_connection
from routes.auth import get_current_user, login_required
from services.rewards import (
    compute_user_rewards_summary,
    credit_points,
    evaluate_achievements,
    redeem_reward,
    tier_meets_minimum,
)

rewards_bp = Blueprint('rewards', __name__)


@rewards_bp.route('/rewards')
def rewards_page():
    return render_template('rewards.html')


@rewards_bp.route('/api/rewards', methods=['GET'])
def list_rewards():
    current = get_current_user()
    conn = get_db_connection()
    rows = conn.execute('SELECT * FROM rewards WHERE active = 1 ORDER BY points_required ASC').fetchall()
    summary = compute_user_rewards_summary(conn, current['user_id']) if current else None
    conn.close()

    result = []
    for r in rows:
        item = dict(r)
        if summary:
            item['can_afford'] = summary['points'] >= item['points_required']
            item['tier_eligible'] = tier_meets_minimum(summary['tier_name'], item['minimum_tier'])
        result.append(item)
    return jsonify(result)


@rewards_bp.route('/api/users/<int:user_id>/rewards', methods=['GET'])
@login_required
def get_user_rewards(user_id: int):
    current = get_current_user()
    if current['user_id'] != user_id and current['role'] != 'admin':
        return jsonify({'error': 'Access denied.'}), 403
    conn = get_db_connection()
    summary = compute_user_rewards_summary(conn, user_id)
    conn.close()
    if not summary:
        return jsonify({'error': 'User not found.'}), 404
    return jsonify(summary)


@rewards_bp.route('/api/users/<int:user_id>/reward-history', methods=['GET'])
@login_required
def get_user_reward_history(user_id: int):
    current = get_current_user()
    if current['user_id'] != user_id and current['role'] != 'admin':
        return jsonify({'error': 'Access denied.'}), 403
    conn = get_db_connection()
    rows = conn.execute(
        'SELECT * FROM reward_transactions WHERE user_id = ? ORDER BY transaction_id DESC LIMIT 100',
        (user_id,),
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@rewards_bp.route('/api/users/<int:user_id>/achievements', methods=['GET'])
@login_required
def get_user_achievements(user_id: int):
    current = get_current_user()
    if current['user_id'] != user_id and current['role'] != 'admin':
        return jsonify({'error': 'Access denied.'}), 403
    conn = get_db_connection()
    badges = evaluate_achievements(conn, user_id)
    conn.commit()
    conn.close()
    return jsonify(badges)


@rewards_bp.route('/api/rewards/<int:reward_id>/redeem', methods=['POST'])
@login_required
def redeem_reward_by_id(reward_id: int):
    payload, status = redeem_reward(get_current_user()['user_id'], reward_id)
    return jsonify(payload), status


@rewards_bp.route('/api/rewards/redeem', methods=['POST'])
@login_required
def redeem_reward_body():
    data = request.get_json(silent=True) or {}
    try:
        reward_id = int(data.get('reward_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'A valid reward_id is required.'}), 400
    payload, status = redeem_reward(get_current_user()['user_id'], reward_id)
    return jsonify(payload), status


@rewards_bp.route('/api/referrals', methods=['POST'])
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
            (code,),
        ).fetchone()
        if not referrer:
            conn.rollback()
            return jsonify({'error': 'Referral code not found.'}), 404
        if int(referrer['user_id']) == user_id:
            conn.rollback()
            return jsonify({'error': 'You cannot apply your own referral code.'}), 400

        already = conn.execute(
            'SELECT 1 FROM referrals WHERE referee_user_id = ? OR LOWER(referee_email) = ?',
            (user_id, user['email'].lower()),
        ).fetchone()
        if already:
            conn.rollback()
            return jsonify({'error': 'You have already used a referral code.'}), 409

        conn.execute('''
            INSERT INTO referrals (referrer_id, referee_email, referee_user_id, referral_code_used, status, reward_awarded)
            VALUES (?, ?, ?, ?, 'PENDING', 0)
        ''', (referrer['user_id'], user['email'].lower(), user_id, code))

        credit_points(conn, user_id, 50, f'Referral Welcome Bonus ({code})', 'REFERRAL', referrer['user_id'])
        evaluate_achievements(conn, int(referrer['user_id']))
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
