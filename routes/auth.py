"""
Authentication Blueprint and reusable auth/authorization helpers.
"""
from __future__ import annotations

import re
from datetime import date
from functools import wraps

from flask import Blueprint, jsonify, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash

from db import generate_referral_code, get_db_connection, is_hashed_password
from services.rewards import credit_points

auth_bp = Blueprint('auth', __name__)


def safe_user_dict(row) -> dict:
    return {
        'user_id': row['user_id'],
        'full_name': row['full_name'],
        'email': row['email'],
        'role': (row['role'] or 'user').lower(),
        'reward_points': int(row['reward_points'] or 0),
        'referral_code': row['referral_code'],
    }


def get_current_user() -> dict | None:
    uid = session.get('user_id')
    if not uid:
        return None
    conn = get_db_connection()
    user = conn.execute('SELECT * FROM users WHERE user_id = ?', (uid,)).fetchone()
    conn.close()
    if not user:
        session.clear()
        return None
    return safe_user_dict(user)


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


# Separate view functions so url_for('auth.login_page') always resolves to /login
@auth_bp.route('/login')
def login_page():
    return render_template('login.html')


@auth_bp.route('/register')
def register_page():
    return render_template('login.html')


@auth_bp.route('/api/auth/register', methods=['POST'])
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
            (full_name, email, pw_hash, date.today().isoformat()),
        )
        new_uid = cur.lastrowid
        ref_code = generate_referral_code(full_name, new_uid)
        conn.execute('UPDATE users SET referral_code = ? WHERE user_id = ?', (ref_code, new_uid))

        credit_points(conn, new_uid, 50, 'Welcome Bonus on Sign Up', 'SIGNUP', new_uid)

        referral_msg = None
        if referral_input:
            referrer = conn.execute(
                'SELECT user_id FROM users WHERE UPPER(referral_code) = ? AND user_id != ?',
                (referral_input, new_uid),
            ).fetchone()
            if referrer:
                conn.execute('''
                    INSERT INTO referrals (referrer_id, referee_email, referee_user_id, referral_code_used, status, reward_awarded)
                    VALUES (?, ?, ?, ?, 'PENDING', 0)
                ''', (referrer['user_id'], email, new_uid, referral_input))
                credit_points(conn, new_uid, 50, f'Referral Welcome Bonus ({referral_input})', 'REFERRAL', referrer['user_id'])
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
    resp = {'success': True, 'user': safe_user_dict(user_row)}
    if referral_msg:
        resp['message'] = referral_msg
    return jsonify(resp), 201


@auth_bp.route('/api/auth/login', methods=['POST'])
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
    if is_hashed_password(stored_pw):
        valid = check_password_hash(stored_pw, password)
    elif stored_pw == password:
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
    return jsonify({'success': True, 'user': safe_user_dict(user)})


@auth_bp.route('/api/auth/logout', methods=['POST'])
def auth_logout():
    session.clear()
    return jsonify({'success': True, 'message': 'Logged out successfully.'})


@auth_bp.route('/api/auth/me', methods=['GET'])
def auth_me():
    user = get_current_user()
    if not user:
        return jsonify({'authenticated': False, 'user': None}), 401
    return jsonify({'authenticated': True, 'user': user})
