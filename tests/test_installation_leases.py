import importlib
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from flaskr import create_app


routes_module = importlib.import_module('flaskr.installations.routes')
subscriptions_routes_module = importlib.import_module('flaskr.subscriptions.routes')


class FakeMikroTik:
    def __init__(self, response):
        self.response = response

    def query(self, endpoint):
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
            }
        )
        cls.client = app.test_client()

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
