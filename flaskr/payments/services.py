from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from sqlalchemy import bindparam, text

from flaskr import db


PAGE_SIZE = 25
CENT = Decimal('0.01')
PAYMENT_METHOD_LABELS = {
    'cash': 'Efectivo',
    'checks': 'Cheque',
    'deposit': 'Depósito',
    'transfer': 'Transferencia',
    'credit_card': 'Tarjeta de crédito',
    'debit_card': 'Tarjeta de débito',
    'petty_cash': 'Caja chica',
    'bio_payment': 'Pago biométrico',
    'movil_payment': 'Pago móvil',
}
PAYMENT_METHODS = tuple(PAYMENT_METHOD_LABELS)
DETAIL_TYPES = {
    'cash': 'CASH',
    'transfer': 'TRANSFER',
    'debit_card': 'DC',
    'movil_payment': 'MP',
    'petty_cash': 'PETTYCASH',
}
BALANCE_SQL = """
    COALESCE(
        r.balance,
        COALESCE(r.total, 0) - COALESCE(r.payment_applied, 0)
    )
"""
CLIENT_KEY_SQL = "COALESCE(NULLIF(r.client_code, ''), NULLIF(r.client_id, ''), r.correlative::text)"


class PaymentValidationError(ValueError):
    pass


def _as_decimal(value, label):
    raw_value = str(value or '').strip()
    if not raw_value:
        return Decimal('0.00')
    try:
        amount = Decimal(raw_value)
    except InvalidOperation as error:
        raise PaymentValidationError(f'El monto de {label} no es válido.') from error
    if not amount.is_finite() or amount < 0:
        raise PaymentValidationError(f'El monto de {label} debe ser positivo.')
    try:
        normalized_amount = amount.quantize(CENT)
    except InvalidOperation as error:
        raise PaymentValidationError(f'El monto de {label} no es válido.') from error
    if amount != normalized_amount:
        raise PaymentValidationError(f'El monto de {label} no puede tener más de dos decimales.')
    return amount


def _parse_payment_method(form):
    method = (form.get('payment_method') or '').strip()
    if method not in PAYMENT_METHODS:
        raise PaymentValidationError('Selecciona un medio de pago válido.')

    amount = _as_decimal(form.get('payment_amount'), PAYMENT_METHOD_LABELS[method].lower())
    if amount <= 0:
        raise PaymentValidationError('Indica un monto mayor que cero.')

    amounts = {payment_method: Decimal('0.00') for payment_method in PAYMENT_METHODS}
    amounts[method] = amount
    total = amount
    return amounts, total


def _parse_payment_date(value):
    raw_value = str(value or '').strip()
    try:
        payment_date = date.fromisoformat(raw_value)
    except ValueError as error:
        raise PaymentValidationError('Indica una fecha de pago válida.') from error
    if payment_date.isoformat() != raw_value:
        raise PaymentValidationError('Indica una fecha de pago válida.')
    return payment_date


def get_receivable_clients(service='internet', status='open', search='', page=1):
    service_condition = (
        'AND l.receivable_correlative IS NOT NULL'
        if service == 'internet'
        else ''
    )
    ctes = f"""
        WITH account_balances AS (
            SELECT
                {CLIENT_KEY_SQL} AS client_key,
                r.client_name,
                r.client_code,
                r.document_no,
                r.description,
                {BALANCE_SQL} AS balance,
                ROUND((CASE
                    WHEN r.coin_code = '01' THEN {BALANCE_SQL}
                    WHEN r.coin_code = '00' THEN NULL
                    ELSE public.convert_value_to_coin(
                        r.coin_code, '01', {BALANCE_SQL}, 'SALES', TRUE
                    )
                END)::numeric, 2) AS balance_in_bolivars
            FROM public.receivable r
            LEFT JOIN genius.subscription_receivable_link l
                ON l.receivable_correlative = r.correlative
            WHERE r.operation_type = 'RECEIVABLE'
              AND COALESCE(r.canceled, FALSE) = FALSE
              {service_condition}
        ),
        client_summaries AS (
            SELECT
                client_key,
                MAX(client_name) AS client_name,
                MAX(client_code) AS client_code,
                COUNT(*) AS receivable_count,
                SUM(CASE WHEN balance > 0.01 THEN 1 ELSE 0 END) AS open_count,
                COALESCE(
                    SUM(
                        CASE
                            WHEN balance > 0.01 THEN balance_in_bolivars
                            ELSE 0
                        END
                    ),
                    0
                ) AS balance_in_bolivars,
                SUM(
                    CASE
                        WHEN balance > 0.01 AND balance_in_bolivars IS NULL THEN 1
                        ELSE 0
                    END
                ) AS unconverted_count,
                BOOL_OR(
                    LOWER(COALESCE(client_name, '')) LIKE :search
                    OR LOWER(COALESCE(client_code, '')) LIKE :search
                    OR LOWER(COALESCE(document_no, '')) LIKE :search
                    OR LOWER(COALESCE(description, '')) LIKE :search
                ) AS matches_search
            FROM account_balances
            GROUP BY client_key
        ),
        filtered_clients AS (
            SELECT *
            FROM client_summaries
            WHERE (:status = 'all'
                   OR (:status = 'open' AND open_count > 0)
                   OR (:status = 'paid' AND open_count = 0))
              AND (:search = '%%' OR matches_search)
        )
        """
    params = {
        'search': f'%{search.lower()}%' if search else '%%',
        'status': status,
    }
    total = db.session.execute(
        text(f'{ctes} SELECT COUNT(*) FROM filtered_clients'),
        params,
    ).scalar_one()
    result = db.session.execute(
        text(
            f"""
        {ctes}
        SELECT filtered_clients.*
        FROM filtered_clients
        ORDER BY client_name, client_key
        LIMIT :limit OFFSET :offset
        """
        ),
        {**params, 'limit': PAGE_SIZE, 'offset': (page - 1) * PAGE_SIZE},
    ).mappings().all()
    return result, total


def get_client_receivables(client_key, service='internet'):
    service_condition = (
        'AND l.receivable_correlative IS NOT NULL'
        if service == 'internet'
        else ''
    )
    return db.session.execute(
        text(
            f"""
            SELECT
                r.correlative,
                r.client_name,
                r.document_no,
                r.emission_date,
                r.expiration_date,
                r.description,
                r.coin_code,
                COALESCE(currency.description, r.coin_code) AS coin_description,
                COALESCE(currency.symbol, r.coin_code) AS coin_symbol,
                COALESCE(r.total, 0) AS total,
                COALESCE(r.payment_applied, 0) AS payment_applied,
                {BALANCE_SQL} AS balance,
                ROUND((CASE
                    WHEN r.coin_code = '01' THEN {BALANCE_SQL}
                    WHEN r.coin_code = '00' THEN NULL
                    ELSE public.convert_value_to_coin(
                        r.coin_code, '01', {BALANCE_SQL}, 'SALES', TRUE
                    )
                END)::numeric, 2) AS balance_in_bolivars,
                {CLIENT_KEY_SQL} AS client_key
            FROM public.receivable r
            LEFT JOIN public.coin currency ON currency.code = r.coin_code
            LEFT JOIN genius.subscription_receivable_link l
                ON l.receivable_correlative = r.correlative
            WHERE r.operation_type = 'RECEIVABLE'
              AND COALESCE(r.canceled, FALSE) = FALSE
              AND {CLIENT_KEY_SQL} = :client_key
              {service_condition}
            ORDER BY r.emission_date, r.correlative
            """
        ),
        {'client_key': client_key},
    ).mappings().all()


def get_receivable_payment_form(receivable_correlative):
    return db.session.execute(
        text(
            f"""
            SELECT
                r.correlative,
                r.client_code,
                r.client_name,
                r.document_no,
                r.coin_code,
                COALESCE(currency.description, r.coin_code) AS coin_description,
                COALESCE(currency.symbol, r.coin_code) AS coin_symbol,
                {BALANCE_SQL} AS balance,
                ROUND((CASE
                    WHEN r.coin_code = '01' THEN {BALANCE_SQL}
                    WHEN r.coin_code = '00' THEN NULL
                    ELSE public.convert_value_to_coin(
                        r.coin_code, '01', {BALANCE_SQL}, 'SALES', TRUE
                    )
                END)::numeric, 2) AS balance_in_bolivars
            FROM public.receivable r
            LEFT JOIN public.coin currency ON currency.code = r.coin_code
            WHERE r.correlative = :correlative
              AND r.operation_type = 'RECEIVABLE'
              AND COALESCE(r.canceled, FALSE) = FALSE
            """
        ),
        {'correlative': receivable_correlative},
    ).mappings().first()


def get_payment_options():
    banks = db.session.execute(
        text(
            """
            SELECT code, COALESCE(description, code) AS description
            FROM public.banks
            ORDER BY description, code
            """
        )
    ).mappings().all()
    card_types = db.session.execute(
        text(
            """
            SELECT code, COALESCE(description, code) AS description
            FROM public.card_types
            ORDER BY description, code
            """
        )
    ).mappings().all()
    coins = db.session.execute(
        text(
            """
            SELECT code, description, symbol, sales_aliquot, factor_type
            FROM public.coin
            WHERE status = '01' AND code <> '00'
            ORDER BY code
            """
        )
    ).mappings().all()
    return banks, card_types, coins


def record_payment(receivable_correlative, form):
    try:
        payment_date = _parse_payment_date(form.get('payment_date'))
        amounts, payment_total = _parse_payment_method(form)
        payment_coin_code = (form.get('payment_coin_code') or '').strip()
        if not payment_coin_code:
            raise PaymentValidationError('Selecciona la moneda en la que recibirás el pago.')
        if payment_coin_code == '00':
            raise PaymentValidationError('Selecciona una moneda válida para el pago.')
        bank_code = (form.get('transfer_bank') or '').strip()
        card_type_code = (form.get('debit_card_type') or '').strip()
        if amounts['transfer'] and bank_code:
            _validate_catalog_code('banks', bank_code, 'El banco seleccionado')
        if amounts['debit_card'] and card_type_code:
            _validate_catalog_code('card_types', card_type_code, 'El tipo de tarjeta seleccionado')
        receivable = db.session.execute(
            text(
                f"""
                SELECT
                    r.correlative,
                    r.client_code,
                    r.client_name,
                    r.client_id,
                    r.client_address,
                    r.client_phone,
                    r.coin_code,
                    r.document_no,
                    {BALANCE_SQL} AS balance
                FROM public.receivable r
                WHERE r.correlative = :correlative
                  AND r.operation_type = 'RECEIVABLE'
                  AND COALESCE(r.canceled, FALSE) = FALSE
                FOR UPDATE OF r
                """
            ),
            {'correlative': receivable_correlative},
        ).mappings().first()
        if receivable is None:
            raise PaymentValidationError('La cuenta por cobrar no existe o no está disponible.')
        if not receivable['coin_code']:
            raise PaymentValidationError('La cuenta por cobrar no tiene una moneda configurada.')

        balance = Decimal(str(receivable['balance'] or 0)).quantize(
            CENT,
            rounding=ROUND_HALF_UP,
        )
        if balance <= 0:
            raise PaymentValidationError('La cuenta por cobrar ya no tiene saldo pendiente.')

        coin_rows = db.session.execute(
            text(
                """
                SELECT code, factor_type, sales_aliquot, status
                FROM public.coin
                WHERE code IN :coin_codes
                ORDER BY code
                FOR SHARE
                """
            ).bindparams(bindparam('coin_codes', expanding=True)),
            {
                'coin_codes': sorted({
                    payment_coin_code,
                    receivable['coin_code'],
                    '01',
                }),
            },
        ).mappings().all()
        coins_by_code = {coin['code']: coin for coin in coin_rows}
        payment_coin = coins_by_code.get(payment_coin_code)
        receivable_coin = coins_by_code.get(receivable['coin_code'])
        if payment_coin is None or receivable_coin is None or '01' not in coins_by_code:
            raise PaymentValidationError('No fue posible obtener la tasa de cambio de la moneda.')
        if payment_coin['status'] != '01':
            raise PaymentValidationError('La moneda seleccionada ya no está activa.')
        if (
            payment_coin_code != receivable['coin_code']
            and receivable_coin['status'] != '01'
        ):
            raise PaymentValidationError(
                'La moneda de la cuenta ya no está activa para la conversión.'
            )
        _validate_exchange_coin(payment_coin)
        _validate_exchange_coin(receivable_coin)

        if payment_coin_code == receivable['coin_code']:
            applied_total = payment_total
        else:
            if payment_coin_code == '00' or receivable['coin_code'] == '00':
                raise PaymentValidationError(
                    'La moneda genérica no permite convertir pagos; usa la moneda de la cuenta.'
                )
            converted_amount = db.session.execute(
                text(
                    """
                    SELECT public.convert_value_to_coin(
                        :payment_coin_code, :receivable_coin_code, :amount, 'SALES', TRUE
                    )
                    """
                ),
                {
                    'payment_coin_code': payment_coin_code,
                    'receivable_coin_code': receivable['coin_code'],
                    'amount': float(payment_total),
                },
            ).scalar_one()
            if converted_amount is None:
                raise PaymentValidationError(
                    'No fue posible convertir el pago a la moneda de la cuenta.'
                )
            applied_total = Decimal(str(converted_amount)).quantize(
                CENT,
                rounding=ROUND_HALF_UP,
            )
        if not applied_total.is_finite() or applied_total <= 0:
            raise PaymentValidationError('El monto convertido no es válido para aplicar a la cuenta.')
        if applied_total > balance:
            raise PaymentValidationError(
                f'El pago equivale a {applied_total:.2f} {receivable["coin_code"]} y supera '
                f'el saldo pendiente de {balance:.2f} {receivable["coin_code"]}.'
            )

        payment_correlative = db.session.execute(
            text(
                """
                SELECT public.set_receivable(
                    :correlative, :operation_type, :document_no, :control_no,
                    :emission_date, :client_code, :client_name, :client_id,
                    :client_address, :client_phone, :client_name_fiscal, :credit_days,
                    :expiration_date, :description, :comments, :seller, :user_code,
                    :station, :total_net, :total_tax, :total, :credit, :debit, :balance,
                    :fiscal_impresion, :fiscal_printer_serial, :fiscal_printer_date,
                    :fiscal_printer_document, :fiscal_printer_z, :coin_code,
                    :indexing_factor, :indexing, :indexing_coin,
                    :indexing_correlative_origin, :indexing_module_origin,
                    :total_exempt, :base_igtf, :percent_igtf, :igtf
                )
                """
            ),
            {
                'correlative': 0,
                'operation_type': 'PAYMENT',
                'document_no': '',
                'control_no': '',
                'emission_date': payment_date,
                'client_code': receivable['client_code'],
                'client_name': receivable['client_name'],
                'client_id': receivable['client_id'],
                'client_address': receivable['client_address'],
                'client_phone': receivable['client_phone'],
                'client_name_fiscal': 0,
                'credit_days': 0,
                'expiration_date': payment_date,
                'description': (
                    f'Pago de CxC {receivable["document_no"] or receivable_correlative}'
                ),
                'comments': '',
                'seller': '00',
                'user_code': '00',
                'station': '00',
                'total_net': float(applied_total),
                'total_tax': 0.0,
                'total': float(applied_total),
                'credit': float(applied_total),
                'debit': 0.0,
                'balance': 0.0,
                'fiscal_impresion': False,
                'fiscal_printer_serial': '',
                'fiscal_printer_date': None,
                'fiscal_printer_document': '',
                'fiscal_printer_z': '',
                'coin_code': receivable['coin_code'],
                'indexing_factor': 1.0,
                'indexing': False,
                'indexing_coin': receivable['coin_code'],
                'indexing_correlative_origin': 0,
                'indexing_module_origin': 'RECEIVABLE',
                'total_exempt': 0.0,
                'base_igtf': 0.0,
                'percent_igtf': 0.0,
                'igtf': 0.0,
            },
        ).scalar_one()

        db.session.execute(
            text(
                """
                SELECT public.set_receivable_details(
                    :main_correlative, :related_correlative, :balance_applied,
                    :retention_tax, :retention_islr, :retention_municipal,
                    :module_related, :credit_note, :percent_discount, :discount
                )
                """
            ),
            {
                'main_correlative': payment_correlative,
                'related_correlative': receivable_correlative,
                'balance_applied': float(applied_total),
                'retention_tax': 0.0,
                'retention_islr': 0.0,
                'retention_municipal': 0.0,
                'module_related': 'RECEIVABLE',
                'credit_note': 0.0,
                'percent_discount': 0.0,
                'discount': 0.0,
            },
        )

        way_to_pay_correlative = db.session.execute(
            text(
                """
                SELECT public.set_way_to_pay(
                    :type_operation, :document_no, :correlative_related,
                    :module_related, :total_operation, :cash, :checks, :deposit,
                    :transfer, :credit_card, :debit_card, :total_credit,
                    :generate_advance, :advance_applied, :credit_note_applied,
                    :petty_cash, :correlative_advance_generated, :change,
                    :coin_code, :station, :user_code, :arching_box_correlative,
                    :description, :bio_payment, :movil_payment, :courtesy_payment,
                    :apply_igtf, :payment_applied, :base_igtf, :percent_igtf, :igtf
                )
                """
            ),
            {
                'type_operation': 'IN',
                'document_no': '',
                'correlative_related': payment_correlative,
                'module_related': 'RECEIVABLE',
                'total_operation': float(payment_total),
                'cash': float(amounts['cash']),
                'checks': float(amounts['checks']),
                'deposit': float(amounts['deposit']),
                'transfer': float(amounts['transfer']),
                'credit_card': float(amounts['credit_card']),
                'debit_card': float(amounts['debit_card']),
                'total_credit': float(amounts['credit_card']),
                'generate_advance': 0.0,
                'advance_applied': 0.0,
                'credit_note_applied': 0.0,
                'petty_cash': float(amounts['petty_cash']),
                'correlative_advance_generated': 0,
                'change': 0.0,
                'coin_code': payment_coin_code,
                'station': '00',
                'user_code': '00',
                'arching_box_correlative': 0,
                'description': (
                    f'Pago CxC {receivable["document_no"] or receivable_correlative}'
                ),
                'bio_payment': float(amounts['bio_payment']),
                'movil_payment': float(amounts['movil_payment']),
                'courtesy_payment': 0.0,
                'apply_igtf': False,
                'payment_applied': float(payment_total),
                'base_igtf': 0.0,
                'percent_igtf': 0.0,
                'igtf': 0.0,
            },
        ).scalar_one()

        for coin_code in dict.fromkeys((payment_coin_code, receivable['coin_code'], '01')):
            coin = coins_by_code[coin_code]
            db.session.execute(
                text(
                    """
                    SELECT public.set_way_to_pay_coins(
                        :main_correlative, :coin_code, :factor_type, :way_pay_aliquot
                    )
                    """
                ),
                {
                    'main_correlative': way_to_pay_correlative,
                    'coin_code': coin_code,
                    'factor_type': coin['factor_type'],
                    'way_pay_aliquot': (
                        1.0 if coin['code'] == '01' else float(coin['sales_aliquot'])
                    ),
                },
            )
        db.session.execute(
            text('SELECT public.recalcule_way_to_pay_coins(:main_correlative)'),
            {'main_correlative': way_to_pay_correlative},
        )
        local_amounts = db.session.execute(
            text(
                """
                SELECT cash, checks, deposit, transfer, credit_card, debit_card,
                       petty_cash, bio_payment, movil_payment
                FROM public.way_to_pay_coins
                WHERE main_correlative = :main_correlative AND coin_code = '01'
                """
            ),
            {'main_correlative': way_to_pay_correlative},
        ).mappings().one()

        for method, detail_type in DETAIL_TYPES.items():
            amount = amounts[method]
            if amount <= 0:
                continue
            detail = _payment_detail(form, method)
            db.session.execute(
                text(
                    """
                    SELECT public.set_way_to_pay_details(
                        :main_correlative, :type_operation, :bank_correlative,
                        :reference_number, :amount, :card_type, :reference_key,
                        :titular, :code, :phone, :bank, :emission_date, :cash,
                        :bank_account, :amount_same_bank, :amount_other_bank,
                        :sale_point, :related_correlative, :related_module,
                        :petty_cash, :coin_code, :amount_local, :apply_igtf,
                        :igtf, :base_igtf
                    )
                    """
                ),
                {
                    'main_correlative': way_to_pay_correlative,
                    'type_operation': detail_type,
                    'bank_correlative': 0,
                    'reference_number': detail['reference_number'],
                    'amount': float(amount),
                    'card_type': detail['card_type'],
                    'reference_key': '',
                    'titular': '',
                    'code': '',
                    'phone': detail['phone'],
                    'bank': detail['bank'],
                    'emission_date': payment_date,
                    'cash': float(amount) if method == 'cash' else 0.0,
                    'bank_account': '',
                    'amount_same_bank': 0.0,
                    'amount_other_bank': 0.0,
                    'sale_point': None,
                    'related_correlative': 0,
                    'related_module': '',
                    'petty_cash': float(amount) if method == 'petty_cash' else 0.0,
                    'coin_code': payment_coin_code,
                    'amount_local': float(local_amounts[method]),
                    'apply_igtf': False,
                    'igtf': 0.0,
                    'base_igtf': 0.0,
                },
            )

        db.session.execute(
            text('SELECT public.save_receivable(:correlative)'),
            {'correlative': payment_correlative},
        )
        document_no = db.session.execute(
            text('SELECT document_no FROM public.receivable WHERE correlative = :correlative'),
            {'correlative': payment_correlative},
        ).scalar_one()
        db.session.commit()
        return {
            'correlative': payment_correlative,
            'document_no': document_no,
            'amount': payment_total,
            'coin_code': payment_coin_code,
            'applied_amount': applied_total,
            'applied_coin_code': receivable['coin_code'],
        }
    except Exception:
        db.session.rollback()
        raise


def _payment_detail(form, method):
    fields = {
        'reference_number': (f'{method}_reference', 80),
        'card_type': ('debit_card_type', 30) if method == 'debit_card' else (None, 0),
        'phone': ('movil_payment_phone', 30) if method == 'movil_payment' else (None, 0),
        'bank': (f'{method}_bank', 80) if method == 'transfer' else (None, 0),
    }

    values = {}
    for key, (field_name, max_length) in fields.items():
        value = (form.get(field_name) or '').strip() if field_name else ''
        if len(value) > max_length:
            raise PaymentValidationError('Uno de los datos del medio de pago es demasiado largo.')
        values[key] = value or None

    return {
        **values,
    }


def _validate_catalog_code(table, code, label):
    exists = db.session.execute(
        text(f'SELECT EXISTS (SELECT 1 FROM public.{table} WHERE code = :code)'),
        {'code': code},
    ).scalar_one()
    if not exists:
        raise PaymentValidationError(f'{label} ya no está disponible; vuelve a seleccionar una opción.')


def _validate_exchange_coin(coin):
    if coin['code'] in {'00', '01'}:
        return
    rate = Decimal(str(coin['sales_aliquot'] or 0))
    if not rate.is_finite() or rate <= 0 or coin['factor_type'] not in {1, 2}:
        raise PaymentValidationError(
            f'La moneda {coin["code"]} no tiene una tasa de venta válida configurada.'
        )
