from decimal import Decimal, InvalidOperation
from datetime import date
import re

from flask import current_app, render_template, request, redirect, url_for, flash
from flaskr import conn_mikrotik
from flaskr.clients.services.querys import get_clients, get_clients_count, get_client

from . import subscriptions_bp
from .services.querys import (
    get_coins,
    get_plan,
    get_plans,
    get_subscription,
    get_subscriptions,
    get_subscriptions_by_client,
    get_subscriptions_count,
    get_installations_by_client,
    get_subscription_by_installation,
    create_subscription,
    update_subscription,
    delete_subscription,
    create_plan,
    update_plan,
    delete_plan,
)


STATUS_OPTIONS = [
    'activo',
    'suspendido_por_falta_de_pago',
    'suspendido_temporal',
    'retirado',
]

SUBSCRIPTION_STATUS_LABELS = {
    'activo': 'Activo',
    'suspendido_por_falta_de_pago': 'Suspendido por falta de pago',
    'suspendido_temporal': 'Suspendido temporalmente',
    'retirado': 'Retirado',
}


def _normalize_mac_address(mac_address):
    return re.sub(r'[^0-9a-f]', '', str(mac_address or '').lower())


def _collect_service_statuses(subscriptions):
    subscription_rows = []
    route_macs = {}
    for subscription in subscriptions:
        row = dict(getattr(subscription, '_mapping', subscription))
        subscription_rows.append(row)
        route_id = row.get('route_id')
        normalized_mac = _normalize_mac_address(row.get('installation_mac_address'))
        if route_id is not None and normalized_mac:
            route_macs.setdefault(route_id, set()).add(normalized_mac)

    leases_by_route = {}
    router_errors = []
    for route_id in route_macs:
        try:
            mikrotik = conn_mikrotik(route_id)
        except ValueError as error:
            message = str(error)
            current_app.logger.warning(
                'No se pudieron consultar leases para estatus de servicios en router %s: %s',
                route_id,
                message,
            )
            router_errors.append({'route_id': route_id, 'message': message})
            continue

        leases, success = mikrotik.query('/ip/dhcp-server/lease')
        if not success:
            message = str(leases)
            current_app.logger.warning(
                'No se pudieron consultar leases para estatus de servicios en router %s: %s',
                route_id,
                message,
            )
            router_errors.append({'route_id': route_id, 'message': message})
            continue

        if isinstance(leases, dict):
            leases = [leases]
        if not isinstance(leases, list):
            message = 'Respuesta invalida del MikroTik al consultar leases DHCP.'
            current_app.logger.warning(
                'No se pudieron consultar leases para estatus de servicios en router %s: %s',
                route_id,
                message,
            )
            router_errors.append({'route_id': route_id, 'message': message})
            continue

        router_leases = {}
        for lease in leases:
            if not isinstance(lease, dict):
                continue
            normalized_mac = _normalize_mac_address(lease.get('mac-address'))
            if normalized_mac in route_macs[route_id]:
                router_leases[normalized_mac] = lease
        leases_by_route[route_id] = router_leases

    error_routes = {error['route_id'] for error in router_errors}
    service_rows = []
    for row in subscription_rows:
        route_id = row.get('route_id')
        normalized_mac = _normalize_mac_address(row.get('installation_mac_address'))
        if row.get('installation') is None:
            router_status = 'Sin instalación'
            network_status = 'No disponible'
        elif route_id is None:
            router_status = 'Sin router asignado'
            network_status = 'No disponible'
        elif not normalized_mac:
            router_status = 'Sin MAC registrada'
            network_status = 'No disponible'
        elif route_id in error_routes:
            router_status = 'No disponible'
            network_status = 'No disponible'
        else:
            lease = leases_by_route.get(route_id, {}).get(normalized_mac)
            if lease is None:
                router_status = 'Sin lease'
                network_status = 'Desconectado'
            else:
                block_access = lease.get('block-access')
                block_access_value = (
                    str(block_access).strip().lower()
                    if block_access is not None
                    else ''
                )
                if block_access_value in {'yes', 'true', '1'}:
                    router_status = 'Bloqueado'
                elif block_access_value in {'no', 'false', '0', ''}:
                    router_status = 'Habilitado'
                else:
                    router_status = 'Desconocido'

                lease_status = str(lease.get('status') or '').strip().lower()
                if lease_status == 'bound':
                    network_status = 'Conectado'
                elif lease_status:
                    network_status = 'Desconectado'
                else:
                    network_status = 'Desconocido'

        row['subscription_status_label'] = SUBSCRIPTION_STATUS_LABELS.get(
            row.get('status'),
            row.get('status') or 'Desconocido',
        )
        row['router_status'] = router_status
        row['network_status'] = network_status
        service_rows.append(row)

    return service_rows, router_errors


def _build_subscription_context(client, correlative=None, installation_id=None, new_mode=False):
    installations = get_installations_by_client(client.code) if client else []
    subscriptions = get_subscriptions_by_client(client.code) if client else []

    current_subscription = None
    if correlative:
        current_subscription = get_subscription(correlative)
        if current_subscription and current_subscription.client_code != client.code:
            current_subscription = None

    if current_subscription is None and installation_id:
        current_subscription = get_subscription_by_installation(installation_id)
        if current_subscription and current_subscription.client_code != client.code:
            current_subscription = None

    selected_installation = current_subscription.installation if current_subscription else None
    if selected_installation is None and installation_id:
        selected_installation = installation_id

    occupied_installations = {item.installation for item in subscriptions if item.installation is not None}
    available_installations = []
    for installation in installations:
        if current_subscription and installation.id == current_subscription.installation:
            available_installations.append(installation)
            continue

        if installation.id not in occupied_installations:
            available_installations.append(installation)

    if new_mode and selected_installation is None and available_installations:
        selected_installation = available_installations[0].id

    default_credit_day = (
        current_subscription.credit_day
        if current_subscription and current_subscription.credit_day is not None
        else (client.credit_days if client and getattr(client, 'credit_days', None) is not None else '')
    )

    return {
        'client': client,
        'client_name': client.description if client and getattr(client, 'description', None) else '',
        'subscriptions': subscriptions,
        'installations': installations,
        'available_installations': available_installations,
        'selected_installation': selected_installation,
        'subscription': current_subscription,
        'default_credit_day': default_credit_day,
        'plans': get_plans(),
        'status_options': STATUS_OPTIONS,
        'show_form': bool(new_mode or current_subscription),
        'new_mode': bool(new_mode),
        'form_enabled': True,
    }


@subscriptions_bp.route('/')
def subscriptions():
    q = (request.args.get('q') or '').strip()

    try:
        page = int(request.args.get('page', 1))
    except ValueError:
        page = 1

    try:
        per_page = int(request.args.get('per_page', 10))
    except ValueError:
        per_page = 10

    page = max(1, page)
    per_page = min(max(5, per_page), 100)

    total_subscriptions = get_subscriptions_count(search=q)
    total_pages = max(1, (total_subscriptions + per_page - 1) // per_page)

    if page > total_pages:
        page = total_pages

    subscriptions = get_subscriptions(page=page, per_page=per_page, search=q)
    return render_template(
        'subscriptions.html',
        subscriptions=subscriptions,
        q=q,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        total_subscriptions=total_subscriptions,
    )


@subscriptions_bp.route('/service-status')
def service_status():
    q = (request.args.get('q') or '').strip()

    try:
        page = int(request.args.get('page', 1))
    except ValueError:
        page = 1

    try:
        per_page = int(request.args.get('per_page', 10))
    except ValueError:
        per_page = 10

    page = max(1, page)
    per_page = min(max(5, per_page), 100)

    mismatch = request.args.get('mismatch', 'all')
    if mismatch not in {'all', 'router_enabled_app_inactive'}:
        mismatch = 'all'

    if mismatch == 'router_enabled_app_inactive':
        candidates = get_subscriptions(search=q)
        service_rows, router_errors = _collect_service_statuses(candidates)
        filtered_rows = [
            row
            for row in service_rows
            if row.get('router_status') == 'Habilitado'
            and row.get('status') != 'activo'
        ]
        total_subscriptions = len(filtered_rows)
        total_pages = max(1, (total_subscriptions + per_page - 1) // per_page)
        page = min(page, total_pages)
        offset = (page - 1) * per_page
        service_rows = filtered_rows[offset:offset + per_page]
    else:
        total_subscriptions = get_subscriptions_count(search=q)
        total_pages = max(1, (total_subscriptions + per_page - 1) // per_page)
        page = min(page, total_pages)
        subscriptions = get_subscriptions(page=page, per_page=per_page, search=q)
        service_rows, router_errors = _collect_service_statuses(subscriptions)

    template = (
        'partials/service_status_results.html'
        if request.headers.get('HX-Request') == 'true'
        else 'service_status.html'
    )
    return render_template(
        template,
        subscriptions=service_rows,
        router_errors=router_errors,
        q=q,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        total_subscriptions=total_subscriptions,
        mismatch=mismatch,
    )


def _change_service_status_on_router(enabled):
    route_id = request.form.get('route_id', type=int)
    mac_address = (request.form.get('mac_address') or '').strip()
    q = (request.form.get('q') or '').strip()
    page = max(1, request.form.get('page', 1, type=int) or 1)
    per_page = request.form.get('per_page', 10, type=int) or 10
    per_page = min(max(5, per_page), 100)
    mismatch = request.form.get('mismatch', 'all')
    if mismatch not in {'all', 'router_enabled_app_inactive'}:
        mismatch = 'all'

    if route_id is None or not mac_address:
        flash('Se requiere un router y una direccion MAC para cambiar el servicio.', 'danger')
    else:
        from flaskr.automation.services.worker import client_activation

        try:
            success, message = client_activation(mac_address, route_id, enabled=enabled)
        except ValueError as error:
            success, message = False, str(error)
        flash(message, 'success' if success else 'danger')

    return redirect(
        url_for(
            'subscriptions.service_status',
            q=q or None,
            page=page,
            per_page=per_page,
            mismatch=mismatch,
        )
    )


@subscriptions_bp.route('/service-status/router/activate', methods=['POST'])
def activate_router_service():
    return _change_service_status_on_router(enabled=True)


@subscriptions_bp.route('/service-status/router/deactivate', methods=['POST'])
def deactivate_router_service():
    return _change_service_status_on_router(enabled=False)


@subscriptions_bp.route('/subscription', methods=['GET'])
def subscription():
    code = (request.args.get('code') or '').strip()
    raw_correlative = (request.args.get('correlative') or '').strip()
    raw_installation = (request.args.get('installation') or '').strip()
    new_mode = (request.args.get('mode') or '').strip().lower() == 'new'

    client = get_client(code) if code else None
    correlative = None
    if raw_correlative:
        try:
            correlative = int(raw_correlative)
        except ValueError:
            correlative = None

    installation_id = None
    if raw_installation:
        try:
            installation_id = int(raw_installation)
        except ValueError:
            installation_id = None

    context = _build_subscription_context(client, correlative=correlative, installation_id=installation_id, new_mode=new_mode) if client else {
        'client': None,
        'subscriptions': [],
        'installations': [],
        'available_installations': [],
        'selected_installation': None,
        'subscription': None,
        'default_credit_day': '',
        'plans': get_plans(),
        'status_options': STATUS_OPTIONS,
        'show_form': False,
        'new_mode': False,
        'form_enabled': True,
    }

    return render_template(
        'subscription.html',
        code=client.code if client else code,
        **context,
    )


@subscriptions_bp.route('/get_subscription', methods=['GET'])
def search_subscription():
    code = (request.args.get('code') or '').strip()

    if not code:
        context = {
            'code': '',
            'client': None,
            'subscriptions': [],
            'installations': [],
            'available_installations': [],
            'selected_installation': None,
            'subscription': None,
            'default_credit_day': '',
            'plans': get_plans(),
            'status_options': STATUS_OPTIONS,
            'show_form': False,
            'new_mode': False,
            'form_enabled': True,
        }

        if request.headers.get('HX-Request') == 'true':
            return render_template('partials/subscription_form.html', **context)

        return render_template('subscription.html', **context)

    client = get_client(code)
    if not client:
        flash('Cliente no encontrado, verifique el codigo.', 'warning')
        if request.headers.get('HX-Request') == 'true':
            return ('', 204, {'HX-Redirect': url_for('subscriptions.subscription', code=code)})

        return redirect(url_for('subscriptions.subscription', code=code))

    context = _build_subscription_context(client)

    if request.headers.get('HX-Request') == 'true':
        return render_template('partials/subscription_form.html', code=client.code, **context)

    return render_template('subscription.html', code=client.code, **context)


@subscriptions_bp.route('/get_subscription_form', methods=['GET'])
def get_subscription_form():
    code = (request.args.get('code') or '').strip()
    raw_correlative = (request.args.get('correlative') or '').strip()
    raw_installation = (request.args.get('installation') or '').strip()
    new_mode = (request.args.get('mode') or '').strip().lower() == 'new'

    if not code:
        return render_template(
            'partials/subscription_form.html',
            code='',
            client=None,
            subscriptions=[],
            installations=[],
            available_installations=[],
            selected_installation=None,
            subscription=None,
            default_credit_day='',
            plans=get_plans(),
            status_options=STATUS_OPTIONS,
            show_form=False,
            new_mode=False,
            form_enabled=True,
        )

    client = get_client(code)
    if not client:
        return render_template(
            'partials/subscription_form.html',
            code=code,
            client=None,
            subscriptions=[],
            installations=[],
            available_installations=[],
            selected_installation=None,
            subscription=None,
            default_credit_day='',
            plans=get_plans(),
            status_options=STATUS_OPTIONS,
            show_form=False,
            new_mode=False,
            form_enabled=True,
        )

    correlative = None
    if raw_correlative:
        try:
            correlative = int(raw_correlative)
        except ValueError:
            correlative = None

    installation_id = None
    if raw_installation:
        try:
            installation_id = int(raw_installation)
        except ValueError:
            installation_id = None

    context = _build_subscription_context(client, correlative=correlative, installation_id=installation_id, new_mode=new_mode)
    return render_template('partials/subscription_form.html', code=client.code, **context)


@subscriptions_bp.route('/subscription/save', methods=['POST'])
def save_subscription():
    code = (request.form.get('code') or '').strip()
    raw_correlative = (request.form.get('correlative') or '').strip()
    raw_installation = (request.form.get('installation') or '').strip()
    plan_code = (request.form.get('plan_code') or '').strip()
    status = (request.form.get('status') or '').strip()
    raw_cutoff_day = (request.form.get('cutoff_day') or '').strip()
    raw_credit_day = (request.form.get('credit_day') or '').strip()
    raw_price_applied = (request.form.get('price_applied') or '').strip()

    if not code:
        flash('Debe indicar un cliente para guardar la suscripcion.', 'warning')
        return redirect(url_for('subscriptions.subscription'))

    if not raw_installation or not plan_code or not status:
        flash('Instalacion, plan y estado son obligatorios.', 'warning')
        return redirect(url_for('subscriptions.subscription', code=code, installation=raw_installation or None))

    if status not in STATUS_OPTIONS:
        flash('El estado seleccionado no es valido.', 'warning')
        return redirect(url_for('subscriptions.subscription', code=code, installation=raw_installation))

    try:
        installation = int(raw_installation)
    except ValueError:
        flash('La instalacion seleccionada no es valida.', 'warning')
        return redirect(url_for('subscriptions.subscription', code=code))

    cutoff_day = None
    if raw_cutoff_day:
        try:
            cutoff_day = date.fromisoformat(raw_cutoff_day)
        except ValueError:
            flash('La fecha de cobro es invalida.', 'warning')
            return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

    credit_day = None
    if raw_credit_day:
        try:
            credit_day = int(raw_credit_day)
        except ValueError:
            flash('Dia de credito invalido.', 'warning')
            return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

        if credit_day < 1 or credit_day > 31:
            flash('Dia de credito debe estar entre 1 y 31.', 'warning')
            return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

    try:
        price_applied = Decimal(raw_price_applied.replace(',', '.')) if raw_price_applied else None
    except InvalidOperation:
        flash('El precio aplicado no es valido.', 'warning')
        return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

    if price_applied is not None and price_applied < 0:
        flash('El precio aplicado no puede ser negativo.', 'warning')
        return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

    client = get_client(code)
    if not client:
        flash('Cliente no encontrado.', 'warning')
        return redirect(url_for('subscriptions.subscription', code=code))

    valid_installations = {row.id for row in get_installations_by_client(code)}
    if installation not in valid_installations:
        flash('La instalacion no pertenece al cliente seleccionado.', 'warning')
        return redirect(url_for('subscriptions.subscription', code=code))

    existing_for_installation = get_subscription_by_installation(installation)

    if raw_correlative:
        try:
            correlative = int(raw_correlative)
        except ValueError:
            flash('Identificador de suscripcion invalido.', 'warning')
            return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

        if existing_for_installation and existing_for_installation.correlative != correlative:
            flash('Ya existe una suscripcion asignada a esta instalacion.', 'warning')
            return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

        result = update_subscription(
            correlative=correlative,
            client_code=code,
            installation=installation,
            plan_code=plan_code,
            status=status,
            cutoff_day=cutoff_day,
            credit_day=credit_day,
            price_applied=price_applied,
        )

        if result == 'duplicate_installation':
            flash('No se puede asignar dos suscripciones a la misma instalacion.', 'warning')
            return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

        if result == 'invalid_fk':
            flash('Plan o instalacion invalida.', 'warning')
            return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

        if not result:
            flash('No fue posible actualizar la suscripcion.', 'danger')
            return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

        flash('Suscripcion actualizada correctamente.', 'success')
        return redirect(url_for('subscriptions.subscription', code=code, correlative=correlative))

    if existing_for_installation:
        flash('Ya existe una suscripcion para esa instalacion.', 'warning')
        return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

    result = create_subscription(
        client_code=code,
        installation=installation,
        plan_code=plan_code,
        status=status,
        cutoff_day=cutoff_day,
        credit_day=credit_day,
        price_applied=price_applied,
    )

    if result == 'duplicate_installation':
        flash('No se puede asignar dos suscripciones a la misma instalacion.', 'warning')
        return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

    if result == 'invalid_fk':
        flash('Plan o instalacion invalida.', 'warning')
        return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

    if not result:
        flash('No fue posible crear la suscripcion.', 'danger')
        return redirect(url_for('subscriptions.subscription', code=code, installation=installation))

    flash('Suscripcion creada correctamente.', 'success')
    return redirect(url_for('subscriptions.subscription', code=code, correlative=result))


@subscriptions_bp.route('/subscription/delete', methods=['POST'])
def remove_subscription():
    code = (request.form.get('code') or '').strip()
    raw_correlative = (request.form.get('correlative') or '').strip()

    if not code or not raw_correlative:
        flash('No se encontro la suscripcion a eliminar.', 'warning')
        return redirect(url_for('subscriptions.subscription', code=code or None))

    try:
        correlative = int(raw_correlative)
    except ValueError:
        flash('Identificador de suscripcion invalido.', 'warning')
        return redirect(url_for('subscriptions.subscription', code=code))

    deleted = delete_subscription(correlative=correlative, client_code=code)

    if not deleted:
        flash('No fue posible eliminar la suscripcion.', 'danger')
        return redirect(url_for('subscriptions.subscription', code=code, correlative=correlative))

    flash('Se elimino correctamente la suscripcion.', 'warning')
    return redirect(url_for('subscriptions.subscription', code=code))


@subscriptions_bp.route('/plans')
def plans():
    code = (request.args.get('code') or '').strip()
    plan = get_plan(code) if code else None
    coins = get_coins()

    return render_template(
        'plans.html',
        plan=plan,
        code=plan.code if plan else code,
        coins=coins,
        form_enabled=True,
    )


@subscriptions_bp.route('/get_plan', methods=['GET'])
def search_plan():
    code = (request.args.get('code') or '').strip()
    plan = get_plan(code) if code else None
    coins = get_coins()

    if plan:
        if request.headers.get('HX-Request') == 'true':
            return render_template(
                'partials/plan_form.html',
                plan=plan,
                code=plan.code,
                coins=coins,
                form_enabled=True,
            )

        return render_template(
            'plans.html',
            plan=plan,
            code=plan.code,
            coins=coins,
            form_enabled=True,
        )

    if request.headers.get('HX-Request') == 'true':
        return render_template(
            'partials/plan_form.html',
            plan=None,
            code=code,
            coins=coins,
            form_enabled=True,
        )

    flash('Plan no encontrado, puede crear uno nuevo.', 'warning')
    return render_template(
        'plans.html',
        plan=None,
        code=code,
        coins=coins,
        form_enabled=True,
    )


@subscriptions_bp.route('/plans/save', methods=['POST'])
def save_plan():
    code = (request.form.get('code') or '').strip()
    description = (request.form.get('description') or '').strip()
    comment = (request.form.get('comment') or '').strip() or None
    coin = (request.form.get('coin') or '').strip()
    raw_price = (request.form.get('price') or '').strip()

    if not code or not description:
        flash('Code y descripcion son obligatorios.', 'warning')
        return redirect(url_for('subscriptions.plans', code=code))

    if not coin:
        flash('Debe seleccionar una moneda.', 'warning')
        return redirect(url_for('subscriptions.plans', code=code))

    if not raw_price:
        flash('Debe ingresar un precio.', 'warning')
        return redirect(url_for('subscriptions.plans', code=code))

    try:
        price = Decimal(raw_price.replace(',', '.'))
    except InvalidOperation:
        flash('El precio ingresado no es valido.', 'warning')
        return redirect(url_for('subscriptions.plans', code=code))

    if price < 0:
        flash('El precio no puede ser negativo.', 'warning')
        return redirect(url_for('subscriptions.plans', code=code))

    existing_plan = get_plan(code)

    if existing_plan:
        saved = update_plan(
            code=code,
            description=description,
            comment=comment,
            coin=coin,
            price=price,
        )

        if saved == 'invalid_coin':
            flash('La moneda seleccionada no existe en la tabla coin.', 'warning')
            return redirect(url_for('subscriptions.plans', code=code))

        if not saved:
            flash('No fue posible actualizar el plan.', 'danger')
            return redirect(url_for('subscriptions.plans', code=code))

        flash('Plan actualizado correctamente.', 'success')
        return redirect(url_for('subscriptions.plans', code=code))

    saved = create_plan(
        code=code,
        description=description,
        comment=comment,
        coin=coin,
        price=price,
    )

    if saved == 'duplicate_code':
        flash('Ya existe un plan con ese codigo.', 'warning')
        return redirect(url_for('subscriptions.plans', code=code))

    if saved == 'invalid_coin':
        flash('La moneda seleccionada no existe en la tabla coin.', 'warning')
        return redirect(url_for('subscriptions.plans', code=code))

    if not saved:
        flash('No fue posible guardar el plan.', 'danger')
        return redirect(url_for('subscriptions.plans', code=code))

    flash('Plan creado correctamente.', 'success')
    return redirect(url_for('subscriptions.plans', code=code))


@subscriptions_bp.route('/plans/delete', methods=['POST'])
def remove_plan():
    code = (request.form.get('code') or '').strip()

    if not code:
        flash('Debe indicar el codigo del plan a eliminar.', 'warning')
        return redirect(url_for('subscriptions.plans'))

    deleted = delete_plan(code)
    if not deleted:
        flash('No fue posible eliminar el plan.', 'danger')
        return redirect(url_for('subscriptions.plans', code=code))

    flash('Plan eliminado correctamente.', 'warning')
    return redirect(url_for('subscriptions.plans'))


@subscriptions_bp.route('/modal_plans')
def modal_plans():
    q = (request.args.get('q') or '').strip()
    plans = get_plans(search=q)

    return render_template(
        'partials/modal_plans.html',
        plans=plans,
        q=q,
        total_plans=len(plans),
    )


@subscriptions_bp.route('/modal_clients', methods=['GET'])
def modal_clients():
    q = (request.args.get('q') or '').strip()

    try:
        page = int(request.args.get('page', 1))
    except ValueError:
        page = 1

    try:
        per_page = int(request.args.get('per_page', 10))
    except ValueError:
        per_page = 10

    page = max(1, page)
    per_page = min(max(5, per_page), 100)

    total_clients = get_clients_count(search=q)
    total_pages = max(1, (total_clients + per_page - 1) // per_page)

    if page > total_pages:
        page = total_pages

    clients = get_clients(page=page, per_page=per_page, search=q)
    return render_template(
        'partials/modal_clients_subscriptions.html',
        clients=clients,
        q=q,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        total_clients=total_clients,
    )

