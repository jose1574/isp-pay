from urllib.parse import urlsplit

from flask import (
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash

from . import auth_bp, validate_csrf_token
from .users import (
    create_initial_admin,
    get_user_by_username,
    has_users,
    validate_user_details,
)
from werkzeug.security import generate_password_hash


_DUMMY_PASSWORD_HASH = generate_password_hash('invalid-login-dummy-value')


def _safe_next_url(value):
    if not value:
        return None
    parsed = urlsplit(value)
    if (
        parsed.scheme
        or parsed.netloc
        or not parsed.path.startswith('/')
        or parsed.path.startswith('//')
        or '\\' in value
    ):
        return None
    return value


@auth_bp.route('/login', methods=['GET', 'POST'])
def login():
    if g.current_user is not None:
        return redirect(url_for('dashboard.dashboard'))

    if not has_users():
        return redirect(url_for('auth.setup'))

    if request.method == 'POST':
        validate_csrf_token()
        username = (request.form.get('username') or '').strip().lower()
        password = request.form.get('password') or ''
        user = get_user_by_username(username)
        password_hash = user['password_hash'] if user else _DUMMY_PASSWORD_HASH
        password_matches = check_password_hash(password_hash, password)

        if user and user['is_active'] and password_matches:
            session.clear()
            session.permanent = True
            session['user_id'] = user['user_id']
            session['session_version'] = user['session_version']
            return redirect(
                _safe_next_url(request.form.get('next'))
                or url_for('dashboard.dashboard')
            )

        current_app.logger.info('Intento de inicio de sesion rechazado.')
        flash('Usuario o contrasena incorrectos, o cuenta bloqueada.', 'danger')

    return render_template(
        'login.html',
        next_url=_safe_next_url(request.values.get('next')) or '',
    )


@auth_bp.route('/setup', methods=['GET', 'POST'])
def setup():
    if has_users():
        return redirect(url_for('auth.login'))

    if request.method == 'POST':
        validate_csrf_token()
        username = (request.form.get('username') or '').strip().lower()
        display_name = (request.form.get('display_name') or '').strip()
        password = request.form.get('password') or ''
        password_confirmation = request.form.get('password_confirmation') or ''

        error = validate_user_details(username, display_name, password)
        if error:
            flash(error, 'warning')
            return render_template('setup.html')
        if password != password_confirmation:
            flash('Las contrasenas no coinciden.', 'warning')
            return render_template('setup.html')

        result = create_initial_admin(
            username=username,
            display_name=display_name,
            password_hash=generate_password_hash(password),
        )
        if result == 'already_initialized':
            return redirect(url_for('auth.login'))
        if result == 'duplicate':
            flash('No fue posible registrar el usuario inicial.', 'warning')
            return render_template('setup.html')
        if not result:
            flash('No fue posible crear el administrador.', 'danger')
            return render_template('setup.html')

        flash('Administrador creado. Ya puedes iniciar sesion.', 'success')
        return redirect(url_for('auth.login'))

    return render_template('setup.html')


@auth_bp.route('/logout', methods=['POST'])
def logout():
    validate_csrf_token()
    session.clear()
    flash('Sesion cerrada.', 'success')
    return redirect(url_for('auth.login'))
