import unittest
from types import SimpleNamespace
from unittest.mock import patch

from flask import g, get_flashed_messages, render_template
from sqlalchemy import text

from flaskr import conn_mikrotik, create_app, db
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

    def test_automation_report_pages_show_their_filtered_history(self):
        cases = (
            (
                '/automation/reports/overdue',
                automation_routes.overdue_report,
                'Revisión de vencidos',
                ('due_subscription_check', 'overdue_subscription_check'),
            ),
            (
                '/automation/reports/paid',
                automation_routes.paid_report,
                'Revisión por pagos',
                ('paid_subscription_reactivation',),
            ),
        )
        for path, view, title, automation_names in cases:
            with self.subTest(path=path):
                event = {
                    'id': 42,
                    'created_at': '2026-12-18 12:00:00',
                    'automation_name': automation_names[0],
                    'action': 'run_summary',
                    'status': 'success',
                    'subscription_correlative': None,
                    'receivable_correlative': None,
                    'client_code': None,
                    'message': 'Proceso finalizado correctamente.',
                }
                with (
                    self.app.test_request_context(path),
                    patch.object(
                        automation_routes,
                        'get_recent_automation_events',
                        return_value=[event],
                    ) as get_events,
                ):
                    g.current_user = None
                    html = view()

                self.assertIn(title, html)
                self.assertIn('Proceso finalizado correctamente.', html)
                self.assertIn('/automation/reports/execution/42', html)
                self.assertNotIn('/automation/run-overdue-check', html)
                self.assertNotIn('/automation/run-paid-check', html)
                get_events.assert_called_once_with(
                    limit=100,
                    automation_names=automation_names,
                    action='run_summary',
                )

    def test_execution_report_displays_lease_details(self):
        summary = {
            'id': 42,
            'automation_name': 'overdue_subscription_check',
            'action': 'run_summary',
            'status': 'success',
            'message': 'procesadas=1, suspendidas=1',
            'created_at': '2026-12-18 12:00:00',
            'route_id': None,
            'mac_address': None,
        }
        event = {
            'id': 41,
            'action': 'suspend_subscription',
            'status': 'success',
            'message': 'Suscripción suspendida automáticamente.',
            'created_at': '2026-12-18 11:59:00',
            'mac_address': 'AA:BB:CC:DD:EE:FF',
            'route_id': 3,
            'client_code': 'CLI-01',
            'subscription_correlative': 101,
            'receivable_correlative': 501,
        }
        class FakeLeaseRouter:
            def query(self, path):
                self.path = path
                return ([{'mac-address': 'AA:BB:CC:DD:EE:FF', 'comment': 'Cliente residencia'}], True)

        router = FakeLeaseRouter()
        with (
            self.app.test_request_context('/automation/reports/execution/42'),
            patch.object(
                automation_routes,
                'get_automation_execution_events',
                return_value=(summary, [event, summary]),
            ),
            patch.object(automation_routes, 'conn_mikrotik', return_value=router) as connect_router,
        ):
            g.current_user = None
            html = automation_routes.execution_report(42)

        self.assertIn('Detalle por lease de MikroTik', html)
        self.assertIn('AA:BB:CC:DD:EE:FF', html)
        self.assertIn('Cliente residencia', html)
        self.assertIn('Suspensión de suscripción', html)
        self.assertIn('Suscripción suspendida automáticamente.', html)
        self.assertIn('/automation/reports/overdue', html)
        connect_router.assert_called_once_with(3)
        self.assertEqual(router.path, '/ip/dhcp-server/lease')

    def test_report_page_offers_its_execution_action_when_writes_are_enabled(self):
        self.app.config['MIKROTIK_READ_ONLY'] = False
        try:
            with (
                self.app.test_request_context('/automation/reports/overdue'),
                patch.object(automation_routes, 'get_recent_automation_events', return_value=[]),
            ):
                g.current_user = None
                html = automation_routes.overdue_report()
        finally:
            self.app.config['MIKROTIK_READ_ONLY'] = True

        self.assertIn('action="/automation/run-overdue-check"', html)
        self.assertIn('Ejecutar revisión de vencidos', html)

    def test_automation_event_query_filters_by_automation_names(self):
        db.session.execute(text("ATTACH DATABASE ':memory:' AS genius"))
        db.session.execute(
            text(
                """
                CREATE TABLE genius.automation_event_log (
                    id INTEGER PRIMARY KEY,
                    automation_name TEXT,
                    action TEXT,
                    status TEXT,
                    message TEXT,
                    client_code TEXT,
                    subscription_correlative INTEGER,
                    receivable_correlative INTEGER,
                    route_id INTEGER,
                    mac_address TEXT,
                    created_at TEXT
                )
                """
            )
        )
        for event_id, automation_name, action, mac_address in (
            (1, 'due_subscription_check', 'create_receivable', None),
            (2, 'due_subscription_check', 'run_summary', None),
            (3, 'overdue_subscription_check', 'suspend_subscription', 'AA:BB:CC:DD:EE:FF'),
            (4, 'overdue_subscription_check', 'run_summary', None),
            (5, 'paid_subscription_reactivation', 'reactivate_subscription', '11:22:33:44:55:66'),
            (6, 'paid_subscription_reactivation', 'run_summary', None),
        ):
            db.session.execute(
                text(
                    """
                    INSERT INTO genius.automation_event_log (
                        id, automation_name, action, status, message, mac_address, created_at
                    )
                    VALUES (:id, :automation_name, :action, 'success', 'Done', :mac_address, '2026-12-18')
                    """
                ),
                {
                    'id': event_id,
                    'automation_name': automation_name,
                    'action': action,
                    'mac_address': mac_address,
                },
            )

        events = worker.get_recent_automation_events(
            limit=100,
            automation_names=('due_subscription_check', 'overdue_subscription_check'),
            action='run_summary',
        )

        self.assertEqual(
            [event['automation_name'] for event in events],
            ['overdue_subscription_check', 'due_subscription_check'],
        )

        summary, execution_events = worker.get_automation_execution_events(4)
        self.assertEqual(summary['automation_name'], 'overdue_subscription_check')
        self.assertEqual(
            [event['id'] for event in execution_events],
            [3, 4],
        )
        self.assertEqual(execution_events[0]['mac_address'], 'AA:BB:CC:DD:EE:FF')

    def test_due_receivable_events_keep_the_lease_mac_for_comment_lookup(self):
        subscription = SimpleNamespace(
            correlative=101,
            client_code='CLI-01',
            route_id=3,
            installation_mac_address='AA:BB:CC:DD:EE:FF',
        )
        with (
            patch.object(worker, 'get_due_active_subscriptions', return_value=[subscription]),
            patch.object(worker, 'create_receivable_for_overdue_subscription', return_value=(True, 501)),
            patch.object(worker, 'log_automation_event') as log_event,
        ):
            worker.create_due_receivables(reference_date='2026-12-18')

        self.assertEqual(log_event.call_args_list[0].kwargs['mac_address'], 'AA:BB:CC:DD:EE:FF')

    def test_automation_runs_redirect_to_their_report_with_a_summary(self):
        cases = (
            (
                '/automation/run-overdue-check',
                automation_routes.run_overdue_check,
                'automation.overdue_report',
                '/automation/reports/overdue',
                {
                    'reference_date': '2026-12-18',
                    'due_processed': 2,
                    'due_created': 1,
                    'overdue_processed': 1,
                    'suspended': 1,
                    'errors': [],
                },
                'cuentas creadas=1',
            ),
            (
                '/automation/run-paid-check',
                automation_routes.run_paid_check,
                'automation.paid_report',
                '/automation/reports/paid',
                {
                    'synced': 2,
                    'processed': 1,
                    'activated': 1,
                    'already_active': 0,
                    'errors': [],
                },
                'reactivados=1',
            ),
        )
        for path, view, redirect_endpoint, redirect_path, result, summary in cases:
            with self.subTest(path=path):
                process = (
                    'process_subscription_billing'
                    if redirect_endpoint == 'automation.overdue_report'
                    else 'process_paid_subscription_reactivations'
                )
                with (
                    self.app.test_request_context(path, method='POST'),
                    patch.object(automation_routes, process, return_value=result),
                ):
                    response = view()
                    messages = get_flashed_messages(with_categories=True)

                self.assertTrue(response.location.endswith(redirect_path))
                self.assertIn(summary, messages[0][1])


if __name__ == '__main__':
    unittest.main()
