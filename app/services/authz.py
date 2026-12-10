"""
Authorization decorators and utilities
"""
from functools import wraps
from flask import abort, flash, jsonify, redirect, request, url_for
from flask_login import current_user


def roles_required(*roles):
    """
    Decorator to restrict route access to specific roles
    
    Usage:
        @roles_required('ADMIN', 'SALES')
        def some_route():
            ...
    """
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if not current_user.is_authenticated:
                if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return jsonify({'success': False, 'message': 'Authentication required.'}), 401
                flash('Please log in to access this page.', 'warning')
                return redirect(url_for('auth.login'))
            
            if not current_user.has_role(*roles):
                if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return jsonify({'success': False, 'message': 'You do not have permission to perform this action.'}), 403
                flash('You do not have permission to access this page.', 'danger')
                abort(403)
            
            return f(*args, **kwargs)
        return decorated_function
    return decorator


def admin_required(f):
    """Shortcut decorator for admin-level routes (ADMIN and SUPER_ADMIN)."""
    return roles_required('ADMIN')(f)


def super_admin_required(f):
    """Shortcut decorator for SUPER_ADMIN-only routes."""
    return roles_required('SUPER_ADMIN')(f)