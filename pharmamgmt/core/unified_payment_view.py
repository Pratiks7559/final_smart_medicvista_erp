from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.db import transaction
from datetime import datetime, date
from django.db import models
from decimal import Decimal, ROUND_HALF_UP
from django.views.decorators.http import require_GET
from .year_filter_utils import get_current_financial_year, get_financial_year_dates, get_financial_year_start
from .models import (
    InvoiceMaster, InvoicePaid, SalesInvoiceMaster, SalesInvoicePaid,
    SupplierMaster, CustomerMaster, SupplierAdvance, CustomerAdvance, AdvanceLedger,
    SalesReturnCreditAdjustment, ReturnSalesInvoicePaid,
    ReturnCreditAdjustment, PurchaseReturnInvoicePaid,
)


@login_required
def add_unified_payment(request):
    if request.method == 'POST':
        try:
            transaction_type = request.POST.get('transaction_type')
            payment_date_str = request.POST.get('payment_date')
            payment_amount   = request.POST.get('payment_amount')
            payment_mode     = request.POST.get('payment_mode')
            reference_no     = request.POST.get('reference_no', '')
            entity_id        = request.POST.get('entity_id')

            if not all([transaction_type, payment_date_str, payment_amount, payment_mode]):
                messages.error(request, 'Please fill all required fields.')
                return redirect('add_unified_payment')

            if transaction_type not in ['payment', 'receipt']:
                messages.error(request, 'Invalid transaction type.')
                return redirect('add_unified_payment')

            if not entity_id:
                messages.error(request, 'Please select a supplier/customer first.')
                return redirect('add_unified_payment')

            try:
                amount = Decimal(str(payment_amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                if amount <= 0:
                    messages.error(request, 'Amount must be greater than 0.')
                    return redirect('add_unified_payment')
            except (ValueError, TypeError):
                messages.error(request, 'Invalid amount.')
                return redirect('add_unified_payment')

            try:
                payment_date = datetime.strptime(payment_date_str, '%Y-%m-%d').date()
            except ValueError:
                messages.error(request, 'Invalid date format.')
                return redirect('add_unified_payment')

            bank_name = request.POST.get('bank_name', '').strip()
            if payment_mode == 'bank':
                if not bank_name:
                    messages.error(request, 'Bank name is required for bank transfer.')
                    return redirect('add_unified_payment')
                payment_mode = f'bank - {bank_name}'

            with transaction.atomic():
                if transaction_type == 'payment':
                    try:
                        supplier = SupplierMaster.objects.get(supplierid=entity_id)
                    except SupplierMaster.DoesNotExist:
                        messages.error(request, 'Supplier not found.')
                        return redirect('add_unified_payment')

                    pending_invoices = list(InvoiceMaster.objects.filter(
                        supplierid=supplier
                    ).order_by('invoice_date'))

                    remaining = amount
                    updated = []
                    advance_used = Decimal('0')

                    # Get existing advance balance
                    advance_qs = list(SupplierAdvance.objects.filter(supplier=supplier, amount__gt=0).order_by('payment_date'))

                    for inv in pending_invoices:
                        inv_paid    = Decimal(str(inv.invoice_paid or 0)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        inv_balance = Decimal(str(inv.balance_due)).quantize(
                            Decimal('0.01'), rounding=ROUND_HALF_UP
                        )
                        if inv_balance <= 0:
                            continue

                        inv_updated = False

                        # Step 1: Use existing advance first
                        for adv in advance_qs:
                            if adv.amount <= 0 or inv_balance <= 0:
                                continue
                            adv_amount = Decimal(str(adv.amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                            apply_adv = min(adv_amount, inv_balance)
                            payment = InvoicePaid.objects.create(
                                ip_invoiceid=inv,
                                payment_date=payment_date,
                                payment_amount=float(apply_adv),
                                payment_mode='Supplier Advance',
                                payment_ref_no=adv.reference_no,
                                supplier_advance=adv,
                            )
                            AdvanceLedger.objects.create(
                                party_type='supplier',
                                supplier=supplier,
                                entry_type='adjusted',
                                amount=float(apply_adv),
                                entry_date=payment_date,
                                invoice_ref=inv.invoice_no,
                                narration=f'Advance adjusted against Invoice {inv.invoice_no}',
                                supplier_advance=adv,
                                invoice_payment=payment,
                            )
                            inv_balance -= apply_adv
                            inv_paid += apply_adv
                            adv.amount = float(adv_amount - apply_adv)
                            adv.save()
                            advance_used += apply_adv
                            inv_updated = True

                        # Step 2: Apply new payment amount to remaining balance
                        if inv_balance > 0 and remaining > 0:
                            apply = min(remaining, inv_balance)
                            InvoicePaid.objects.create(
                                ip_invoiceid=inv,
                                payment_date=payment_date,
                                payment_amount=float(apply),
                                payment_mode=payment_mode,
                                payment_ref_no=reference_no
                            )
                            inv_paid += apply
                            inv_balance -= apply
                            remaining -= apply
                            inv_updated = True

                        if inv_updated:
                            new_paid = float(inv_paid)
                            inv.invoice_paid = new_paid
                            inv.save()
                            new_balance = float(inv.balance_due)
                            if round(new_balance) <= 0:
                                inv.payment_status = 'paid'
                            elif new_paid > 0 or inv.return_credit_adjusted > 0:
                                inv.payment_status = 'partial'
                            else:
                                inv.payment_status = 'pending'
                            inv.save(update_fields=['payment_status'])
                            updated.append(inv.invoice_no)

                    # Remaining new payment -> save as advance
                    if remaining > 0:
                        advance = SupplierAdvance.objects.create(
                            supplier=supplier,
                            amount=float(remaining),
                            payment_date=payment_date,
                            payment_mode=payment_mode,
                            reference_no=reference_no,
                            narration=f'Advance from over-payment of Rs.{amount}'
                        )
                        AdvanceLedger.objects.create(
                            party_type='supplier',
                            supplier=supplier,
                            entry_type='advance_in',
                            amount=float(remaining),
                            entry_date=payment_date,
                            narration=f'Advance received Rs.{remaining} (over-payment)',
                            supplier_advance=advance,
                        )
                        if updated:
                            messages.success(request, f'Payment applied to {len(updated)} invoice(s). Rs.{remaining} saved as advance.')
                        else:
                            messages.success(request, f'Rs.{amount} saved as advance (no pending invoices).')
                    elif updated:
                        adv_msg = f' (Rs.{advance_used} from existing advance)' if advance_used > 0 else ''
                        messages.success(request, f'Payment applied to {len(updated)} invoice(s): {", ".join(updated)}.{adv_msg}')
                    elif advance_used > 0:
                        messages.success(request, f'Rs.{advance_used} advance adjusted against invoices.')
                    else:
                        messages.warning(request, 'No pending invoices found for this supplier.')

                elif transaction_type == 'receipt':
                    try:
                        customer = CustomerMaster.objects.get(customerid=entity_id)
                    except CustomerMaster.DoesNotExist:
                        messages.error(request, 'Customer not found.')
                        return redirect('add_unified_payment')

                    pending_invoices = list(SalesInvoiceMaster.objects.filter(
                        customerid=customer
                    ).order_by('sales_invoice_date'))

                    remaining = amount
                    updated = []
                    advance_used = Decimal('0')

                    advance_qs = list(CustomerAdvance.objects.filter(customer=customer, amount__gt=0).order_by('receipt_date'))

                    for inv in pending_invoices:
                        inv_paid    = Decimal(str(inv.sales_invoice_paid or 0)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        inv_balance = Decimal(str(inv.balance_due)).quantize(
                            Decimal('0.01'), rounding=ROUND_HALF_UP
                        )
                        if inv_balance <= 0:
                            continue

                        inv_updated = False

                        # Step 1: Use existing advance first
                        for adv in advance_qs:
                            if adv.amount <= 0 or inv_balance <= 0:
                                continue
                            adv_amount = Decimal(str(adv.amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                            apply_adv = min(adv_amount, inv_balance)
                            SalesInvoicePaid.objects.create(
                                sales_ip_invoice_no=inv,
                                customer_advance=adv,
                                sales_payment_date=payment_date,
                                sales_payment_amount=float(apply_adv),
                                sales_payment_mode='Customer Advance',
                                sales_payment_ref_no=adv.reference_no
                            )
                            AdvanceLedger.objects.create(
                                party_type='customer',
                                customer=customer,
                                customer_advance=adv,
                                entry_type='adjusted',
                                amount=float(apply_adv),
                                entry_date=payment_date,
                                invoice_ref=inv.sales_invoice_no,
                                narration=f'Advance adjusted against Invoice {inv.sales_invoice_no}'
                            )
                            inv_balance -= apply_adv
                            inv_paid += apply_adv
                            adv.amount = float(adv_amount - apply_adv)
                            adv.save()
                            advance_used += apply_adv
                            inv_updated = True

                        # Step 2: Apply new receipt amount to remaining balance
                        if inv_balance > 0 and remaining > 0:
                            apply = min(remaining, inv_balance)
                            SalesInvoicePaid.objects.create(
                                sales_ip_invoice_no=inv,
                                sales_payment_date=payment_date,
                                sales_payment_amount=float(apply),
                                sales_payment_mode=payment_mode,
                                sales_payment_ref_no=reference_no
                            )
                            inv_paid += apply
                            inv_balance -= apply
                            remaining -= apply
                            inv_updated = True

                        if inv_updated:
                            new_paid = float(inv_paid)
                            inv.sales_invoice_paid = new_paid
                            inv.save()
                            updated.append(inv.sales_invoice_no)

                    # Remaining new receipt -> save as advance
                    if remaining > 0:
                        advance = CustomerAdvance.objects.create(
                            customer=customer,
                            amount=float(remaining),
                            receipt_date=payment_date,
                            receipt_mode=payment_mode,
                            reference_no=reference_no,
                            narration=f'Advance from over-receipt of Rs.{amount}'
                        )
                        AdvanceLedger.objects.create(
                            party_type='customer',
                            customer=customer,
                            customer_advance=advance,
                            entry_type='advance_in',
                            amount=float(remaining),
                            entry_date=payment_date,
                            narration=f'Advance received Rs.{remaining} (over-receipt)'
                        )
                        if updated:
                            messages.success(request, f'Receipt applied to {len(updated)} invoice(s). Rs.{remaining} saved as advance.')
                        else:
                            messages.success(request, f'Rs.{amount} saved as advance (no pending invoices).')
                    elif updated:
                        adv_msg = f' (Rs.{advance_used} from existing advance)' if advance_used > 0 else ''
                        messages.success(request, f'Receipt applied to {len(updated)} invoice(s): {", ".join(updated)}.{adv_msg}')
                    elif advance_used > 0:
                        messages.success(request, f'Rs.{advance_used} advance adjusted against invoices.')
                    else:
                        messages.warning(request, 'No pending invoices found for this customer.')

            return redirect('add_unified_payment')

        except Exception as e:
            import traceback
            print(traceback.format_exc())
            messages.error(request, f'Error: {str(e)}')
            return redirect('add_unified_payment')

    return render(request, 'finance/unified_payment_form.html', {'title': 'Add Payment/Receipt'})


@require_GET
def search_supplier_invoices(request):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'login required'}, status=401)
    query = request.GET.get('q', '').strip()
    if len(query) < 2:
        return JsonResponse([], safe=False)

    suppliers = SupplierMaster.objects.filter(
        supplier_name__icontains=query
    ).order_by('supplier_name')[:20]

    results = []
    for supplier in suppliers:
        invoices = InvoiceMaster.objects.filter(supplierid=supplier)
        total_amount  = sum(float(inv.invoice_total or 0) for inv in invoices)
        total_paid    = sum(float(inv.invoice_paid or 0) for inv in invoices)
        balance       = round(sum(float(inv.balance_due) for inv in invoices))
        pending_count = sum(1 for inv in invoices if round(float(inv.balance_due)) > 0)
        advance_bal   = sum(float(a.amount) for a in SupplierAdvance.objects.filter(supplier=supplier, amount__gt=0))
        results.append({
            'supplier_id':      supplier.supplierid,
            'supplier_name':    supplier.supplier_name,
            'total_amount':     round(total_amount),
            'total_paid':       round(total_paid),
            'balance_amount':   balance,
            'pending_invoices': pending_count,
            'advance_balance':  round(advance_bal),
        })
    return JsonResponse(results, safe=False)


@require_GET
def get_supplier_pending_invoices(request):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'login required'}, status=401)
    supplier_id = request.GET.get('supplier_id', '').strip()
    if not supplier_id or not supplier_id.isdigit():
        return JsonResponse({'error': 'valid supplier_id required'}, status=400)

    invoices = InvoiceMaster.objects.filter(
        supplierid_id=supplier_id
    ).order_by('invoice_date')

    pending = []
    for inv in invoices:
        balance = round(float(inv.balance_due))
        if balance > 0:
            pending.append({
                'invoice_no':   inv.invoice_no,
                'invoice_date': inv.invoice_date.strftime('%d-%m-%Y') if inv.invoice_date else '',
                'total_amount': round(float(inv.invoice_total or 0)),
                'paid_amount':  round(float(inv.invoice_paid or 0)),
                'return_credit_adjusted': round(float(inv.return_credit_adjusted or 0), 2),
                'balance':      balance,
                'status':       inv.payment_status,
            })

    total_balance = sum(i['balance'] for i in pending)
    advance_bal   = sum(float(a.amount) for a in SupplierAdvance.objects.filter(supplier_id=supplier_id, amount__gt=0))
    return JsonResponse({'invoices': pending, 'total_balance': total_balance, 'advance_balance': round(advance_bal)})


@require_GET
def get_customer_pending_invoices(request):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'login required'}, status=401)
    customer_id = request.GET.get('customer_id', '').strip()
    if not customer_id or not customer_id.isdigit():
        return JsonResponse({'error': 'valid customer_id required'}, status=400)

    invoices = SalesInvoiceMaster.objects.filter(
        customerid_id=customer_id
    ).order_by('sales_invoice_date')

    pending = []
    for inv in invoices:
        balance = round(float(inv.balance_due or 0), 2)
        if balance > 0.01:
            pending.append({
                'invoice_no':   inv.sales_invoice_no,
                'invoice_date': inv.sales_invoice_date.strftime('%d-%m-%Y') if inv.sales_invoice_date else '',
                'total_amount': round(float(inv.sales_invoice_total or 0), 2),
                'paid_amount':  round(float(inv.sales_invoice_paid or 0), 2),
                'balance':      balance,
                'status':       (
                    'partial' if balance < float(inv.sales_invoice_total or 0) else 'pending'
                ),
            })

    total_balance = round(sum(i['balance'] for i in pending), 2)
    advance_bal   = sum(float(a.amount) for a in CustomerAdvance.objects.filter(customer_id=customer_id, amount__gt=0))
    return JsonResponse({'invoices': pending, 'total_balance': total_balance, 'advance_balance': round(advance_bal, 2)})


@require_GET
def search_customer_invoices(request):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'login required'}, status=401)
    query = request.GET.get('q', '').strip()
    if len(query) < 2:
        return JsonResponse([], safe=False)

    customers = CustomerMaster.objects.filter(
        models.Q(customer_name__icontains=query) |
        models.Q(customer_mobile__icontains=query)
    ).order_by('customer_name')[:20]

    results = []
    for customer in customers:
        invoices = SalesInvoiceMaster.objects.filter(customerid=customer)
        total_amount  = sum(float(inv.sales_invoice_total or 0) for inv in invoices)
        total_paid    = sum(float(inv.sales_invoice_paid or 0) for inv in invoices)
        balance       = round(sum(float(inv.balance_due or 0) for inv in invoices), 2)
        pending_count = sum(1 for inv in invoices if float(inv.balance_due or 0) > 0.01)
        advance_bal   = sum(float(a.amount) for a in CustomerAdvance.objects.filter(customer=customer, amount__gt=0))
        results.append({
            'customer_id':      customer.customerid,
            'customer_name':    customer.customer_name,
            'total_amount':     round(total_amount, 2),
            'total_paid':       round(total_paid, 2),
            'balance_amount':   balance,
            'pending_invoices': pending_count,
            'advance_balance':  round(advance_bal, 2),
        })
    return JsonResponse(results, safe=False)


@login_required
def advance_ledger_view(request):
    party_type  = request.GET.get('party_type', 'supplier')
    party_id    = request.GET.get('party_id')

    entries = AdvanceLedger.objects.none()
    party   = None
    advance_balance = 0

    if party_type == 'supplier' and party_id:
        try:
            party = SupplierMaster.objects.get(supplierid=party_id)
            entries = AdvanceLedger.objects.filter(party_type='supplier', supplier=party)
            advance_balance = sum(float(a.amount) for a in SupplierAdvance.objects.filter(supplier=party, amount__gt=0))
        except SupplierMaster.DoesNotExist:
            pass
    elif party_type == 'customer' and party_id:
        try:
            party = CustomerMaster.objects.get(customerid=party_id)
            entries = AdvanceLedger.objects.filter(party_type='customer', customer=party)
            advance_balance = sum(float(a.amount) for a in CustomerAdvance.objects.filter(customer=party, amount__gt=0))
        except CustomerMaster.DoesNotExist:
            pass

    suppliers = SupplierMaster.objects.order_by('supplier_name')
    customers = CustomerMaster.objects.order_by('customer_name')

    return render(request, 'finance/advance_ledger.html', {
        'entries': entries,
        'party': party,
        'party_type': party_type,
        'advance_balance': advance_balance,
        'suppliers': suppliers,
        'customers': customers,
    })


def _advance_history_context(request, party_type):
    if party_type == 'supplier':
        advance_model = SupplierAdvance
        party_field = 'supplier'
        advance_date_field = 'payment_date'
        advance_mode_field = 'payment_mode'
        payment_model = InvoicePaid
        invoice_field = 'ip_invoiceid'
        payment_mode_field = 'payment_mode'
        payment_date_field = 'payment_date'
        payment_amount_field = 'payment_amount'
        payment_ref_field = 'payment_ref_no'
        payment_advance_field = 'supplier_advance'
        invoice_party_field = 'supplierid'
        advance_mode = 'Supplier Advance'
        invoice_number_field = 'invoice_no'
    else:
        advance_model = CustomerAdvance
        party_field = 'customer'
        advance_date_field = 'receipt_date'
        advance_mode_field = 'receipt_mode'
        payment_model = SalesInvoicePaid
        invoice_field = 'sales_ip_invoice_no'
        payment_mode_field = 'sales_payment_mode'
        payment_date_field = 'sales_payment_date'
        payment_amount_field = 'sales_payment_amount'
        payment_ref_field = 'sales_payment_ref_no'
        payment_advance_field = 'customer_advance'
        invoice_party_field = 'customerid'
        advance_mode = 'Customer Advance'
        invoice_number_field = 'sales_invoice_no'

    advance_relations = [party_field]
    if party_type == 'supplier':
        advance_relations.append('origin_invoice')
    advances = list(
        advance_model.objects.select_related(*advance_relations).prefetch_related(
            'ledger_entries', 'applications'
        ).order_by(f'-{advance_date_field}', '-advance_id')
    )
    advances_by_reference = {}
    reference_counts = {}
    for advance in advances:
        reference = advance.reference_no or ''
        if reference:
            reference_key = (getattr(advance, party_field).pk, reference)
            reference_counts[reference_key] = (
                reference_counts.get(reference_key, 0) + 1
            )
            advances_by_reference[reference_key] = advance

    history_rows = []
    advance_rows = []
    for advance in advances:
        entries = list(advance.ledger_entries.all())
        received_entries = [
            entry for entry in entries if entry.entry_type == 'advance_in'
        ]
        applied_amount = sum(
            Decimal(str(entry.amount or 0))
            for entry in entries if entry.entry_type == 'adjusted'
        )
        if not applied_amount:
            applied_amount = sum(
                Decimal(str(getattr(payment, payment_amount_field) or 0))
                for payment in getattr(advance, 'applications').all()
            )
        reference = advance.reference_no or ''
        if (
            not applied_amount
            and reference
            and reference_counts.get((
                getattr(advance, party_field).pk,
                reference,
            )) == 1
        ):
            legacy_filter = {
                f'{invoice_field}__{invoice_party_field}': getattr(
                    advance, party_field
                ),
                f'{payment_advance_field}__isnull': True,
                f'{payment_mode_field}__iexact': advance_mode,
                payment_ref_field: reference,
            }
            applied_amount = sum(
                Decimal(str(amount or 0))
                for amount in payment_model.objects.filter(
                    **legacy_filter
                ).values_list(payment_amount_field, flat=True)
            )
        received_amount = sum(
            Decimal(str(entry.amount or 0)) for entry in received_entries
        )
        original_amount = received_amount or (
            Decimal(str(advance.amount or 0)) + applied_amount
        )
        advance_rows.append({
            'advance': advance,
            'original_amount': original_amount,
            'applied_amount': applied_amount,
        })

        if received_entries:
            for entry_index, entry in enumerate(received_entries):
                history_rows.append({
                    'date': entry.entry_date,
                    'party': getattr(advance, party_field),
                    'advance': advance,
                    'transaction': 'Advance received',
                    'mode': getattr(advance, advance_mode_field),
                    'reference': advance.reference_no,
                    'amount': entry.amount,
                    'invoice': advance.origin_invoice if party_type == 'supplier' else None,
                    'invoice_number': entry.invoice_ref or (
                        advance.origin_invoice.invoice_no
                        if party_type == 'supplier' and advance.origin_invoice_id
                        else ''
                    ),
                    'details': entry.narration or advance.narration,
                    'deletable': entry_index == 0,
                    'sort_id': entry.ledger_id,
                })
        else:
            history_rows.append({
                'date': getattr(advance, advance_date_field),
                'party': getattr(advance, party_field),
                'advance': advance,
                'transaction': 'Advance received',
                'mode': getattr(advance, advance_mode_field),
                'reference': advance.reference_no,
                'amount': original_amount,
                'invoice': advance.origin_invoice if party_type == 'supplier' else None,
                'invoice_number': (
                    advance.origin_invoice.invoice_no
                    if party_type == 'supplier' and advance.origin_invoice_id
                    else ''
                ),
                'details': advance.narration,
                'deletable': True,
                'sort_id': advance.advance_id,
            })

    payments = payment_model.objects.filter(
        **{
            f'{invoice_field}__{invoice_party_field}__isnull': False,
        }
    ).select_related(
        f'{invoice_field}__{invoice_party_field}',
        payment_advance_field,
    )
    payment_signatures = set()
    for payment in payments:
        invoice = getattr(payment, invoice_field)
        amount = Decimal(str(getattr(payment, payment_amount_field) or 0))
        payment_date = getattr(payment, payment_date_field)
        reference = getattr(payment, payment_ref_field) or ''
        advance = getattr(payment, payment_advance_field, None)
        payment_mode = getattr(payment, payment_mode_field) or ''
        reference_key = (getattr(invoice, invoice_party_field).pk, reference)
        if (
            advance is None
            and reference
            and payment_mode.strip().casefold() == advance_mode.casefold()
            and reference_counts.get(reference_key) == 1
        ):
            advance = advances_by_reference.get(reference_key)
        if advance:
            payment_signatures.add((
                advance.pk,
                payment_date,
                amount.quantize(Decimal('0.01')),
                getattr(invoice, invoice_number_field),
            ))
        history_rows.append({
            'date': payment_date,
            'party': getattr(invoice, invoice_party_field),
            'advance': advance,
            'transaction': (
                'Applied to invoice'
                if advance is not None
                or payment_mode.strip().casefold() == advance_mode.casefold()
                else 'Invoice payment'
            ),
            'mode': payment_mode,
            'reference': reference,
            'amount': amount,
            'payment': payment,
            'invoice': invoice,
            'invoice_number': getattr(invoice, invoice_number_field),
            'details': '',
            'deletable': False,
            'sort_id': getattr(payment, payment_model._meta.pk.attname),
        })
        if party_type == 'customer':
            history_rows[-1].update({
                'record_type': 'sales_payment',
                'payment_id': getattr(payment, 'sales_payment_id'),
                'editable': advance is None
                and payment_mode.strip().casefold() != advance_mode.casefold(),
                'deletable': True,
            })
        else:
            history_rows[-1].update({
                'record_type': 'invoice_payment',
                'payment_id': getattr(payment, 'payment_id'),
                'editable': advance is None
                and payment_mode.strip().casefold() != advance_mode.casefold(),
                'deletable': True,
            })

    for advance in advances:
        for entry in advance.ledger_entries.all():
            if entry.entry_type != 'adjusted' or entry.invoice_payment_id:
                continue
            signature = (
                advance.pk,
                entry.entry_date,
                Decimal(str(entry.amount or 0)).quantize(Decimal('0.01')),
                entry.invoice_ref or '',
            )
            if signature in payment_signatures:
                continue
            history_rows.append({
                'date': entry.entry_date,
                'party': getattr(advance, party_field),
                'advance': advance,
                'transaction': 'Applied to invoice',
                'mode': advance_mode,
                'reference': advance.reference_no,
                'amount': entry.amount,
                'invoice': None,
                'invoice_number': entry.invoice_ref,
                'details': entry.narration,
                'record_type': 'advance_application',
                'ledger_id': entry.ledger_id,
                'editable': True,
                'deletable': False,
                'sort_id': entry.ledger_id,
            })

    if party_type == 'supplier':
        credit_adjustments = ReturnCreditAdjustment.objects.select_related(
            'purchase_invoice',
            'purchase_invoice__supplierid',
            'return_invoice',
        ).filter(purchase_invoice__supplierid__isnull=False)
        for adjustment in credit_adjustments:
            supplier = adjustment.purchase_invoice.supplierid
            history_rows.append({
                'date': adjustment.adjustment_date,
                'party': supplier,
                'advance': None,
                'transaction': 'Purchase Return Debit Note adjusted',
                'mode': 'Purchase Return Debit Note',
                'reference': adjustment.return_invoice.returninvoiceid,
                'amount': adjustment.amount,
                'invoice': adjustment.purchase_invoice,
                'invoice_number': adjustment.purchase_invoice.invoice_no,
                'details': (
                    f"Adjusted from Purchase Return "
                    f"#{adjustment.return_invoice.returninvoiceid}"
                ),
                'record_type': 'return_credit',
                'adjustment_id': adjustment.pk,
                'editable': False,
                'deletable': True,
                'sort_id': adjustment.pk,
            })

        for refund in PurchaseReturnInvoicePaid.objects.select_related(
            'pr_ip_returninvoiceid',
            'pr_ip_returninvoiceid__returnsupplierid',
        ).all():
            return_invoice = refund.pr_ip_returninvoiceid
            history_rows.append({
                'date': refund.pr_payment_date,
                'party': return_invoice.returnsupplierid,
                'advance': None,
                'transaction': 'Purchase return refund',
                'mode': refund.pr_payment_mode,
                'reference': refund.pr_payment_ref_no,
                'amount': refund.pr_payment_amount,
                'invoice': None,
                'invoice_number': return_invoice.returninvoiceid,
                'details': f'Refund received for Purchase Return #{return_invoice.returninvoiceid}',
                'record_type': 'purchase_return_refund',
                'refund_id': refund.pr_payment_id,
                'editable': False,
                'deletable': True,
                'sort_id': refund.pr_payment_id,
            })

    if party_type == 'customer':
        credit_adjustments = SalesReturnCreditAdjustment.objects.select_related(
            'sales_invoice',
            'sales_invoice__customerid',
            'return_invoice',
        ).filter(sales_invoice__customerid__isnull=False)
        for adjustment in credit_adjustments:
            customer = adjustment.sales_invoice.customerid
            history_rows.append({
                'date': adjustment.adjustment_date,
                'party': customer,
                'advance': None,
                'transaction': 'Sales return credit adjusted',
                'mode': 'Sales Return Credit',
                'reference': adjustment.return_invoice.return_sales_invoice_no,
                'amount': adjustment.amount,
                'invoice': adjustment.sales_invoice,
                'invoice_number': adjustment.sales_invoice.sales_invoice_no,
                'details': (
                    f"Adjusted from Sales Return "
                    f"#{adjustment.return_invoice.return_sales_invoice_no}"
                ),
                'record_type': 'return_credit',
                'adjustment_id': adjustment.pk,
                'editable': False,
                'deletable': True,
                'sort_id': adjustment.pk,
            })

        for refund in ReturnSalesInvoicePaid.objects.select_related(
            'return_sales_ip_invoice_no',
            'return_sales_ip_invoice_no__return_sales_customerid',
        ).all():
            return_invoice = refund.return_sales_ip_invoice_no
            history_rows.append({
                'date': (
                    refund.return_sales_payment_date.date()
                    if hasattr(refund.return_sales_payment_date, 'date')
                    else refund.return_sales_payment_date
                ),
                'party': return_invoice.return_sales_customerid,
                'advance': None,
                'transaction': 'Sales return refund',
                'mode': refund.return_sales_payment_mode,
                'reference': refund.return_sales_payment_ref_no,
                'amount': refund.return_sales_payment_amount,
                'invoice': None,
                'invoice_number': return_invoice.return_sales_invoice_no,
                'details': f'Refund paid for Sales Return #{return_invoice.return_sales_invoice_no}',
                'record_type': 'sales_return_refund',
                'refund_id': refund.return_sales_payment_id,
                'editable': False,
                'deletable': True,
                'sort_id': refund.return_sales_payment_id,
            })

    invoice_numbers_without_relation = {
        row['invoice_number']
        for row in history_rows
        if row['invoice'] is None and row['invoice_number']
    }
    if invoice_numbers_without_relation:
        if party_type == 'supplier':
            invoices = InvoiceMaster.objects.filter(
                invoice_no__in=invoice_numbers_without_relation
            ).select_related('supplierid')
            invoice_map = {
                (invoice.supplierid_id, invoice.invoice_no): invoice
                for invoice in invoices
            }
        else:
            invoices = SalesInvoiceMaster.objects.filter(
                sales_invoice_no__in=invoice_numbers_without_relation
            ).select_related('customerid')
            invoice_map = {
                (invoice.customerid_id, invoice.sales_invoice_no): invoice
                for invoice in invoices
            }
        for row in history_rows:
            if row['invoice'] is None and row['invoice_number']:
                row['invoice'] = invoice_map.get((
                    row['party'].pk,
                    row['invoice_number'],
                ))

    history_rows.sort(
        key=lambda row: (row['date'], row['sort_id']),
        reverse=True,
    )
    financial_years = sorted(
        {get_financial_year_start(row['date']) for row in history_rows},
        reverse=True,
    )
    selected_year = request.GET.get(
        'fy',
        request.session.get('selected_year', get_current_financial_year()),
    )
    try:
        selected_year = int(selected_year)
    except (TypeError, ValueError):
        selected_year = get_current_financial_year()
    if selected_year < 1900 or selected_year > date.today().year + 1:
        selected_year = get_current_financial_year()
    if selected_year not in financial_years:
        financial_years.append(selected_year)
        financial_years.sort(reverse=True)

    history_mode = request.GET.get('mode', 'all').strip().lower()
    if history_mode not in {'all', 'fy'}:
        history_mode = 'all'
    if history_mode == 'fy':
        start_date, end_date = get_financial_year_dates(selected_year)
        history_rows = [
            row for row in history_rows
            if start_date <= row['date'] <= end_date
        ]

    history_page = Paginator(history_rows, 15).get_page(request.GET.get('page'))
    return {
        'advance_rows': advance_rows,
        'history_page': history_page,
        'history_mode': history_mode,
        'financial_years': financial_years,
        'selected_financial_year': selected_year,
        'history_total': len(history_rows),
    }


@login_required
def supplier_adv(request):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to view supplier advances.')
        return redirect('invoice_list')

    history_context = _advance_history_context(request, 'supplier')

    return render(request, 'finance/supplier_adv.html', {
        **history_context,
        'title': 'Supplier Payment History',
    })


@login_required
def delete_supplier_advance(request, advance_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to delete supplier advances.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('supplier_adv')

    with transaction.atomic():
        try:
            advance = SupplierAdvance.objects.select_for_update().get(
                advance_id=advance_id
            )
        except SupplierAdvance.DoesNotExist:
            messages.error(request, 'Supplier advance was not found.')
            return redirect('supplier_adv')

        applications = list(
            InvoicePaid.objects.select_for_update().filter(
                supplier_advance=advance
            ).select_related('ip_invoiceid')
        )
        linked_ledger_entries = list(
            AdvanceLedger.objects.select_for_update().filter(
                supplier_advance=advance,
                party_type='supplier',
                entry_type='advance_in',
            )
        )
        original_amount = sum(entry.amount for entry in linked_ledger_entries)
        if not original_amount:
            original_amount = advance.amount + sum(
                entry.amount
                for entry in advance.ledger_entries.filter(entry_type='adjusted')
            )

        legacy_entries = AdvanceLedger.objects.select_for_update().filter(
            party_type='supplier',
            supplier=advance.supplier,
            entry_type='advance_in',
            supplier_advance__isnull=True,
            entry_date=advance.payment_date,
            amount=original_amount,
            invoice_ref=(
                advance.origin_invoice.invoice_no
                if advance.origin_invoice_id
                else ''
            ),
        )
        legacy_entry_ids = list(legacy_entries.values_list('ledger_id', flat=True)[:2])
        if len(legacy_entry_ids) == 1:
            AdvanceLedger.objects.filter(ledger_id=legacy_entry_ids[0]).delete()

        # Removing the advance reverses every invoice payment funded by it.
        for payment in applications:
            payment.delete()
        advance.delete()

    messages.success(
        request,
        'Supplier advance deleted. Any invoice balances paid by this advance were restored.',
    )
    return redirect('supplier_adv')


@login_required
def edit_supplier_advance(request, advance_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to edit supplier advances.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('supplier_adv')

    advance = get_object_or_404(SupplierAdvance, advance_id=advance_id)
    try:
        amount = Decimal(str(request.POST.get('amount', '0') or '0')).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        payment_date = datetime.strptime(
            request.POST.get('payment_date', ''),
            '%Y-%m-%d',
        ).date()
    except (TypeError, ValueError):
        messages.error(request, 'Enter a valid amount and payment date.')
        return redirect('supplier_adv')

    applied = sum(
        Decimal(str(entry.amount or 0))
        for entry in advance.ledger_entries.filter(entry_type='adjusted')
    )
    if amount < applied:
        messages.error(
            request,
            f'Total amount cannot be less than already applied amount ₹{applied:.2f}.',
        )
        return redirect('supplier_adv')

    advance.amount = float(amount - applied)
    advance.payment_date = payment_date
    advance.payment_mode = request.POST.get('payment_mode', advance.payment_mode).strip() or advance.payment_mode
    advance.reference_no = request.POST.get('reference_no', advance.reference_no).strip()
    advance.save(update_fields=['amount', 'payment_date', 'payment_mode', 'reference_no'])
    AdvanceLedger.objects.filter(
        party_type='supplier',
        supplier=advance.supplier,
        supplier_advance=advance,
        entry_type='advance_in',
    ).update(
        amount=float(amount),
        entry_date=payment_date,
        narration=f'Advance received Rs.{amount}',
    )
    messages.success(request, 'Supplier advance receipt updated successfully.')
    return redirect('supplier_adv')


@login_required
def delete_supplier_payment(request, payment_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to delete supplier payments.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('supplier_adv')

    payment = get_object_or_404(InvoicePaid, payment_id=payment_id)
    with transaction.atomic():
        if (
            (payment.payment_mode or '').strip().casefold() == 'supplier advance'
            or payment.supplier_advance_id is not None
        ):
            advance = payment.supplier_advance
            if advance is not None:
                advance.amount = float(
                    Decimal(str(advance.amount or 0))
                    + Decimal(str(payment.payment_amount or 0))
                )
                advance.save(update_fields=['amount'])
                AdvanceLedger.objects.filter(
                    party_type='supplier',
                    supplier=payment.ip_invoiceid.supplierid,
                    supplier_advance=advance,
                    entry_type='adjusted',
                    invoice_ref=payment.ip_invoiceid.invoice_no,
                    amount=payment.payment_amount,
                    entry_date=payment.payment_date,
                ).delete()
            else:
                AdvanceLedger.objects.filter(
                    party_type='supplier',
                    supplier=payment.ip_invoiceid.supplierid,
                    entry_type='adjusted',
                    invoice_ref=payment.ip_invoiceid.invoice_no,
                    amount=payment.payment_amount,
                    entry_date=payment.payment_date,
                ).delete()
        payment.delete()
    messages.success(request, 'Supplier payment entry deleted successfully.')
    return redirect('supplier_adv')


@login_required
def edit_supplier_advance_application(request, ledger_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to edit supplier advance applications.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('supplier_adv')

    entry = get_object_or_404(
        AdvanceLedger,
        ledger_id=ledger_id,
        party_type='supplier',
        entry_type='adjusted',
    )
    try:
        new_amount = Decimal(str(request.POST.get('amount', '0') or '0')).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
    except (TypeError, ValueError):
        messages.error(request, 'Enter a valid application amount.')
        return redirect('supplier_adv')
    if new_amount <= 0:
        messages.error(request, 'Application amount must be greater than zero.')
        return redirect('supplier_adv')

    old_amount = Decimal(str(entry.amount or 0)).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    invoice = InvoiceMaster.objects.filter(
        supplierid=entry.supplier,
        invoice_no=entry.invoice_ref,
    ).first()
    if invoice is None:
        messages.error(request, 'The linked purchase invoice no longer exists.')
        return redirect('supplier_adv')

    difference = new_amount - old_amount
    with transaction.atomic():
        advance = entry.supplier_advance
        if advance is not None:
            advance_amount = Decimal(str(advance.amount or 0)).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
            if difference > advance_amount:
                messages.error(
                    request,
                    f'Only ₹{advance_amount:.2f} supplier advance is available.',
                )
                return redirect('supplier_adv')
            advance.amount = float(advance_amount - difference)
            advance.save(update_fields=['amount'])

        entry.amount = float(new_amount)
        entry.save(update_fields=['amount'])

        payment = InvoicePaid.objects.filter(
            ip_invoiceid=invoice,
            payment_mode__iexact='Supplier Advance',
            payment_date=entry.entry_date,
            payment_amount=float(old_amount),
        ).first()
        if payment is not None:
            payment.payment_amount = float(new_amount)
            payment.save(update_fields=['payment_amount'])

    messages.success(request, 'Supplier advance application updated successfully.')
    return redirect('supplier_adv')


@login_required
def delete_supplier_advance_application(request, ledger_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to delete supplier advance applications.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('supplier_adv')

    entry = get_object_or_404(
        AdvanceLedger,
        ledger_id=ledger_id,
        party_type='supplier',
        entry_type='adjusted',
    )
    amount = Decimal(str(entry.amount or 0)).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    with transaction.atomic():
        invoice = InvoiceMaster.objects.filter(
            supplierid=entry.supplier,
            invoice_no=entry.invoice_ref,
        ).first()
        if invoice is not None:
            payment = InvoicePaid.objects.filter(
                ip_invoiceid=invoice,
                payment_mode__iexact='Supplier Advance',
                payment_date=entry.entry_date,
                payment_amount=float(amount),
            ).first()
            if payment is not None:
                payment.delete()

        advance = entry.supplier_advance
        if advance is not None:
            advance.amount = float(
                Decimal(str(advance.amount or 0)) + amount
            )
            advance.save(update_fields=['amount'])
        entry.delete()

    messages.success(request, 'Supplier advance application deleted and advance restored.')
    return redirect('supplier_adv')


@login_required
def edit_supplier_return_credit(request, adjustment_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to edit supplier return adjustments.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('supplier_adv')

    adjustment = get_object_or_404(ReturnCreditAdjustment, pk=adjustment_id)
    try:
        amount = Decimal(str(request.POST.get('amount', '0') or '0')).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
    except (TypeError, ValueError):
        messages.error(request, 'Enter a valid adjustment amount.')
        return redirect('supplier_adv')
    if amount <= 0:
        messages.error(request, 'Adjustment amount must be greater than zero.')
        return redirect('supplier_adv')

    available = Decimal(str(adjustment.return_invoice.available_credit or 0))
    available += Decimal(str(adjustment.amount or 0))
    if amount > available:
        messages.error(request, f'Adjustment cannot exceed ₹{available:.2f}.')
        return redirect('supplier_adv')

    adjustment.amount = float(amount)
    adjustment.save(update_fields=['amount'])
    messages.success(request, 'Purchase Return Debit Note adjustment updated successfully.')
    return redirect('supplier_adv')


@login_required
def delete_supplier_return_credit(request, adjustment_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to delete supplier return adjustments.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('supplier_adv')

    adjustment = get_object_or_404(ReturnCreditAdjustment, pk=adjustment_id)
    adjustment.delete()
    messages.success(request, 'Purchase Return Debit Note adjustment deleted successfully.')
    return redirect('supplier_adv')


@login_required
def edit_supplier_return_refund(request, refund_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to edit supplier return refunds.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('supplier_adv')

    refund = get_object_or_404(PurchaseReturnInvoicePaid, pr_payment_id=refund_id)
    try:
        amount = Decimal(str(request.POST.get('amount', '0') or '0')).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
    except (TypeError, ValueError):
        messages.error(request, 'Enter a valid refund amount.')
        return redirect('supplier_adv')
    if amount <= 0:
        messages.error(request, 'Refund amount must be greater than zero.')
        return redirect('supplier_adv')

    return_invoice = refund.pr_ip_returninvoiceid
    if amount > Decimal(str(return_invoice.returninvoice_total or 0)):
        messages.error(request, 'Refund cannot exceed the purchase return total.')
        return redirect('supplier_adv')

    refund.pr_payment_amount = float(amount)
    refund.save(update_fields=['pr_payment_amount'])
    recorded = PurchaseReturnInvoicePaid.objects.filter(
        pr_ip_returninvoiceid=return_invoice
    ).aggregate(total=models.Sum('pr_payment_amount'))['total'] or 0
    return_invoice.returninvoice_paid = float(recorded)
    return_invoice.save(update_fields=['returninvoice_paid'])
    messages.success(request, 'Purchase return refund entry updated successfully.')
    return redirect('supplier_adv')


@login_required
def delete_supplier_return_refund(request, refund_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to delete supplier return refunds.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('supplier_adv')

    refund = get_object_or_404(PurchaseReturnInvoicePaid, pr_payment_id=refund_id)
    return_invoice = refund.pr_ip_returninvoiceid
    refund.delete()
    recorded = PurchaseReturnInvoicePaid.objects.filter(
        pr_ip_returninvoiceid=return_invoice
    ).aggregate(total=models.Sum('pr_payment_amount'))['total'] or 0
    return_invoice.returninvoice_paid = float(recorded)
    return_invoice.save(update_fields=['returninvoice_paid'])
    messages.success(request, 'Purchase return refund entry deleted successfully.')
    return redirect('supplier_adv')


@login_required
def customer_adv(request):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to view customer advances.')
        return redirect('invoice_list')

    history_context = _advance_history_context(request, 'customer')
    advance_rows = []
    advances = CustomerAdvance.objects.select_related(
        'customer'
    ).prefetch_related('ledger_entries', 'applications').order_by(
        '-receipt_date', '-advance_id'
    )
    reference_counts = {
        (row['customer_id'], row['reference_no']): row['count']
        for row in CustomerAdvance.objects.values(
            'customer_id', 'reference_no'
        ).annotate(count=models.Count('advance_id'))
    }
    for advance in advances:
        ledger_entries = list(advance.ledger_entries.all())
        applied = sum(
            entry.amount for entry in ledger_entries
            if entry.entry_type == 'adjusted'
        )
        if not applied:
            applied = sum(
                payment.sales_payment_amount
                for payment in advance.applications.all()
            )
        if (
            not applied
            and advance.reference_no
            and reference_counts.get(
                (advance.customer_id, advance.reference_no)
            ) == 1
        ):
            applied = sum(
                SalesInvoicePaid.objects.filter(
                    sales_ip_invoice_no__customerid=advance.customer,
                    customer_advance__isnull=True,
                    sales_payment_mode__iexact='Customer Advance',
                    sales_payment_ref_no=advance.reference_no,
                ).values_list('sales_payment_amount', flat=True)
            )
        received = sum(
            entry.amount for entry in ledger_entries
            if entry.entry_type == 'advance_in'
        )
        advance_rows.append({
            'advance': advance,
            'original_amount': received or advance.amount + applied,
            'applied_amount': applied,
        })

    history_context['advance_rows'] = advance_rows
    return render(request, 'finance/customer_adv.html', {
        **history_context,
        'title': 'Customer Payment History',
    })


@login_required
def delete_customer_advance(request, advance_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to delete customer advances.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('customer_adv')

    with transaction.atomic():
        try:
            advance = CustomerAdvance.objects.select_for_update().get(
                advance_id=advance_id
            )
        except CustomerAdvance.DoesNotExist:
            messages.error(request, 'Customer advance was not found.')
            return redirect('customer_adv')

        applications = list(
            SalesInvoicePaid.objects.select_for_update().filter(
                customer_advance=advance
            ).select_related('sales_ip_invoice_no')
        )
        if advance.reference_no:
            same_reference_count = CustomerAdvance.objects.filter(
                customer=advance.customer,
                reference_no=advance.reference_no,
            ).count()
            if same_reference_count == 1:
                legacy_payments = SalesInvoicePaid.objects.select_for_update().filter(
                    sales_ip_invoice_no__customerid=advance.customer,
                    customer_advance__isnull=True,
                    sales_payment_mode__iexact='Customer Advance',
                    sales_payment_ref_no=advance.reference_no,
                ).select_related('sales_ip_invoice_no')
                known_payment_ids = {payment.pk for payment in applications}
                applications.extend(
                    payment for payment in legacy_payments
                    if payment.pk not in known_payment_ids
                )

        for payment in applications:
            invoice = payment.sales_ip_invoice_no
            adjustment = AdvanceLedger.objects.select_for_update().filter(
                party_type='customer',
                customer=advance.customer,
                customer_advance=advance,
                entry_type='adjusted',
                invoice_ref=invoice.sales_invoice_no,
                entry_date=payment.sales_payment_date,
                amount=payment.sales_payment_amount,
            ).order_by('ledger_id').first()
            if not adjustment:
                adjustment = AdvanceLedger.objects.select_for_update().filter(
                    party_type='customer',
                    customer=advance.customer,
                    entry_type='adjusted',
                    invoice_ref=invoice.sales_invoice_no,
                    entry_date=payment.sales_payment_date,
                    amount=payment.sales_payment_amount,
                    customer_advance__isnull=True,
                ).order_by('ledger_id').first()
            if adjustment:
                adjustment.delete()
            payment.delete()

        AdvanceLedger.objects.filter(
            party_type='customer',
            customer=advance.customer,
            customer_advance=advance,
        ).delete()
        advance.delete()

    messages.success(
        request,
        'Customer advance deleted. Invoice payments funded by it were reversed.',
    )
    return redirect('customer_adv')


@login_required
def edit_customer_advance(request, advance_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to edit customer advances.')
        return redirect('customer_adv')
    if request.method != 'POST':
        return redirect('customer_adv')

    advance = get_object_or_404(CustomerAdvance, advance_id=advance_id)
    try:
        amount = Decimal(str(request.POST.get('amount', '0') or '0')).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        receipt_date = datetime.strptime(
            request.POST.get('receipt_date', ''),
            '%Y-%m-%d',
        ).date()
    except (TypeError, ValueError):
        messages.error(request, 'Enter a valid amount and receipt date.')
        return redirect('customer_adv')

    applied = sum(
        Decimal(str(entry.amount or 0))
        for entry in advance.ledger_entries.filter(entry_type='adjusted')
    )
    if amount < applied:
        messages.error(
            request,
            f'Total amount cannot be less than already adjusted amount ₹{applied:.2f}.',
        )
        return redirect('customer_adv')

    advance.amount = float(amount - applied)
    advance.receipt_date = receipt_date
    advance.receipt_mode = request.POST.get('receipt_mode', advance.receipt_mode).strip() or advance.receipt_mode
    advance.reference_no = request.POST.get('reference_no', advance.reference_no).strip()
    advance.save(update_fields=['amount', 'receipt_date', 'receipt_mode', 'reference_no'])
    AdvanceLedger.objects.filter(
        party_type='customer',
        customer=advance.customer,
        customer_advance=advance,
        entry_type='advance_in',
    ).update(
        amount=float(amount),
        entry_date=receipt_date,
        narration=f'Advance received Rs.{amount}',
    )
    messages.success(request, 'Customer advance receipt updated successfully.')
    return redirect('customer_adv')


@login_required
def delete_customer_payment(request, payment_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to delete customer payments.')
        return redirect('customer_adv')
    if request.method != 'POST':
        return redirect('customer_adv')

    payment = get_object_or_404(SalesInvoicePaid, sales_payment_id=payment_id)
    with transaction.atomic():
        if (
            (payment.sales_payment_mode or '').strip().casefold() == 'customer advance'
            or payment.customer_advance_id is not None
        ):
            advance = payment.customer_advance
            if advance is not None:
                advance.amount = float(
                    Decimal(str(advance.amount or 0))
                    + Decimal(str(payment.sales_payment_amount or 0))
                )
                advance.save(update_fields=['amount'])
                AdvanceLedger.objects.filter(
                    party_type='customer',
                    customer=payment.sales_ip_invoice_no.customerid,
                    customer_advance=advance,
                    entry_type='adjusted',
                    invoice_ref=payment.sales_ip_invoice_no.sales_invoice_no,
                    amount=payment.sales_payment_amount,
                    entry_date=payment.sales_payment_date,
                ).delete()
            else:
                AdvanceLedger.objects.filter(
                    party_type='customer',
                    customer=payment.sales_ip_invoice_no.customerid,
                    entry_type='adjusted',
                    invoice_ref=payment.sales_ip_invoice_no.sales_invoice_no,
                    amount=payment.sales_payment_amount,
                    entry_date=payment.sales_payment_date,
                ).delete()
        payment.delete()
    messages.success(request, 'Customer payment entry deleted successfully.')
    return redirect('customer_adv')


@login_required
def edit_customer_advance_application(request, ledger_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to edit advance applications.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('customer_adv')

    entry = get_object_or_404(
        AdvanceLedger,
        ledger_id=ledger_id,
        party_type='customer',
        entry_type='adjusted',
    )
    try:
        new_amount = Decimal(str(request.POST.get('amount', '0') or '0')).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
    except (TypeError, ValueError):
        messages.error(request, 'Enter a valid application amount.')
        return redirect('customer_adv')
    if new_amount <= 0:
        messages.error(request, 'Application amount must be greater than zero.')
        return redirect('customer_adv')

    old_amount = Decimal(str(entry.amount or 0)).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    invoice = SalesInvoiceMaster.objects.filter(
        customerid=entry.customer,
        sales_invoice_no=entry.invoice_ref,
    ).first()
    if invoice is None:
        messages.error(request, 'The linked sales invoice no longer exists.')
        return redirect('customer_adv')

    difference = new_amount - old_amount
    with transaction.atomic():
        advance = entry.customer_advance
        if advance is not None:
            advance_amount = Decimal(str(advance.amount or 0)).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP
            )
            if difference > advance_amount:
                messages.error(
                    request,
                    f'Only ₹{advance_amount:.2f} customer advance is available.',
                )
                return redirect('customer_adv')
            advance.amount = float(advance_amount - difference)
            advance.save(update_fields=['amount'])

        entry.amount = float(new_amount)
        entry.save(update_fields=['amount'])

        payment = SalesInvoicePaid.objects.filter(
            sales_ip_invoice_no=invoice,
            sales_payment_mode__iexact='Customer Advance',
            sales_payment_date=entry.entry_date,
        ).filter(
            sales_payment_amount=float(old_amount)
        ).first()
        if payment is not None:
            payment.sales_payment_amount = float(new_amount)
            payment.save(update_fields=['sales_payment_amount'])

    messages.success(request, 'Customer advance application updated successfully.')
    return redirect('customer_adv')


@login_required
def delete_customer_advance_application(request, ledger_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to delete advance applications.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('customer_adv')

    entry = get_object_or_404(
        AdvanceLedger,
        ledger_id=ledger_id,
        party_type='customer',
        entry_type='adjusted',
    )
    amount = Decimal(str(entry.amount or 0)).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    with transaction.atomic():
        invoice = SalesInvoiceMaster.objects.filter(
            customerid=entry.customer,
            sales_invoice_no=entry.invoice_ref,
        ).first()
        if invoice is not None:
            payment = SalesInvoicePaid.objects.filter(
                sales_ip_invoice_no=invoice,
                sales_payment_mode__iexact='Customer Advance',
                sales_payment_date=entry.entry_date,
                sales_payment_amount=float(amount),
            ).first()
            if payment is not None:
                payment.delete()

        advance = entry.customer_advance
        if advance is not None:
            advance.amount = float(
                Decimal(str(advance.amount or 0)) + amount
            )
            advance.save(update_fields=['amount'])
        entry.delete()

    messages.success(request, 'Customer advance application deleted and advance restored.')
    return redirect('customer_adv')


@login_required
def delete_customer_return_credit(request, adjustment_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to delete return adjustments.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('customer_adv')

    adjustment = get_object_or_404(SalesReturnCreditAdjustment, pk=adjustment_id)
    adjustment.delete()
    messages.success(request, 'Sales return credit adjustment deleted successfully.')
    return redirect('customer_adv')


@login_required
def edit_customer_return_credit(request, adjustment_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to edit return adjustments.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('customer_adv')

    adjustment = get_object_or_404(SalesReturnCreditAdjustment, pk=adjustment_id)
    try:
        amount = Decimal(str(request.POST.get('amount', '0') or '0')).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
    except (TypeError, ValueError):
        messages.error(request, 'Enter a valid adjustment amount.')
        return redirect('customer_adv')
    if amount <= 0:
        messages.error(request, 'Adjustment amount must be greater than zero.')
        return redirect('customer_adv')

    available = Decimal(str(adjustment.return_invoice.available_credit or 0))
    available += Decimal(str(adjustment.amount or 0))
    if amount > available:
        messages.error(request, f'Adjustment cannot exceed ₹{available:.2f}.')
        return redirect('customer_adv')

    adjustment.amount = float(amount)
    adjustment.save(update_fields=['amount'])
    messages.success(request, 'Sales return credit adjustment updated successfully.')
    return redirect('customer_adv')


@login_required
def delete_customer_return_refund(request, refund_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to delete return refunds.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('customer_adv')

    refund = get_object_or_404(ReturnSalesInvoicePaid, return_sales_payment_id=refund_id)
    return_invoice = refund.return_sales_ip_invoice_no
    refund.delete()
    recorded = ReturnSalesInvoicePaid.objects.filter(
        return_sales_ip_invoice_no=return_invoice
    ).aggregate(total=models.Sum('return_sales_payment_amount'))['total'] or 0
    return_invoice.return_sales_invoice_paid = float(recorded)
    return_invoice.save(update_fields=['return_sales_invoice_paid'])
    messages.success(request, 'Sales return refund entry deleted successfully.')
    return redirect('customer_adv')


@login_required
def edit_customer_return_refund(request, refund_id):
    if (getattr(request.user, 'user_type', '') or '').strip().lower() != 'admin':
        messages.error(request, 'You do not have permission to edit return refunds.')
        return redirect('invoice_list')
    if request.method != 'POST':
        return redirect('customer_adv')

    refund = get_object_or_404(ReturnSalesInvoicePaid, return_sales_payment_id=refund_id)
    try:
        amount = Decimal(str(request.POST.get('amount', '0') or '0')).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
    except (TypeError, ValueError):
        messages.error(request, 'Enter a valid refund amount.')
        return redirect('customer_adv')
    if amount <= 0:
        messages.error(request, 'Refund amount must be greater than zero.')
        return redirect('customer_adv')

    return_invoice = refund.return_sales_ip_invoice_no
    if amount > Decimal(str(return_invoice.return_sales_invoice_total or 0)):
        messages.error(request, 'Refund cannot exceed the sales return total.')
        return redirect('customer_adv')

    refund.return_sales_payment_amount = float(amount)
    refund.save(update_fields=['return_sales_payment_amount'])
    recorded = ReturnSalesInvoicePaid.objects.filter(
        return_sales_ip_invoice_no=return_invoice
    ).aggregate(total=models.Sum('return_sales_payment_amount'))['total'] or 0
    return_invoice.return_sales_invoice_paid = float(recorded)
    return_invoice.save(update_fields=['return_sales_invoice_paid'])
    messages.success(request, 'Sales return refund entry updated successfully.')
    return redirect('customer_adv')
