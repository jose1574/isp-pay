from datetime import date

from sqlalchemy.exc import SQLAlchemyError
from flask import current_app, flash, redirect, render_template, request, url_for

from flaskr.auth import validate_csrf_token

from . import payments_bp
from .services import (
    PAGE_SIZE,
    PAYMENT_METHOD_LABELS,
    PaymentValidationError,
    get_payment_options,
    get_receivables,
    record_payment,
)


@payments_bp.get('/')
def receivables():
    service = request.args.get('service', 'internet')
    if service not in {'internet', 'all'}:
        service = 'internet'
    status = request.args.get('status', 'open')
    if status not in {'open', 'paid', 'all'}:
        status = 'open'
    search = (request.args.get('q') or '').strip()[:100]
    try:
        page = min(max(int(request.args.get('page', '1')), 1), 100000)
    except ValueError:
        page = 1

    rows, total = get_receivables(service, status, search, page)
    banks, card_types, coins = get_payment_options()
    page_count = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
    if page > page_count:
        page = page_count
        rows, total = get_receivables(service, status, search, page)
        page_count = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)

    return render_template(
        'payments/receivables.html',
        receivables=rows,
        banks=banks,
        card_types=card_types,
        coins=coins,
        payment_methods=PAYMENT_METHOD_LABELS,
        total=total,
        service=service,
        status=status,
        search=search,
        payment_date=date.today().isoformat(),
        page=page,
        page_count=page_count,
    )


@payments_bp.post('/<int:receivable_correlative>/pay')
def pay_receivable(receivable_correlative):
    validate_csrf_token()
    service = request.form.get('service', 'internet')
    status = request.form.get('status', 'open')
    search = (request.form.get('q') or '').strip()[:100]
    try:
        result = record_payment(receivable_correlative, request.form)
    except PaymentValidationError as error:
        flash(str(error), 'warning')
    except SQLAlchemyError:
        current_app.logger.exception(
            'No se pudo registrar el pago de la cuenta por cobrar %s.',
            receivable_correlative,
        )
        flash('No se pudo registrar el pago. No se aplicaron cambios; revisa los datos y vuelve a intentar.', 'danger')
    else:
        flash(
            f'Pago registrado. Recibo {result["document_no"]}: recibido '
            f'{result["amount"]:.2f} {result["coin_code"]} y aplicado '
            f'{result["applied_amount"]:.2f} {result["applied_coin_code"]}.',
            'success',
        )
    return redirect(
        url_for(
            'payments.receivables',
            service=service if service in {'internet', 'all'} else 'internet',
            status=status if status in {'open', 'paid', 'all'} else 'open',
            q=search or None,
            page=request.form.get('page', 1),
        )
    )
