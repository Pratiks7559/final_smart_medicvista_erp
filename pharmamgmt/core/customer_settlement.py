from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Sum

from .models import (
    AdvanceLedger,
    CustomerAdvance,
    ReturnSalesInvoiceMaster,
    ReturnSalesInvoicePaid,
    SalesInvoicePaid,
    SalesReturnCreditAdjustment,
)


_CENT = Decimal('0.01')


def _money(value):
    return Decimal(str(value or 0)).quantize(_CENT, rounding=ROUND_HALF_UP)


def customer_return_credit_balances(customer, lock=False):
    returns = ReturnSalesInvoiceMaster.objects.filter(
        return_sales_customerid=customer,
        credit_note_issued=True,
    ).order_by('return_sales_invoice_date', 'return_sales_invoice_no')
    if lock:
        returns = returns.select_for_update()
    return_invoices = list(returns)
    if not return_invoices:
        return []

    return_ids = [return_invoice.pk for return_invoice in return_invoices]
    allocated = dict(
        SalesReturnCreditAdjustment.objects.filter(
            return_invoice_id__in=return_ids,
        ).values_list('return_invoice_id').annotate(total=Sum('amount'))
    )
    refunded = dict(
        ReturnSalesInvoicePaid.objects.filter(
            return_sales_ip_invoice_no_id__in=return_ids,
        ).values_list('return_sales_ip_invoice_no_id').annotate(
            total=Sum('return_sales_payment_amount')
        )
    )

    balances = []
    for return_invoice in return_invoices:
        total = _money(return_invoice.return_sales_invoice_total)
        recorded_refunds = _money(refunded.get(return_invoice.pk))
        legacy_refund = _money(return_invoice.return_sales_invoice_paid)
        already_refunded = min(total, max(recorded_refunds, legacy_refund))
        already_adjusted = _money(allocated.get(return_invoice.pk))
        available = max(Decimal('0.00'), total - already_refunded - already_adjusted)
        if available > 0:
            balances.append((return_invoice, available))
    return balances


def apply_customer_return_credit(invoice, credit_limit, return_credit_balances=None):
    remaining = min(
        max(Decimal('0.00'), _money(invoice.balance_due)),
        max(Decimal('0.00'), _money(credit_limit)),
    )
    applied = Decimal('0.00')
    if return_credit_balances is None:
        return_credit_balances = customer_return_credit_balances(
            invoice.customerid,
            lock=True,
        )

    for return_invoice, available in return_credit_balances:
        if remaining <= 0:
            break
        if return_invoice.return_sales_customerid_id != invoice.customerid_id:
            raise ValueError('Sales return and invoice customers do not match.')
        amount = min(available, remaining).quantize(_CENT, rounding=ROUND_HALF_UP)
        adjustment = SalesReturnCreditAdjustment.objects.select_for_update().filter(
            sales_invoice=invoice,
            return_invoice=return_invoice,
        ).first()
        if adjustment:
            adjustment.amount = float(_money(adjustment.amount) + amount)
            adjustment.save(update_fields=['amount'])
        else:
            SalesReturnCreditAdjustment.objects.create(
                sales_invoice=invoice,
                return_invoice=return_invoice,
                amount=float(amount),
                adjustment_date=invoice.sales_invoice_date,
            )
        remaining -= amount
        applied += amount
    return applied


def apply_customer_advance(invoice, amount_limit):
    remaining = min(
        max(Decimal('0.00'), _money(invoice.balance_due)),
        max(Decimal('0.00'), _money(amount_limit)),
    )
    applied = Decimal('0.00')
    advances = CustomerAdvance.objects.select_for_update().filter(
        customer=invoice.customerid,
        amount__gt=0,
    ).order_by('receipt_date', 'advance_id')
    for advance in advances:
        if remaining <= 0:
            break
        available = _money(advance.amount)
        amount = min(available, remaining).quantize(_CENT, rounding=ROUND_HALF_UP)
        payment = SalesInvoicePaid.objects.create(
            sales_ip_invoice_no=invoice,
            customer_advance=advance,
            sales_payment_date=invoice.sales_invoice_date,
            sales_payment_amount=float(amount),
            sales_payment_mode='Customer Advance',
            sales_payment_ref_no=advance.reference_no,
        )
        AdvanceLedger.objects.create(
            party_type='customer',
            customer=invoice.customerid,
            customer_advance=advance,
            entry_type='adjusted',
            amount=float(amount),
            entry_date=invoice.sales_invoice_date,
            invoice_ref=invoice.sales_invoice_no,
            narration=f'Advance adjusted against Invoice {invoice.sales_invoice_no}',
        )
        advance.amount = float(available - amount)
        advance.save(update_fields=['amount'])
        remaining -= amount
        applied += amount
    return applied


def customer_available_advance(customer):
    total = CustomerAdvance.objects.filter(
        customer=customer,
        amount__gt=0,
    ).aggregate(total=Sum('amount'))['total'] or 0
    return _money(total)
