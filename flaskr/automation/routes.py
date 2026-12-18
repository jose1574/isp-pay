import re

from flask import abort, render_template, flash, redirect, url_for, request
from sqlalchemy import text

from flaskr import conn_mikrotik, db
from flaskr.mikrotik_services import RouterWritesDisabledError
from flaskr.subscriptions.services.querys import update_subscription_status
from .services.worker import (
    client_activation,
    get_automation_execution_events,
    get_recent_automation_events,
    process_paid_subscription_reactivations,
    process_subscription_billing,
)

from . import automation_bp


def obtener_info_sistema():
    route_id = request.args.get('route_id', type=int)
    mk_router = conn_mikrotik(route_id)
    datos, exito = mk_router.query('/system/resource')

    if isinstance(datos, list) and datos:
        datos = datos[0]

    if exito:
        return {
            'status': 'success',
            'modelo': datos.get('board-name'),
            'version': datos.get('version'),
            'uptime': datos.get('uptime'),
        }

    return {
        'status': 'error',
        'message': datos,
    }


def obtener_info_routers():
    routes = db.session.execute(
        text(
            """
            SELECT correlative, description, ip_address, api_port, is_active
            FROM genius.routes
            ORDER BY is_active DESC, correlative ASC
            """
        )
    ).mappings().all()

    routers_info = []
    for route in routes:
        route_id = route['correlative']
        item = {
            'route_id': route_id,
            'description': route.get('description'),
            'ip_address': route.get('ip_address'),
            'api_port': route.get('api_port'),
            'is_active': route.get('is_active'),
            'status': 'error',
            'identity': '-',
            'modelo': '-',
            'version': '-',
            'uptime': '-',
            'message': '-',
        }

        try:
            mk_router = conn_mikrotik(route_id)
            identity_data, identity_ok = mk_router.query('/system/identity')
            resource_data, resource_ok = mk_router.query('/system/resource')

            if isinstance(identity_data, list) and identity_data:
                identity_data = identity_data[0]
            if isinstance(resource_data, list) and resource_data:
                resource_data = resource_data[0]

            if identity_ok and isinstance(identity_data, dict):
                item['identity'] = identity_data.get('name') or '-'

            if resource_ok and isinstance(resource_data, dict):
                item['modelo'] = resource_data.get('board-name') or '-'
                item['version'] = resource_data.get('version') or '-'
                item['uptime'] = resource_data.get('uptime') or '-'

            if identity_ok or resource_ok:
                item['status'] = 'success'
                item['message'] = 'Conexion exitosa.'
            else:
                item['message'] = str(resource_data)
        except Exception as error:
            item['message'] = str(error)

        routers_info.append(item)

    return routers_info


@automation_bp.route('/')
def automation():
    info = obtener_info_sistema()
    routers_info = obtener_info_routers()
    events = get_recent_automation_events(limit=100)
    return render_template('automation.html', info=info, routers_info=routers_info, events=events)


@automation_bp.route('/reports/overdue')
def overdue_report():
    events = get_recent_automation_events(
        limit=100,
        automation_names=('due_subscription_check', 'overdue_subscription_check'),
        action='run_summary',
    )
    return render_template(
        'automation_report.html',
        title='Revisión de vencidos',
        description='Reporte de cuentas por cobrar generadas y suscripciones vencidas revisadas.',
        run_endpoint='automation.run_overdue_check',
        events=events,
    )


@automation_bp.route('/reports/paid')
def paid_report():
    events = get_recent_automation_events(
        limit=100,
        automation_names=('paid_subscription_reactivation',),
        action='run_summary',
    )
    return render_template(
        'automation_report.html',
        title='Revisión por pagos',
        description='Reporte de pagos procesados y suscripciones reactivadas.',
        run_endpoint='automation.run_paid_check',
        events=events,
    )


def _normalize_mac_address(mac_address):
    return re.sub(r'[^0-9a-f]', '', str(mac_address or '').lower())


def _attach_lease_comments(events):
    route_macs = {}
    for event in events:
        route_id = event['route_id']
        normalized_mac = _normalize_mac_address(event['mac_address'])
        if route_id is not None and normalized_mac:
            route_macs.setdefault(route_id, set()).add(normalized_mac)

    lease_comments = {}
    errors = []
    for route_id, normalized_macs in route_macs.items():
        try:
            mikrotik = conn_mikrotik(route_id)
        except ValueError as error:
            errors.append(f'Ruta {route_id}: {error}')
            continue

        leases, success = mikrotik.query('/ip/dhcp-server/lease')
        if not success:
            errors.append(f'Ruta {route_id}: {leases}')
            continue

        if isinstance(leases, dict):
            leases = [leases]
        if not isinstance(leases, list):
            errors.append(f'Ruta {route_id}: respuesta invalida al consultar leases DHCP.')
            continue

        for lease in leases:
            if not isinstance(lease, dict):
                continue
            normalized_mac = _normalize_mac_address(lease.get('mac-address'))
            if normalized_mac in normalized_macs:
                lease_comments[(route_id, normalized_mac)] = str(lease.get('comment') or '').strip()

    detailed_events = []
    for event in events:
        details = dict(event)
        normalized_mac = _normalize_mac_address(event['mac_address'])
        details['lease_comment'] = lease_comments.get((event['route_id'], normalized_mac))
        detailed_events.append(details)
    return detailed_events, errors


@automation_bp.route('/reports/execution/<int:summary_id>')
def execution_report(summary_id):
    summary, events = get_automation_execution_events(summary_id)
    if summary is None:
        abort(404)

    report_details = {
        'due_subscription_check': (
            'Generación de cuentas por cobrar',
            'automation.overdue_report',
        ),
        'overdue_subscription_check': (
            'Revisión y suspensión de vencidos',
            'automation.overdue_report',
        ),
        'paid_subscription_reactivation': (
            'Revisión y reactivación por pagos',
            'automation.paid_report',
        ),
    }
    report = report_details.get(summary['automation_name'])
    if report is None:
        abort(404)

    events, lease_comment_errors = _attach_lease_comments(events)
    return render_template(
        'automation_execution.html',
        title=report[0],
        back_endpoint=report[1],
        summary=summary,
        events=events,
        lease_comment_errors=lease_comment_errors,
    )


@automation_bp.route('/activate_client/', methods=['POST'])
def activate_client():
    raw_correlative = (request.form.get('correlative') or '').strip()
    route_id = request.form.get('route_id', type=int)
    mac_address = request.form.get('mac_address')
    resultado, mensaje = client_activation(mac_address, route_id, enabled=True)
    if resultado:
        if raw_correlative:
            try:
                correlative = int(raw_correlative)
                update_subscription_status(correlative, 'activo')
            except ValueError:
                pass

        flash(mensaje, 'success')
        return redirect(url_for('subscriptions.subscriptions'))

    flash(mensaje, 'danger')
    return redirect(url_for('subscriptions.subscriptions'))


@automation_bp.route('/deactivate_client/', methods=['POST'])
def deactivate_client():
    mac_address = request.form.get('mac_address')
    route_id = request.form.get('route_id', type=int)

    ## 1. obtener credenciales del router 
    #  
    ## 2. configurar la funcion de mikrotik para que reciba las credenciales del router desde la base de datos.

    raw_correlative = (request.form.get('correlative') or '').strip()
    resultado, mensaje = client_activation(mac_address, route_id, enabled=False )
    if resultado:
        if raw_correlative:
            try:
                correlative = int(raw_correlative)
                update_subscription_status(correlative, 'suspendido_temporal')
            except ValueError:
                pass

        flash(mensaje, 'warning')
        return redirect(url_for('subscriptions.subscriptions'))

    flash(mensaje, 'danger')
    return redirect(url_for('subscriptions.subscriptions'))


@automation_bp.route('/run-overdue-check', methods=['POST'])
def run_overdue_check():
    try:
        result = process_subscription_billing()
    except RouterWritesDisabledError as error:
        flash(str(error), 'warning')
        return redirect(url_for('automation.overdue_report'))

    flash(
        (
            f"Reporte de ejecución: fecha={result['reference_date']}, "
            f"cuentas por cobrar procesadas={result['due_processed']}, "
            f"cuentas creadas={result['due_created']}, "
            f"suscripciones vencidas revisadas={result['overdue_processed']}, "
            f"suspendidas={result['suspended']}, errores={len(result['errors'])}."
        ),
        'warning' if result['errors'] else 'success',
    )

    for error in result['errors'][:3]:
        flash(error, 'danger')

    return redirect(url_for('automation.overdue_report'))


@automation_bp.route('/run-paid-check', methods=['POST'])
def run_paid_check():
    try:
        result = process_paid_subscription_reactivations()
    except RouterWritesDisabledError as error:
        flash(str(error), 'warning')
        return redirect(url_for('automation.paid_report'))

    flash(
        (
            f"Reporte de ejecución: pagos sincronizados={result['synced']}, "
            f"procesados={result['processed']}, reactivados={result['activated']}, "
            f"ya activos={result['already_active']}, errores={len(result['errors'])}."
        ),
        'warning' if result['errors'] else 'success',
    )

    for error in result['errors'][:3]:
        flash(error, 'danger')

    return redirect(url_for('automation.paid_report'))