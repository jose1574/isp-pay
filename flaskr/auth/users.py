from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from flask import current_app

from flaskr import db


def validate_user_details(username, display_name, password=None):
    if not username or len(username) > 64:
        return 'El usuario es obligatorio y no puede superar 64 caracteres.'
    if any(character.isspace() for character in username):
        return 'El usuario no puede contener espacios.'
    if not display_name or len(display_name) > 120:
        return 'El nombre para mostrar es obligatorio y no puede superar 120 caracteres.'
    if password is not None and len(password) < 4:
        return 'La contrasena debe tener al menos 4 caracteres.'
    if password is not None and len(password) > 128:
        return 'La contrasena no puede superar 128 caracteres.'
    return None


def get_user_by_id(user_id):
    return db.session.execute(
        text(
            """
            SELECT user_id, username, display_name, is_admin, is_active,
                   session_version
            FROM genius.app_users
            WHERE user_id = :user_id
            """
        ),
        {'user_id': user_id},
    ).mappings().first()


def get_user_by_username(username):
    return db.session.execute(
        text(
            """
            SELECT user_id, username, display_name, password_hash,
                   is_admin, is_active, session_version
            FROM genius.app_users
            WHERE username = :username
            """
        ),
        {'username': username},
    ).mappings().first()


def get_users():
    return db.session.execute(
        text(
            """
            SELECT user_id, username, display_name, is_admin, is_active, created_at
            FROM genius.app_users
            ORDER BY username
            """
        )
    ).mappings().all()


def has_users():
    return db.session.execute(
        text('SELECT EXISTS (SELECT 1 FROM genius.app_users)')
    ).scalar_one()


def create_user(username, display_name, password_hash, is_admin):
    return _insert_user(
        username=username,
        display_name=display_name,
        password_hash=password_hash,
        is_admin=is_admin,
        only_if_empty=False,
    )


def create_initial_admin(username, display_name, password_hash):
    return _insert_user(
        username=username,
        display_name=display_name,
        password_hash=password_hash,
        is_admin=True,
        only_if_empty=True,
    )


def _insert_user(username, display_name, password_hash, is_admin, only_if_empty):
    try:
        if db.engine.dialect.name == 'postgresql':
            db.session.execute(
                text('SELECT pg_advisory_xact_lock(:lock_key)'),
                {'lock_key': 734910209865},
            )

        if only_if_empty and has_users():
            db.session.rollback()
            return 'already_initialized'

        result = db.session.execute(
            text(
                """
                INSERT INTO genius.app_users (
                    username, display_name, password_hash, is_admin
                )
                VALUES (:username, :display_name, :password_hash, :is_admin)
                RETURNING user_id
                """
            ),
            {
                'username': username,
                'display_name': display_name,
                'password_hash': password_hash,
                'is_admin': is_admin,
            },
        ).scalar_one()
        db.session.commit()
        return result
    except IntegrityError as error:
        db.session.rollback()
        if getattr(getattr(error, 'orig', None), 'pgcode', None) == '23505':
            return 'duplicate'
        current_app.logger.exception('Error de integridad al crear usuario: %s', error)
        return None
    except SQLAlchemyError as error:
        db.session.rollback()
        current_app.logger.exception('Error de base de datos al crear usuario: %s', error)
        return None


def update_user(user_id, username, display_name, is_admin, password_hash=None):
    try:
        current = get_user_by_id(user_id)
        if current is None:
            db.session.rollback()
            return 'not_found'

        if current['is_admin'] and current['is_active'] and not is_admin:
            _lock_active_admins()
            active_admin_count = db.session.execute(
                text(
                    """
                    SELECT COUNT(*)
                    FROM genius.app_users
                    WHERE is_admin = TRUE AND is_active = TRUE
                    """
                )
            ).scalar_one()
            if active_admin_count <= 1:
                db.session.rollback()
                return 'last_admin'

        invalidate_sessions = current['is_admin'] != is_admin or password_hash is not None
        db.session.execute(
            text(
                """
                UPDATE genius.app_users
                SET username = :username,
                    display_name = :display_name,
                    is_admin = :is_admin,
                    password_hash = COALESCE(:password_hash, password_hash),
                    session_version = session_version + :session_version_increment,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = :user_id
                """
            ),
            {
                'user_id': user_id,
                'username': username,
                'display_name': display_name,
                'is_admin': is_admin,
                'password_hash': password_hash,
                'session_version_increment': int(invalidate_sessions),
            },
        )
        db.session.commit()
        return True
    except IntegrityError as error:
        db.session.rollback()
        if getattr(getattr(error, 'orig', None), 'pgcode', None) == '23505':
            return 'duplicate'
        current_app.logger.exception('Error de integridad al actualizar usuario: %s', error)
        return False
    except SQLAlchemyError as error:
        db.session.rollback()
        current_app.logger.exception('Error de base de datos al actualizar usuario: %s', error)
        return False


def set_user_active(user_id, is_active):
    try:
        target = get_user_by_id(user_id)
        if target is None:
            db.session.rollback()
            return 'not_found'

        if not is_active and target['is_admin'] and target['is_active']:
            _lock_active_admins()
            active_admin_count = db.session.execute(
                text(
                    """
                    SELECT COUNT(*)
                    FROM genius.app_users
                    WHERE is_admin = TRUE AND is_active = TRUE
                    """
                )
            ).scalar_one()
            if active_admin_count <= 1:
                db.session.rollback()
                return 'last_admin'

        db.session.execute(
            text(
                """
                UPDATE genius.app_users
                SET is_active = :is_active,
                    session_version = session_version + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = :user_id
                """
            ),
            {'user_id': user_id, 'is_active': is_active},
        )
        db.session.commit()
        return True
    except SQLAlchemyError as error:
        db.session.rollback()
        current_app.logger.exception('Error de base de datos al cambiar estado del usuario: %s', error)
        return False


def delete_user(user_id):
    try:
        target = get_user_by_id(user_id)
        if target is None:
            db.session.rollback()
            return 'not_found'

        if target['is_admin'] and target['is_active']:
            _lock_active_admins()
            active_admin_count = db.session.execute(
                text(
                    """
                    SELECT COUNT(*)
                    FROM genius.app_users
                    WHERE is_admin = TRUE AND is_active = TRUE
                    """
                )
            ).scalar_one()
            if active_admin_count <= 1:
                db.session.rollback()
                return 'last_admin'

        db.session.execute(
            text('DELETE FROM genius.app_users WHERE user_id = :user_id'),
            {'user_id': user_id},
        )
        db.session.commit()
        return True
    except SQLAlchemyError as error:
        db.session.rollback()
        current_app.logger.exception('Error de base de datos al eliminar usuario: %s', error)
        return False


def _lock_active_admins():
    db.session.execute(
        text(
            """
            SELECT user_id
            FROM genius.app_users
            WHERE is_admin = TRUE AND is_active = TRUE
            ORDER BY user_id
            FOR UPDATE
            """
        )
    ).all()
