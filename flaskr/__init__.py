import os
from datetime import timedelta

import click
from flask import Flask, current_app, g, redirect, request, session, url_for
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text

from .mikrotik_services import MikroTikClient

db = SQLAlchemy()
# Inicializamos el cliente apuntando a tu router (usando http por defecto si no tienes SSL activo)

def get_credentials_route(route_id=None):
    if route_id is None:
        query = text(
            """
            SELECT correlative, ip_address, api_port, username, password
            FROM genius.routes
            ORDER BY is_active DESC, correlative ASC
            LIMIT 1
            """
        )
        return db.session.execute(query).mappings().first()

    query = text(
        """
        SELECT correlative, ip_address, api_port, username, password
        FROM genius.routes
        WHERE correlative = :route_id
        LIMIT 1
        """
    )
    return db.session.execute(query, {'route_id': route_id}).mappings().first()


def conn_mikrotik(route_id=None):
    credentials = get_credentials_route(route_id)
    if not credentials:
        raise ValueError('No se encontraron credenciales de router para la ruta indicada.')

    ip_address = (credentials.get('ip_address') or '').strip()
    if not ip_address:
        raise ValueError('La ruta no tiene ip_address configurada.')

    api_port = credentials.get('api_port') or 8728
    try:
        api_port = int(api_port)
    except (TypeError, ValueError):
        raise ValueError('La ruta tiene un api_port invalido.')

    username = (credentials.get('username') or '').strip()
    password = credentials.get('password') or ''
    if not username:
        raise ValueError('La ruta no tiene username configurado.')
    if not password:
        raise ValueError('La ruta no tiene password configurado.')

    use_ssl = api_port == 8729

    mk_router = MikroTikClient(
        host=ip_address,
        user=username,
        password=password,
        use_ssl=use_ssl,
        port=api_port,
        read_only=current_app.config.get('MIKROTIK_READ_ONLY', False),
    )
    return mk_router
# Hacemos que el objeto mk_router sea accesible o lo importamos donde se necesite

def create_app(test_config=None):
    from .db_bootstrap import bootstrap_database

    read_only_env = os.environ.get('MIKROTIK_READ_ONLY')
    if read_only_env is None:
        environment_read_only = False
    elif read_only_env.strip().lower() in ('1', 'true', 'yes'):
        environment_read_only = True
    elif read_only_env.strip().lower() in ('0', 'false', 'no'):
        environment_read_only = False
    else:
        raise RuntimeError('MIKROTIK_READ_ONLY debe ser true/false, 1/0 o yes/no.')

    # create and configure the app
    app = Flask(__name__, instance_relative_config=True)
    app.config['SECRET_KEY'] = None
    app.config['SQLALCHEMY_DATABASE_URI'] = "postgresql://postgres:root@localhost:5432/cadm_geniusnet"

    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=8)
    app.config.setdefault(
        'SESSION_COOKIE_SECURE',
        os.environ.get('SESSION_COOKIE_SECURE', 'false').lower() in ('1', 'true', 'yes'),
    )
    app.config.setdefault('AUTO_INIT_DB', os.environ.get('AUTO_INIT_DB', 'true').lower() in ('1', 'true', 'yes'))
    app.config.setdefault(
        'MIKROTIK_READ_ONLY',
        environment_read_only,
    )
    app.config.setdefault('DB_MIGRATIONS_DIR', os.environ.get('DB_MIGRATIONS_DIR', os.path.join(os.path.dirname(__file__), 'migrations', 'sql')))


    if test_config is None:
        # load the instance config, if it exists, when not testing
        app.config.from_pyfile('config.py', silent=True)
        if read_only_env is not None:
            app.config['MIKROTIK_READ_ONLY'] = environment_read_only
        environment_secret = os.environ.get('SECRET_KEY')
        if environment_secret and len(environment_secret) >= 32:
            app.config['SECRET_KEY'] = environment_secret
    else:
        # load the test config if passed in
        app.config.from_mapping(test_config)

    if not isinstance(app.config['MIKROTIK_READ_ONLY'], bool):
        raise RuntimeError('MIKROTIK_READ_ONLY debe configurarse como un valor booleano.')

    secret_key = app.config.get('SECRET_KEY')
    if not isinstance(secret_key, str) or len(secret_key) < 32:
        raise RuntimeError(
            'Configura SECRET_KEY con al menos 32 caracteres aleatorios en el entorno o en instance/config.py.'
        )

    # ensure the instance folder exists
    try:
        os.makedirs(app.instance_path)
    except OSError:
        pass

    # a simple page that says hello
    from . import db
    db.init_app(app)

    from . import dashboard 
    from . import clients
    from . import installations
    from . import subscriptions
    from . import config
    from . import automation
    from . import auth
    from . import payments
    from .automation.services.worker import (
        process_paid_subscription_reactivations,
        process_subscription_billing,
        suspend_overdue_subscriptions,
    )
    
    app.register_blueprint(dashboard.dashboard_bp, url_prefix='/')
    app.register_blueprint(clients.clients_bp, url_prefix='/clients')
    app.register_blueprint(installations.installations_bp, url_prefix='/installations')
    app.register_blueprint(subscriptions.subscriptions_bp, url_prefix='/subscriptions')
    app.register_blueprint(config.config_bp, url_prefix='/config')
    app.register_blueprint(automation.automation_bp, url_prefix='/automation')
    app.register_blueprint(auth.auth_bp, url_prefix='/auth')
    app.register_blueprint(payments.payments_bp, url_prefix='/payments')
    app.config.setdefault('AUTOMATION_REFERENCE_DATE', os.environ.get('AUTOMATION_REFERENCE_DATE'))

    @app.context_processor
    def inject_auth_template_values():
        return {
            'csrf_token': auth.csrf_token,
            'mikrotik_read_only': app.config['MIKROTIK_READ_ONLY'],
        }

    @app.before_request
    def load_authenticated_user():
        g.current_user = None
        if request.endpoint in {'auth.login', 'auth.setup', 'static'}:
            return None

        user_id = session.get('user_id')
        session_version = session.get('session_version')
        if user_id is None or session_version is None:
            return redirect(url_for('auth.login', next=request.full_path.rstrip('?')))

        from .auth.users import get_user_by_id

        user = get_user_by_id(user_id)
        if (
            user is None
            or not user['is_active']
            or user['session_version'] != session_version
        ):
            session.clear()
            return redirect(url_for('auth.login', next=request.full_path.rstrip('?')))

        g.current_user = user
        return None

    if app.config.get('AUTO_INIT_DB', True):
        with app.app_context():
            migration_result = bootstrap_database(db)
            app.logger.info(
                'Inicializacion DB completada | migraciones_aplicadas=%s | migraciones_ya_aplicadas=%s',
                migration_result['applied'],
                migration_result['already_applied'],
            )

    @app.cli.command('init-db')
    def init_db_command():
        result = bootstrap_database(db)
        click.echo(
            'DB inicializada | migraciones_aplicadas={} | migraciones_ya_aplicadas={}'.format(
                result['applied'],
                result['already_applied'],
            )
        )

    @app.cli.command('migrate-db')
    def migrate_db_command():
        result = bootstrap_database(db)
        click.echo(
            'Migracion DB completada | migraciones_aplicadas={} | migraciones_ya_aplicadas={}'.format(
                result['applied'],
                result['already_applied'],
            )
        )

    @app.cli.command('create-admin')
    def create_admin_command():
        bootstrap_database(db)
        from .auth.users import create_user, validate_user_details
        from werkzeug.security import generate_password_hash

        username = click.prompt('Usuario administrador').strip().lower()
        display_name = click.prompt('Nombre para mostrar').strip()
        password = click.prompt('Contrasena (minimo 4 caracteres)', hide_input=True)
        password_confirmation = click.prompt('Confirma la contrasena', hide_input=True)

        validation_error = validate_user_details(username, display_name, password)
        if validation_error:
            raise click.ClickException(validation_error)
        if password != password_confirmation:
            raise click.ClickException('Las contrasenas no coinciden.')

        result = create_user(
            username=username,
            display_name=display_name,
            password_hash=generate_password_hash(password),
            is_admin=True,
        )
        if result == 'duplicate':
            raise click.ClickException('Ya existe una cuenta con ese nombre de usuario.')
        if not result:
            raise click.ClickException('No fue posible crear el administrador; revisa los registros de la aplicacion.')
        click.echo('Cuenta administradora creada.')

    @app.cli.command('check-overdue-subscriptions')
    def check_overdue_subscriptions_command():
        # generar cuentas por cobrar en fecha de corte y suspender suscripciones vencidas tras credit days
        from .mikrotik_services import RouterWritesDisabledError

        try:
            result = process_subscription_billing()
        except RouterWritesDisabledError as error:
            raise click.ClickException(str(error)) from error

        click.echo(
            'Revision completada | fecha={} | due_procesadas={} | due_creadas={} | overdue_procesadas={} | suspendidas={} | errores={}'.format(
                result['reference_date'],
                result['due_processed'],
                result['due_created'],
                result['overdue_processed'],
                result['suspended'],
                len(result['errors']),
            )
        )

        for error in result['errors']:
            click.echo(f'ERROR: {error}')

    @app.cli.command('check-paid-subscriptions')
    @click.option('--batch-size', default=100, show_default=True, type=int)
    def check_paid_subscriptions_command(batch_size):
        from .mikrotik_services import RouterWritesDisabledError

        try:
            result = process_paid_subscription_reactivations(batch_size=batch_size)
        except RouterWritesDisabledError as error:
            raise click.ClickException(str(error)) from error

        click.echo(
            'Reactivacion por pagos completada | sincronizadas={} | procesadas={} | activadas={} | ya_activas={} | errores={}'.format(
                result['synced'],
                result['processed'],
                result['activated'],
                result['already_active'],
                len(result['errors']),
            )
        )

        for error in result['errors']:
            click.echo(f'ERROR: {error}')

    if app.config['MIKROTIK_READ_ONLY']:
        app.logger.warning(
            'ISP PAY iniciado en modo solo lectura para routers: las escrituras y actualizaciones estan bloqueadas.'
        )

    return app


app = create_app()