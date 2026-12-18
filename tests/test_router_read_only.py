import unittest
from types import SimpleNamespace
from unittest.mock import patch

from flask import g, render_template
from flaskr import conn_mikrotik, create_app
from flaskr.automation import routes as automation_routes
from flaskr.automation.services import worker
from flaskr.mikrotik_services import (
    ROUTER_WRITES_DISABLED_MESSAGE,
    MikroTikClient,
    RouterWritesDisabledError,
)


class FakeApi:
    def path(self, *parts):
        if parts != ('system', 'identity'):
            raise AssertionError(f'Unexpected MikroTik endpoint: {parts}')
        return iter([{'name': 'CHR-test'}])

    def close(self):
        pass


class RouterReadOnlyTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app(
            {
                'AUTO_INIT_DB': False,
                'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:',
                'SECRET_KEY': 'test-only-secret-key-0123456789x',
                'TESTING': True,
                'MIKROTIK_READ_ONLY': True,
            }
        )
        self.app_context = self.app.app_context()
        self.app_context.push()

    def tearDown(self):
        self.app_context.pop()

    def test_router_client_blocks_mutations_before_connecting(self):
        client = MikroTikClient(
            host='192.0.2.1',
            user='isp-pay-test',
            password='test-only',
        )

        with patch.object(client, '_connect') as connect:
            success, message = client.set_dhcp_lease_block_access('*1', 'yes')

        self.assertFalse(success)
        self.assertEqual(message, ROUTER_WRITES_DISABLED_MESSAGE)
        connect.assert_not_called()

    def test_router_client_instance_flag_blocks_mutations(self):
        client = MikroTikClient(
            host='192.0.2.1',
            user='isp-pay-test',
            password='test-only',
            read_only=True,
        )

        with patch.object(client, '_connect') as connect:
            success, message = client.set_dhcp_lease_block_access('*1', 'yes')

        self.assertFalse(success)
        self.assertEqual(message, ROUTER_WRITES_DISABLED_MESSAGE)
        connect.assert_not_called()

    def test_router_client_still_allows_read_queries(self):
        client = MikroTikClient(
            host='192.0.2.1',
            user='isp-pay-test',
            password='test-only',
            read_only=True,
        )

        with patch.object(client, '_connect', return_value=FakeApi()):
            result, success = client.query('/system/identity')

        self.assertTrue(success)
        self.assertEqual(result, [{'name': 'CHR-test'}])

    def test_connection_uses_read_only_application_setting(self):
        with patch(
            'flaskr.get_credentials_route',
            return_value={
                'ip_address': '192.0.2.1',
                'api_port': 8728,
                'username': 'isp-pay-test',
                'password': 'test-only',
            },
        ):
            client = conn_mikrotik(route_id=1)

        self.assertTrue(client.read_only)

    def test_application_logs_read_only_mode_at_startup(self):
        with self.assertLogs('flaskr', level='WARNING') as captured:
            create_app(
                {
                    'AUTO_INIT_DB': False,
                    'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:',
                    'SECRET_KEY': 'test-only-secret-key-0123456789x',
                    'MIKROTIK_READ_ONLY': True,
                }
            )

        self.assertTrue(
            any('modo solo lectura para routers' in message.lower() for message in captured.output)
        )

    def test_client_activation_does_not_connect_in_read_only_mode(self):
        with patch.object(worker, 'conn_mikrotik') as connect:
            success, message = worker.client_activation(
                'AA:BB:CC:DD:EE:FF',
                route_id=1,
                enabled=False,
            )

        self.assertFalse(success)
        self.assertEqual(message, ROUTER_WRITES_DISABLED_MESSAGE)
        connect.assert_not_called()

    def test_overdue_automation_is_blocked_before_database_work(self):
        with (
            patch.object(worker, 'create_due_receivables') as create_due,
            patch.object(worker, 'suspend_overdue_subscriptions') as suspend,
        ):
            with self.assertRaises(RouterWritesDisabledError):
                worker.process_subscription_billing()

        create_due.assert_not_called()
        suspend.assert_not_called()

    def test_paid_automation_is_blocked_before_database_work(self):
        with (
            patch.object(worker, 'sync_paid_subscription_reactivation_queue') as sync_queue,
        ):
            with self.assertRaises(RouterWritesDisabledError):
                worker.process_paid_subscription_reactivations()

        sync_queue.assert_not_called()

    def test_cli_automation_commands_report_read_only_mode(self):
        runner = self.app.test_cli_runner()

        for command in ('check-overdue-subscriptions', 'check-paid-subscriptions'):
            with self.subTest(command=command):
                result = runner.invoke(args=[command])

                self.assertNotEqual(result.exit_code, 0)
                self.assertIn(ROUTER_WRITES_DISABLED_MESSAGE, result.output)

    def test_web_automation_routes_report_read_only_mode(self):
        for path, view in (
            ('/automation/run-overdue-check', automation_routes.run_overdue_check),
            ('/automation/run-paid-check', automation_routes.run_paid_check),
        ):
            with self.subTest(path=path):
                with self.app.test_request_context(path, method='POST'):
                    response = view()

                self.assertEqual(response.status_code, 302)
                self.assertIn('/automation/', response.location)

    def test_templates_hide_router_write_actions_in_read_only_mode(self):
        with self.app.test_request_context('/automation/'):
            g.current_user = None
            automation_html = render_template(
                'automation.html',
                routers_info=[],
                events=[],
            )
            subscriptions_html = render_template(
                'subscriptions.html',
                subscriptions=[
                    SimpleNamespace(
                        client_code='TEST-1',
                        client_name='Cliente de prueba',
                        installation=1,
                        installation_no_installation='contrato-1',
                        correlative=1,
                        plan_code='TEST',
                        plan_description='Plan de prueba',
                        status='activo',
                        cutoff_day=1,
                        credit_day=0,
                        price_applied=1,
                        route_id=1,
                        installation_mac_address='AA:BB:CC:DD:EE:FF',
                    )
                ],
                per_page=10,
                page=1,
                total_pages=1,
                q='',
                total_subscriptions=1,
            )
            service_status_html = render_template(
                'service_status.html',
                subscriptions=[],
                router_errors=[],
                q='',
                page=1,
                per_page=10,
                total_pages=1,
                total_subscriptions=0,
                mismatch='all',
            )

        self.assertIn('Modo de pruebas de solo lectura', automation_html)
        self.assertNotIn('/automation/run-overdue-check', automation_html)
        self.assertIn('Router en solo lectura', subscriptions_html)
        self.assertNotIn('/automation/activate_client/', subscriptions_html)
        self.assertIn('Modo de pruebas de solo lectura', service_status_html)
        self.assertIn('&& !true', service_status_html)


if __name__ == '__main__':
    unittest.main()
