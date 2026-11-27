from django.shortcuts import render, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.db.models import Q, Sum
from django.utils import timezone
from datetime import datetime
from .models import (
    CustomerMaster, SupplierMaster, SalesInvoiceMaster,
    SalesInvoicePaid, ReturnSalesInvoiceMaster, ReturnSalesInvoicePaid,
    SalesReturnCreditAdjustment, InvoiceMaster, InvoicePaid,
    ReturnInvoiceMaster, PurchaseReturnInvoicePaid, Pharmacy_Details,
    SupplierAdvance, CustomerAdvance, AdvanceLedger
)

def get_financial_year_dates(financial_year=None):
    """Get the selected/current financial year boundaries (April 1 to March 31)."""
    if financial_year is None:
        today = datetime.now().date()
        financial_year = today.year if today.month >= 4 else today.year - 1
    financial_year = int(financial_year)
    fy_start = datetime(financial_year, 4, 1).date()
    fy_end = datetime(financial_year + 1, 3, 31).date()
    return fy_start, fy_end


def _sum_before(model, date_field, amount_field, start_date, **filters):
    query = model.objects.filter(**filters, **{f'{date_field}__lt': start_date})
    if amount_field not in {field.name for field in model._meta.concrete_fields}:
        return sum(getattr(record, amount_field) or 0 for record in query)
    return query.aggregate(total=Sum(amount_field))['total'] or 0


def _customer_opening_balance(customer, start_date):
    return_credit_before = sum(
        float(return_invoice.return_sales_invoice_total or 0)
        for return_invoice in ReturnSalesInvoiceMaster.objects.filter(
            return_sales_customerid=customer,
            credit_note_issued=True,
            return_sales_invoice_date__lt=start_date,
        )
    )
    refund_before = sum(
        amount
        for _, _, amount in _customer_refund_rows(
            customer,
            end_date_exclusive=start_date,
        )
    )
    return (
        _sum_before(SalesInvoiceMaster, 'sales_invoice_date', 'sales_invoice_total', start_date, customerid=customer)
        - sum(
            amount for _, _, amount in _customer_cash_payment_rows(
                customer, end_date_exclusive=start_date
            )
        )
        - return_credit_before
        + refund_before
        - _sum_before(AdvanceLedger, 'entry_date', 'amount', start_date, party_type='customer', customer=customer, entry_type='advance_in')
    )


def _customer_cash_payment_rows(
    customer,
    start_date=None,
    end_date=None,
    end_date_exclusive=None,
):
    payments = SalesInvoicePaid.objects.filter(
        sales_ip_invoice_no__customerid=customer
    ).exclude(
        sales_payment_mode__iexact='Customer Advance'
    ).filter(
        customer_advance__isnull=True
    ).select_related(
        'sales_ip_invoice_no'
    ).order_by('sales_payment_date', 'sales_payment_id')
    if start_date:
        payments = payments.filter(sales_payment_date__gte=start_date)
    if end_date:
        payments = payments.filter(sales_payment_date__lte=end_date)
    if end_date_exclusive:
        payments = payments.filter(sales_payment_date__lt=end_date_exclusive)
    payment_rows = list(payments)
    if not payment_rows:
        return []

    invoice_refs = {payment.sales_ip_invoice_no_id for payment in payment_rows}
    adjustment_rows = AdvanceLedger.objects.filter(
        party_type='customer',
        customer=customer,
        entry_type='adjusted',
        invoice_ref__in=[payment.sales_ip_invoice_no.sales_invoice_no for payment in payment_rows],
    ).values('entry_date', 'invoice_ref').annotate(total=Sum('amount'))
    legacy_advance = {
        (row['invoice_ref'], row['entry_date']): float(row['total'] or 0)
        for row in adjustment_rows
    }
    new_advance_rows = SalesInvoicePaid.objects.filter(
        sales_ip_invoice_no_id__in=invoice_refs,
        sales_payment_mode__iexact='Customer Advance',
    ).values('sales_ip_invoice_no__sales_invoice_no', 'sales_payment_date').annotate(
        total=Sum('sales_payment_amount')
    )
    for row in new_advance_rows:
        key = (row['sales_ip_invoice_no__sales_invoice_no'], row['sales_payment_date'])
        legacy_advance[key] = max(
            0,
            legacy_advance.get(key, 0) - float(row['total'] or 0),
        )

    remaining_legacy_advance = dict(legacy_advance)
    result = []
    for payment in payment_rows:
        key = (
            payment.sales_ip_invoice_no.sales_invoice_no,
            payment.sales_payment_date,
        )
        legacy_applied = min(
            float(payment.sales_payment_amount or 0),
            remaining_legacy_advance.get(key, 0),
        )
        remaining_legacy_advance[key] = max(
            0,
            remaining_legacy_advance.get(key, 0) - legacy_applied,
        )
        cash_amount = round(float(payment.sales_payment_amount or 0) - legacy_applied, 2)
        if cash_amount > 0.005:
            result.append((payment, payment.sales_ip_invoice_no, cash_amount))
    return result


def _customer_refund_rows(customer, start_date=None, end_date=None, end_date_exclusive=None):
    refunds = ReturnSalesInvoicePaid.objects.filter(
        return_sales_ip_invoice_no__return_sales_customerid=customer,
    ).select_related('return_sales_ip_invoice_no').order_by(
        'return_sales_payment_date',
        'return_sales_payment_id',
    )
    if start_date:
        refunds = refunds.filter(return_sales_payment_date__date__gte=start_date)
    if end_date:
        refunds = refunds.filter(return_sales_payment_date__date__lte=end_date)
    if end_date_exclusive:
        refunds = refunds.filter(return_sales_payment_date__date__lt=end_date_exclusive)
    refund_rows = list(refunds)
    recorded_by_return = {}
    rows = []
    for refund in refund_rows:
        return_invoice = refund.return_sales_ip_invoice_no
        recorded_by_return[return_invoice.pk] = (
            recorded_by_return.get(return_invoice.pk, 0)
            + float(refund.return_sales_payment_amount or 0)
        )
        rows.append((
            refund.return_sales_payment_date,
            return_invoice,
            float(refund.return_sales_payment_amount or 0),
        ))

    return_invoices = ReturnSalesInvoiceMaster.objects.filter(
        return_sales_customerid=customer,
    )
    if start_date:
        return_invoices = return_invoices.filter(return_sales_invoice_date__gte=start_date)
    if end_date:
        return_invoices = return_invoices.filter(return_sales_invoice_date__lte=end_date)
    if end_date_exclusive:
        return_invoices = return_invoices.filter(return_sales_invoice_date__lt=end_date_exclusive)
    for return_invoice in return_invoices:
        legacy_refund = max(
            0,
            float(return_invoice.return_sales_invoice_paid or 0)
            - recorded_by_return.get(return_invoice.pk, 0),
        )
        if legacy_refund > 0.005:
            rows.append((
                return_invoice.return_sales_invoice_date,
                return_invoice,
                legacy_refund,
            ))
    return rows


def _supplier_refund_rows(
    supplier,
    start_date=None,
    end_date=None,
    end_date_exclusive=None,
):
    if isinstance(start_date, str):
        start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
    if isinstance(end_date, str):
        end_date = datetime.strptime(end_date, '%Y-%m-%d').date()
    if isinstance(end_date_exclusive, str):
        end_date_exclusive = datetime.strptime(
            end_date_exclusive,
            '%Y-%m-%d',
        ).date()

    refunds = list(
        PurchaseReturnInvoicePaid.objects.filter(
            pr_ip_returninvoiceid__returnsupplierid=supplier,
        ).select_related('pr_ip_returninvoiceid').order_by(
            'pr_payment_date',
            'pr_payment_id',
        )
    )
    recorded_by_return = {}
    rows = []
    for refund in refunds:
        return_invoice = refund.pr_ip_returninvoiceid
        recorded_by_return[return_invoice.pk] = (
            recorded_by_return.get(return_invoice.pk, 0)
            + float(refund.pr_payment_amount or 0)
        )
        refund_date = refund.pr_payment_date
        if start_date and refund_date < start_date:
            continue
        if end_date and refund_date > end_date:
            continue
        if end_date_exclusive and refund_date >= end_date_exclusive:
            continue
        rows.append((
            refund_date,
            return_invoice,
            float(refund.pr_payment_amount or 0),
        ))

    return_invoices = ReturnInvoiceMaster.objects.filter(
        returnsupplierid=supplier,
    ).order_by('returninvoice_date')
    for return_invoice in return_invoices:
        legacy_refund = max(
            0,
            float(return_invoice.returninvoice_paid or 0)
            - recorded_by_return.get(return_invoice.pk, 0),
        )
        refund_date = return_invoice.returninvoice_date
        if legacy_refund <= 0.005:
            continue
        if start_date and refund_date < start_date:
            continue
        if end_date and refund_date > end_date:
            continue
        if end_date_exclusive and refund_date >= end_date_exclusive:
            continue
        rows.append((refund_date, return_invoice, legacy_refund))
    return rows


def _supplier_opening_balance(supplier, start_date):
    supplier_payments_before = InvoicePaid.objects.filter(
        ip_invoiceid__supplierid=supplier,
        payment_date__lt=start_date,
    ).exclude(payment_mode__iexact='Supplier Advance').aggregate(
        total=Sum('payment_amount')
    )['total'] or 0
    return (
        _sum_before(InvoiceMaster, 'invoice_date', 'invoice_total', start_date, supplierid=supplier)
        - supplier_payments_before
        - sum(
            float(return_invoice.credit_note_amount or 0)
            for return_invoice in ReturnInvoiceMaster.objects.filter(
                Q(returnsupplierid=supplier)
                & Q(returninvoice_date__lt=start_date)
                & Q(credit_note_issued=True)
            ).prefetch_related('return_payments', 'credit_adjustments')
        )
        - sum(
            amount
            for _, _, amount in _supplier_refund_rows(
                supplier,
                end_date_exclusive=start_date,
            )
        )
        - _sum_before(AdvanceLedger, 'entry_date', 'amount', start_date, party_type='supplier', supplier=supplier, entry_type='advance_in')
    )


def _customer_ledger_transactions(customer, start_date, end_date):
    """Build customer ledger rows from sales, payments, returns, and advances."""
    transactions = []

    sales = SalesInvoiceMaster.objects.filter(customerid=customer).order_by('sales_invoice_date')
    if start_date and end_date:
        sales = sales.filter(sales_invoice_date__range=[start_date, end_date])
    for sale in sales:
        transactions.append({
            'date': sale.sales_invoice_date,
            'type': 'Sales Invoice',
            'reference': sale.sales_invoice_no,
            'debit': sale.sales_invoice_total,
            'credit': 0,
            'invoice_obj': sale,
        })

    for payment, invoice, amount in _customer_cash_payment_rows(
        customer,
        start_date=start_date,
        end_date=end_date,
    ):
        transactions.append({
            'date': payment.sales_payment_date,
            'type': 'Payment',
            'reference': invoice.sales_invoice_no,
            'debit': 0,
            'credit': amount,
            'invoice_obj': invoice,
        })

    returns = ReturnSalesInvoiceMaster.objects.filter(
        return_sales_customerid=customer
    ).filter(credit_note_issued=True).order_by('return_sales_invoice_date')
    if start_date and end_date:
        returns = returns.filter(return_sales_invoice_date__range=[start_date, end_date])
    for return_invoice in returns:
        transactions.append({
            'date': return_invoice.return_sales_invoice_date,
            'type': 'Sales Return Credit Note',
            'reference': return_invoice.return_sales_invoice_no,
            'debit': 0,
            'credit': return_invoice.return_sales_invoice_total,
            'return_obj': return_invoice,
        })

    for refund_date, return_invoice, amount in _customer_refund_rows(
        customer,
        start_date=start_date,
        end_date=end_date,
    ):
        transactions.append({
            'date': refund_date,
            'type': 'Sales Return Refund',
            'reference': return_invoice.return_sales_invoice_no,
            'debit': amount,
            'credit': 0,
            'return_obj': return_invoice,
        })

    advance_entries = AdvanceLedger.objects.filter(
        party_type='customer', customer=customer, entry_type='advance_in'
    ).order_by('entry_date')
    if start_date and end_date:
        advance_entries = advance_entries.filter(entry_date__range=[start_date, end_date])
    for entry in advance_entries:
        transactions.append({
            'date': entry.entry_date,
            'type': 'Advance Received',
            'reference': entry.invoice_ref or '-',
            'debit': 0,
            'credit': entry.amount,
        })

    transactions.sort(key=lambda transaction: transaction['date'])
    return transactions


def _supplier_ledger_transactions(supplier, start_date, end_date):
    """Build supplier ledger rows from purchase, payment, return, and advance records."""
    transactions = []

    purchases = InvoiceMaster.objects.filter(supplierid=supplier).order_by('invoice_date')
    if start_date and end_date:
        purchases = purchases.filter(invoice_date__range=[start_date, end_date])
    for purchase in purchases:
        transactions.append({
            'date': purchase.invoice_date,
            'type': 'Purchase Invoice',
            'reference': purchase.invoice_no,
            'debit': 0,
            'credit': purchase.invoice_total,
            'invoice_obj': purchase,
        })

    payments = InvoicePaid.objects.filter(
        ip_invoiceid__supplierid=supplier
    ).exclude(payment_mode__iexact='Supplier Advance').order_by('payment_date')
    if start_date and end_date:
        payments = payments.filter(payment_date__range=[start_date, end_date])
    for payment in payments:
        transactions.append({
            'date': payment.payment_date,
            'type': 'Payment',
            'reference': payment.ip_invoiceid.invoice_no,
            'debit': payment.payment_amount,
            'credit': 0,
            'invoice_obj': payment.ip_invoiceid,
        })

    returns = ReturnInvoiceMaster.objects.filter(
        Q(returnsupplierid=supplier)
        & Q(credit_note_issued=True)
    ).select_related('returnsupplierid').prefetch_related(
        'return_payments', 'credit_adjustments'
    ).order_by('returninvoice_date')
    if start_date and end_date:
        returns = returns.filter(returninvoice_date__range=[start_date, end_date])
    for return_invoice in returns:
        credit_note_amount = float(return_invoice.credit_note_amount or 0)
        if credit_note_amount <= 0.005:
            continue
        transactions.append({
            'date': return_invoice.returninvoice_date,
            'type': 'Purchase Return Debit Note',
            'reference': return_invoice.returninvoiceid,
            'debit': credit_note_amount,
            'credit': 0,
            'return_obj': return_invoice,
        })

    for refund_date, return_invoice, amount in _supplier_refund_rows(
        supplier,
        start_date=start_date,
        end_date=end_date,
    ):
        transactions.append({
            'date': refund_date,
            'type': 'Purchase Return Refund',
            'reference': return_invoice.returninvoiceid,
            'debit': amount,
            'credit': 0,
            'return_obj': return_invoice,
        })

    advance_adjustments = AdvanceLedger.objects.filter(
        party_type='supplier',
        supplier=supplier,
        entry_type='adjusted',
    ).order_by('entry_date')
    if start_date and end_date:
        advance_adjustments = advance_adjustments.filter(
            entry_date__range=[start_date, end_date]
        )
    for entry in advance_adjustments:
        transactions.append({
            'date': entry.entry_date,
            'type': 'Advance Applied',
            'reference': entry.invoice_ref or '-',
            'debit': 0,
            'credit': 0,
        })

    advance_entries = AdvanceLedger.objects.filter(
        party_type='supplier', supplier=supplier, entry_type='advance_in'
    ).order_by('entry_date')
    if start_date and end_date:
        advance_entries = advance_entries.filter(entry_date__range=[start_date, end_date])
    for entry in advance_entries:
        transactions.append({
            'date': entry.entry_date,
            'type': 'Advance In',
            'reference': entry.invoice_ref or '-',
            'debit': entry.amount,
            'credit': 0,
        })

    invoice_refs = {
        transaction['reference']
        for transaction in transactions
        if transaction['type'] in {'Advance In', 'Advance Applied'}
        and transaction['reference'] not in {'', '-'}
    }
    if invoice_refs:
        invoices_by_ref = {}
        for invoice in InvoiceMaster.objects.filter(
            supplierid=supplier,
            invoice_no__in=invoice_refs,
        ).order_by('invoice_date', 'invoiceid'):
            invoices_by_ref.setdefault(invoice.invoice_no, []).append(invoice)

        for transaction in transactions:
            if transaction['type'] not in {'Advance In', 'Advance Applied'}:
                continue
            candidates = invoices_by_ref.get(transaction['reference'], [])
            if candidates:
                transaction['invoice_obj'] = min(
                    candidates,
                    key=lambda invoice: (
                        abs((invoice.invoice_date - transaction['date']).days),
                        invoice.invoiceid,
                    ),
                )

    transactions.sort(key=lambda transaction: transaction['date'])
    return transactions


def _attach_advance_invoice_links(advance_entries, supplier):
    invoice_refs = {
        entry.invoice_ref
        for entry in advance_entries
        if entry.invoice_ref and entry.invoice_ref != '-'
    }
    if not invoice_refs:
        return advance_entries

    invoices_by_ref = {}
    for invoice in InvoiceMaster.objects.filter(
        supplierid=supplier,
        invoice_no__in=invoice_refs,
    ).order_by('invoice_date', 'invoiceid'):
        invoices_by_ref.setdefault(invoice.invoice_no, []).append(invoice)

    for entry in advance_entries:
        candidates = invoices_by_ref.get(entry.invoice_ref, [])
        if candidates:
            entry.invoice_obj = min(
                candidates,
                key=lambda invoice: (
                    abs((invoice.invoice_date - entry.entry_date).days),
                    invoice.invoiceid,
                ),
            )
    return advance_entries


def _valid_customer_advance_entries(customer, entries):
    """Remove adjusted ledger rows whose invoice/payment evidence no longer exists."""
    entries = list(entries)
    adjusted_refs = {
        entry.invoice_ref
        for entry in entries
        if entry.entry_type == 'adjusted'
        and entry.invoice_ref
        and entry.invoice_ref != '-'
    }
    if not adjusted_refs:
        return entries

    valid_invoice_refs = set(
        SalesInvoiceMaster.objects.filter(
            customerid=customer,
            sales_invoice_no__in=adjusted_refs,
        ).values_list('sales_invoice_no', flat=True)
    )
    payment_keys = set(
        SalesInvoicePaid.objects.filter(
            sales_ip_invoice_no__customerid=customer,
            sales_ip_invoice_no__sales_invoice_no__in=adjusted_refs,
        ).values_list(
            'sales_ip_invoice_no__sales_invoice_no',
            'sales_payment_date',
            'sales_payment_amount',
        )
    )

    valid_entries = []
    for entry in entries:
        if entry.entry_type != 'adjusted':
            valid_entries.append(entry)
            continue
        if entry.invoice_ref not in valid_invoice_refs:
            continue
        if entry.customer_advance_id is not None:
            valid_entries.append(entry)
            continue
        payment_exists = any(
            invoice_ref == entry.invoice_ref
            and abs(float(amount or 0) - float(entry.amount or 0)) <= 0.005
            and (
                payment_date == entry.entry_date
                or str(payment_date) == str(entry.entry_date)
            )
            for invoice_ref, payment_date, amount in payment_keys
        )
        if payment_exists:
            valid_entries.append(entry)
    return valid_entries


@login_required
def ledger_selection(request):
    """Unified ledger selection page with both customers and suppliers"""
    customers = CustomerMaster.objects.all().order_by('customer_name')
    suppliers = SupplierMaster.objects.all().order_by('supplier_name')

    context = {
        'title': 'Ledger Selection',
        'customers': customers,
        'suppliers': suppliers
    }
    return render(request, 'ledger/ledger_selection.html', context)

@login_required
def customer_ledger(request, customer_id=None):
    customers = CustomerMaster.objects.all().order_by('customer_name')

    if not customer_id:
        context = {'customers': customers, 'title': 'Select Customer'}
        return render(request, 'ledger/customer_select.html', context)

    customer = get_object_or_404(CustomerMaster, customerid=customer_id)
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')

    # Default to the same financial year selected for invoice entry.
    if not start_date or not end_date:
        fy_start, fy_end = get_financial_year_dates(
            request.session.get('selected_year')
        )
        start_date = str(fy_start)
        end_date = str(fy_end)

    transactions = _customer_ledger_transactions(customer, start_date, end_date)

    # Sales increase the receivable; payments, returns, and advances reduce it.
    opening_balance = _customer_opening_balance(customer, start_date)
    balance = opening_balance
    for trans in transactions:
        balance += trans['debit'] - trans['credit']
        trans['balance'] = balance
    
    total_debit = sum(t['debit'] for t in transactions)
    total_credit = sum(t['credit'] for t in transactions)
    advance_entries = list(AdvanceLedger.objects.filter(
        party_type='customer',
        customer=customer,
    ).order_by('-entry_date', '-ledger_id'))
    advance_entries = _valid_customer_advance_entries(
        customer,
        advance_entries,
    )
    advance_balance = round(sum(
        float(entry.amount)
        for entry in CustomerAdvance.objects.filter(customer=customer, amount__gt=0)
    ), 2)
    
    # Get pharmacy details for print format
    try:
        pharmacy = Pharmacy_Details.objects.first()
    except Pharmacy_Details.DoesNotExist:
        pharmacy = None

    context = {
        'customer': customer,
        'transactions': transactions,
        'total_debit': total_debit,
        'total_credit': total_credit,
        'opening_balance': opening_balance,
        'closing_balance': balance,
        'financial_year_label': f"{start_date[:4]}-{end_date[:4]}" if start_date and end_date else '',
        'customers': customers,
        'pharmacy': pharmacy,
        'current_date': timezone.now(),
        'start_date': start_date,
        'end_date': end_date,
        'title': f'Ledger - {customer.customer_name}',
        'advance_entries': advance_entries,
        'advance_balance': advance_balance,
    }
    return render(request, 'ledger/customer_ledger.html', context)


@login_required
def supplier_ledger(request, supplier_id=None):
    suppliers = SupplierMaster.objects.all().order_by('supplier_name')
    
    if not supplier_id:
        context = {'suppliers': suppliers, 'title': 'Select Supplier'}
        return render(request, 'ledger/supplier_select.html', context)
    
    supplier = get_object_or_404(SupplierMaster, supplierid=supplier_id)
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    # Default to the same financial year selected for invoice entry.
    if not start_date or not end_date:
        fy_start, fy_end = get_financial_year_dates(
            request.session.get('selected_year')
        )
        start_date = str(fy_start)
        end_date = str(fy_end)
    
    transactions = _supplier_ledger_transactions(supplier, start_date, end_date)

    # Purchases increase the payable; payments, returns, and advances reduce it.
    opening_balance = _supplier_opening_balance(supplier, start_date)
    balance = opening_balance
    for trans in transactions:
        balance += trans['credit'] - trans['debit']
        trans['balance'] = balance
    
    total_debit = sum(t['debit'] for t in transactions)
    total_credit = sum(t['credit'] for t in transactions)
    
    # Get pharmacy details for print format
    try:
        pharmacy = Pharmacy_Details.objects.first()
    except Pharmacy_Details.DoesNotExist:
        pharmacy = None

    advance_entries = list(AdvanceLedger.objects.filter(
        party_type='supplier', supplier=supplier
    ).order_by('-entry_date'))
    _attach_advance_invoice_links(advance_entries, supplier)
    
    context = {
        'supplier': supplier,
        'transactions': transactions,
        'total_debit': total_debit,
        'total_credit': total_credit,
        'opening_balance': opening_balance,
        'closing_balance': balance,
        'financial_year_label': f"{start_date[:4]}-{end_date[:4]}" if start_date and end_date else '',
        'suppliers': suppliers,
        'pharmacy': pharmacy,
        'current_date': timezone.now(),
        'start_date': start_date,
        'end_date': end_date,
        'title': f'Ledger - {supplier.supplier_name}',
        'advance_balance': round(sum(float(a.amount) for a in SupplierAdvance.objects.filter(supplier=supplier, amount__gt=0)), 2),
        'advance_entries': advance_entries,
    }
    return render(request, 'ledger/supplier_ledger.html', context)

@login_required
def customer_ledger_print(request, customer_id):
    """Print view for customer ledger"""
    customer = get_object_or_404(CustomerMaster, customerid=customer_id)
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    # If no date range provided, use current financial year
    if not start_date or not end_date:
        fy_start, fy_end = get_financial_year_dates(
            request.session.get('selected_year')
        )
        start_date = str(fy_start)
        end_date = str(fy_end)
    
    transactions = _customer_ledger_transactions(customer, start_date, end_date)

    opening_balance = _customer_opening_balance(customer, start_date)
    balance = opening_balance
    for trans in transactions:
        balance += trans['debit'] - trans['credit']
        trans['balance'] = balance
    
    total_debit = sum(t['debit'] for t in transactions)
    total_credit = sum(t['credit'] for t in transactions)
    
    try:
        pharmacy = Pharmacy_Details.objects.first()
    except Pharmacy_Details.DoesNotExist:
        pharmacy = None
    
    context = {
        'customer': customer,
        'transactions': transactions,
        'total_debit': total_debit,
        'total_credit': total_credit,
        'opening_balance': opening_balance,
        'closing_balance': balance,
        'start_date': start_date,
        'end_date': end_date,
        'pharmacy': pharmacy
    }
    return render(request, 'ledger/customer_ledger_print.html', context)

@login_required
def supplier_ledger_print(request, supplier_id):
    """Print view for supplier ledger"""
    supplier = get_object_or_404(SupplierMaster, supplierid=supplier_id)
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    # If no date range provided, use current financial year
    if not start_date or not end_date:
        fy_start, fy_end = get_financial_year_dates(
            request.session.get('selected_year')
        )
        start_date = str(fy_start)
        end_date = str(fy_end)
    
    transactions = _supplier_ledger_transactions(supplier, start_date, end_date)

    opening_balance = _supplier_opening_balance(supplier, start_date)
    balance = opening_balance
    for trans in transactions:
        balance += trans['credit'] - trans['debit']
        trans['balance'] = balance
    
    total_debit = sum(t['debit'] for t in transactions)
    total_credit = sum(t['credit'] for t in transactions)
    
    try:
        pharmacy = Pharmacy_Details.objects.first()
    except Pharmacy_Details.DoesNotExist:
        pharmacy = None
    
    context = {
        'supplier': supplier,
        'transactions': transactions,
        'total_debit': total_debit,
        'total_credit': total_credit,
        'opening_balance': opening_balance,
        'closing_balance': balance,
        'start_date': start_date,
        'end_date': end_date,
        'pharmacy': pharmacy
    }
    return render(request, 'ledger/supplier_ledger_print.html', context)

@login_required
def export_supplier_ledger_pdf(request, supplier_id):
    """Export supplier ledger as PDF"""
    from django.http import HttpResponse
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import inch
    from io import BytesIO
    
    supplier = get_object_or_404(SupplierMaster, supplierid=supplier_id)
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    # If no date range provided, use current financial year
    if not start_date or not end_date:
        fy_start, fy_end = get_financial_year_dates(
            request.session.get('selected_year')
        )
        start_date = str(fy_start)
        end_date = str(fy_end)
    
    # Get transactions (same logic as supplier_ledger view)
    transactions = _supplier_ledger_transactions(supplier, start_date, end_date)

    opening_balance = _supplier_opening_balance(supplier, start_date)
    balance = opening_balance
    for trans in transactions:
        balance += trans['credit'] - trans['debit']
        trans['balance'] = balance
    
    total_debit = sum(t['debit'] for t in transactions)
    total_credit = sum(t['credit'] for t in transactions)
    
    # Get pharmacy details
    try:
        pharmacy = Pharmacy_Details.objects.first()
    except Pharmacy_Details.DoesNotExist:
        pharmacy = None
    
    # Create PDF
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4)
    styles = getSampleStyleSheet()
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    story = []
    
    # Pharmacy Header
    if pharmacy:
        center_style = ParagraphStyle('Center', parent=styles['Normal'], alignment=TA_CENTER)
        pharmacy_header = Paragraph(f"<b>{pharmacy.pharmaname or 'Pharmacy'}</b><br/>Proprietor: {pharmacy.proprietorname or ''}<br/>Mobile: {pharmacy.proprietorcontact or ''} | Email: {pharmacy.proprietoremail or ''}", center_style)
        story.append(pharmacy_header)
        story.append(Spacer(1, 12))
    
    # Title
    title = Paragraph(f"Supplier Ledger - {supplier.supplier_name}", styles['Title'])
    story.append(title)
    story.append(Spacer(1, 12))
    
    # Date range
    date_range = Paragraph(f"Period: {start_date} to {end_date}", styles['Normal'])
    story.append(date_range)
    story.append(Spacer(1, 12))
    
    # Supplier info
    supplier_info = Paragraph(f"<b>{supplier.supplier_name}</b><br/>Mobile: {supplier.supplier_mobile}", styles['Normal'])
    story.append(supplier_info)
    story.append(Spacer(1, 12))
    
    # Table data
    data = [[
        'Date', 'Type', 'Invoice No',
        'Debit (Payment / Purchase Return / Refund / Advance)',
        'Credit (Purchase)', 'Balance',
    ]]
    data.append([start_date, 'Opening Balance', '', '', '', f"₹{opening_balance:.2f}"])
    
    for trans in transactions:
        data.append([
            trans['date'].strftime('%d-%m-%Y'),
            trans['type'],
            trans['reference'],
            f"₹{trans['debit']:.2f}" if trans['debit'] > 0 else '-',
            f"₹{trans['credit']:.2f}" if trans['credit'] > 0 else '-',
            f"₹{trans['balance']:.2f}"
        ])
    
    # Total row
    data.append(['PERIOD TOTAL / CLOSING BALANCE', '', '', f"₹{total_debit:.2f}", f"₹{total_credit:.2f}", f"₹{balance:.2f}"])
    
    # Create table
    table = Table(data)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 10),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('BACKGROUND', (0, -1), (-1, -1), colors.beige),
        ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
        ('GRID', (0, 0), (-1, -1), 1, colors.black)
    ]))
    
    story.append(table)
    doc.build(story)
    
    buffer.seek(0)
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    
    # Check if download parameter is present
    if request.GET.get('download'):
        response['Content-Disposition'] = f'attachment; filename="supplier_ledger_{supplier.supplier_name}.pdf"'
    else:
        response['Content-Disposition'] = f'inline; filename="supplier_ledger_{supplier.supplier_name}.pdf"'
    
    return response

@login_required
def export_supplier_ledger_excel(request, supplier_id):
    """Export supplier ledger as Excel"""
    import openpyxl
    from django.http import HttpResponse
    from openpyxl.styles import Font, Alignment, PatternFill
    from io import BytesIO
    
    supplier = get_object_or_404(SupplierMaster, supplierid=supplier_id)
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    # If no date range provided, use current financial year
    if not start_date or not end_date:
        fy_start, fy_end = get_financial_year_dates(
            request.session.get('selected_year')
        )
        start_date = str(fy_start)
        end_date = str(fy_end)
    
    # Get transactions (same logic as supplier_ledger view)
    transactions = _supplier_ledger_transactions(supplier, start_date, end_date)

    opening_balance = _supplier_opening_balance(supplier, start_date)
    balance = opening_balance
    for trans in transactions:
        balance += trans['credit'] - trans['debit']
        trans['balance'] = balance
    
    total_debit = sum(t['debit'] for t in transactions)
    total_credit = sum(t['credit'] for t in transactions)
    
    # Get pharmacy details
    try:
        pharmacy = Pharmacy_Details.objects.first()
    except Pharmacy_Details.DoesNotExist:
        pharmacy = None
    
    # Create Excel workbook
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Supplier Ledger"
    
    # Header styling
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    center_alignment = Alignment(horizontal="center")
    
    row_num = 1
    
    # Pharmacy Header
    if pharmacy:
        ws[f'A{row_num}'] = pharmacy.pharmaname or 'Pharmacy'
        ws[f'A{row_num}'].font = Font(bold=True, size=16)
        ws[f'A{row_num}'].alignment = Alignment(horizontal='center')
        ws.merge_cells(f'A{row_num}:F{row_num}')
        row_num += 1
        
        ws[f'A{row_num}'] = f"Proprietor: {pharmacy.proprietorname or ''} | Mobile: {pharmacy.proprietorcontact or ''} | Email: {pharmacy.proprietoremail or ''}"
        ws[f'A{row_num}'].alignment = Alignment(horizontal='center')
        ws.merge_cells(f'A{row_num}:F{row_num}')
        row_num += 2
    
    # Title
    ws[f'A{row_num}'] = f"Supplier Ledger - {supplier.supplier_name}"
    ws[f'A{row_num}'].font = Font(bold=True, size=14)
    ws.merge_cells(f'A{row_num}:F{row_num}')
    row_num += 1
    
    # Supplier info
    ws[f'A{row_num}'] = f"Mobile: {supplier.supplier_mobile}"
    ws.merge_cells(f'A{row_num}:F{row_num}')
    row_num += 1
    
    # Headers
    ws[f'A{row_num}'] = f"Period: {start_date} to {end_date}"
    ws.merge_cells(f'A{row_num}:F{row_num}')
    row_num += 1

    # Headers
    headers = [
        'Date', 'Type', 'Invoice No',
        'Debit (Payment / Purchase Return / Refund / Advance)',
        'Credit (Purchase)', 'Balance',
    ]
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=row_num, column=col, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center_alignment
    row_num += 1

    ws.cell(row=row_num, column=1, value=start_date)
    ws.cell(row=row_num, column=2, value='Opening Balance')
    ws.cell(row=row_num, column=6, value=opening_balance)
    row_num += 1
    
    # Data
    for trans in transactions:
        ws.cell(row=row_num, column=1, value=trans['date'].strftime('%d-%m-%Y'))
        ws.cell(row=row_num, column=2, value=trans['type'])
        ws.cell(row=row_num, column=3, value=trans['reference'])
        ws.cell(row=row_num, column=4, value=trans['debit'] if trans['debit'] > 0 else 0)
        ws.cell(row=row_num, column=5, value=trans['credit'] if trans['credit'] > 0 else 0)
        ws.cell(row=row_num, column=6, value=trans['balance'])
        row_num += 1
    
    # Total row
    total_row = row_num
    ws.cell(row=total_row, column=1, value="PERIOD TOTAL / CLOSING BALANCE").font = Font(bold=True)
    ws.cell(row=total_row, column=4, value=total_debit).font = Font(bold=True)
    ws.cell(row=total_row, column=5, value=total_credit).font = Font(bold=True)
    ws.cell(row=total_row, column=6, value=balance).font = Font(bold=True)
    
    # Auto-adjust column widths
    for col_num in range(1, 7):  # 6 columns (A to F)
        max_length = 0
        column_letter = openpyxl.utils.get_column_letter(col_num)
        for row in ws.iter_rows(min_col=col_num, max_col=col_num):
            for cell in row:
                if hasattr(cell, 'value') and cell.value is not None:
                    try:
                        if len(str(cell.value)) > max_length:
                            max_length = len(str(cell.value))
                    except:
                        pass
        adjusted_width = min(max_length + 2, 50)
        ws.column_dimensions[column_letter].width = adjusted_width
    
    # Save to buffer
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    
    response = HttpResponse(buffer.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="supplier_ledger_{supplier.supplier_name}.xlsx"'
    return response

@login_required
def export_customer_ledger_pdf(request, customer_id):
    """Export customer ledger as PDF"""
    from django.http import HttpResponse
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from io import BytesIO
    
    customer = get_object_or_404(CustomerMaster, customerid=customer_id)
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    # If no date range provided, use current financial year
    if not start_date or not end_date:
        fy_start, fy_end = get_financial_year_dates(
            request.session.get('selected_year')
        )
        start_date = str(fy_start)
        end_date = str(fy_end)
    
    transactions = _customer_ledger_transactions(customer, start_date, end_date)

    opening_balance = _customer_opening_balance(customer, start_date)
    balance = opening_balance
    for trans in transactions:
        balance += trans['debit'] - trans['credit']
        trans['balance'] = balance

    total_debit = sum(t['debit'] for t in transactions)
    total_credit = sum(t['credit'] for t in transactions)

    # Get pharmacy details
    try:
        pharmacy = Pharmacy_Details.objects.first()
    except Pharmacy_Details.DoesNotExist:
        pharmacy = None

    # Create PDF
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4)
    styles = getSampleStyleSheet()
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    story = []
    
    # Pharmacy Header
    if pharmacy:
        center_style = ParagraphStyle('Center', parent=styles['Normal'], alignment=TA_CENTER)
        pharmacy_header = Paragraph(f"<b>{pharmacy.pharmaname or 'Pharmacy'}</b><br/>Proprietor: {pharmacy.proprietorname or ''}<br/>Mobile: {pharmacy.proprietorcontact or ''} | Email: {pharmacy.proprietoremail or ''}", center_style)
        story.append(pharmacy_header)
        story.append(Spacer(1, 12))
    
    # Title
    title = Paragraph(f"Customer Ledger - {customer.customer_name}", styles['Title'])
    story.append(title)
    story.append(Spacer(1, 12))

    # Date range
    date_range = Paragraph(f"Period: {start_date} to {end_date}", styles['Normal'])
    story.append(date_range)
    story.append(Spacer(1, 6))

    # Customer info
    customer_info = Paragraph(f"<b>{customer.customer_name}</b><br/>Mobile: {customer.customer_mobile}", styles['Normal'])
    story.append(customer_info)
    story.append(Spacer(1, 12))
    
    # Table data
    data = [[
        'Date', 'Type', 'Invoice No', 'Debit (Sales / Refund)',
        'Credit (Receipt / Sales Return / Advance)', 'Balance',
    ]]
    data.append([start_date, 'Opening Balance', '', '', '', f"₹{opening_balance:.2f}"])
    
    for trans in transactions:
        data.append([
            trans['date'].strftime('%d-%m-%Y'),
            trans['type'],
            trans['reference'],
            f"₹{trans['debit']:.2f}" if trans['debit'] > 0 else '-',
            f"₹{trans['credit']:.2f}" if trans['credit'] > 0 else '-',
            f"₹{trans['balance']:.2f}"
        ])
    
    # Total row
    data.append(['PERIOD TOTAL / CLOSING BALANCE', '', '', f"₹{total_debit:.2f}", f"₹{total_credit:.2f}", f"₹{balance:.2f}"])
    
    # Create table
    table = Table(data)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 10),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('BACKGROUND', (0, -1), (-1, -1), colors.beige),
        ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
        ('GRID', (0, 0), (-1, -1), 1, colors.black)
    ]))
    
    story.append(table)
    doc.build(story)
    
    buffer.seek(0)
    response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
    
    # Check if download parameter is present
    if request.GET.get('download'):
        response['Content-Disposition'] = f'attachment; filename="customer_ledger_{customer.customer_name}.pdf"'
    else:
        response['Content-Disposition'] = f'inline; filename="customer_ledger_{customer.customer_name}.pdf"'
    
    return response

@login_required
def export_customer_ledger_excel(request, customer_id):
    """Export customer ledger as Excel"""
    import openpyxl
    from django.http import HttpResponse
    from openpyxl.styles import Font, Alignment, PatternFill
    from io import BytesIO
    
    customer = get_object_or_404(CustomerMaster, customerid=customer_id)
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    if not start_date or not end_date:
        fy_start, fy_end = get_financial_year_dates(
            request.session.get('selected_year')
        )
        start_date = str(fy_start)
        end_date = str(fy_end)
    
    transactions = _customer_ledger_transactions(customer, start_date, end_date)

    opening_balance = _customer_opening_balance(customer, start_date)
    balance = opening_balance
    for trans in transactions:
        balance += trans['debit'] - trans['credit']
        trans['balance'] = balance

    total_debit = sum(t['debit'] for t in transactions)
    total_credit = sum(t['credit'] for t in transactions)

    # Get pharmacy details
    try:
        pharmacy = Pharmacy_Details.objects.first()
    except Pharmacy_Details.DoesNotExist:
        pharmacy = None

    # Create Excel workbook
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Customer Ledger"
    
    # Header styling
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    center_alignment = Alignment(horizontal="center")
    
    row_num = 1
    
    # Pharmacy Header
    if pharmacy:
        ws[f'A{row_num}'] = pharmacy.pharmaname or 'Pharmacy'
        ws[f'A{row_num}'].font = Font(bold=True, size=16)
        ws[f'A{row_num}'].alignment = Alignment(horizontal='center')
        ws.merge_cells(f'A{row_num}:F{row_num}')
        row_num += 1
        
        ws[f'A{row_num}'] = f"Proprietor: {pharmacy.proprietorname or ''} | Mobile: {pharmacy.proprietorcontact or ''} | Email: {pharmacy.proprietoremail or ''}"
        ws[f'A{row_num}'].alignment = Alignment(horizontal='center')
        ws.merge_cells(f'A{row_num}:F{row_num}')
        row_num += 2
    
    # Title
    ws[f'A{row_num}'] = f"Customer Ledger - {customer.customer_name}"
    ws[f'A{row_num}'].font = Font(bold=True, size=14)
    ws.merge_cells(f'A{row_num}:F{row_num}')
    row_num += 1

    # Date range
    ws[f'A{row_num}'] = f"Period: {start_date} to {end_date}"
    ws[f'A{row_num}'].alignment = Alignment(horizontal='center')
    ws.merge_cells(f'A{row_num}:F{row_num}')
    row_num += 1

    # Customer info
    ws[f'A{row_num}'] = f"Mobile: {customer.customer_mobile}"
    ws.merge_cells(f'A{row_num}:F{row_num}')
    row_num += 1
    
    # Headers
    headers = [
        'Date', 'Type', 'Invoice No', 'Debit (Sales / Refund)',
        'Credit (Receipt / Sales Return / Advance)', 'Balance',
    ]
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=row_num, column=col, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center_alignment
    row_num += 1

    ws.cell(row=row_num, column=1, value=start_date)
    ws.cell(row=row_num, column=2, value='Opening Balance')
    ws.cell(row=row_num, column=6, value=opening_balance)
    row_num += 1
    
    # Data
    for trans in transactions:
        ws.cell(row=row_num, column=1, value=trans['date'].strftime('%d-%m-%Y'))
        ws.cell(row=row_num, column=2, value=trans['type'])
        ws.cell(row=row_num, column=3, value=trans['reference'])
        ws.cell(row=row_num, column=4, value=trans['debit'] if trans['debit'] > 0 else 0)
        ws.cell(row=row_num, column=5, value=trans['credit'] if trans['credit'] > 0 else 0)
        ws.cell(row=row_num, column=6, value=trans['balance'])
        row_num += 1
    
    # Total row
    total_row = row_num
    ws.cell(row=total_row, column=1, value="PERIOD TOTAL / CLOSING BALANCE").font = Font(bold=True)
    ws.cell(row=total_row, column=4, value=total_debit).font = Font(bold=True)
    ws.cell(row=total_row, column=5, value=total_credit).font = Font(bold=True)
    ws.cell(row=total_row, column=6, value=balance).font = Font(bold=True)
    
    # Auto-adjust column widths
    for col_num in range(1, 7):
        max_length = 0
        column_letter = openpyxl.utils.get_column_letter(col_num)
        for row in ws.iter_rows(min_col=col_num, max_col=col_num):
            for cell in row:
                if hasattr(cell, 'value') and cell.value is not None:
                    try:
                        if len(str(cell.value)) > max_length:
                            max_length = len(str(cell.value))
                    except:
                        pass
        adjusted_width = min(max_length + 2, 50)
        ws.column_dimensions[column_letter].width = adjusted_width
    
    # Save to buffer
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    
    response = HttpResponse(buffer.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="customer_ledger_{customer.customer_name}.xlsx"'
    return response
