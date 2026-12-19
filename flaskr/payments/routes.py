from datetime import date

from sqlalchemy.exc import SQLAlchemyError
from flask import (
    current_app,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)

from flaskr.auth import validate_csrf_token

from . import payments_bp
from .services import (
    PAGE_SIZE,
    PAYMENT_METHOD_LABELS,
    PAYMENT_METHODS,
    PaymentValidationError,
    get_client_receivables,
    get_payment_options,
    get_receivable_payment_form,
    get_receivable_clients,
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

    rows, total = get_receivable_clients(service, status, search, page)
    page_count = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
    if page > page_count:
        page = page_count
        rows, total = get_receivable_clients(service, status, search, page)
        page_count = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)

    template = (
        'payments/partials/clients_list.html'
        if request.headers.get('HX-Request') == 'true'
        else 'payments/receivables.html'
    )
    return render_template(
        template,
        receivables=rows,
        total=total,
        service=service,
        status=status,
        search=search,
        page=page,
        page_count=page_count,
    )


@payments_bp.get('/clients/<string:client_key>/receivables')
def client_receivables(client_key):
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
    receivables = get_client_receivables(client_key, service)
    return render_template(
        'payments/partials/client_receivables.html',
        client_key=client_key,
        receivables=receivables,
        service=service,
        status=status,
        search=search,
        page=page,
    )


@payments_bp.get('/<int:receivable_correlative>/payment-form')
def payment_form(receivable_correlative):
    receivable = get_receivable_payment_form(receivable_correlative)
    if receivable is None or float(receivable['balance'] or 0) <= 0.01:
        return render_template(
            'payments/partials/payment_form_unavailable.html',
            receivable_correlative=receivable_correlative,
        )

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

    _, _, coins = get_payment_options()
    return render_template(
        'payments/partials/payment_form.html',
        receivable=receivable,
        coins=coins,
        payment_methods=PAYMENT_METHOD_LABELS,
        payment_date=date.today().isoformat(),
        service=service,
        status=status,
        search=search,
        page=page,
    )


@payments_bp.get('/payment-method-details')
def payment_method_details():
    method = request.args.get('payment_method', '')
    if method not in PAYMENT_METHODS:
        return ''

    if method in {'transfer', 'debit_card'}:
        banks, card_types, _ = get_payment_options()
    else:
        banks, card_types = [], []
    return render_template(
        'payments/partials/payment_method_details.html',
        method=method,
        banks=banks,
        card_types=card_types,
    )


@payments_bp.post('/<int:receivable_correlative>/pay')
def pay_receivable(receivable_correlative):
    validate_csrf_token()
    is_htmx = request.headers.get('HX-Request') == 'true'
    service = request.form.get('service', 'internet')
    status = request.form.get('status', 'open')
    search = (request.form.get('q') or '').strip()[:100]
    try:
        result = record_payment(receivable_correlative, request.form)
    except PaymentValidationError as error:
        if is_htmx:
            return render_template(
                'payments/partials/payment_result.html',
                category='warning',
                message=str(error),
            )
        flash(str(error), 'warning')
    except SQLAlchemyError:
        current_app.logger.exception(
            'No se pudo registrar el pago de la cuenta por cobrar %s.',
            receivable_correlative,
        )
        if is_htmx:
            return render_template(
                'payments/partials/payment_result.html',
                category='danger',
                message='No se pudo registrar el pago. No se aplicaron cambios; revisa los datos y vuelve a intentar.',
            )
        flash('No se pudo registrar el pago. No se aplicaron cambios; revisa los datos y vuelve a intentar.', 'danger')
    else:
        flash(
            f'Pago registrado. Recibo {result["document_no"]}: recibido '
            f'{result["amount"]:.2f} {result["coin_code"]} y aplicado '
            f'{result["applied_amount"]:.2f} {result["applied_coin_code"]}.',
            'success',
        )
        if is_htmx:
            response = make_response('', 200)
            response.headers['HX-Refresh'] = 'true'
            return response
    return redirect(
        url_for(
            'payments.receivables',
            service=service if service in {'internet', 'all'} else 'internet',
            status=status if status in {'open', 'paid', 'all'} else 'open',
            q=search or None,
            page=request.form.get('page', 1),
        )
    )
