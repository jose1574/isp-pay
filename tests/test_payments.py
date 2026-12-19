import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

from flaskr import create_app
from flaskr.payments.services import (
    PaymentValidationError,
    _parse_payment_method,
    get_receivable_clients,
    get_client_receivables,
    get_receivable_payment_form,
    record_payment,
)
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError


class PaymentServiceTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app(
            {
                'AUTO_INIT_DB': False,
                'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:',
                'SECRET_KEY': 'test-only-secret-key-0123456789x',
                'TESTING': True,
            }
        )

    def tearDown(self):
        with self.app.app_context():
            from flaskr import db

            db.session.remove()
            db.engine.dispose()

    def test_single_payment_method_and_amount_are_validated(self):
        amounts, total = _parse_payment_method(
            {'payment_method': 'transfer', 'payment_amount': '10.25'}
        )

        self.assertEqual(total, Decimal('10.25'))
        self.assertEqual(amounts['cash'], 0)
        self.assertEqual(amounts['transfer'], Decimal('10.25'))
        with self.assertRaises(PaymentValidationError):
            _parse_payment_method({'payment_method': 'cash', 'payment_amount': '1.001'})
        with self.assertRaises(PaymentValidationError):
            _parse_payment_method({'payment_method': 'cash', 'payment_amount': '-1'})
        with self.assertRaises(PaymentValidationError):
            _parse_payment_method({'payment_method': 'unknown', 'payment_amount': '1'})

    def test_clients_are_grouped_with_total_balance_in_bolivars(self):
        count_result = Mock()
        count_result.scalar_one.return_value = 1
        rows_result = Mock()
        rows_result.mappings.return_value.all.return_value = [{
            'client_key': 'C1',
            'client_name': 'Cliente',
            'open_count': 2,
            'balance_in_bolivars': 9393.2,
            'unconverted_count': 0,
        }]

        with self.app.app_context(), patch(
            'flaskr.payments.services.db.session.execute',
            side_effect=[count_result, rows_result],
        ) as execute:
            clients, total = get_receivable_clients(
                service='all',
                status='open',
                search='cliente',
                page=2,
            )

        self.assertEqual(total, 1)
        self.assertEqual(clients[0]['balance_in_bolivars'], 9393.2)
        self.assertNotIn(
            'l.receivable_correlative IS NOT NULL',
            str(execute.call_args_list[0].args[0]),
        )
        clients_sql = str(execute.call_args_list[0].args[0])
        self.assertIn('convert_value_to_coin', clients_sql)
        self.assertNotIn('FILTER (', clients_sql)
        self.assertIn('END)::numeric, 2)', clients_sql)
        self.assertEqual(execute.call_args_list[1].args[1]['offset'], 25)

    def test_client_receivables_include_original_and_bolivar_balances(self):
        rows_result = Mock()
        rows_result.mappings.return_value.all.return_value = [{
            'correlative': 7,
            'balance': 10.0,
            'balance_in_bolivars': 9393.2,
        }]

        with self.app.app_context(), patch(
            'flaskr.payments.services.db.session.execute',
            return_value=rows_result,
        ) as execute:
            receivables = get_client_receivables('C1', service='all')

        self.assertEqual(receivables[0]['balance_in_bolivars'], 9393.2)
        self.assertIn('convert_value_to_coin', str(execute.call_args.args[0]))
        self.assertEqual(execute.call_args.args[1]['client_key'], 'C1')

    def test_payment_form_loads_only_the_selected_receivable(self):
        result = Mock()
        result.mappings.return_value.first.return_value = {
            'correlative': 7,
            'balance': 10.0,
            'balance_in_bolivars': 9393.2,
        }

        with self.app.app_context(), patch(
            'flaskr.payments.services.db.session.execute',
            return_value=result,
        ) as execute:
            receivable = get_receivable_payment_form(7)

        self.assertEqual(receivable['correlative'], 7)
        self.assertEqual(receivable['balance_in_bolivars'], 9393.2)
        self.assertIn('r.correlative = :correlative', str(execute.call_args.args[0]))
        self.assertEqual(execute.call_args.args[1]['correlative'], 7)

    def test_payment_records_all_ledger_steps_and_commits(self):
        invoice = {
            'correlative': 7,
            'client_code': 'C1',
            'client_name': 'Cliente de prueba',
            'client_id': 'C1',
            'client_address': '',
            'client_phone': '',
            'coin_code': '01',
            'factor_type': 0,
            'sales_aliquot': 1.0,
            'coin_status': '01',
            'document_no': 'INV-7',
            'total': 10.0,
            'payment_applied': 0.0,
            'balance': 10.0,
        }
        lock_result = Mock()
        lock_result.mappings.return_value.first.return_value = invoice
        payment_result = Mock()
        payment_result.scalar_one.return_value = 20
        way_result = Mock()
        way_result.scalar_one.return_value = 30
        coin_result = Mock()
        coin_result.mappings.return_value.all.return_value = [
            {'code': '01', 'factor_type': 0, 'sales_aliquot': 1.0, 'status': '01'}
        ]
        local_amounts_result = Mock()
        local_amounts_result.mappings.return_value.one.return_value = {
            'cash': 0.0,
            'checks': 0.0,
            'deposit': 0.0,
            'transfer': 10.0,
            'credit_card': 0.0,
            'debit_card': 0.0,
            'petty_cash': 0.0,
            'bio_payment': 0.0,
            'movil_payment': 0.0,
        }
        receipt_result = Mock()
        receipt_result.scalar_one.return_value = 'PAY-20'
        execute_results = [
            lock_result,
            coin_result,
            payment_result,
            Mock(),
            way_result,
            Mock(),
            Mock(),
            local_amounts_result,
            Mock(),
            Mock(),
            receipt_result,
        ]

        with self.app.app_context(), \
                patch('flaskr.payments.services.db.session.execute', side_effect=execute_results) as execute, \
                patch('flaskr.payments.services.db.session.commit') as commit, \
                patch('flaskr.payments.services.db.session.rollback') as rollback:
            result = record_payment(
                7,
                {
                    'payment_date': '2026-02-03',
                    'payment_coin_code': '01',
                    'payment_method': 'transfer',
                    'payment_amount': '10.00',
                    'transfer_reference': 'REF-1',
                },
            )

        self.assertEqual(result['document_no'], 'PAY-20')
        self.assertEqual(result['amount'], 10)
        self.assertEqual(result['applied_amount'], 10)
        commit.assert_called_once()
        rollback.assert_not_called()
        way_to_pay_params = execute.call_args_list[4].args[1]
        self.assertEqual(way_to_pay_params['cash'], 0.0)
        self.assertEqual(way_to_pay_params['transfer'], 10.0)
        self.assertEqual(way_to_pay_params['coin_code'], '01')
        self.assertEqual(execute.call_args_list[4].args[1]['type_operation'], 'IN')
        self.assertEqual(execute.call_args_list[8].args[1]['type_operation'], 'TRANSFER')
        self.assertEqual(execute.call_args_list[8].args[1]['reference_number'], 'REF-1')
        self.assertEqual(execute.call_args_list[2].args[1]['emission_date'].isoformat(), '2026-02-03')
        self.assertEqual(execute.call_args_list[2].args[1]['expiration_date'].isoformat(), '2026-02-03')
        self.assertEqual(
            execute.call_args_list[3].args[1],
            {
                'main_correlative': 20,
                'related_correlative': 7,
                'balance_applied': 10.0,
                'retention_tax': 0.0,
                'retention_islr': 0.0,
                'retention_municipal': 0.0,
                'module_related': 'RECEIVABLE',
                'credit_note': 0.0,
                'percent_discount': 0.0,
                'discount': 0.0,
            },
        )
        self.assertEqual(execute.call_args_list[8].args[1]['emission_date'].isoformat(), '2026-02-03')

    def test_receivables_page_renders_for_an_authenticated_operator(self):
        from flaskr import db

        with self.app.app_context():
            db.session.execute(text("ATTACH DATABASE ':memory:' AS genius"))
            db.session.execute(
                text(
                    """
                    CREATE TABLE genius.app_users (
                        user_id INTEGER PRIMARY KEY,
                        username VARCHAR(64) NOT NULL,
                        display_name VARCHAR(120) NOT NULL,
                        is_admin BOOLEAN NOT NULL DEFAULT FALSE,
                        is_active BOOLEAN NOT NULL DEFAULT TRUE,
                        session_version INTEGER NOT NULL DEFAULT 1
                    )
                    """
                )
            )
            db.session.execute(
                text(
                    """
                    INSERT INTO genius.app_users (
                        user_id, username, display_name, is_admin, is_active, session_version
                    ) VALUES (1, 'operator', 'Operador de prueba', FALSE, TRUE, 1)
                    """
                )
            )
            db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as session:
            session['user_id'] = 1
            session['session_version'] = 1

        client_summary = {
            'client_key': 'C1',
            'client_code': 'C1',
            'client_name': 'Cliente de prueba',
            'open_count': 2,
            'receivable_count': 2,
            'balance_in_bolivars': 9393.2,
            'unconverted_count': 0,
        }
        with patch(
            'flaskr.payments.routes.get_receivable_clients',
            return_value=([client_summary], 1),
        ):
            response = client.get('/payments/')
            fragment = client.get(
                '/payments/?service=all&status=all',
                headers={'HX-Request': 'true'},
            )

        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertEqual(fragment.status_code, 200)
        self.assertNotIn('<!doctype html>', fragment.get_data(as_text=True).lower())
        self.assertIn('Pago de Servicios', page)
        self.assertIn('Cliente de prueba', page)
        self.assertIn('9393.20 Bs', page)
        self.assertIn('id="receivablesFilterForm"', page)
        self.assertIn('hx-trigger="change from:select, submit"', page)
        self.assertIn('hx-target="#receivablesResults"', page)
        self.assertIn('hx-target="#clientDetails1"', page)
        self.assertIn('id="clientDetails1"', page)
        self.assertIn('id="paymentModal"', page)
        self.assertIn('id="paymentModalContent"', page)
        missing_csrf = client.post('/payments/7/pay', data={'payment_amount': '10.00'})
        self.assertEqual(missing_csrf.status_code, 400)

        client_receivables = [{
            'correlative': 7,
            'document_no': 'INV-7',
            'client_code': 'C1',
            'client_name': 'Cliente de prueba',
            'coin_code': '01',
            'coin_description': 'Bolívar',
            'coin_symbol': 'BsS',
            'balance': 10.0,
            'balance_in_bolivars': 10.0,
            'expiration_date': '2026-01-10',
        }, {
            'correlative': 8,
            'document_no': 'INV-8',
            'client_code': 'C1',
            'client_name': 'Cliente de prueba',
            'coin_code': '01',
            'coin_description': 'Bolívar',
            'coin_symbol': 'BsS',
            'balance': 5.0,
            'balance_in_bolivars': 5.0,
            'expiration_date': '2026-02-10',
        }]
        payment_receivable = {
            **client_receivables[0],
            'client_id': 'C1',
            'client_address': '',
            'client_phone': '',
        }
        coins = [{
            'code': '01',
            'description': 'Bolívar',
            'symbol': 'BsS',
            'factor_type': 0,
            'sales_aliquot': 1.0,
        }]
        with patch(
            'flaskr.payments.routes.get_client_receivables',
            return_value=client_receivables,
        ), patch(
            'flaskr.payments.routes.get_receivable_payment_form',
            return_value=payment_receivable,
        ), patch(
            'flaskr.payments.routes.get_payment_options',
            return_value=(
                [{'code': 'B1', 'description': 'Banco de prueba'}],
                [{'code': 'DB', 'description': 'Débito'}],
                coins,
            ),
        ):
            client_detail = client.get(
                '/payments/clients/C1/receivables?service=all&status=all&q=cliente&page=2',
                headers={'HX-Request': 'true'},
            )
            payment_form = client.get(
                '/payments/7/payment-form?service=all&status=all&q=cliente&page=2',
                headers={'HX-Request': 'true'},
            )
            transfer_details = client.get(
                '/payments/payment-method-details?payment_method=transfer',
                headers={'HX-Request': 'true'},
            )

        client_detail_html = client_detail.get_data(as_text=True)
        self.assertEqual(client_detail.status_code, 200)
        self.assertIn('data-bs-target="#paymentModal"', client_detail_html)
        self.assertIn('hx-target="#paymentModalContent"', client_detail_html)
        self.assertNotIn('allocation_', client_detail_html)
        payment_form_html = payment_form.get_data(as_text=True)
        self.assertEqual(payment_form.status_code, 200)
        self.assertIn('name="payment_method"', payment_form_html)
        self.assertIn('name="payment_amount"', payment_form_html)
        self.assertIn('name="payment_coin_code"', payment_form_html)
        self.assertIn('hx-post="/payments/7/pay"', payment_form_html)
        self.assertIn('Saldo CxC', payment_form_html)
        self.assertIn('name="payment_date"', payment_form_html)
        self.assertIn('value="2"', payment_form_html)
        self.assertIn('name="transfer_reference"', transfer_details.get_data(as_text=True))
        self.assertIn('name="transfer_bank"', transfer_details.get_data(as_text=True))

        with patch('flaskr.payments.routes.validate_csrf_token'), patch(
            'flaskr.payments.routes.record_payment',
            return_value={
                'document_no': 'PAY-8',
                'amount': Decimal('5.00'),
                'coin_code': '01',
                'applied_amount': Decimal('5.00'),
                'applied_coin_code': '01',
            },
        ):
            payment_response = client.post(
                '/payments/7/pay',
                data={'payment_date': '2026-02-03'},
                headers={'HX-Request': 'true'},
            )
        self.assertEqual(payment_response.headers.get('HX-Refresh'), 'true')

        with patch('flaskr.payments.routes.validate_csrf_token'), patch(
            'flaskr.payments.routes.record_payment',
            side_effect=PaymentValidationError('Monto inválido.'),
        ):
            error_response = client.post(
                '/payments/7/pay',
                data={'payment_date': '2026-02-03'},
                headers={'HX-Request': 'true'},
            )
        self.assertIn('Monto inválido.', error_response.get_data(as_text=True))

    def test_invalid_payment_date_is_rejected_before_database_changes(self):
        with self.app.app_context(), \
                patch('flaskr.payments.services.db.session.execute') as execute, \
                patch('flaskr.payments.services.db.session.rollback') as rollback:
            with self.assertRaises(PaymentValidationError):
                record_payment(
                    7,
                    {
                        'payment_date': '2026-02-30',
                        'payment_coin_code': '01',
                        'payment_method': 'cash',
                        'payment_amount': '10.00',
                    },
                )

        execute.assert_not_called()
        rollback.assert_called_once()

    def test_overpayment_rolls_back_before_creating_payment_documents(self):
        invoice = {
            'correlative': 7,
            'client_code': 'C1',
            'client_name': 'Cliente de prueba',
            'client_id': 'C1',
            'client_address': '',
            'client_phone': '',
            'coin_code': '01',
            'factor_type': 0,
            'sales_aliquot': 1.0,
            'coin_status': '01',
            'document_no': 'INV-7',
            'total': 2.0,
            'payment_applied': 0.0,
            'balance': 2.0,
        }
        lock_result = Mock()
        lock_result.mappings.return_value.first.return_value = invoice
        coin_result = Mock()
        coin_result.mappings.return_value.all.return_value = [
            {'code': '01', 'factor_type': 0, 'sales_aliquot': 1.0, 'status': '01'}
        ]

        with self.app.app_context(), \
                patch(
                    'flaskr.payments.services.db.session.execute',
                    side_effect=[lock_result, coin_result],
                ) as execute, \
                patch('flaskr.payments.services.db.session.commit') as commit, \
                patch('flaskr.payments.services.db.session.rollback') as rollback:
            with self.assertRaises(PaymentValidationError):
                record_payment(7, {
                    'payment_date': '2026-02-03',
                    'payment_coin_code': '01',
                    'payment_method': 'cash',
                    'payment_amount': '2.01',
                })

        self.assertEqual(execute.call_count, 2)
        commit.assert_not_called()
        rollback.assert_called_once()

    def test_database_failure_during_payment_rolls_back_the_whole_transaction(self):
        invoice = {
            'correlative': 7,
            'client_code': 'C1',
            'client_name': 'Cliente de prueba',
            'client_id': 'C1',
            'client_address': '',
            'client_phone': '',
            'coin_code': '01',
            'factor_type': 0,
            'sales_aliquot': 1.0,
            'coin_status': '01',
            'document_no': 'INV-7',
            'total': 10.0,
            'payment_applied': 0.0,
            'balance': 10.0,
        }
        lock_result = Mock()
        lock_result.mappings.return_value.first.return_value = invoice
        coin_result = Mock()
        coin_result.mappings.return_value.all.return_value = [
            {'code': '01', 'factor_type': 0, 'sales_aliquot': 1.0, 'status': '01'}
        ]
        payment_result = Mock()
        payment_result.scalar_one.return_value = 20

        with self.app.app_context(), \
                patch(
                    'flaskr.payments.services.db.session.execute',
                    side_effect=[
                        lock_result,
                        coin_result,
                        payment_result,
                        Mock(),
                        SQLAlchemyError('procedure failed'),
                    ],
                ) as execute, \
                patch('flaskr.payments.services.db.session.commit') as commit, \
                patch('flaskr.payments.services.db.session.rollback') as rollback:
            with self.assertRaises(SQLAlchemyError):
                record_payment(7, {
                    'payment_date': '2026-02-03',
                    'payment_coin_code': '01',
                    'payment_method': 'cash',
                    'payment_amount': '10.00',
                })

        self.assertEqual(execute.call_count, 5)
        commit.assert_not_called()
        rollback.assert_called_once()

    def test_inactive_currency_conversion_is_rejected_before_writing(self):
        invoice = {
            'correlative': 7,
            'client_code': 'C1',
            'client_name': 'Cliente de prueba',
            'client_id': 'C1',
            'client_address': '',
            'client_phone': '',
            'coin_code': '01',
            'factor_type': 0,
            'sales_aliquot': 1.0,
            'coin_status': '01',
            'document_no': 'INV-7',
            'total': 1000.0,
            'payment_applied': 0.0,
            'balance': 1000.0,
        }
        lock_result = Mock()
        lock_result.mappings.return_value.first.return_value = invoice
        coin_result = Mock()
        coin_result.mappings.return_value.all.return_value = [
            {'code': '02', 'factor_type': 1, 'sales_aliquot': 939.32, 'status': '00'},
            {'code': '01', 'factor_type': 0, 'sales_aliquot': 1.0, 'status': '01'},
        ]

        with self.app.app_context(), \
                patch(
                    'flaskr.payments.services.db.session.execute',
                    side_effect=[lock_result, coin_result],
                ) as execute, \
                patch('flaskr.payments.services.db.session.commit') as commit, \
                patch('flaskr.payments.services.db.session.rollback') as rollback:
            with self.assertRaises(PaymentValidationError):
                record_payment(7, {
                    'payment_date': '2026-02-03',
                    'payment_coin_code': '02',
                    'payment_method': 'cash',
                    'payment_amount': '1.00',
                })

        self.assertEqual(execute.call_count, 2)
        commit.assert_not_called()
        rollback.assert_called_once()

    def test_foreign_currency_payment_uses_coin_rate_and_records_applied_amount(self):
        invoice = {
            'correlative': 7,
            'client_code': 'C1',
            'client_name': 'Cliente de prueba',
            'client_id': 'C1',
            'client_address': '',
            'client_phone': '',
            'coin_code': '01',
            'factor_type': 0,
            'sales_aliquot': 1.0,
            'coin_status': '01',
            'document_no': 'INV-7',
            'total': 1000.0,
            'payment_applied': 0.0,
            'balance': 1000.0,
        }
        lock_result = Mock()
        lock_result.mappings.return_value.first.return_value = invoice
        coin_result = Mock()
        coin_result.mappings.return_value.all.return_value = [
            {'code': '02', 'factor_type': 1, 'sales_aliquot': 939.32, 'status': '01'},
            {'code': '01', 'factor_type': 0, 'sales_aliquot': 1.0, 'status': '01'},
        ]
        conversion_result = Mock()
        conversion_result.scalar_one.return_value = 939.32
        payment_result = Mock()
        payment_result.scalar_one.return_value = 20
        way_result = Mock()
        way_result.scalar_one.return_value = 30
        local_amounts_result = Mock()
        local_amounts_result.mappings.return_value.one.return_value = {
            'cash': 939.32,
            'checks': 0.0,
            'deposit': 0.0,
            'transfer': 0.0,
            'credit_card': 0.0,
            'debit_card': 0.0,
            'petty_cash': 0.0,
            'bio_payment': 0.0,
            'movil_payment': 0.0,
        }
        receipt_result = Mock()
        receipt_result.scalar_one.return_value = 'PAY-20'
        execute_results = [
            lock_result,
            coin_result,
            conversion_result,
            payment_result,
            Mock(),
            way_result,
            Mock(),
            Mock(),
            Mock(),
            local_amounts_result,
            Mock(),
            Mock(),
            receipt_result,
        ]

        with self.app.app_context(), \
                patch(
                    'flaskr.payments.services.db.session.execute',
                    side_effect=execute_results,
                ) as execute, \
                patch('flaskr.payments.services.db.session.commit') as commit, \
                patch('flaskr.payments.services.db.session.rollback') as rollback:
            result = record_payment(
                7,
                {
                    'payment_date': '2026-02-03',
                    'payment_coin_code': '02',
                    'payment_method': 'cash',
                    'payment_amount': '1.00',
                },
            )

        self.assertEqual(result['amount'], 1)
        self.assertEqual(result['coin_code'], '02')
        self.assertEqual(result['applied_amount'], Decimal('939.32'))
        self.assertEqual(result['applied_coin_code'], '01')
        conversion_sql = str(execute.call_args_list[2].args[0])
        self.assertIn('convert_value_to_coin', conversion_sql)
        self.assertEqual(execute.call_args_list[3].args[1]['total'], 939.32)
        way_to_pay_params = execute.call_args_list[5].args[1]
        self.assertEqual(way_to_pay_params['total_operation'], 1.0)
        self.assertEqual(way_to_pay_params['coin_code'], '02')
        self.assertEqual(execute.call_args_list[6].args[1]['way_pay_aliquot'], 939.32)
        detail_params = execute.call_args_list[10].args[1]
        self.assertEqual(detail_params['coin_code'], '02')
        self.assertEqual(detail_params['amount'], 1.0)
        self.assertEqual(detail_params['amount_local'], 939.32)
        commit.assert_called_once()
        rollback.assert_not_called()

    def test_converted_payment_is_applied_in_the_receivable_currency(self):
        invoice = {
            'correlative': 7,
            'client_code': 'C1',
            'client_name': 'Cliente de prueba',
            'client_id': 'C1',
            'client_address': '',
            'client_phone': '',
            'coin_code': '02',
            'factor_type': 1,
            'sales_aliquot': 939.32,
            'coin_status': '01',
            'document_no': 'INV-7',
            'total': 25.0,
            'payment_applied': 0.0,
            'balance': 25.0,
        }
        lock_result = Mock()
        lock_result.mappings.return_value.first.return_value = invoice
        coin_result = Mock()
        coin_result.mappings.return_value.all.return_value = [
            {'code': '01', 'factor_type': 0, 'sales_aliquot': 1.0, 'status': '01'},
            {'code': '02', 'factor_type': 1, 'sales_aliquot': 939.32, 'status': '01'},
        ]
        conversion_result = Mock()
        conversion_result.scalar_one.return_value = 25
        payment_result = Mock()
        payment_result.scalar_one.return_value = 20
        way_result = Mock()
        way_result.scalar_one.return_value = 30
        local_amounts_result = Mock()
        local_amounts_result.mappings.return_value.one.return_value = {
            'cash': 23483.0,
            'checks': 0.0,
            'deposit': 0.0,
            'transfer': 0.0,
            'credit_card': 0.0,
            'debit_card': 0.0,
            'petty_cash': 0.0,
            'bio_payment': 0.0,
            'movil_payment': 0.0,
        }
        receipt_result = Mock()
        receipt_result.scalar_one.return_value = 'PAY-20'
        execute_results = [
            lock_result,
            coin_result,
            conversion_result,
            payment_result,
            Mock(),
            way_result,
            Mock(),
            Mock(),
            Mock(),
            local_amounts_result,
            Mock(),
            Mock(),
            receipt_result,
        ]

        with self.app.app_context(), \
                patch(
                    'flaskr.payments.services.db.session.execute',
                    side_effect=execute_results,
                ) as execute, \
                patch('flaskr.payments.services.db.session.commit') as commit, \
                patch('flaskr.payments.services.db.session.rollback') as rollback:
            result = record_payment(
                7,
                {
                    'payment_date': '2026-02-03',
                    'payment_coin_code': '01',
                    'payment_method': 'cash',
                    'payment_amount': '23483.00',
                },
            )

        self.assertEqual(result['applied_amount'], Decimal('25.00'))
        self.assertEqual(result['applied_coin_code'], '02')
        self.assertEqual(execute.call_args_list[3].args[1]['total'], 25.0)
        self.assertEqual(execute.call_args_list[3].args[1]['coin_code'], '02')
        self.assertEqual(execute.call_args_list[4].args[1]['balance_applied'], 25.0)
        commit.assert_called_once()
        rollback.assert_not_called()


if __name__ == '__main__':
    unittest.main()
