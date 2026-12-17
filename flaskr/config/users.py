from flask import flash, g, redirect, render_template, request, url_for
from werkzeug.security import generate_password_hash

from flaskr.auth import admin_required, validate_csrf_token
from flaskr.auth.users import (
    create_user,
    delete_user,
    get_users,
    set_user_active,
    update_user,
    validate_user_details,
)
from flaskr.config import config_bp


@config_bp.route('/users')
@admin_required
def config_users():
    return render_template('users.html', users=get_users())


@config_bp.route('/users/create', methods=['POST'])
@admin_required
def create_config_user():
    validate_csrf_token()
    username = (request.form.get('username') or '').strip().lower()
    display_name = (request.form.get('display_name') or '').strip()
    password = request.form.get('password') or ''
    password_confirmation = request.form.get('password_confirmation') or ''
    is_admin = request.form.get('is_admin') == 'on'

    error = validate_user_details(username, display_name, password)
    if error:
        flash(error, 'warning')
        return redirect(url_for('config.config_users'))
    if password != password_confirmation:
        flash('Las contrasenas no coinciden.', 'warning')
        return redirect(url_for('config.config_users'))

    result = create_user(
        username=username,
        display_name=display_name,
        password_hash=generate_password_hash(password),
        is_admin=is_admin,
    )
    if result == 'duplicate':
        flash('Ya existe una cuenta con ese nombre de usuario.', 'warning')
    elif not result:
        flash('No fue posible crear el usuario.', 'danger')
    else:
        flash('Usuario creado correctamente.', 'success')
    return redirect(url_for('config.config_users'))


@config_bp.route('/users/<int:user_id>/update', methods=['POST'])
@admin_required
def update_config_user(user_id):
    validate_csrf_token()
    username = (request.form.get('username') or '').strip().lower()
    display_name = (request.form.get('display_name') or '').strip()
    password = request.form.get('password') or ''
    is_admin = request.form.get('is_admin') == 'on'

    error = validate_user_details(
        username,
        display_name,
        password if password else None,
    )
    if error:
        flash(error, 'warning')
        return redirect(url_for('config.config_users'))

    result = update_user(
        user_id=user_id,
        username=username,
        display_name=display_name,
        is_admin=is_admin,
        password_hash=generate_password_hash(password) if password else None,
    )
    if result == 'duplicate':
        flash('Ya existe una cuenta con ese nombre de usuario.', 'warning')
    elif result == 'last_admin':
        flash('No puedes quitar los permisos del ultimo administrador activo.', 'warning')
    elif result == 'not_found':
        flash('No se encontro el usuario.', 'warning')
    elif not result:
        flash('No fue posible actualizar el usuario.', 'danger')
    else:
        if user_id == g.current_user['user_id'] and password:
            from flask import session

            session['session_version'] += 1
        flash('Usuario actualizado correctamente.', 'success')
    return redirect(url_for('config.config_users'))


@config_bp.route('/users/<int:user_id>/toggle', methods=['POST'])
@admin_required
def toggle_config_user(user_id):
    validate_csrf_token()
    if user_id == g.current_user['user_id']:
        flash('No puedes bloquear tu propia cuenta.', 'warning')
        return redirect(url_for('config.config_users'))

    is_active = request.form.get('is_active') == 'true'
    result = set_user_active(user_id, is_active)
    if result == 'last_admin':
        flash('No se puede bloquear al ultimo administrador activo.', 'warning')
    elif result == 'not_found':
        flash('No se encontro el usuario.', 'warning')
    elif not result:
        flash('No fue posible cambiar el estado del usuario.', 'danger')
    else:
        flash('Usuario {} correctamente.'.format('activado' if is_active else 'bloqueado'), 'success')
    return redirect(url_for('config.config_users'))


@config_bp.route('/users/<int:user_id>/delete', methods=['POST'])
@admin_required
def delete_config_user(user_id):
    validate_csrf_token()
    if user_id == g.current_user['user_id']:
        flash('No puedes eliminar tu propia cuenta.', 'warning')
        return redirect(url_for('config.config_users'))

    result = delete_user(user_id)
    if result == 'last_admin':
        flash('No se puede eliminar al ultimo administrador activo.', 'warning')
    elif result == 'not_found':
        flash('No se encontro el usuario.', 'warning')
    elif not result:
        flash('No fue posible eliminar el usuario.', 'danger')
    else:
        flash('Usuario eliminado correctamente.', 'success')
    return redirect(url_for('config.config_users'))

