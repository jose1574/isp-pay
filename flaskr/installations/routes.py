import base64
import re

from flask import render_template, request, url_for, flash, redirect, current_app
from . import installations_bp
from flaskr import conn_mikrotik
from werkzeug.utils import secure_filename

from flaskr.clients.services.querys import get_clients, get_clients_count, get_client
from flaskr.config.services.querys import get_routes
from .services.querys import (
    get_installation_mac_assignments,
    get_installations,
    get_installations_by_client,
    get_installations_count,
    get_naps_by_route,
    get_nap_ports_by_nap,
    get_nap_selection_by_port,
    is_valid_nap_port_for_route,
    create_installation,
    create_installation_media,
    get_latest_installation_by_client,
    get_installation,
    get_installation_media,
    update_installation,
    upsert_installation_media,
    delete_installation,
)


def _collect_router_leases():
    routes = get_routes()
    assigned_installations = {
        row['normalized_mac']: row
        for row in get_installation_mac_assignments()
        if row['normalized_mac']
    }
    leases = []
    router_errors = []

    for route in routes:
        router_name = route.identity or route.description or route.ip_address
        try:
            mikrotik = conn_mikrotik(route.correlative)
        except ValueError as error:
            message = str(error)
            router_errors.append({'router': router_name, 'message': message})
            current_app.logger.warning('No se pudieron consultar leases de %s: %s', router_name, message)
            continue

        router_leases, success = mikrotik.query('/ip/dhcp-server/lease')
        if not success:
            message = str(router_leases)
            router_errors.append({'router': router_name, 'message': message})
            current_app.logger.warning('No se pudieron consultar leases de %s: %s', router_name, message)
            continue

        if isinstance(router_leases, dict):
            router_leases = [router_leases]
        if not isinstance(router_leases, list):
            message = 'Respuesta invalida del MikroTik al consultar leases DHCP.'
            router_errors.append({'router': router_name, 'message': message})
            current_app.logger.warning('No se pudieron consultar leases de %s: %s', router_name, message)
            continue

        invalid_lease_count = 0
        for lease in router_leases:
            if not isinstance(lease, dict):
                invalid_lease_count += 1
                continue

            mac_address = str(lease.get('mac-address') or '').strip()
            normalized_mac = re.sub(r'[^0-9a-f]', '', mac_address.lower())
            if not normalized_mac:
                invalid_lease_count += 1
                continue

            assigned_installation = assigned_installations.get(normalized_mac)
            leases.append(
                {
                    'router_name': router_name,
                    'router_is_active': route.is_active,
                    'mac_address': mac_address,
                    'comment': str(lease.get('comment') or '').strip(),
                    'assigned_installation_id': (
                        assigned_installation['installation_id'] if assigned_installation else None
                    ),
                    'assigned_client_code': (
                        assigned_installation['client_code'] if assigned_installation else None
                    ),
                    'assigned_client_name': (
                        assigned_installation['client_name'] if assigned_installation else None
                    ),
                }
            )

        if invalid_lease_count:
            message = (
                f'Se omitieron {invalid_lease_count} lease(s) sin direccion MAC valida '
                'o con respuesta invalida.'
            )
            router_errors.append({'router': router_name, 'message': message})
            current_app.logger.warning('Respuesta parcial de leases de %s: %s', router_name, message)

    return leases, router_errors, len(routes)


def _build_installation_context(
    client_code,
    client=None,
    installation_id=None,
    new_mode=False,
    initial_mac_address='',
):
    installations = get_installations_by_client(client_code) if client_code else []
    routes = get_routes()
    installation = None
    selected_route_id = None
    selected_nap_id = None
    selected_nap_detail_id = None

    if installation_id:
        installation = get_installation(installation_id)
        if installation and client_code and installation.client_code != client_code:
            installation = None

    if installation:
        selected_route_id = installation.route_id
        selected_nap_detail_id = installation.nap_detail_id if hasattr(installation, 'nap_detail_id') else None

        if selected_nap_detail_id:
            nap_selection = get_nap_selection_by_port(selected_nap_detail_id)
            if nap_selection:
                selected_nap_id = nap_selection.nap_id
                if not selected_route_id:
                    selected_route_id = nap_selection.route_id

    nap_options = get_naps_by_route(selected_route_id) if selected_route_id else []
    nap_port_options = get_nap_ports_by_nap(selected_nap_id, current_port_id=selected_nap_detail_id) if selected_nap_id else []

    if not new_mode and installation is None and installation_id is None:
        # Flujo nuevo: tras buscar cliente mostramos primero la lista, no el formulario.
        installation = None

    media_urls = {}

    if installation:
        media_rows = get_installation_media(installation.id)
        for row in media_rows:
            if row.media_type in media_urls:
                continue

            file_data = bytes(row.file_data) if row.file_data is not None else b''
            if not file_data:
                continue

            mime_type = row.mime_type or 'application/octet-stream'
            b64_data = base64.b64encode(file_data).decode('ascii')
            media_urls[row.media_type] = f"data:{mime_type};base64,{b64_data}"

    return {
        'client_name': client.description if client and getattr(client, 'description', None) else '',
        'installations': installations,
        'routes': routes,
        'nap_options': nap_options,
        'nap_port_options': nap_port_options,
        'selected_route_id': selected_route_id,
        'selected_nap_id': selected_nap_id,
        'selected_nap_detail_id': selected_nap_detail_id,
        'installation': installation,
        'media_urls': media_urls,
        'show_form': bool(new_mode or installation),
        'new_mode': bool(new_mode),
        'initial_mac_address': initial_mac_address,
    }


@installations_bp.route('/leases')
def leases():
    lease_rows, router_errors, router_count = _collect_router_leases()
    return render_template(
        'leases.html',
        leases=lease_rows,
        router_errors=router_errors,
        router_count=router_count,
    )


@installations_bp.route('/')
def installations():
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

    total_installations = get_installations_count(search=q)
    total_pages = max(1, (total_installations + per_page - 1) // per_page)

    if page > total_pages:
        page = total_pages

    installations = get_installations(page=page, per_page=per_page, search=q)

    return render_template(
        'installations.html',
        installations=installations,
        q=q,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        total_installations=total_installations,
    )

@installations_bp.route('/installation', methods=['GET'])
def installation():
    code = request.args.get('code')
    raw_installation_id = (request.args.get('installation_id') or '').strip()
    new_mode = (request.args.get('mode') or '').strip().lower() == 'new'
    initial_mac_address = (request.args.get('mac_address') or '').strip()
    installation_id = None
    if raw_installation_id:
        try:
            installation_id = int(raw_installation_id)
        except ValueError:
            installation_id = None

    client = get_client(code) if code else None
    context = _build_installation_context(
        client.code if client else code,
        client=client,
        installation_id=installation_id,
        new_mode=new_mode,
        initial_mac_address=initial_mac_address,
    )

    return render_template(
        'installation.html',
        code=client.code if client else code,
        client_name=context['client_name'],
        form_enabled=True,
        installations=context['installations'],
        routes=context['routes'],
        nap_options=context['nap_options'],
        nap_port_options=context['nap_port_options'],
        selected_route_id=context['selected_route_id'],
        selected_nap_id=context['selected_nap_id'],
        selected_nap_detail_id=context['selected_nap_detail_id'],
        installation=context['installation'],
        media_urls=context['media_urls'],
        show_form=context['show_form'],
        new_mode=context['new_mode'],
        initial_mac_address=context['initial_mac_address'],
    )


@installations_bp.route('/get_client', methods=['GET'])
def search_client():
    raw_code = request.args.get('code') or ''
    code = raw_code.strip()
    initial_mac_address = (request.args.get('mac_address') or '').strip()

    # Permite buscar aunque el usuario escriba puntos o guiones en la cedula.
    normalized_code = ''.join(ch for ch in code if ch.isalnum())

    if not code:
        return render_template(
            'partials/installation_form.html',
            code='',
            client_name='',
            form_enabled=True,
            installations=[],
            routes=get_routes(),
            nap_options=[],
            nap_port_options=[],
            selected_route_id=None,
            selected_nap_id=None,
            selected_nap_detail_id=None,
            installation=None,
            media_urls={},
            show_form=False,
            new_mode=False,
            initial_mac_address=initial_mac_address,
        )

    client = get_client(code)
    if not client and normalized_code != code:
        client = get_client(normalized_code)

    if client:
        context = _build_installation_context(
            client.code,
            client=client,
            new_mode=bool(initial_mac_address),
            initial_mac_address=initial_mac_address,
        )

        if request.headers.get('HX-Request') == 'true':
            return render_template(
                'partials/installation_form.html',
                code=client.code,
                client_name=context['client_name'],
                form_enabled=True,
                installations=context['installations'],
                routes=context['routes'],
                nap_options=context['nap_options'],
                nap_port_options=context['nap_port_options'],
                selected_route_id=context['selected_route_id'],
                selected_nap_id=context['selected_nap_id'],
                selected_nap_detail_id=context['selected_nap_detail_id'],
                installation=context['installation'],
                media_urls=context['media_urls'],
                show_form=context['show_form'],
                new_mode=context['new_mode'],
                initial_mac_address=context['initial_mac_address'],
            )

        return render_template(
            'installation.html',
            code=client.code,
            client_name=context['client_name'],
            form_enabled=True,
            installations=context['installations'],
            routes=context['routes'],
            nap_options=context['nap_options'],
            nap_port_options=context['nap_port_options'],
            selected_route_id=context['selected_route_id'],
            selected_nap_id=context['selected_nap_id'],
            selected_nap_detail_id=context['selected_nap_detail_id'],
            installation=context['installation'],
            media_urls=context['media_urls'],
            show_form=context['show_form'],
            new_mode=context['new_mode'],
            initial_mac_address=context['initial_mac_address'],
        )

    flash("Cliente no encontrado, ingrese datos para crear un nuevo cliente", "warning")
    if request.headers.get('HX-Request') == 'true':
        return (
            '',
            204,
            {
                'HX-Redirect': url_for(
                    'installations.installation',
                    code=code,
                    mode='new' if initial_mac_address else None,
                    mac_address=initial_mac_address or None,
                )
            }
        )

    return render_template(
        'installation.html',
        code=code,
        client_name='',
        form_enabled=True,
        installations=[],
        routes=get_routes(),
            nap_options=[],
            nap_port_options=[],
            selected_route_id=None,
            selected_nap_id=None,
            selected_nap_detail_id=None,
        installation=None,
        media_urls={},
        show_form=False,
        new_mode=False,
        initial_mac_address=initial_mac_address,
    )


@installations_bp.route('/get_installation_form', methods=['GET'])
def get_installation_form():
    code = (request.args.get('code') or '').strip()
    raw_installation_id = (request.args.get('installation_id') or '').strip()
    new_mode = (request.args.get('mode') or '').strip().lower() == 'new'
    initial_mac_address = (request.args.get('mac_address') or '').strip()

    if not code:
        return render_template(
            'partials/installation_form.html',
            code='',
            client_name='',
            form_enabled=True,
            installations=[],
            routes=get_routes(),
            nap_options=[],
            nap_port_options=[],
            selected_route_id=None,
            selected_nap_id=None,
            selected_nap_detail_id=None,
            installation=None,
            media_urls={},
            show_form=False,
            new_mode=False,
            initial_mac_address=initial_mac_address,
        )

    installation_id = None
    if raw_installation_id:
        try:
            installation_id = int(raw_installation_id)
        except ValueError:
            installation_id = None

    client = get_client(code)
    context = _build_installation_context(
        code,
        client=client,
        installation_id=installation_id,
        new_mode=new_mode,
        initial_mac_address=initial_mac_address,
    )
    return render_template(
        'partials/installation_form.html',
        code=code,
        client_name=context['client_name'],
        form_enabled=True,
        installations=context['installations'],
        routes=context['routes'],
        nap_options=context['nap_options'],
        nap_port_options=context['nap_port_options'],
        selected_route_id=context['selected_route_id'],
        selected_nap_id=context['selected_nap_id'],
        selected_nap_detail_id=context['selected_nap_detail_id'],
        installation=context['installation'],
        media_urls=context['media_urls'],
        show_form=context['show_form'],
        new_mode=context['new_mode'],
        initial_mac_address=context['initial_mac_address'],
    )


@installations_bp.route('/get_nap_options', methods=['GET'])
def get_nap_options():
    raw_route_id = (request.args.get('route_id') or '').strip()
    raw_selected_nap_id = (request.args.get('selected_nap_id') or '').strip()
    raw_selected_nap_detail_id = (request.args.get('selected_nap_detail_id') or '').strip()

    route_id = None
    selected_nap_id = None
    selected_nap_detail_id = None

    if raw_route_id:
        try:
            route_id = int(raw_route_id)
        except ValueError:
            route_id = None

    if raw_selected_nap_id:
        try:
            selected_nap_id = int(raw_selected_nap_id)
        except ValueError:
            selected_nap_id = None

    if raw_selected_nap_detail_id:
        try:
            selected_nap_detail_id = int(raw_selected_nap_detail_id)
        except ValueError:
            selected_nap_detail_id = None

    nap_options = get_naps_by_route(route_id) if route_id else []
    if selected_nap_id and not any(item.correlative == selected_nap_id for item in nap_options):
        selected_nap_id = None

    nap_port_options = get_nap_ports_by_nap(selected_nap_id, current_port_id=selected_nap_detail_id) if selected_nap_id else []

    return render_template(
        'partials/nap_port_fields.html',
        nap_options=nap_options,
        nap_port_options=nap_port_options,
        selected_nap_id=selected_nap_id,
        selected_nap_detail_id=selected_nap_detail_id,
    )


@installations_bp.route('/get_nap_port_options', methods=['GET'])
def get_nap_port_options():
    raw_nap_id = (request.args.get('nap_id') or '').strip()
    raw_selected_nap_detail_id = (request.args.get('selected_nap_detail_id') or '').strip()

    nap_id = None
    selected_nap_detail_id = None

    if raw_nap_id:
        try:
            nap_id = int(raw_nap_id)
        except ValueError:
            nap_id = None

    if raw_selected_nap_detail_id:
        try:
            selected_nap_detail_id = int(raw_selected_nap_detail_id)
        except ValueError:
            selected_nap_detail_id = None

    nap_port_options = get_nap_ports_by_nap(nap_id, current_port_id=selected_nap_detail_id) if nap_id else []

    return render_template(
        'partials/nap_port_options.html',
        nap_port_options=nap_port_options,
        selected_nap_detail_id=selected_nap_detail_id,
    )


@installations_bp.route('/add/save', methods=['POST'])
def save_installation():
    raw_installation_id = (request.form.get('installation_id') or '').strip()
    client_code = request.form.get('code')
    install_date = request.form.get('install_date')
    location = request.form.get('location')
    raw_route_id = (request.form.get('route_id') or '').strip()
    raw_nap_id = (request.form.get('nap_id') or '').strip()
    raw_nap_detail_id = (request.form.get('nap_detail_id') or '').strip()
    mac_address = request.form.get('mac_address')
    comment = request.form.get('comment')

    if not client_code:
        flash('Debe ingresar una cedula de cliente antes de guardar.', 'warning')
        return redirect(url_for('installations.installation'))

    if not install_date or not location or not mac_address:
        flash('Complete todos los campos requeridos de la instalacion.', 'warning')
        return redirect(url_for('installations.installation', code=client_code))

    if not raw_route_id:
        flash('Seleccione el router donde esta conectada la instalacion.', 'warning')
        return redirect(url_for('installations.installation', code=client_code))

    try:
        route_id = int(raw_route_id)
    except ValueError:
        flash('Router invalido.', 'warning')
        return redirect(url_for('installations.installation', code=client_code))

    available_routes = {route.correlative for route in get_routes()}
    if not available_routes:
        flash('Debe registrar al menos un router antes de guardar instalaciones.', 'warning')
        return redirect(url_for('installations.installation', code=client_code))

    if available_routes and route_id not in available_routes:
        flash('Seleccione un router valido.', 'warning')
        return redirect(url_for('installations.installation', code=client_code))

    if raw_nap_detail_id:
        if not raw_nap_id:
            flash('La seleccion de NAP o puerto es invalida.', 'warning')
            return redirect(url_for('installations.installation', code=client_code))

        try:
            nap_id = int(raw_nap_id)
            nap_detail_id = int(raw_nap_detail_id)
        except ValueError:
            flash('La seleccion de NAP o puerto es invalida.', 'warning')
            return redirect(url_for('installations.installation', code=client_code))
    else:
        nap_id = None
        nap_detail_id = None

    installation_id = None
    if raw_installation_id:
        try:
            installation_id = int(raw_installation_id)
        except ValueError:
            installation_id = None

    was_update = bool(installation_id)

    if was_update:
        if nap_detail_id is not None:
            if not is_valid_nap_port_for_route(
                route_id=route_id,
                nap_id=nap_id,
                nap_detail_id=nap_detail_id,
                installation_id=installation_id,
            ):
                flash('La relacion Router -> NAP -> Puerto no es valida o el puerto ya esta en uso.', 'warning')
                return redirect(url_for('installations.installation', code=client_code, installation_id=installation_id))

        update_result = update_installation(
            installation_id=installation_id,
            client_code=client_code,
            install_date=install_date,
            location=location,
            route_id=route_id,
            nap_detail_id=nap_detail_id,
            mac_address=mac_address,
            comment=comment,
        )

        if update_result == 'duplicate_client_mac':
            flash('La direccion MAC ya esta registrada en otra instalacion y no puede repetirse.', 'warning')
            return redirect(url_for('installations.installation', code=client_code))

        if not update_result:
            flash('Error al actualizar la instalacion.', 'danger')
            return redirect(url_for('installations.installation', code=client_code))
    else:
        if nap_detail_id is not None:
            if not is_valid_nap_port_for_route(
                route_id=route_id,
                nap_id=nap_id,
                nap_detail_id=nap_detail_id,
                installation_id=None,
            ):
                flash('La relacion Router -> NAP -> Puerto no es valida o el puerto ya esta en uso.', 'warning')
                return redirect(url_for('installations.installation', code=client_code))

        installation_id = create_installation(
            client_code=client_code,
            install_date=install_date,
            location=location,
            route_id=route_id,
            nap_detail_id=nap_detail_id,
            mac_address=mac_address,
            comment=comment,
        )

        if installation_id == 'duplicate_client_mac':
            flash('La direccion MAC ya esta registrada en otra instalacion y no puede repetirse.', 'warning')
            return redirect(url_for('installations.installation', code=client_code))

        if not installation_id:
            flash('Error al guardar la instalacion.', 'danger')
            return redirect(url_for('installations.installation', code=client_code))

    media_fields = {
        'image_label_onu': 'image_label_onu',
        'image_installation': 'image_installation',
    }

    for field_name, media_type in media_fields.items():
        uploaded_file = request.files.get(field_name)

        if not uploaded_file or not uploaded_file.filename:
            continue

        safe_name = secure_filename(uploaded_file.filename)
        file_bytes = uploaded_file.read()
        file_size = len(file_bytes) if file_bytes else None

        if not file_bytes:
            continue

        if was_update:
            upsert_installation_media(
                installation_id=installation_id,
                media_type=media_type,
                file_name=safe_name,
                file_data=file_bytes,
                mime_type=uploaded_file.mimetype,
                file_size_bytes=file_size,
            )
        else:
            create_installation_media(
                installation_id=installation_id,
                media_type=media_type,
                file_name=safe_name,
                file_data=file_bytes,
                mime_type=uploaded_file.mimetype,
                file_size_bytes=file_size,
            )

    flash('Se actualizo correctamente la instalacion' if was_update else 'Se guardo correctamente la instalacion', 'success')
    return redirect(url_for('installations.installation', code=client_code, installation_id=installation_id))


@installations_bp.route('/delete', methods=['POST'])
def remove_installation():
    raw_installation_id = (request.form.get('installation_id') or '').strip()
    client_code = (request.form.get('code') or '').strip()

    if not raw_installation_id or not client_code:
        flash('No se encontro la instalacion a eliminar.', 'warning')
        return redirect(url_for('installations.installation', code=client_code or None))

    try:
        installation_id = int(raw_installation_id)
    except ValueError:
        flash('Id de instalacion invalido.', 'warning')
        return redirect(url_for('installations.installation', code=client_code))

    deleted = delete_installation(
        installation_id=installation_id,
        client_code=client_code,
    )

    if not deleted:
        flash('No fue posible eliminar la instalacion.', 'danger')
        return redirect(url_for('installations.installation', code=client_code))

    flash('Se elimino correctamente la instalacion.', 'warning')
    return redirect(url_for('installations.installation', code=client_code))


@installations_bp.route('/modal_clients', methods=['GET'])
def modal_clients():
    q = (request.args.get('q') or '').strip()
    initial_mac_address = (request.args.get('mac_address') or '').strip()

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
        'partials/modal_clients_installations.html',
        clients=clients,
        q=q,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        total_clients=total_clients,
        initial_mac_address=initial_mac_address,
    )
