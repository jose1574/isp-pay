import importlib
import os
import re
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import call, patch

os.environ['AUTO_INIT_DB'] = 'false'
os.environ['SECRET_KEY'] = 'unit-test-session-secret-with-at-least-32-characters'

from flaskr import create_app, db
from sqlalchemy import text
from werkzeug.security import generate_password_hash


routes_module = importlib.import_module('flaskr.installations.routes')
subscriptions_routes_module = importlib.import_module('flaskr.subscriptions.routes')
automation_worker_module = importlib.import_module('flaskr.automation.services.worker')


class FakeMikroTik:
    def __init__(self, response):
        self.response = response

    def query(self, endpoint):
        if endpoint != '/ip/dhcp-server/lease':
            raise AssertionError(f'Unexpected MikroTik endpoint: {endpoint}')
        return self.response


class FakeServiceStatusMikroTik:
    def __init__(self, response):
        self.response = response
        self.queried_endpoints = []

    def query(self, endpoint):
        self.queried_endpoints.append(endpoint)
        if endpoint != '/ip/dhcp-server/lease':
            raise AssertionError(f'Unexpected MikroTik endpoint: {endpoint}')
        return self.response


class InstallationLeasesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app = create_app(
            {
                'AUTO_INIT_DB': False,
                'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:',
                'SECRET_KEY': 'test-only-secret-key-0123456789x',
                'TESTING': True,
            }
        )
        with app.app_context():
            db.session.execute(text("ATTACH DATABASE ':memory:' AS genius"))
            db.session.execute(
                text(
                    """
                    CREATE TABLE genius.app_users (
                        user_id INTEGER PRIMARY KEY,
                        username VARCHAR(64) NOT NULL,
                        display_name VARCHAR(120) NOT NULL,
                        password_hash VARCHAR(255) NOT NULL,
                        is_admin BOOLEAN NOT NULL DEFAULT FALSE,
                        is_active BOOLEAN NOT NULL DEFAULT TRUE,
                        session_version INTEGER NOT NULL DEFAULT 1,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            db.session.execute(
                text(
                    """
                    INSERT INTO genius.app_users (
                        user_id, username, display_name, password_hash, is_admin
                    ) VALUES (1, 'test-admin', 'Test Admin', :password_hash, TRUE)
                    """
                ),
                {'password_hash': generate_password_hash('a-secure-test-password')},
            )
            db.session.commit()
        cls.client = app.test_client()
        login_page = cls.client.get('/auth/login').get_data(as_text=True)
        csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', login_page).group(1)
        response = cls.client.post(
            '/auth/login',
            data={
                'csrf_token': csrf_token,
                'username': 'test-admin',
                'password': 'a-secure-test-password',
            },
        )
        if response.status_code != 302:
            raise AssertionError('Could not authenticate test admin.')

    @classmethod
    def tearDownClass(cls):
        app = cls.client.application
        with app.app_context():
            db.session.remove()
            db.engine.dispose()

    def test_lease_list_keeps_results_when_a_router_fails(self):
        routers = [
            SimpleNamespace(
                correlative=1,
                identity='Router A',
                description='Router A',
                ip_address='10.0.0.1',
                is_active=True,
            ),
            SimpleNamespace(
                correlative=2,
                identity='Router B',
                description='Router B',
                ip_address='10.0.0.2',
                is_active=False,
            ),
        ]

        def connect(route_id):
            if route_id == 1:
                return FakeMikroTik(
                    (
                        [
                            {'mac-address': 'AA:BB:CC:DD:EE:FF', 'comment': 'ONU cliente'},
                            {'mac-address': '00:11:22:33:44:55', 'comment': 'Bodega'},
                        ],
                        True,
                    )
                )
            return FakeMikroTik(('router timeout', False))

        with (
            patch.object(routes_module, 'get_routes', return_value=routers),
            patch.object(
                routes_module,
                'get_installation_mac_assignments',
                return_value=[
                    {
                        'normalized_mac': 'aabbccddeeff',
                        'installation_id': 17,
                        'client_code': 'C1',
                        'client_name': 'Cliente Uno',
                    }
                ],
            ),
            patch.object(routes_module, 'conn_mikrotik', side_effect=connect),
        ):
            response = self.client.get('/installations/leases')

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('AA:BB:CC:DD:EE:FF', page)
        self.assertIn('ONU cliente', page)
        self.assertIn('Ya asignada', page)
        self.assertIn('Cliente Uno', page)
        self.assertIn('installation?code=C1&amp;installation_id=17', page)
        self.assertIn('installation?mode=new&amp;mac_address=00:11:22:33:44:55', page)
        self.assertIn('data-lease-url="/installations/installation?code=C1&amp;installation_id=17"', page)
        self.assertIn('data-lease-url="/installations/installation?mode=new&amp;mac_address=00:11:22:33:44:55"', page)
        self.assertIn('id="lease-page-size"', page)
        self.assertIn('<option value="10" selected>10</option>', page)
        self.assertIn('id="lease-assignment-filter"', page)
        self.assertIn('<option value="assigned">Asignados</option>', page)
        self.assertIn('<option value="unassigned">Sin asignar</option>', page)
        self.assertIn('id="lease-pagination"', page)
        self.assertNotIn('Filtrar por router', page)
        self.assertNotIn('Filtrar por MAC', page)
        self.assertNotIn('Filtrar por comment', page)
        self.assertIn('00:11:22:33:44:55', page)
        self.assertIn('Router B', page)
        self.assertIn('router timeout', page)

    def test_subscriptions_client_modal_filters_while_typing(self):
        with (
            patch.object(subscriptions_routes_module, 'get_clients_count', return_value=1) as count_clients,
            patch.object(
                subscriptions_routes_module,
                'get_clients',
                return_value=[
                    SimpleNamespace(code='C4', description='Cliente Cuatro', phone='456')
                ],
            ) as get_clients,
        ):
            response = self.client.get('/subscriptions/modal_clients?q=Cliente')

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('hx-trigger="submit, input delay:300ms"', page)
        self.assertIn('value="Cliente"', page)
        count_clients.assert_called_once_with(search='Cliente')
        get_clients.assert_called_once_with(page=1, per_page=10, search='Cliente')

    def test_installation_client_search_updates_results_without_replacing_input(self):
        with (
            patch.object(routes_module, 'get_clients_count', return_value=1) as count_clients,
            patch.object(
                routes_module,
                'get_clients',
                return_value=[
                    SimpleNamespace(code='C4', description='Cliente Cuatro', phone='456')
                ],
            ) as get_clients,
        ):
            response = self.client.get('/installations/modal_clients?q=Cliente')

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('hx-target="#modal_clients_results"', page)
        self.assertIn('hx-select="#modal_clients_results"', page)
        self.assertIn('hx-sync="this:replace"', page)
        self.assertRegex(
            page,
            r'(?s)<form\b.*?hx-target="#modal_clients_results".*?</form>'
            r'\s*<div id="modal_clients_results">',
        )
        self.assertIn('value="Cliente"', page)
        count_clients.assert_called_once_with(search='Cliente')
        get_clients.assert_called_once_with(page=1, per_page=10, search='Cliente')

    def test_selected_mac_survives_new_installation_and_client_search(self):
        mac_address = 'AA:BB:CC:DD:EE:FF'

        with patch.object(routes_module, 'get_routes', return_value=[]):
            response = self.client.get(
                '/installations/installation?mode=new&mac_address=AA%3ABB%3ACC%3ADD%3AEE%3AFF'
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(f'value="{mac_address}"', response.get_data(as_text=True))

        with (
            patch.object(routes_module, 'get_routes', return_value=[]),
            patch.object(routes_module, 'get_installations_by_client', return_value=[]),
            patch.object(
                routes_module,
                'get_client',
                return_value=SimpleNamespace(code='C2', description='Cliente Dos'),
            ),
        ):
            response = self.client.get(
                '/installations/get_client?code=C2&mac_address=AA%3ABB%3ACC%3ADD%3AEE%3AFF',
                headers={'HX-Request': 'true'},
            )

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(f'value="{mac_address}"', page)
        self.assertIn('mode=new', page)

        with (
            patch.object(routes_module, 'get_clients_count', return_value=1),
            patch.object(
                routes_module,
                'get_clients',
                return_value=[
                    SimpleNamespace(code='C3', description='Cliente Tres', phone='123')
                ],
            ),
        ):
            response = self.client.get(
                '/installations/modal_clients?mac_address=AA%3ABB%3ACC%3ADD%3AEE%3AFF'
            )

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('mode=new', page)
        self.assertIn(f'mac_address={mac_address}', page)
        self.assertIn('hx-trigger="submit, input delay:300ms"', page)

    def test_assigned_lease_opens_existing_installation_with_saved_values(self):
        installation = SimpleNamespace(
            id=17,
            client_code='C1',
            install_date=date(2026, 12, 1),
            location='Calle Principal',
            route_id=None,
            nap_detail_id=None,
            mac_address='AA:BB:CC:DD:EE:FF',
            comment='ONU ya registrada',
        )

        with (
            patch.object(routes_module, 'get_client', return_value=SimpleNamespace(code='C1', description='Cliente Uno')),
            patch.object(routes_module, 'get_installations_by_client', return_value=[]),
            patch.object(routes_module, 'get_routes', return_value=[]),
            patch.object(routes_module, 'get_installation', return_value=installation),
            patch.object(routes_module, 'get_installation_media', return_value=[]),
        ):
            response = self.client.get('/installations/installation?code=C1&installation_id=17')

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('value="2026-12-01"', page)
        self.assertIn('value="Calle Principal"', page)
        self.assertIn('value="AA:BB:CC:DD:EE:FF"', page)
        self.assertIn('ONU ya registrada', page)

    def test_service_status_separates_router_access_and_network_connection(self):
        subscriptions = [
            {
                'client_code': 'C1',
                'client_name': 'Cliente Uno',
                'installation': 17,
                'installation_no_installation': 'contrato-17',
                'installation_mac_address': 'AA:BB:CC:DD:EE:01',
                'route_id': 1,
                'router_name': 'MikroTik Principal',
                'plan_code': 'P1',
                'plan_description': 'Plan Uno',
                'status': 'activo',
            },
            {
                'client_code': 'C2',
                'client_name': 'Cliente Dos',
                'installation': 18,
                'installation_no_installation': 'contrato-18',
                'installation_mac_address': 'AA:BB:CC:DD:EE:02',
                'route_id': 1,
                'plan_code': 'P1',
                'plan_description': 'Plan Uno',
                'status': 'suspendido_temporal',
            },
            {
                'client_code': 'C3',
                'client_name': 'Cliente Tres',
                'installation': 19,
                'installation_no_installation': 'contrato-19',
                'installation_mac_address': 'AA:BB:CC:DD:EE:03',
                'route_id': 1,
                'plan_code': 'P2',
                'plan_description': 'Plan Dos',
                'status': 'retirado',
            },
            {
                'client_code': 'C4',
                'client_name': 'Cliente Cuatro',
                'installation': 20,
                'installation_no_installation': 'contrato-20',
                'installation_mac_address': 'AA:BB:CC:DD:EE:04',
                'route_id': 2,
                'plan_code': 'P2',
                'plan_description': 'Plan Dos',
                'status': 'activo',
            },
            {
                'client_code': 'C5',
                'client_name': 'Cliente Cinco',
                'installation': 21,
                'installation_no_installation': 'contrato-21',
                'installation_mac_address': 'AA:BB:CC:DD:EE:05',
                'route_id': 1,
                'plan_code': 'P1',
                'plan_description': 'Plan Uno',
                'status': 'activo',
            },
        ]
        router_one = FakeServiceStatusMikroTik(
            (
                [
                    {
                        'mac-address': 'aa-bb-cc-dd-ee-01',
                        'status': 'bound',
                        'block-access': 'no',
                    },
                    {
                        'mac-address': 'AA:BB:CC:DD:EE:02',
                        'status': 'waiting',
                        'block-access': 'yes',
                    },
                    {
                        'mac-address': 'AA:BB:CC:DD:EE:05',
                        'status': 'bound',
                    },
                ],
                True,
            )
        )

        def connect(route_id):
            if route_id == 1:
                return router_one
            return FakeServiceStatusMikroTik(('router timeout', False))

        with (
            patch.object(subscriptions_routes_module, 'get_subscriptions_count', return_value=5),
            patch.object(subscriptions_routes_module, 'get_subscriptions', return_value=subscriptions),
            patch.object(subscriptions_routes_module, 'conn_mikrotik', side_effect=connect) as connect_router,
        ):
            response = self.client.get('/subscriptions/service-status')

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Cliente Uno', page)
        self.assertIn('MikroTik Principal', page)
        self.assertIn('data-router-name="MikroTik Principal"', page)
        self.assertIn('Activo', page)
        self.assertIn('Habilitado', page)
        self.assertIn('Conectado', page)
        self.assertIn('Bloqueado', page)
        self.assertIn('Suspendido temporalmente', page)
        self.assertRegex(
            page,
            r'(?s)Cliente Cinco.*?<span class="badge text-bg-success">\s*Habilitado\s*</span>',
        )
        self.assertIn('Sin lease', page)
        self.assertIn('Desconectado', page)
        self.assertIn('No se pudo consultar el router #2: router timeout', page)
        self.assertIn('No disponible', page)
        self.assertEqual(connect_router.call_count, 2)
        self.assertEqual(router_one.queried_endpoints, ['/ip/dhcp-server/lease'])

    def test_service_status_mismatch_filter_shows_router_enabled_when_app_is_not(self):
        subscriptions = [
            {
                'client_code': 'C1',
                'client_name': 'Cliente Activo',
                'installation': 1,
                'installation_no_installation': 'contrato-1',
                'installation_mac_address': 'AA:BB:CC:DD:EE:01',
                'route_id': 1,
                'plan_code': 'P1',
                'plan_description': 'Plan Uno',
                'status': 'activo',
            },
            {
                'client_code': 'C2',
                'client_name': 'Cliente Suspendido',
                'installation': 2,
                'installation_no_installation': 'contrato-2',
                'installation_mac_address': 'AA:BB:CC:DD:EE:02',
                'route_id': 1,
                'plan_code': 'P1',
                'plan_description': 'Plan Uno',
                'status': 'suspendido_temporal',
            },
            {
                'client_code': 'C3',
                'client_name': 'Cliente Bloqueado Activo',
                'installation': 3,
                'installation_no_installation': 'contrato-3',
                'installation_mac_address': 'AA:BB:CC:DD:EE:03',
                'route_id': 1,
                'plan_code': 'P1',
                'plan_description': 'Plan Uno',
                'status': 'activo',
            },
            {
                'client_code': 'C4',
                'client_name': 'Cliente Bloqueado Suspendido',
                'installation': 4,
                'installation_no_installation': 'contrato-4',
                'installation_mac_address': 'AA:BB:CC:DD:EE:04',
                'route_id': 1,
                'plan_code': 'P1',
                'plan_description': 'Plan Uno',
                'status': 'suspendido_por_falta_de_pago',
            },
        ]
        router = FakeServiceStatusMikroTik(
            (
                [
                    {'mac-address': 'AA:BB:CC:DD:EE:01', 'status': 'bound', 'block-access': 'no'},
                    {'mac-address': 'AA:BB:CC:DD:EE:02', 'status': 'bound', 'block-access': 'no'},
                    {'mac-address': 'AA:BB:CC:DD:EE:03', 'status': 'bound', 'block-access': 'yes'},
                    {'mac-address': 'AA:BB:CC:DD:EE:04', 'status': 'bound', 'block-access': 'yes'},
                ],
                True,
            )
        )

        with (
            patch.object(
                subscriptions_routes_module,
                'get_subscriptions_count',
            ) as count_subscriptions,
            patch.object(
                subscriptions_routes_module,
                'get_subscriptions',
                return_value=subscriptions,
            ) as get_subscriptions,
            patch.object(subscriptions_routes_module, 'conn_mikrotik', return_value=router),
        ):
            response = self.client.get(
                '/subscriptions/service-status?mismatch=router_enabled_app_inactive'
            )

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Cliente Suspendido', page)
        self.assertNotIn('Cliente Activo', page)
        self.assertNotIn('Cliente Bloqueado Activo', page)
        self.assertNotIn('Cliente Bloqueado Suspendido', page)
        self.assertIn('Mostrando 1 de 1 suscripciones', page)
        self.assertIn('value="router_enabled_app_inactive" selected', page)
        get_subscriptions.assert_called_once_with(search='')
        count_subscriptions.assert_not_called()

    def test_service_status_handles_missing_installation_and_filters(self):
        subscription = {
            'client_code': 'C5',
            'client_name': 'Cliente Sin Instalación',
            'installation': None,
            'installation_no_installation': None,
            'installation_mac_address': None,
            'route_id': None,
            'plan_code': 'P3',
            'plan_description': 'Plan Tres',
            'status': 'activo',
        }

        with (
            patch.object(subscriptions_routes_module, 'get_subscriptions_count', return_value=1) as count_subscriptions,
            patch.object(
                subscriptions_routes_module,
                'get_subscriptions',
                return_value=[subscription],
            ) as get_subscriptions,
            patch.object(subscriptions_routes_module, 'conn_mikrotik') as connect_router,
        ):
            response = self.client.get('/subscriptions/service-status?q=Cliente')

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Sin instalación', page)
        self.assertIn('No disponible', page)
        self.assertNotIn('Desconectado', page)
        self.assertIn('id="serviceActionModal"', page)
        self.assertIn('data-bs-target="#serviceActionModal"', page)
        self.assertIn('Esta acción modifica el acceso en MikroTik y no cambia el estado de ISP PAY.', page)
        count_subscriptions.assert_called_once_with(search='Cliente')
        get_subscriptions.assert_called_once_with(page=1, per_page=10, search='Cliente')
        connect_router.assert_not_called()

    def test_service_status_returns_live_search_partial_for_htmx(self):
        subscription = {
            'client_code': 'C6',
            'client_name': 'Cliente Seis',
            'installation': None,
            'installation_no_installation': None,
            'installation_mac_address': None,
            'route_id': None,
            'plan_code': 'P4',
            'plan_description': 'Plan Cuatro',
            'status': 'activo',
        }

        with (
            patch.object(subscriptions_routes_module, 'get_subscriptions_count', return_value=1),
            patch.object(subscriptions_routes_module, 'get_subscriptions', return_value=[subscription]),
        ):
            response = self.client.get(
                '/subscriptions/service-status?q=Cliente',
                headers={'HX-Request': 'true'},
            )

        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('<!doctype html>', page.lower())
        self.assertIn(
            'hx-trigger="submit, keyup changed delay:300ms from:#service-status-search-q, change from:#service-status-mismatch"',
            page,
        )
        self.assertIn('name="mismatch"', page)
        self.assertIn('Cliente Seis', page)
        self.assertIn('service-status-results', page)

    def test_service_status_router_actions_only_update_mikrotik(self):
        action_data = {
            'route_id': '3',
            'mac_address': 'AA:BB:CC:DD:EE:FF',
            'q': 'Cliente Uno',
            'page': '2',
            'per_page': '10',
            'mismatch': 'router_enabled_app_inactive',
        }

        with patch.object(
            automation_worker_module,
            'client_activation',
            side_effect=[
                (True, 'Cliente activado correctamente.'),
                (True, 'Cliente desactivado correctamente.'),
            ],
        ) as client_activation:
            activate_response = self.client.post(
                '/subscriptions/service-status/router/activate',
                data=action_data,
            )
            deactivate_response = self.client.post(
                '/subscriptions/service-status/router/deactivate',
                data=action_data,
            )

        self.assertEqual(activate_response.status_code, 302)
        self.assertEqual(deactivate_response.status_code, 302)
        self.assertIn('q=Cliente+Uno', activate_response.headers['Location'])
        self.assertIn('page=2', activate_response.headers['Location'])
        self.assertIn('mismatch=router_enabled_app_inactive', activate_response.headers['Location'])
        self.assertEqual(
            client_activation.call_args_list,
            [
                call('AA:BB:CC:DD:EE:FF', 3, enabled=True),
                call('AA:BB:CC:DD:EE:FF', 3, enabled=False),
            ],
        )
