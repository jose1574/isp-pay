import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import Mock, patch

from flaskr import create_app
from flaskr.payments.services import (
    PaymentValidationError,
    _parse_payment_methods,
    get_receivables,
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

    def test_payment_methods_can_be_combined_and_amounts_are_validated(self):
        amounts, total = _parse_payment_methods(
            {'cash': '10.25', 'transfer': '2.75'}
        )

        self.assertEqual(total, 13)
        self.assertEqual(amounts['cash'], 10.25)
        self.assertEqual(amounts['transfer'], 2.75)
        with self.assertRaises(PaymentValidationError):
            _parse_payment_methods({'cash': '1.001'})
        with self.assertRaises(PaymentValidationError):
            _parse_payment_methods({'cash': '-1'})

    def test_internet_filter_lists_only_open_linked_receivables(self):
        count_result = Mock()
        count_result.scalar_one.return_value = 1
        rows_result = Mock()
        rows_result.mappings.return_value.all.return_value = [{'correlative': 7}]

        with self.app.app_context(), patch(
            'flaskr.payments.services.db.session.execute',
            side_effect=[count_result, rows_result],
        ) as execute:
            rows, total = get_receivables(
                service='internet',
                status='open',
                search='cliente',
                page=2,
            )

        self.assertEqual(rows, [{'correlative': 7}])
        self.assertEqual(total, 1)
        count_sql = str(execute.call_args_list[0].args[0])
        self.assertIn('l.receivable_correlative IS NOT NULL', count_sql)
        self.assertIn('> 0.01', count_sql)
        self.assertEqual(execute.call_args_list[0].args[1]['search'], '%cliente%')
        self.assertEqual(execute.call_args_list[1].args[1]['offset'], 25)

    def test_payment_records_all_ledger_steps_and_commits(self):
        invoice = {
            'correlative': 7,
            'client_code': 'C1',
            'client_name': 'Cliente de prueba',
            'client_id': 'C1',
            'client_address': '',
            'client_phone': '',
            'coin_code': '01',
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
            'cash': 6.0,
            'checks': 0.0,
            'deposit': 0.0,
            'transfer': 4.0,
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
                    'cash': '6.00',
                    'transfer': '4.00',
                    'transfer_reference': 'REF-1',
                },
            )

        self.assertEqual(result['document_no'], 'PAY-20')
        self.assertEqual(result['amount'], 10)
        self.assertEqual(result['applied_amount'], 10)
        commit.assert_called_once()
        rollback.assert_not_called()
        way_to_pay_params = execute.call_args_list[4].args[1]
        self.assertEqual(way_to_pay_params['cash'], 6.0)
        self.assertEqual(way_to_pay_params['transfer'], 4.0)
        self.assertEqual(way_to_pay_params['coin_code'], '01')
        self.assertEqual(execute.call_args_list[8].args[1]['type_operation'], 'CASH')
        self.assertEqual(execute.call_args_list[9].args[1]['reference_number'], 'REF-1')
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

        receivable = {
            'correlative': 7,
            'document_no': 'INV-7',
            'emission_date': '2026-01-01',
            'expiration_date': '2026-01-10',
            'client_code': 'C1',
            'client_name': 'Cliente de prueba',
            'description': 'Suscripción de internet',
            'coin_code': '01',
            'coin_description': 'Bolívar',
            'coin_symbol': 'BsS',
            'coin_factor_type': 0,
            'coin_sales_aliquot': 1.0,
            'total': 10.0,
            'payment_applied': 0.0,
            'balance': 10.0,
            'subscription_correlative': 2,
            'plan_description': 'Plan de prueba',
            'payment_status': 'pending',
        }
        with patch(
            'flaskr.payments.routes.get_receivables',
            return_value=([receivable], 1),
        ), patch(
            'flaskr.payments.routes.get_payment_options',
            return_value=(
                [{'code': 'B1', 'description': 'Banco de prueba'}],
                [{'code': 'DB', 'description': 'Débito'}],
                [{
                    'code': '01',
                    'description': 'Bolívar',
                    'symbol': 'BsS',
                    'factor_type': 0,
                    'sales_aliquot': 1.0,
                }, {
                    'code': '02',
                    'description': 'Dólar',
                    'symbol': '$',
                    'factor_type': 1,
                    'sales_aliquot': 939.32,
                }],
            ),
        ):
            response = client.get('/payments/')

        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn('Pago de Servicios', page)
        self.assertIn('Cliente de prueba', page)
        self.assertIn('Plan de prueba', page)
        self.assertIn('Banco de prueba', page)
        self.assertIn('Débito', page)
        self.assertIn('Moneda en la que recibirás el pago', page)
        self.assertIn('Por defecto se seleccionan Bolívares (01)', page)
        self.assertIn('Bolívar', page)
        self.assertIn('Tasa de venta del dólar', page)
        self.assertIn('id="paymentDollarRate" aria-live="polite"', page)
        self.assertIn('bg-light text-dark', page)
        self.assertIn('data-description="Dólar"', page)
        self.assertIn('paymentMethodSelector', page)
        self.assertIn('name="payment_date"', page)
        self.assertIn(f'value="{date.today().isoformat()}"', page)
        self.assertIn('Fecha de pago', page)
        self.assertIn('Selecciona un medio para agregarlo automáticamente', page)
        self.assertNotIn('id="addPaymentMethod"', page)
        self.assertEqual(page.count('class="form-control payment-amount"'), 1)
        self.assertIn('Registrar pago', page)
        missing_csrf = client.post('/payments/7/pay', data={'cash': '10.00'})
        self.assertEqual(missing_csrf.status_code, 400)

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
                        'cash': '10.00',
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
                    'cash': '2.01',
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
                        SQLAlchemyError('procedure failed'),
                    ],
                ) as execute, \
                patch('flaskr.payments.services.db.session.commit') as commit, \
                patch('flaskr.payments.services.db.session.rollback') as rollback:
            with self.assertRaises(SQLAlchemyError):
                record_payment(7, {
                    'payment_date': '2026-02-03',
                    'payment_coin_code': '01',
                    'cash': '10.00',
                })

        self.assertEqual(execute.call_count, 4)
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
                    'cash': '1.00',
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
                    'cash': '1.00',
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

    def test_converted_payment_matching_displayed_balance_is_accepted(self):
        invoice = {
            'correlative': 7,
            'client_code': 'C1',
            'client_name': 'Cliente de prueba',
            'client_id': 'C1',
            'client_address': '',
            'client_phone': '',
            'coin_code': '02',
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
        conversion_result.scalar_one.return_value = 25.004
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
                    'cash': '23483.00',
                },
            )

        self.assertEqual(result['applied_amount'], Decimal('25.00'))
        self.assertEqual(execute.call_args_list[3].args[1]['total'], 25.0)
        self.assertEqual(execute.call_args_list[4].args[1]['balance_applied'], 25.0)
        commit.assert_called_once()
        rollback.assert_not_called()


if __name__ == '__main__':
    unittest.main()
