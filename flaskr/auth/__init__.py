from functools import wraps
import hmac
import secrets

from flask import Blueprint, abort, g, request, session


auth_bp = Blueprint('auth', __name__, template_folder='templates')


def csrf_token():
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token


def validate_csrf_token():
    expected = session.get('_csrf_token')
    submitted = request.form.get('csrf_token', '')
    if not expected or not submitted or not hmac.compare_digest(expected, submitted):
        abort(400, description='Token CSRF invalido o vencido.')


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = getattr(g, 'current_user', None)
        if user is None or not user['is_admin']:
            abort(403)
        return view(*args, **kwargs)

    return wrapped


from . import routes
